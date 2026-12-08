import os
import time
from typing import Dict, List

from requests.exceptions import ConnectTimeout, ReadTimeout

from runner.auth_client import signed_post


def report_results(run_id: str, results: List[Dict], result_mode: str = 'subscription', *, replay_safe=False) -> Dict:
    base_url = os.environ['MONITOR_API_BASE_URL'].rstrip('/')
    url = f'{base_url}/internal/monitor/report-results'
    payload = {
        'run_id': run_id,
        'results': results,
        'result_mode': result_mode,
    }
    can_replay = replay_safe is True and bool(run_id and run_id.strip()) and bool(results)
    for attempt in range(3):
        try:
            # signed_post creates a new nonce and signature on every attempt.
            response = signed_post(url, payload, timeout=30)
            if not can_replay or response.status_code not in (502, 503, 504) or attempt == 2:
                break
            response.close()
        except (ConnectTimeout, ReadTimeout) as exc:
            if attempt == 2 or (isinstance(exc, ReadTimeout) and not can_replay):
                raise
        time.sleep(attempt + 1)
    response.raise_for_status()
    try:
        acknowledgement = response.json()
    except ValueError:
        raise RuntimeError('结果回报响应无效：不是有效 JSON') from None
    if not isinstance(acknowledgement, dict) or acknowledgement.get('status') != 'ok':
        raise RuntimeError('结果回报响应无效：缺少成功确认')
    updated = acknowledgement.get('updated')
    if type(updated) is not int or not 0 <= updated <= len(results):
        raise RuntimeError('结果回报响应无效：服务器入库数量错误')
    return acknowledgement
