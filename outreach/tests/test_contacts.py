from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from leads.models import Lead
from outreach import ai, contacts, report
from outreach.models import LeadEnrichment, LeadResearch, OutreachMessage
from outreach.tests.test_sequence import GOOD_BODY, GOOD_SUBJECT

HOME = '<html><body><nav><a href="/about">About us</a> <a href="/contact">Contact</a></nav><p>Welcome</p></body></html>'
ABOUT = '<html><body><h2>Meet the team</h2><p>Owner: Joe Smith. Joe started the business in 2009.</p></body></html>'
CONTACT = '<html><body>Write to joe@joesplumbing.com or info@joesplumbing.com</body></html>'
SITE = {'https://joesplumbing.com': HOME, 'https://joesplumbing.com/about': ABOUT,
        'https://joesplumbing.com/contact': CONTACT}


def serve(mapping):
    return lambda self, url: mapping.get(url, '')


class NameFinderTests(TestCase):
    def test_names_next_to_an_explicit_title(self):
        self.assertEqual(contacts.names_from_text('Owner: Joe Smith started this')[0], ('Joe Smith', 'owner', 'high'))
        self.assertEqual(contacts.names_from_text('Maria Lopez, Founder of the firm')[0][0], 'Maria Lopez')
        self.assertEqual(contacts.names_from_text('Founded by Dan Brooks in 1999')[0][0], 'Dan Brooks')
        self.assertEqual(contacts.names_from_text('Principal Broker - Ann Lee runs it')[0][0], 'Ann Lee')

    def test_page_furniture_is_never_a_name(self):
        for junk in ('Owner: Contact Us', 'Real Estate, Founder', 'Our Team, Director', 'Dallas Texas, Owner'):
            self.assertEqual(contacts.names_from_text(junk), [], junk)

    def test_the_business_name_is_not_a_person(self):
        self.assertEqual(contacts.names_from_text('Owner: Joes Plumbing', business='Joes Plumbing'), [])

    def test_a_lower_title_is_low_confidence(self):
        self.assertEqual(contacts.names_from_text('Manager: Amy Jones')[0][2], 'low')

    def test_structured_data_founder_is_high_confidence(self):
        html = ('<script type="application/ld+json">{"@type":"LocalBusiness","founder":'
                '{"@type":"Person","name":"Rita Okafor"}}</script>')
        self.assertEqual(contacts.names_from_json_ld(html)[0], ('Rita Okafor', 'founder', 'high'))

    def test_address_kinds(self):
        self.assertEqual(contacts.kind_of('info@x.com', 'Joe Smith'), 'role')
        self.assertEqual(contacts.kind_of('joe@x.com', 'Joe Smith'), 'owner')
        self.assertEqual(contacts.kind_of('jsmith@x.com', 'Joe Smith'), 'owner')
        self.assertEqual(contacts.kind_of('joe.smith@x.com', 'Joe Smith'), 'owner')
        self.assertEqual(contacts.kind_of('sarah@x.com', 'Joe Smith'), 'person')


@override_settings(OUTREACH_CONTACT_SEARCH=True)
@patch('leads.services.EmailVerifier.verify_domain', return_value=True)
class EnrichmentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='u', password='pw')
        self.lead = Lead.objects.create(owner=self.user, email='info@joesplumbing.com', source='google-maps',
                                        category='Plumbers', location='Austin, TX', country='US',
                                        link='https://joesplumbing.com', is_verified=True,
                                        problem_statement='Local business: Joes Plumbing. x')

    def test_owner_and_own_address_are_read_from_their_site(self, _mx):
        with patch('leads.services.LeadGenerator._fetch_page', serve(SITE)):
            found = contacts.enrich(self.lead)
        self.assertEqual((found.contact_name, found.confidence), ('Joe Smith', 'high'))
        self.assertEqual(found.best_email, 'joe@joesplumbing.com')
        self.assertEqual({e['email']: e['kind'] for e in found.emails},
                         {'joe@joesplumbing.com': 'owner', 'info@joesplumbing.com': 'role'})
        self.assertEqual(contacts.first_name(self.lead), 'Joe')
        self.assertEqual(contacts.best_email(self.lead), 'joe@joesplumbing.com')
        self.assertEqual(contacts.verified_contact(self.lead)['published_on'], 'https://joesplumbing.com/about')

    def test_read_once_then_cached(self, _mx):
        with patch('leads.services.LeadGenerator._fetch_page', serve(SITE)):
            contacts.enrich(self.lead)
        with patch('leads.services.LeadGenerator._fetch_page', side_effect=AssertionError('fetched again')):
            self.assertEqual(contacts.enrich(self.lead).contact_name, 'Joe Smith')
        LeadEnrichment.objects.update(checked_at=timezone.now() - timedelta(days=40))
        with patch('leads.services.LeadGenerator._fetch_page', serve({'https://joesplumbing.com': HOME})):
            self.assertEqual(contacts.enrich(self.lead).contact_name, '')  # re-read after 30 days

    def test_a_low_confidence_name_is_never_used_to_greet(self, _mx):
        site = {'https://joesplumbing.com': '<a href="/about">About</a>', 'https://joesplumbing.com/about':
                '<p>Manager: Amy Jones</p><p>info@joesplumbing.com</p>'}
        with patch('leads.services.LeadGenerator._fetch_page', serve(site)):
            found = contacts.enrich(self.lead)
        self.assertEqual(found.contact_name, '')
        self.assertEqual(contacts.first_name(self.lead), '')
        self.assertEqual(contacts.best_email(self.lead), 'info@joesplumbing.com')  # nothing better published

    def test_no_guessing_when_the_site_publishes_no_owner_address(self, _mx):
        site = {'https://joesplumbing.com': '<a href="/about">About</a>', 'https://joesplumbing.com/about':
                '<p>Owner: Joe Smith</p><p>info@joesplumbing.com</p>'}
        with patch('leads.services.LeadGenerator._fetch_page', serve(site)):
            found = contacts.enrich(self.lead)
        self.assertEqual(found.contact_name, 'Joe Smith')
        self.assertEqual(found.best_email, '')  # joe@ is NOT invented from the name
        self.assertEqual(contacts.best_email(self.lead), 'info@joesplumbing.com')

    def test_social_only_business_is_left_alone(self, _mx):
        self.lead.link = 'https://facebook.com/joes'
        self.assertIsNone(contacts.enrich(self.lead))

    def test_another_business_address_on_the_page_is_ignored(self, _mx):
        site = {'https://joesplumbing.com': '<p>Owner: Joe Smith</p> joe@someotherfirm.com'}
        with patch('leads.services.LeadGenerator._fetch_page', serve(site)):
            self.assertEqual(contacts.enrich(self.lead).best_email, '')


class UsingTheContactTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='u', password='pw')
        self.lead = Lead.objects.create(owner=self.user, email='info@joesplumbing.com', source='google-maps',
                                        category='Plumbers', location='Austin, TX', country='US',
                                        link='https://joesplumbing.com', is_verified=True)
        LeadEnrichment.objects.create(lead=self.lead, contact_name='Joe Smith', contact_title='owner',
                                      confidence='high', best_email='joe@joesplumbing.com',
                                      source_url='https://joesplumbing.com/about')

    @patch('outreach.ai.research_prompt_parts', return_value=('', '"Hi Joes Plumbing team,"'))
    def test_greeting_uses_the_owners_first_name(self, _research):
        seen = []

        def fake(prompt, **_kwargs):
            seen.append(prompt)
            return {'subject': GOOD_SUBJECT, 'body': GOOD_BODY}
        with patch('outreach.ai.audit_prompt_part', return_value=('', False)), \
                patch('outreach.ai.gemini.generate', side_effect=fake):
            ai.write_draft_text(self.lead)
        self.assertIn('Start with "Hi Joe,"', seen[0])

    @patch('leads.services.EmailVerifier.verify_domain', return_value=True)
    @patch('outreach.ai.write_draft_text', return_value=(GOOD_SUBJECT, GOOD_BODY))
    def test_the_email_is_addressed_to_the_owners_own_address(self, _write, _mx):
        created, _skipped = ai.write_drafts(self.user, [self.lead])
        self.assertEqual(created[0].to_email, 'joe@joesplumbing.com')

    @override_settings(GEMINI_API_KEY='k')
    def test_the_reviewer_is_told_the_name_is_real(self):
        message = OutreachMessage.objects.create(owner=self.user, lead=self.lead, to_email='joe@joesplumbing.com',
                                                 subject='s', body='Hi Joe')
        seen = []

        def fake(prompt, **_kwargs):
            seen.append(prompt)
            return {'verdict': 'approve', 'confidence': 0.99, 'issues': []}
        with patch('outreach.ai.gemini.generate', side_effect=fake):
            ai.review_email(message)
        self.assertIn('verified_contact', seen[0])
        self.assertIn('Joe Smith', seen[0])

    def test_the_sunday_report_counts_owners_found(self):
        text = report.build(report.collect(timezone.now() + timedelta(minutes=1)))[1]
        self.assertIn('Owners found by name on their own sites: 1 of 1 checked (1 with the owner', text)
