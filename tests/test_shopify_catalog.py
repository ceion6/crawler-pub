import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

from runner import main


def product(handle, variant_id=1, available=True, price='12.50'):
    return {'handle': handle, 'variants': [
        {'id': variant_id, 'available': available, 'price': price},
    ]}


def response(products, status=200):
    result = Mock(status_code=status, headers={})
    result.json.return_value = {'products': products}
    return result


class ShopifyCatalogTests(unittest.TestCase):
    def setUp(self):
        main._shopify_catalog_cache.clear()
        main._shopify_catalog_locks.clear()

    def test_different_endpoints_can_load_in_parallel(self):
        first_entered = Event()
        release_first = Event()
        second_entered = Event()

        def get(url, **kwargs):
            if '4noggins.com' in url:
                first_entered.set()
                release_first.wait(10)
                return response([product('first')])
            second_entered.set()
            return response([product('second')])

        with patch('runner.main.requests.get', side_effect=get) as request:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(main.crawl_one, {'url': 'https://4noggins.com/products/first'})
                self.assertTrue(first_entered.wait(3))
                second = pool.submit(main.crawl_one, {'url': 'https://70cigars.com/products/second'})
                try:
                    self.assertTrue(second_entered.wait(3), 'another endpoint waited for the first catalog')
                finally:
                    release_first.set()
                results = [first.result(), second.result()]

        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(result['fetch_ok'] for result in results))
        self.assertEqual(len(main._shopify_catalog_cache), 2)

    def test_locales_use_separate_catalogs_and_reuse_each_one(self):
        urls = [
            'https://tobaccolifestyle.com/en/products/sample',
            'https://tobaccolifestyle.com/zh/products/sample',
        ]
        with patch('runner.main.requests.get', return_value=response([product('sample')])) as request:
            results = [main.crawl_one({'url': url}) for url in (*urls, urls[0])]

        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(result['fetch_ok'] for result in results))
        self.assertEqual(len(main._shopify_catalog_cache), 2)

    def test_catalog_is_loaded_once_across_tasks_and_pages(self):
        first_page = [product(f'blend-{i}') for i in range(250)]
        second_page = [product('last-blend', available=False, price='20.00')]
        urls = ['https://4noggins.com/products/blend-1',
                'https://4noggins.com/products/last-blend']
        page_times = ['2026-10-22T07:40:00Z', '2026-10-22T07:40:10Z']
        with patch('runner.main.requests.get', side_effect=[response(first_page), response(second_page)]) as get, \
                patch('runner.main._utc_observation_time', side_effect=page_times) as clock:
            with patch('runner.main.curl_requests.post') as post:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda url: main.crawl_one({'url': url}), urls))
                # A later task page must reuse the same run's catalog.
                reused = main.crawl_one({'url': urls[0]})
        self.assertEqual(get.call_count, 2)
        self.assertEqual(clock.call_count, 2)
        post.assert_not_called()
        self.assertTrue(all(r['fetch_ok'] for r in results))
        self.assertTrue(results[0]['in_stock'])
        self.assertFalse(results[1]['in_stock'])
        self.assertEqual(results[1]['price'], '$20.00')
        self.assertIn('page=2', get.call_args_list[1].args[0])
        self.assertEqual([result['observed_at'] for result in results], page_times)
        self.assertEqual(reused['observed_at'], page_times[0])
        self.assertEqual([result['price_observed_at'] for result in results], page_times)
        self.assertEqual(reused['price_observed_at'], page_times[0])

    def test_requested_variant_stock_is_used(self):
        item = product('sample', variant_id=1, available=True)
        item['variants'].append({'id': 2, 'available': False, 'price': '25.00'})
        with patch('runner.main.requests.get', return_value=response([item])):
            with patch('runner.main.curl_requests.post') as post:
                result = main.crawl_one({'url': 'https://70cigars.com/products/sample?variant=2'})
        post.assert_not_called()
        self.assertTrue(result['fetch_ok'])
        self.assertFalse(result['in_stock'])
        self.assertEqual(result['price'], '$25.00')

    def test_rate_limit_is_retried_then_cached_on_failure(self):
        rate_limited = response([], status=429)
        rate_limited.headers = {'Retry-After': '7'}
        with patch('runner.main.requests.get', return_value=rate_limited) as get:
            with patch('runner.main.time.sleep') as sleep:
                with patch('runner.main.curl_requests.post') as post:
                    first = main.crawl_one({'url': 'https://4noggins.com/products/one'})
                    calls = get.call_count
                    second = main.crawl_one({'url': 'https://4noggins.com/products/two'})
        self.assertGreater(calls, 1)
        self.assertLessEqual(calls, 4)
        self.assertEqual(get.call_count, calls)
        post.assert_not_called()
        sleep.assert_any_call(7.0)
        for result in [first, second]:
            self.assertFalse(result['fetch_ok'])
            self.assertEqual(result['reason'], 'fournoggins_catalog_http_429')
            self.assertNotIn('observed_at', result)

    def test_partial_catalog_failure_does_not_claim_missing_products(self):
        first_page = [product(f'blend-{i}') for i in range(250)]
        with patch('runner.main.requests.get', side_effect=[response(first_page), response([], status=403)]) as get:
            with patch('runner.main.curl_requests.post') as post:
                first = main.crawl_one({'url': 'https://70cigars.com/products/blend-1'})
                second = main.crawl_one({'url': 'https://70cigars.com/products/not-in-first-page'})
        self.assertEqual(get.call_count, 2)
        post.assert_not_called()
        self.assertFalse(first['fetch_ok'])
        self.assertEqual(second['reason'], 'seventycigars_catalog_http_403')

    def test_conflicting_product_identity_on_next_page_is_unknown(self):
        first_page = [product(f'blend-{i}') for i in range(250)]
        first_page[0]['id'] = 11
        conflicting = {**product('blend-0', available=False), 'id': 22}
        with patch('runner.main.requests.get', side_effect=[
            response(first_page), response([conflicting, product('later')]),
        ]) as get, patch('runner.main.curl_requests.post') as post:
            ambiguous = main.crawl_one({'url': 'https://4noggins.com/products/blend-0'})
            unaffected = main.crawl_one({'url': 'https://4noggins.com/products/later'})
            repeated = main.crawl_one({'url': 'https://4noggins.com/products/blend-0'})

        self.assertEqual(ambiguous, repeated)
        self.assertFalse(ambiguous['fetch_ok'])
        self.assertNotIn('observed_at', ambiguous)
        self.assertTrue(unaffected['fetch_ok'] and unaffected['in_stock'])
        self.assertEqual(get.call_count, 2)
        post.assert_not_called()

    def test_ambiguous_variant_queries_are_rejected_without_fetching(self):
        item = product('sample', available=True)
        item['variants'].append({'id': 2, 'available': False, 'price': '25.00'})
        with patch('runner.main.requests.get', return_value=response([item])) as get, \
                patch('runner.main.curl_requests.post') as post:
            for host in ('4noggins.com', 'pipemoment.com'):
                for query in ('variant=1&variant=2', 'variant=', 'variant=invalid'):
                    result = main.crawl_one({'url': f'https://{host}/products/sample?{query}'})
                    self.assertFalse(result['fetch_ok'])
                    self.assertNotIn('observed_at', result)
        get.assert_not_called()
        post.assert_not_called()

    def test_duplicate_requested_variant_from_feed_is_not_trusted(self):
        item = product('sample', available=True)
        item['variants'].append({'id': 1, 'available': False, 'price': '25.00'})
        with patch('runner.main.requests.get', return_value=response([item])) as get:
            result = main.crawl_one({'url': 'https://4noggins.com/products/sample?variant=1'})
        self.assertFalse(result['fetch_ok'])
        self.assertNotIn('observed_at', result)
        get.assert_called_once()

    def test_conflicting_stock_for_same_product_on_one_page_is_not_trusted(self):
        products = [{**product('sample', available=available), 'id': 1} for available in (True, False)]
        with patch('runner.main.requests.get', return_value=response(products)) as get, \
                patch('runner.main.curl_requests.post') as post:
            result = main.crawl_one({'url': 'https://4noggins.com/products/sample'})
        self.assertFalse(result['fetch_ok'])
        self.assertEqual(result['reason'], 'fournoggins_catalog_ambiguous_product')
        get.assert_called_once()
        post.assert_not_called()

    def test_missing_catalog_handle_uses_existing_ucp_lookup(self):
        expected = {'url': 'https://4noggins.com/products/renamed', 'fetch_ok': True}
        with patch('runner.main.requests.get', return_value=response([product('other')])):
            with patch('runner.main._crawl_shopify_via_ucp', return_value=expected) as ucp:
                result = main.crawl_one({'url': expected['url']})
        self.assertEqual(result, expected)
        ucp.assert_called_once()
