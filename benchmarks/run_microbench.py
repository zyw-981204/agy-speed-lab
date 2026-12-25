#!/usr/bin/env python3
"""Layer 1 Benchmark: Deterministic zero-API microbenchmark for agy-speed-lab (v0.2).

Measures:
1. PreToolUse hook latency overhead (p50/p95/mean ms) for skipped vs wrapped commands.
2. End-to-end cmd_compact_wrap.py class-aware compaction across 7 synthetic workloads
   at the v0.2 defaults (`max_bytes=9216`, `max_lines=0`, `enabled_classes=noisy`):
   - pytest_buried_failure  (noisy -> compacted <=9KB, 100% error recall, survives simulated 10,261B host cap)
   - bundler_build_ansi     (noisy -> compacted <=9KB, 100% TS error recall, survives simulated 10,261B host cap)
   - progress_spam_dups     (noisy -> compacted <=9KB via ANSI/CR/dup cleanup)
   - minified_json_40kb     (structured -> exact passthrough, no spill created)
   - git_diff_large         (diff -> exact passthrough, no spill created)
   - plain_inspection_20kb  (unknown -> exact passthrough, no spill created)
   - small_passthrough      (<=9KB, exit 42 -> exact byte-for-byte passthrough)

Runs completely offline in <5s using an isolated temporary cache directory.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from cmd_compact_wrap import (  # noqa: E402
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    NATIVE_TRUNCATION_KEEP_BYTES,
    classify_output,
)

HOOK_SCRIPT = os.path.join(REPO_ROOT, "scripts", "pre_tool_compact_hook.py")
WRAPPER_SCRIPT = os.path.join(REPO_ROOT, "scripts", "cmd_compact_wrap.py")
EXPERIMENTS_PATH = os.path.join(REPO_ROOT, "experiments.json")
HOST_TRUNCATION_TRIGGER_BYTES = 10261


def percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[idx]


def bench_hook_overhead(runs: int = 40) -> Dict[str, Any]:
    cases = {
        "skipped_tiny": {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "git status", "WaitMsBeforeAsync": 5000},
            }
        },
        "wrapped_cmd": {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "pytest -vv tests/", "WaitMsBeforeAsync": 10000},
            }
        },
    }
    env = os.environ.copy()
    env["AGY_SPEED_LAB_EXPERIMENTS"] = EXPERIMENTS_PATH
    # Strip caller session IDs so Layer 1 hook microbenchmark stays deterministic
    # even when invoked from a session hashed into the 20% holdout group.
    for _sid_env in (
        "AGY_CONVERSATION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "AGY_SESSION_ID",
        "CONVERSATION_ID",
        "ORCA_SESSION_ID",
    ):
        env.pop(_sid_env, None)

    results: Dict[str, Any] = {}
    for label, payload in cases.items():
        raw_in = json.dumps(payload)
        times_ms: List[float] = []
        valid_count = 0
        for _ in range(runs):
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, HOOK_SCRIPT],
                input=raw_in,
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            times_ms.append(dt_ms)
            if proc.returncode == 0:
                try:
                    out = json.loads(proc.stdout)
                except Exception:
                    out = None
                if label == "skipped_tiny" and out == {}:
                    valid_count += 1
                elif (
                    label == "wrapped_cmd"
                    and isinstance(out, dict)
                    and "decision" not in out
                    and "cmd_compact_wrap.py" in str((out.get("overwrite") or {}).get("CommandLine", ""))
                ):
                    valid_count += 1

        results[label] = {
            "runs": runs,
            "valid": valid_count,
            "p50_ms": round(percentile(times_ms, 0.50), 2),
            "p95_ms": round(percentile(times_ms, 0.95), 2),
            "mean_ms": round(statistics.mean(times_ms), 2),
        }
    return results


def build_synthetic_workloads() -> List[Dict[str, Any]]:
    # 1. pytest_buried_failure (noisy)
    pytest_lines = [
        "\x1b[1m============================= test session starts ==============================\x1b[0m",
        "platform linux -- Python 3.11.9, pytest-8.2.0",
        "collected 180 items",
    ]
    for i in range(1, 498):
        if i == 180:
            pytest_lines.extend(
                [
                    "\x1b[31mFAILED tests/test_checkout.py::test_apply_coupon - AssertionError: expected status 200, got 503 for /v1/checkout\x1b[0m",
                    '  File "tests/test_checkout.py", line 84, in test_apply_coupon',
                    "E       AssertionError: expected status 200, got 503 for /v1/checkout",
                ]
            )
        elif i == 340:
            pytest_lines.extend(
                [
                    "\x1b[31mFAILED tests/test_inventory.py::test_reserve_lock - AssertionError: inventory lock mismatch expected=42 actual=41\x1b[0m",
                    '  File "tests/test_inventory.py", line 129, in test_reserve_lock',
                    "E       AssertionError: inventory lock mismatch expected=42 actual=41",
                ]
            )
        else:
            pytest_lines.append(
                f"\x1b[32mtests/unit/test_module_{i % 25:02d}.py::test_case_{i:03d} PASSED [ {min(100, i // 5):3d}% ]\x1b[0m"
            )
    pytest_lines.append("\x1b[31m=================== 2 failed, 495 passed in 8.42s ===================\x1b[0m")
    pytest_raw = ("\n".join(pytest_lines[:500]) + "\n").encode("utf-8")

    # 2. bundler_build_ansi (noisy)
    bundler_lines = [
        "\x1b[36mvite v5.4.0 building for production...\x1b[0m",
        "transforming modules...",
    ]
    for i in range(1, 999):
        if i == 420:
            bundler_lines.append(
                "\x1b[31msrc/auth/session.ts(42,11): error TS2322: Type 'string | undefined' is not assignable to type 'string'.\x1b[0m"
            )
        elif i == 715:
            bundler_lines.append(
                "\x1b[31msrc/api/client.ts(88,5): error TS2345: Argument of type 'number' is not assignable to parameter of type 'RequestInit'.\x1b[0m"
            )
        elif i % 3 == 0:
            bundler_lines.append(
                f"\x1b[33mWARNING in ./src/components/Widget{i}.tsx: unused export 'legacyHelper'\x1b[0m"
            )
        else:
            bundler_lines.append(
                f"compiling 10% [|]\rcompiling 55% [/]\rcompiling 100% -> dist/chunk-{i:04d}.js (14.2 kB)"
            )
    bundler_lines.append("\x1b[31mBuild failed with 2 TypeScript errors.\x1b[0m")
    bundler_raw = ("\n".join(bundler_lines[:1000]) + "\n").encode("utf-8")

    # 3. progress_spam_dups (noisy)
    spam_lines = ["Starting deployment rollout check..."]
    for _ in range(598):
        spam_lines.append("Waiting for deployment pods to become ready (2/3 ready)...")
    spam_lines.append("Deployment rollout completed successfully (3/3 ready).")
    spam_raw = ("\n".join(spam_lines) + "\n").encode("utf-8")

    # 4. minified_json_40kb (structured -> passthrough)
    items = [
        {
            "id": f"rec_{i:04d}",
            "service": f"svc-worker-{i % 12}",
            "region": "us-east-1",
            "latency_ms": 12 + (i % 75),
            "status": "healthy",
            "tags": ["prod", "v2", f"shard-{i % 8}"],
        }
        for i in range(340)
    ]
    json_raw = (json.dumps({"ok": True, "count": len(items), "items": items}, separators=(",", ":")) + "\n").encode("utf-8")

    # 5. git_diff_large (diff -> passthrough)
    diff_lines = []
    for fidx in range(1, 21):
        diff_lines.extend(
            [
                f"diff --git a/src/pkg_{fidx:02d}/handler.py b/src/pkg_{fidx:02d}/handler.py",
                "index 11a2b3c..99d8e7f 100644",
                f"--- a/src/pkg_{fidx:02d}/handler.py",
                f"+++ b/src/pkg_{fidx:02d}/handler.py",
                "@@ -10,16 +10,18 @@ class RequestHandler:",
            ]
        )
        for j in range(1, 36):
            if j % 5 == 0:
                diff_lines.append(f"-    old_val_{j} = compute_legacy(ctx, {j})")
                diff_lines.append(f"+    new_val_{j} = compute_fast(ctx, {j}, cache=True)")
            else:
                diff_lines.append(f"     step_{j} = pipeline.run_stage({j}, payload)")
    diff_raw = ("\n".join(diff_lines[:800]) + "\n").encode("utf-8")

    # 6. plain_inspection_20kb (unknown -> passthrough)
    words_a = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa", "quebec", "romeo", "sierra", "tango"]
    words_b = ["storage", "network", "gateway", "cache", "scheduler", "queue", "replica", "router", "proxy", "worker", "daemon", "watcher", "indexer", "scanner", "broker", "mirror"]
    insp_lines = ["# Host Diagnostic Inspection Report"]
    idx = 0
    while len("\n".join(insp_lines).encode("utf-8")) < 21000:
        wa = words_a[idx % len(words_a)]
        wb = words_b[(idx // len(words_a)) % len(words_b)]
        wc = words_a[(idx * 7 + 3) % len(words_a)]
        insp_lines.append(
            f"Section {wa}_{wb}_{wc}: service {wb}-{wa} listening on port {8000 + idx}, "
            f"config profile {wc}_{wb} verified clean with uptime {idx + 11}h."
        )
        idx += 1
    insp_raw = ("\n".join(insp_lines) + "\n").encode("utf-8")

    # 7. small_passthrough (<=9KB, exit 42)
    small_raw = (
        "Checking database schema version...\n"
        "Current migration: 20261201_init\n"
        "Mismatch detected, exiting with code 42.\n"
    ).encode("utf-8")

    return [
        {
            "name": "pytest_buried_failure",
            "raw": pytest_raw,
            "exit_code": 1,
            "expected_class": "noisy",
            "expected_markers": [
                "expected status 200, got 503 for /v1/checkout",
                "inventory lock mismatch expected=42 actual=41",
            ],
            "expect_compacted": True,
        },
        {
            "name": "bundler_build_ansi",
            "raw": bundler_raw,
            "exit_code": 1,
            "expected_class": "noisy",
            "expected_markers": ["TS2322", "TS2345"],
            "expect_compacted": True,
        },
        {
            "name": "progress_spam_dups",
            "raw": spam_raw,
            "exit_code": 0,
            "expected_class": "noisy",
            "expected_markers": ["Deployment rollout completed successfully"],
            "expect_compacted": True,
        },
        {
            "name": "minified_json_40kb",
            "raw": json_raw,
            "exit_code": 0,
            "expected_class": "structured",
            "expected_markers": [],
            "expect_compacted": False,
        },
        {
            "name": "git_diff_large",
            "raw": diff_raw,
            "exit_code": 0,
            "expected_class": "diff",
            "expected_markers": [],
            "expect_compacted": False,
        },
        {
            "name": "plain_inspection_20kb",
            "raw": insp_raw,
            "exit_code": 0,
            "expected_class": "unknown",
            "expected_markers": [],
            "expect_compacted": False,
        },
        {
            "name": "small_passthrough",
            "raw": small_raw,
            "exit_code": 42,
            "expected_class": "small",
            "expected_markers": ["Mismatch detected, exiting with code 42."],
            "expect_compacted": False,
        },
    ]


def run_compaction_suite(
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    enabled_classes: str = "noisy",
) -> List[Dict[str, Any]]:
    workloads = build_synthetic_workloads()
    results: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="agy-speed-microbench-") as tmpdir:
        for idx, wl in enumerate(workloads):
            cache_dir = os.path.join(tmpdir, f"cache_{idx}")
            env = os.environ.copy()
            env["AGY_SPEED_LAB_CACHE_DIR"] = cache_dir

            payload_path = os.path.join(tmpdir, f"payload_{idx}.bin")
            with open(payload_path, "wb") as fh:
                fh.write(wl["raw"])

            cmd = f"cat '{payload_path}'; exit {wl['exit_code']}"

            t0 = time.perf_counter()
            proc = subprocess.run(
                [
                    sys.executable,
                    WRAPPER_SCRIPT,
                    "--max-bytes",
                    str(max_bytes),
                    "--max-lines",
                    str(max_lines),
                    "--live-notice-sec",
                    "12",
                    "--spill-ttl-hours",
                    "24",
                    "--enabled-classes",
                    enabled_classes,
                    "--",
                    cmd,
                ],
                capture_output=True,
                env=env,
                timeout=15,
            )
            wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)

            out_bytes = proc.stdout
            out_text = out_bytes.decode("utf-8", errors="replace")
            raw_len = len(wl["raw"])
            out_len = len(out_bytes)
            native_base = min(raw_len, NATIVE_TRUNCATION_KEEP_BYTES)
            raw_saved = max(0, raw_len - out_len)
            inc_saved = max(0, native_base - out_len) if wl["expect_compacted"] else 0

            detected_cls = (
                "small"
                if raw_len <= max_bytes
                else classify_output(wl["raw"][:32768].decode("utf-8", errors="replace"))
            )
            class_match = detected_cls == wl["expected_class"]

            markers = wl["expected_markers"]
            if markers:
                found = sum(1 for m in markers if m in out_text)
                error_recall_pct = round(found / len(markers) * 100.0, 1)
            else:
                error_recall_pct = 100.0

            exit_fidelity = proc.returncode == wl["exit_code"]
            spill_dir = os.path.join(cache_dir, "spills")
            spill_count = len(os.listdir(spill_dir)) if os.path.isdir(spill_dir) else 0

            if wl["expect_compacted"]:
                within_cap = out_len <= max_bytes and out_len < HOST_TRUNCATION_TRIGGER_BYTES
                passthrough_exact = None
                no_unwanted_spill = True
            else:
                within_cap = True
                passthrough_exact = out_bytes == wl["raw"]
                no_unwanted_spill = spill_count == 0

            results.append(
                {
                    "name": wl["name"],
                    "expected_class": wl["expected_class"],
                    "detected_class": detected_cls,
                    "class_match": class_match,
                    "expect_compacted": wl["expect_compacted"],
                    "raw_bytes": raw_len,
                    "native_kept_bytes": native_base,
                    "compacted_bytes": out_len,
                    "saved_bytes": raw_saved,
                    "inc_saved_bytes": inc_saved,
                    "savings_pct": round((raw_saved / raw_len * 100.0) if raw_len else 0.0, 1),
                    "inc_savings_pct": round((inc_saved / native_base * 100.0) if native_base else 0.0, 1),
                    "error_recall_pct": error_recall_pct,
                    "exit_code_expected": wl["exit_code"],
                    "exit_code_actual": proc.returncode,
                    "exit_fidelity": exit_fidelity,
                    "within_cap": within_cap,
                    "passthrough_exact": passthrough_exact,
                    "no_unwanted_spill": no_unwanted_spill,
                    "overhead_ms": wall_ms,
                }
            )
    return results


def run_all(hook_runs: int = 40) -> Dict[str, Any]:
    hook = bench_hook_overhead(runs=hook_runs)
    workloads = run_compaction_suite()

    comp_wls = [w for w in workloads if w["expect_compacted"]]
    total_raw = sum(w["raw_bytes"] for w in comp_wls)
    total_native = sum(w["native_kept_bytes"] for w in comp_wls)
    total_out = sum(w["compacted_bytes"] for w in comp_wls)
    total_raw_saved = max(0, total_raw - total_out)
    total_inc_saved = sum(w["inc_saved_bytes"] for w in comp_wls)

    all_class_ok = all(w["class_match"] for w in workloads)
    all_error_recall = all(w["error_recall_pct"] == 100.0 for w in workloads)
    all_exit_ok = all(w["exit_fidelity"] for w in workloads)
    all_cap_ok = all(w["within_cap"] for w in workloads)
    all_passthrough_ok = all(
        w["passthrough_exact"] is True and w["no_unwanted_spill"]
        for w in workloads
        if not w["expect_compacted"]
    )

    return {
        "hook_overhead": hook,
        "workloads": workloads,
        "summary": {
            "max_bytes": DEFAULT_MAX_BYTES,
            "max_lines": DEFAULT_MAX_LINES,
            "compacted_workloads_raw_bytes": total_raw,
            "compacted_workloads_native_kept_bytes": total_native,
            "compacted_workloads_out_bytes": total_out,
            "compacted_workloads_saved_bytes": total_raw_saved,
            "compacted_workloads_inc_saved_bytes": total_inc_saved,
            "compacted_workloads_savings_pct": round((total_raw_saved / total_raw * 100.0) if total_raw else 0.0, 1),
            "compacted_workloads_inc_savings_pct": round((total_inc_saved / total_native * 100.0) if total_native else 0.0, 1),
            "classifier_accuracy_100": all_class_ok,
            "error_recall_100": all_error_recall,
            "exit_code_fidelity_100": all_exit_ok,
            "byte_cap_fidelity_100": all_cap_ok,
            "passthrough_exact_100": all_passthrough_ok,
            "all_passed": all_class_ok and all_error_recall and all_exit_ok and all_cap_ok and all_passthrough_ok,
        },
    }


def render_markdown(report: Dict[str, Any]) -> str:
    lines = ["## Layer 1: Deterministic Microbenchmark (v0.2, Zero API Cost)", ""]
    lines.append("### 1.1 PreToolUse Hook Overhead")
    lines.append("")
    lines.append("| Hook Path | Runs | Valid | p50 (ms) | p95 (ms) | Mean (ms) |")
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: |")
    for label, stats in report["hook_overhead"].items():
        lines.append(
            f"| `{label}` | {stats['runs']} | {stats['valid']}/{stats['runs']} | "
            f"{stats['p50_ms']:.2f} | {stats['p95_ms']:.2f} | {stats['mean_ms']:.2f} |"
        )

    lines.extend(["", "### 1.2 Class-Aware Compaction Suite (9KB Cap, `enabled_classes=noisy`)", ""])
    lines.append(
        "| Workload | Class | Raw Bytes | Output Bytes | Action | Error Recall | Exit Code | Overhead (ms) |"
    )
    lines.append("| :--- | :---: | ---: | ---: | :---: | ---: | :---: | ---: |")
    for w in report["workloads"]:
        action = "compacted (<=9KB)" if w["expect_compacted"] else ("exact passthrough" if w["passthrough_exact"] else "FAIL")
        rc_str = f"{w['exit_code_actual']} (OK)" if w["exit_fidelity"] else f"{w['exit_code_actual']}!={w['exit_code_expected']}"
        lines.append(
            f"| `{w['name']}` | `{w['detected_class']}` | {w['raw_bytes']:,} | {w['compacted_bytes']:,} | "
            f"{action} | {w['error_recall_pct']:.0f}% | {rc_str} | {w['overhead_ms']:.1f} |"
        )

    s = report["summary"]
    lines.extend(
        [
            "",
            f"- **Noisy workloads (3 compacted)**: raw `{s['compacted_workloads_raw_bytes']:,} B` → `{s['compacted_workloads_out_bytes']:,} B` "
            f"(raw `-{s['compacted_workloads_savings_pct']:.1f}%`; vs native `min(raw, {NATIVE_TRUNCATION_KEEP_BYTES}B)` baseline `{s['compacted_workloads_native_kept_bytes']:,} B`: `-{s['compacted_workloads_inc_savings_pct']:.1f}%`).",
            f"- **Fidelity checks**: Classifier `{'100%' if s['classifier_accuracy_100'] else 'FAIL'}` | "
            f"Error Recall `{'100%' if s['error_recall_100'] else 'FAIL'}` | "
            f"Exit Code `{'100%' if s['exit_code_fidelity_100'] else 'FAIL'}` | "
            f"Exact Passthrough + Zero Unwanted Spill `{'100%' if s['passthrough_exact_100'] else 'FAIL'}` | "
            f"Hard <=9KB Cap (No Host Double-Truncation) `{'100%' if s['byte_cap_fidelity_100'] else 'FAIL'}`.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="AGY Speed Lab Layer 1 deterministic microbenchmark")
    ap.add_argument("--hook-runs", type=int, default=40)
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--save", default="")
    args = ap.parse_args()

    report = run_all(hook_runs=args.hook_runs)
    out = json.dumps(report, indent=2) + "\n" if args.as_json else render_markdown(report)

    if args.save:
        os.makedirs(os.path.dirname(os.path.abspath(args.save)), exist_ok=True)
        with open(args.save, "w", encoding="utf-8") as fh:
            fh.write(out)
    sys.stdout.write(out)
    return 0 if report["summary"]["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
