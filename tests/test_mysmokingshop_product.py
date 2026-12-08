from unittest.mock import Mock, patch

import pytest
from bs4 import BeautifulSoup

from runner import main

URL = 'https://www.mysmokingshop.co.uk/catalog/test-item?size=50'
PASSIVE = '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
CARD = '''<div class="product-layout"><h4><a href="/catalog/test-item?size=50">Item</a></h4>
    <span class="price">£24.79<span class="price-tax">Ex Tax:£20.66</span></span>
    <button>Add to basket</button></div>'''
OTHER = CARD.replace('test-item', 'similar-item').replace('24.79', '99.99')


def fetch(markup, *, headers=None, final_url=URL, source_url=URL):
    response = Mock(status_code=200, url=final_url, text=markup + ' ' * 2300, headers=headers or {})
    with patch.object(main, '_build_http_client', return_value=Mock()), \
            patch.object(main, '_request_once', return_value=response) as get:
        result = main.crawl_one({'url': source_url})
    assert get.call_count == 1
    return result


@pytest.mark.parametrize('script', ['', PASSIVE])
def test_only_matching_product_supplies_price_and_stock(script):
    result = fetch(OTHER + CARD + script)
    assert result['fetch_ok'] and result['in_stock'] and result['price'] == '£24.79'
    assert result['price_observed_at'] == result['observed_at']
    if script:
        assert result['reason'] == 'mss_verified_product_with_site_script'


def test_card_class_confirms_out_of_stock_even_if_store_keeps_cart_button():
    result = fetch(CARD.replace('class="product-layout"', 'class="product-layout out-of-stock"') + PASSIVE)
    assert result['fetch_ok'] and result['in_stock'] is False


@pytest.mark.parametrize('markup,expected', [
    (OTHER, 'mss_product_identity_unconfirmed'),
    (CARD.replace('size=50', 'size=500'), 'mss_product_identity_unconfirmed'),
    (CARD.replace('/catalog/test-item?size=50', '#details'), 'mss_product_identity_unconfirmed'),
    ('<base href="https://other.test/">' + CARD, 'mss_product_identity_unconfirmed'),
    ('<div hidden>' + CARD + '</div>', 'mss_product_identity_unconfirmed'),
    ('<template>' + CARD + '</template>', 'mss_product_identity_unconfirmed'),
    (CARD + CARD.replace('24.79', '19.99'), 'mss_product_identity_unconfirmed'),
    (CARD.replace('<button>', '<button disabled>'), 'mss_stock_unconfirmed'),
    (CARD.replace('Add to basket', 'View details'), 'mss_stock_unconfirmed'),
    (CARD.replace('£24.79', '£0.00'), 'mss_price_unconfirmed'),
    (CARD.replace('£24.79', '£12.00–£24.79'), 'mss_price_unconfirmed'),
])
def test_partial_or_ambiguous_card_preserves_unknown(markup, expected):
    result = fetch(markup + PASSIVE)
    assert not result['fetch_ok'] and result['reason'] == expected
    assert result['price'] == '' and 'observed_at' not in result


@pytest.mark.parametrize('markup,headers', [
    (CARD + PASSIVE, {'cf-mitigated': 'challenge'}),
    (CARD + PASSIVE + '<form id="challenge-form"></form>', {}),
    (CARD + PASSIVE + '<title>Just a moment...</title>', {}),
    (CARD + PASSIVE + '<div>Please verify you are human</div>', {}),
    (CARD + PASSIVE + '<script src="/cdn-cgi/challenge-platform/other"></script>', {}),
    (CARD + '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/page"></script>', {}),
    (CARD + '<div data-src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></div>', {}),
])
def test_challenge_or_unknown_platform_references_stay_rejected(markup, headers):
    main._guard_diagnostics.clear()
    result = fetch(markup, headers=headers)
    assert result['reason'] == 'suspicious_page' and not result['fetch_ok']
    if headers:
        assert 'cf_mitigated@header:1' in ' '.join(main._guard_diagnostics.drain_lines())


def test_product_redirect_cannot_change_variant_or_site():
    result = fetch(CARD + PASSIVE, final_url=URL.replace('size=50', 'size=200'))
    assert not result['fetch_ok'] and result['reason'] == 'mss_product_identity_unconfirmed'


DETAIL_URL = 'https://mysmokingshop.co.uk/example-mixture-50g-tin'
LEGACY_URL = DETAIL_URL.replace('.uk/', '.uk/buy-pipe-tobacco-mysmokingshop/')
DETAIL = '''<html><head><link rel="canonical" href="https://mysmokingshop.co.uk/example-mixture-50g-tin"></head>
    <body><div class="site-wrapper"><div id="product-product"><div id="content"><h1>Example Mixture 50g Tin</h1>
    <div class="product-info"><div id="product"><div class="product-price-group">
    <div class="product-price">£24.99</div><li class="product-stock in-stock">
    <b>Availability:</b> <span>In Stock</span></li></div></div></div></div></div>
    <script type="application/ld+json">{"@type":"Product","name":"Example Mixture 50g Tin",
    "offers":{"@type":"Offer","url":"https://mysmokingshop.co.uk/example-mixture-50g-tin",
    "priceCurrency":"GBP","price":"24.99","availability":"https://schema.org/InStock"}}</script></div></body></html>'''


def test_merchant_relocation_verifies_only_main_offer_and_visible_product():
    unrelated = DETAIL[DETAIL.index('<script'):DETAIL.index('</script>') + len('</script>')].replace('50g', '500g')
    result = fetch(DETAIL.replace('</script>', '</script>' + unrelated + OTHER + PASSIVE),
                   source_url=LEGACY_URL, final_url=DETAIL_URL)
    assert result['fetch_ok'] and result['in_stock'] and result['price'] == '£24.99'
    assert result['observed_at'] == result['price_observed_at']


@pytest.mark.parametrize('display', ['Out Of Stock', 'OutOfStock'])
def test_matching_detail_can_confirm_explicit_unavailability(display):
    markup = DETAIL.replace('in-stock', 'out-of-stock').replace('In Stock', display).replace(
        'schema.org/InStock', 'schema.org/OutOfStock')
    result = fetch(markup, source_url=LEGACY_URL, final_url=DETAIL_URL)
    assert result['fetch_ok'] and not result['in_stock'] and result['price'] == '£24.99'


@pytest.mark.parametrize('before,after,reason', [
    ('rel="canonical"', 'rel="alternate"', 'mss_product_identity_unconfirmed'),
    ('"url":"https://', '"url":"https://other.test/', 'mss_product_identity_unconfirmed'),
    ('"name":"Example', '"name":"Similar', 'mss_product_identity_unconfirmed'),
    ('50g Tin', '100g Tin', 'mss_product_identity_unconfirmed'),
    ('id="product"', 'hidden id="product"', 'mss_product_identity_unconfirmed'),
    ('class="product-price-group"', 'class="product-price-group"><select name="option[pack]"></select></div><div class="product-price-group"',
     'mss_product_identity_unconfirmed'),
    ('schema.org/InStock', 'schema.org/PreOrder', 'mss_stock_unconfirmed'),
    ('>In Stock<', '>Out Of Stock<', 'mss_stock_unconfirmed'),
    ('>In Stock<', '>OutOfStock<', 'mss_stock_unconfirmed'),
    ('product-stock in-stock', 'product-stock in-stock out-of-stock', 'mss_stock_unconfirmed'),
    ('£24.99', '£23.00', 'mss_price_unconfirmed'),
    ('"GBP"', '"USD"', 'mss_price_unconfirmed'),
])
def test_incomplete_or_conflicting_main_product_cannot_report_stock(before, after, reason):
    markup = DETAIL.replace(before, after)
    result = fetch(markup, source_url=LEGACY_URL, final_url=DETAIL_URL)
    assert not result['fetch_ok'] and result['reason'] == reason and result['price'] == ''


def test_migrated_page_cannot_inherit_another_variant():
    result = fetch(DETAIL, source_url=LEGACY_URL + '?size=50', final_url=DETAIL_URL)
    assert result['reason'] == 'mss_product_identity_unconfirmed' and not result['fetch_ok']

@pytest.mark.parametrize('wrapper', ['<template>{}</template>', '<div class="related-products">{}</div>',
                                     '<div hidden>{}</div>'])
def test_template_or_recommendation_cannot_supply_main_product_schema(wrapper):
    start = DETAIL.index('<script')
    end = DETAIL.index('</script>') + len('</script>')
    markup = DETAIL[:start] + wrapper.format(DETAIL[start:end]) + DETAIL[end:]
    result = fetch(markup, source_url=LEGACY_URL, final_url=DETAIL_URL)
    assert not result['fetch_ok'] and result['reason'] == 'mss_product_identity_unconfirmed'


@pytest.mark.parametrize('schema_pack, confirmed', [('5 x 50g Tins', True), ('50g Tin', False)])
def test_schema_ampersand_preserves_full_pack_identity(schema_pack, confirmed):
    markup = DETAIL.replace('<h1>Example Mixture 50g Tin', '<h1>Example &amp; Co 5 x 50g Tins')
    markup = markup.replace('"name":"Example Mixture 50g Tin"', f'"name":"Example &amp; Co {schema_pack}"')
    new_slug = 'example-and-co-5-x-50g-tins'
    old_slug = 'example-mixture-50g-tin'
    markup = markup.replace(old_slug, new_slug)
    result = fetch(markup, source_url=LEGACY_URL.replace(old_slug, new_slug),
                   final_url=DETAIL_URL.replace(old_slug, new_slug))
    assert result['fetch_ok'] is confirmed
    if not confirmed:
        assert result['reason'] == 'mss_product_identity_unconfirmed'


@pytest.mark.parametrize('snippet', [
    '<style>.captcha:hover{}</style><template><p>complete the captcha</p></template>',
    '<noscript>captcha required</noscript><script>captcha required</script><b>available</b>',
    '<div hidden>Please <span>complete</span> <em>the</em> captcha</div>',
    '<!--captcha required--><p>complete <i></i> the <span>captcha</span></p>',
    '<p>checking&#32;your browser</p><script>captcha</script>',
    '<div><template>captcha required<template>more</template></template> visible</div>',
])
def test_shared_tree_keeps_visible_guard_decisions_and_original_document(snippet):
    page = snippet + ' ' * 2100
    soup = BeautifulSoup(page, 'lxml')
    original = str(soup)
    assert main._html_guard_reason(page, mss_document=lambda: soup) == main._html_guard_reason(page)
    assert str(soup) == original


@pytest.mark.parametrize('element,flagged', [
    ('<template><form id="challenge-form"></form></template>', True),
    ('<div hidden><i class="a cf-turnstile b"></i></div>', True),
    ('<div class="g-rec&#97;ptcha"></div>', True),
    ('<input name="cf-turnstile-response">', True),
    ('<div id="challenge-form" class="cf-turnstile-other"></div>', False),
    ('<input data-name="cf-turnstile-response" name="CF-TURNSTILE-RESPONSE">', False),
])
def test_challenge_controls_checked_even_in_hidden_subtrees(element, flagged):
    result = fetch(CARD + element)
    assert (result['reason'] == 'suspicious_page') == flagged
    assert result['fetch_ok'] != flagged


def test_large_store_page_reuses_one_parse_for_visible_guard_and_product():
    with patch.object(main, 'BeautifulSoup', wraps=BeautifulSoup) as build, \
            patch.object(main.mysmokingshop, 'BeautifulSoup', side_effect=AssertionError('duplicate parse')):
        result = fetch(CARD + '<style>.g-recaptcha{color:black}</style>')
    assert result['fetch_ok'] and result['price'] == '£24.79'
    assert build.call_count == 1


@pytest.mark.parametrize('displayed, expected', [('5 x 50g Tins', True), ('50g Tin', False),
                                                 ('5 x 50g Pouches', False)])
def test_renamed_brand_requires_the_matching_main_offer_and_pack(displayed, expected):
    source = LEGACY_URL.replace('example-mixture-50g-tin', 'cornell-and-diehl-blend-5-x-50g-tins')
    final = DETAIL_URL.replace('example-mixture-50g-tin', 'cornell-diehl-blend-5-x-50g-tins')
    markup = DETAIL.replace(DETAIL_URL, final).replace('Example Mixture 50g Tin', 'Cornell &amp; Diehl Blend ' + displayed)
    result = fetch(markup, source_url=source, final_url=final)
    assert result['fetch_ok'] is expected
    if not expected:
        assert result['reason'] == 'mss_product_identity_unconfirmed'
    card = CARD.replace('/catalog/test-item?size=50', final)
    assert not fetch(card, source_url=source, final_url=final)['fetch_ok']


@pytest.mark.parametrize('displayed, expected', [
    ('Germains Example &amp; Fixture 2 x 60g Tins', True),
    ('Germains Example and Fixture 2 x 60g Tins', True),
    ('Germains Example Fixture 2 x 60g Tins', False),
    ('Germains Fixture &amp; Example 2 x 60g Tins', False),
    ('Germains Example &amp; Fixture 60g Tin', False),
    ('Germains Example &amp; Fixture 2 x 60g Bags', False),
    ('Germains E×ample &amp; Fixture 2 x 60g Tins', False),
])
def test_germains_main_title_must_reproduce_each_original_slug_token(displayed, expected):
    slug = 'germains-example-and-fixture-2-x-60g-tins'
    source = LEGACY_URL.replace('example-mixture-50g-tin', slug)
    final = DETAIL_URL.replace('example-mixture-50g-tin', slug.replace('-and-', '-'))
    markup = DETAIL.replace(DETAIL_URL, final).replace('Example Mixture 50g Tin', displayed)
    result = fetch(markup, source_url=source, final_url=final)
    assert result['fetch_ok'] is expected
    if not expected:
        assert result['reason'] == 'mss_product_identity_unconfirmed'
