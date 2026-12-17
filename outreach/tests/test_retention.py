import base64
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from leads.models import Lead
from outreach import resend_client, retention
from outreach.models import LeadAudit, OutreachMessage, Suppression

SETTINGS = dict(OUTREACH_PURGE_ENABLED=True, OUTREACH_PURGE_EMAIL='me@example.com', OUTREACH_PURGE_KEEP_DAYS=30,
                OUTREACH_PURGE_TRIGGER_MB=380, OUTREACH_PURGE_EMERGENCY_MB=470, OUTREACH_PURGE_MIN=2,
                OUTREACH_DRY_RUN=False)
NOW = timezone.now()


def make_lead(name, days_old=60, **extra):
    lead = Lead.objects.create(email=f'{name}@shop.com', source='google-maps', category='plumber', **extra)
    Lead.objects.filter(pk=lead.pk).update(created_at=NOW - timedelta(days=days_old))
    return lead


def make_message(lead, **fields):
    user = get_user_model().objects.get_or_create(username='owner', defaults={'email': 'o@example.com'})[0]
    return OutreachMessage.objects.create(owner=user, lead=lead, to_email=lead.email, subject='s', body='b', **fields)


@override_settings(**SETTINGS)
class EligibilityTests(TestCase):
    def test_only_old_idle_leads_qualify(self):
        old = make_lead('old')
        fresh = make_lead('fresh', days_old=3)
        drafting = make_lead('drafting')
        make_message(drafting, status='draft')
        replied = make_lead('replied')
        make_message(replied, status='sent', replied_at=NOW, sent_at=NOW - timedelta(days=50))
        recent = make_lead('recent')
        make_message(recent, status='sent', sent_at=NOW - timedelta(days=5))
        long_ago = make_lead('longago')
        make_message(long_ago, status='sent', sent_at=NOW - timedelta(days=45))
        ids = set(retention.eligible(30, NOW).values_list('pk', flat=True))
        self.assertEqual(ids, {old.pk, long_ago.pk})
        self.assertNotIn(fresh.pk, ids)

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


@override_settings(**SETTINGS)
class PurgeTests(TestCase):
    def setUp(self):
        self.old = [make_lead(f'old{i}') for i in range(3)]
        self.keep = make_lead('keep', days_old=2)
        self.sent = make_message(self.old[0], status='sent', sent_at=NOW - timedelta(days=50))

    def run_purge(self, size=450.0, **kwargs):
        with patch('outreach.retention.db_size_mb', return_value=size), \
                patch('outreach.retention.resend_client.send_message') as send, \
                patch('outreach.retention.vacuum', return_value=['t']):
            result = retention.purge_if_needed(NOW, **kwargs)
        return result, send

    def test_exports_then_deletes_and_keeps_history(self):
        Suppression.objects.create(owner=self.sent.owner, email='old1@shop.com', reason='opt_out')
        result, send = self.run_purge()
        self.assertIn('deleted 3', result)
        send.assert_called_once()
        args, kwargs = send.call_args
        self.assertEqual(args[0], 'me@example.com')
        self.assertFalse(kwargs['list_unsubscribe'])
        self.assertEqual(Lead.objects.count(), 1)
        self.assertTrue(Lead.objects.filter(pk=self.keep.pk).exists())
        self.assertTrue(OutreachMessage.objects.filter(pk=self.sent.pk).exists())
        self.assertEqual(Suppression.objects.count(), 1)

    def test_nothing_is_deleted_when_the_email_fails(self):
        with patch('outreach.retention.db_size_mb', return_value=450.0), \
                patch('outreach.retention.resend_client.send_message', side_effect=resend_client.ResendError('no')):
            result = retention.purge_if_needed(NOW)
        self.assertIn('nothing deleted', result)
        self.assertEqual(Lead.objects.count(), 4)

    def test_below_trigger_does_nothing(self):
        result, send = self.run_purge(size=100.0)
        self.assertTrue(result.startswith('ok'))
        send.assert_not_called()
        self.assertEqual(Lead.objects.count(), 4)

    def test_cooldown_stops_repeat_emails(self):
        self.run_purge()
        make_lead('later1')
        make_lead('later2')
        result, send = self.run_purge()
        self.assertTrue(result.startswith('waiting'))
        send.assert_not_called()

    def test_too_few_eligible_is_skipped(self):
        Lead.objects.filter(pk__in=[lead.pk for lead in self.old[1:]]).delete()
        result, send = self.run_purge()
        self.assertIn('nothing to purge', result)
        send.assert_not_called()

    @override_settings(OUTREACH_DRY_RUN=True)
    def test_dry_run_never_deletes(self):
        result, _ = self.run_purge()
        self.assertIn('deleted 0', result)
        self.assertEqual(Lead.objects.count(), 4)

    def test_disabled(self):
        with override_settings(OUTREACH_PURGE_ENABLED=False):
            self.assertEqual(retention.purge_if_needed(NOW), 'disabled')

    def test_close_to_the_cap_shrinks_the_window(self):
        mid = make_lead('mid', days_old=20)
        mid2 = make_lead('mid2', days_old=20)
        Lead.objects.filter(pk__in=[lead.pk for lead in self.old]).update(created_at=NOW - timedelta(days=2))
        result, _ = self.run_purge(size=490.0)
        self.assertIn('deleted', result)
        self.assertFalse(Lead.objects.filter(pk__in=[mid.pk, mid2.pk]).exists())
