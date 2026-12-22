"""Send through Resend's HTTP API (hello@zubairhussain.xyz). Works on Vercel, where SMTP ports can be slow.

Resend signs every message with DKIM for your domain and uses send.<your domain> as the bounce
(Return-Path) domain, so SPF and DKIM both align with DMARC once the DNS records Resend shows
you are added. Replies go to OUTREACH_REPLY_TO (a mailbox you actually read), because Resend
only sends. Bounces and spam complaints come back through the webhook in outreach/webhooks.py.
"""
import logging
import time

import requests
from django.conf import settings

from .mime import list_unsubscribe_header, new_message_id

logger = logging.getLogger(__name__)

API_URL = 'https://api.resend.com/emails'


class ResendError(Exception):
    """Raised when Resend refuses the API key or the message."""


def is_configured():
    return bool(settings.RESEND_API_KEY and settings.OUTREACH_FROM_EMAIL)


def _from_header(name=None, email=None):
    name = settings.OUTREACH_FROM_NAME if name is None else name
    email = email or settings.OUTREACH_FROM_EMAIL
    return f'{name} <{email}>' if name else email


def build_payload(to_email, subject, body, list_unsubscribe=True, html=None, message_id=None,
                  in_reply_to='', references='', unsubscribe_url='', *, from_email=None, from_name=None,
                  reply_to=None, attachments=None):
    """from_email, from_name, reply_to and attachments let a second sender (the weekly report) use this client;
    left out, the cold-email sender is used exactly as before."""
    headers = {'Message-ID': message_id or new_message_id()}
    if in_reply_to:
        headers['In-Reply-To'] = in_reply_to
        headers['References'] = references or in_reply_to
    if list_unsubscribe:
        headers['List-Unsubscribe'] = list_unsubscribe_header(unsubscribe_url, reply_to or '')
        if unsubscribe_url:
            headers['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'
    payload = {
        'from': _from_header(from_name, from_email),
        'to': [to_email],
        'subject': subject,
        'text': body,
        'headers': headers,
    }
    if html:
        payload['html'] = html
    reply_to = (reply_to if reply_to is not None else settings.OUTREACH_REPLY_TO).strip()
    sender = (from_email or settings.OUTREACH_FROM_EMAIL).lower()
    if reply_to and reply_to.lower() != sender:
        payload['reply_to'] = [reply_to]
    if attachments:
        payload['attachments'] = attachments  # [{'filename': ..., 'content': <base64 text>}]
    return payload


def list_sent(pause=0.6, max_pages=100):
    """Every email Resend still remembers sending (it keeps 30 days), newest first: [{'to', 'created_at',
    'last_event', ...}]. Raises ResendError unless the whole list was read, so a partial list is never used."""
    if not settings.RESEND_API_KEY:
        raise ResendError('RESEND_API_KEY is not set.')
    found, after = [], None
    for _ in range(max_pages):
        params = {'limit': 100, **({'after': after} if after else {})}
        try:
            response = requests.get(API_URL, params=params, timeout=20,
                                    headers={'Authorization': f'Bearer {settings.RESEND_API_KEY}'})
        except requests.RequestException as exc:
            raise ResendError(f'Could not reach Resend: {exc}') from exc
        if response.status_code != 200:
            raise ResendError(f'Resend would not list emails ({response.status_code}): {response.text[:200]}')
        page = response.json()
        rows = page.get('data') or []
        found += rows
        if not page.get('has_more') or not rows:
            return found
        after = rows[-1]['id']
        time.sleep(pause)  # stay under Resend's request rate limit
    raise ResendError('Resend has more emails than expected; the list was not read to the end.')


def send_message(to_email, subject, body, list_unsubscribe=True, html=None, message_id=None,
                 in_reply_to='', references='', thread_id='', unsubscribe_url='', *, api_key=None,
                 from_email=None, from_name=None, reply_to=None, attachments=None):  # pylint: disable=unused-argument
    """Send one email. Returns (resend_email_id, '') to match the other transports' (id, thread) shape.

    The Resend id is what bounce/complaint webhooks quote, so it is stored as the provider id.
    """
    key = api_key or settings.RESEND_API_KEY
    if not key or not (from_email or settings.OUTREACH_FROM_EMAIL):
        raise ResendError('RESEND_API_KEY is not set.')
    payload = build_payload(to_email, subject, body, list_unsubscribe=list_unsubscribe, html=html,
                            message_id=message_id, in_reply_to=in_reply_to, references=references,
                            unsubscribe_url=unsubscribe_url, from_email=from_email, from_name=from_name,
                            reply_to=reply_to, attachments=attachments)
    try:
        response = requests.post(
            API_URL,
            json=payload,
            headers={
                'Authorization': f'Bearer {key}',
                # Same message retried after a timeout is delivered once, not twice.
                'Idempotency-Key': payload['headers']['Message-ID'][:256],
            },
            timeout=30,
        )
    except requests.RequestException as exc:
        raise ResendError(f'Could not reach Resend: {exc}') from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get('message', response.text)
        except ValueError:
            detail = response.text
        raise ResendError(f'Resend refused the email ({response.status_code}): {str(detail)[:300]}')
    email_id = (response.json() or {}).get('id', '')
    logger.info('Resend sent %s to %s', email_id, to_email)
    return email_id, ''
