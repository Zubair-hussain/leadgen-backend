"""One-click unsubscribe for the weekly report: /api/outreach/report-unsubscribe/<signed token>/.

Same rules as the cold-email unsubscribe: opening the link only shows a confirm button (so link scanners never
unsubscribe anyone), and the POST (the button, or a mail app's one-click) stops the reports at once.
"""
from django.core import signing
from django.http import HttpResponse
from django.utils import timezone
from django.utils.html import escape
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from . import report_mail
from .models import ReportSubscriber
from .unsubscribe import BUTTON, DONE_LABEL, PAGE


def _page(content, status=200):
    return HttpResponse(PAGE.format(content=content), status=status)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def report_unsubscribe(request, token):
    try:
        pk = report_mail.read_token(token)
    except (signing.BadSignature, KeyError, TypeError):
        return _page('<p style="margin-top:22px;">This link is not valid. Reply to the report email and I will '
                     'stop it for you.</p>', status=400)
    sub = ReportSubscriber.objects.filter(pk=pk).first()
    if sub is None:
        return _page('<p style="margin-top:22px;">You will not get any more reports.</p>')
    if request.method == 'POST' and sub.is_active:
        sub.is_active, sub.unsubscribed_at = False, timezone.now()
        sub.save(update_fields=['is_active', 'unsubscribed_at'])
    if not sub.is_active:
        return _page(DONE_LABEL.format(email=escape(sub.email)))
    return _page(BUTTON.format(email=escape(sub.email)))
