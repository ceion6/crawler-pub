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


def _ordinary_response(url, status, html='', **headers):
    from requests import Response
    response = Response()
    response.url = url
    response.status_code = status
    response._content = html.encode('utf-8')
    response._content_consumed = True
    response.encoding = 'utf-8'
    response.headers.update(headers)
    return response


DETAIL_LINK = FINAL + '/' + SERIES.replace('rattrays-', 'rattray-s-') + '-' + PACK
DETAIL_CANONICAL = HOST + '/' + DETAIL_LINK.rsplit('/', 1)[-1]
NEUTRAL = TARGET.replace('product-layout out-of-stock', 'product-layout').replace(
    '<button class="button-cistocknotify12">Notify Me</button>', '').replace('OutOfStock', 'Add to Cart')
DETAIL_TITLE = "Rattray's Orchard Test Pipe Tobacco 160g Box"
DETAIL_PAGE = f'''<html><head><link rel="canonical" href="{DETAIL_CANONICAL}"></head><body>
    <div class="site-wrapper"><div id="product-product"><div id="content"><h1>{DETAIL_TITLE}</h1>
    <div class="product-info"><div id="product"><input type="hidden" name="product_id" value="12">
    <div class="product-price-group"><div class="product-price">£45.67</div>
    <li class="product-stock in-stock">Availability: In Stock</li></div></div></div></div></div>
    <script type="application/ld+json">{{"@type":"Product","name":"{DETAIL_TITLE}","offers":{{"@type":"Offer",
    "url":"{DETAIL_CANONICAL}","priceCurrency":"GBP","price":"45.67","availability":"https://schema.org/InStock"}}}}</script>
    </div></body></html>''' + ' ' * 2200


def _chain(markup, detail=None, *, robots=None, gate=None, stamp=None):
    from runner import mss_access
    mss_access.reset()
    robots_url = HOST + '/robots.txt'
    # No implicit network fallback: any request besides these four is a test error.
    responses = {
        robots_url: robots if robots is not None else _ordinary_response(robots_url, 404),
        OLD: _ordinary_response(OLD, 301, Location=FINAL),
        FINAL: _ordinary_response(FINAL, 200, page(markup) + ' ' * 2200),
    }
    if detail is not None:
        responses[DETAIL_LINK] = detail
    session = Mock()
    def get(url, **options):
        assert options['allow_redirects'] is False
        assert options['headers']['User-Agent'] == mss_access.USER_AGENT
        result = responses.pop(url)
        if isinstance(result, Exception):
            raise result
        return result
    session.get.side_effect = get
    try:
        with patch.object(main, '_build_http_client', return_value=session), \
                patch.object(main, '_utc_observation_time', side_effect=stamp or ['first', 'second']):
            result = main.crawl_one({'url': OLD}, host_gates={'mysmokingshop.co.uk': gate} if gate else None)
        return result, [call.args[0] for call in session.get.call_args_list]
    finally:
        mss_access.reset()


def test_series_detail_joins_card_id_price_pack_and_current_stock_without_requesting_canonical():
    gate = Mock()
    result, requests = _chain(NEIGHBOR + NEUTRAL, _ordinary_response(DETAIL_LINK, 200, DETAIL_PAGE), gate=gate)
    assert requests == [HOST + '/robots.txt', OLD, FINAL, DETAIL_LINK]
    assert gate.acquire.call_count == gate.release.call_count == gate.observe_response.call_count == 4
    assert result['fetch_ok'] and result['in_stock'] and result['price'] == '£45.67'
    assert result['url'] == OLD and result['observed_at'] == result['price_observed_at'] == 'second'


@pytest.mark.parametrize('before,after', [
    ('value="12"', 'value="88"'), ('name="product_id"', 'name="different_id"'),
    ('value="12">', 'value="12"><input type="hidden" name="product_id" value="12">'),
    ('160g Box', '2 x 160g Box'), ('160g Box', '160g Bag'),
    ('>£45.67<', '>£12.34<'), ('45.67', '20.00'), ('"GBP"', '"USD"'),
    ('"price":"45.67"', '"price":"15.00"'), ('Availability: In Stock', 'Availability: Out of Stock'),
    ('schema.org/InStock', 'schema.org/PreOrder'), ('"availability"', '"unrelated"'),
    ('href="' + DETAIL_CANONICAL, 'href="' + DETAIL_CANONICAL + '-another'),
    ('href="' + DETAIL_CANONICAL, 'href="' + DETAIL_CANONICAL + '?pack=two'),
    (DETAIL_CANONICAL, DETAIL_CANONICAL.replace('mysmokingshop.co.uk', 'other.invalid')),
    ('"url":"' + DETAIL_CANONICAL, '"url":"' + DETAIL_LINK),
    ('id="product"', 'hidden id="product"'), ('id="product">','id="product"><select name="option[pack]"></select>'),
])
def test_series_detail_rejects_unmatched_or_ambiguous_proof(before, after):
    result, calls = _chain(NEUTRAL, _ordinary_response(DETAIL_LINK, 200, DETAIL_PAGE.replace(before, after)))
    assert len(calls) == 4 and not result['fetch_ok'] and not result['price'] and 'observed_at' not in result


@pytest.mark.parametrize('response,reason', [
    (_ordinary_response(DETAIL_LINK, 301, Location=DETAIL_CANONICAL), 'mss_detail_http_301'),
    (_ordinary_response(DETAIL_LINK, 403), 'mss_detail_http_403'),
    (_ordinary_response(DETAIL_LINK, 503), 'mss_detail_http_503'),
    (_ordinary_response(DETAIL_LINK, 200, DETAIL_PAGE, **{'Retry-After':'20'}), 'mss_detail_retry_after'),
    (_ordinary_response(DETAIL_LINK, 200, DETAIL_PAGE, **{'cf-mitigated':'challenge'}), 'suspicious_page'),
    (_ordinary_response(DETAIL_LINK, 200, DETAIL_PAGE.replace('</body>', '<div class="cf-turnstile"></div></body>')), 'suspicious_page'),
    (_ordinary_response(DETAIL_LINK, 200, page(NEUTRAL)), 'mss_product_identity_unconfirmed'),
])
def test_series_detail_second_hop_or_challenge_stays_unknown(response, reason):
    result, calls = _chain(NEUTRAL, response)
    assert len(calls) == 4 and not result['fetch_ok'] and result['reason'] == reason


def test_detail_robots_cooldown_and_transport_errors_stop_without_retry():
    from requests.exceptions import Timeout
    rules = 'User-agent: *\nDisallow: ' + DETAIL_LINK.removeprefix(HOST)
    robots = _ordinary_response(HOST + '/robots.txt', 200, rules)
    result, calls = _chain(NEUTRAL, robots=robots)
    assert result['reason'] == 'robots_disallowed' and DETAIL_LINK not in calls
    gate = main.HostGate(main.HostPolicy())
    result, calls = _chain(NEUTRAL, _ordinary_response(DETAIL_LINK, 429, **{'Retry-After':'70'}),gate=gate)
    assert result['reason'] == 'host_cooldown:http_429' and len(calls) == 4
    result, calls = _chain(NEUTRAL, Timeout('synthetic'))
    assert result['reason'] == 'mss_detail_unavailable' and len(calls) == 4


@pytest.mark.parametrize('markup', [TARGET, NEUTRAL.replace('£45.67', '$45.67'),
                                    NEUTRAL.replace('Add to Cart','Notify Me'), NEUTRAL + NEUTRAL,
                                    NEUTRAL.replace('<div class="caption">','<div class="caption"><p>Out of Stock</p>'),
                                    NEUTRAL.replace('<div class="caption">','<div class="caption"><span class="out-of-stock"></span>')])
def test_series_resolved_or_insufficient_card_does_not_contact_detail(markup):
    result, calls = _chain(markup)
    assert calls == [HOST + '/robots.txt', OLD, FINAL]
    assert result['fetch_ok'] == (markup == TARGET)
