import bisect
import hashlib
from contextlib import ExitStack
from dataclasses import replace
from unittest.mock import Mock, patch

import pytest
import requests

from runner import main


CONFIG = main.RunConfig(['low'], 'catalog', 'catalog', 2, 12, True, 3, 1)


def targets(count, tier='low'):
    rows = []
    ordinal = 0
    while len(rows) < count:
        row = {'url': f'https://fixture.invalid/{tier}/{ordinal:06d}'}
        if main._task_belongs_to_shard(row, 3, 1):
            rows.append(row)
        ordinal += 1
    return rows


def hashed(rows):
    return sorted(rows, key=lambda r: (hashlib.sha256(r['url'].encode()).digest(), r['url']))


class Pipeline:
    def __init__(self, by_tier, config=CONFIG, alter=None, reject_post=0):
        self.by_tier = by_tier
        self.config = replace(config, host_gates={})
        self.alter = alter
        self.reject_post = reject_post
        self.pulls = []
        self.crawls = []
        self.posts = []
        self.events = []

    def pull(self, url, args, timeout):
        self.events.append('pull')
        self.pulls.append(args)
        rows = self.by_tier[args['tier']]
        urls = [row['url'] for row in rows]
        start = bisect.bisect(urls, args['after_url']) if 'after_url' in args else args['offset']
        picked = rows[start:start + args['limit']]
        cursor = picked[-1]['url'] if len(picked) == args['limit'] else None
        data = dict(status='ok', tasks=picked, next_after_url=cursor, report_replay_safe=True)
        if 'catalog_shard_v1' in args:
            data['catalog_shard_v1'] = args['catalog_shard_v1']
        if self.alter:
            self.alter(len(self.pulls), data)
        response = Mock()
        response.json.return_value = data
        return response

    def crawl(self, rows, max_workers, host_gates):
        assert max_workers == self.config.max_workers and host_gates is self.config.host_gates
        self.events.append('crawl')
        self.crawls.append(list(rows))
        return [dict(row, fetch_ok=True, in_stock=False) for row in rows]

    def post(self, **payload):
        self.events.append('post')
        self.posts.append(payload)
        if self.reject_post == len(self.posts):
            raise RuntimeError('upload failed')
        return {'updated': len(payload['results'])}

    def run(self):
        with ExitStack() as st:
            st.enter_context(patch.dict('os.environ', {'MONITOR_API_BASE_URL': 'https://first-party.invalid'}))
            st.enter_context(patch('runner.task_client.signed_post', self.pull))
            st.enter_context(patch.object(main.STRATEGY_RUNTIME, 'load'))
            st.enter_context(patch.object(main, '_load_run_config', return_value=self.config))
            st.enter_context(patch.object(main, 'crawl_all', self.crawl))
            st.enter_context(patch.object(main, 'report_results', self.post))
            main.main()


def test_first_page_immediate_then_exact_hash_batches_and_independent_tiers():
    low, high = targets(9), targets(5, 'high')
    pipe = Pipeline({'low': low, 'high': high}, replace(CONFIG, tiers=['low', 'high']))
    pipe.run()
    assert pipe.events[:3] == ['pull', 'crawl', 'post']
    for n, rows in [(0, low), (5, high)]:
        assert pipe.crawls[n] == rows[:2]
        combined = hashed(rows[2:])
        assert pipe.crawls[n + 1:n + 1 + (len(combined) + 1) // 2] == [
            combined[i:i + 2] for i in range(0, len(combined), 2)]
    assert [p['after_url'] for p in pipe.pulls] == [
        '', low[1]['url'], low[3]['url'], low[5]['url'], low[7]['url'],
        '', high[1]['url'], high[3]['url']]
    assert sum(p['refresh'] for p in pipe.pulls) == 1
    assert all(p['catalog_shard_v1'] == [3, 1] for p in pipe.pulls)
    assert len({p['run_id'] for p in pipe.posts}) == 1
    assert all(p['replay_safe'] and len(p['results']) <= 2 for p in pipe.posts)


@pytest.mark.parametrize('size,pages', [(1, 20), (127, 15), (1000, 2), (1001, 1)])
def test_bounded_metadata_pulls_even_if_upload_fails(size, pages):
    rows = targets(size * (pages + 1) + 1)
    pipe = Pipeline({'low': rows}, replace(CONFIG, page_size=size), reject_post=2)
    with pytest.raises(RuntimeError, match='upload failed'):
        pipe.run()
    assert len(pipe.pulls) == 1 + pages
    assert len(pipe.crawls) == len(pipe.posts) == 2
    assert pipe.crawls[0] == rows[:size]
    assert len(pipe.crawls[1]) == size


@pytest.mark.parametrize('failure,error', [('network', 'network error'), ('duplicate', '任务游标未前进'),
                                          ('shard', '分片包含错误的任务'), ('missing', '丢失分片确认')])
def test_invalid_lookahead_reports_only_previously_validated_rows(failure, error):
    rows = targets(9)
    def damage(n, data):
        if n != 4:
            return
        if failure == 'network':
            raise RuntimeError('network error')
        if failure == 'duplicate':
            data['tasks'][0] = rows[5]
        elif failure == 'missing':
            del data['catalog_shard_v1']
            del data['report_replay_safe']
        else:
            bad = {'url': 'https://zz.invalid/0'}
            while main._task_belongs_to_shard(bad, 3, 1):
                bad['url'] += 'a'
            data.update(tasks=[bad], next_after_url=None)
    pipe = Pipeline({'low': rows}, alter=damage)
    with pytest.raises(RuntimeError, match=error):
        pipe.run()
    assert len(pipe.pulls) == 4
    assert pipe.crawls == [rows[:2], hashed(rows[2:6])[:2], hashed(rows[2:6])[2:]]
    assert [p['replay_safe'] for p in pipe.posts] == [True, False, False]


def test_replay_capability_downgrade_flushes_separately_and_disables_ambiguous_retries():
    rows = targets(7)
    def downgrade(n, data):
        if n == 3:
            data['report_replay_safe'] = False
    pipe = Pipeline({'low': rows}, alter=downgrade)
    pipe.run()
    assert pipe.crawls == [rows[:2], rows[2:4], rows[4:6], rows[6:]]
    assert [p['replay_safe'] for p in pipe.posts] == [True, False, False, True]
    assert pipe.events[3:9] == ['pull', 'pull', 'crawl', 'post', 'crawl', 'post']


@pytest.mark.parametrize('mode,capability', [('subscription', 'all'), ('catalog', 'unsharded'),
                                             ('catalog', 'legacy'), ('catalog', 'weak_replay')])
def test_subscription_and_unconfirmed_servers_still_process_each_page_before_pulling(mode, capability):
    rows = targets(5)
    def degrade(n, data):
        if capability in ('unsharded', 'legacy'):
            data.pop('catalog_shard_v1', None)
        if capability == 'legacy':
            data.pop('next_after_url', None)
        if capability == 'weak_replay':
            data['report_replay_safe'] = False
    pipe = Pipeline({'low': rows}, replace(CONFIG, source_mode=mode, result_mode=mode), alter=degrade)
    pipe.run()
    assert pipe.events == ['pull', 'crawl', 'post'] * 3
    assert pipe.crawls == [rows[:2], rows[2:4], rows[4:]]


@pytest.mark.parametrize('status', [401, 403])
def test_control_plane_revocation_aborts_pending_work_immediately(status):
    rows = targets(9)
    def deny(n, data):
        if n == 4:
            response = requests.Response()
            response.status_code = status
            response.raise_for_status()
    pipe = Pipeline({'low': rows}, alter=deny)
    with pytest.raises(requests.HTTPError) as denied:
        pipe.run()
    assert denied.value.response.status_code == status
    assert len(pipe.pulls) == 4 and pipe.crawls == [rows[:2]]
    assert len(pipe.posts) == 1


def test_ambiguous_receipt_retries_same_mixed_batch_without_recrawling():
    from runner.report_client import report_results
    rows = targets(7)
    pipe = Pipeline({'low': rows})
    pipe.post = report_results
    attempts = []
    recorded = set()
    def post(url, payload, timeout):
        urls = tuple(r['url'] for r in payload['results'])
        attempts.append((payload['run_id'], urls))
        added = set(urls) - recorded
        recorded.update(urls)
        response = Mock()
        response.status_code = 503 if len(attempts) == 2 else 200
        response.json.return_value = {'status': 'ok', 'updated': len(added)}
        return response
    with patch('runner.report_client.signed_post', post), patch('runner.report_client.time.sleep'):
        pipe.run()
    assert attempts[1] == attempts[2]
    assert len(recorded) == sum(map(len, pipe.crawls)) == len(rows)
    assert len(attempts) == len(pipe.crawls) + 1
