from unittest.mock import Mock, patch

import pytest

from runner import main

URL = 'https://www.mysmokingshop.co.uk/catalog/test-item?size=50'
PASSIVE = '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
CARD = '''<div class="product-layout"><h4><a href="/catalog/test-item?size=50">Item</a></h4>
    <span class="price">£24.79<span class="price-tax">Ex Tax:£20.66</span></span>
    <button>Add to basket</button></div>'''
OTHER = CARD.replace('test-item', 'similar-item').replace('24.79', '99.99')


def fetch(markup, *, headers=None, final_url=URL):
    response = Mock(status_code=200, url=final_url, text=markup + ' ' * 2300, headers=headers or {})
    with patch.object(main, '_build_http_client', return_value=Mock()), \
            patch.object(main, '_request_once', return_value=response) as get:
        result = main.crawl_one({'url': URL})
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
