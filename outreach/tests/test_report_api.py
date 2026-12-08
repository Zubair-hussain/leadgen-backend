import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from outreach.models import ReportSubscriber

URL = '/api/outreach/report-subscribers/'
AUTH = {'HTTP_AUTHORIZATION': 'Bearer s3cret'}


@override_settings(CRON_SECRET='s3cret', OUTREACH_AUTOPILOT_OWNER='owner')
class ReportSubscriberApiTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user(username='owner', email='owner@example.com', password='pw')

    def post(self, body, **extra):
        return self.client.post(URL, json.dumps(body), content_type='application/json', **(extra or AUTH))

    def test_needs_the_secret(self):
        self.assertEqual(self.client.get(URL).status_code, 401)
        self.assertEqual(self.post({'email': 'a@b.com'}, HTTP_AUTHORIZATION='Bearer nope').status_code, 401)
        with override_settings(CRON_SECRET=''):
            self.assertEqual(self.client.get(URL, **AUTH).status_code, 503)

    @patch('outreach.report_api.audit.is_public_site', return_value=True)
    @patch('leads.services.EmailVerifier.verify_domain', return_value=True)
    def test_add_list_stop_and_restart(self, _mx, _public):
        added = self.post({'email': 'Owner@Shop.com', 'site': 'https://shop.com', 'name': 'Joe', 'business': 'Joes'})
        self.assertEqual(added.status_code, 201)
        self.assertEqual(added.json()['email'], 'owner@shop.com')
        self.assertTrue(added.json()['created'])
        self.assertFalse(added.json()['confirmed'])  # a sign-up must confirm before any report
        listing = self.client.get(URL, **AUTH).json()['subscribers']
        self.assertEqual([(s['email'], s['active']) for s in listing], [('owner@shop.com', True)])
        stopped = self.post({'email': 'owner@shop.com', 'site': 'https://shop.com', 'active': False})
        self.assertFalse(stopped.json()['active'])
        self.assertFalse(stopped.json()['created'])
        again = self.post({'email': 'owner@shop.com', 'site': 'https://shop.com', 'name': 'Joe Smith'})
        self.assertTrue(again.json()['active'])
        self.assertEqual(ReportSubscriber.objects.get().contact_name, 'Joe Smith')
        self.assertEqual(ReportSubscriber.objects.count(), 1)

    @patch('outreach.report_api.audit.is_public_site', return_value=True)
    def test_bad_input_is_refused(self, _public):
        self.assertEqual(self.post({'email': 'not-an-email', 'site': 'https://shop.com'}).status_code, 400)
        with patch('leads.services.EmailVerifier.verify_domain', return_value=True):
            self.assertEqual(self.post({'email': 'a@shop.com', 'site': 'ftp://shop.com'}).status_code, 400)
            self.assertEqual(self.post({'email': 'a@shop.com', 'site': ''}).status_code, 400)
        self.assertEqual(self.client.post(URL, 'not json', content_type='application/json', **AUTH).status_code, 400)

    @patch('leads.services.EmailVerifier.verify_domain', return_value=True)
    def test_internal_addresses_are_never_accepted_as_a_site(self, _mx):
        with patch('outreach.report_api.audit._is_safe', return_value=False):
            self.assertEqual(self.post({'email': 'a@shop.com', 'site': 'http://localhost:8000'}).status_code, 400)
