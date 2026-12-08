from unittest.mock import Mock, patch

import pytest

from runner import main, mss_access

HOST = 'https://mysmokingshop.co.uk'
SERIES = 'rattrays-orchard-test-pipe-tobacco'
PACK = '160g-box'
OLD = f'{HOST}/buy-pipe-tobacco-mysmokingshop/{SERIES}-{PACK}'
FINAL = f'{HOST}/buy-pipe-tobacco/rattrays-pipe-tobacco/{SERIES}'


def card(pack, number, price):
    title = "Rattray's Orchard Test Pipe Tobacco " + pack.replace('-', ' ').title()
    href = FINAL + '/' + SERIES.replace('rattrays-', 'rattray-s-') + '-' + pack
    return f'''<div class="product-layout out-of-stock" data-product-id="{number}"><div class="product-thumb">
        <div class="image-group"><div class="image"><a class="product-img" href="{href}"></a></div></div>
        <div class="caption"><div class="name"><a href="{href}">{title}</a></div>
        <div class="price"><div>£{price}</div><span class="price-tax">Ex Tax:£1.00</span></div>
        <div class="button-group"><button class="button-cistocknotify{number}">Notify Me</button>
        <a class="btn-cart" aria-label="OutOfStock">OutOfStock</a></div>
        <div class="extra-group"><a class="btn">Buy Now</a></div></div></div></div>'''


def page(cards):
    return f'''<html><head><link rel="canonical" href="{FINAL}"></head><body>
        <div id="product-category"><div id="content"><h1>Rattrays Orchard Test Pipe Tobacco</h1>
        <div class="main-products-wrapper"><div class="main-products">{cards}</div></div></div></div>
        </body></html>'''


TARGET = card(PACK, '12', '45.67')
NEIGHBOR = card('20g', '11', '8.90')


def replay(html, old=OLD, final=FINAL):
    resp = Mock(url=final, status_code=200, text=html + ' ' * 2100, headers={})
    with patch.object(main, '_request_once', return_value=resp), patch.object(main, '_build_http_client', return_value=Mock()):
        return main.crawl_one({'url': old})


def test_exact_pack_on_verified_series_uses_only_its_main_stock_and_price():
    result = replay(page(NEIGHBOR + TARGET))
    assert result['fetch_ok'] and not result['in_stock'] and result['price'] == '£45.67'
    assert result['reason'] == 'mss_verified_series_pack' and result['observed_at'] == result['price_observed_at']
    result = replay(page(NEIGHBOR + TARGET), old=OLD.replace(PACK, '20g'))
    assert result['fetch_ok'] and not result['in_stock'] and result['price'] == '£8.90'


@pytest.mark.parametrize('html', [
    page(TARGET + TARGET), page(TARGET + NEIGHBOR.replace('data-product-id="11"', 'data-product-id="12"')),
    page(TARGET.replace('data-product-id="12"', 'data-product-id=""')),
    page(TARGET.replace('<div class="caption">', '<div class="caption" data-product_id="13">')),
    page(TARGET.replace('160G Box', '2 X 160G Box')), page(TARGET.replace('160G Box', '160G Tin')),
    page(TARGET.replace('160g-box', '20g', 1)), page(TARGET.replace('product-layout out-of-stock', 'product-layout in-stock out-of-stock')),
    page(TARGET.replace('button-cistocknotify12', 'button-cistocknotify13')),
    page(TARGET.replace('Notify Me</button>', 'Notify Me</button><button class="button-cistocknotify89">Notify Me</button>')),
    page(TARGET.replace('class="price"', 'data-currency="USD" class="price"')),
    page(TARGET.replace('class="price">', 'class="price"><meta itemprop="priceCurrency" content="USD">')),
    page(TARGET.replace('Notify Me', 'Available')), page(TARGET.replace('aria-label="OutOfStock"', 'aria-label="In Stock"')),
    page(TARGET.replace('class="button-group">', 'class="button-group"><button>Buy Now</button>')),
    page(TARGET.replace('class="caption">', 'class="caption"><span class="availability">In Stock</span>')),
    page(TARGET.replace('£45.67', '$45.67')), page(TARGET.replace('£45.67', '£45.67/<b>£99.00</b>')),
    page(TARGET.replace('<div class="price">', '<div class="price">£99.00</div><div class="price">')),
    page('<template>' + TARGET + '</template>' + NEIGHBOR), page(NEIGHBOR + '<div class="related-products">' + TARGET + '</div>'),
    page(TARGET.replace('class="product-layout out-of-stock"', 'hidden class="product-layout out-of-stock"')),
    page(TARGET).replace('rel="canonical"', 'rel="alternate"'),
    page(TARGET).replace('>Rattrays Orchard Test Pipe Tobacco<', '>Rattrays Different Pipe Tobacco<'),
])
def test_missing_or_contradictory_variant_proof_remains_unknown(html):
    result = replay(html)
    assert not result['fetch_ok'] and not result['price'] and 'observed_at' not in result


@pytest.mark.parametrize('old,final,code,allowed', [
    (OLD, FINAL, 301, True), (OLD, FINAL, 302, False), (OLD+'?size=1', FINAL+'?size=1',301,False),
    (OLD.replace(PACK, '2-x-160g-box'), FINAL,301,False),
    (OLD,FINAL.replace('orchard','other'),301,False), (OLD,FINAL.replace('rattrays-pipe-tobacco','other'),301,False),
])
def test_only_actual_in_scope_series_redirect_is_accepted(old, final, code, allowed):
    response = Mock(status_code=code, text='', headers={'Location':final})
    if allowed:
        assert mss_access._canonical_redirect(old, response) == FINAL
    else:
        with pytest.raises(mss_access.SourcePolicyError, match='mss_redirect_product_changed'):
            mss_access._canonical_redirect(old, response)
