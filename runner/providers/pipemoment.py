from __future__ import annotations

import time
from typing import Dict, Optional
from urllib.parse import urlparse

import requests

from runner.host_gate import HostGate, HostPolicy
from runner.observations import JsonObservation
from runner.providers.shopify import _shopify_variant_id, merge_catalog_page, requested_variant


def _get_pipemoment_json(ctx,
    endpoint: str,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[JsonObservation]:
    headers = {'Accept': 'application/json'}
    request_policy = policy or ctx.DEFAULT_HOST_POLICY_OVERRIDES['pipemoment.com']
    response = None
    for attempt in range(1, request_policy.max_attempts + 1):
        if gate is not None:
            gate.acquire()
        try:
            response = requests.get(
                endpoint,
                timeout=20,
                headers=headers,
            )
        except Exception:
            if attempt < request_policy.max_attempts:
                time.sleep(ctx._compute_retry_delay(attempt, request_policy))
                continue
            return None
        else:
            if gate is not None:
                gate.observe_response(response)
        finally:
            if gate is not None:
                gate.release()

        if (
            response.status_code in ctx.TRANSIENT_STATUS_CODES
            and attempt < request_policy.max_attempts
        ):
            time.sleep(ctx._compute_retry_delay(attempt, request_policy, response=response))
            continue
        break

    if response is None or response.status_code != 200:
        return None
    observed_at = ctx._utc_observation_time()
    try:
        payload = response.json()
    except ValueError:
        return None
    return JsonObservation(payload, observed_at) if isinstance(payload, dict) else None


def _load_pipemoment_catalog(ctx,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[JsonObservation]:
    if ctx._pipemoment_catalog_cache is not None:
        return ctx._pipemoment_catalog_cache if isinstance(ctx._pipemoment_catalog_cache, JsonObservation) else None

    with ctx._pipemoment_catalog_lock:
        if ctx._pipemoment_catalog_cache is not None:
            return ctx._pipemoment_catalog_cache if isinstance(ctx._pipemoment_catalog_cache, JsonObservation) else None
        catalog: Dict[str, Optional[JsonObservation]] = {}
        for page in range(1, 41):
            endpoint = ctx.PIPEMOMENT_CATALOG_ENDPOINT.replace('page=1', f'page={page}')
            response = ctx._get_pipemoment_json(endpoint, gate=gate, policy=policy)
            if response is None:
                break
            products = response.payload.get('products')
            if not isinstance(products, list) or any(
                not isinstance(product, dict) or not isinstance(product.get('handle'), str)
                or not product['handle'].strip() for product in products
            ):
                break
            if products and all(product['handle'] in catalog for product in products):
                break
            merge_catalog_page(catalog, products, response.observed_at)
            if len(products) < 250:
                ctx._pipemoment_catalog_cache = JsonObservation(catalog, response.observed_at)
                return ctx._pipemoment_catalog_cache
        ctx._pipemoment_catalog_cache = False
        return None


def _select_pipemoment_variant(ctx, product: Dict, parsed_url) -> Optional[Dict]:
    variants = product.get('variants') if isinstance(product, dict) else None
    if not isinstance(variants, list) or not variants or not all(
        isinstance(variant, dict) for variant in variants
    ):
        return None

    target_variant = None
    target_id = requested_variant(parsed_url)
    if target_id is None:
        return None
    if target_id:
        matches = [variant for variant in variants if _shopify_variant_id(variant.get('id')) == target_id]
        if len(matches) != 1:
            return None
        target_variant = matches[0]

    stock_variants = [target_variant] if target_variant is not None else variants
    if not all(isinstance(variant.get('available'), bool) for variant in stock_variants):
        return None
    available_variants = [
        variant
        for variant in stock_variants
        if variant['available']
    ]
    selected_variant = target_variant or (
        available_variants[0]
        if available_variants
        else stock_variants[0]
    )
    return {
        'variant': selected_variant,
        'in_stock': (
            target_variant['available']
            if target_variant
            else bool(available_variants)
        ),
    }


def _crawl_pipemoment_via_catalog_json(ctx,
    url: str,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[Dict]:
    parsed = urlparse(url)
    path_parts = [part for part in parsed.path.split('/') if part]
    try:
        products_index = path_parts.index('products')
        handle = path_parts[products_index + 1]
    except (ValueError, IndexError):
        return None

    catalog = ctx._load_pipemoment_catalog(gate=gate, policy=policy)
    if catalog is None:
        return None
    product = catalog.payload.get(handle)
    if product is None and handle in catalog.payload:
        return {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                'reason': 'pipemoment_catalog_ambiguous_product'}
    selected = ctx._select_pipemoment_variant(product.payload, parsed) if product else None
    if selected is None:
        return None
    price = ctx._format_price(selected['variant'].get('price'))
    return {
        'url': url,
        'fetch_ok': True,
        'in_stock': selected['in_stock'],
        'price': price,
        'reason': '',
        'observed_at': product.observed_at,
    }


def _crawl_pipemoment_via_product_json(ctx,
    url: str,
    gate: Optional[HostGate] = None,
    policy: Optional[HostPolicy] = None,
) -> Optional[Dict]:
    parsed = urlparse(url)
    path_parts = [part for part in parsed.path.split('/') if part]
    try:
        products_index = path_parts.index('products')
        handle = path_parts[products_index + 1]
    except (ValueError, IndexError):
        return None

    product_url = f'{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip("/")}.js'
    response = ctx._get_pipemoment_json(product_url, gate=gate, policy=policy)
    if response is None or response.payload.get('handle') != handle:
        return None
    selected = ctx._select_pipemoment_variant(response.payload, parsed)
    if selected is None:
        return None
    selected_variant = selected['variant']
    price = ctx._format_ucp_price(selected_variant.get('price'), 'USD')
    return {
        'url': url,
        'fetch_ok': True,
        'in_stock': selected['in_stock'],
        'price': price,
        'reason': '',
        'observed_at': response.observed_at,
    }
