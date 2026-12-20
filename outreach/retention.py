"""Keeps the main database small (Neon's free plan stops writes at 512 MB).

Once a week, every lead whose outreach is finished is removed from the main database. Before anything is
deleted, each of those leads is
  1. copied in full (lead, owner name, website check, research, emails) to the archive database
     (DATABASE_URL_2, a second Neon project), and
  2. written to a CSV that is emailed to OUTREACH_PURGE_EMAIL.
If either step fails, nothing is deleted.

A lead is finished when it is older than OUTREACH_PURGE_DONE_DAYS (7) and none of its emails is a draft,
queued or sending, and one of these is true:
  * it was never emailed,
  * it replied, more than 7 days ago,
  * its sequence ended (bounced, opted out, all follow-ups sent, or the last email failed or was skipped)
    and the last email went out more than 7 days ago, or
  * nothing has been sent to it for longer than the whole follow-up schedule plus a margin.
So a lead in the middle of its follow-ups is never removed.

If the database still grows past OUTREACH_PURGE_TRIGGER_MB, idle leads (no live conversation for 30 days,
then 14 and 7 near the cap) are removed the same way, at most every 12 hours.

Sent messages, bounces and the opt-out list are never touched, so nobody who opted out can be emailed
again, and the report link in an old email still opens from the archive copy.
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

from . import playbook, resend_client
from .models import (LeadArchive, LeadAudit, LeadEnrichment, LeadResearch, OutreachMessage, SendThrottle,
                     Suppression)

logger = logging.getLogger(__name__)

Status = OutreachMessage.Status
ACTIVE = (Status.DRAFT, Status.QUEUED, Status.SENDING)
ENDED = (Status.SKIPPED, Status.FAILED, Status.CANCELLED)
WEEKLY_KEY, SIZE_KEY = 'purge-weekly', 'purge-size'
WEEK = timedelta(days=7)
SIZE_COOLDOWN = timedelta(hours=12)
COOLDOWN_FAILED = timedelta(hours=1)
CHUNK = 200
TIME_BUDGET = 25  # seconds, so a serverless call finishes
ZIP_ABOVE_BYTES = 15 * 1024 * 1024
COLUMNS = ['id', 'email', 'phone', 'source', 'category', 'service', 'location', 'country', 'link', 'verified',
           'found_at', 'created_at', 'owner_name', 'owner_title', 'best_email', 'site_score', 'research',
           'emails_total', 'last_sent_at', 'replied_at', 'problem_statement']


def db_size_mb():
    """Main database size in MB, or None when the database cannot say (SQLite in tests)."""
    if connection.vendor != 'postgresql':
        return None
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_database_size(current_database())')
        return cursor.fetchone()[0] / (1024 * 1024)


def eligible(keep_days, now=None):
    """Idle leads: old enough, and with no live conversation inside the window."""
    cutoff = (now or timezone.now()) - timedelta(days=keep_days)
    return (Lead.objects.filter(created_at__lt=cutoff)
            .exclude(outreach_messages__status__in=ACTIVE)
            .exclude(outreach_messages__replied_at__isnull=False)
            .exclude(outreach_messages__sent_at__gte=cutoff))


def _thread_finished(messages, suppressed, steps):
    sent = [m for m in messages if m.status == Status.SENT]
    if any(m.bounced_at for m in messages) or suppressed:
        return True
    if sent and max(m.sequence_step for m in sent) >= steps:
        return True
    latest = max(messages, key=lambda m: (m.created_at, m.pk))
    return latest.status in ENDED


def completed(now=None):
    """Ids of leads whose outreach is over (see the module docstring)."""
    now = now or timezone.now()
    cutoff = now - timedelta(days=settings.OUTREACH_PURGE_DONE_DAYS)
    days = playbook.followup_days()
    stale = now - timedelta(days=sum(days) + settings.OUTREACH_PURGE_DONE_DAYS)
    candidates = list(Lead.objects.filter(created_at__lt=cutoff)
                      .exclude(outreach_messages__status__in=ACTIVE).values_list('pk', 'email'))
    by_lead = {}
    for message in OutreachMessage.objects.filter(lead_id__in=[pk for pk, _ in candidates]):
        by_lead.setdefault(message.lead_id, []).append(message)
    suppressed = set(Suppression.objects.values_list('email', flat=True))
    done = []
    for pk, email in candidates:
        messages = by_lead.get(pk)
        if not messages:
            done.append(pk)
            continue
        replies = [m.replied_at for m in messages if m.replied_at]
        if replies:
            if max(replies) < cutoff:
                done.append(pk)
            continue
        last_sent = max((m.sent_at for m in messages if m.sent_at), default=None)
        if last_sent and last_sent >= cutoff:
            continue
        if (last_sent and last_sent < stale) or _thread_finished(messages, (email or '').lower() in suppressed,
                                                                  len(days)):
            done.append(pk)
    return done


def _leads_for_export(lead_ids):
    return (Lead.objects.filter(pk__in=lead_ids)
            .select_related('enrichment', 'audit', 'research')
            .annotate(emails_total=Count('outreach_messages'), last_sent=Max('outreach_messages__sent_at'),
                      last_reply=Max('outreach_messages__replied_at'))
            .order_by('created_at'))


def _iso(value):
    return value.isoformat() if value else ''


def build_csv(lead_ids):
    """One CSV row per lead (the whole record, not a summary). Returns (bytes, row_count)."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    rows = 0
    for lead in _leads_for_export(lead_ids).iterator(chunk_size=500):
        enrichment = getattr(lead, 'enrichment', None)
        audit = getattr(lead, 'audit', None)
        research = getattr(lead, 'research', None)
        writer.writerow([
            lead.pk, lead.email or '', lead.phone, lead.source, lead.category, lead.service, lead.location,
            lead.country, lead.link, 'yes' if lead.is_verified else 'no', _iso(lead.found_at),
            _iso(lead.created_at), enrichment.contact_name if enrichment else '',
            enrichment.contact_title if enrichment else '', enrichment.best_email if enrichment else '',
            (audit.data or {}).get('score', '') if audit else '', research.status if research else '',
            lead.emails_total, _iso(lead.last_sent), _iso(lead.last_reply),
            lead.problem_statement.replace('\r', ' '),
        ])
        rows += 1
    return out.getvalue().encode('utf-8-sig'), rows  # BOM so Excel and Sheets read accents correctly


def archive_record(lead):
    enrichment = getattr(lead, 'enrichment', None)
    audit = getattr(lead, 'audit', None)
    research = getattr(lead, 'research', None)
    return {
        'lead': {f: (_iso(getattr(lead, f)) if f in ('found_at', 'created_at') else getattr(lead, f))
                 for f in ('email', 'phone', 'source', 'category', 'service', 'location', 'country', 'link',
                           'problem_statement', 'is_verified', 'found_at', 'created_at')},
        'enrichment': {'contact_name': enrichment.contact_name, 'contact_title': enrichment.contact_title,
                       'best_email': enrichment.best_email, 'emails': enrichment.emails,
                       'source_url': enrichment.source_url} if enrichment else None,
        'audit': {'kind': audit.kind, 'data': audit.data} if audit else None,
        'research': {'status': research.status, 'data': research.data, 'note': research.note} if research else None,
        'messages': [{'id': m.pk, 'step': m.sequence_step, 'status': m.status, 'subject': m.subject,
                      'sent_at': _iso(m.sent_at), 'replied_at': _iso(m.replied_at), 'bounced_at': _iso(m.bounced_at)}
                     for m in lead.outreach_messages.all()],
    }


def archive(lead_ids, now):
    """Copy the leads to the archive database. Returns how many rows exist there for these ids."""
    rows = [LeadArchive(lead_id=lead.pk, email=lead.email or '', data=archive_record(lead), archived_at=now)
            for lead in _leads_for_export(lead_ids).prefetch_related('outreach_messages')]
    for start in range(0, len(rows), CHUNK):
        LeadArchive.objects.bulk_create(rows[start:start + CHUNK], ignore_conflicts=True)
    return LeadArchive.objects.filter(lead_id__in=lead_ids).count()


def attachment(data, stamp):
    """The CSV as a Resend attachment, zipped when it is large (Resend caps a message at 40 MB)."""
    name = f'leads-export-{stamp}.csv'
    if len(data) > ZIP_ABOVE_BYTES:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive_file:
            archive_file.writestr(name, data)
        data, name = buffer.getvalue(), name.replace('.csv', '.zip')
    return {'filename': name, 'content': base64.b64encode(data).decode('ascii')}


def email_export(data, rows, reason, size_mb, now, archived):
    """Send the export. Raises on any failure so the caller does not delete."""
    to_email = settings.OUTREACH_PURGE_EMAIL
    if not to_email:
        raise resend_client.ResendError('OUTREACH_PURGE_EMAIL is not set.')
    stamp = now.strftime('%Y-%m-%d')
    size = f'{size_mb:.0f} MB' if size_mb is not None else 'unknown'
    kept = ('A full copy of each one is also in the archive database.' if archived
            else 'There is no archive database set, so this file is the only copy.')
    body = (
        f'{rows} leads were removed from the main database today ({reason}). They are in the attached file. '
        f'{kept}\n\n'
        f'Only leads with no live conversation were removed. Sent emails, bounces and the opt-out list were '
        f'not touched, so none of these addresses can be emailed by mistake.\n\n'
        f'Open the CSV in Google Sheets or Excel. It has every field stored for each lead, including the owner '
        f'name, best address and website score.\n\nMain database size before cleanup: {size}.\n'
    )
    resend_client.send_message(to_email, f'Lead export before cleanup: {rows} leads ({stamp})', body,
                               list_unsubscribe=False, attachments=[attachment(data, stamp)])


def vacuum(tables, deadline):
    """Hand the space back. Plain deletes leave the files the same size, and Neon counts the file size, so the
    tables that lost rows are rewritten. Skipped on anything but Postgres."""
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


def idle_ids(size_mb, now, keep_days=None):
    """Idle leads for the size trigger. Near the cap the window shrinks until enough leads qualify."""
    windows = [keep_days or settings.OUTREACH_PURGE_KEEP_DAYS]
    if not keep_days and size_mb is not None and size_mb >= settings.OUTREACH_PURGE_EMERGENCY_MB:
        windows += [14, 7]
    ids = []
    for window in windows:
        ids = list(eligible(window, now).values_list('pk', flat=True))
        if len(ids) >= settings.OUTREACH_PURGE_MIN:
            break
    return ids


def _gate_open(key, now):
    gate = SendThrottle.objects.filter(key=key).first()
    return not gate or gate.next_send_at <= now


def _set_gate(key, until):
    try:
        SendThrottle.objects.update_or_create(key=key, defaults={'next_send_at': until})
    except Exception:  # a full database may refuse even this  # pylint: disable=broad-exception-caught
        logger.exception('Could not store the purge cooldown')


def remove(ids, reason, size_mb, now):
    """Archive, email, then delete. Returns a status string; deletes nothing unless both copies exist."""
    archived = settings.ARCHIVE_DB == 'archive'
    try:
        if archived and archive(ids, now) < len(ids):
            raise RuntimeError('archive copy is incomplete')
        data, rows = build_csv(ids)
        email_export(data, rows, reason, size_mb, now, archived)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception('Lead export failed, nothing deleted')
        return False, f'export failed, nothing deleted: {str(exc)[:120]}'
    if settings.OUTREACH_DRY_RUN:
        return True, f'dry run: exported {rows}, deleted 0'
    deadline = time.monotonic() + TIME_BUDGET
    deleted = delete_leads(ids, deadline)
    tables = [m._meta.db_table for m in (Lead, LeadAudit, LeadResearch, LeadEnrichment, OutreachMessage)]  # pylint: disable=protected-access
    vacuumed = vacuum(tables, deadline) if deleted else []
    logger.info('Purged %s of %s leads (%s), vacuumed %s', deleted, rows, reason, vacuumed)
    return True, f'{reason}: exported {rows}, archived {"yes" if archived else "no"}, deleted {deleted}'


def purge_if_needed(now=None, force=False, keep_days=None):
    """Weekly removal of finished leads, plus the size trigger. Returns a short status for the cron response."""
    if not settings.OUTREACH_PURGE_ENABLED and not force:
        return 'disabled'
    now = now or timezone.now()
    size_mb = db_size_mb()
    label = f'{size_mb:.0f} MB' if size_mb is not None else 'size unknown'
    over = size_mb is not None and size_mb >= settings.OUTREACH_PURGE_TRIGGER_MB
    weekly = force or _gate_open(WEEKLY_KEY, now)
    by_size = force or (over and _gate_open(SIZE_KEY, now))
    if not (weekly or by_size):
        return f'ok ({label})'
    ids = set(completed(now)) if weekly or by_size else set()
    if by_size and over or keep_days:
        ids |= set(idle_ids(size_mb, now, keep_days))
    ids = sorted(ids)
    if not ids or (not weekly and len(ids) < settings.OUTREACH_PURGE_MIN):
        if weekly:
            _set_gate(WEEKLY_KEY, now + WEEK)
        if by_size:
            _set_gate(SIZE_KEY, now + SIZE_COOLDOWN)
        return f'nothing to remove ({label})'
    reason = 'finished leads' if not over else 'finished and idle leads, database near its cap'
    ok, result = remove(ids, reason, size_mb, now)
    retry = now + COOLDOWN_FAILED
    if weekly:
        _set_gate(WEEKLY_KEY, now + WEEK if ok else retry)
    if by_size:
        _set_gate(SIZE_KEY, now + SIZE_COOLDOWN if ok else retry)
    return f'{result} ({label})'
