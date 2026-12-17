"""Keeps the database under the host's storage cap (Neon's free plan is 512 MB).

When the database grows past OUTREACH_PURGE_TRIGGER_MB, old leads that nobody is working on are
deleted, but only after every one of them has been exported to a CSV and that CSV was emailed to
OUTREACH_PURGE_EMAIL. If the email does not go out, nothing is deleted.

A lead is kept (never purged) when any of these is true:
  * it is newer than the keep window (default 30 days),
  * it has a draft, queued or sending email,
  * it replied, or
  * an email to it was sent inside the keep window (a follow-up may still be due).

Sent messages, bounces and the suppression list are never touched, so an address that opted out or
bounced stays blocked and a purged lead is not re-contacted inside OUTREACH_RECONTACT_DAYS.
"""
import base64
import csv
import io
import logging
import time
import zipfile
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Count, Max
from django.utils import timezone

from leads.models import Lead

from . import resend_client
from .models import LeadAudit, LeadEnrichment, LeadResearch, OutreachMessage, SendThrottle

logger = logging.getLogger(__name__)

ACTIVE = (OutreachMessage.Status.DRAFT, OutreachMessage.Status.QUEUED, OutreachMessage.Status.SENDING)
THROTTLE_KEY = 'purge'
COOLDOWN_OK = timedelta(hours=12)
COOLDOWN_FAILED = timedelta(hours=1)
CHUNK = 200
TIME_BUDGET = 25  # seconds, so a serverless call finishes
ZIP_ABOVE_BYTES = 15 * 1024 * 1024
COLUMNS = ['id', 'email', 'phone', 'source', 'category', 'service', 'location', 'country', 'link', 'verified',
           'found_at', 'created_at', 'owner_name', 'owner_title', 'best_email', 'site_score', 'research',
           'emails_total', 'last_sent_at', 'replied_at', 'problem_statement']


def db_size_mb():
    """Database size in MB, or None when the database cannot say (SQLite in tests)."""
    if connection.vendor != 'postgresql':
        return None
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_database_size(current_database())')
        return cursor.fetchone()[0] / (1024 * 1024)


def eligible(keep_days, now=None):
    """Leads old enough, and with no live conversation, to be exported and deleted."""
    cutoff = (now or timezone.now()) - timedelta(days=keep_days)
    return (Lead.objects.filter(created_at__lt=cutoff)
            .exclude(outreach_messages__status__in=ACTIVE)
            .exclude(outreach_messages__replied_at__isnull=False)
            .exclude(outreach_messages__sent_at__gte=cutoff))


def build_csv(lead_ids):
    """One CSV row per lead (the whole record, not a summary). Returns (bytes, row_count)."""
    leads = (Lead.objects.filter(pk__in=lead_ids)
             .select_related('enrichment', 'audit', 'research')
             .annotate(emails_total=Count('outreach_messages'), last_sent=Max('outreach_messages__sent_at'),
                       last_reply=Max('outreach_messages__replied_at'))
             .order_by('created_at'))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    rows = 0
    for lead in leads.iterator(chunk_size=500):
        enrichment = getattr(lead, 'enrichment', None)
        audit = getattr(lead, 'audit', None)
        research = getattr(lead, 'research', None)
        writer.writerow([
            lead.pk, lead.email or '', lead.phone, lead.source, lead.category, lead.service, lead.location,
            lead.country, lead.link, 'yes' if lead.is_verified else 'no', lead.found_at.isoformat(),
            lead.created_at.isoformat(), enrichment.contact_name if enrichment else '',
            enrichment.contact_title if enrichment else '', enrichment.best_email if enrichment else '',
            (audit.data or {}).get('score', '') if audit else '', research.status if research else '',
            lead.emails_total, lead.last_sent.isoformat() if lead.last_sent else '',
            lead.last_reply.isoformat() if lead.last_reply else '', lead.problem_statement.replace('\r', ' '),
        ])
        rows += 1
    return out.getvalue().encode('utf-8-sig'), rows  # BOM so Excel and Sheets read accents correctly


def attachment(data, stamp):
    """The CSV as a Resend attachment, zipped when it is large (Resend caps a message at 40 MB)."""
    name = f'leads-export-{stamp}.csv'
    if len(data) > ZIP_ABOVE_BYTES:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(name, data)
        data, name = buffer.getvalue(), name.replace('.csv', '.zip')
    return {'filename': name, 'content': base64.b64encode(data).decode('ascii')}


def email_export(data, rows, keep_days, size_mb, now):
    """Send the export. Raises on any failure so the caller does not delete."""
    to_email = settings.OUTREACH_PURGE_EMAIL
    if not to_email:
        raise resend_client.ResendError('OUTREACH_PURGE_EMAIL is not set.')
    stamp = now.strftime('%Y-%m-%d')
    size = f'{size_mb:.0f} MB' if size_mb is not None else 'unknown size'
    body = (
        f'The database is at {size}, so {rows} old leads were exported to the attached file '
        f'and then removed.\n\n'
        f'Only leads with no live conversation were removed: older than {keep_days} days, no draft or queued '
        f'email, no reply, and nothing sent to them in the last {keep_days} days. Sent emails, bounces and the '
        f'opt-out list were not touched, so none of these addresses can be emailed by mistake.\n\n'
        f'Open the CSV in Google Sheets or Excel. It has every field we stored for each lead, including the '
        f'owner name, best address and website score.\n'
    )
    resend_client.send_message(to_email, f'Lead export before cleanup: {rows} leads ({stamp})', body,
                               list_unsubscribe=False, attachments=[attachment(data, stamp)])


def vacuum(tables, deadline):
    """Hand the space back to the database. Plain deletes leave the file size as it was, and Neon bills the
    file size, so the tables that lost rows are rewritten. Skipped on anything but Postgres."""
    if connection.vendor != 'postgresql':
        return []
    done = []
    for table in tables:
        if time.monotonic() > deadline:
            break
        try:
            with connection.cursor() as cursor:
                cursor.execute(f'VACUUM (FULL) "{table}"')
            done.append(table)
        except Exception:  # keep going, the space is reused either way  # pylint: disable=broad-exception-caught
            logger.exception('VACUUM FULL failed on %s', table)
    return done


def delete_leads(lead_ids, deadline):
    deleted = 0
    for start in range(0, len(lead_ids), CHUNK):
        if time.monotonic() > deadline:
            break
        chunk = lead_ids[start:start + CHUNK]
        deleted += Lead.objects.filter(pk__in=chunk).delete()[1].get('leads.Lead', 0)
    return deleted


def pick(size_mb, now, keep_days=None):
    """The ids to purge. Normally the keep window; near the cap the window shrinks until enough leads qualify."""
    if keep_days:
        windows = [keep_days]
    else:
        windows = [settings.OUTREACH_PURGE_KEEP_DAYS]
        if size_mb is not None and size_mb >= settings.OUTREACH_PURGE_EMERGENCY_MB:
            windows += [14, 7]
    ids, used = [], windows[0]
    for used in windows:
        ids = list(eligible(used, now).values_list('pk', flat=True))
        if len(ids) >= settings.OUTREACH_PURGE_MIN:
            break
    return ids, used


def purge_if_needed(now=None, force=False, keep_days=None):  # pylint: disable=too-many-return-statements
    """Export, email, then delete. Returns a short status string for the cron response."""
    if not settings.OUTREACH_PURGE_ENABLED and not force:
        return 'disabled'
    now = now or timezone.now()
    size_mb = db_size_mb()
    label = f'{size_mb:.0f} MB' if size_mb is not None else 'size unknown'
    if not force and (size_mb is None or size_mb < settings.OUTREACH_PURGE_TRIGGER_MB):
        return f'ok ({label})'
    gate = SendThrottle.objects.filter(key=THROTTLE_KEY).first()
    if not force and gate and gate.next_send_at > now:
        return f'waiting ({label})'
    ids, used = pick(size_mb, now, keep_days)
    if not ids or (len(ids) < settings.OUTREACH_PURGE_MIN and not force):
        return f'nothing to purge ({label}, {len(ids)} eligible)'
    try:
        data, rows = build_csv(ids)
        email_export(data, rows, used, size_mb, now)
    except Exception as exc:  # export or email failed: delete nothing  # pylint: disable=broad-exception-caught
        logger.exception('Lead export failed, nothing deleted')
        _set_gate(now + COOLDOWN_FAILED)
        return f'export failed, nothing deleted: {str(exc)[:120]}'
    if settings.OUTREACH_DRY_RUN:
        return f'dry run: exported {rows}, deleted 0'
    deadline = time.monotonic() + TIME_BUDGET
    deleted = delete_leads(ids, deadline)
    tables = [m._meta.db_table for m in (Lead, LeadAudit, LeadResearch, LeadEnrichment, OutreachMessage)]  # pylint: disable=protected-access
    vacuumed = vacuum(tables, deadline) if deleted else []
    _set_gate(now + COOLDOWN_OK)
    logger.info('Purged %s of %s leads older than %s days (vacuumed %s)', deleted, rows, used, vacuumed)
    return f'exported {rows}, deleted {deleted}, vacuumed {len(vacuumed)} tables'


def _set_gate(until):
    try:
        SendThrottle.objects.update_or_create(key=THROTTLE_KEY, defaults={'next_send_at': until})
    except Exception:  # a full database may refuse even this; the minimum-count guard stops repeat emails  # pylint: disable=broad-exception-caught
        logger.exception('Could not store the purge cooldown')
