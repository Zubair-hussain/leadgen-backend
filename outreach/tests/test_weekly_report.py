import base64
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from outreach import humanizer, report_mail, report_pdf, resend_client
from outreach.models import ReportSubscriber
from outreach.tests.test_audit import BAD_HTML, GOOD_HEADERS, GOOD_HTML, run_audit

MONDAY_10 = datetime(2026, 12, 7, 10, 0, tzinfo=dt_timezone.utc)
TUESDAY_10 = MONDAY_10 + timedelta(days=1)
MONDAY_03 = MONDAY_10 - timedelta(hours=7)

REPORT = {'REPORT_RESEND_API_KEY': 're_report_key', 'REPORT_FROM_EMAIL': 'report@sightaud.com',
          'REPORT_FROM_NAME': 'Sightline', 'REPORT_REPLY_TO': 'thezubairh@gmail.com', 'REPORT_DRY_RUN': False,
          'REPORT_SEND_WEEKDAY': 0, 'REPORT_SEND_HOUR': 9, 'REPORT_SEND_TIMEZONE': 'UTC', 'REPORT_PER_RUN': 3,
          'OUTREACH_REVIEW_BASE_URL': 'https://api.example.com', 'OUTREACH_PUBLIC_URL': '',
          'OUTREACH_RESEND_UNUSED': True, 'RESEND_API_KEY': 're_cold_key'}


def make_sub(email='owner@shop.com', site='https://shop.com/', **extra):
    user = get_user_model().objects.get_or_create(username='u', defaults={'email': 'u@example.com'})[0]
    fields = {'contact_name': 'Joe Smith', 'business_name': 'Joes Plumbing',
              'confirmed_at': MONDAY_10 - timedelta(days=30)}
    fields.update(extra)
    return ReportSubscriber.objects.create(owner=user, email=email, website_url=site, **fields)


def bad():
    return run_audit(BAD_HTML, {})


def good():
    return run_audit(GOOD_HTML, GOOD_HEADERS)


@override_settings(**REPORT)
class WeeklyViewTests(TestCase):
    def test_first_report_lists_everything_as_found_and_sets_the_baseline(self):
        sub = make_sub()
        view = report_mail.weekly_view(sub, bad(), MONDAY_10)
        self.assertTrue(view['first'])
        self.assertGreater(len(view['new']), 4)
        self.assertEqual((view['fixed'], view['open']), ([], []))
        self.assertIn('starting point', view['trend'])
        self.assertEqual(view['week_ending'], '07 Dec 2026')

    def test_later_reports_split_new_fixed_and_still_open(self):
        data = bad()
        problems = [c['id'] for cat in data['categories'].values() for c in cat['checks'] if c['status'] != 'pass']
        sub = make_sub(last_sent_at=MONDAY_10 - timedelta(days=7), last_score=data['score'] - 6,
                       last_open_ids=problems[:-1] + ['gone-since-last-week'])
        view = report_mail.weekly_view(sub, data, MONDAY_10)
        self.assertEqual([c['id'] for c in view['new']], [problems[-1]])
        self.assertEqual(len(view['open']), len(problems) - 1)
        self.assertEqual(view['trend'], f"up 6 points from {data['score'] - 6} last week")
        self.assertEqual(report_mail.weekly_view(make_sub('b@shop.com', 'https://b.com', last_sent_at=MONDAY_10,
                                                          last_score=data['score']), data)['trend'],
                         'the same as last week')

    def test_a_check_that_now_passes_is_reported_fixed(self):
        data = good()
        sub = make_sub(last_sent_at=MONDAY_10 - timedelta(days=7), last_score=70, last_open_ids=['viewport', 'title'])
        view = report_mail.weekly_view(sub, data, MONDAY_10)
        self.assertEqual(len(view['fixed']), 2)
        self.assertIn('down', report_mail.weekly_view(make_sub('c@shop.com', 'https://c.com', last_sent_at=MONDAY_10,
                                                               last_score=100), bad())['trend'])

    def test_an_amber_speed_reading_is_not_announced_as_news(self):
        data = good()
        data['categories']['Speed']['checks'][0].update(status='warn', title='Server starts answering quickly')
        view = report_mail.weekly_view(make_sub(), data, MONDAY_10)
        self.assertEqual(view['new'], [])


@override_settings(**REPORT)
class EmailCopyTests(TestCase):
    def test_subjects_and_body_are_plain_and_pass_the_humanizer(self):
        data = bad()
        cases = [make_sub(), make_sub('b@shop.com', 'https://b.com', last_sent_at=MONDAY_10 - timedelta(days=7),
                                      last_score=50, last_open_ids=['title']),
                 make_sub('c@shop.com', 'https://c.com', last_sent_at=MONDAY_10 - timedelta(days=7), last_score=90,
                          last_open_ids=[c['id'] for cat in data['categories'].values() for c in cat['checks']
                                         if c['status'] != 'pass'])]
        subjects = []
        for sub in cases:
            view = report_mail.weekly_view(sub, data, MONDAY_10)
            subject, text, html = report_mail.compose(view, sub, 'https://api.example.com/u/')
            subjects.append(subject)
            self.assertEqual([f for f in humanizer.check(subject, text) if f['level'] == 'block'], [], subject)
            for leftover in ('{', '}', 'None'):
                self.assertNotIn(leftover, subject + text)
            self.assertIn('Hi Joe,', text)
            self.assertIn('Unsubscribe with one click: https://api.example.com/u/', text)
            self.assertIn('Reply to this email', text)
            self.assertIn('Sightline', html)
            self.assertNotIn('ZH', html)  # the Sightline look, not the portfolio
            self.assertNotIn('calendly', html)
            self.assertNotIn('#C8141E', html)
            self.assertIn('Unsubscribe with one click</a>', html)
        self.assertIn('first weekly report', subjects[0])
        self.assertRegex(subjects[1], r'new issue(s)? this week')
        self.assertIn('weekly report: ', subjects[2])

    def test_one_new_issue_is_singular_and_the_first_report_does_not_contradict_itself(self):
        sub = make_sub(last_sent_at=MONDAY_10 - timedelta(days=7), last_score=95, last_open_ids=[])
        data = good()
        data['categories']['Security']['checks'][0].update(status='fail')
        subject, text, _ = report_mail.compose(report_mail.weekly_view(sub, data, MONDAY_10), sub)
        self.assertIn('1 new issue this week', subject)
        first_sub = make_sub('d@shop.com', 'https://d.com')
        _, first_text, _ = report_mail.compose(report_mail.weekly_view(first_sub, bad(), MONDAY_10), first_sub)
        self.assertIn('Found in this first check', first_text)
        self.assertNotIn('Still open', first_text)
        self.assertIn('Start with', first_text)

    def test_the_recipient_without_a_name_is_greeted_plainly(self):
        sub = make_sub(contact_name='')
        text = report_mail.compose(report_mail.weekly_view(sub, good(), MONDAY_10), sub)[1]
        self.assertTrue(text.startswith('Hi there,'))


class PdfTests(TestCase):
    @override_settings(**REPORT)
    def test_pdf_is_small_branded_and_survives_odd_characters(self):
        sub = make_sub(business_name='Café “Noël” — 中文')
        data = bad()
        view = report_mail.weekly_view(sub, data, MONDAY_10)
        pdf = report_pdf.build_pdf(view)
        self.assertTrue(pdf.startswith(b'%PDF'))
        self.assertLess(len(pdf), 150_000)
        self.assertGreater(len(pdf), 3_000)

    def test_clean_maps_symbols_and_replaces_the_unsupported(self):
        self.assertEqual(report_pdf.clean('a → b — “c”'), 'a -> b - "c"')
        self.assertEqual(report_pdf.clean('中'), '?')


@override_settings(**REPORT)
class SendingTests(TestCase):
    def setUp(self):
        self.sub = make_sub()
        self.bad_data, self.good_data = bad(), good()  # built before any test patches the audit

    @patch('outreach.report_mail.resend_client.requests.post')
    @patch('outreach.report_mail.audit.website_audit')
    def test_the_report_goes_out_from_its_own_sender_with_the_pdf(self, audited, post):
        audited.return_value = self.bad_data
        post.return_value = MagicMock(status_code=200, json=lambda: {'id': 'em_1'})
        self.assertEqual(report_mail.send_report(self.sub, MONDAY_10), 'sent')
        call = post.call_args
        payload = call.kwargs['json']
        self.assertEqual(payload['from'], 'Sightline <report@sightaud.com>')
        self.assertEqual(payload['to'], ['owner@shop.com'])
        self.assertEqual(payload['reply_to'], ['thezubairh@gmail.com'])
        self.assertEqual(call.kwargs['headers']['Authorization'], 'Bearer re_report_key')  # not the cold-email key
        self.assertTrue(payload['headers']['Message-ID'].endswith('@sightaud.com>'))
        self.assertEqual(payload['headers']['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')
        self.assertIn('/api/outreach/report-unsubscribe/', payload['headers']['List-Unsubscribe'])
        self.assertIn('thezubairh@gmail.com', payload['headers']['List-Unsubscribe'])
        attachment = payload['attachments'][0]
        self.assertEqual(attachment['filename'], 'sightline-weekly-report-shop.com-2026-12-07.pdf')
        self.assertTrue(base64.b64decode(attachment['content']).startswith(b'%PDF'))
        self.assertIn('Hi Joe,', payload['text'])
        self.assertIn('<html', payload['html'])
        self.sub.refresh_from_db()
        self.assertEqual((self.sub.last_status, self.sub.last_score), ('sent', self.bad_data['score']))
        self.assertTrue(self.sub.last_open_ids)
        self.assertEqual(self.sub.last_sent_at, MONDAY_10)

    @override_settings(REPORT_DRY_RUN=True)
    @patch('outreach.report_mail.resend_client.requests.post')
    @patch('outreach.report_mail.audit.website_audit')
    def test_dry_run_builds_everything_and_sends_nothing(self, audited, post):
        audited.return_value = self.bad_data
        self.assertEqual(report_mail.send_report(self.sub, MONDAY_10), 'dry-run')
        post.assert_not_called()
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.last_sent_at)  # the baseline is kept for the real first report
        self.assertTrue(self.sub.last_status.startswith('dry run ok'))

    @patch('outreach.report_mail.audit.website_audit', side_effect=requests.ConnectionError('down'))
    @patch('outreach.report_mail.resend_client.requests.post')
    def test_an_unreadable_site_sends_no_false_alarm(self, post, _audit):
        self.assertEqual(report_mail.send_report(self.sub, MONDAY_10), 'site-unreachable')
        post.assert_not_called()
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.last_sent_at)
        self.assertIn('will retry', self.sub.last_status)

    @patch('outreach.report_mail.audit.website_audit')
    @patch('outreach.report_mail.resend_client.requests.post')
    def test_a_refused_send_is_recorded_not_raised(self, post, audited):
        audited.return_value = self.good_data
        post.return_value = MagicMock(status_code=403, json=lambda: {'message': 'domain not verified'})
        self.assertEqual(report_mail.send_report(self.sub, MONDAY_10), 'failed')
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.last_sent_at)
        self.assertIn('domain not verified', self.sub.last_status)

    @patch('outreach.report_mail.audit.website_audit')
    @patch('outreach.report_mail.resend_client.requests.post')
    def test_a_sample_goes_to_one_address_and_touches_no_subscriber(self, post, audited):
        audited.return_value = self.good_data
        post.return_value = MagicMock(status_code=200, json=lambda: {'id': 'em_2'})
        subject, size = report_mail.send_sample('thezubairh@gmail.com', 'https://shop.com', 'Zubair', MONDAY_10)
        self.assertGreater(size, 1000)
        self.assertTrue(post.call_args.kwargs['json']['subject'].startswith('[TEST] '))
        self.assertEqual(post.call_args.kwargs['json']['to'], ['thezubairh@gmail.com'])
        self.sub.refresh_from_db()
        self.assertIsNone(self.sub.last_sent_at)
        self.assertIn('first weekly report', subject)

    def test_the_cold_email_sender_is_unchanged(self):
        with override_settings(OUTREACH_FROM_EMAIL='hello@zubairhussain.xyz', OUTREACH_FROM_NAME='Zubair Hussain',
                               OUTREACH_REPLY_TO='me@gmail.com'):
            payload = resend_client.build_payload('a@b.com', 's', 'body')
        self.assertEqual(payload['from'], 'Zubair Hussain <hello@zubairhussain.xyz>')
        self.assertEqual(payload['reply_to'], ['me@gmail.com'])
        self.assertNotIn('attachments', payload)


@override_settings(**REPORT)
class ScheduleTests(TestCase):
    def test_nothing_without_subscribers_or_without_a_key(self):
        self.assertEqual(report_mail.send_due(MONDAY_10), 'no-subscribers')
        make_sub()
        with override_settings(REPORT_RESEND_API_KEY=''):
            self.assertEqual(report_mail.send_due(MONDAY_10), 'not-configured')

    @patch('outreach.report_mail.send_report', return_value='sent')
    def test_a_first_report_goes_out_soon_but_only_in_working_hours(self, send):
        sub = make_sub()
        self.assertEqual(report_mail.send_due(TUESDAY_10), '1 sent')  # not Monday, but first reports do not wait
        send.assert_called_once()
        ReportSubscriber.objects.filter(pk=sub.pk).update(last_attempt_at=None)
        send.reset_mock()
        night = TUESDAY_10.replace(hour=2)
        self.assertEqual(report_mail.send_due(night), 'nothing-due')
        send.assert_not_called()

    @patch('outreach.report_mail.send_report', return_value='sent')
    def test_the_weekly_report_waits_for_monday_morning_and_for_a_full_week(self, send):
        make_sub(last_sent_at=MONDAY_10 - timedelta(days=7))
        self.assertEqual(report_mail.send_due(TUESDAY_10), 'nothing-due')
        self.assertEqual(report_mail.send_due(MONDAY_03), 'nothing-due')
        self.assertEqual(report_mail.send_due(MONDAY_10), '1 sent')
        make_sub('b@shop.com', 'https://b.com', last_sent_at=MONDAY_10 - timedelta(days=2))
        send.reset_mock()
        self.assertEqual(report_mail.send_due(MONDAY_10 + timedelta(minutes=10)), 'nothing-due')  # sent two days ago

    @patch('outreach.report_mail.send_report', return_value='sent')
    def test_two_overlapping_scheduler_calls_never_send_twice(self, send):
        make_sub(last_sent_at=MONDAY_10 - timedelta(days=7))
        report_mail.send_due(MONDAY_10)
        report_mail.send_due(MONDAY_10 + timedelta(minutes=1))
        send.assert_called_once()

    @patch('outreach.report_mail.send_report', return_value='sent')
    def test_inactive_and_unsubscribed_people_are_skipped_and_the_run_is_capped(self, send):
        make_sub('off@shop.com', 'https://off.com', is_active=False)
        for i in range(5):
            make_sub(f's{i}@shop.com', f'https://s{i}.com', last_sent_at=MONDAY_10 - timedelta(days=8))
        self.assertEqual(report_mail.send_due(MONDAY_10), '3 sent')
        self.assertEqual(send.call_count, 3)


@override_settings(**REPORT)
class UnsubscribeTests(TestCase):
    def setUp(self):
        self.sub = make_sub()
        self.path = report_mail.unsubscribe_url(self.sub).replace('https://api.example.com', '')

    def test_opening_the_link_only_confirms_and_the_post_stops_the_reports(self):
        self.assertContains(self.client.get(self.path), 'Unsubscribe</button>')
        self.sub.refresh_from_db()
        self.assertTrue(self.sub.is_active)
        self.assertContains(self.client.post(self.path), 'will not get any more weekly reports')
        self.sub.refresh_from_db()
        self.assertFalse(self.sub.is_active)
        self.assertIsNotNone(self.sub.unsubscribed_at)
        self.assertContains(self.client.get(self.path), 'will not get any more weekly reports')
        self.assertEqual(report_mail.send_due(MONDAY_10), 'no-subscribers')

    def test_a_forged_link_is_refused(self):
        self.assertEqual(self.client.post('/api/outreach/report-unsubscribe/forged/').status_code, 400)

    def test_no_link_without_a_public_https_address(self):
        with override_settings(OUTREACH_REVIEW_BASE_URL='http://localhost:8000'):
            self.assertEqual(report_mail.unsubscribe_url(self.sub), '')
