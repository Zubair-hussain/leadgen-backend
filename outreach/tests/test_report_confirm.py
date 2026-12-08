import json
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase, override_settings

from outreach import humanizer, report_mail
from outreach.models import ReportSubscriber
from outreach.tests.test_weekly_report import REPORT

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=dt_timezone.utc)
URL = '/api/outreach/report-subscribers/'
AUTH = {'HTTP_AUTHORIZATION': 'Bearer s3cret'}


def make_sub(**extra):
    user = get_user_model().objects.get_or_create(username='owner', defaults={'email': 'owner@example.com'})[0]
    fields = {'email': 'visitor@shop.com', 'website_url': 'https://shop.com', 'contact_name': 'Joe Smith',
              'business_name': 'Joes Plumbing'}
    fields.update(extra)
    return ReportSubscriber.objects.create(owner=user, **fields)


@override_settings(**REPORT)
class ConfirmationEmailTests(TestCase):
    def test_copy_is_plain_short_and_themed(self):
        sub = make_sub()
        url = report_mail.confirm_url(sub)
        self.assertTrue(url.startswith('https://api.example.com/api/outreach/report-confirm/'))
        subject, text, html = report_mail.compose_confirmation(sub, url)
        self.assertEqual(subject, 'Confirm your weekly report for Joes Plumbing')
        self.assertEqual([f for f in humanizer.check(subject, text) if f['level'] == 'block'], [])
        self.assertIn('Hi Joe,', text)
        self.assertIn(url, text)
        self.assertIn('Nothing is sent until you confirm.', text)
        self.assertIn('Confirm the weekly report', html)
        self.assertIn('Sightline', html)
        for wrong in ('ZH', '#C8141E', 'calendly'):
            self.assertNotIn(wrong, html)

    @patch('outreach.report_mail.resend_client.requests.post')
    def test_sent_once_from_the_report_sender_and_not_again_within_six_hours(self, post):
        post.return_value = MagicMock(status_code=200, json=lambda: {'id': 'em_c'})
        sub = make_sub()
        self.assertEqual(report_mail.send_confirmation(sub, NOW), 'sent')
        payload = post.call_args.kwargs['json']
        self.assertEqual((payload['from'], payload['reply_to'], payload['to']),
                         ('Sightline <report@sightaud.com>', ['thezubairh@gmail.com'], ['visitor@shop.com']))
        self.assertNotIn('attachments', payload)
        self.assertNotIn('List-Unsubscribe', payload['headers'])
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Bearer re_report_key')
        self.assertEqual(report_mail.send_confirmation(sub, NOW + timedelta(hours=1)), 'recent')
        self.assertEqual(report_mail.send_confirmation(sub, NOW + timedelta(hours=7)), 'sent')
        self.assertEqual(post.call_count, 2)

    @override_settings(REPORT_DRY_RUN=True)
    @patch('outreach.report_mail.resend_client.requests.post')
    def test_dry_run_sends_nothing(self, post):
        self.assertEqual(report_mail.send_confirmation(make_sub(), NOW), 'dry-run')
        post.assert_not_called()

    @patch('outreach.report_mail.resend_client.requests.post')
    def test_a_confirmed_address_is_never_asked_again(self, post):
        self.assertEqual(report_mail.send_confirmation(make_sub(confirmed_at=NOW), NOW), 'already-confirmed')
        post.assert_not_called()


@override_settings(**REPORT)
class ConfirmPageTests(TestCase):
    def setUp(self):
        self.sub = make_sub()
        self.path = report_mail.confirm_url(self.sub).replace('https://api.example.com', '')

    def test_opening_the_link_only_asks_and_the_button_confirms(self):
        page = self.client.get(self.path)
        self.assertContains(page, 'Yes, send it to me')
        self.assertContains(page, 'Sightline')
        for wrong in ('ZH.', 'C8141E', 'Georgia'):
            self.assertNotContains(page, wrong)
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.confirmed_at)  # a link scanner opening it confirms nothing
        done = self.client.post(self.path)
        self.assertContains(done, 'Thank you.')
        self.sub.refresh_from_db()
        self.assertIsNotNone(self.sub.confirmed_at)
        self.assertContains(self.client.get(self.path), 'Thank you.')

    def test_forged_and_expired_links(self):
        self.assertEqual(self.client.post('/api/outreach/report-confirm/forged/').status_code, 400)
        token = signing.dumps({'sub': self.sub.pk}, salt='report-confirm')
        self.assertEqual(self.client.get(f'/api/outreach/report-confirm/{token}/').status_code, 200)
        with patch('outreach.report_mail.CONFIRM_DAYS', -1):  # every token is older than the allowed age
            self.assertEqual(self.client.post(f'/api/outreach/report-confirm/{token}/').status_code, 400)
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.confirmed_at)

    def test_the_unsubscribe_page_has_the_same_look(self):
        path = report_mail.unsubscribe_url(self.sub).replace('https://api.example.com', '')
        page = self.client.get(path)
        self.assertContains(page, 'Unsubscribe</button>')
        self.assertContains(page, 'Sightline')
        self.assertNotContains(page, 'ZH.')
        self.assertContains(self.client.post(path), 'You are unsubscribed')


@override_settings(**REPORT)
class ReportsWaitForConfirmationTests(TestCase):
    def test_no_report_before_the_address_owner_confirms(self):
        sub = make_sub()
        self.assertFalse(report_mail.is_due(sub, NOW))
        with patch('outreach.report_mail.send_report') as send:
            self.assertEqual(report_mail.send_due(NOW), 'no-subscribers')
            send.assert_not_called()
        ReportSubscriber.objects.filter(pk=sub.pk).update(confirmed_at=NOW)
        sub.refresh_from_db()
        self.assertTrue(report_mail.is_due(sub, NOW))


@override_settings(**REPORT, CRON_SECRET='s3cret', OUTREACH_AUTOPILOT_OWNER='owner')
class ApiConfirmationTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user(username='owner', email='owner@example.com', password='pw')

    def post(self, body):
        return self.client.post(URL, json.dumps(body), content_type='application/json', **AUTH)

    @patch('outreach.report_mail.resend_client.requests.post')
    @patch('outreach.report_api.audit.is_public_site', return_value=True)
    @patch('leads.services.EmailVerifier.verify_domain', return_value=True)
    def test_a_public_sign_up_gets_a_confirmation_and_no_report(self, _mx, _public, post):
        post.return_value = MagicMock(status_code=200, json=lambda: {'id': 'em_x'})
        out = self.post({'email': 'visitor@shop.com', 'site': 'https://shop.com', 'name': 'Joe'}).json()
        self.assertEqual((out['confirmed'], out['confirmation']), (False, 'sent'))
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs['json']['subject'], 'Confirm your weekly report for shop.com')
        again = self.post({'email': 'visitor@shop.com', 'site': 'https://shop.com', 'name': 'Joe'}).json()
        self.assertEqual(again['confirmation'], 'recent')  # repeated sign-ups cannot spam an address
        self.assertEqual(post.call_count, 1)

    @patch('outreach.report_mail.resend_client.requests.post')
    @patch('outreach.report_api.audit.is_public_site', return_value=True)
    @patch('leads.services.EmailVerifier.verify_domain', return_value=True)
    def test_you_can_vouch_for_an_address_yourself(self, _mx, _public, post):
        out = self.post({'email': 'me@shop.com', 'site': 'https://shop.com', 'confirmed': True}).json()
        self.assertEqual((out['confirmed'], out['confirmation']), (True, 'not-needed'))
        post.assert_not_called()
        self.assertIsNotNone(ReportSubscriber.objects.get().confirmed_at)

    @patch('outreach.report_api.audit.is_public_site', return_value=True)
    @patch('leads.services.EmailVerifier.verify_domain', return_value=True)
    def test_a_string_saying_true_is_not_a_vouch(self, _mx, _public):
        out = self.post({'email': 'x@shop.com', 'site': 'https://shop.com', 'confirmed': 'true'}).json()
        self.assertFalse(out['confirmed'])
