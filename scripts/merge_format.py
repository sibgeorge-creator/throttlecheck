#!/usr/bin/env python3
"""Merge the three subagent results into the final throttle-check output.

Pure (stdlib only, no network). Keeps all string formatting out of the LLM so
the main thread spends no tokens on table-building.

Input: one JSON object on stdin:
  {
    "pool": "r1pricing9",
    "scope":   {"namespace": "...", "clusters": ["tess148"]},   # optional
    "runtime":  [{"pod": "p1", "signal": "GC",  "peak": "1.2s", "cluster": "tess148", "note": "heap 99% full-GC -> leak suspect"}, ...],
    "resource": [{"pod": "p1", "signal": "CPU", "peak": "38%",  "cluster": "tess148"}, ...]
  }
Each row needs at least "pod" and "signal". "peak", "cluster" and "note" are optional.
"note" is a behaviour insight (pod-level); when any row has one a "behaviour" column is added.
Fold container detail (e.g. heap%) into "peak" (e.g. "3.8s / heap 99%").

Output (stdout):
  line 1: space-separated pod names (copyable), sorted by #signals desc then name
  blank line
  markdown table: pod | signals | peak | cluster [| behaviour]
Empty case:
  "No throttling pods in <pool> (last 30m)."

Usage:
  cat result.json | python3 merge_format.py
  python3 merge_format.py < result.json
"""
import json
import sys

# Canonical display order for signals (matches the user's listing: cpu, gc, tps, memory, busy threads).
SIGNAL_ORDER = ["CPU", "GC", "TPS", "Memory", "BusyThreads"]
_ALIASES = {
    "cpu": "CPU",
    "gc": "GC",
    "tps": "TPS", "throughput": "TPS", "transactions": "TPS",
    "memory": "Memory", "mem": "Memory",
    "busythreads": "BusyThreads", "busy_threads": "BusyThreads", "threads": "BusyThreads",
}


def _canon(sig):
    return _ALIASES.get(str(sig).strip().lower(), str(sig).strip())


def _signal_key(sig):
    c = _canon(sig)
    return SIGNAL_ORDER.index(c) if c in SIGNAL_ORDER else len(SIGNAL_ORDER)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception as e:  # noqa: BLE001
        print(f"error: could not parse JSON on stdin: {e}", file=sys.stderr)
        return 2

    pool = data.get("pool", "<pool>")
    rows = list(data.get("runtime") or []) + list(data.get("resource") or [])

    # Merge by pod: union of signals, per-signal peak, first non-empty cluster.
    pods = {}
    for r in rows:
        pod = (r.get("pod") or "").strip()
        if not pod:
            continue
        sig = _canon(r.get("signal") or r.get("type") or "")
        if not sig:
            continue
        entry = pods.setdefault(pod, {"signals": {}, "cluster": "", "note": ""})
        peak = r.get("peak")
        # Keep the first peak we see for a (pod, signal); dedupe repeats.
        entry["signals"].setdefault(sig, peak if peak not in (None, "") else None)
        if not entry["cluster"] and r.get("cluster"):
            entry["cluster"] = str(r["cluster"])
        if not entry["note"] and r.get("note"):
            entry["note"] = str(r["note"])

    if not pods:
        print(f"No throttling pods in {pool} (last 30m).")
        return 0

    def sort_key(item):
        name, e = item
        return (-len(e["signals"]), name)

    ordered = sorted(pods.items(), key=sort_key)

    # Line 1: copyable pod list.
    print(" ".join(name for name, _ in ordered))
    print()

    # Table. Add a behaviour column only if at least one pod carries a note.
    has_notes = any(e["note"] for _, e in ordered)
    if has_notes:
        print("| pod | signals | peak | cluster | behaviour |")
        print("|-----|---------|------|---------|-----------|")
    else:
        print("| pod | signals | peak | cluster |")
        print("|-----|---------|------|---------|")
    for name, e in ordered:
        sigs = sorted(e["signals"].keys(), key=_signal_key)
        sig_str = ", ".join(sigs)
        peak_parts = [f"{s}={e['signals'][s]}" for s in sigs if e["signals"][s]]
        peak_str = ", ".join(peak_parts) if peak_parts else "-"
        cluster = e["cluster"] or "-"
        if has_notes:
            print(f"| {name} | {sig_str} | {peak_str} | {cluster} | {e['note'] or '-'} |")
        else:
            print(f"| {name} | {sig_str} | {peak_str} | {cluster} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
