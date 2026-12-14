# Crawler health checks

Check workflow state as well as the latest run. Public repositories with no
activity for 60 days can have their scheduled workflows disabled by GitHub:
https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows

```sh
gh api repos/ceion6/crawler-pub/actions/workflows --jq '.workflows[] | {name,state}'
gh run list -R ceion6/crawler-pub --limit 10
```

To isolate workflow-to-server connectivity, run
`gh workflow run verify_monitor.yml -R ceion6/crawler-pub`. It reads at most
two signed subscription pages per tier, with refresh disabled. It does not
fetch any source or submit observations, and only logs sample counts.

When the state is `disabled_inactivity`, restore the existing schedules:

```sh
gh workflow enable crawl_runner.yml -R ceion6/crawler-pub
gh workflow enable daily_full_crawl.yml -R ceion6/crawler-pub
gh workflow run crawl_runner.yml -R ceion6/crawler-pub
```

Wait for the subscription run to finish before testing one daily shard:

```sh
gh workflow run daily_full_crawl.yml -R ceion6/crawler-pub -f shard=0
```

Review actual `ok`, `failed`, `skipped` and reported results, not just the green
run icon. The run summary lists failure reasons. A run fails after reporting its
results if every reported fetch failed, or at least 10 fetches failed and the
failure rate reached 20%. Explicit skips are excluded from the denominator.
The summary shows newly recorded server observations separately from fetch
results. A replay can record zero new observations. Empty task pools and
shards still get a summary. An empty catalog pool raises a warning. An
invalid task response or report acknowledgement fails the run.
Task pulls use URL cursors when the first response includes a cursor field.
The whole run uses offsets if the first response comes from an older server.
An established cursor must keep advancing until the final page.

MySmokingShop checks its published robots rules before requesting products.
For a 301, check where the merchant sends the original listing. An unchanged
product slug and variant can identify a move out of the old category. A new
pack size or ambiguous destination needs independent product evidence.
Check the target product's own stock and GBP price. A failed lookup keeps
the last confirmed observation and its time.

4N, 70, HH and TL use their public tobacco collection feeds. Threads share
one load per catalog endpoint and locale. Different catalogs can load in
parallel. Catalog failures are cached for the run. Requested variant IDs
determine stock and price. A missing handle can use the UCP lookup. A
similar handle returned by UCP requires a unique matching variant ID from
the listing URL. The repository contains no catalog or private task data.

The daily workflow uses a single job definition. Each scheduled time runs
its assigned shard. A manual run can select one shard or all three. When
running all three, only shard 0 requests a target refresh.

Successful HTTP observations carry `observed_at` from response receipt.
Cached products keep the timestamp of their source page.

403/challenge responses require an available authorized source or normal
interactive access. Repeated requests do not make them valid product data.
Dreaming Pipes and its subdomains are skipped under section 12 of its
[Terms and Conditions](https://dreamingpipes.com/terms-and-conditions/).
The runner counts these skips as `source_permission_paused` and keeps the
previous observations on the server.
PipeUncle 403 or HTML API responses stop further probes for the current run;
every affected listing is still reported as a failed fetch, and a new process
probes again. Product-missing JSON responses do not stop other products.
404s require checking whether the listing was removed or renamed. Neither
condition should be converted into a successful stock result.
As of 2026-12-15 the legacy PipeUncle API returned HTTP 404 across all three
catalog shards and subscription tasks. Both scheduled workflows default to
`MONITOR_PIPEUNCLE_PAUSED=true` until an authorized, compatible source is verified.
Paused listings are explicitly counted as `pipeuncle_source_unavailable_paused`,
are not fetched or reported, and retain their last confirmed observations.
A workflow warning and summary expose this loss of coverage even if the run
passes the existing health threshold. Only set the repository Actions variable
`MONITOR_PIPEUNCLE_PAUSED` to `false` after validating authorized access and
product identity, stock and price semantics. This is containment, not restored
PipeUncle coverage.

The generic parser requires explicit, consistent stock markers. Missing or
conflicting markers produce failed observations and preserve the last
confirmed inventory.

Local checks: `python -m pytest tests -q` (or `pytest tests -q`) and `git diff --check`.
The `Tests` workflow runs the same suite on pushes and pull requests.
`runner/host_gate.py` owns per-host pacing and retry policy; `runner/http_client.py`
owns HTML sessions and TLS profile fallback. `runner/providers/shopify.py` and
`runner/providers/pipemoment.py` handle those feeds; `runner/main.py` keeps the
run orchestration and compatibility entry points.
