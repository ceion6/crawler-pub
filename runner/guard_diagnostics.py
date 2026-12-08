"""Bounded, content-free diagnostics for rejected HTTP 200 pages."""

import re
import threading
from collections import Counter
from urllib.parse import urlparse


PLATFORM_REFERENCE = 'cdn-cgi/challenge-platform/'

# Keep this ordered list aligned with the raw-marker branch of the page guard.
RAW_CHALLENGE_MARKERS = (
    ('cf-challenge', 'cf_challenge'),
    ('cf_chl_', 'cf_chl'),
    ('attention required', 'attention_required'),
    ('verify you are human', 'verify_human'),
    ('access denied', 'access_denied'),
    ('please enable cookies', 'enable_cookies'),
    ('captcha challenge', 'captcha_challenge'),
    ('verify the captcha', 'verify_captcha'),
    (PLATFORM_REFERENCE, 'challenge_platform'),
)

_SCRIPT_TAG = re.compile(r'</?script\b[^>]*>', re.IGNORECASE)
_TITLE = re.compile(r'<title[^>]*>([^<]*)</title>')
_TITLE_CHALLENGE = re.compile(r'\b(?:captcha|just a moment|checking your browser)\b')
_SAFE_HOST = re.compile(r'[a-z0-9.-]{1,100}')
_PRODUCT_CHECKS = {'product_heading_missing', 'product_schema_missing',
                   'site_check_unavailable', 'site_check_incomplete'}


def _script_spans(html: str):
    spans = []
    start = None
    for match in _SCRIPT_TAG.finditer(html):
        if html[match.start() + 1] == '/':
            if start is not None:
                spans.append((start, match.end()))
                start = None
        elif start is None:
            start = match.start()
    if start is not None:
        spans.append((start, len(html)))
    return spans


def _raw_marker_location(html: str, marker: str) -> str:
    spans = _script_spans(html)
    position = html.find(marker)
    while position != -1:
        if not any(start <= position < end for start, end in spans):
            return 'document'
        position = html.find(marker, position + len(marker))
    return 'script'


def has_script_only_platform_reference(html: str) -> bool:
    lowered = html.casefold()
    return (PLATFORM_REFERENCE in lowered and '/orchestrate/' not in lowered
            and _raw_marker_location(lowered, PLATFORM_REFERENCE) == 'script')


def _category_and_location(html: str):
    lowered = html.casefold()
    for marker, category in RAW_CHALLENGE_MARKERS:
        if marker in lowered:
            return category, _raw_marker_location(lowered, marker)
    title = _TITLE.search(lowered)
    if title and _TITLE_CHALLENGE.search(title.group(1)):
        return 'title_challenge', 'document'
    return 'visible_challenge', 'document'


def _size_bucket(length: int) -> str:
    if length < 2000:
        return 'lt2k'
    if length < 10000:
        return '2k_10k'
    if length < 100000:
        return '10k_100k'
    return 'ge100k'


def _safe_host(url: str) -> str:
    hostname = urlparse(url).hostname or ''
    hostname = hostname.lower()
    return hostname if _SAFE_HOST.fullmatch(hostname) else 'unknown'


class GuardDiagnostics:
    """Count one matched category per rejected response, without retaining HTML."""

    def __init__(self):
        self._counts = Counter()
        self._lock = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            self._counts.clear()

    def record(self, url: str, html: str, *, header_challenge=False, product_check=None) -> None:
        category, location = ('cf_mitigated', 'header') if header_challenge else _category_and_location(html)
        check = product_check if isinstance(product_check, str) and product_check in _PRODUCT_CHECKS else ''
        key = (_safe_host(url), category, location, _size_bucket(len(html)), check)
        with self._lock:
            self._counts[key] += 1

    def drain_lines(self):
        with self._lock:
            counts = self._counts.copy()
            self._counts.clear()
        by_host = {}
        for (host, category, location, size, check), count in counts.items():
            markers, sizes, checks = by_host.setdefault(host, (Counter(), Counter(), Counter()))
            markers[f'{category}@{location}'] += count
            sizes[size] += count
            if check:
                checks[check] += count

        ordered_hosts = sorted(by_host, key=lambda host: (-sum(by_host[host][0].values()), host))
        lines = []
        for host in ordered_hosts[:12]:
            markers, sizes, checks = by_host[host]
            top_markers = sorted(markers.items(), key=lambda item: (-item[1], item[0]))[:8]
            other_markers = sum(markers.values()) - sum(count for _, count in top_markers)
            marker_text = ','.join(f'{marker}:{count}' for marker, count in top_markers)
            if other_markers:
                marker_text += f',other:{other_markers}'
            size_text = ','.join(f'{size}:{sizes[size]}' for size in sorted(sizes))
            line = f'host={host} count={sum(markers.values())} markers={marker_text} sizes={size_text}'
            if checks:
                line += ' product_checks=' + ','.join(f'{key}:{checks[key]}' for key in sorted(checks))
            lines.append(line)
        if len(ordered_hosts) > 12:
            overflow = ordered_hosts[12:]
            count = sum(sum(by_host[host][0].values()) for host in overflow)
            lines.append(f'other_hosts={len(overflow)} count={count}')
        return lines
