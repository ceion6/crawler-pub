from __future__ import annotations

import os
import re
import threading
import time
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import requests
from curl_cffi import requests as curl_requests
from requests import RequestException

from runner.host_gate import HostGate, HostPolicy
from runner.observations import JsonObservation


def _shopify_variant_id(value) -> str:
    """Accept only a complete numeric Shopify variant ID or its canonical GID."""
    text = str(value)
    prefix = 'gid://shopify/ProductVariant/'
    if text.startswith(prefix):
        text = text[len(prefix):]
    return text if text.isascii() and text.isdigit() else ''


def _load_shopify_catalog(ctx,
    endpoint: str, gate: Optional[HostGate], policy: HostPolicy
) -> Tuple[Optional[Dict[str, JsonObservation]], str]:
    # Keep both successful catalogs and failures for this run. A blocked feed
    # must not be requested again for every product or every task page.
    with ctx._shopify_catalog_locks_guard:
        endpoint_lock = ctx._shopify_catalog_locks.get(endpoint)
        if endpoint_lock is None:
            endpoint_lock = ctx._shopify_catalog_locks[endpoint] = threading.Lock()
    with endpoint_lock:
        if endpoint in ctx._shopify_catalog_cache:
            return ctx._shopify_catalog_cache[endpoint]
        catalog: Dict[str, JsonObservation] = {}
        reason = ''
        for page in range(1, 41):
            response = None
            for attempt in range(1, policy.max_attempts + 1):
                if gate is not None:
                    gate.acquire()
                try:
                    response = requests.get(
                        f'{endpoint}?limit=250&page={page}',
                        timeout=20,
                        headers={'Accept': 'application/json'},
                    )
                except RequestException as exc:
                    reason = f'exception:{type(exc).__name__}'
                    if attempt < policy.max_attempts:
                        time.sleep(ctx._compute_retry_delay(attempt, policy))
                        continue
                    break
                else:
                    if gate is not None:
                        gate.observe_response(response)
                finally:
                    if gate is not None:
                        gate.release()
                if response.status_code in ctx.TRANSIENT_STATUS_CODES and attempt < policy.max_attempts:
                    time.sleep(ctx._compute_retry_delay(attempt, policy, response=response))
                    continue
                reason = '' if response.status_code == 200 else f'http_{response.status_code}'
                break
            if reason or response is None:
                reason = reason or 'no_response'
                break
            observed_at = ctx._utc_observation_time()
            try:
                payload = response.json()
            except ValueError:
                reason = 'invalid_json'
                break
            products = payload.get('products') if isinstance(payload, dict) else None
            if not isinstance(products, list) or any(
                not isinstance(p, dict) or not p.get('handle') for p in products
            ):
                reason = 'invalid_products'
                break
            if products and all(p['handle'] in catalog for p in products):
                reason = 'pagination_repeated'
                break
            catalog.update({p['handle']: JsonObservation(p, observed_at) for p in products})
            if len(products) < 250:
                ctx._shopify_catalog_cache[endpoint] = (catalog, '')
                ctx.info(f'商品目录已加载 host={urlparse(endpoint).netloc} pages={page} products={len(catalog)}')
                return catalog, ''
        reason = reason or 'pagination_limit'
        ctx._shopify_catalog_cache[endpoint] = (None, reason)
        return None, reason


def _crawl_shopify_via_catalog_json(ctx, url: str, reason_prefix: str, gate: Optional[HostGate] = None,
                                   policy: Optional[HostPolicy] = None) -> Optional[Dict]:
    parsed = urlparse(url)
    host = ctx._normalize_host(url)
    host = host.removeprefix('www.')
    endpoint = ctx.SHOPIFY_CATALOG_ENDPOINTS.get(host)
    if endpoint is None:
        return None
    parts = [part for part in parsed.path.split('/') if part]
    try:
        handle = unquote(parts[parts.index('products') + 1])
    except (ValueError, IndexError):
        return None
    if parts and re.fullmatch(r'[a-z]{2}(?:-[a-z]{2})?', parts[0]):
        locale = parts[0]
        endpoint_parts = urlparse(endpoint)
        endpoint = f'{endpoint_parts.scheme}://{endpoint_parts.netloc}/{locale}{endpoint_parts.path}'
    catalog, reason = ctx._load_shopify_catalog(endpoint, gate, policy or ctx._resolve_host_policy(host))
    if reason:
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'{reason_prefix}_catalog_{reason}'}
    product = catalog.get(handle) if catalog else None
    if product is None:
        # The collection may omit a listing or it may have been renamed.
        # Preserve the existing UCP lookup instead of inventing out-of-stock.
        return None
    selected = ctx._select_pipemoment_variant(product.payload, parsed)
    if selected is None:
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'{reason_prefix}_catalog_variant_missing'}
    return {'url': url, 'fetch_ok': True, 'in_stock': selected['in_stock'],
            'price': ctx._format_shopify_catalog_price(selected['variant'].get('price'), host), 'reason': '',
            'observed_at': product.observed_at}


def _crawl_shopify_via_ucp(ctx,
    url: str,
    endpoint: str,
    reason_prefix: str,
    price_divisor: float = 1.0,
    search_limit: int = 10,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Dict:
    path_parts = [part for part in urlparse(url).path.split('/') if part]
    try:
        products_index = path_parts.index('products')
        handle = path_parts[products_index + 1]
    except (ValueError, IndexError):
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'{reason_prefix}_handle_missing',
        }

    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    }
    request_payload = {
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/call',
        'params': {
            'name': 'search_catalog',
            'arguments': {
                'meta': {
                    'ucp-agent': {
                        'profile': ctx.UCP_AGENT_PROFILE,
                    }
                },
                'catalog': {
                    'query': handle.replace('-', ' '),
                    'pagination': {'limit': search_limit},
                },
            },
        },
    }
    impersonate = os.getenv('MONITOR_HTTP_IMPERSONATE', 'chrome').strip() or 'chrome'
    request_policy = policy or ctx._resolve_host_policy(ctx._normalize_host(url))

    response = None
    for attempt in range(1, request_policy.max_attempts + 1):
        if gate is not None:
            gate.acquire()
        try:
            response = curl_requests.post(
                endpoint,
                timeout=30,
                headers=headers,
                json=request_payload,
                impersonate=impersonate,
            )
        except Exception as exc:
            if attempt < request_policy.max_attempts:
                time.sleep(ctx._compute_retry_delay(attempt, request_policy))
                continue
            return {
                'url': url,
                'fetch_ok': False,
                'in_stock': False,
                'price': '',
                'reason': f'{reason_prefix}_api_exception:{type(exc).__name__}',
            }
        else:
            if gate is not None:
                gate.observe_response(response)
        finally:
            if gate is not None:
                gate.release()

        if response.status_code in ctx.TRANSIENT_STATUS_CODES and attempt < request_policy.max_attempts:
            time.sleep(ctx._compute_retry_delay(attempt, request_policy, response=response))
            continue
        break

    if response is None or response.status_code != 200:
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'{reason_prefix}_http_{response.status_code if response is not None else "unknown"}',
        }

    observed_at = ctx._utc_observation_time()
    try:
        payload = response.json()
    except ValueError as exc:
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'{reason_prefix}_json_error:{type(exc).__name__}',
        }

    if not isinstance(payload, dict):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': f'{reason_prefix}_ucp_invalid'}

    if payload.get('error'):
        error_code = payload['error'].get('code', 'unknown') if isinstance(payload['error'], dict) else 'unknown'
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'{reason_prefix}_ucp_error_{error_code}',
        }

    result = payload.get('result')
    if not isinstance(result, dict) or result.get('isError'):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': f'{reason_prefix}_ucp_invalid'}

    structured_content = result.get('structuredContent')
    products = structured_content.get('products', []) if isinstance(structured_content, dict) else []
    if not isinstance(products, list):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'{reason_prefix}_ucp_products_invalid'}
    requested_variant = (parse_qs(urlparse(url).query).get('variant') or [''])[0]
    requested_id = _shopify_variant_id(requested_variant) if requested_variant else ''
    product = next(
        (item for item in products if isinstance(item, dict) and item.get('handle') == handle),
        None,
    )
    if product is None:
        # A similar slug is not product identity. Only an explicit stable
        # variant ID can establish a unique alias among the UCP candidates.
        alias_matches = []
        if requested_id:
            for candidate in products:
                if not isinstance(candidate, dict) or not isinstance(candidate.get('handle'), str):
                    continue
                candidate_variants = candidate.get('variants')
                if not isinstance(candidate_variants, list):
                    continue
                alias_matches.extend(candidate for variant in candidate_variants
                                     if isinstance(variant, dict)
                                     and _shopify_variant_id(variant.get('id')) == requested_id)
        if len(alias_matches) == 1:
            candidate = alias_matches[0]
            candidate_handle = candidate['handle']
            if candidate_handle.endswith(f'-{handle}') or handle.endswith(f'-{candidate_handle}'):
                product = candidate
    if product is None:
        return {
            'url': url,
            'fetch_ok': False,
            'in_stock': False,
            'price': '',
            'reason': f'{reason_prefix}_product_missing',
        }

    variants = product.get('variants') if isinstance(product, dict) else []
    if not isinstance(variants, list) or not variants or not all(isinstance(variant, dict) for variant in variants):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'{reason_prefix}_ucp_variants_missing'}
    if requested_variant:
        # Shopify may return a numeric ID or a GraphQL ProductVariant global ID.
        variants = [variant for variant in variants
                    if requested_id and _shopify_variant_id(variant.get('id')) == requested_id]
        if len(variants) != 1:
            return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                    'reason': f'{reason_prefix}_ucp_variant_missing'}
    if not all(isinstance(variant.get('availability'), dict)
               and isinstance(variant['availability'].get('available'), bool) for variant in variants):
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': f'{reason_prefix}_ucp_availability_unknown'}
    available_variants = [
        variant
        for variant in variants
        if isinstance(variant, dict)
        and isinstance(variant.get('availability'), dict)
        and variant['availability'].get('available')
    ]
    price_variant = available_variants[0] if available_variants else next(
        (variant for variant in variants if isinstance(variant, dict)),
        {},
    )
    price_detail = price_variant.get('price')
    price_cents = price_detail.get('amount') if isinstance(price_detail, dict) else None
    currency = price_detail.get('currency', 'USD') if isinstance(price_detail, dict) else 'USD'
    price = ctx._format_ucp_price(price_cents, currency, price_divisor) if price_cents is not None else ''

    return {
        'url': url,
        'fetch_ok': True,
        'in_stock': bool(available_variants),
        'price': price,
        'reason': '',
        'observed_at': observed_at,
    }
