"""Preview or test the weekly website report. Real sending is automatic (the scheduler runs it every few minutes)."""
from django.core.management.base import BaseCommand, CommandError

from outreach import audit, report_mail, report_pdf


class Command(BaseCommand):
    help = ("Build one report for a website and either save the PDF (--pdf-out), or send it once to an address "
            "from the report sender (--to). Subscribers are never touched.")

    def add_arguments(self, parser):
        parser.add_argument('--site', required=True, help='Website to check, e.g. https://example.com')
        parser.add_argument('--to', default='', help='Send one test report here (real send, from report@...)')
        parser.add_argument('--name', default='', help='Greeting name for the test')
        parser.add_argument('--pdf-out', default='', help='Write the PDF to this file instead of sending')

    def handle(self, *args, **options):
        if options['to']:
            try:
                subject, size = report_mail.send_sample(options['to'], options['site'], options['name'])
            except Exception as exc:  # pylint: disable=broad-except
                raise CommandError(f'Could not send: {exc}') from exc
            self.stdout.write(f'Sent "[TEST] {subject}" with a {size // 1024} KB PDF to {options["to"]}.')
            return
        if not options['pdf_out']:
            raise CommandError('Give --to ADDRESS to send, or --pdf-out FILE to write the PDF.')
        class Fake:  # a subscriber stand-in that is never saved
            email, contact_name, website_url, business_name = 'preview@example.com', '', options['site'], ''
            last_sent_at, last_score, last_open_ids = None, None, []
        view = report_mail.weekly_view(Fake, audit.website_audit(options['site'], ''))
        pdf = report_pdf.build_pdf(view)
        with open(options['pdf_out'], 'wb') as handle:
            handle.write(pdf)
        self.stdout.write(f'Wrote {options["pdf_out"]} ({len(pdf) // 1024} KB).')
