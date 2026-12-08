"""Ordinary, policy-checked HTTP access for MySmokingShop."""
from datetime import datetime, timezone
import re
import threading
import time
from urllib.parse import urldefrag, urljoin, urlsplit

from protego import Protego
import requests

from runner.guard_diagnostics import RAW_CHALLENGE_MARKERS

BOT = 'YoudouInventoryBot'
USER_AGENT = BOT + '/1.0 (+https://youdou.shop/)'
_ORIGINS = {}
_ORIGINS_LOCK = threading.Lock()
_MAX_ROBOTS_BYTES = 1024 * 1024
_REDIRECT_CODES = (301, 302, 303, 307, 308)


class SourcePolicyError(Exception):
    """A short reason safe to pass to our private receipt endpoint."""


def is_mss_authority(authority):
    host = (urlsplit('//' + authority).hostname or '').lower().rstrip('.')
    return host in ('mysmokingshop.co.uk', 'www.mysmokingshop.co.uk')


def reset():
    with _ORIGINS_LOCK:
        _ORIGINS.clear()


def _get(session, url, gate, *, robots=False):
    if gate is not None:
        gate.acquire()
    try:
        response = session.get(
            url, timeout=20, allow_redirects=False, stream=robots,
            headers={'User-Agent': USER_AGENT, 'Accept': 'text/plain' if robots else 'text/html'},
        )
        if gate is not None:
            try:
                gate.observe_response(response)
            except Exception:
                response.close()
                raise
        return response
    finally:
        if gate is not None:
            gate.release()


def _read_robots(session, origin, gate):
    url = origin + '/robots.txt'
    for _ in range(6):
        with _get(session, url, gate, robots=True) as response:
            if response.headers.get('cf-mitigated', '').lower() == 'challenge':
                raise SourcePolicyError('robots_challenge')
            if response.status_code in _REDIRECT_CODES:
                location = response.headers.get('Location')
                if not location:
                    raise SourcePolicyError('robots_redirect_invalid')
                target = urljoin(url, location)
                if _source_origin(target) != origin:
                    raise SourcePolicyError('robots_redirect_origin')
                url = target
                continue
            if response.status_code in (404, 410):
                return Protego.parse('')
            if response.status_code != 200:
                raise SourcePolicyError(f'robots_http_{response.status_code}')
            return _parse_rules(response)
    raise SourcePolicyError('robots_redirect_limit')


def _parse_rules(response):
    body = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        body.extend(chunk)
        if len(body) > _MAX_ROBOTS_BYTES:
            raise SourcePolicyError('robots_too_large')
    try:
        text = body.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise SourcePolicyError('robots_invalid_content') from None
    lines = [line.split('#', 1)[0].strip() for line in text.splitlines()]
    if any(lines) and not any(line.partition(':')[0].strip().lower() in ('user-agent', 'sitemap', 'host')
                              and ':' in line for line in lines):
        raise SourcePolicyError('robots_invalid_content')
    if any(line.startswith('<') for line in lines):
        raise SourcePolicyError('robots_invalid_content')
    return Protego.parse(text)


class _OriginPolicy:
    def __init__(self):
        self.lock = threading.Lock()
        self.rules = None
        self.error = None
        self.last_request = None

    def check(self, session, origin, url, gate):
        # The first worker loads the policy. All others reuse it, even on failure.
        with self.lock:
            if self.error:
                raise SourcePolicyError(self.error)
            if self.rules is None:
                self.error = 'robots_unavailable'
                try:
                    self.rules = _read_robots(session, origin, gate)
                except SourcePolicyError as exc:
                    self.error = str(exc)
                    raise
                except requests.RequestException:
                    raise SourcePolicyError(self.error) from None
                self.error = None
                self.last_request = time.monotonic()

            if not self.rules.can_fetch(url, BOT):
                raise SourcePolicyError('robots_disallowed')
            interval = self.rules.crawl_delay(BOT) or 0
            rate = self.rules.request_rate(BOT)
            if rate and rate.requests:
                interval = max(interval, rate.seconds / rate.requests)
            remaining = self.last_request + interval - time.monotonic()
            if remaining > 20:
                raise SourcePolicyError('robots_request_deferred')
            if remaining > 0:
                time.sleep(remaining)
            visit = self.rules.visit_time(BOT)
            if visit:
                now = datetime.now(timezone.utc).time()
                if visit.start_time <= visit.end_time:
                    allowed = visit.start_time <= now <= visit.end_time
                else:
                    allowed = now >= visit.start_time or now <= visit.end_time
                if not allowed:
                    raise SourcePolicyError('robots_visit_time')
            # Hold the slot through the host gate and request: a gate delay must
            # never collapse two spaced reservations into simultaneous requests.
            try:
                return _get(session, url, gate)
            finally:
                self.last_request = time.monotonic()


def _source_origin(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == 'https' and parsed.port in (None, 443) and
                parsed.username is None and parsed.password is None and
                parsed.hostname in ('mysmokingshop.co.uk', 'www.mysmokingshop.co.uk')):
            return 'https://' + parsed.hostname
    except ValueError:
        pass
    return None


def _get_permitted_product(session, url, gate):
    origin = _source_origin(url)
    if not origin:
        raise SourcePolicyError('invalid_source_origin')
    with _ORIGINS_LOCK:
        if origin not in _ORIGINS:
            _ORIGINS[origin] = _OriginPolicy()
        policy = _ORIGINS[origin]
    return policy.check(session, origin, url, gate)


_OBSERVED_BRAND_PREFIXES = (
    ('cornell-and-diehl-', 'cornell-diehl-'),
    ('fribourg-and-treyer-', 'fribourg-treyer-'),
)


def product_pack_suffix(text):
    """Return the stated count, grams and container of an observed pack format."""
    pack = re.search(r'(?<![a-z0-9])(?:(\d+)[ -]+x[ -]+)?(\d+(?:\.\d+)?)\s*g'
                     r'(?:[ -]+(tins?|bag))?$', text.casefold())
    return pack.groups() if pack else None


def is_canonical_product_url(source, target, *, allow_brand_rename=True):
    """Keep the exact variant, allowing the shop's observed legacy category removal."""
    if not _source_origin(source) or not _source_origin(target):
        return False
    before, after = urlsplit(source), urlsplit(target)
    old_path, new_path = before.path.removesuffix('/'), after.path.removesuffix('/')
    if not old_path or before.query != after.query:
        return False
    if old_path == new_path:
        return True
    # The legacy category moved to root-level URLs; the merchant may also
    # canonicalize ASCII letter case while preserving the complete pack slug.
    category, _, slug = old_path.rpartition('/')
    if (category != '/buy-pipe-tobacco-mysmokingshop' or not slug.isascii() or
            not re.fullmatch(r'/[A-Za-z0-9][A-Za-z0-9._~-]*', new_path)):
        return False
    old_slug, new_slug = slug.lower(), new_path[1:].lower()
    if old_slug == new_slug:
        return True
    pack = product_pack_suffix(old_slug)
    if not allow_brand_rename or not pack:
        return False
    # Some Germains product permalinks omit a conjunction in the visible title.
    # The full original title and package must also be proved by the main offer.
    if (not before.query and before.hostname == after.hostname == 'mysmokingshop.co.uk'
            and pack[2] and slug.startswith('germains-') and slug.split('-').count('and') == 1
            and re.fullmatch(r'germains-(?:[a-z0-9]+-)+and-[a-z][a-z0-9]*(?:-[a-z0-9.]+)+', slug)
            and new_path[1:] == slug.replace('-and-', '-', 1)):
        return True
    return any(old_slug.startswith(old) and new_slug == new + old_slug[len(old):]
               for old, new in _OBSERVED_BRAND_PREFIXES)


def rattrays_series_variant(source, target):
    """Recognize the shop's legacy single-pack URL redirected to its own brand's series."""
    origin = _source_origin(source)
    if not origin or _source_origin(target) != origin:
        return None
    before, after = urlsplit(source), urlsplit(target)
    if before.query or after.query or before.fragment or after.fragment:
        return None
    old = re.fullmatch(r'/buy-pipe-tobacco-mysmokingshop/'
                       r'(rattrays-[a-z0-9]+(?:-[a-z0-9]+)*?-pipe-tobacco)-([1-9][0-9]*g(?:-box)?)/?',
                       before.path)
    if not old or after.path.removesuffix('/') != '/buy-pipe-tobacco/rattrays-pipe-tobacco/' + old[1]:
        return None
    return old[1], old[2]


def _canonical_redirect(url, response):
    body = response.text.casefold()
    if (response.headers.get('cf-mitigated', '').casefold() == 'challenge'
            or any(marker in body for marker, _ in RAW_CHALLENGE_MARKERS)
            or any(marker in body for marker in ('just a moment', 'checking your browser', 'captcha',
                                                 'challenge-form', 'cf-turnstile', 'verification required'))):
        raise SourcePolicyError('suspicious_page')
    location = response.headers.get('Location')
    if not location:
        raise SourcePolicyError('mss_redirect_invalid')
    try:
        target = urldefrag(urljoin(url, location)).url
        after = urlsplit(target)
    except ValueError:
        raise SourcePolicyError('mss_redirect_invalid') from None
    if not _source_origin(target):
        raise SourcePolicyError('mss_redirect_origin')
    path = after.path.strip('/').casefold()
    if not path or (path == 'index.php' and not after.query):
        raise SourcePolicyError('mss_redirect_home')
    if (path.startswith('cdn-cgi/challenge-platform/') or
            path in ('captcha', 'challenge', 'age-check', 'age-verification', 'verify-age')):
        raise SourcePolicyError('mss_redirect_verification')
    if path in ('access-denied', 'forbidden'):
        raise SourcePolicyError('mss_redirect_denied')
    if response.status_code == 301 and rattrays_series_variant(url, target):
        return target
    if not is_canonical_product_url(url, target, allow_brand_rename=response.status_code == 301):
        raise SourcePolicyError('mss_redirect_product_changed')
    return target


def get_product(session, url, gate):
    current = urldefrag(url).url
    visited = set()
    for _ in range(6):
        if current in visited:
            raise SourcePolicyError('mss_redirect_loop')
        visited.add(current)
        response = _get_permitted_product(session, current, gate)
        if response.status_code not in _REDIRECT_CODES:
            return response
        with response:
            current = _canonical_redirect(current, response)
    raise SourcePolicyError('mss_redirect_limit')
