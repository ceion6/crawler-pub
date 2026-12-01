from unittest.mock import Mock, patch

from runner import main


def test_crawl_all_interleaves_hosts_without_reordering_each_host():
    tasks = [
        {'url': 'https://slow.test/1'},
        {'url': 'https://slow.test/2'},
        {'url': 'https://slow.test/3'},
        {'url': 'https://fast.test/1'},
        {'url': 'https://other.test/1'},
        {'url': 'https://fast.test/2'},
    ]

    with patch('runner.main.crawl_one', side_effect=lambda task, *_: {'url': task['url']}) as crawl:
        main.crawl_all(tasks, max_workers=1)

    assert [call.args[0]['url'] for call in crawl.call_args_list] == [
        'https://slow.test/1',
        'https://fast.test/1',
        'https://other.test/1',
        'https://slow.test/2',
        'https://fast.test/2',
        'https://slow.test/3',
    ]


def test_interleave_groups_www_and_bare_host_as_one_site():
    tasks = [
        {'url': 'https://www.slow.test/1'},
        {'url': 'https://slow.test/2'},
        {'url': 'https://fast.test/1'},
        {'url': 'https://fast.test/2'},
    ]
    assert [task['url'] for task in main._interleave_tasks_by_host(tasks)] == [
        'https://www.slow.test/1',
        'https://fast.test/1',
        'https://slow.test/2',
        'https://fast.test/2',
    ]


def test_html_strategy_avoids_second_parse_and_closes_session():
    task = {'url': 'https://example.test/product'}
    response = Mock(status_code=200, text='<html><body>' + 'x' * 2100 + '</body></html>')
    session = Mock()
    parsed = {'fetch_ok': True, 'in_stock': True, 'price': '$9.99', 'reason': ''}

    with patch('runner.main._build_http_client', return_value=session), \
            patch('runner.main._request_once', return_value=response), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate', return_value=parsed), \
            patch('runner.main.BeautifulSoup') as parse_again:
        result = main._crawl_one_with_gate(task)

    assert result['fetch_ok'] is True
    parse_again.assert_not_called()
    session.close.assert_called_once_with()


def test_failed_http_request_closes_session():
    task = {'url': 'https://example.test/product'}
    session = Mock()
    response = Mock(status_code=404)

    with patch('runner.main._build_http_client', return_value=session), \
            patch('runner.main._request_once', return_value=response), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False):
        result = main._crawl_one_with_gate(task)

    assert result['reason'] == 'http_404'
    session.close.assert_called_once_with()
