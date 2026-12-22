from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from leadgen import failover as db_failover
from leads.models import Lead
from outreach import autopilot, failover, services
from outreach.models import ContactBlock, OutreachMessage, Suppression

CONFIG = {'NAME': 'db', 'USER': 'u', 'PASSWORD': 'p', 'HOST': 'h', 'PORT': '5432', 'OPTIONS': {'sslmode': 'require'}}


class Refused(Exception):
    pass


class PickDatabaseTests(SimpleTestCase):
    def test_quota_refusal_switches(self):
        def connect(**_):
            raise Refused('ERROR:  Your account or project has exceeded the quota. Upgrade your plan.')
        self.assertTrue(db_failover.main_is_cut_off(CONFIG, connect))

    def test_network_blip_does_not_switch(self):
        def connect(**_):
            raise Refused('could not connect to server: Connection timed out')
        self.assertFalse(db_failover.main_is_cut_off(CONFIG, connect))

    def test_healthy_main_stays(self):
        calls = []

        class Conn:
            def close(self):
                calls.append('closed')
        self.assertFalse(db_failover.main_is_cut_off(CONFIG, lambda **kw: calls.append(kw) or Conn()))
        self.assertEqual(calls[0]['connect_timeout'], 5)
        self.assertEqual(calls[-1], 'closed')


class DoNotContactTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username='owner', email='o@example.com')
        self.lead = Lead.objects.create(owner=self.user, email='info@shop.com', source='google-maps',
                                        is_verified=True)

    def message(self, **extra):
        return OutreachMessage(owner=self.user, lead=self.lead, to_email='info@shop.com', subject='s', body='b',
                               **extra)

    def test_first_email_to_a_blocked_address_is_refused(self):
        ContactBlock.objects.create(email='info@shop.com', reason='contacted')
        self.assertIn('other database', services.recipient_problems(self.message()))

    def test_follow_up_in_this_database_is_not_blocked(self):
        ContactBlock.objects.create(email='info@shop.com', reason='contacted')
        root = self.message(status='sent')
        root.save()
        self.assertNotIn('other database', services.recipient_problems(self.message(parent=root, sequence_step=1)))

    def test_addresses_cover_sent_and_suppressed(self):
        OutreachMessage.objects.create(owner=self.user, to_email='Sent@Shop.com', subject='s', body='b', status='sent')
        OutreachMessage.objects.create(owner=self.user, to_email='dry@shop.com', subject='s', body='b', status='sent',
                                       dry_run=True)
        Suppression.objects.create(owner=self.user, email='out@shop.com', reason='opt_out')
        self.assertEqual(failover.addresses('default'), {'sent@shop.com': 'contacted', 'out@shop.com': 'opt_out'})
        self.assertEqual(failover._copy({'a@b.com': 'contacted'}, 'default'), 1)  # pylint: disable=protected-access
        self.assertEqual(failover._copy({'a@b.com': 'contacted'}, 'default'), 1)  # pylint: disable=protected-access
        self.assertEqual(ContactBlock.objects.count(), 1)

    @override_settings(ON_BACKUP_DATABASE=True, OUTREACH_DRY_RUN=True)
    def test_backup_without_the_list_sends_nothing(self):
        self.assertEqual(services.process_queue(), 'on-backup-database-without-do-not-contact-list')
        ContactBlock.objects.create(email='x@y.com', reason='contacted')
        self.assertFalse(failover.backup_has_no_list())

    def test_sync_needs_a_backup(self):
        self.assertEqual(failover.sync(), 'no backup database')
        with override_settings(ON_BACKUP_DATABASE=True):
            self.assertEqual(failover.sync(), 'skipped (on backup)')

    @patch('outreach.failover._copy', return_value=3)
    @patch('outreach.failover.addresses', return_value={'a@b.com': 'contacted'})
    @patch('outreach.failover.connections')
    def test_sync_runs_once_a_day(self, _conns, _addresses, copy):
        with override_settings(DATABASES={'default': {}, 'backup': {}}):
            self.assertEqual(failover.sync(), 'synced 3 to backup, 3 from backup')
            self.assertEqual(failover.sync(), 'not due')
        self.assertEqual(copy.call_count, 2)


@override_settings(ON_BACKUP_DATABASE=True, RESEND_API_KEY='re_test', OUTREACH_FIRST_SEND_DATE='2026-11-14')
class RebuildFromResendTests(TestCase):
    PAGES = [
        {'has_more': True, 'data': [
            {'id': 'b', 'to': ['Joe <Joe@Shop.com>'], 'created_at': '2026-12-01 10:00:00+00', 'last_event': 'delivered'}]},
        {'has_more': False, 'data': [
            {'id': 'a', 'to': ['dead@shop.com'], 'created_at': '2026-11-14T09:00:00Z', 'last_event': 'bounced'}]},
    ]

    def rebuild(self, pages, status=200):
        answers = [MagicMock(status_code=status, text='no', json=MagicMock(return_value=page)) for page in pages]
        with patch('outreach.resend_client.requests.get', side_effect=answers) as get, \
                patch('outreach.resend_client.time.sleep'):
            return failover.rebuild_from_resend(), get

    def test_every_page_is_read_and_the_queue_opens(self):
        result, get = self.rebuild(self.PAGES)
        self.assertTrue(result.startswith('rebuilt: 2 addresses since 2026-11-14'))
        self.assertEqual(get.call_args.kwargs['params']['after'], 'b')
        self.assertEqual(dict(ContactBlock.objects.values_list('email', 'reason')),
                         {'joe@shop.com': 'contacted', 'dead@shop.com': 'bounce'})
        self.assertFalse(failover.backup_has_no_list())
        self.assertEqual(failover.rebuild_from_resend(), 'not needed')

    def test_a_gap_retires_the_leads_already_held(self):
        user = get_user_model().objects.create(username='owner', email='o@example.com')
        lead = Lead.objects.create(owner=user, email='early@shop.com', source='google-maps', is_verified=True)
        waiting = OutreachMessage.objects.create(owner=user, lead=lead, to_email=lead.email, subject='s', body='b',
                                                 status='queued')
        result, _ = self.rebuild([{**self.PAGES[0], 'has_more': False}])
        self.assertIn('gap before 2026-12-01: 1 waiting emails cancelled', result)
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, 'cancelled')
        self.assertTrue(failover.blocked('early@shop.com'))
        self.assertTrue(failover.blocked('joe@shop.com'))
        self.assertFalse(failover.blocked('new@shop.com'))

    def test_backup_hunts_from_the_other_half_of_the_list(self):
        user = get_user_model().objects.create(username='owner', email='o@example.com')
        places = [('a', '1'), ('b', '2'), ('c', '3'), ('d', '4')]
        with patch('outreach.autopilot.grid', return_value=places):
            self.assertEqual(autopilot.next_target(user), ('c', '3'))
            with override_settings(ON_BACKUP_DATABASE=False):
                self.assertEqual(autopilot.next_target(user), ('a', '1'))

    def test_a_refused_or_partial_list_is_never_used(self):
        result, _ = self.rebuild(self.PAGES, status=401)
        self.assertIn('sending stays off', result)
        self.assertIn('401', result)
        self.assertTrue(failover.backup_has_no_list())
