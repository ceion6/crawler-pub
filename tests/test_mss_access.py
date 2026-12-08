from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest
from requests import Response, Session
from requests.exceptions import Timeout
from requests.structures import CaseInsensitiveDict

from runner import http_client, main, mss_access

URL = 'https://mysmokingshop.co.uk/product/example'
ROBOTS = 'https://mysmokingshop.co.uk/robots.txt'


def reply(code, body='', **headers):
    response = Response()
    response.status_code = code
    response._content = body.encode()
    response._content_consumed = True
    response.headers = CaseInsensitiveDict({'Content-Type': 'text/plain', **headers})
    return response


@pytest.fixture(autouse=True)
def isolated_permission():
    mss_access.reset()
    yield
    mss_access.reset()


def test_ordinary_identified_client_and_separate_gate_acquisitions():
    client = main._build_http_client('mysmokingshop.co.uk')
    assert type(client) is Session
    allowed = reply(200, 'User-agent: *\nDisallow: /product/*\nAllow: /product/example$')
    product = reply(200, '<html></html>')
    gate = Mock()
    with patch.object(client, 'get', side_effect=[allowed, product, product]) as get:
        for _ in range(2):
            assert main._request_once(client, URL, gate, {'User-Agent': 'browser', 'Cookie': 'example'}) is product
    assert [c.args[0] for c in get.call_args_list] == [ROBOTS, URL, URL]
    for call in get.call_args_list:
        assert call.kwargs['headers']['User-Agent'] == mss_access.USER_AGENT
        assert 'Cookie' not in call.kwargs['headers']
        assert call.kwargs['allow_redirects'] is False
        assert 'impersonate' not in call.kwargs
    assert gate.acquire.call_count == gate.release.call_count == gate.observe_response.call_count == 3


@pytest.mark.parametrize('robots,reason', [
    (reply(200, 'User-agent: *\nDisallow: /product/*'), 'robots_disallowed'),
    (reply(200, 'User-agent: *\nAllow: /\nUser-agent: YoudouInventoryBot\nDisallow: /product/'), 'robots_disallowed'),
    (reply(403), 'robots_http_403'), (reply(429), 'robots_http_429'), (reply(503), 'robots_http_503'),
    (reply(301, Location='https://other.invalid/robots.txt'), 'robots_redirect_origin'),
    (reply(200, 'Access denied'), 'robots_invalid_content'),
    (reply(200, '<html>challenge</html>', **{'Content-Type': 'text/html'}), 'robots_invalid_content'),
    (reply(200, 'User-agent: *\nAllow: /', **{'cf-mitigated': 'challenge'}), 'robots_challenge'),
    (Timeout('fixture'), 'robots_unavailable'),
])
def test_unavailable_or_disallowed_robots_never_fetch_product(robots, reason):
    session = Mock()
    session.get.side_effect = [robots]
    with patch.object(main, '_build_http_client', return_value=session):
        for _ in range(2):
            result = main.crawl_one({'url': URL})
            assert result['fetch_ok'] is False and result['reason'] == reason
    assert [call.args[0] for call in session.get.call_args_list] == [ROBOTS]


def test_concurrent_workers_share_one_policy_and_separate_origins():
    session = Mock()
    def respond(url, **kwargs):
        if url.endswith('/robots.txt'):
            return reply(404)
        return reply(200)
    session.get.side_effect = respond
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(list(pool.map(lambda i: mss_access.get_product(session, URL + str(i), None), range(8)))) == 8
    alt = URL.replace('https://', 'https://www.')
    assert mss_access.get_product(session, alt, None).status_code == 200
    calls = [call.args[0] for call in session.get.call_args_list]
    assert calls.count(ROBOTS) == 1 and calls.count(ROBOTS.replace('https://', 'https://www.')) == 1


def test_rate_limited_robots_pauses_host_and_does_not_repeat_policy_request():
    session = Mock()
    session.get.return_value = reply(429, **{'Retry-After': '70'})
    gate = main.HostGate(main.HostPolicy())
    with patch.object(main, '_build_http_client', return_value=session):
        for _ in range(2):
            result = main.crawl_one({'url': URL}, host_gates={'mysmokingshop.co.uk': gate})
            assert not result['fetch_ok'] and result['reason'] == 'host_cooldown:http_429'
    assert session.get.call_count == 1


def test_explicit_request_interval_applies_to_first_product_after_policy_fetch():
    session = Mock()
    session.get.side_effect = [reply(200, 'User-agent: *\nCrawl-delay: 0.1'), reply(403)]
    with patch.object(mss_access.time, 'sleep') as sleep, patch.object(mss_access.time, 'monotonic', return_value=1):
        assert mss_access.get_product(session, URL, None).status_code == 403
    assert sleep.call_args.args[0] == pytest.approx(.1)
    assert session.get.call_count == 2



@pytest.mark.parametrize('mime', ['', 'application/octet-stream', 'text/plain'])
def test_same_origin_robots_redirect_respects_per_hop_gate_and_plaintext_rules(mime):
    session = Mock()
    session.get.side_effect = [
        reply(302, Location='/site-robots.txt'),
        reply(200, 'User-agent: *\nDisallow: /product/*', **{'Content-Type': mime}),
    ]
    gate = Mock()
    with pytest.raises(mss_access.SourcePolicyError, match='robots_disallowed'):
        mss_access.get_product(session, URL, gate)
    assert [c.args[0] for c in session.get.call_args_list] == [ROBOTS, ROBOTS.replace('/robots.txt', '/site-robots.txt')]
    assert gate.acquire.call_count == gate.release.call_count == 2


def test_robots_redirect_loop_is_bounded_and_cached():
    session = Mock()
    session.get.side_effect = lambda *a, **kw: reply(302, Location='/robots.txt')
    for _ in range(2):
        with pytest.raises(mss_access.SourcePolicyError, match='robots_redirect_limit'):
            mss_access.get_product(session, URL, None)
    assert session.get.call_count == 6


def test_permitted_canonical_redirect_uses_destination_policy_and_original_product_identity():
    url = URL + '?size=50'
    dest = url.replace('https://', 'https://www.').replace('?', '/?')
    session = Mock()
    card = (f'<div class="product-layout"><h4><a href="{dest}">Item</a></h4>'
            '<span class="price">£12.34</span><button>Add to basket</button></div>' + ' ' * 2200)
    product = reply(200, card)
    product.encoding = 'utf-8'
    product.url = dest
    session.get.side_effect = [reply(404), reply(301, Location=dest), reply(200, 'User-agent: *\nAllow: /'), product]
    gate = Mock()
    with patch.object(main, '_build_http_client', return_value=session):
        result = main.crawl_one({'url': url}, host_gates={'mysmokingshop.co.uk': gate})
    assert result['fetch_ok'] and result['in_stock'] and result['price'] == '£12.34' and result['url'] == url
    assert [c.args[0] for c in session.get.call_args_list] == [ROBOTS, url, ROBOTS.replace('https://', 'https://www.'), dest]
    assert gate.acquire.call_count == gate.release.call_count == 4


@pytest.mark.parametrize('target,body,headers,reason', [
    ('https://other.invalid/product/example', '', {}, 'mss_redirect_origin'),
    ('http://mysmokingshop.co.uk/product/example', '', {}, 'mss_redirect_origin'),
    ('https://user@mysmokingshop.co.uk/product/example', '', {}, 'mss_redirect_origin'),
    ('/', '', {}, 'mss_redirect_home'),
    ('/catalog/another-item', '', {}, 'mss_redirect_product_changed'),
    ('?size=100', '', {}, 'mss_redirect_product_changed'),
    ('/age-verification', '', {}, 'mss_redirect_verification'),
    ('/access-denied', '', {}, 'mss_redirect_denied'),
    (URL + '/', '', {'cf-mitigated': 'challenge'}, 'suspicious_page'),
    (URL + '/', 'Please verify you are human', {}, 'suspicious_page'),
    ('#self', '', {}, 'mss_redirect_loop'),
    ('', '', {}, 'mss_redirect_invalid'),
])
def test_product_redirect_rejections_do_not_contact_destination(target, body, headers, reason):
    session = Mock()
    session.get.side_effect = [reply(404), reply(302, body, Location=target, **headers)]
    with pytest.raises(mss_access.SourcePolicyError, match=reason):
        mss_access.get_product(session, URL, None)
    assert [c.args[0] for c in session.get.call_args_list] == [ROBOTS, URL]


def test_new_origin_disallow_stops_before_getting_redirect_target():
    session = Mock()
    dest = URL.replace('https://', 'https://www.')
    session.get.side_effect = [reply(404), reply(301, Location=dest), reply(200, 'User-agent: *\nDisallow: /product/')]
    with pytest.raises(mss_access.SourcePolicyError, match='robots_disallowed'):
        mss_access.get_product(session, URL, None)
    assert [c.args[0] for c in session.get.call_args_list] == [ROBOTS, URL, ROBOTS.replace('https://', 'https://www.')]


def test_same_origin_relative_product_redirect_reuses_policy_and_detects_loop():
    session = Mock()
    session.get.side_effect = [reply(404), reply(301, Location='example/'), reply(301, Location=URL)]
    with pytest.raises(mss_access.SourcePolicyError, match='mss_redirect_loop'):
        mss_access.get_product(session, URL, None)
    assert [c.args[0] for c in session.get.call_args_list] == [ROBOTS, URL, URL + '/']


@pytest.mark.parametrize('legacy_slug', ['test-product-50g-tin', 'Test-Product-50G-Tin'])
def test_legacy_shop_category_redirect_keeps_exact_pack_slug_and_query(legacy_slug):
    origin = 'https://www.mysmokingshop.co.uk'
    item = '/test-product-50g-tin'
    url = origin + '/buy-pipe-tobacco-mysmokingshop/' + legacy_slug + '?variant=1'
    dest = origin + item + '/?variant=1'
    session = Mock()
    product = reply(200, '<html></html>')
    product.url = dest
    session.get.side_effect = [reply(404), reply(301, Location=dest), product]
    assert mss_access.get_product(session, url, None).url == dest
    assert mss_access.is_canonical_product_url(url, dest)
    for wrong in (dest.replace('50g', '100g'), dest.replace('variant=1', 'variant=2'),
                  dest.replace('test-product', 'other-product'), dest.replace('test-product', 'testproduct'),
                  dest.replace('50g-tin', '50g-pouch'), dest.replace('tin', 'tin-2pk'),
                  dest.replace('variant', 'Variant'), dest.replace(item, '/items' + item)):
        assert not mss_access.is_canonical_product_url(url, wrong)
    assert not mss_access.is_canonical_product_url(url.replace('buy-pipe-tobacco-mysmokingshop', 'other'), dest)
    assert not mss_access.is_canonical_product_url(dest, url)


def test_ascii_case_rule_applies_only_to_the_exact_migration():
    origin = 'https://mysmokingshop.co.uk'
    category = origin + '/buy-pipe-tobacco-mysmokingshop'
    canonical = origin + '/k-blend-50g'
    assert not mss_access.is_canonical_product_url(category + '/K-blend-50g', canonical)
    assert not mss_access.is_canonical_product_url(category.upper() + '/K-blend-50g', canonical)
    assert not mss_access.is_canonical_product_url(origin + '/K-blend-50g', canonical)


@pytest.mark.parametrize('brand, new_brand', [
    ('cornell-and-diehl', 'cornell-diehl'), ('fribourg-and-treyer', 'fribourg-treyer'),
])
def test_observed_brand_spelling_requires_a_permanent_same_variant_redirect(brand, new_brand):
    origin = 'https://mysmokingshop.co.uk'
    old = origin + '/buy-pipe-tobacco-mysmokingshop/' + brand + '-blend-5-x-50g-tins?variant=7'
    new = origin + '/' + new_brand + '-blend-5-x-50g-tins?variant=7'
    assert mss_access._canonical_redirect(old, reply(301, Location=new)) == new
    for target in (new.replace('5-x-', ''), new.replace('tins', 'pouches'),
                   new.replace('blend', 'blends'), new.replace('variant=7', 'variant=8')):
        with pytest.raises(mss_access.SourcePolicyError, match='mss_redirect_product_changed'):
            mss_access._canonical_redirect(old, reply(301, Location=target))
    with pytest.raises(mss_access.SourcePolicyError, match='mss_redirect_product_changed'):
        mss_access._canonical_redirect(old, reply(302, Location=new))
    for before, after in [('another-and-brand-50g', 'another-brand-50g'),
                          ('germains-name-and-flake-50g', 'germains-name-flake-50g'),
                          ('rattrays-flake-250g-box', 'rattrays-flake'),
                          (brand+'-blend', new_brand+'-blend')]:
        assert not mss_access.is_canonical_product_url(origin+'/buy-pipe-tobacco-mysmokingshop/'+before,
                                                      origin+'/'+after)


def test_one_germains_conjunction_can_move_with_the_identical_full_pack():
    root = 'https://mysmokingshop.co.uk'
    slug = 'germains-example-and-fixture-2-x-60g-tins'
    source = root + '/buy-pipe-tobacco-mysmokingshop/' + slug
    final = root + '/' + slug.replace('-and-', '-')
    assert mss_access._canonical_redirect(source, reply(301, Location=final)) == final
    with pytest.raises(mss_access.SourcePolicyError, match='mss_redirect_product_changed'):
        mss_access._canonical_redirect(source, reply(302, Location=final))
    for old, new in [
        (source, final.replace('2-x-', '')),
        (source, final.replace('tins', 'bag')),
        (source, final.replace('60g', '50g')),
        (source, final.replace('example-fixture', 'fixture-example')),
        (source.replace('germains', 'another'), final.replace('germains', 'another')),
        (source + '?pack=2', final + '?pack=2'),
        (source.replace('example-and', 'example-and-one-and'), final.replace('example', 'example-one')),
        (source.replace('-tins', ''), final.replace('-tins', '')),
        (source, final.replace('mysmokingshop.co.uk', 'www.mysmokingshop.co.uk')),
        (final, source),
    ]:
        assert not mss_access.is_canonical_product_url(old, new)
