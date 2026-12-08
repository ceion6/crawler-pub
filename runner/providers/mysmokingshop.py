"""Read inventory from the identified OpenCart product in an already delivered document."""

import json
import re
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, CData, NavigableString, Tag

from runner.mss_access import is_canonical_product_url, product_pack_suffix
from runner.mss_access import rattrays_series_variant
from runner.providers import mss_rattrays
from runner.guard_diagnostics import PLATFORM_REFERENCE, has_script_only_platform_reference


# JS Detections can be included in a regular storefront HTML document.
_JSD_ASSET = re.compile(
    r'cdn-cgi/challenge-platform/(?:h/[a-z]/)?scripts/jsd/main\.js(?=[?"\'\s<#]|$)',
    re.IGNORECASE,
)
_PRICE = re.compile(r'£\s*((?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2})(?!\d)')
_UNAVAILABLE = re.compile(r'\b(?:out of stock|sold out|not (?:currently |yet )?in stock|unavailable)\b')
_PURCHASE = re.compile(r'\b(?:add to (?:cart|basket)|buy now)\b', re.IGNORECASE)
_HIDDEN_STYLE = re.compile(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)', re.IGNORECASE)


def has_passive_site_script(html):
    if not has_script_only_platform_reference(html):
        return False
    # Any other platform path stays subject to the ordinary challenge guard.
    return PLATFORM_REFERENCE not in _JSD_ASSET.sub('', html).casefold()


def _identity(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ('https', 'http') or parsed.username or parsed.password
            or parsed.netloc.lower() not in ('mysmokingshop.co.uk', 'www.mysmokingshop.co.uk')):
        return None
    return parsed.scheme, parsed.path.rstrip('/'), parsed.query


def _is_target(card, base, target):
    links = card.select('h2 a[href], h3 a[href], h4 a[href], .name a[href], '
                        '.product-name a[href], .product-title a[href], .image > a[href]')
    if not links:
        links = card.find_all('a', href=True, recursive=False)
    if not links:
        return False
    for link in links:
        href = link['href'].strip()
        if not urlsplit(href).path or _identity(urljoin(base, href)) != target:
            return False
    return True


def _card_price(card):
    price = card.select_one('.price')
    if price is None:
        return ''
    for excluded in reversed(price.select('.price-old, .old-price, .price-tax, del, s')):
        excluded.decompose()
    displayed = re.split(r'\bex\s*tax\b', price.get_text(' ', strip=True), flags=re.I)[0].strip()
    amount = _PRICE.fullmatch(displayed)
    if not amount:
        return ''
    normalized = amount[1].replace(',', '')
    return f'£{normalized}' if normalized.strip('0.') else ''


def _card_stock(card):
    classes = card.get('class', [])
    status = ' '.join(label.get_text(' ', strip=True) for label in
                      card.select('.stock, .stock-status, .availability, [itemprop=availability]')).casefold()
    negative = 'out-of-stock' in classes or _UNAVAILABLE.search(status)
    positive = 'in-stock' in classes or re.search(r'\bin stock\b', _UNAVAILABLE.sub('', status))
    if negative:
        return None if positive else False
    if positive:
        return True
    for el in card.select('button, a.btn-cart, [role=button], input[type=submit]'):
        if (el.has_attr('disabled') or el.find_parent('fieldset', disabled=True)
                or el.get('aria-disabled', '').lower() == 'true' or 'disabled' in el.get('class', [])):
            continue
        label = ' '.join((el.get_text(' ', strip=True), el.get('title', ''), el.get('aria-label', ''),
                          el.get('value', '')))
        if _PURCHASE.search(label):
            return True
    return None


def _pack_weights(text):
    return {Decimal(amount) for amount in re.findall(
        r'(?<![a-z0-9])(\d+(?:\.\d+)?)\s*-?\s*(?:g|grams?)\b', text.casefold())}


def _document_products(details):
    wrapper = details.find_parent('div', class_='site-wrapper')
    if not wrapper:
        return []
    products = []
    for script in wrapper.find_all('script', type='application/ld+json', recursive=False):
        try:
            data = json.loads(script.string or '')
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict) and data.get('@type') == 'Product':
            products.append(data)
    return products


def _detail_result(soup, products, base, target, renamed_from='', series_card=None):
    failure = {'fetch_ok': False, 'in_stock': False, 'price': '',
               'reason': 'mss_product_identity_unconfirmed'}
    canonicals = soup.select('head link[rel~=canonical][href]')
    titles = soup.select('#product-product #content > h1')
    details = soup.select('#product-product #content .product-info #product')
    if len(canonicals) != 1 or len(titles) != 1 or len(details) != 1 or not urlsplit(canonicals[0]['href']).path:
        return failure
    canonical = urljoin(base, canonicals[0]['href'])
    displayed_title = ' '.join(titles[0].stripped_strings)
    title = displayed_title.casefold().split()
    if series_card:
        served = urlsplit(series_card.url)
        root_url = served._replace(path='/' + served.path.rsplit('/', 1)[-1]).geturl()
        ids = details[0].select('input[name=product_id]')
        if (canonical not in (series_card.url, root_url) or len(products) != 1
                or series_card.title.casefold().split() != title
                or len(ids) != 1 or ids[0].get('type', '').lower() != 'hidden'
                or ids[0].get('value') != series_card.item_id
                or any(n[key] != series_card.item_id for key in ('data-product-id', 'data-product_id')
                       for n in details[0].select(f'[{key}]'))):
            return failure
        target = _identity(canonical)
    if _identity(canonical) != target:
        return failure
    weights = _pack_weights(target[1].rsplit('/', 1)[-1])
    if not weights or weights != _pack_weights(' '.join(title)) or details[0].select_one('[name^="option["]'):
        return failure
    if renamed_from and product_pack_suffix(target[1]) != product_pack_suffix(' '.join(title)):
        return failure
    if renamed_from.startswith('germains-'):
        # All title tokens, including brand, conjunction and pack, must reproduce
        # the source slug. Keep punctuation other than ampersand/hyphen significant.
        if not displayed_title.isascii():
            return failure
        tokens = re.split(r'[\s-]+', displayed_title.replace('&', ' and ').strip().lower(), flags=re.ASCII)
        if tokens != renamed_from.split('-'):
            return failure
    offers = []
    for product in products:
        offer = product.get('offers')
        if (isinstance(offer, dict) and offer.get('@type') == 'Offer'
                and isinstance(offer.get('url'), str) and _identity(offer['url']) == target
                and (not series_card or offer['url'] == canonical)
                and isinstance(product.get('name'), str)
                and product['name'].replace('&amp;', '&').casefold().split() == title):
            offers.append(offer)
    if len(offers) != 1:
        return failure
    offer = offers[0]

    stocks = details[0].select('.product-price-group .product-stock')
    availability = {
        'https://schema.org/InStock': ('in-stock', {'availability: in stock'}, True),
        'https://schema.org/OutOfStock': ('out-of-stock', {'availability: out of stock', 'availability: outofstock'}, False),
    }
    evidence = availability.get(str(offer.get('availability')))
    if len(stocks) != 1 or evidence is None:
        return {**failure, 'reason': 'mss_stock_unconfirmed'}
    css, labels, stock = evidence
    stock_text = ' '.join(stocks[0].stripped_strings).casefold().split()
    classes = set(stocks[0].get('class', [])) & {'in-stock', 'out-of-stock'}
    if classes != {css} or ' '.join(stock_text) not in labels:
        return {**failure, 'reason': 'mss_stock_unconfirmed'}

    prices = details[0].select('.product-price-group .product-price')
    price = _PRICE.fullmatch(prices[0].get_text(strip=True)) if len(prices) == 1 else None
    amount = str(offer.get('price', ''))
    if (not price or offer.get('priceCurrency') != 'GBP' or not re.fullmatch(r'\d+(?:\.\d{1,2})?', amount)
            or Decimal(price[1].replace(',', '')) != Decimal(amount) or Decimal(amount) <= 0):
        return {**failure, 'reason': 'mss_price_unconfirmed'}
    displayed_price = '£' + price[1].replace(',', '')
    if series_card and series_card.price != displayed_price:
        return {**failure, 'reason': 'mss_price_unconfirmed'}
    return {'fetch_ok': True, 'in_stock': stock, 'price': displayed_price}


def guard_text(soup):
    """Match soup.get_text after removing script/style/noscript/template, retaining the original tree."""
    parts = []
    pending = list(reversed(soup.contents))
    while pending:
        node = pending.pop()
        if isinstance(node, Tag):
            if node.name not in ('script', 'style', 'noscript', 'template'):
                pending.extend(reversed(node.contents))
        elif type(node) in (NavigableString, CData):
            text = node.strip()
            if text:
                parts.append(text)
    return ' '.join(parts)


def _has_challenge_control(soup):
    for node in soup.find_all(True):
        classes = node.get('class', ())
        if ((node.name == 'form' and node.get('id') == 'challenge-form')
                or 'cf-turnstile' in classes or 'g-recaptcha' in classes
                or node.get('name') == 'cf-turnstile-response'):
            return True
    return False


def evaluate(url, document_url, html, passive, soup=None, series_card=None):
    failure = {'fetch_ok': False, 'in_stock': False, 'price': ''}
    target = _identity(document_url)
    variant = rattrays_series_variant(url, document_url)
    if series_card and document_url != series_card.url:
        return {**failure, 'reason': 'mss_product_identity_unconfirmed'}
    if not target or not (variant or is_canonical_product_url(url, document_url)):
        return {**failure, 'reason': 'mss_product_identity_unconfirmed'}

    if soup is None:
        soup = BeautifulSoup(html, 'lxml')
    base_tag = soup.find('base', href=True)
    base = urljoin(document_url, base_tag['href']) if base_tag else document_url
    if _has_challenge_control(soup):
        return {**failure, 'reason': 'suspicious_page'}
    for template in soup.find_all('template'):
        template.extract()
    for element in reversed(soup.find_all(['noscript', 'style'])):
        element.decompose()
    for element in reversed(soup.select('[hidden], [aria-hidden="true" i], '
                                        '.d-none, .hidden, .visually-hidden, .sr-only')):
        element.decompose()
    for element in reversed(soup.select('[style]')):
        if _HIDDEN_STYLE.search(element['style']):
            element.decompose()
    confirmed = 'mss_verified_product_with_site_script' if passive else 'mss_verified_product'
    if variant:
        return mss_rattrays.series_result(soup, base, document_url, variant, _card_price)
    old_slug = urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]
    renamed_from = old_slug if old_slug.lower() != target[1].rsplit('/', 1)[-1].lower() else ''
    detail_page = soup.find(id='product-product')
    if detail_page:
        result = _detail_result(soup, _document_products(detail_page), base, target, renamed_from, series_card)
        if result['fetch_ok']:
            result['reason'] = 'mss_verified_series_detail' if series_card else confirmed
        return result

    if renamed_from or series_card:
        return {**failure, 'reason': 'mss_product_identity_unconfirmed'}
    matches = [card for card in soup.select('.product-layout') if not card.select_one('.product-layout')
               and _is_target(card, base, target)]
    if len(matches) != 1:
        return {**failure, 'reason': 'mss_product_identity_unconfirmed'}
    card = matches[0]
    stock = _card_stock(card)
    if stock is None:
        return {**failure, 'reason': 'mss_stock_unconfirmed'}
    price = _card_price(card)
    if not price:
        return {**failure, 'reason': 'mss_price_unconfirmed'}
    return {'fetch_ok': True, 'in_stock': stock, 'price': price,
            'reason': confirmed}
