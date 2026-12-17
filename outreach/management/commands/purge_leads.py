"""Export old idle leads to a CSV, email it, then delete them (see outreach/retention.py).

    python manage.py purge_leads --show              # how many would go, nothing changes
    python manage.py purge_leads --force             # export, email and delete now
    python manage.py purge_leads --force --keep-days 14
"""
from django.core.management.base import BaseCommand
from django.conf import settings

from outreach import retention


class Command(BaseCommand):
    help = 'Export old idle leads to CSV, email it to OUTREACH_PURGE_EMAIL, then delete them.'

    def add_arguments(self, parser):
        parser.add_argument('--keep-days', type=int, default=settings.OUTREACH_PURGE_KEEP_DAYS)
        parser.add_argument('--force', action='store_true', help='Run even when the database is under the trigger size.')
        parser.add_argument('--show', action='store_true', help='Only count; export and delete nothing.')

    def handle(self, *args, **options):
        size = retention.db_size_mb()
        count = retention.eligible(options['keep_days']).count()
        self.stdout.write(f"Database: {f'{size:.0f} MB' if size is not None else 'unknown'}; "
                          f"{count} leads older than {options['keep_days']} days with no live conversation.")
        if options['show']:
            return
        self.stdout.write(retention.purge_if_needed(force=options['force'], keep_days=options['keep_days']))
