"""Read inventory from the identified OpenCart card in an already delivered document."""

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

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


def evaluate(url, document_url, html, passive):
    failure = {'fetch_ok': False, 'in_stock': False, 'price': ''}
    target = _identity(url)
    if not target or _identity(document_url) != target:
        return {**failure, 'reason': 'mss_product_identity_unconfirmed'}

    soup = BeautifulSoup(html, 'lxml')
    base_tag = soup.find('base', href=True)
    base = urljoin(document_url, base_tag['href']) if base_tag else document_url
    if soup.select_one('form#challenge-form, .cf-turnstile, .g-recaptcha, [name=cf-turnstile-response]'):
        return {**failure, 'reason': 'suspicious_page'}
    for element in reversed(soup.select('script, style, template, noscript, [hidden], [aria-hidden="true" i], '
                                        '.d-none, .hidden, .visually-hidden, .sr-only')):
        element.decompose()
    for element in reversed(soup.select('[style]')):
        if _HIDDEN_STYLE.search(element['style']):
            element.decompose()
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
            'reason': 'mss_verified_product_with_site_script' if passive else 'mss_verified_product'}
