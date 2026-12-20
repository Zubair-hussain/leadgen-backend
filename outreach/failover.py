"""Keeps the main and backup databases agreeing on who must not get a first email.

Once a day, while the app runs on the main database, every address that one database emailed or that opted out,
bounced or complained there is copied into the other database's ContactBlock table. A first email to an address in
ContactBlock is refused (outreach/services.py). So after a switch to the backup (leadgen/failover.py), and after
the switch back, nobody is contacted twice and nobody who opted out is emailed again.

While the backup has never received this list, it sends nothing at all.
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import connections
from django.utils import timezone

from .models import ContactBlock, OutreachMessage, SendThrottle, Suppression

logger = logging.getLogger(__name__)

SYNC_KEY = 'backup-sync'
EVERY = timedelta(hours=24)
CHUNK = 500


def blocked(email):
    return ContactBlock.objects.filter(email=(email or '').strip().lower()).exists()


def backup_has_no_list():
    """True on the backup database before it has ever received the do-not-contact list."""
    return settings.ON_BACKUP_DATABASE and not ContactBlock.objects.exists()


def addresses(using):
    """Every address this database emailed for real, or that must never be emailed. {email: reason}."""
    found = {}
    sent = (OutreachMessage.objects.using(using)
            .filter(status=OutreachMessage.Status.SENT, dry_run=False).values_list('to_email', flat=True).distinct())
    for email in sent.iterator(chunk_size=CHUNK):
        found[email.strip().lower()] = 'contacted'
    for email, reason in Suppression.objects.using(using).values_list('email', 'reason').iterator(chunk_size=CHUNK):
        found[email.strip().lower()] = reason
    return found


def _copy(found, using):
    now = timezone.now()
    rows = [ContactBlock(email=email, reason=reason, updated_at=now) for email, reason in found.items() if email]
    for start in range(0, len(rows), CHUNK):
        ContactBlock.objects.using(using).bulk_create(rows[start:start + CHUNK], ignore_conflicts=True)
    return len(rows)


def sync(now=None, force=False):
    """Copy each database's do-not-contact addresses into the other one. Runs from the main database only."""
    if 'backup' not in settings.DATABASES or settings.ON_BACKUP_DATABASE:
        return 'skipped (on backup)' if settings.ON_BACKUP_DATABASE else 'no backup database'
    now = now or timezone.now()
    gate = SendThrottle.objects.filter(key=SYNC_KEY).first()
    if not force and gate and gate.next_send_at > now:
        return 'not due'
    to_backup = addresses('default')
    to_backup.update(dict(ContactBlock.objects.values_list('email', 'reason')))
    pushed = _copy(to_backup, 'backup')
    pulled = _copy(addresses('backup'), 'default')
    connections['backup'].close()
    SendThrottle.objects.update_or_create(key=SYNC_KEY, defaults={'next_send_at': now + EVERY})
    logger.info('Do-not-contact sync: %s to backup, %s from backup', pushed, pulled)
    return f'synced {pushed} to backup, {pulled} from backup'
