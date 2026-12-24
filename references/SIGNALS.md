# Throttle signals (last 30 min)

Five signals define "throttling" for a pool. Primary source is the **pre-classified `appstats`
`appevent` event stream** (eBay already buckets app health by `type`), which is far cheaper than raw
per-pod time series. If a signal is not populated in events, fall back to the raw metric.
Exact queries live in `config/queries.json`.

| Signal        | Event `type` | Collector | What "throttling" means | Peak unit | Raw-metric fallback |
|---------------|--------------|-----------|--------------------------|-----------|----------------------|
| CPU           | `cpu`        | resource  | Container CPU CFS-throttled / high CPU events | % periods throttled | `container_cpu_cfs_throttled_periods_total / ..._cfs_periods_total` |
| GC            | `gc`         | runtime   | Excessive GC pause / GC pressure events | gc pause/pressure | `jvm_gc_pause_seconds_sum` |
| TPS           | `tps`        | runtime   | Throughput anomaly — load shed or TPS drop | tps | `rate(app_transactions_total[5m])` |
| Memory        | `memory`     | resource  | Working set near/over limit | % of mem limit | `container_memory_working_set_bytes / kube_pod_container_resource_limits{resource="memory"}` |
| Busy Threads  | `busythreads`| runtime   | Request threads near max (pool saturation) | busy/max threads | `container_threads` |

## Collector split (3-agent workflow)
- **Agent 1 — Scope:** pool → `{namespace, clusters[]}`.
- **Agent 2 — runtime:** `GC`, `TPS`, `BusyThreads`.
- **Agent 3 — resource:** `CPU`, `Memory`.
Agents 2 & 3 run in parallel; each returns a compact JSON array `[{pod, signal, peak, cluster}]`.

## Confirmed from live runs (2026-12-24) — these overrode the original assumptions
- **Schema is `appevent_v3`**, not `appevent_15min` (which does not exist).
- **appstats event `type` ≠ resource signals.** `type` holds app transaction names (`API`, `AsyncCb`,
  `AxisInflowPipeline`, ...). None of cpu/gc/tps/memory/busythreads are event types → all five signals
  are sourced from **Prometheus metrics** (`source:"metric"` in queries.json).
- **Filter metrics by the `pool` label** (`pool="$POOL"`). Pods are named after the app, not the pool
  (`r1apilwiocont` → `apilwiocont-v2-<rs>-<cluster>-<hash>`), so `pod=~"$POOL.*"` matches nothing.
- **A pool spans many clusters** — omit `$CLUSTER`, read it back via `max by (pod, cluster)`.
- **Backend:** use `mcp__sherlock__sherlock__*`; `mcp__tess__*` proxies to a flaky `sherlockio` VIP.

## Phase 0 — confirm when onboarding a NEW pool
1. `list_metrics_label_values(label="pool", regex="<POOL>")` → confirm the pool carries a `pool` label.
2. For each `verified:false` signal (GC/TPS/BusyThreads), use its `discover_hint` to find the working
   metric name for this pool, then write the confirmed `metric_query` + `verified:true` into queries.json.
3. Calibrate each `threshold` against one known-busy pod.
4. Persist `{namespace, clusters[], pod_prefix}` to `config/pool-map.json`.
All Phase-0 output is config only — steady-state runs stay deterministic and cheap.
