"""The weekly website report email: a fresh check of each subscriber's site, a PDF, and a plain professional email.

Runs by itself from the scheduler (outreach.cron.tick), never by hand. For every active subscriber it waits for the
send window (Monday after REPORT_SEND_HOUR by default; a new subscriber's first report goes out within working
hours), re-checks the website, builds the PDF, and sends from report@sightaud.com with Reply-To to your Gmail.

Safe by design:
- only people you added (ReportSubscriber) are ever emailed, and every email has a one-click unsubscribe;
- REPORT_DRY_RUN=True builds everything and sends nothing (the default until you switch it off);
- a compare-and-set on last_attempt_at means two overlapping scheduler calls can never send twice;
- a site that cannot be read is skipped and retried later: no report is better than a false alarm.
"""
import base64
import logging
import zoneinfo
from datetime import timedelta
from email.utils import make_msgid

import requests
from django.conf import settings
from django.core import signing
from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from . import audit, report_pdf, resend_client
from .report_theme import THEME, score_color
from .models import ReportSubscriber

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- the copy: edit the wording here
SUBJECT_NEW = '{site}: {n_new} new {issue_word} this week'
SUBJECT_STEADY = '{site} weekly report: {score}/100'
SUBJECT_FIRST = '{site}: first weekly report, {score}/100'
INTRO = '{site} scored {score}/100 this week, {trend}.'
NEW_HEADING = 'New this week ({n})'
FIRST_HEADING = 'Found in this first check ({n})'
FIXED_HEADING = 'Fixed since last week ({n})'
OPEN_LINE = 'Still open ({n_open}). Start with {top_title}.'
START_LINE = 'Start with {top_title}.'
ALL_GOOD = 'Everything checked passes this week.'
PDF_LINE = 'The attached PDF has every finding with the exact evidence and a command you can run to confirm it.'
REPLY_LINE = 'Reply to this email if you want help fixing any of these.'
CONFIRM_SUBJECT = 'Confirm your weekly report for {site}'
CONFIRM_ASK = ('Someone asked for a weekly report on {site} to be sent to this address. If that was you, confirm '
               'below and the first report will follow.')
CONFIRM_IGNORE = 'If it was not you, ignore this message. Nothing is sent until you confirm.'
# ------------------------------------------------------------------------------------------------

SALT = 'report-unsubscribe'
CONFIRM_SALT = 'report-confirm'
CONFIRM_DAYS = 14
CONFIRM_RESEND_AFTER = timedelta(hours=6)
RETRY_AFTER = timedelta(hours=6)
WEEK = timedelta(days=6)
MAX_PDF_BYTES = 400_000
NOISY_WHEN_AMBER = {'ttfb'}  # a single timing swings from run to run: amber is not news, a real fail is


def host_of(url):
    return audit.host_of(url)


def site_label(sub):
    return sub.business_name.strip() or host_of(sub.website_url)


def all_checks(data):
    return [check for name in audit.CATEGORIES if name in data['categories'] for check in data['categories'][name]['checks']]


def short(text, limit=150):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3] + '...'


def weekly_view(sub, data, now=None):
    """Everything the email and the PDF show, worked out from this week's check and last week's state."""
    now = now or timezone.now()
    checks = all_checks(data)
    problems = [c for c in checks if c['status'] != 'pass' and not (c['id'] in NOISY_WHEN_AMBER and c['status'] == 'warn')]
    first = sub.last_sent_at is None
    previous_open = set(sub.last_open_ids or [])
    new = problems if first else [c for c in problems if c['id'] not in previous_open]
    still = [] if first else [c for c in problems if c['id'] in previous_open]
    titles = {c['id']: c['title'] for c in checks}
    fixed = [] if first else [titles[i] for i in previous_open if i in titles and titles[i] not in
                              {c['title'] for c in problems}]
    score, previous = data['score'], sub.last_score
    if first or previous is None:
        trend = 'the starting point for the weeks ahead'
    elif score > previous:
        trend = f'up {score - previous} points from {previous} last week'
    elif score < previous:
        trend = f'down {previous - score} points from {previous} last week'
    else:
        trend = 'the same as last week'
    ranked = sorted(new + still, key=lambda c: (c['status'] != 'fail', c['category']))
    return {
        'brand': settings.REPORT_BRAND, 'site': site_label(sub), 'url': data.get('url') or sub.website_url,
        'score': score, 'previous_score': previous, 'trend': trend, 'first': first, 'counts': data['counts'],
        'week_ending': timezone.localtime(now, zoneinfo.ZoneInfo('UTC')).strftime('%d %b %Y'),
        'checked': data['checked_at'][:16].replace('T', ' ') + ' UTC',
        'categories': [dict(name=n, **data['categories'][n]) for n in audit.CATEGORIES if n in data['categories']],
        'new': new, 'fixed': sorted(fixed), 'open': still, 'top_title': ranked[0]['title'] if ranked else '',
        'site_url': settings.REPORT_SITE_URL, 'signoff': settings.REPORT_SIGNOFF,
        'open_ids': [c['id'] for c in problems],
        'intro': INTRO.format(site=site_label(sub), score=score, trend=trend),
    }


def open_sentence(view):
    """"Still open (3). Start with X." once there is last week to compare with, else just "Start with X."."""
    if view['open']:
        return OPEN_LINE.format(n_open=len(view['new']) + len(view['open']), top_title=view['top_title'])
    return START_LINE.format(top_title=view['top_title'])


def compose(view, sub, unsubscribe_url=''):
    """(subject, plain text, html). The plain text carries everything the HTML does."""
    ctx = {'site': view['site'], 'score': view['score'], 'trend': view['trend'], 'n_new': len(view['new']),
           'issue_word': 'issue' if len(view['new']) == 1 else 'issues'}
    if view['first']:
        subject = SUBJECT_FIRST.format(**ctx)
    elif view['new']:
        subject = SUBJECT_NEW.format(**ctx)
    else:
        subject = SUBJECT_STEADY.format(**ctx)
    name = (sub.contact_name or '').split(' ')[0] or 'there'
    lines = [f'Hi {name},', '', INTRO.format(**ctx), '']
    if view['new']:
        heading = FIRST_HEADING if view['first'] else NEW_HEADING
        lines += [heading.format(n=len(view['new'])) + ':'] + [f"- {c['title']}: {short(c['evidence'])}" for c in view['new']] + ['']
    if view['fixed']:
        lines += [FIXED_HEADING.format(n=len(view['fixed'])) + ':'] + [f'- {title}' for title in view['fixed']] + ['']
    if view['top_title']:
        lines += [open_sentence(view), '']
    else:
        lines += [ALL_GOOD, '']
    lines += [PDF_LINE, '', REPLY_LINE, '', view['signoff'], settings.REPORT_SIGNOFF_TITLE, '']
    footer = [f"You receive this because {sub.email} was added for weekly reports on {view['site']}.",
              f"Run your own audit any time at {view['site_url']}",
              f'Sent by {settings.REPORT_FROM_NAME}. {settings.OUTREACH_SENDER_ADDRESS}'.strip()]
    if unsubscribe_url:
        footer.append(f'Unsubscribe with one click: {unsubscribe_url}')
    text = '\n'.join(lines + footer)
    html = render_to_string('outreach/email/weekly_report.html', {
        'view': view, 'recipient': name, 'intro': INTRO.format(**ctx), 'subject': subject, 'pdf_line': PDF_LINE,
        'new_heading': (FIRST_HEADING if view['first'] else NEW_HEADING).format(n=len(view['new'])),
        'fixed_heading': FIXED_HEADING.format(n=len(view['fixed'])), 'all_good': ALL_GOOD,
        'open_line': open_sentence(view) if view['top_title'] else '',
        'reply_line': REPLY_LINE, 'footer': footer, 'unsubscribe_url': unsubscribe_url,
        'score_color': score_color(view['score']), 'signoff_title': settings.REPORT_SIGNOFF_TITLE,
        'sender_address': settings.OUTREACH_SENDER_ADDRESS, 'sender_name': settings.REPORT_FROM_NAME,
        'colors': THEME,
    })
    return subject, text, html


def make_token(sub):
    return signing.dumps({'sub': sub.pk}, salt=SALT)


def read_token(token):
    return signing.loads(token, salt=SALT)['sub']


def unsubscribe_url(sub):
    base = (settings.OUTREACH_PUBLIC_URL or settings.OUTREACH_REVIEW_BASE_URL).rstrip('/')
    if not base.startswith('https://') or sub.pk is None:
        return ''
    return f"{base}{reverse('outreach-report-unsubscribe', args=[make_token(sub)])}"


def make_confirm_token(sub):
    return signing.dumps({'sub': sub.pk}, salt=CONFIRM_SALT)


def read_confirm_token(token):
    return signing.loads(token, salt=CONFIRM_SALT, max_age=CONFIRM_DAYS * 86400)['sub']


def confirm_url(sub):
    base = (settings.OUTREACH_PUBLIC_URL or settings.OUTREACH_REVIEW_BASE_URL).rstrip('/')
    if not base.startswith('https://') or sub.pk is None:
        return ''
    return f"{base}{reverse('outreach-report-confirm', args=[make_confirm_token(sub)])}"


def compose_confirmation(sub, url):
    """(subject, plain text, html) of the one email a new sign-up gets before any report."""
    site = site_label(sub)
    name = (sub.contact_name or '').split(' ')[0] or 'there'
    subject = CONFIRM_SUBJECT.format(site=site)
    ask = CONFIRM_ASK.format(site=site)
    text = '\n'.join([f'Hi {name},', '', ask, '', url, '', CONFIRM_IGNORE, '', settings.REPORT_SIGNOFF,
                      settings.REPORT_SIGNOFF_TITLE, '', f'Sent by {settings.REPORT_FROM_NAME}. '
                      f'{settings.OUTREACH_SENDER_ADDRESS}'.strip()])
    html = render_to_string('outreach/email/confirm_report.html', {
        'subject': subject, 'recipient': name, 'ask': ask, 'ignore_line': CONFIRM_IGNORE, 'confirm_url': url,
        'brand': settings.REPORT_BRAND, 'signoff': settings.REPORT_SIGNOFF, 'signoff_title': settings.REPORT_SIGNOFF_TITLE,
        'sender_name': settings.REPORT_FROM_NAME, 'sender_address': settings.OUTREACH_SENDER_ADDRESS, 'colors': THEME})
    return subject, text, html


def send_confirmation(sub, now=None, dry_run=None):
    """Ask a new sign-up to confirm. Never sends twice within six hours. Returns a short status; never raises."""
    now = now or timezone.now()
    dry = settings.REPORT_DRY_RUN if dry_run is None else dry_run
    if sub.confirmed_at is not None:
        return 'already-confirmed'
    if sub.confirm_sent_at and sub.confirm_sent_at > now - CONFIRM_RESEND_AFTER:
        return 'recent'
    url = confirm_url(sub)
    if not url:
        return 'no-public-address'
    subject, text, html = compose_confirmation(sub, url)
    if dry:
        sub.last_status = 'dry run: confirmation email not sent'
        sub.save(update_fields=['last_status'])
        return 'dry-run'
    try:
        resend_client.send_message(
            sub.email, subject, text, list_unsubscribe=False, html=html, message_id=message_id(),
            api_key=settings.REPORT_RESEND_API_KEY, from_email=settings.REPORT_FROM_EMAIL,
            from_name=settings.REPORT_FROM_NAME, reply_to=settings.REPORT_REPLY_TO)
    except resend_client.ResendError as exc:
        sub.last_status = f'confirmation failed: {exc}'[:200]
        sub.save(update_fields=['last_status'])
        return 'failed'
    sub.confirm_sent_at, sub.last_status = now, 'waiting for the person to confirm'
    sub.save(update_fields=['confirm_sent_at', 'last_status'])
    return 'sent'


def message_id():
    return make_msgid(domain=settings.REPORT_FROM_EMAIL.rsplit('@', 1)[-1])


def deliver(to_email, subject, text, html, pdf, filename, unsub=''):
    """Send through the report sender (its own key and From), Reply-To your Gmail, PDF attached."""
    return resend_client.send_message(
        to_email, subject, text, html=html, message_id=message_id(), unsubscribe_url=unsub,
        api_key=settings.REPORT_RESEND_API_KEY, from_email=settings.REPORT_FROM_EMAIL,
        from_name=settings.REPORT_FROM_NAME, reply_to=settings.REPORT_REPLY_TO,
        attachments=[{'filename': filename, 'content': base64.b64encode(pdf).decode('ascii')}])


def pdf_name(sub, now):
    return f"{settings.REPORT_BRAND.lower()}-weekly-report-{host_of(sub.website_url)}-{now:%Y-%m-%d}.pdf"


def send_report(sub, now=None, dry_run=None):
    """Check the site, build the PDF and email, send it. Returns a short status; never raises."""
    now = now or timezone.now()
    dry = settings.REPORT_DRY_RUN if dry_run is None else dry_run
    try:
        data = audit.website_audit(sub.website_url, sub.business_name)
    except (requests.RequestException, ValueError, OSError) as exc:
        sub.last_status = f'site could not be read ({exc.__class__.__name__}); will retry'[:200]
        sub.save(update_fields=['last_status'])
        return 'site-unreachable'
    view = weekly_view(sub, data, now)
    pdf = report_pdf.build_pdf(view)
    if len(pdf) > MAX_PDF_BYTES:
        logger.warning('Report PDF for %s is %s KB', sub.website_url, len(pdf) // 1024)
    subject, text, html = compose(view, sub, unsubscribe_url(sub))
    if dry:
        sub.last_status = f'dry run ok: {len(pdf) // 1024} KB PDF, subject "{subject}"'[:200]
        sub.save(update_fields=['last_status'])
        return 'dry-run'
    try:
        deliver(sub.email, subject, text, html, pdf, pdf_name(sub, now), unsubscribe_url(sub))
    except resend_client.ResendError as exc:
        sub.last_status = f'failed: {exc}'[:200]
        sub.save(update_fields=['last_status'])
        return 'failed'
    sub.last_sent_at, sub.last_score, sub.last_open_ids = now, data['score'], view['open_ids']
    sub.last_status = 'sent'
    sub.save(update_fields=['last_sent_at', 'last_score', 'last_open_ids', 'last_status'])
    return 'sent'


def send_sample(to_email, site, name='', now=None):
    """One real report to one address (for checking how it looks and lands), without touching any subscriber."""
    now = now or timezone.now()
    sub = ReportSubscriber(email=to_email, contact_name=name, website_url=site, business_name='')
    data = audit.website_audit(site, '')
    view = weekly_view(sub, data, now)
    subject, text, html = compose(view, sub)
    pdf = report_pdf.build_pdf(view)
    deliver(to_email, f'[TEST] {subject}', text, html, pdf, pdf_name(sub, now))
    return subject, len(pdf)


def in_window(now):
    local = timezone.localtime(now, zoneinfo.ZoneInfo(settings.REPORT_SEND_TIMEZONE))
    return local.weekday() == settings.REPORT_SEND_WEEKDAY and local.hour >= settings.REPORT_SEND_HOUR


def working_hours(now):
    local = timezone.localtime(now, zoneinfo.ZoneInfo(settings.REPORT_SEND_TIMEZONE))
    return settings.REPORT_SEND_HOUR <= local.hour < 18


def is_due(sub, now):
    if sub.confirmed_at is None:
        return False  # nobody gets a report before confirming
    if sub.last_attempt_at and sub.last_attempt_at > now - RETRY_AFTER:
        return False
    if sub.last_sent_at is None:
        return working_hours(now)  # a new subscriber's first report goes out soon, in working hours
    return in_window(now) and sub.last_sent_at <= now - WEEK


def send_due(now=None):
    """Called by the scheduler every few minutes. Returns a short status string."""
    now = now or timezone.now()
    if not settings.REPORT_RESEND_API_KEY and not settings.REPORT_DRY_RUN:
        return 'not-configured'
    active = ReportSubscriber.objects.filter(is_active=True, unsubscribed_at__isnull=True, confirmed_at__isnull=False)
    if not active.exists():
        return 'no-subscribers'
    results = []
    for sub in active.order_by('last_sent_at', 'id'):
        if len(results) >= settings.REPORT_PER_RUN:
            break
        if not is_due(sub, now):
            continue
        claimed = ReportSubscriber.objects.filter(pk=sub.pk).filter(
            Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lte=now - RETRY_AFTER)).update(last_attempt_at=now)
        if not claimed:
            continue  # another scheduler call took it
        sub.refresh_from_db()
        results.append(send_report(sub, now))
    if not results:
        return 'nothing-due'
    return ', '.join(f'{results.count(r)} {r}' for r in dict.fromkeys(results))

