"""Stock evidence confined to a matching pack in the shop's main series listing."""
import re
from typing import NamedTuple
from urllib.parse import urljoin


class SeriesDetail(NamedTuple):
    url: str
    item_id: str
    title: str
    price: str


def _label(text):
    # The merchant spells this brand both with and without a possessive apostrophe.
    words = text.casefold().split()
    if words and words[0] in ("rattray's", 'rattray’s'):
        words[0] = 'rattrays'
    return '-'.join(words)


def _matching_card(cards, base, document_url, series, pack):
    expected = series + '-' + pack
    href = document_url.rstrip('/') + '/' + expected.replace('rattrays-', 'rattray-s-', 1)
    candidates = []
    for card in cards:
        names = card.select(':scope > .product-thumb > .caption > .name > a[href]')
        images = card.select(':scope > .product-thumb > .image-group > .image > a.product-img[href]')
        title_matches = [a for a in names if _label(a.get_text(' ', strip=True)) == expected]
        links = names + images
        urls = [urljoin(base, a['href']) for a in links]
        if title_matches or href in urls:
            if len(names) != 1 or len(title_matches) != 1 or len(images) != 1 or any(u != href for u in urls):
                return None
            candidates.append(card)
    if len(candidates) != 1:
        return None
    card = candidates[0]
    item = card.get('data-product-id', '')
    if (not re.fullmatch(r'[1-9][0-9]*', item) or sum(c.get('data-product-id') == item for c in cards) != 1
            or any(n[key] != item for key in ('data-product-id', 'data-product_id')
                   for n in card.select(f'[{key}]'))):
        return None
    return card


def series_result(soup, base, document_url, variant, card_price):
    failure = {'fetch_ok': False, 'in_stock': False, 'price': '', 'reason': 'mss_product_identity_unconfirmed'}
    series, pack = variant
    canonicals = soup.select('head link[rel~=canonical][href]')
    titles = soup.select('#product-category #content > h1')
    listings = soup.select('#product-category #content > .main-products-wrapper > .main-products')
    if (len(canonicals) != 1 or not canonicals[0]['href'].strip() or
            urljoin(base, canonicals[0]['href']).rstrip('/') != document_url.rstrip('/') or
            len(titles) != 1 or _label(titles[0].get_text(' ', strip=True)) != series or len(listings) != 1):
        return failure
    cards = listings[0].select(':scope > .product-layout')
    card = _matching_card(cards, base, document_url, series, pack)
    if card is None or card.select_one('.product-layout, [name^="option["]'):
        return failure
    item = card['data-product-id']
    groups = card.select(':scope > .product-thumb > .caption .button-group')
    if len(groups) != 1:
        return {**failure, 'reason': 'mss_stock_unconfirmed'}
    notify = groups[0].select('button[class*="button-cistocknotify"]')
    cart = groups[0].select('.btn-cart')
    classes = set(card.get('class', ())) & {'in-stock', 'out-of-stock'}
    # Additional purchase controls or a separate availability label can contradict
    # the notification and sold-out button. Leave such layouts unconfirmed.
    if card.select_one('.in-stock, .out-of-stock, .stock, .stock-status, .availability, [itemprop=availability], [data-stock], [data-availability]'):
        return {**failure, 'reason': 'mss_stock_unconfirmed'}
    if len(card.select('.price')) != 1 or not card.select_one(':scope > .product-thumb > .caption > .price'):
        return {**failure, 'reason': 'mss_price_unconfirmed'}
    for currency in card.select('[itemprop=priceCurrency], [data-currency]'):
        if currency.has_attr('data-currency') and currency['data-currency'].strip().upper() != 'GBP':
            return {**failure, 'reason': 'mss_price_unconfirmed'}
        if (currency.get('itemprop') == 'priceCurrency' and
                currency.get('content', currency.get_text(strip=True)).strip().upper() != 'GBP'):
            return {**failure, 'reason': 'mss_price_unconfirmed'}
    price = card_price(card)
    if not price:
        return {**failure, 'reason': 'mss_price_unconfirmed'}
    # A neutral purchase button only identifies where to read the product; it
    # cannot establish stock. Keep explicit/ambiguous stock evidence on this page.
    if (not classes and not notify and len(cart) == 1
            and cart[0].get_text(' ', strip=True).casefold() == 'add to cart'
            and cart[0].get('aria-label', '').casefold() == 'add to cart'):
        controls = groups[0].select('button, a, input')
        labels = ' '.join([card.get_text(' ', strip=True)] +
                          [n.get('aria-label', '') + ' ' + n.get('title', '') for n in controls])
        if re.search(r'\b(?:in ?stock|out ?of ?stock|sold out|notify me|pre.?order|unavailable)\b', labels, re.I):
            return {**failure, 'reason': 'mss_stock_unconfirmed'}
        name = card.select_one(':scope > .product-thumb > .caption > .name > a[href]')
        return SeriesDetail(urljoin(base, name['href']), item, name.get_text(' ', strip=True), price)
    for control in groups[0].select('button, input[type=submit], a[role=button], a.btn'):
        labels = ' '.join((control.get_text(' ', strip=True), control.get('aria-label', ''),
                           control.get('title', ''), control.get('value', '')))
        if re.search(r'\b(?:add to (?:cart|basket)|buy now)\b', labels, re.I):
            return {**failure, 'reason': 'mss_stock_unconfirmed'}
    if (classes != {'out-of-stock'} or len(notify) != 1 or f'button-cistocknotify{item}' not in notify[0].get('class', ())
            or notify[0].get_text(' ', strip=True).casefold() != 'notify me'
            or len(cart) != 1 or any(label.casefold() not in ('outofstock', 'out of stock') for label in
                                     (cart[0].get_text(' ', strip=True), cart[0].get('aria-label', '')))):
        return {**failure, 'reason': 'mss_stock_unconfirmed'}
    return {'fetch_ok': True, 'in_stock': False, 'price': price, 'reason': 'mss_verified_series_pack'}
