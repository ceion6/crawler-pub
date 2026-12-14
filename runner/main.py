import base64
import hashlib
import os
import re
import sys
import time
import json
import threading
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import cache
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import cloudscraper
import requests
from curl_cffi import requests as curl_requests
from bs4 import BeautifulSoup
from Crypto.Cipher import AES

from runner.report_client import report_results
from runner import http_client
from runner.guard_diagnostics import (
    GuardDiagnostics, PLATFORM_REFERENCE, RAW_CHALLENGE_MARKERS, has_script_only_platform_reference,
)
from runner.host_gate import (
    DEFAULT_HOST_POLICY_OVERRIDES, HostCooldown, HostGate, HostPolicy,
    TRANSIENT_STATUS_CODES, _build_host_gates, _compute_retry_delay,
    _load_host_policy_overrides, _normalize_host, _resolve_host_policy,
    _should_retry_exception, _should_retry_status,
)
from runner.http_client import (
    DEFAULT_REQUEST_HEADERS, HOST_IMPERSONATION_FALLBACKS, TLS_IMPERSONATION_HOSTS,
)
from runner.observations import JsonObservation
from runner.providers import mss_rattrays, mysmokingshop, pipemoment, shopify
from runner.safe_logger import error, info, warn
from runner.strategy_runtime import StrategyRuntime, generic_stock_result
from runner.task_client import pull_task_page


PRICE_PATTERN = re.compile(r'([$€£]\s?\d+(?:[.,]\d{2})?)')
# A signed amount can carry a prefix or suffix denomination and localized separators.
NEGATIVE_PRICE = re.compile(r'^\s*(?:[A-Z]{1,3}\s*)?[$€£¥￥]?\s*[-−]', re.IGNORECASE)
STRATEGY_RUNTIME = StrategyRuntime()
_guard_diagnostics = GuardDiagnostics()
VALID_TIERS = ('low', 'high')
VALID_SOURCE_MODES = ('all', 'subscription', 'baseline', 'catalog')
VALID_RESULT_MODES = ('subscription', 'catalog')
SKIPPED_HOSTS = {
    'smokingpipes.com',
    'www.smokingpipes.com',
}
PIPEUNCLE_HOSTS = {
    'pipeuncle.com',
    'www.pipeuncle.com',
}
FOURNOGGINS_HOSTS = {
    '4noggins.com',
    'www.4noggins.com',
}
SEVENTYCIGARS_HOSTS = {
    '70cigars.com',
    'www.70cigars.com',
}
TOBACCOLIFESTYLE_HOSTS = {
    'tobaccolifestyle.com',
    'www.tobaccolifestyle.com',
}
HAVAHAVANA_HOSTS = {
    'havahavana.com',
    'www.havahavana.com',
}
PIPEMOMENT_HOSTS = {
    'pipemoment.com',
    'www.pipemoment.com',
}
FOURNOGGINS_UCP_ENDPOINT = 'https://4noggins-com.myshopify.com/api/ucp/mcp'
SEVENTYCIGARS_UCP_ENDPOINT = 'https://70cigars.com/api/ucp/mcp'
TOBACCOLIFESTYLE_UCP_ENDPOINT = 'https://tobaccolifestyle.com/api/ucp/mcp'
HAVAHAVANA_UCP_ENDPOINT = 'https://www.havahavana.com/api/ucp/mcp'
PIPEMOMENT_UCP_ENDPOINT = 'https://pipemoment.com/api/ucp/mcp'
PIPEMOMENT_CATALOG_ENDPOINT = (
    'https://pipemoment.com/en/collections/all-pipetobacco/'
    'products.json?limit=250&page=1'
)
UCP_AGENT_PROFILE = 'https://youdou.shop/.well-known/ucp'
# Public response key and API base from the site's current frontend bundle.
PIPEUNCLE_AES_KEY = b'9610371598423434'
PIPEUNCLE_API_BASE = 'https://pipeuncle-prod-afd-end-point-a2gfecefc8drfsgq.a03.azurefd.net/app-api'
_pipemoment_catalog_lock = threading.Lock()
_pipemoment_catalog_cache: Optional[JsonObservation] | bool = None
_shopify_catalog_locks_guard = threading.Lock()
_shopify_catalog_locks = {}
_shopify_catalog_cache: Dict[str, Tuple[Optional[Dict[str, Optional[JsonObservation]]], str]] = {}
_pipeuncle_block_lock = threading.Lock()
_pipeuncle_blocked_reason = ''
SHOPIFY_CATALOG_ENDPOINTS = {
    '4noggins.com': 'https://4noggins.com/collections/tobacco/products.json',
    '70cigars.com': 'https://70cigars.com/collections/pipe-tobacco/products.json',
    'havahavana.com': 'https://www.havahavana.com/collections/pipe-tobacco/products.json',
    'tobaccolifestyle.com': 'https://tobaccolifestyle.com/collections/pipe-tobacco/products.json',
}


@dataclass(frozen=True)
class RunConfig:
    tiers: List[str]
    source_mode: str
    result_mode: str
    page_size: int
    max_workers: int
    refresh_on_first_pull: bool
    shard_total: int
    shard_index: int
    host_gates: Dict[str, 'HostGate'] = field(default_factory=dict, compare=False, repr=False)
    report_replay_safe: bool = False


def _utc_observation_time() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _extract_price(text: str) -> str:
    match = PRICE_PATTERN.search(text)
    return match.group(1) if match else ''


def _format_price(value) -> str:
    if value in (None, ''):
        return ''
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ''
        if text[0] in '$€£¥':
            return text
        value = text
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return str(value).strip()
    return f'${numeric:.2f}'


def _format_shopify_catalog_price(value, host: str) -> str:
    if host not in ('havahavana.com', 'tobaccolifestyle.com'):
        return _format_price(value)
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return ''
    if host == 'havahavana.com':
        return f'£{numeric / 1.2:.2f}'
    return f'HK${numeric:.2f}'


def _format_ucp_price(amount, currency: str = 'USD', divisor: float = 1.0) -> str:
    if not isinstance(currency, str) or not re.fullmatch('[A-Za-z]{3}', currency):
        return ''
    try:
        numeric = float(amount) / 100 / divisor
    except (TypeError, ValueError, ZeroDivisionError):
        return ''

    currency = currency.upper()
    symbol = {
        'USD': '$',
        'GBP': '£',
        'HKD': 'HK$',
        'EUR': '€',
    }.get(currency)
    return f'{symbol}{numeric:.2f}' if symbol else f'{currency} {numeric:.2f}'


def _format_counter(counter: Counter, limit: int = 12) -> str:
    if not counter:
        return ''
    items = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    return ', '.join(f'{key}={value}' for key, value in items[:limit])


def _is_skip_result(result: Dict) -> bool:
    return bool(result.get('skip_update'))


def _build_skip_result(url: str, reason: str) -> Dict:
    return {
        'url': url,
        'fetch_ok': False,
        'in_stock': False,
        'price': '',
        'reason': reason,
        'skip_update': True,
    }


def _extract_pipeuncle_goods_id(url: str) -> str:
    goods_ids = parse_qs(urlparse(url).query).get('id', [])
    if not goods_ids:
        return ''
    goods_id = str(goods_ids[0]).strip()
    return goods_id if goods_id.isdigit() else ''


def _decrypt_pipeuncle_payload(encrypted_text: str) -> Dict:
    raw = base64.b64decode((encrypted_text or '').strip())
    if not raw:
        raise ValueError('empty_pipeuncle_payload')

    plain = AES.new(PIPEUNCLE_AES_KEY, AES.MODE_ECB).decrypt(raw)
    pad_size = plain[-1]
    if pad_size < 1 or pad_size > AES.block_size:
        raise ValueError('invalid_pipeuncle_padding')
    if plain[-pad_size:] != bytes([pad_size]) * pad_size:
        raise ValueError('corrupted_pipeuncle_padding')

    return json.loads(plain[:-pad_size].decode('utf-8'))


def _crawl_pipeuncle_via_api(url: str, gate: Optional[HostGate] = None) -> Dict:
    global _pipeuncle_blocked_reason
    with _pipeuncle_block_lock:
        if _pipeuncle_blocked_reason:
            return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                    'reason': _pipeuncle_blocked_reason}
        result = _fetch_pipeuncle_via_api(url, gate=gate)
        if result.get('reason') in ('pipeuncle_http_403', 'pipeuncle_non_json_response'):
            _pipeuncle_blocked_reason = result['reason']
            warn(f'PipeUncle 本次运行停止重复探测: {_pipeuncle_blocked_reason}')
        return result


def _fetch_pipeuncle_via_api(url: str, gate: Optional[HostGate] = None) -> Dict:
    goods_id = _extract_pipeuncle_goods_id(url)
    if not goods_id:
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': 'pipeuncle_goods_id_missing'}

    api_url = f'{PIPEUNCLE_API_BASE}/product/spu/get-detail?id={goods_id}'
    headers = {
        'Accept': 'application/json, text/plain, */*',
        'Origin': 'https://www.pipeuncle.com',
        'Referer': url,
        'tenant-id': '1',
        'terminal': '40',
        'X-Api-Encrypt': 'true',
    }
    impersonate = os.getenv('MONITOR_HTTP_IMPERSONATE', 'chrome').strip() or 'chrome'

    if gate is not None:
        gate.acquire()
    try:
        response = curl_requests.get(api_url, timeout=20, headers=headers, impersonate=impersonate)
    except Exception as exc:
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'pipeuncle_api_exception:{type(exc).__name__}',
        }
    else:
        if gate is not None:
            gate.observe_response(response)
    finally:
        if gate is not None:
            gate.release()

    if response.status_code != 200:
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'pipeuncle_http_{response.status_code}',
        }

    observed_at = _utc_observation_time()
    encrypted = str(getattr(response, 'headers', {}).get('X-Api-Encrypt', '')).lower() == 'true'
    try:
        payload = _decrypt_pipeuncle_payload(response.text) if encrypted else response.json()
    except Exception as exc:
        body = str(response.text).lower()
        is_html = '<html' in body or '<!doctype html' in body
        stage = 'decrypt_failed' if encrypted else 'json_error'
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': 'pipeuncle_non_json_response' if is_html else f'pipeuncle_{stage}:{type(exc).__name__}',
        }

    if not isinstance(payload, dict):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': 'pipeuncle_invalid_payload'}

    if payload.get('code') in (1008005000, 1008005003):
        return {
            'url': url,
            'fetch_ok': True,
            'in_stock': False,
            'price': '',
            'reason': ('pipeuncle_product_unlisted' if payload['code'] == 1008005003
                       else 'pipeuncle_product_missing'),
            'observed_at': observed_at,
        }

    if payload.get('code') != 0:
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'pipeuncle_api_code_{payload.get("code", "unknown")}',
        }

    detail = payload.get('data')
    if not isinstance(detail, dict):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': 'pipeuncle_invalid_product_data'}

    if str(detail.get('id')) != goods_id:
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': 'pipeuncle_product_id_mismatch'}

    if not isinstance(detail.get('stockStatus'), bool):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': 'pipeuncle_stock_status_missing'}

    price = detail.get('price')

    return {
        'url': url,
        'fetch_ok': True,
        'in_stock': detail['stockStatus'],
        'price': _format_price(float(price) / 100) if isinstance(price, (int, float)) else '',
        'reason': '',
        'observed_at': observed_at,
    }


def _load_shopify_catalog(
    endpoint: str, gate: Optional[HostGate], policy: HostPolicy
) -> Tuple[Optional[Dict[str, Optional[JsonObservation]]], str]:
    return shopify._load_shopify_catalog(sys.modules[__name__], endpoint, gate, policy)


def _crawl_shopify_via_catalog_json(url: str, reason_prefix: str, gate: Optional[HostGate] = None,
                                   policy: Optional[HostPolicy] = None) -> Optional[Dict]:
    return shopify._crawl_shopify_via_catalog_json(
        sys.modules[__name__], url, reason_prefix, gate=gate, policy=policy,
    )


def _crawl_shopify_via_ucp(
    url: str,
    endpoint: str,
    reason_prefix: str,
    price_divisor: float = 1.0,
    search_limit: int = 10,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Dict:
    return shopify._crawl_shopify_via_ucp(
        sys.modules[__name__], url, endpoint, reason_prefix, price_divisor=price_divisor,
        search_limit=search_limit, gate=gate, policy=policy,
    )


def _get_pipemoment_json(
    endpoint: str,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[JsonObservation]:
    return pipemoment._get_pipemoment_json(sys.modules[__name__], endpoint, gate=gate, policy=policy)


def _load_pipemoment_catalog(
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[JsonObservation]:
    return pipemoment._load_pipemoment_catalog(sys.modules[__name__], gate=gate, policy=policy)


def _select_pipemoment_variant(product: Dict, parsed_url) -> Optional[Dict]:
    return pipemoment._select_pipemoment_variant(sys.modules[__name__], product, parsed_url)


def _crawl_pipemoment_via_catalog_json(
    url: str,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[Dict]:
    return pipemoment._crawl_pipemoment_via_catalog_json(
        sys.modules[__name__], url, gate=gate, policy=policy,
    )


def _crawl_pipemoment_via_product_json(
    url: str,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[Dict]:
    return pipemoment._crawl_pipemoment_via_product_json(
        sys.modules[__name__], url, gate=gate, policy=policy,
    )


def _html_guard_reason(html: str, *, script_only_platform_reference=False, mss_document=None) -> str:
    lowered = html.casefold()
    if any(marker in lowered for marker, _ in RAW_CHALLENGE_MARKERS
           if not script_only_platform_reference or marker != PLATFORM_REFERENCE):
        return 'suspicious_page'

    title = re.search(r'<title[^>]*>([^<]*)</title>', lowered)
    if title and re.search(r'\b(?:captcha|just a moment|checking your browser)\b', title.group(1)):
        return 'suspicious_page'

    soup = None
    if 'captcha' in lowered or 'checking your browser' in lowered:
        if mss_document is not None:
            visible_text = mysmokingshop.guard_text(mss_document()).casefold()
        else:
            soup = BeautifulSoup(html, 'lxml')
            for element in soup.select('script, style, noscript, template'):
                element.decompose()
            visible_text = soup.get_text(' ', strip=True).casefold()
        if re.search(
            r'\b(?:checking your browser|(?:please\s+)?(?:complete|solve|enter|verify)\s+'
            r'(?:the\s+|a\s+)?captcha|captcha\s+(?:required|verification))\b',
            visible_text,
        ):
            return 'suspicious_page'
    if len(html) >= 2000:
        return ''

    if soup is None:
        soup = BeautifulSoup(html, 'lxml')
    product = soup.select_one(
        '[itemtype*="Product"], [data-product-id], [id*="product"], [class*="product"]'
    )
    if product is None:
        return 'page_too_short'
    text = product.get_text(' ', strip=True)
    has_price = bool(PRICE_PATTERN.search(text) or product.select_one('[itemprop="price"], [data-price]'))
    has_title = product.find('h1') is not None
    has_stock = re.search(r'\b(?:in stock|out of stock|sold out|add to cart|add to bag|buy now)\b',
                          text.casefold()) is not None
    return '' if has_stock and (has_price or has_title) else 'page_too_short'


def _mss_response(url, response, *, series_card=None):
    html = response.text
    headers = response.headers or {}
    mitigation = headers.get('cf-mitigated') or headers.get('CF-Mitigated')
    challenged = str(mitigation or '').casefold() == 'challenge'
    passive = not mitigation and mysmokingshop.has_passive_site_script(html)
    document = cache(lambda: BeautifulSoup(html, 'lxml')) if len(html) >= 2000 else None
    reason = 'suspicious_page' if challenged else _html_guard_reason(
        html, script_only_platform_reference=passive, mss_document=document)
    if reason:
        if reason == 'suspicious_page':
            _guard_diagnostics.record(url, html, header_challenge=challenged)
        return {'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': reason}
    return mysmokingshop.evaluate(url, response.url, html, passive, soup=document() if document else None,
                                  series_card=series_card)


def _mss_observation(url, response, session, gate):
    observed_at = _utc_observation_time()
    result = _mss_response(url, response)
    if isinstance(result, mss_rattrays.SeriesDetail):
        card = result
        # One ordinary GET of the linked card, without redirects or retrying the
        # parent series. Both pages share the session, robots policy and host gate.
        failure = {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': ''}
        try:
            with http_client.mss_access._get_permitted_product(session, card.url, gate) as detail:
                if detail.status_code != 200:
                    return {**failure, 'reason': f'mss_detail_http_{detail.status_code}'}
                if detail.headers.get('Retry-After'):
                    return {**failure, 'reason': 'mss_detail_retry_after'}
                observed_at = _utc_observation_time()
                result = _mss_response(card.url, detail, series_card=card)
        except requests.RequestException:
            return {**failure, 'reason': 'mss_detail_unavailable'}
    if result.get('fetch_ok'):
        return {'url': url, **result, 'observed_at': observed_at}
    return {'url': url, **result}


def _build_http_client(host: str):
    return http_client.build_http_client(host, curl_requests.Session, cloudscraper.create_scraper)


def _request_with_headers(scraper, url: str, headers: Dict[str, str], use_impersonation: bool):
    return http_client.request_with_headers(scraper, url, headers, use_impersonation, warn)


def _request_once(scraper, url: str, gate: Optional[HostGate], headers: Optional[Dict[str, str]] = None):
    if http_client.mss_access.is_mss_authority(_normalize_host(url)):
        return http_client.mss_access.get_product(scraper, url, gate)
    request_headers = headers or {}
    use_impersonation = _normalize_host(url) in TLS_IMPERSONATION_HOSTS
    if gate is None:
        return _request_with_headers(scraper, url, request_headers, use_impersonation)
    gate.acquire()
    try:
        response = _request_with_headers(scraper, url, request_headers, use_impersonation)
        gate.observe_response(response)
        return response
    finally:
        gate.release()


def _with_price_observation(result: Dict) -> Dict:
    normalized = dict(result)
    normalized.pop('price_observed_at', None)
    price = normalized.get('price')
    if isinstance(price, str):
        # Check the amount without rewriting a provider's denomination or decimal convention.
        amount = re.sub(r'/\s*\d+(?:[.,]\d+)?\s*(?:g|kg|oz|lb|ml)\s*$', '', price, flags=re.I)
        if not any(c.isdecimal() and int(c) > 0 for c in amount) or NEGATIVE_PRICE.match(amount):
            price = normalized['price'] = ''
    elif isinstance(price, (int, float)) and (isinstance(price, bool) or not 0 < price < float('inf')):
        price = normalized['price'] = ''
    observed_at = normalized.get('observed_at')
    if (normalized.get('fetch_ok') is True and isinstance(price, str) and price.strip()
            and isinstance(observed_at, str) and observed_at.strip()):
        normalized['price_observed_at'] = observed_at
    return normalized


def crawl_one(
    task: Dict,
    host_gates: Optional[Dict[str, HostGate]] = None,
    host_policy_overrides: Optional[Dict[str, HostPolicy]] = None,
) -> Dict:
    url = task.get('url', '').strip()
    hostname = (urlparse(url).hostname or '').rstrip('.')
    if hostname == 'dreamingpipes.com' or hostname.endswith('.dreamingpipes.com'):
        return _build_skip_result(url, 'source_permission_paused')
    if hostname in PIPEUNCLE_HOSTS and os.getenv('MONITOR_PIPEUNCLE_PAUSED', '').strip().lower() == 'true':
        return _build_skip_result(url, 'pipeuncle_source_unavailable_paused')

    host = _normalize_host(url)
    gate = host_gates.get(host) if host_gates else None
    try:
        if gate is not None:
            gate.check_cooldown()
        return _with_price_observation(_crawl_one_with_gate(task, host_gates, host_policy_overrides))
    except HostCooldown as exc:
        return {'url': task.get('url', ''), 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'host_cooldown:http_{exc.status_code}',
                'retry_after_seconds': round(exc.remaining, 1)}
    except (ValueError, TypeError, AttributeError, LookupError, ArithmeticError) as exc:
        # Isolate malformed product data, then flag the run after its other pages are recorded.
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'task_data_error:{type(exc).__name__[:64]}'}


def _crawl_one_with_gate(
    task: Dict,
    host_gates: Optional[Dict[str, HostGate]] = None,
    host_policy_overrides: Optional[Dict[str, HostPolicy]] = None,
) -> Dict:
    url = task.get('url', '').strip()
    if not url:
        return {'url': '', 'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': 'empty_url'}

    host = _normalize_host(url)
    host_gate = host_gates.get(host) if host_gates else None
    if host in SKIPPED_HOSTS:
        return _build_skip_result(url, 'skipped_smokingpipes')
    if (urlparse(url).hostname or '').rstrip('.') in PIPEUNCLE_HOSTS:
        return _crawl_pipeuncle_via_api(url, gate=host_gate)
    if host.removeprefix('www.') in SHOPIFY_CATALOG_ENDPOINTS or host in PIPEMOMENT_HOSTS:
        if shopify.requested_variant(urlparse(url)) is None:
            return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                    'reason': 'shopify_variant_invalid'}
    if host in FOURNOGGINS_HOSTS:
        catalog_result = _crawl_shopify_via_catalog_json(
            url, 'fournoggins', gate=host_gate, policy=_resolve_host_policy(host, host_policy_overrides),
        )
        if catalog_result is not None:
            return catalog_result
        return _crawl_shopify_via_ucp(
            url,
            FOURNOGGINS_UCP_ENDPOINT,
            'fournoggins',
            gate=host_gate,
            policy=_resolve_host_policy(host, host_policy_overrides),
        )
    if host in SEVENTYCIGARS_HOSTS:
        catalog_result = _crawl_shopify_via_catalog_json(
            url, 'seventycigars', gate=host_gate, policy=_resolve_host_policy(host, host_policy_overrides),
        )
        if catalog_result is not None:
            return catalog_result
        return _crawl_shopify_via_ucp(
            url,
            SEVENTYCIGARS_UCP_ENDPOINT,
            'seventycigars',
            gate=host_gate,
            policy=_resolve_host_policy(host, host_policy_overrides),
        )
    if host in TOBACCOLIFESTYLE_HOSTS:
        host_policy = _resolve_host_policy(host, host_policy_overrides)
        catalog_result = _crawl_shopify_via_catalog_json(
            url, 'tobaccolifestyle', gate=host_gate, policy=host_policy,
        )
        if catalog_result is not None:
            return catalog_result
        return _crawl_shopify_via_ucp(
            url,
            TOBACCOLIFESTYLE_UCP_ENDPOINT,
            'tobaccolifestyle',
            gate=host_gate,
            policy=host_policy,
        )
    if host in HAVAHAVANA_HOSTS:
        host_policy = _resolve_host_policy(host, host_policy_overrides)
        catalog_result = _crawl_shopify_via_catalog_json(
            url, 'havahavana', gate=host_gate, policy=host_policy,
        )
        if catalog_result is not None:
            return catalog_result
        return _crawl_shopify_via_ucp(
            url,
            HAVAHAVANA_UCP_ENDPOINT,
            'havahavana',
            price_divisor=1.2,
            gate=host_gate,
            policy=host_policy,
        )
    if host in PIPEMOMENT_HOSTS:
        pipemoment_policy = _resolve_host_policy(host, host_policy_overrides)
        catalog_json_result = _crawl_pipemoment_via_catalog_json(
            url,
            gate=host_gate,
            policy=pipemoment_policy,
        )
        if catalog_json_result is not None:
            return catalog_json_result
        product_json_result = _crawl_pipemoment_via_product_json(
            url,
            gate=host_gate,
            policy=pipemoment_policy,
        )
        if product_json_result is not None:
            return product_json_result
        return _crawl_shopify_via_ucp(
            url,
            PIPEMOMENT_UCP_ENDPOINT,
            'pipemoment',
            search_limit=50,
            gate=host_gate,
            policy=pipemoment_policy,
        )

    host_policy = _resolve_host_policy(host, host_policy_overrides)
    if STRATEGY_RUNTIME.requires_selenium(task):
        return {'url': url, **STRATEGY_RUNTIME.evaluate(task, '')}

    scraper = _build_http_client(host)
    try:
        request_headers = STRATEGY_RUNTIME.get_request_headers(task)
        for attempt in range(1, host_policy.max_attempts + 1):
            try:
                response = _request_once(scraper, url, host_gate, headers=request_headers)
                if response.status_code != 200:
                    if attempt < host_policy.max_attempts and _should_retry_status(response.status_code):
                        delay = _compute_retry_delay(attempt, host_policy, response=response)
                        warn(
                            f'请求返回 {response.status_code}，准备重试 host={host} '
                            f'attempt={attempt}/{host_policy.max_attempts} delay={delay:.1f}s'
                        )
                        time.sleep(delay)
                        continue
                    return {
                        'url': url,
                        'fetch_ok': False,
                        'in_stock': False,
                        'price': '',
                        'reason': f'http_{response.status_code}',
                    }
                if host.removeprefix('www.') == 'mysmokingshop.co.uk':
                    return _mss_observation(url, response, scraper, host_gate)
                html = response.text
                headers = getattr(response, 'headers', None) or {}
                mitigation = headers.get('cf-mitigated') or headers.get('CF-Mitigated')
                challenged = str(mitigation or '').casefold() == 'challenge'
                # These shops have returned complete product documents with an injected script.
                # Actual challenge responses and explicit challenge markup still fail closed.
                verify_document = (not challenged and host.removeprefix('www.') in
                                   {'cgarsltd.co.uk', 'gqtobaccos.com'}
                                   and has_script_only_platform_reference(html))
                guard_reason = ('suspicious_page' if challenged else _html_guard_reason(
                    html, script_only_platform_reference=verify_document))
                if guard_reason:
                    if guard_reason == 'suspicious_page':
                        _guard_diagnostics.record(url, html, header_challenge=challenged)
                    return {'url': url, 'fetch_ok': False, 'in_stock': False,
                            'price': '', 'reason': guard_reason}
                observed_at = _utc_observation_time()
                if verify_document:
                    result = STRATEGY_RUNTIME.evaluate(task, html, require_product_document=True)
                    if not result or not result.get('fetch_ok'):
                        _guard_diagnostics.record(url, html, product_check=(
                            result.get('product_check') if result else 'site_check_unavailable'))
                        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                                'reason': (result or {}).get('reason') or 'incomplete_product_page'}
                else:
                    result = STRATEGY_RUNTIME.evaluate(task, html)
                if not result:
                    text = BeautifulSoup(html, 'lxml').get_text(' ', strip=True)
                    result = {**generic_stock_result(text), 'price': _extract_price(text)}
                if result.get('fetch_ok'):
                    return {'url': url, **result, 'observed_at': observed_at}
                return {'url': url, **result}
            except http_client.mss_access.SourcePolicyError as exc:
                return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': str(exc)}
            except HostCooldown:
                raise
            except Exception as exc:
                if attempt < host_policy.max_attempts and _should_retry_exception(exc):
                    delay = _compute_retry_delay(attempt, host_policy)
                    warn(
                        f'请求异常，准备重试 host={host} exception={type(exc).__name__} '
                        f'attempt={attempt}/{host_policy.max_attempts} delay={delay:.1f}s'
                    )
                    time.sleep(delay)
                    continue
                return {
                    'url': url,
                    'fetch_ok': False,
                    'in_stock': False,
                    'price': '',
                    'reason': f'exception:{type(exc).__name__}',
                }
    finally:
        scraper.close()


def _interleave_tasks_by_host(tasks: List[Dict]) -> List[Dict]:
    groups = {}
    for task in tasks:
        host = _normalize_host(task.get('url', '')).removeprefix('www.')
        groups.setdefault(host, deque()).append(task)
    hosts = deque(groups)
    ordered = []
    while hosts:
        host = hosts.popleft()
        ordered.append(groups[host].popleft())
        if groups[host]:
            hosts.append(host)
    return ordered


def crawl_all(tasks: List[Dict], max_workers: int,
              host_gates: Optional[Dict[str, HostGate]] = None) -> List[Dict]:
    results: List[Dict] = []
    host_policy_overrides = _load_host_policy_overrides()
    host_gates = _build_host_gates(tasks, host_policy_overrides, existing=host_gates)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(crawl_one, t, host_gates, host_policy_overrides)
                   for t in _interleave_tasks_by_host(tasks)]
        for future in as_completed(futures):
            results.append(future.result())
    return results


def _parse_bool(raw: str, default: bool = False) -> bool:
    text = (raw or '').strip().lower()
    if not text:
        return default
    return text in {'1', 'true', 'yes', 'y', 'on'}


def _parse_tiers(raw: str) -> List[str]:
    tiers: List[str] = []
    for part in (raw or '').split(','):
        tier = part.strip().lower()
        if tier in VALID_TIERS and tier not in tiers:
            tiers.append(tier)
    return tiers or ['low']


def _parse_shard_config() -> Tuple[int, int]:
    shard_total = max(1, int(os.getenv('MONITOR_SHARD_TOTAL', '1')))
    shard_index = int(os.getenv('MONITOR_SHARD_INDEX', '0'))
    if shard_index < 0 or shard_index >= shard_total:
        raise ValueError(f'MONITOR_SHARD_INDEX 超出范围: index={shard_index} total={shard_total}')
    return shard_total, shard_index


def _task_shard_key(task: Dict) -> str:
    url = str(task.get('url', '') or '').strip()
    if url:
        return url
    payload = {
        'product_name': str(task.get('product_name', '') or ''),
        'site_name': str(task.get('site_name', '') or ''),
        'brand': str(task.get('brand', '') or ''),
        'category': str(task.get('category', '') or ''),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _task_belongs_to_shard(task: Dict, shard_total: int, shard_index: int) -> bool:
    if shard_total <= 1:
        return True
    key = _task_shard_key(task).encode('utf-8')
    digest = hashlib.sha256(key).digest()
    bucket = int.from_bytes(digest[:8], 'big') % shard_total
    return bucket == shard_index


def _filter_tasks_for_shard(tasks: List[Dict], shard_total: int, shard_index: int) -> List[Dict]:
    if shard_total <= 1:
        return list(tasks)
    return [task for task in tasks if _task_belongs_to_shard(task, shard_total, shard_index)]


def _load_run_config() -> RunConfig:
    raw_tiers = os.getenv('MONITOR_TIERS') or os.getenv('MONITOR_TIER', 'low')
    source_mode = (os.getenv('MONITOR_SOURCE_MODE', 'all') or 'all').strip().lower()
    if source_mode not in VALID_SOURCE_MODES:
        source_mode = 'all'
    result_mode = (os.getenv('MONITOR_RESULT_MODE', '') or '').strip().lower()
    if result_mode not in VALID_RESULT_MODES:
        result_mode = 'catalog' if source_mode == 'catalog' else 'subscription'

    page_size_raw = os.getenv('MONITOR_PAGE_SIZE') or os.getenv('MONITOR_TASK_LIMIT', '200')
    page_size = max(1, int(page_size_raw))
    max_workers = max(1, int(os.getenv('MAX_WORKERS', '12')))
    refresh_on_first_pull = _parse_bool(os.getenv('MONITOR_REFRESH_ON_FIRST_PULL', 'true'), default=True)
    shard_total, shard_index = _parse_shard_config()

    return RunConfig(
        tiers=_parse_tiers(raw_tiers),
        source_mode=source_mode,
        result_mode=result_mode,
        page_size=page_size,
        max_workers=max_workers,
        refresh_on_first_pull=refresh_on_first_pull,
        shard_total=shard_total,
        shard_index=shard_index,
    )


def _summarize_results(results: List[Dict]) -> Dict[str, int]:
    reportable_results = [row for row in results if not _is_skip_result(row)]
    skipped_count = len(results) - len(reportable_results)
    ok_count = sum(1 for row in reportable_results if row.get('fetch_ok'))
    stock_count = sum(1 for row in reportable_results if row.get('in_stock'))
    failed_count = len(reportable_results) - ok_count
    return {
        'total': len(results),
        'reported': len(reportable_results),
        'ok': ok_count,
        'failed': failed_count,
        'skipped': skipped_count,
        'in_stock': stock_count,
    }


def _summarize_issues(results: List[Dict]) -> Tuple[Counter, Counter]:
    reason_counts: Counter = Counter()
    host_counts: Counter = Counter()
    for row in results:
        if row.get('fetch_ok') and not _is_skip_result(row):
            continue
        reason = str(row.get('reason', '') or 'unknown').strip() or 'unknown'
        host = _normalize_host(row.get('url', '')) or 'unknown'
        reason_counts[reason] += 1
        host_counts[host] += 1
    return reason_counts, host_counts


def _summarize_sites(results: List[Dict]) -> Dict[str, Counter]:
    sites: Dict[str, Counter] = {}
    for row in results:
        host = _normalize_host(row.get('url', '')).removeprefix('www.') or 'unknown'
        counts = sites.setdefault(host, Counter(total=0, ok=0, failed=0, skipped=0, cooldown=0))
        counts['total'] += 1
        if _is_skip_result(row):
            counts['skipped'] += 1
        elif row.get('fetch_ok'):
            counts['ok'] += 1
        else:
            counts['failed'] += 1
            if str(row.get('reason', '')).startswith('host_cooldown:'):
                counts['cooldown'] += 1
    return sites


def _log_issue_summary(scope: str, run_id: str, tier: str, source_mode: str, page_index: Optional[int], reason_counts: Counter, host_counts: Counter) -> None:
    if not reason_counts:
        return
    page_suffix = '' if page_index is None else f' page={page_index}'
    warn(
        f'{scope}问题聚合 run_id={run_id} tier={tier} source_mode={source_mode}'
        f'{page_suffix} reasons={_format_counter(reason_counts)}'
    )
    warn(
        f'{scope}站点聚合 run_id={run_id} tier={tier} source_mode={source_mode}'
        f'{page_suffix} hosts={_format_counter(host_counts)}'
    )


def _process_task_page(run_id: str, tier: str, config: RunConfig, page_index: int, offset: int, tasks: List[Dict],
                       *, server_sharded: bool = False) -> Dict[str, object]:
    filtered_tasks = _filter_tasks_for_shard(tasks, config.shard_total, config.shard_index)
    if server_sharded and len(filtered_tasks) != len(tasks):
        raise RuntimeError('拉取任务响应无效：分片包含错误的任务')
    info(
        f'开始执行任务，tier={tier} source_mode={config.source_mode} '
        f'page={page_index} offset={offset} shard={config.shard_index + 1}/{config.shard_total} '
        f'原始任务数={len(tasks)} 分片任务数={len(filtered_tasks)}'
    )
    if not filtered_tasks:
        return {
            'total': 0,
            'reported': 0,
            'ok': 0,
            'failed': 0,
            'skipped': 0,
            'in_stock': 0,
            'updated': 0,
            'reason_counts': Counter(),
            'host_counts': Counter(),
            'site_summaries': {},
        }

    results = crawl_all(filtered_tasks, max_workers=config.max_workers, host_gates=config.host_gates)
    for detail in _guard_diagnostics.drain_lines():
        warn(f'页HTTP200守卫诊断 run_id={run_id} tier={tier} page={page_index} {detail}')
    summary = _summarize_results(results)
    reason_counts, host_counts = _summarize_issues(results)
    reportable_results = [row for row in results if not _is_skip_result(row)]
    payload = {'updated': 0, 'push_enabled': False}
    if reportable_results:
        payload = report_results(run_id=run_id, results=reportable_results, result_mode=config.result_mode,
                                 replay_safe=config.report_replay_safe)
    info(
        f'页执行完成 run_id={run_id} tier={tier} source_mode={config.source_mode} '
        f'page={page_index} shard={config.shard_index + 1}/{config.shard_total} '
        f'total={summary["total"]} reported={summary["reported"]} '
        f'ok={summary["ok"]} failed={summary["failed"]} skipped={summary["skipped"]} '
        f'in_stock={summary["in_stock"]} updated={payload["updated"]} '
        f'push_enabled={payload.get("push_enabled", False)}'
    )
    _log_issue_summary('页', run_id, tier, config.source_mode, page_index, reason_counts, host_counts)
    return {
        'total': summary['total'],
        'reported': summary['reported'],
        'ok': summary['ok'],
        'failed': summary['failed'],
        'skipped': summary['skipped'],
        'in_stock': summary['in_stock'],
        'updated': payload['updated'],
        'reason_counts': reason_counts,
        'host_counts': host_counts,
        'site_summaries': _summarize_sites(results),
    }


def _check_run_health(totals: Dict[str, int], reason_counts: Counter,
                      site_summaries: Optional[Dict[str, Counter]] = None, *,
                      empty_run_message: str = '') -> None:
    reported = totals['reported']
    failed = totals['failed']
    failure_rate = failed / reported if reported else 0.0
    summary_path = os.getenv('GITHUB_STEP_SUMMARY', '').strip()
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as summary:
            summary.write(
                f'## Crawl results\n\n'
                f'Processed: {totals["total"]}; succeeded: {totals["ok"]}; '
                f'failed: {failed}; skipped: {totals["skipped"]}.\n\n'
                f'Newly recorded by server: {totals["updated"]} of {reported} reported.\n\n'
                f'Failure rate (excluding skips): {failure_rate:.1%}.\n\n'
            )
            if empty_run_message:
                summary.write(f'{empty_run_message}\n\n')
            for reason, count in reason_counts.most_common(20):
                summary.write(f'- `{reason}`: {count}\n')
            if site_summaries:
                summary.write('\n| Site | Total | OK | Failed | Cooldown affected | Expected skips |\n'
                              '|---|---:|---:|---:|---:|---:|\n')
                for host, counts in sorted(site_summaries.items()):
                    summary.write(f'| {host} | {counts["total"]} | {counts["ok"]} | '
                                  f'{counts["failed"]} | {counts["cooldown"]} | {counts["skipped"]} |\n')
    for host, counts in sorted((site_summaries or {}).items()):
        info(f'站点健康 host={host} total={counts["total"]} ok={counts["ok"]} '
             f'failed={counts["failed"]} cooldown={counts["cooldown"]} skipped={counts["skipped"]}')
        if counts['failed'] and not counts['ok']:
            print(f'::warning::No successful fetches for {host}; failed={counts["failed"]}, '
                  f'cooldown={counts["cooldown"]}.')
    paused_pipeuncle = reason_counts.get('pipeuncle_source_unavailable_paused', 0)
    if paused_pipeuncle:
        print(f'::warning::PipeUncle source paused; {paused_pipeuncle} listings not fetched or reported. '
              'Last confirmed observations are retained; verify authorized source before enabling.')
    if failed:
        print(f'::warning::Crawler failed {failed}/{reported} fetches ({failure_rate:.1%}); inspect the crawl summary.')
    data_errors = sum(count for reason, count in reason_counts.items() if reason.startswith('task_data_error:'))
    if data_errors:
        raise RuntimeError(f'task_data_errors:{data_errors}')
    if (reported and totals['ok'] == 0) or (failed >= 10 and failure_rate >= 0.2):
        raise RuntimeError(f'crawl_failure_rate:{failed}/{reported}')


def _mixed_catalog_batches(tier, config, first_page, pending):
    size = config.page_size
    if len(pending) > size:
        pending.sort(key=lambda task: (hashlib.sha256(task['url'].encode()).digest(), task['url']))
        last_page = first_page + (len(pending) - 1) // size
        info(f'目录分页重排 tier={tier} source_pages={first_page}-{last_page} '
             f'execution_batches={first_page}-{last_page} tasks={len(pending)}')
    for start in range(0, len(pending), size):
        yield tier, config, first_page + start // size, first_page * size + start, pending[start:start + size], True
    pending.clear()


def _task_batches(config):
    refresh_on_this_page = config.refresh_on_first_pull
    cursor_mode = None
    requested_shard = ((config.shard_total, config.shard_index)
                       if config.source_mode == 'catalog' and 2 <= config.shard_total <= 64 else None)
    server_sharded = False

    window_pages = min(20, 2000 // config.page_size)
    for tier in config.tiers:
        pending = []
        first_pending = 0
        offset = 0
        page_index = 0
        after_url = ''
        while True:
            try:
                payload = pull_task_page(
                    tier=tier,
                    limit=config.page_size,
                    offset=offset if cursor_mode is False else 0,
                    refresh=refresh_on_this_page,
                    source_mode=config.source_mode,
                    after_url=after_url if cursor_mode is not False else None,
                    catalog_shard=requested_shard,
                )
                refresh_on_this_page = False
                if 'catalog_shard_v1' in payload:
                    server_sharded = True
                elif server_sharded:
                    raise RuntimeError('拉取任务响应无效：服务端丢失分片确认')
                else:
                    # An older server supplied all targets. Keep client-side sharding for this run.
                    requested_shard = None
                if cursor_mode is None:
                    # Negotiate once per run. Switching mid-run could skip tasks.
                    cursor_mode = 'next_after_url' in payload
                if cursor_mode:
                    if 'next_after_url' not in payload:
                        raise RuntimeError('拉取任务响应无效：服务端丢失任务游标')
                    after_url = payload['next_after_url']
                config = replace(config, report_replay_safe=payload.get('report_replay_safe') is True)
                tasks = payload['tasks']

                if server_sharded and any(not _task_belongs_to_shard(task, config.shard_total, config.shard_index)
                                          for task in tasks):
                    raise RuntimeError('拉取任务响应无效：分片包含错误的任务')
            except Exception as exc:
                if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (401, 403):
                    raise  # The control plane withdrew access, including outstanding work.
                # Complete verified work once. A failed pull no longer confirms replay support.
                yield from _mixed_catalog_batches(tier, replace(config, report_replay_safe=False),
                                                  first_pending, pending)
                raise

            last_page = after_url is None if cursor_mode else len(tasks) < config.page_size
            can_mix = (page_index > 0 and window_pages >= 2 and config.max_workers > 1
                       and config.source_mode == config.result_mode == 'catalog'
                       and cursor_mode and server_sharded and config.report_replay_safe)
            if not can_mix:
                # Flush previously confirmed metadata separately if replay support disappears.
                # Its upload also uses the latest server acknowledgement for retry safety.
                yield from _mixed_catalog_batches(tier, config, first_pending, pending)
                if tasks:
                    yield tier, config, page_index, offset, tasks, server_sharded
            elif tasks:
                if not pending:
                    first_pending = page_index
                pending.extend(tasks)
            if pending and (last_page or len(pending) >= window_pages * config.page_size):
                yield from _mixed_catalog_batches(tier, config, first_pending, pending)
            if not tasks and page_index == 0:
                warn(f'任务为空，tier={tier} source_mode={config.source_mode}')
            if not tasks or last_page:
                break
            offset += len(tasks)
            page_index += 1


def main() -> None:
    config = _load_run_config()
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    _guard_diagnostics.clear()
    http_client.mss_access.reset()

    start = time.time()
    STRATEGY_RUNTIME.load()
    info(
        f'运行配置 tiers={",".join(config.tiers)} source_mode={config.source_mode} '
        f'result_mode={config.result_mode} page_size={config.page_size} '
        f'max_workers={config.max_workers} shard={config.shard_index + 1}/{config.shard_total}'
    )
    totals = {
        'total': 0,
        'reported': 0,
        'ok': 0,
        'failed': 0,
        'skipped': 0,
        'in_stock': 0,
        'updated': 0,
    }
    run_reason_counts: Counter = Counter()
    run_host_counts: Counter = Counter()
    run_site_summaries: Dict[str, Counter] = {}
    fetched_any_task = False
    for tier, batch_config, batch_index, offset, tasks, server_sharded in _task_batches(config):
        fetched_any_task = True
        page_totals = _process_task_page(run_id, tier, batch_config, batch_index, offset, tasks,
                                         server_sharded=server_sharded)
        del tasks  # Release the previous batch before the next metadata window is filled.
        for key in totals:
            totals[key] += page_totals[key]
        run_reason_counts.update(page_totals['reason_counts'])
        run_host_counts.update(page_totals['host_counts'])
        for host, counts in page_totals['site_summaries'].items():
            run_site_summaries.setdefault(host, Counter()).update(counts)

    empty_run_message = ''
    if not fetched_any_task:
        empty_run_message = 'No tasks available for the selected source and tiers.'
        if config.source_mode == 'catalog':
            print(f'::warning::{empty_run_message} Check the catalog task source.')
    elif not totals['total']:
        empty_run_message = 'Tasks were available, but none matched this shard.'

    elapsed = time.time() - start
    info(
        f'运行结束 run_id={run_id} total={totals["total"]} reported={totals["reported"]} '
        f'ok={totals["ok"]} failed={totals["failed"]} skipped={totals["skipped"]} '
        f'in_stock={totals["in_stock"]} updated={totals["updated"]} '
        f'elapsed={elapsed:.1f}s'
    )
    _log_issue_summary('运行', run_id, 'all', config.source_mode, None, run_reason_counts, run_host_counts)
    _check_run_health(totals, run_reason_counts, run_site_summaries, empty_run_message=empty_run_message)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        error(f'执行失败: {type(exc).__name__}')
        raise
