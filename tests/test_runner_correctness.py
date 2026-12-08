from unittest.mock import Mock, patch

import pytest
from curl_cffi.requests.errors import RequestsError as CurlRequestsError

from runner import main


def html_response(html):
    return Mock(status_code=200, text=html, headers={})


@pytest.mark.parametrize('html,reason', [
    ('<html><body>Access denied</body></html>', 'suspicious_page'),
    ('<main class="product">$12.50 Add to cart</main><p>Access denied</p>', 'suspicious_page'),
    ('<html><title>Attention Required</title><body>' + 'x' * 2100 + '</body></html>', 'suspicious_page'),
    ('<html><body><div id="cf-challenge">' + 'x' * 2100 + '</div></body></html>', 'suspicious_page'),
    ('<html><title>Captcha Required</title><body>' + 'x' * 2100 + '</body></html>', 'suspicious_page'),
    ('<html><title>Just a moment...</title><body>' + 'x' * 2100 + '</body></html>', 'suspicious_page'),
    ('<html><body>Please complete captcha to proceed ' + 'x' * 2100 + '</body></html>', 'suspicious_page'),
    ('<html><body>Checking your browser before accessing this site ' + 'x' * 2100 + '</body></html>', 'suspicious_page'),
])
def test_http_200_challenge_or_short_page_is_not_trusted_out_of_stock(html, reason):
    task = {'url': 'https://example.test/products/sample'}
    with patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=html_response(html)), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate') as evaluate:
        result = main.crawl_one(task)
    assert result == {'url': task['url'], 'fetch_ok': False, 'in_stock': False,
                      'price': '', 'reason': reason}
    evaluate.assert_not_called()


_DELIVERED_PRODUCT = (
    '<main class="product"><h1>Sample</h1><span class="price">$12.50</span>'
    '<button>Add to cart</button></main>'
    '<script type="application/ld+json">{"@type":"Product","name":"Sample"}</script>'
)
_PAGE_SCRIPT = '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'


class ShopStrategy:
    def requires_selenium(self):
        return False

    def get_request_headers(self):
        return {}

    def is_page_complete(self, soup, url, text):
        return soup.select_one('main.product button') is not None

    def check_stock(self, soup, url, text):
        return True

    def extract_price(self, soup, url, task):
        return '$12.50'


@pytest.mark.parametrize('host', ['www.cgarsltd.co.uk', 'www.gqtobaccos.com'])
def test_complete_delivered_product_can_contain_a_passive_site_script(host):
    url = f'https://{host}/products/sample'
    response = html_response(_DELIVERED_PRODUCT + _PAGE_SCRIPT)
    strategy = ShopStrategy()
    with patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=response), \
            patch.object(main.STRATEGY_RUNTIME, '_get_strategy', return_value=strategy):
        result = main.crawl_one({'url': url})
    assert result['fetch_ok'] is True
    assert result['in_stock'] is True
    assert result['price'] == '$12.50'
    assert result['price_observed_at'] == result['observed_at']


@pytest.mark.parametrize('markup,expected', [
    ('<p>Service information</p>', 'product_heading_missing'),
    ('<h1>Example</h1>', 'product_schema_missing'),
    ('<h1>Example</h1><main itemtype="https://schema.org/Product"></main>', 'site_check_incomplete'),
])
def test_incomplete_product_logs_which_evidence_is_missing(markup, expected):
    url = 'https://www.gqtobaccos.com/products/private-path'
    html = markup + _PAGE_SCRIPT + '<!--' + 'x' * 2000 + '-->'
    diagnostics = main.GuardDiagnostics()
    with patch('runner.main._guard_diagnostics', diagnostics), \
            patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=html_response(html)), \
            patch.object(main.STRATEGY_RUNTIME, '_get_strategy', return_value=ShopStrategy()):
        result = main.crawl_one({'url': url})
    assert result == {'url': url, 'fetch_ok': False, 'in_stock': False, 'price': '',
                      'reason': 'incomplete_product_page'}
    line, = diagnostics.drain_lines()
    assert f'product_checks={expected}:1' in line
    assert 'private-path' not in line and markup not in line


@pytest.mark.parametrize('host,html,headers,reason', [
    ('www.cgarsltd.co.uk', _DELIVERED_PRODUCT + _PAGE_SCRIPT,
     {'CF-Mitigated': 'challenge'}, 'suspicious_page'),
    ('www.gqtobaccos.com', _DELIVERED_PRODUCT + _PAGE_SCRIPT + '<title>Just a moment</title>',
     {}, 'suspicious_page'),
    ('www.cgarsltd.co.uk', _DELIVERED_PRODUCT +
     '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1"></script>',
     {}, 'suspicious_page'),
    ('www.gqtobaccos.com', _DELIVERED_PRODUCT + '<div data-src="/cdn-cgi/challenge-platform/t">Blocked</div>',
     {}, 'suspicious_page'),
    ('www.cgarsltd.co.uk', '<h1>Service unavailable</h1>' + _PAGE_SCRIPT + 'x' * 2200,
     {}, 'incomplete_product_page'),
    ('www.gqtobaccos.com', _DELIVERED_PRODUCT.replace('<button>Add to cart</button>', '') + _PAGE_SCRIPT,
     {}, 'page_too_short'),
    ('elsewhere.test', _DELIVERED_PRODUCT + _PAGE_SCRIPT, {}, 'suspicious_page'),
])
def test_challenges_and_incomplete_pages_never_use_the_product_path(host, html, headers, reason):
    response = html_response(html)
    response.headers = headers
    with patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=response), \
            patch.object(main.STRATEGY_RUNTIME, '_get_strategy', return_value=ShopStrategy()):
        result = main.crawl_one({'url': f'https://{host}/products/sample'})
    assert result['fetch_ok'] is False
    assert result['reason'] == reason
    assert 'observed_at' not in result


def test_short_complete_product_page_reaches_strategy():
    task = {'url': 'https://example.test/products/sample'}
    html = '<main class="product"><h1>Sample</h1><span class="price">$12.50</span><button>Add to cart</button></main>'
    with patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=html_response(html)), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate', return_value={
                'fetch_ok': True, 'in_stock': True, 'price': '$12.50', 'reason': '',
            }) as evaluate:
        result = main.crawl_one(task)
    evaluate.assert_called_once_with(task, html)
    assert result['fetch_ok'] is True
    assert result['in_stock'] is True
    assert result['observed_at']
    assert result['price_observed_at'] == result['observed_at']


@pytest.mark.parametrize('fetch_ok,price,expected_price_time', [
    (True, '$12.50', True),
    (True, '', False),
    (False, '$12.50', False),
])
def test_price_observation_requires_success_and_a_current_price(fetch_ok, price, expected_price_time):
    task = {'url': 'https://example.test/products/sample', 'price': '$99.00'}
    observed_at = '2026-12-01T00:00:00Z'
    crawl_result = {'url': task['url'], 'fetch_ok': fetch_ok, 'in_stock': False,
                    'price': price, 'reason': '', 'observed_at': observed_at,
                    'price_observed_at': '2020-01-01T00:00:00Z'}
    with patch('runner.main._crawl_one_with_gate', return_value=crawl_result):
        result = main.crawl_one(task)
    assert result['price'] == price
    assert result.get('price_observed_at') == (observed_at if expected_price_time else None)


def test_task_history_price_is_not_used_when_current_html_has_no_price():
    task = {'url': 'https://example.test/products/sample', 'price': '$99.00'}
    html = '<main class="product"><h1>Sample</h1><button>Add to cart</button></main>'
    with patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=html_response(html)), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate', return_value={}):
        result = main.crawl_one(task)
    assert result['fetch_ok'] is True
    assert result['price'] == ''
    assert 'price_observed_at' not in result


def test_task_page_reports_price_with_its_observation_time():
    task = {'url': 'https://example.test/products/sample'}
    observed_at = '2026-12-01T00:00:00Z'
    config = main.RunConfig(
        tiers=['low'], source_mode='all', result_mode='catalog', page_size=1,
        max_workers=1, refresh_on_first_pull=False, shard_total=1, shard_index=0,
    )
    with patch('runner.main._crawl_one_with_gate', return_value={
        'url': task['url'], 'fetch_ok': True, 'in_stock': True,
        'price': '$12.50', 'reason': '', 'observed_at': observed_at,
    }), patch('runner.main.report_results', return_value={'updated': 1}) as report:
        main._process_task_page('run-1', 'low', config, 0, 0, [task])
    sent = report.call_args.kwargs['results'][0]
    assert sent['price'] == '$12.50'
    assert sent['observed_at'] == sent['price_observed_at'] == observed_at


def test_short_product_fragment_without_stock_evidence_is_rejected():
    assert main._html_guard_reason('<main class="product"><span class="price">$12.50</span></main>') == 'page_too_short'


def test_short_out_of_stock_product_page_is_not_rejected():
    html = '<main class="product"><h1>Sample</h1><p>Sold out</p></main>'
    assert main._html_guard_reason(html) == ''


def test_product_page_with_captcha_mentioned_in_script_is_not_rejected():
    html = ('<main class="product"><h1>Sample</h1><span class="price">$12.50</span>'
            '<button>Add to cart</button></main><script>var captchaEnabled = false;</script>')
    assert main._html_guard_reason(html) == ''


def test_long_partial_page_cannot_report_out_of_stock_via_inherited_default_check():
    class SiteStrategy:
        site_identifier = 'example.test'

        def is_page_complete(self, soup, url, text_content):
            return True

        def requires_selenium(self):
            return False

        def check_stock(self, soup, url, text_content):
            return False

        def extract_price(self, soup, url, task=None):
            return '$12.50'

    class Registry:
        @staticmethod
        def get_strategy(url):
            return SiteStrategy()

    runtime = main.StrategyRuntime()
    runtime._registry = Registry()
    task = {'url': 'https://example.test/products/sample'}
    with patch('runner.main.STRATEGY_RUNTIME', runtime), \
            patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', return_value=html_response(
                '<html><body>' + 'x' * 2100 + '</body></html>',
            )):
        result = main.crawl_one(task)

    assert result == {'url': task['url'], 'fetch_ok': False, 'in_stock': False,
                      'price': '', 'reason': 'incomplete_product_page'}


def test_curl_cffi_connection_error_retries_with_host_policy():
    task = {'url': 'https://example.test/products/sample'}
    policy = main.HostPolicy(max_attempts=2, backoff_base_seconds=1, backoff_cap_seconds=5)
    response = html_response('<html><body>In stock $12.50</body></html><!--' + 'x' * 2000 + '-->')
    with patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', side_effect=[CurlRequestsError('temporary'), response]) as request, \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate', return_value={}), \
            patch('runner.main.time.sleep') as sleep:
        result = main.crawl_one(task, host_policy_overrides={'example.test': policy})
    assert request.call_count == 2
    sleep.assert_called_once()
    assert result['fetch_ok'] is True
    assert result['in_stock'] is True


def test_ucp_uses_host_policy_and_retry_after():
    url = 'https://tobaccolifestyle.com/products/sample'
    limited = Mock(status_code=429, headers={'Retry-After': '7'})
    success = Mock(status_code=200, headers={})
    success.json.return_value = {'result': {'structuredContent': {'products': [{
        'handle': 'sample', 'variants': [{
            'availability': {'available': True}, 'price': {'amount': 1500, 'currency': 'HKD'},
        }],
    }]}}}
    policy = main.HostPolicy(max_attempts=2, backoff_cap_seconds=20)
    with patch('runner.main.curl_requests.post', side_effect=[limited, success]) as post, \
            patch('runner.main.time.sleep') as sleep:
        result = main._crawl_shopify_via_ucp(url, main.TOBACCOLIFESTYLE_UCP_ENDPOINT,
                                             'tobaccolifestyle', policy=policy)
    assert post.call_count == 2
    sleep.assert_called_once_with(7.0)
    assert result['fetch_ok'] is True
    assert result['price'] == 'HK$15.00'


@pytest.mark.parametrize('url,expected_price,expected_locale', [
    ('https://www.havahavana.com/products/sample', '£25.00', False),
    ('https://tobaccolifestyle.com/en/products/sample', 'HK$30.00', True),
])
def test_additional_shopify_feeds_use_catalog_with_site_price_rules(url, expected_price, expected_locale):
    main._shopify_catalog_cache.clear()
    product = {'handle': 'sample', 'variants': [{'id': 1, 'available': True, 'price': '30.00'}]}
    response = Mock(status_code=200, headers={})
    response.json.return_value = {'products': [product]}
    with patch('runner.main.requests.get', return_value=response) as get, \
            patch('runner.main.curl_requests.post') as post:
        first = main.crawl_one({'url': url})
        second = main.crawl_one({'url': url + '?variant=1'})
    get.assert_called_once()
    post.assert_not_called()
    assert ('/en/collections/' in get.call_args.args[0]) is expected_locale
    assert first['fetch_ok'] is True
    assert second['fetch_ok'] is True
    assert first['price'] == expected_price


def test_pipemoment_catalog_paginates_and_keeps_product_observation_time():
    main._pipemoment_catalog_cache = None
    first_page = [{'handle': f'blend-{i}', 'variants': [
        {'id': i, 'available': False, 'price': '10.00'},
    ]} for i in range(250)]
    target = {'handle': 'sample', 'variants': [{'id': 500, 'available': True, 'price': '12.50'}]}
    first = Mock(status_code=200, headers={})
    first.json.return_value = {'products': first_page}
    second = Mock(status_code=200, headers={})
    second.json.return_value = {'products': [target]}
    with patch('runner.main.requests.get', side_effect=[first, second]) as get, \
            patch('runner.main._utc_observation_time', side_effect=[
                '2026-12-01T00:00:00Z', '2026-12-01T00:00:10Z',
            ]):
        result = main.crawl_one({'url': 'https://pipemoment.com/en/products/sample'})
    assert get.call_count == 2
    assert 'page=2' in get.call_args.args[0]
    assert result['fetch_ok'] is True
    assert result['observed_at'] == '2026-12-01T00:00:10Z'


def test_pipemoment_failed_catalog_is_cached_for_this_run():
    main._pipemoment_catalog_cache = None
    failed = Mock(status_code=403, headers={})
    with patch('runner.main.requests.get', return_value=failed) as get:
        assert main._load_pipemoment_catalog() is None
        assert main._load_pipemoment_catalog() is None
    get.assert_called_once()


def test_pipeuncle_uses_supported_default_tls_profile():
    response = Mock(status_code=403, headers={})
    with patch.dict('os.environ', {'MONITOR_HTTP_IMPERSONATE': ''}), \
            patch('runner.main.curl_requests.get', return_value=response) as get:
        main._fetch_pipeuncle_via_api('https://www.pipeuncle.com/detail/goods?id=1')
    assert get.call_args.kwargs['impersonate'] == 'chrome'


def test_verified_stock_survives_malformed_optional_currency():
    task = {'url': 'https://4noggins.com/products/sample-blend'}
    response = Mock(status_code=200, headers={})
    response.json.return_value = {'result': {'structuredContent': {'products': [{
        'handle': 'sample-blend',
        'variants': [{'availability': {'available': True},
                      'price': {'amount': 1250, 'currency': {'code': 'USD'}}}],
    }]}}}
    with patch.object(main, '_crawl_shopify_via_catalog_json', return_value=None), \
            patch('runner.main.curl_requests.post', return_value=response):
        observation = main.crawl_one(task)

    assert observation['fetch_ok'] is True
    assert observation['in_stock'] is True
    assert observation['price'] == ''
    assert 'price_observed_at' not in observation


def test_task_data_error_preserves_results_and_flags_run_after_reporting():
    tasks = [{'url': f'https://fixture.test/item-{i:03d}'} for i in range(100)]
    config = main.RunConfig(['low'], 'catalog', 'catalog', 50, 12, False, 1, 0)

    def collect(task, *_):
        if task == tasks[42]:
            raise ValueError('sensitive upstream payload')
        return {'url': task['url'], 'fetch_ok': True, 'in_stock': True,
                'price': '$1.00', 'observed_at': '2026-12-01T00:00:00Z'}

    pages = [{'tasks': tasks[:50]}, {'tasks': tasks[50:]}, {'tasks': []}]
    with patch.object(main.STRATEGY_RUNTIME, 'load'), \
            patch.object(main, '_load_run_config', return_value=config), \
            patch.object(main, 'pull_task_page', side_effect=pages), \
            patch.object(main, '_crawl_one_with_gate', side_effect=collect), \
            patch.object(main, 'report_results', return_value={'updated': 50}) as report:
        with pytest.raises(RuntimeError, match='task_data_errors:1'):
            main.main()
    assert report.call_count == 2
    rows = [row for call in report.call_args_list for row in call.kwargs['results']]
    assert len(rows) == 100
    assert {row['url'] for row in rows} == {task['url'] for task in tasks}
    assert sum(row['fetch_ok'] for row in rows) == 99
    failure = next(row for row in rows if row['url'] == tasks[42]['url'])
    assert failure == {'url': tasks[42]['url'], 'fetch_ok': False, 'in_stock': False,
                       'price': '', 'reason': 'task_data_error:ValueError'}


def test_worker_resource_failure_propagates():
    with patch.object(main, '_crawl_one_with_gate', side_effect=MemoryError):
        with pytest.raises(MemoryError):
            main.crawl_all([{'url': 'https://fixture.test/product'}], max_workers=1)


@pytest.mark.parametrize('first_response', [Mock(status_code=503, headers={}), CurlRequestsError('network')])
def test_retry_warning_keeps_target_path_and_query_private(first_response):
    task = {'url': 'https://example.test/private-product?ref=private-value'}
    policy = main.HostPolicy(max_attempts=2)
    scraper = Mock()
    scraper.get.side_effect = [first_response, Mock(status_code=404)]
    with patch.object(main, '_build_http_client', return_value=scraper), \
            patch.object(main.time, 'sleep'), patch.object(main, 'warn') as warn:
        result = main.crawl_one(task, host_policy_overrides={'example.test': policy})
    assert result['reason'] == 'http_404'
    warning = warn.call_args.args[0]
    assert 'example.test' in warning
    assert 'private-product' not in warning and 'private-value' not in warning


@pytest.mark.parametrize('price', [
    '$0.00', '0.00€', '0,00 €', '0,00 € / 50 g', 'HK$ 0', '0 CHF', '€0.000,00', '0', 0,
    '¥０．００', 'ask for price', '$NaN', '£-0.25', '-$2.00', -0.5, float('inf'),
])
def test_invalid_price_stays_empty_in_stock_receipt(price):
    observed_at = '2026-12-08T05:00:00Z'
    task = {'url': 'https://fixture.invalid/products/sample', 'price': '$42.00'}
    config = main.RunConfig(['low'], 'subscription', 'subscription', 1, 1, False, 1, 0)
    result = dict(task, fetch_ok=True, in_stock=True, price=price, observed_at=observed_at,
                  price_observed_at='2026-12-01T01:00:00Z')
    response = Mock(status_code=200)
    response.json.return_value = {'status': 'ok', 'updated': 1}
    with patch('runner.main._crawl_one_with_gate', return_value=result), \
            patch.dict('os.environ', {'MONITOR_API_BASE_URL': 'https://first-party.invalid'}), \
            patch('runner.report_client.signed_post', return_value=response) as post:
        main._process_task_page('fixture', 'low', config, 0, 0, [task])
    receipt, = post.call_args.args[1]['results']
    assert receipt['fetch_ok'] and receipt['in_stock'] and receipt['observed_at'] == observed_at
    assert receipt['price'] == '' and 'price_observed_at' not in receipt


@pytest.mark.parametrize('price', [
    'HK$ 0.05', '0,01 €', '$.25', '¥1', 'USD 1,234.56', '€1.234,56',
    'CHF 1’234.50', 'NZD 0.003', '19,50 € / 50 g', '£9.50–£14.00', 'List-price CHF 9.50',
])
def test_positive_quotes_keep_provider_format_and_timestamp(price):
    result = main._with_price_observation({'price': price, 'fetch_ok': True, 'observed_at': 'now'})
    assert result['price'] == price and result['price_observed_at'] == 'now'


def test_crawl_one_stops_on_first_explicit_forbidden_response():
    session = Mock()
    denied = Mock(status_code=403, headers={})

    def first_response_only(*args, **kwargs):
        if session.get.call_count > 1:
            raise AssertionError('request after explicit refusal')
        return denied

    session.get.side_effect = first_response_only
    host = 'retailer.example.test'
    task = {'url': f'https://{host}/fixture', 'in_stock': True, 'price': '£12.00'}
    with patch.object(main, 'TLS_IMPERSONATION_HOSTS', {host}), \
            patch.dict(main.http_client.HOST_IMPERSONATION_FALLBACKS, {host: ('fixture',)}), \
            patch.object(main, '_build_http_client', return_value=session), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate') as parse:
        result = main.crawl_one(task)

    session.get.assert_called_once()
    parse.assert_not_called()
    assert result['fetch_ok'] is False
    assert result['reason'] == 'http_403'
    assert not result.get('price')
    assert 'observed_at' not in result and 'price_observed_at' not in result
