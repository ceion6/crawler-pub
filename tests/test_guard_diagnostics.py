from unittest.mock import Mock, patch

from runner import main
from runner.guard_diagnostics import GuardDiagnostics


def _response(html):
    return Mock(status_code=200, text=html, headers={})


def test_rejected_pages_log_only_aggregated_marker_location_and_size():
    url = 'https://secret-user:secret-pass@example.test/products/secret-path?token=secret-token'
    task = {'url': url}
    html_in_script = (
        '<html><title>Secret product title</title><main class="product">'
        '<h1>Sample</h1><span>$12.50</span><button>Add to cart</button></main>'
        '<script>const copy = "Access denied";</script></html>'
    )
    html_in_document = '<html><title>Secret product title</title><body>Access denied</body></html>'
    config = main.RunConfig(
        tiers=['low'], source_mode='all', result_mode='catalog', page_size=2,
        max_workers=1, refresh_on_first_pull=False, shard_total=1, shard_index=0,
    )
    diagnostics = GuardDiagnostics()
    with patch('runner.main._guard_diagnostics', diagnostics), \
            patch('runner.main._build_host_gates', return_value={}), \
            patch('runner.main._build_http_client', return_value=Mock()), \
            patch('runner.main._request_once', side_effect=[
                _response(html_in_script), _response(html_in_document),
            ]), \
            patch.object(main.STRATEGY_RUNTIME, 'requires_selenium', return_value=False), \
            patch.object(main.STRATEGY_RUNTIME, 'evaluate') as evaluate, \
            patch('runner.main.report_results', return_value={'updated': 2}) as report, \
            patch('runner.main.warn') as warn:
        summary = main._process_task_page('run-1', 'low', config, 0, 0, [task, task])

    assert summary['reason_counts']['suspicious_page'] == 2
    evaluate.assert_not_called()
    reported = report.call_args.kwargs['results']
    assert len(reported) == 2
    assert all(row == {'url': url, 'fetch_ok': False, 'in_stock': False,
                       'price': '', 'reason': 'suspicious_page'} for row in reported)

    diagnostics_logs = [call.args[0] for call in warn.call_args_list
                        if '页HTTP200守卫诊断' in call.args[0]]
    assert len(diagnostics_logs) == 1
    log = diagnostics_logs[0]
    assert 'host=example.test count=2' in log
    assert 'access_denied@script:1' in log
    assert 'access_denied@document:1' in log
    assert 'sizes=lt2k:2' in log
    assert all(secret not in log for secret in (
        'secret-user', 'secret-pass', 'secret-path', 'secret-token',
        'Secret product title', '<html>', 'Access denied',
    ))
    assert diagnostics.drain_lines() == []


def test_diagnostic_output_is_bounded_and_never_includes_url_credentials():
    diagnostics = GuardDiagnostics()
    for number in range(14):
        diagnostics.record(
            f'https://user:password@site{number}.test/product?token=private',
            '<script src="/cdn-cgi/challenge-platform/scripts/main.js"></script>',
        )
    lines = diagnostics.drain_lines()
    assert len(lines) == 13
    assert lines[-1] == 'other_hosts=2 count=2'
    assert all('challenge_platform@script:1' in line for line in lines[:-1])
    assert all(secret not in '\n'.join(lines) for secret in ('password', 'private', '/product'))
    assert diagnostics.drain_lines() == []
