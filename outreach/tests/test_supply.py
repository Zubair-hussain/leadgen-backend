from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from leads.models import Lead
from leads.services import EmailVerifier, LeadGenerator
from outreach import autopilot, budget, playbook, report, services
from outreach.models import HuntLog, LeadResearch, OutreachMessage
from outreach.tests.test_sequence import SMTP

MORNING = timezone.make_aware(datetime(2026, 12, 7, 5, 0), dt_timezone.utc)  # Mon 10:00 Pakistan


def make_user(name='owner'):
    return get_user_model().objects.create_user(username=name, email=name + '@example.com', password='pw')


def make_lead(user, email, link='', country='US', **extra):
    return Lead.objects.create(owner=user, email=email, source='google-maps', category='Plumbers',
                               location='Austin, TX', country=country, link=link, is_verified=True, **extra)


class FakeMessage:
    def __init__(self, step, region='US'):
        self.sequence_step, self.region = step, region


class BudgetTests(TestCase):
    def setUp(self):
        budget._cache.clear()  # pylint: disable=protected-access

    @override_settings(SERPAPI_KEY='k', OUTREACH_SERPAPI_RESERVE=20)
    @patch('outreach.budget.requests.get')
    def test_serpapi_allowance_is_read_and_a_reserve_is_kept(self, get):
        get.return_value = MagicMock(json=lambda: {'total_searches_left': 40})
        self.assertEqual(budget.serpapi_left(), 40)
        self.assertTrue(budget.serpapi_ok(2))
        self.assertFalse(budget.serpapi_ok(25))
        budget.serpapi_left()
        self.assertEqual(get.call_count, 1)  # answers are cached for ten minutes

    @override_settings(APIFY_API_KEY='k', OUTREACH_APIFY_RESERVE_USD=0.3)
    @patch('outreach.budget.requests.get')
    def test_apify_dollars_left(self, get):
        get.return_value = MagicMock(json=lambda: {'data': {'limits': {'maxMonthlyUsageUsd': 5},
                                                             'current': {'monthlyUsageUsd': 4.8}}})
        self.assertAlmostEqual(budget.apify_left_usd(), 0.2)
        self.assertFalse(budget.apify_ok())

    @override_settings(SERPAPI_KEY='k')
    @patch('outreach.budget.requests.get', side_effect=requests.ConnectionError('down'))
    def test_unknown_allowance_does_not_block(self, _get):
        self.assertIsNone(budget.serpapi_left())
        self.assertTrue(budget.serpapi_ok())

    @override_settings(SERPAPI_KEY='', APIFY_API_KEY='')
    def test_no_key_means_no_budget(self):
        self.assertFalse(budget.serpapi_ok())
        self.assertFalse(budget.apify_ok())


@override_settings(OUTREACH_AUTOPILOT_ENABLED=True, OUTREACH_AUTOPILOT_OWNER='owner', OUTREACH_AUTOPILOT_TARGETS='',
                   OUTREACH_AUTOPILOT_NICHES=['plumbers', 'dentists'], OUTREACH_AUTOPILOT_CITIES=['Austin TX', 'Leeds UK'],
                   OUTREACH_AUTOPILOT_DRAFTS_PER_DAY=3, OUTREACH_AUTOPILOT_HUNTS_PER_DAY=2,
                   OUTREACH_AUTOPILOT_LEADS_PER_DAY=10)
class HuntingTests(TestCase):
    def setUp(self):
        self.user = make_user()

    def test_grid_covers_every_combination_in_a_stable_order(self):
        combos = autopilot.grid()
        self.assertEqual(len(combos), 4)
        self.assertEqual(len(set(combos)), 4)
        self.assertEqual(combos, autopilot.grid())

    @override_settings(OUTREACH_AUTOPILOT_TARGETS='cafes|Perth WA')
    def test_your_own_targets_come_first(self):
        self.assertEqual(autopilot.grid()[0], ('cafes', 'Perth WA'))
        self.assertEqual(len(autopilot.grid()), 5)

    def test_each_hunt_moves_to_the_next_target(self):
        first = autopilot.next_target(self.user)
        HuntLog.objects.create(owner=self.user, category=first[0], location=first[1], source='apify')
        self.assertNotEqual(autopilot.next_target(self.user), first)

    def test_no_hunting_when_enough_leads_are_waiting(self):
        for i in range(3):
            make_lead(self.user, f'info@shop{i}.com')
        self.assertFalse(autopilot.want_hunt(self.user, MORNING))

    def test_hunting_when_the_pool_is_low(self):
        self.assertTrue(autopilot.want_hunt(self.user, MORNING))

    def test_daily_hunt_quota(self):
        for _ in range(2):
            HuntLog.objects.create(owner=self.user, category='c', location='l', source='apify', created_at=MORNING)
        self.assertFalse(autopilot.want_hunt(self.user, MORNING))

    @override_settings(OUTREACH_AUTOPILOT_LEADS_PER_DAY=2)
    def test_daily_lead_quota(self):
        for i in range(2):
            make_lead(self.user, f'a{i}@shop{i}.com')
        Lead.objects.update(created_at=MORNING)
        OutreachMessage.objects.bulk_create([OutreachMessage(owner=self.user, lead=lead, to_email=lead.email,
                                                             subject='s', body='b') for lead in Lead.objects.all()])
        self.assertFalse(autopilot.want_hunt(self.user, MORNING))

    @patch('leads.services.LeadGenerator')
    @patch('outreach.budget.apify_ok', return_value=True)
    def test_apify_is_used_first_and_the_yield_is_logged(self, _apify, generator):
        generator.return_value.generate_leads.return_value = [{'source': 'apify-maps'}, {'source': 'apify-maps'}]
        generator.return_value.phone_only_saved = 3
        text = autopilot.hunt(self.user, MORNING)
        self.assertIn('2 new leads (apify, 3 phone-only)', text)
        self.assertTrue(generator.return_value.generate_leads.call_args.kwargs['is_professional'])
        self.assertFalse(generator.return_value.generate_leads.call_args.kwargs['use_ai_filter'])
        log = HuntLog.objects.get()
        self.assertEqual((log.source, log.saved, log.phone_only), ('apify', 2, 3))

    @patch('leads.services.LeadGenerator')
    @patch('outreach.budget.serpapi_ok', return_value=True)
    @patch('outreach.budget.apify_ok', return_value=False)
    def test_serpapi_is_the_top_up_when_apify_is_used_up(self, _apify, _serp, generator):
        generator.return_value.generate_leads.return_value = [{'source': 'google-maps'}]
        generator.return_value.phone_only_saved = 0
        autopilot.hunt(self.user, MORNING)
        self.assertFalse(generator.return_value.generate_leads.call_args.kwargs['is_professional'])
        self.assertEqual(HuntLog.objects.get().source, 'serpapi')

    @patch('leads.services.LeadGenerator')
    @patch('outreach.budget.serpapi_left', return_value=3)
    @patch('outreach.budget.apify_left_usd', return_value=0.1)
    @patch('outreach.budget.serpapi_ok', return_value=False)
    @patch('outreach.budget.apify_ok', return_value=False)
    def test_nothing_is_spent_when_both_allowances_are_used_up(self, _a, _s, _al, _sl, generator):
        self.assertTrue(autopilot.hunt(self.user, MORNING).startswith('hunt-skipped: budget used up'))
        generator.return_value.generate_leads.assert_not_called()
        self.assertEqual(HuntLog.objects.get().source, 'none')


class LeadValidityTests(TestCase):
    def test_file_names_are_not_mailboxes(self):
        for bad in ('logo@2x.png', 'icon@site.svg', 'a@b.jpg'):
            self.assertFalse(EmailVerifier.is_valid_syntax(bad), bad)

    def test_site_match(self):
        match = EmailVerifier.site_match
        self.assertEqual(match('info@shop.com', 'https://www.shop.com/'), 'site')
        self.assertEqual(match('info@mail.shop.com', 'https://shop.com'), 'site')
        self.assertEqual(match('joe@gmail.com', 'https://shop.com'), 'freemail')
        self.assertEqual(match('webdesigner@agency.com', 'https://shop.com'), '')

    @patch('leads.services.EmailVerifier.is_valid_email', return_value=True)
    def test_only_an_address_that_belongs_to_the_business_is_taken(self, _valid):
        crawler = LeadGenerator()
        emails = ['hello@webagency.com', 'joe@gmail.com', 'info@shop.com']
        self.assertEqual(crawler._first_active_email(emails, 'https://shop.com'), 'info@shop.com')  # pylint: disable=protected-access
        self.assertEqual(crawler._first_active_email(emails[:2], 'https://shop.com'), 'joe@gmail.com')  # pylint: disable=protected-access
        self.assertEqual(crawler._first_active_email(emails[:1], 'https://shop.com'), '')  # pylint: disable=protected-access

    def test_stored_leads_with_someone_elses_address_are_not_drafted(self):
        user = make_user()
        make_lead(user, 'hello@webagency.com', link='https://joesplumbing.com')
        make_lead(user, 'info@joesplumbing.com', link='https://joesplumbing.com/x')
        make_lead(user, 'joe@gmail.com', link='https://other.com')
        with override_settings(OUTREACH_AUTOPILOT_OWNER='owner'):
            emails = {lead.email for lead in autopilot.draftable_leads(user, 10)}
        self.assertEqual(emails, {'info@joesplumbing.com', 'joe@gmail.com'})


class PlacesToLeadsTests(TestCase):
    def place(self, **kwargs):
        base = {'title': 'Joes Plumbing', 'phone': '555', 'website': 'https://joesplumbing.com', 'address': 'Austin, TX',
                'rating': 4.8, 'reviews': 90, 'closed': False, 'types': ['Plumber'], 'email': ''}
        base.update(kwargs)
        return base

    @patch.object(LeadGenerator, '_extract_active_email_from_website', return_value='info@joesplumbing.com')
    def test_leads_keep_the_maps_facts_and_skip_closed_and_known_businesses(self, _read):
        user = make_user()
        make_lead(user, 'old@known.com', link='https://known.com')
        generator = LeadGenerator()
        places = [self.place(), self.place(title='Gone', website='https://gone.com', closed=True),
                  self.place(title='Known', website='https://known.com'),
                  self.place(title='No Site', website='', phone='777')]
        leads = generator._leads_from_places(places, 'plumbers', 'Austin TX', 'apify-maps')  # pylint: disable=protected-access
        self.assertEqual([lead['email'] for lead in leads], ['info@joesplumbing.com'])
        self.assertEqual(leads[0]['place']['rating'], 4.8)
        self.assertEqual([p['phone'] for p in generator.no_website], ['777'])

    @patch.object(LeadGenerator, '_extract_active_email_from_website', return_value='')
    def test_a_source_supplied_email_is_checked_not_trusted(self, _read):
        generator = LeadGenerator()
        with patch('leads.services.EmailVerifier.is_valid_email', return_value=True):
            leads = generator._leads_from_places([self.place(email='ceo@joesplumbing.com')], 'p', 'x', 'apify-maps')  # pylint: disable=protected-access
            other = generator._leads_from_places([self.place(email='x@someoneelse.com')], 'p', 'x', 'apify-maps')  # pylint: disable=protected-access
        self.assertEqual([lead['email'] for lead in leads], ['ceo@joesplumbing.com'])
        self.assertEqual(other, [])

    @patch('outreach.research.lookup', side_effect=AssertionError('a paid lookup was made'))
    @patch('leads.services.EmailVerifier.is_valid_email', return_value=True)
    def test_saved_leads_never_need_a_paid_research_lookup(self, _valid, _lookup):
        user = make_user()
        lead_dict = {'email': 'info@joesplumbing.com', 'phone': '', 'source': 'google-maps', 'location': 'Austin, TX',
                     'link': 'https://joesplumbing.com', 'problem_statement': 'Local business: Joes Plumbing. x',
                     'place': {'name': 'Joes Plumbing', 'rating': 4.8, 'reviews': 90, 'has_website': True,
                               'website': 'https://joesplumbing.com', 'website_changed': False}}
        saved = LeadGenerator()._save_leads([lead_dict], 'plumbers', owner=user)  # pylint: disable=protected-access
        lead = Lead.objects.get(pk=saved[0]['id'])
        from outreach import research
        found = research.get_research(lead)
        self.assertEqual((found.status, found.data['rating']), ('ok', 4.8))
        self.assertEqual(LeadResearch.objects.count(), 1)

    @override_settings(SERPAPI_KEY='k')
    @patch('outreach.budget.serpapi_ok', return_value=True)
    @patch.object(LeadGenerator, '_extract_active_email_from_website', return_value='info@a.com')
    def test_more_pages_are_fetched_only_while_the_budget_allows(self, _read, ok):
        client = MagicMock()
        full = {'local_results': [{'title': f't{i}', 'website': f'https://a{i}.com'} for i in range(20)]}
        client.search.side_effect = [full, {'local_results': [{'title': 'x', 'website': 'https://zz.com'}]}]
        generator = LeadGenerator()
        generator.serpapi_key = 'k'
        with patch('serpapi.Client', return_value=client):
            leads = generator.search_google_maps('plumbers', 'Austin TX', pages=3)
        self.assertEqual(client.search.call_count, 2)  # the short second page ends the search
        self.assertEqual(client.search.call_args_list[1].args[0]['start'], 20)
        self.assertEqual(len(leads), 21)
        ok.return_value = False
        client.search.reset_mock()
        client.search.side_effect = [full]
        with patch('serpapi.Client', return_value=client):
            generator.search_google_maps('plumbers', 'Dallas TX', pages=3)
        self.assertEqual(client.search.call_count, 1)  # no second page without budget


class TwentyADayTests(TestCase):
    def test_follow_ups_do_not_crowd_out_new_leads(self):
        queue = [FakeMessage(1), FakeMessage(1), FakeMessage(0)]
        with patch('outreach.compliance.message_region', side_effect=lambda m: m.region):
            self.assertEqual(services.choose_candidate(queue, ['US'], followups_today=0, followup_cap=6), queue[0])
            self.assertEqual(services.choose_candidate(queue, ['US'], followups_today=6, followup_cap=6), queue[2])
            only_followups = queue[:2]
            self.assertEqual(services.choose_candidate(only_followups, ['US'], 6, 6), queue[0])  # no slot wasted
            self.assertIsNone(services.choose_candidate(queue, ['AU'], 0, 6))

    @override_settings(OUTREACH_WARMUP_ENABLED=True, OUTREACH_WARMUP_START=8, OUTREACH_WARMUP_STEP=2,
                       OUTREACH_DAILY_MIN=20, OUTREACH_DAILY_LIMIT=20)
    def test_the_ramp_counts_from_the_date_you_raised_the_volume(self):
        today = timezone.localtime().date()
        with override_settings(OUTREACH_WARMUP_FROM=today.isoformat()):
            self.assertEqual(playbook.daily_limit(), 8)
        with override_settings(OUTREACH_WARMUP_FROM=(today - timedelta(days=3)).isoformat()):
            self.assertEqual(playbook.daily_limit(), 14)
        with override_settings(OUTREACH_WARMUP_FROM=(today - timedelta(days=30)).isoformat()):
            self.assertEqual(playbook.daily_limit(), 20)
        self.assertIsInstance(date.fromisoformat(today.isoformat()), date)

    @override_settings(OUTREACH_DRY_RUN=False, OUTREACH_SEND_TIMEZONE='UTC', OUTREACH_SEND_HOUR_START=0,
                       OUTREACH_SEND_HOUR_END=24, OUTREACH_WEEKDAYS_ONLY=False, OUTREACH_MAX_BOUNCE_RATE=0.08,
                       OUTREACH_BOUNCE_MIN_SAMPLE=25, **SMTP)
    def test_sending_pauses_when_too_many_bounce(self):
        user = make_user()
        now = timezone.now()
        for i in range(30):
            OutreachMessage.objects.create(owner=user, to_email=f'p{i}@shop.com', subject='s', body='b', status='sent',
                                           sent_at=now - timedelta(days=2), bounced_at=now if i < 4 else None)
        self.assertEqual(services.bounce_stats(now)[0], 30)
        self.assertEqual(services.process_queue(now), 'paused-bounce-rate-13%')

    def test_a_small_sample_never_pauses(self):
        user = make_user()
        now = timezone.now()
        for i in range(5):
            OutreachMessage.objects.create(owner=user, to_email=f'q{i}@shop.com', subject='s', body='b', status='sent',
                                           sent_at=now - timedelta(days=1), bounced_at=now)
        total, rate = services.bounce_stats(now)
        self.assertEqual((total, rate), (5, 1.0))
        with override_settings(OUTREACH_DRY_RUN=False, OUTREACH_SEND_TIMEZONE='UTC', OUTREACH_SEND_HOUR_START=0,
                               OUTREACH_SEND_HOUR_END=24, OUTREACH_WEEKDAYS_ONLY=False, **SMTP):
            self.assertNotIn('paused', services.process_queue(now))

    def test_the_sunday_report_shows_lead_hunts(self):
        user = make_user()
        HuntLog.objects.create(owner=user, category='plumbers', location='Austin TX', source='apify', saved=9,
                               phone_only=4)
        HuntLog.objects.create(owner=user, category='dentists', location='Leeds UK', source='serpapi', saved=5)
        text = report.build(report.collect(timezone.now() + timedelta(minutes=1)))[1]
        self.assertIn('Lead hunts this week: 2 (new leads with a real email: apify 9, serpapi 5; 4 businesses', text)
