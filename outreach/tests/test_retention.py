import base64
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from leadgen.routers import ArchiveRouter
from leads.models import Lead
from outreach import audit, resend_client, retention
from outreach.models import LeadArchive, LeadAudit, OutreachMessage, SendThrottle, Suppression

SETTINGS = dict(OUTREACH_PURGE_ENABLED=True, OUTREACH_PURGE_EMAIL='me@example.com', OUTREACH_PURGE_KEEP_DAYS=30,
                OUTREACH_PURGE_TRIGGER_MB=380, OUTREACH_PURGE_EMERGENCY_MB=470, OUTREACH_PURGE_MIN=2,
                OUTREACH_PURGE_DONE_DAYS=7, OUTREACH_FOLLOWUP_DAYS='3,4,7', OUTREACH_DRY_RUN=False)
NOW = timezone.now()
AGO = lambda days: NOW - timedelta(days=days)  # noqa: E731


def make_lead(name, days_old=60, **extra):
    lead = Lead.objects.create(email=f'{name}@shop.com', source='google-maps', category='plumber', **extra)
    Lead.objects.filter(pk=lead.pk).update(created_at=AGO(days_old))
    return lead


def owner():
    return get_user_model().objects.get_or_create(username='owner', defaults={'email': 'o@example.com'})[0]


def make_message(lead, **fields):
    values = {'owner': owner(), 'lead': lead, 'to_email': lead.email, 'subject': 's', 'body': 'b', **fields}
    return OutreachMessage.objects.create(**values)


def thread(lead, steps, last_sent_days):
    """A sent first email plus follow-ups 1..steps-1, the last one sent last_sent_days ago."""
    root = make_message(lead, status='sent', sent_at=AGO(last_sent_days + 10))
    for step in range(1, steps):
        make_message(lead, status='sent', parent=root, sequence_step=step, sent_at=AGO(last_sent_days))
    return root


@override_settings(**SETTINGS)
class FinishedLeadTests(TestCase):
    def test_which_leads_count_as_finished(self):
        never = make_lead('never', days_old=10)
        young = make_lead('young', days_old=3)
        done = make_lead('done')
        thread(done, 4, last_sent_days=8)  # first email + 3 follow-ups, all sent
        midway = make_lead('midway')
        thread(midway, 2, last_sent_days=8)  # follow-up 2 still due
        bounced = make_lead('bounced')
        make_message(bounced, status='sent', sent_at=AGO(9), bounced_at=AGO(9))
        opted_out = make_lead('optout')
        make_message(opted_out, status='sent', sent_at=AGO(9))
        Suppression.objects.create(owner=owner(), email='optout@shop.com', reason='opt_out')
        replied_old = make_lead('replied')
        make_message(replied_old, status='sent', sent_at=AGO(20), replied_at=AGO(10))
        replied_new = make_lead('replynew')
        make_message(replied_new, status='sent', sent_at=AGO(20), replied_at=AGO(2))
        queued = make_lead('queued')
        make_message(queued, status='queued')
        skipped = make_lead('skipped')
        make_message(skipped, status='skipped')
        forgotten = make_lead('forgotten')
        thread(forgotten, 2, last_sent_days=40)
        self.assertEqual(set(retention.completed(NOW)),
                         {never.pk, done.pk, bounced.pk, opted_out.pk, replied_old.pk, skipped.pk, forgotten.pk})
        self.assertNotIn(young.pk, retention.completed(NOW))

    def test_csv_has_every_field(self):
        lead = make_lead('a', phone='+1 555 0100', location='Austin, TX', problem_statement='needs a site')
        LeadAudit.objects.create(lead=lead, data={'score': 61})
        data, rows = retention.build_csv([lead.pk])
        text = data.decode('utf-8-sig')
        self.assertEqual(rows, 1)
        self.assertIn('a@shop.com', text)
        self.assertIn('Austin, TX', text)
        self.assertIn(',61,', text)
        self.assertTrue(text.startswith('id,email,phone'))

    def test_large_export_is_zipped(self):
        item = retention.attachment(b'x' * (retention.ZIP_ABOVE_BYTES + 1), '2026-12-17')
        self.assertTrue(item['filename'].endswith('.zip'))
        self.assertTrue(base64.b64decode(item['content']).startswith(b'PK'))

    def test_archive_keeps_the_whole_record(self):
        lead = make_lead('arc')
        LeadAudit.objects.create(lead=lead, data={'score': 70})
        make_message(lead, status='sent', sent_at=AGO(20), subject='Quick note')
        self.assertEqual(retention.archive([lead.pk], NOW), 1)
        saved = LeadArchive.objects.get(lead_id=lead.pk)
        self.assertEqual(saved.email, 'arc@shop.com')
        self.assertEqual(saved.data['audit']['data']['score'], 70)
        self.assertEqual(saved.data['messages'][0]['subject'], 'Quick note')
        self.assertEqual(retention.archive([lead.pk], NOW), 1)  # running twice does not duplicate


class RouterTests(TestCase):
    @override_settings(ARCHIVE_DB='archive')
    def test_archive_goes_to_the_second_database(self):
        router = ArchiveRouter()
        self.assertEqual(router.db_for_write(LeadArchive), 'archive')
        self.assertIsNone(router.db_for_write(Lead))
        self.assertTrue(router.allow_migrate('archive', 'outreach', 'leadarchive'))
        self.assertFalse(router.allow_migrate('default', 'outreach', 'leadarchive'))
        self.assertFalse(router.allow_migrate('archive', 'leads', 'lead'))
        self.assertIsNone(router.allow_migrate('default', 'leads', 'lead'))


@override_settings(**SETTINGS)
class PurgeTests(TestCase):
    def setUp(self):
        self.done = [make_lead(f'old{i}') for i in range(3)]
        self.keep = make_lead('keep', days_old=2)
        self.sent = make_message(self.done[0], status='sent', sent_at=AGO(50))

    def run_purge(self, size=100.0, **kwargs):
        with patch('outreach.retention.db_size_mb', return_value=size), \
                patch('outreach.retention.resend_client.send_message') as send, \
                patch('outreach.retention.vacuum', return_value=['t']):
            result = retention.purge_if_needed(NOW, **kwargs)
        return result, send

    def test_weekly_run_exports_then_deletes_and_keeps_history(self):
        Suppression.objects.create(owner=owner(), email='old1@shop.com', reason='opt_out')
        result, send = self.run_purge()
        self.assertIn('deleted 3', result)
        send.assert_called_once()
        args, kwargs = send.call_args
        self.assertEqual(args[0], 'me@example.com')
        self.assertFalse(kwargs['list_unsubscribe'])
        self.assertEqual(list(Lead.objects.values_list('pk', flat=True)), [self.keep.pk])
        self.assertTrue(OutreachMessage.objects.filter(pk=self.sent.pk).exists())
        self.assertEqual(Suppression.objects.count(), 1)

    def test_runs_once_a_week(self):
        self.run_purge()
        make_lead('later')
        result, send = self.run_purge()
        self.assertTrue(result.startswith('ok'))
        send.assert_not_called()
        with patch('outreach.retention.timezone.now', return_value=NOW):
            gate = SendThrottle.objects.get(key=retention.WEEKLY_KEY).next_send_at
        self.assertEqual(gate, NOW + timedelta(days=7))

    def test_nothing_is_deleted_when_the_email_fails(self):
        with patch('outreach.retention.db_size_mb', return_value=100.0), \
                patch('outreach.retention.resend_client.send_message', side_effect=resend_client.ResendError('no')):
            result = retention.purge_if_needed(NOW)
        self.assertIn('nothing deleted', result)
        self.assertEqual(Lead.objects.count(), 4)
        self.assertEqual(SendThrottle.objects.get(key=retention.WEEKLY_KEY).next_send_at, NOW + timedelta(hours=1))

    def test_nothing_is_deleted_when_the_archive_fails(self):
        with override_settings(ARCHIVE_DB='archive'), patch('outreach.retention.archive', side_effect=RuntimeError('archive down')):
            result, send = self.run_purge()
        self.assertIn('nothing deleted', result)
        send.assert_not_called()
        self.assertEqual(Lead.objects.count(), 4)

    @override_settings(OUTREACH_DRY_RUN=True)
    def test_dry_run_never_deletes(self):
        result, _ = self.run_purge()
        self.assertIn('deleted 0', result)
        self.assertEqual(Lead.objects.count(), 4)

    def test_disabled(self):
        with override_settings(OUTREACH_PURGE_ENABLED=False):
            self.assertEqual(retention.purge_if_needed(NOW), 'disabled')

    def test_close_to_the_cap_also_takes_idle_leads(self):
        self.run_purge()  # weekly run done
        mid = make_lead('mid', days_old=20)
        make_message(mid, status='sent', sent_at=AGO(20), replied_at=AGO(3))  # replied recently: not finished
        idle = [make_lead(f'idle{i}', days_old=20) for i in range(2)]
        for lead in idle:
            thread(lead, 2, last_sent_days=16)  # mid-sequence, so not finished, but idle for 16 days
        result, send = self.run_purge(size=490.0)
        self.assertIn('near its cap', result)
        send.assert_called_once()
        self.assertFalse(Lead.objects.filter(pk__in=[lead.pk for lead in idle]).exists())
        self.assertTrue(Lead.objects.filter(pk=mid.pk).exists())


@override_settings(**SETTINGS, OUTREACH_PUBLIC_URL='https://api.example.com')
class ArchivedReportTests(TestCase):
    def test_report_link_still_opens_after_the_lead_is_removed(self):
        lead = make_lead('gone')
        data = {'score': 72, 'checked_at': '2026-12-01T10:00:00+00:00', 'url': 'https://gone.com',
                'business': 'Gone Plumbing',
                'categories': {name: {'score': 70, 'checks': []} for name in audit.CATEGORIES}}
        LeadAudit.objects.create(lead=lead, data=data)
        token = audit.make_token(lead)
        retention.archive([lead.pk], NOW)
        lead.delete()
        response = self.client.get(f'/api/outreach/audit/{token}/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Gone Plumbing')
