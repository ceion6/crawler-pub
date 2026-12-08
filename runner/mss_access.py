"""Ordinary, policy-checked HTTP access for MySmokingShop."""
from datetime import datetime, timezone
import threading
import time
from urllib.parse import urljoin, urlsplit

from protego import Protego
import requests

BOT = 'YoudouInventoryBot'
USER_AGENT = BOT + '/1.0 (+https://youdou.shop/)'
_ORIGINS = {}
_ORIGINS_LOCK = threading.Lock()
_MAX_ROBOTS_BYTES = 1024 * 1024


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
            if response.status_code in (301, 302, 303, 307, 308):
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


def get_product(session, url, gate):
    origin = _source_origin(url)
    if not origin:
        raise SourcePolicyError('invalid_source_origin')
    with _ORIGINS_LOCK:
        if origin not in _ORIGINS:
            _ORIGINS[origin] = _OriginPolicy()
        policy = _ORIGINS[origin]
    return policy.check(session, origin, url, gate)
