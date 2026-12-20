from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings

from leadgen import failover as db_failover
from leads.models import Lead
from outreach import failover, services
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
