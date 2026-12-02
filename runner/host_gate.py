import json
import os
import random
import threading
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional
from urllib.parse import urlparse

from curl_cffi.requests.errors import RequestsError as CurlRequestsError
from requests import RequestException

from runner.safe_logger import warn


TRANSIENT_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60


@dataclass(frozen=True)
class HostPolicy:
    max_parallel: int = 2
    min_interval_seconds: float = 0.0
    max_attempts: int = 3
    backoff_base_seconds: float = 1.2
    backoff_cap_seconds: float = 12.0


DEFAULT_HOST_POLICY = HostPolicy()
DEFAULT_HOST_POLICY_OVERRIDES = {
    '4noggins.com': HostPolicy(max_parallel=1, min_interval_seconds=5.0, max_attempts=4, backoff_base_seconds=2.5),
    'www.4noggins.com': HostPolicy(max_parallel=1, min_interval_seconds=5.0, max_attempts=4, backoff_base_seconds=2.5),
    '70cigars.com': HostPolicy(max_parallel=1, min_interval_seconds=3.0, max_attempts=4, backoff_base_seconds=2.0),
    'www.70cigars.com': HostPolicy(max_parallel=1, min_interval_seconds=3.0, max_attempts=4, backoff_base_seconds=2.0),
    'cgarsltd.co.uk': HostPolicy(max_parallel=1, min_interval_seconds=2.5, max_attempts=3, backoff_base_seconds=2.0),
    'www.cgarsltd.co.uk': HostPolicy(max_parallel=1, min_interval_seconds=2.5, max_attempts=3, backoff_base_seconds=2.0),
    'dreamingpipes.com': HostPolicy(max_parallel=1, min_interval_seconds=1.5, max_attempts=4, backoff_base_seconds=2.0),
    'www.dreamingpipes.com': HostPolicy(max_parallel=1, min_interval_seconds=1.5, max_attempts=4, backoff_base_seconds=2.0),
    'havahavana.com': HostPolicy(max_parallel=1, min_interval_seconds=2.5, max_attempts=4, backoff_base_seconds=2.0),
    'www.havahavana.com': HostPolicy(max_parallel=1, min_interval_seconds=2.5, max_attempts=4, backoff_base_seconds=2.0),
    'pipeuncle.com': HostPolicy(max_parallel=1, min_interval_seconds=1.0, max_attempts=3, backoff_base_seconds=1.5),
    'www.pipeuncle.com': HostPolicy(max_parallel=1, min_interval_seconds=1.0, max_attempts=3, backoff_base_seconds=1.5),
    'tobaccolifestyle.com': HostPolicy(max_parallel=1, min_interval_seconds=2.5, max_attempts=4, backoff_base_seconds=2.0),
    'www.tobaccolifestyle.com': HostPolicy(max_parallel=1, min_interval_seconds=2.5, max_attempts=4, backoff_base_seconds=2.0),
    'pipemoment.com': HostPolicy(max_parallel=1, min_interval_seconds=1.5, max_attempts=4, backoff_base_seconds=1.5),
    'www.pipemoment.com': HostPolicy(max_parallel=1, min_interval_seconds=1.5, max_attempts=4, backoff_base_seconds=1.5),
}


class HostCooldown(Exception):
    def __init__(self, status_code: int, remaining: float):
        self.status_code = status_code
        self.remaining = remaining
        super().__init__(f'http_{status_code}')


class HostGate:
    def __init__(self, policy: HostPolicy):
        self._policy = policy
        self._semaphore = threading.BoundedSemaphore(value=max(1, policy.max_parallel))
        self._interval_lock = threading.Lock()
        self._next_ready_at = 0.0
        self._cooldown_until = 0.0
        self._cooldown_status = 0

    def check_cooldown(self) -> None:
        with self._interval_lock:
            remaining = self._cooldown_until - time.monotonic()
            if remaining > 0:
                raise HostCooldown(self._cooldown_status, remaining)

    def observe_response(self, response) -> None:
        if response.status_code not in TRANSIENT_STATUS_CODES:
            return
        retry_after = _retry_after_seconds(response)
        short_rate_limit = False
        if response.status_code == 429:
            if retry_after is None:
                retry_after = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
            elif retry_after == 0:
                return
            else:
                short_rate_limit = retry_after <= self._policy.backoff_cap_seconds
        elif retry_after is None or retry_after <= self._policy.backoff_cap_seconds:
            return
        with self._interval_lock:
            deadline = time.monotonic() + retry_after
            if deadline > self._cooldown_until:
                self._cooldown_until = deadline
                self._cooldown_status = response.status_code
        # The triggering request can use its existing short retry. Other work
        # for the host must observe the deadline as soon as the response arrives.
        if not short_rate_limit:
            self.check_cooldown()

    def acquire(self) -> None:
        self._semaphore.acquire()
        try:
            self.check_cooldown()
            delay = 0.0
            if self._policy.min_interval_seconds > 0:
                with self._interval_lock:
                    now = time.monotonic()
                    delay = max(0.0, self._next_ready_at - now)
                    scheduled = max(now, self._next_ready_at)
                    self._next_ready_at = scheduled + self._policy.min_interval_seconds
            if delay > 0:
                time.sleep(delay)
            self.check_cooldown()
        except Exception:
            self._semaphore.release()
            raise

    def release(self) -> None:
        self._semaphore.release()


def _normalize_host(url: str) -> str:
    return urlparse(url).netloc.lower().strip()


def _load_host_policy_overrides() -> Dict[str, HostPolicy]:
    raw = os.getenv('HOST_POLICY_JSON', '').strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        warn(f'HOST_POLICY_JSON 解析失败，忽略自定义 host 策略: {exc}')
        return {}
    if not isinstance(payload, dict):
        warn('HOST_POLICY_JSON 不是对象，忽略自定义 host 策略')
        return {}

    policies: Dict[str, HostPolicy] = {}
    for host, config in payload.items():
        if not isinstance(host, str) or not isinstance(config, dict):
            continue
        normalized_host = host.lower().strip()
        policies[normalized_host] = HostPolicy(
            max_parallel=max(1, int(config.get('max_parallel', DEFAULT_HOST_POLICY.max_parallel))),
            min_interval_seconds=max(0.0, float(config.get('min_interval_seconds', DEFAULT_HOST_POLICY.min_interval_seconds))),
            max_attempts=max(1, int(config.get('max_attempts', DEFAULT_HOST_POLICY.max_attempts))),
            backoff_base_seconds=max(0.1, float(config.get('backoff_base_seconds', DEFAULT_HOST_POLICY.backoff_base_seconds))),
            backoff_cap_seconds=max(0.5, float(config.get('backoff_cap_seconds', DEFAULT_HOST_POLICY.backoff_cap_seconds))),
        )
    return policies


def _resolve_host_policy(host: str, host_policy_overrides: Optional[Dict[str, HostPolicy]] = None) -> HostPolicy:
    if host_policy_overrides and host in host_policy_overrides:
        return host_policy_overrides[host]
    if host in DEFAULT_HOST_POLICY_OVERRIDES:
        return DEFAULT_HOST_POLICY_OVERRIDES[host]
    return DEFAULT_HOST_POLICY


def _build_host_gates(tasks: List[Dict], host_policy_overrides: Optional[Dict[str, HostPolicy]] = None,
                      existing: Optional[Dict[str, HostGate]] = None) -> Dict[str, HostGate]:
    gates = existing if existing is not None else {}
    for task in tasks:
        host = _normalize_host(task.get('url', ''))
        if not host or host in gates:
            continue
        canonical = host.removeprefix('www.')
        gates[host] = (gates.get(canonical) or gates.get('www.' + canonical)
                       or HostGate(_resolve_host_policy(host, host_policy_overrides)))
    return gates


def _retry_after_seconds(response) -> Optional[float]:
    value = (response.headers or {}).get('Retry-After')
    if not value:
        return None
    value = value.strip()
    if not value:
        return None
    if value.isdigit():
        return max(0.0, float(value))
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return max(0.0, retry_at.timestamp() - time.time())


def _should_retry_status(status_code: int) -> bool:
    return status_code in TRANSIENT_STATUS_CODES


def _should_retry_exception(exc: Exception) -> bool:
    return isinstance(exc, (RequestException, CurlRequestsError))


def _compute_retry_delay(attempt_index: int, policy: HostPolicy, response=None) -> float:
    retry_after = _retry_after_seconds(response) if response is not None else None
    if retry_after is not None:
        return min(policy.backoff_cap_seconds, retry_after)
    backoff = policy.backoff_base_seconds * (2 ** max(0, attempt_index - 1))
    jitter = random.uniform(0.0, 0.35)
    return min(policy.backoff_cap_seconds, backoff + jitter)
