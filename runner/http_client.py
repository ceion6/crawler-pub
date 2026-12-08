import os
from typing import Callable, Dict

import requests

from runner import mss_access
from runner.host_gate import _normalize_host


TLS_IMPERSONATION_HOSTS = {
    'smokingpipes.com',
    'www.smokingpipes.com',
    '4noggins.com',
    'www.4noggins.com',
    '70cigars.com',
    'www.70cigars.com',
    'cgarsltd.co.uk',
    'www.cgarsltd.co.uk',
    'havahavana.com',
    'www.havahavana.com',
    'tobaccolifestyle.com',
    'www.tobaccolifestyle.com',
    'pipemoment.com',
    'www.pipemoment.com',
}
HOST_IMPERSONATION_FALLBACKS = {
    'cgarsltd.co.uk': ('chrome', 'chrome136', 'chrome131', 'chrome124', 'edge101'),
    'www.cgarsltd.co.uk': ('chrome', 'chrome136', 'chrome131', 'chrome124', 'edge101'),
}
DEFAULT_REQUEST_HEADERS = {
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Cache-Control': 'no-cache',
    'Pragma': 'no-cache',
    'Upgrade-Insecure-Requests': '1',
}


def build_http_client(host: str, curl_session_factory: Callable, scraper_factory: Callable):
    if mss_access.is_mss_authority(host):
        return requests.Session()
    if host in TLS_IMPERSONATION_HOSTS:
        return curl_session_factory()
    return scraper_factory()


def request_with_headers(scraper, url: str, headers: Dict[str, str],
                         use_impersonation: bool, warn: Callable):
    request_headers = dict(DEFAULT_REQUEST_HEADERS)
    request_headers.update(headers or {})
    if use_impersonation:
        host = _normalize_host(url)
        impersonate = os.getenv('MONITOR_HTTP_IMPERSONATE', 'chrome').strip() or 'chrome'
        variants = [impersonate]
        for candidate in HOST_IMPERSONATION_FALLBACKS.get(host, ()):
            if candidate not in variants:
                variants.append(candidate)
        response = None
        last_exception = None
        for candidate in variants:
            try:
                response = scraper.get(url, timeout=20, headers=request_headers, impersonate=candidate)
            except Exception as exc:
                last_exception = exc
                warn(f'TLS impersonation profile failed host={host} profile={candidate} exception={type(exc).__name__}')
                continue
            if response.status_code != 403:
                return response
        if response is not None:
            return response
        if last_exception is not None:
            raise last_exception
        raise RuntimeError('all_impersonation_profiles_failed')
    return scraper.get(url, timeout=20, headers=request_headers)
