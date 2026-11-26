"""Timed cua-driver call wrapper and multi-worker audit metrics aggregator."""

from __future__ import annotations

import csv
import datetime
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

from .cua import find_binary


def audit_call(
    tool: str,
    payload_json: str,
    *,
    log_path: Path | None = None,
    session: str | None = None,
) -> int:
    """Invoke `cua-driver <tool> <json>`, append a timed row to metrics.tsv, and relay stdout."""
    binary = find_binary()
    if not binary:
        print(
            "cua-driver is not installed. See https://cua.ai/docs/cua-driver/quickstart",
            file=sys.stderr,
        )
        return 2

    log = log_path or Path(os.environ.get("CUA_AUDIT_LOG", Path.cwd() / "metrics.tsv"))
    ses = session or os.environ.get("CUA_AUDIT_SESSION", "audit")
    log.parent.mkdir(parents=True, exist_ok=True)
    if not log.exists():
        log.write_text("ts\ttool\tsession\tms\tbytes\toutcome\tnote\n", encoding="utf-8")

    t0 = time.monotonic()
    proc = subprocess.run([binary, tool, payload_json], capture_output=True, text=True)
    ms = round((time.monotonic() - t0) * 1000)
    out = proc.stdout or proc.stderr or ""
    size_bytes = len(out.encode("utf-8"))

    outcome = "ok" if proc.returncode == 0 else "error"
    if '"refused"' in out or '"refusal"' in out:
        outcome = "refused"

    note = ""
    if '"effect":"unverifiable"' in out or '"effect": "unverifiable"' in out:
        note = "unverifiable"
    elif '"suspected_noop"' in out:
        note = "suspected_noop"

    short = payload_json.replace("\t", " ").replace("\n", " ")[:80]
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"{ts}\t{tool}\t{ses}\t{ms}\t{size_bytes}\t{outcome}\t{note} | {short}\n")

    sys.stdout.write(out)
    return proc.returncode


def _num(value: str | None) -> float:
    try:
        return float(value or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def audit_aggregate(root: Path) -> int:
    """Aggregate <root>/*/metrics.tsv files produced by `macos-e2e audit-call`."""
    rows: list[dict[str, str]] = []
    for path in sorted(root.resolve().glob("*/metrics.tsv")):
        app = path.parent.name
        with path.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh, delimiter="\t"):
                row["app"] = app
                rows.append(row)

    if not rows:
        print(f"no metrics.tsv found under {root.resolve()}", file=sys.stderr)
        return 1

    print(
        f"{'app':14s} {'calls':>5s} {'wall_s':>7s} {'ms_med':>7s} {'ms_max':>7s} "
        f"{'MB_out':>7s} {'bytes_med':>9s} {'err':>4s} {'refuse':>6s}"
    )
    for app in dict.fromkeys(r["app"] for r in rows):
        rs = [r for r in rows if r["app"] == app]
        ms = [_num(r.get("ms")) for r in rs]
        by = [_num(r.get("bytes")) for r in rs]
        err = sum(1 for r in rs if r.get("outcome") == "error")
        ref = sum(1 for r in rs if r.get("outcome") == "refused")
        print(
            f"{app:14s} {len(rs):5d} {sum(ms)/1000:7.1f} {statistics.median(ms):7.0f} "
            f"{max(ms):7.0f} {sum(by)/1e6:7.2f} {statistics.median(by):9.0f} {err:4d} {ref:6d}"
        )

    heavy = sorted(rows, key=lambda r: -_num(r.get("bytes")))[:8]
    print("\nheaviest responses:")
    for r in heavy:
        print(
            f"  {_num(r.get('bytes'))/1024:7.1f} KB  {r['app']:12s} "
            f"{r.get('tool', ''):18s} {(r.get('note') or '')[:60]}"
        )

    print("\nfailures / refusals:")
    for r in rows:
        if r.get("outcome") != "ok" or (r.get("note") or "").strip().split("|")[0].strip():
            print(
                f"  {r['app']:12s} {r.get('tool', ''):18s} {r.get('outcome', ''):8s} "
                f"{(r.get('note') or '')[:50]} {r.get('bytes', '0'):>7s}B"
            )

    tools: dict[str, list[float]] = {}
    for r in rows:
        t = tools.setdefault(r.get("tool", ""), [0.0, 0.0, 0.0])
        t[0] += 1
        t[1] += _num(r.get("ms"))
        t[2] += _num(r.get("bytes"))
    print("\nby tool:")
    for name, (count, total_ms, total_bytes) in sorted(tools.items(), key=lambda kv: -kv[1][1]):
        print(
            f"  {name:20s} n={int(count):3d} med~{total_ms/count:6.0f}ms  "
            f"{total_bytes/count/1024:6.1f} KB/call"
        )
    return 0
