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
