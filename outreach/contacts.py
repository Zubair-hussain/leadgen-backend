"""Who to write to: the owner or decision maker's name and the best address, read from the business's OWN website.

This is the useful part of tools like Apollo that works without a paid database: a name makes the email
personal ("Hi Joe,") and a named address usually gets answered more often than info@. Everything here is
published by the business itself on its own pages. Nothing is guessed, bought or scraped from social networks,
and an address is never invented from a name pattern (unverified guesses bounce, and bounces hurt a new domain).

The name is only trusted when it sits next to an explicit title (Owner, Founder, Principal, CEO, ...) or is
declared as the founder in the site's structured data.
"""
import json
import logging
import re
from datetime import timedelta
from urllib.parse import urljoin, urlparse

from django.conf import settings
from django.utils import timezone

from . import audit, compliance, playbook, research
from .models import LeadEnrichment

logger = logging.getLogger(__name__)

CACHE_DAYS = 30
MAX_PAGES = 4
PAGE_HINTS = ('about', 'team', 'staff', 'contact', 'our-story', 'meet', 'who-we-are', 'owner', 'leadership')
HIGH_TITLES = ('co-founder', 'founder', 'owner', 'proprietor', 'principal', 'managing director',
               'managing partner', 'ceo', 'chief executive', 'president', 'broker')
OTHER_TITLES = ('director', 'partner', 'manager', 'dr')
ROLE_LOCALS = {'info', 'contact', 'hello', 'hi', 'sales', 'support', 'admin', 'office', 'mail', 'team', 'service',
               'services', 'enquiries', 'enquiry', 'inquiries', 'inquiry', 'booking', 'bookings', 'reception',
               'help', 'customerservice', 'webmaster', 'marketing', 'billing', 'accounts', 'orders', 'careers',
               'jobs', 'press', 'media', 'hr', 'general'}
# Words that look like part of a name in page text but are not.
NOT_NAMES = {
    'contact', 'about', 'team', 'our', 'real', 'estate', 'home', 'homes', 'services', 'service', 'privacy', 'policy',
    'terms', 'group', 'realty', 'company', 'dental', 'clinic', 'plumbing', 'meet', 'the', 'call', 'email', 'get',
    'free', 'schedule', 'learn', 'more', 'read', 'click', 'here', 'welcome', 'office', 'hours', 'sign', 'menu',
    'north', 'south', 'east', 'west', 'texas', 'dallas', 'austin', 'houston', 'denver', 'colorado', 'manchester',
    'melbourne', 'australia', 'united', 'states', 'kingdom', 'agents', 'agent', 'listings', 'buy', 'sell', 'rent',
    'blog', 'news', 'reviews', 'testimonials', 'gallery', 'faq', 'book', 'online', 'now', 'today', 'and', 'for',
    'with', 'from', 'your', 'you', 'all', 'rights', 'reserved', 'copyright', 'family', 'local', 'best', 'top',
    'new', 'view', 'see', 'find', 'visit', 'owner', 'founder', 'principal', 'president', 'broker', 'director',
    'manager', 'partner', 'chief', 'executive', 'managing', 'licensed', 'certified', 'professional', 'senior',
}
NAME = r"[A-Z][a-z]{1,14}(?:\s[A-Z]\.)?\s[A-Z][a-zA-Z'\-]{1,18}"
NAME_RE = re.compile(NAME)
# Only the verb is case-insensitive: a name must still start with capital letters.
PRE_RE = re.compile(r"(?i:founded|owned|run|started|established|operated|led)\s+(?i:by)\s+(" + NAME + ")")
INTRO_RE = re.compile(r"(?i:my name is|i'?m|i am|meet)\s+(" + NAME + ")")


def _clean(name):
    parts = [p for p in name.replace('.', ' ').split() if p]
    if len(parts) < 2 or any(p.lower() in NOT_NAMES for p in parts):
        return ''
    return ' '.join(p for p in name.split())


def _title_in(window_text):
    lowered = window_text.lower()
    for title in HIGH_TITLES:
        if re.search(r'\b' + re.escape(title) + r'\b', lowered):
            return title, 'high'
    for title in OTHER_TITLES:
        if re.search(r'\b' + re.escape(title) + r'\b', lowered):
            return title, 'low'
    return '', ''


def names_from_text(text, business=''):
    """[(name, title, confidence)] found next to a title, best first."""
    own_words = {w.lower() for w in re.findall(r'[A-Za-z]+', business or '')}
    found = []
    pattern = '|'.join(re.escape(t) for t in HIGH_TITLES + OTHER_TITLES)
    for match in re.finditer(r'\b(' + pattern + r')\b', text, re.IGNORECASE):
        before, after = text[max(0, match.start() - 45):match.start()], text[match.end():match.end() + 60]
        candidates = []
        first_after = NAME_RE.search(after)
        if first_after and after[:first_after.start()].strip(' :,-–—|.') == '':
            candidates.append(first_after.group(0))  # "Owner: Joe Smith"
        for last_before in NAME_RE.finditer(before):
            if before[last_before.end():].strip(' :,-–—|.()') == '':
                candidates.append(last_before.group(0))  # "Joe Smith, Owner"
        for candidate in candidates:
            name = _clean(candidate)
            if name and not any(p.lower() in own_words for p in name.split()):
                title, confidence = _title_in(match.group(1))
                found.append((name, title, confidence))
    for regex in (PRE_RE, INTRO_RE):
        for match in regex.finditer(text):
            name = _clean(match.group(1))
            if name and not any(p.lower() in own_words for p in name.split()):
                found.append((name, 'founder' if regex is PRE_RE else '', 'high' if regex is PRE_RE else 'low'))
    found.sort(key=lambda item: 0 if item[2] == 'high' else 1)
    return found


def names_from_json_ld(html):
    """[(name, title, confidence)] from structured data: founders are high confidence."""
    from bs4 import BeautifulSoup

    found = []

    def walk(node, role=''):
        if isinstance(node, list):
            for item in node:
                walk(item, role)
        elif isinstance(node, dict):
            kind = node.get('@type')
            if kind == 'Person' or (isinstance(kind, list) and 'Person' in kind):
                name = _clean(str(node.get('name', '')))
                title = str(node.get('jobTitle', '') or role)
                if name:
                    high = role in ('founder', 'owner') or _title_in(title)[1] == 'high'
                    found.append((name, title.lower()[:60] or role, 'high' if high else 'low'))
            for key, value in node.items():
                walk(value, key.lower() if key.lower() in ('founder', 'founders', 'owner') else '')
    for tag in BeautifulSoup(html or '', 'html.parser').find_all('script', attrs={'type': 'application/ld+json'}):
        try:
            walk(json.loads(tag.string or ''))
        except ValueError:
            continue
    return found


def _split(name):
    parts = [p for p in name.replace('.', ' ').split() if p]
    return (parts[0].lower(), parts[-1].lower()) if len(parts) >= 2 else ('', '')


def matches_contact(local, name):
    """True when an address's local part looks like this person (joe@, joe.smith@, jsmith@, joes@)."""
    first, last = _split(name)
    if not first or not last:
        return False
    plain = re.sub(r'[._\-]', '', local.lower())
    return plain in {first, first + last, last + first, first[0] + last, first + last[0], last, first[0] + '.' + last}


def kind_of(email, name=''):
    local = email.split('@')[0].lower()
    if name and matches_contact(local, name):
        return 'owner'
    return 'role' if re.sub(r'[._\-]', '', local) in ROLE_LOCALS else 'person'


def _same_site(email, link):
    domain = email.split('@')[-1].lower()
    host = urlparse(link).netloc.lower().removeprefix('www.')
    return domain == host or host.endswith('.' + domain) or domain.endswith('.' + host) or compliance.is_freemail(email)


same_site = _same_site


def _pages(generator, link):
    """(url, html) for the home page and up to three about/team/contact pages on the same site."""
    from bs4 import BeautifulSoup

    home = generator._fetch_page(link)  # pylint: disable=protected-access
    pages = [(link, home)]
    host = urlparse(link).netloc
    wanted = []
    for anchor in BeautifulSoup(home or '', 'html.parser').find_all('a', href=True):
        target = urljoin(link, anchor['href']).split('#')[0]
        text = f"{anchor['href']} {anchor.get_text(' ', strip=True)}".lower()
        if urlparse(target).netloc == host and target not in wanted and target != link \
                and any(h in text for h in PAGE_HINTS):
            wanted.append(target)
    for target in wanted[:MAX_PAGES - 1]:
        pages.append((target, generator._fetch_page(target)))  # pylint: disable=protected-access
    return pages


def read_site(lead):
    """Dict with name, title, confidence, source, emails (each with its kind), read live from their site."""
    from bs4 import BeautifulSoup

    from leads.services import LeadGenerator

    generator = LeadGenerator()
    found = playbook.found_research(lead)
    business = (found.data.get('name') if found else '') or research.business_name(lead)
    best = ('', '', '', '')
    emails = {}
    for url, html in _pages(generator, lead.link):
        if not html:
            continue
        soup = BeautifulSoup(html, 'html.parser')
        for tag in soup(['script', 'style', 'noscript']):
            tag.decompose()
        text = soup.get_text(' ', strip=True)
        candidates = names_from_json_ld(html) + names_from_text(text, business)
        for name, title, confidence in candidates:
            if confidence == 'high' and best[2] != 'high':
                best = (name, title, confidence, url)
            elif not best[0]:
                best = (name, title, confidence, url)
        for email in generator._extract_emails_from_text(html):  # pylint: disable=protected-access
            if _same_site(email, lead.link):
                emails.setdefault(email.lower(), url)
    return {'name': best[0], 'title': best[1], 'confidence': best[2], 'source': best[3], 'emails': emails}


def enrich(lead, force=False):
    """The stored enrichment, read from their site on first use (and again after 30 days). None when there is
    no website of their own to read."""
    stored = LeadEnrichment.objects.filter(lead=lead).first()
    if stored and not force and stored.checked_at > timezone.now() - timedelta(days=CACHE_DAYS):
        return stored
    if not settings.OUTREACH_CONTACT_SEARCH:
        return stored
    if audit.site_kind(lead.link) not in ('own', 'free_builder'):
        return None
    try:
        data = read_site(lead)
    except Exception:  # pylint: disable=broad-except
        logger.exception('Contact search failed for lead %s', lead.pk)
        return None
    name = data['name'] if data['confidence'] == 'high' else ''
    listing = [{'email': e, 'kind': kind_of(e, name), 'page': p} for e, p in data['emails'].items()]
    owner_address = next((item['email'] for item in listing if item['kind'] == 'owner'), '')
    values = {'contact_name': name, 'contact_title': data['title'] if name else '', 'confidence': data['confidence'],
              'best_email': owner_address, 'emails': listing, 'source_url': data['source'] if name else '',
              'checked_at': timezone.now()}
    obj, _ = LeadEnrichment.objects.update_or_create(lead=lead, defaults=values)
    return obj


def first_name(lead):
    """The owner's first name for a greeting, only when an explicit title proves who they are."""
    stored = LeadEnrichment.objects.filter(lead=lead).first()
    return stored.first_name if stored and stored.confidence == 'high' and stored.contact_name else ''


def best_email(lead):
    """The address to write to: the owner's own published address when the site has one, else the lead's."""
    stored = LeadEnrichment.objects.filter(lead=lead).first()
    candidate = stored.best_email if stored and stored.best_email else ''
    if candidate and candidate.lower() != (lead.email or '').lower():
        from leads.services import EmailVerifier

        if EmailVerifier.is_valid_email(candidate):
            return candidate
    return lead.email


def verified_contact(lead):
    """Facts the safety reviewer may rely on (what the site really published), or None."""
    stored = LeadEnrichment.objects.filter(lead=lead).first()
    if not stored or stored.confidence != 'high' or not stored.contact_name:
        return None
    return {'name': stored.contact_name, 'title': stored.contact_title, 'published_on': stored.source_url}
