"""The two pages a report subscriber can land on, in the Sightline look (never the portfolio theme):

  /api/outreach/report-confirm/<signed token>/      "Yes, send me the weekly report"   (double opt-in)
  /api/outreach/report-unsubscribe/<signed token>/  "Stop the weekly report"           (one click)

Opening a link only shows a button, so email link scanners can never confirm or unsubscribe anyone by accident.
The buttons POST (a mail app's one-click unsubscribe POSTs too). No scripts, system fonts, nothing is loaded.
"""
from django.core import signing
from django.http import HttpResponse
from django.utils import timezone
from django.utils.html import escape
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import report_mail
from .models import ReportSubscriber
from .report_theme import THEME

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{title} | {brand}</title></head>
<body style="margin:0;padding:0;background:{surface};font-family:{font};color:{ink};-webkit-text-size-adjust:100%;">
<div style="background:{black};background-image:linear-gradient(180deg,{ink2},{black});border-bottom:2px solid {blue};padding:16px 20px;">
<div style="max-width:520px;margin:0 auto;">
<span style="display:inline-block;width:36px;height:36px;border-radius:9px;background:{black};border:1px solid {track};vertical-align:middle;text-align:center;"><span style="display:inline-block;width:18px;height:18px;border-radius:12px;border:3px solid {blue};margin-top:6px;color:#fff;font-size:11px;line-height:18px;font-weight:700;">&#10003;</span></span>
<span style="vertical-align:middle;padding-left:10px;font-size:18px;font-weight:600;letter-spacing:-0.3px;color:#fff;">{brand}</span>
</div></div>
<div style="max-width:520px;margin:28px auto;padding:0 16px;">
<div style="background:#fff;border-radius:18px;padding:28px 26px;box-shadow:0 1px 3px rgba(0,0,0,.08);">
<h1 style="margin:0 0 10px;font-size:24px;line-height:1.2;letter-spacing:-0.4px;font-weight:600;">{title}</h1>
{content}
</div>
<p style="color:{muted};font-size:12px;line-height:1.6;margin:16px 4px;">Weekly website reports from {brand}. You can run your own audit any time at {site_url}.</p>
</div></body></html>"""

BUTTON = ('<form method="post"><button type="submit" style="background:{blue_btn};color:#fff;border:0;border-radius:980px;'
          'padding:13px 26px;font-size:16px;font-weight:600;cursor:pointer;">{label}</button></form>')
LABEL = ('<div role="status" style="margin-top:6px;padding:14px 16px;border-radius:12px;background:{bg};'
         'color:{fg};font-size:15px;line-height:1.55;">{text}</div>')


def _page(title, content, status=200):
    from django.conf import settings

    body = PAGE.format(title=escape(title), content=content, brand=escape(settings.REPORT_BRAND),
                       site_url=escape(settings.REPORT_SITE_URL), **THEME)
    return HttpResponse(body, status=status)


def _label(text, good=True):
    return LABEL.format(text=text, bg=THEME['good_bg' if good else 'bad_bg'], fg=THEME['good' if good else 'bad'])


def _p(text):
    return f'<p style="margin:0 0 18px;font-size:15px;line-height:1.6;color:{THEME["ink2"]};">{text}</p>'


def _subscriber(token, reader):
    try:
        return ReportSubscriber.objects.filter(pk=reader(token)).first(), None
    except (signing.BadSignature, KeyError, TypeError):
        return None, _page('This link is not valid', _p('It may have expired or been copied wrongly. Reply to the '
                                                        'email it came from and I will sort it out.'), 400)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def report_confirm(request, token):
    sub, error = _subscriber(token, report_mail.read_confirm_token)
    if error:
        return error
    if sub is None:
        return _page('Nothing to confirm', _p('This request is no longer available.'), 404)
    if request.method == 'POST' and sub.confirmed_at is None:
        sub.confirmed_at = timezone.now()
        sub.save(update_fields=['confirmed_at'])
    if sub.confirmed_at is not None:
        return _page('Confirmed', _label(f'Thank you. The weekly report for <b>{escape(report_mail.site_label(sub))}</b> '
                                         f'will be sent to <b>{escape(sub.email)}</b>. The first one arrives soon, and '
                                         'every email has an unsubscribe link.'))
    return _page('Confirm your weekly report',
                 _p(f'Send a weekly check of <b>{escape(report_mail.site_label(sub))}</b> to '
                    f'<b>{escape(sub.email)}</b>? It comes with a PDF and costs nothing.')
                 + BUTTON.format(label='Yes, send it to me', **THEME))


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def report_unsubscribe(request, token):
    sub, error = _subscriber(token, report_mail.read_token)
    if error:
        return error
    if sub is None:
        return _page('Unsubscribed', _label('You will not get any more reports.'))
    if request.method == 'POST' and sub.is_active:
        sub.is_active, sub.unsubscribed_at = False, timezone.now()
        sub.save(update_fields=['is_active', 'unsubscribed_at'])
    if not sub.is_active:
        return _page('You are unsubscribed', _label(f'<b>{escape(sub.email)}</b> will not get any more weekly reports. '
                                                    'Nothing else is needed.'))
    return _page('Stop the weekly report?', _p(f'Stop the weekly report for <b>{escape(report_mail.site_label(sub))}</b> '
                                               f'going to <b>{escape(sub.email)}</b>?')
                 + BUTTON.format(label='Unsubscribe', **THEME))
