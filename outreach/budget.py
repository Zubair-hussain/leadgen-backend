"""Spend guards for the paid lead sources, so 20 leads a day can never run an account dry or overspend.

Both providers report the remaining allowance without charging for the question:
  SerpAPI  GET /account.json      -> total_searches_left
  Apify    GET /v2/users/me/limits -> monthly usage vs the plan's monthly limit

Answers are cached for ten minutes. When the provider cannot be asked, the guard says "unknown" and the caller
decides: SerpAPI and Apify free plans stop on their own at the limit, so nothing can be overspent either way.
"""
import time

import requests
from django.conf import settings

TTL_SECONDS = 600
_cache = {}


def _cached(key, fetch):
    stamped = _cache.get(key)
    if stamped and time.monotonic() - stamped[0] < TTL_SECONDS:
        return stamped[1]
    try:
        value = fetch()
    except (requests.RequestException, ValueError, KeyError, TypeError):
        value = None
    _cache[key] = (time.monotonic(), value)
    return value


def serpapi_left():
    """Searches left this month, or None when unknown."""
    def fetch():
        response = requests.get('https://serpapi.com/account.json', params={'api_key': settings.SERPAPI_KEY}, timeout=15)
        return int(response.json()['total_searches_left'])
    return _cached('serpapi', fetch) if settings.SERPAPI_KEY else 0


def apify_left_usd():
    """Dollars of this month's Apify allowance still unspent, or None when unknown."""
    def fetch():
        response = requests.get('https://api.apify.com/v2/users/me/limits',
                                headers={'Authorization': f'Bearer {settings.APIFY_API_KEY}'}, timeout=15)
        data = response.json()['data']
        return float(data['limits']['maxMonthlyUsageUsd']) - float(data['current']['monthlyUsageUsd'])
    return _cached('apify', fetch) if settings.APIFY_API_KEY else 0.0


def serpapi_ok(searches=1):
    left = serpapi_left()
    return left is None or left - searches >= settings.OUTREACH_SERPAPI_RESERVE


def apify_ok():
    left = apify_left_usd()
    return left is None or left >= settings.OUTREACH_APIFY_RESERVE_USD


def snapshot():
    """For the status check: what is left on each paid source."""
    return {'serpapi_searches_left': serpapi_left(), 'apify_usd_left': apify_left_usd()}
