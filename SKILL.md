---
name: throttle-check
description: Given a pool name, find the pods throttling in the last 30 minutes across CPU, GC, TPS, Memory, and Busy Threads. Returns one copyable line of pod names, a compact per-pod table, and a 2-line summary. Use for "/throttle-check <pool>", "which pods are throttling in <pool>", "check <pool> cpu/gc/tps/memory/busy threads".
argument-hint: <pool>
allowed-tools: Agent, Read, Write, Bash(python3 .claude/skills/throttle-check/scripts/merge_format.py*), mcp__sherlock__sherlock__query_metrics(*), mcp__sherlock__sherlock__query_events(*), mcp__sherlock__sherlock__list_metrics_label_values(*), mcp__sherlock__sherlock__find_metrics_series(*), mcp__sherlock__sherlock__list_events_label_values(*), mcp__sherlock__sherlock__list_event_schemas(*), mcp__sherlock__sherlock__get_schema(*), mcp__tess__query_events(*), mcp__tess__query_metrics(*), mcp__tess__list_events_label_values(*), mcp__tess__list_event_schemas(*), mcp__tess__get_schema(*), mcp__tess__resolve_endpoint(*), mcp__tess__cms_query(*)
---

# throttle-check

Input: a **pool name**. Output: throttling pods in the **last 30 min** across **CPU, GC, TPS, Memory,
Busy Threads** — a copyable pod line, a mini table, then **exactly 2 lines** explaining what's going on.

Design goal: **very few tokens.** Bulky metric/event payloads stay inside subagents; the main thread
only ever sees compact JSON. Do not paste raw query output into the conversation.

Config: `config/queries.json` (pre-baked queries + thresholds), `config/pool-map.json` (scope cache),
`references/SIGNALS.md` (signal definitions). `SKILL_DIR = .claude/skills/throttle-check`.

## Backend (read first)
Primary MCP backend is **`mcp__sherlock__sherlock__*`** (gateway `https://mcp.aigateway.vip.ebay.com/mcp`).
`mcp__tess__*` is only a **fallback** — it proxies to a separate `sherlockio` VIP that is frequently down
(`Failed to connect ... fetch failed`). If sherlock itself is unauthenticated, tell the user to run `/mcp`
to reconnect, then verify with `/mcp-ping`, then retry. Prefer sherlock tools in every agent prompt.

Key facts baked in from live runs (do NOT re-derive):
- appstats events schema is **`appevent_v3`** (not `appevent_15min`). Its `type` field is **application
  transaction names** (API, AsyncCb, ...), NOT resource signals — so all five signals come from
  **Prometheus metrics**, filtered by the **`pool` label** (`pool="$POOL"`), never by pod regex.
- Pods are named after the **app**, not the pool (pool `r1apilwiocont` → pods `apilwiocont-v2-<rs>-<cluster>-<hash>`).
- A pool spans **many clusters**. Do not pin one `$CLUSTER`; omit cluster from the selector and read it
  back with `sum/max by (pod, cluster)`. Instant queries on 15-min data often return empty — use
  `max_over_time(...[30m:5m])` or a range query with `step=5m`.

## Which path? (decide first — this is the speed lever)

Read `config/queries.json` and `config/pool-map.json` once.

- **FAST PATH (default, target < 1 min)** — use it when the pool is in `pool-map.json` **and** every signal
  you'd scan is `verified:true`. Run the queries **directly from the main thread, in parallel** — do NOT
  spawn subagents. Verified PromQL + `topk()` + `format=csv` returns a handful of tiny rows; there is
  nothing to hide in a subagent, and a subagent costs ~130–160k tokens and 25–55s of spin-up each. That
  overhead — not the queries — is what makes a run slow.
- **COLD PATH (discovery)** — only when the pool is new to `pool-map.json`, or a signal is `verified:false`
  and its primary query returns empty (needs `discover_hint` exploration). Then use the subagent funnel
  below to keep bulky exploration out of context, and **persist** what you learn so the next run is fast.

TPS is `verified:false` with no per-pod metric on `appstats` pools; in the fast path make **one** best-effort
`topk` call and if it's empty, skip it (don't trigger the cold path just for TPS).

## Fast path — ONE parallel round, no subagents (target: a few seconds)

The final table is always the *currently-throttling* set, so there is no reason to scan 30m first and prune
in a second round — scan directly at the **`[5m:1m]` "now" window** (which, for these sustained-throttle
pools, has ≈ the same peak as `[30m:5m]`). Fire everything below in **one message, all calls parallel**, each
`query_type=instant`, `format=csv`, `topk(10, …)` so pod/cluster come back in the CSV header:

1. **Per live signal — the "now" scan.** For every signal that is `verified:true` **and not in this pool's
   `skip_signals`** (see pool-map), fire its `[5m:1m]` query. Keep pods past `keep_if`. (CPU is almost always
   the only one that fires on appstats pools; GC/BusyThreads have series but sit at ~0, so they stay in but
   cost nothing.)
2. **Two scalar counts for the summary**, fired in the same batch:
   `count(<primary signal expr>[30m:5m] > thr)` and `count(<…>[5m:1m] > thr)`. The 5m count is "still
   throttling now"; `30m − 5m ≈ recovered`. This is the only reason to touch the 30m window, and it's one
   cheap scalar, not a round.

That's it — one round. Pods present in the 5m scan past `keep_if` are the survivors; nothing to re-confirm.

**Skip the dead signals.** On `appstats` pools the Memory-limit ratio (`kube_pod_container_resource_limits
{resource="memory"}`) and app-TPS (`app_transactions_total`) publish **no series** — they return `# No data`
every run. List them in the pool's `skip_signals` so repeat runs don't fire them. Re-probe them only on a
cold/first run for a pool (one call each); if still empty, record `skip_signals` and move on.

**Container detail is optional now.** Only add a Round 2 for `container_detail` when a *non-CPU* signal fires
(GC→heap_pct+gc_flavour, Memory→workingset/limit, BusyThreads→busy vs max) and you need to tell leak vs
churn. For CPU-only throttling, classify behaviour straight from the counts: `30m ≈ 5m` ⇒ **flat/sustained**
(resource-bound), a big `30m ≫ 5m` ⇒ **spiky/recovering**. No extra queries.

Then go straight to **Stage D (merge + format)** and **Stage E (2-line summary)** below.

## Cold path — subagent funnel (discovery only)

Use this ONLY per the decision above. The whole point is to spend expensive calls only on pods that matter:
Stage A is a cheap wide scan, Stage B prunes to what's still happening, Stage C drills deep on survivors.

### Stage A — 30m scan: WHO is throttling (Agents 2 & 3, parallel)
If `config/pool-map.json` has this pool, reuse its cached selector/clusters (skip scope discovery).
Read `config/queries.json` once; substitute `$POOL`/`$NS`. Spawn two `general-purpose` subagents in ONE
message:

**Agent 2 — runtime `GC, TPS, BusyThreads`.  Agent 3 — resource `CPU, Memory`.**

Give each (only the signal list differs):

> Collector for eBay pool `<POOL>` (namespace `<NS>`), window = LAST 30 MIN. Use ONLY
> `mcp__sherlock__sherlock__*` tools (query_metrics, list_metrics_label_values, find_metrics_series) —
> NOT `mcp__tess__*`. For EACH signal in `<SIGNAL_LIST>` run its `metric_query` from queries.json,
> filtering by the `pool` label and reading `cluster` back (`max by (pod, cluster)`). If a signal is
> `verified:false`, spend ≤3 calls on its `discover_hint` to find the working metric name, then record
> the exact query you used. Keep only pods past `keep_if`; record peak with `peak_unit`.
> Return STRICT minified JSON ONLY: `{"pods":[{"pod":"p1","signal":"GC","peak":"1.2s","cluster":"tess148_prod"}],"queries":{"GC":"<promql that worked>"}}`.
> Empty pods array if none. No raw time series, no prose.

### Stage B — confirm still-PRESENT & active NOW (cheap, main thread or one agent)
Take the DISTINCT (pod, signal) pairs from Stage A. Run each signal's `still_active_query` (a short
`[5m]` window, not 30m) for just those pods. Keep a pod ONLY if it (a) **still appears in the series** —
i.e. the pod still exists; churned/replaced pods drop out = `absent` — AND (b) is **still past `keep_if`
now**. Pods present but back under threshold are `recovered`. **Only currently-present, still-throttling
pods go downstream** — the final table must not list pods that already recovered or no longer exist. Track
counts of recovered vs absent for the summary.

### Stage C — container detail + behaviour insight (survivors only)
For each survivor, pull container-level info for its dominant signal via `container_detail` in queries.json
(do NOT re-scan the pool):
- GC → `heap_pct` (used/max) + `gc_flavour` (young vs full/Old-Gen, by action/cause).
- CPU → cfs throttled vs quota, container cpu limit.
- Memory → working set vs limit, RSS/cache split.
- BusyThreads → busy vs max threads for the web container.
Then classify **behaviour** from a 30m range (step 5m) on the signal + heap: is it **rising / flat / spiky**,
and is the resource **pinned near max** (→ leak / memory-pressure) or a **healthy sawtooth** (→ churn)?
Emit this as a short pod-level `note` (e.g. `"heap 99% + rising full-GC → leak suspect"`). Fold the
container number into `peak` (e.g. `"3.8s / heap 99%"`). Keep notes to a classification, never raw series.
Collector return contract now includes `note`:
`{"pods":[{"pod":"p1","signal":"GC","peak":"3.8s / heap 99%","cluster":"tess137_prod","note":"heap pinned near max + rising full-GC → leak suspect"}], "recovered":[...], "absent":[...]}`

### Stage D — merge + format (no tokens on string work)
Build one JSON object `{pool, scope, runtime, resource}` (use the Stage-B/C survivor set) and pipe it to
the formatter:

```bash
echo '<MERGED_JSON>' | python3 .claude/skills/throttle-check/scripts/merge_format.py
```

Print its stdout verbatim. If it prints `No throttling pods ...`, that is the final answer — still add the
2-line summary. Then **persist**: write/update this pool's entry in `config/pool-map.json`
(`{namespace, clusters[], pod_prefix}`) and any newly-confirmed metric queries into `config/queries.json`
(`metric_query` + `verified:true`) so the next run skips discovery.

### Stage E — two-line summary
After the table, write **exactly two lines**, plain language:
- Line 1: which signal(s) dominate, how many pods still throttling (and how many recovered since the 30m scan).
- Line 2: the likely so-what / next step (resource-bound vs traffic-bound; config vs capacity).
No extra sections, no remediation essay.

## Rules
- **Default to the fast path** (direct parallel queries, no subagents) whenever the pool is cached and its
  signals are verified. Reach for the cold-path subagent funnel only for genuine discovery.
- Last 30 min for the scan; "still active" round is "now". Five signals only: CPU, GC, TPS, Memory, Busy Threads.
- Metrics filtered by the `pool` label, span all clusters, read `cluster` back. Never pod-regex on `$POOL`.
- Keep payloads tiny: `topk(10, …)` + `format=csv` on every metric call, fast path or cold.
- Subagents (cold path only) return compact JSON only — enforce it; never echo raw payloads.
- Prefer `mcp__sherlock__sherlock__*`; fall back to `mcp__tess__*` only if sherlock is unavailable.
- Only drill container-specific (Stage C) on pods confirmed still-throttling in Stage B.
- On first run for a new pool, persist confirmed scope/selector to `config/pool-map.json` and verified
  queries to `config/queries.json` (Phase-0 in `references/SIGNALS.md`).
