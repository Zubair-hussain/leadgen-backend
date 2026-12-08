"""Add, list and stop weekly-report subscribers: /api/outreach/report-subscribers/ (secret required).

Only people you add here are ever emailed, so there is no public sign-up that someone could use to send reports
to a stranger. Protected by the same bearer secret as the scheduler (CRON_SECRET).

  POST {"email": "owner@shop.com", "site": "https://shop.com", "name": "Joe Smith", "business": "Joes Plumbing"}
       adds the subscriber (or updates and re-activates it); {"active": false} stops the reports.
  GET  lists subscribers and the status of their last report.
"""
import json
from urllib.parse import urlparse

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from leads.services import EmailVerifier

from . import audit, autopilot, cron, report_mail
from .models import ReportSubscriber


def _public_site(url):
    parsed = urlparse(url)
    return parsed.scheme in ('http', 'https') and bool(parsed.hostname) and audit.is_public_site(url)


def _row(sub):
    return {'id': sub.pk, 'email': sub.email, 'site': sub.website_url, 'name': sub.contact_name,
            'business': sub.business_name, 'active': sub.is_active, 'confirmed': sub.confirmed_at is not None,
            'last_sent_at': sub.last_sent_at.isoformat() if sub.last_sent_at else None,
            'last_score': sub.last_score, 'last_status': sub.last_status}


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def subscribers(request):
    ok = cron.authorised(request)
    if ok is None:
        return JsonResponse({'error': 'CRON_SECRET is not configured.'}, status=503)
    if not ok:
        return JsonResponse({'error': 'Unauthorized.'}, status=401)
    if request.method == 'GET':
        return JsonResponse({'subscribers': [_row(s) for s in ReportSubscriber.objects.all()[:500]]})
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'error': 'Send JSON.'}, status=400)
    email = EmailVerifier.normalize_email(body.get('email', ''))
    site = str(body.get('site', '')).strip()
    if not EmailVerifier.is_valid_email(email):
        return JsonResponse({'error': 'That is not a deliverable email address.'}, status=400)
    if not _public_site(site):
        return JsonResponse({'error': 'site must be a public http(s) address.'}, status=400)
    owner = autopilot.owner()
    if owner is None:
        return JsonResponse({'error': 'OUTREACH_AUTOPILOT_OWNER is not set.'}, status=503)
    active = bool(body.get('active', True))
    # Only you can vouch for an address ("confirmed": true). Anything else, such as the public sign-up form, gets
    # one confirmation email first, and no report is sent until the owner of the address clicks it.
    vouched = body.get('confirmed') is True
    sub, created = ReportSubscriber.objects.get_or_create(
        email=email, website_url=site,
        defaults={'owner': owner, 'contact_name': str(body.get('name', ''))[:120],
                  'business_name': str(body.get('business', ''))[:160], 'is_active': active,
                  'confirmed_at': timezone.now() if vouched else None})
    if not created:
        sub.is_active = active
        sub.unsubscribed_at = None if active else sub.unsubscribed_at
        for field, key in (('contact_name', 'name'), ('business_name', 'business')):
            if key in body:
                setattr(sub, field, str(body[key])[:160])
        if vouched and sub.confirmed_at is None:
            sub.confirmed_at = timezone.now()
        sub.save()
    confirmation = report_mail.send_confirmation(sub) if sub.is_active and sub.confirmed_at is None else 'not-needed'
    return JsonResponse({**_row(sub), 'created': created, 'confirmation': confirmation}, status=201 if created else 200)
