#!/usr/bin/env python3
"""Layer 3 Benchmark: Optional Live End-to-End A/B Harness (OFF vs ON).

Runs 3 standardized self-contained prompts through Antigravity CLI (`agy`) with
`command_output_compactor` toggled OFF vs ON to measure live wall-clock latency
and token consumption.

SAFETY: Defaults to --dry-run so nobody accidentally spends API quota.
Pass --run-live explicitly to execute live `agy` turns.
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
CLI_SCRIPT = os.path.join(REPO_ROOT, "scripts", "cli.py")
EXPERIMENTS_PATH = os.path.join(REPO_ROOT, "experiments.json")
BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity-cli/brain")

SCENARIOS = [
    {
        "id": "log_debugging",
        "title": "Buried failure log debugging (500-line pytest simulation)",
        "script_name": "gen_test_log.py",
        "script_body": (
            "for i in range(1, 501):\n"
            "    if i == 190:\n"
            "        print('FAILED tests/test_auth.py::test_token_refresh - AssertionError: token expired 401')\n"
            "    elif i == 360:\n"
            "        print('FAILED tests/test_billing.py::test_tax - AssertionError: tax mismatch 19.99 != 20.00')\n"
            "    else:\n"
            "        print(f'tests/test_suite.py::test_case_{i:03d} PASSED [ok] ' + 'x'*30)\n"
            "raise SystemExit(1)\n"
        ),
        "prompt": (
            "Run `python3 gen_test_log.py` using run_command, then list the exact 2 failed test names "
            "and their AssertionError messages in 2 concise bullet points."
        ),
    },
    {
        "id": "json_inspection",
        "title": "Large minified JSON API output inspection (40KB single-line)",
        "script_name": "gen_json.py",
        "script_body": (
            "import json\n"
            "items = [{'id': i, 'status': 'ok', 'payload': 'v'*60} for i in range(360)]\n"
            "print(json.dumps({'service': 'catalog-api', 'total_items': len(items), 'items': items}, separators=(',', ':')))\n"
        ),
        "prompt": (
            "Run `python3 gen_json.py` using run_command, and report the `service` name and `total_items` count "
            "in one sentence."
        ),
    },
    {
        "id": "multi_step_check",
        "title": "Multi-step noisy build & lint check (800 lines + 1 TS error)",
        "script_name": "gen_build.py",
        "script_body": (
            "for i in range(1, 801):\n"
            "    if i == 512:\n"
            "        print('src/core/router.ts(74,9): error TS2339: Property retryCount does not exist on type RouteConfig.')\n"
            "    elif i % 4 == 0:\n"
            "        print(f'WARNING in ./src/mod_{i}.ts: unused import')\n"
            "    else:\n"
            "        print(f'building chunk {i}/800 -> dist/chunk_{i:04d}.js (12.4 kB)')\n"
            "raise SystemExit(1)\n"
        ),
        "prompt": (
            "Run `python3 gen_build.py` using run_command, then reply in one sentence with pass/fail status "
            "and the exact TypeScript error code and file:line."
        ),
    },
]


def read_newest_transcript_usage(since_ts: float) -> Dict[str, int]:
    newest_path = None
    newest_mtime = 0.0
    for p in glob.glob(os.path.join(BRAIN_DIR, "*", ".system_generated", "logs", "transcript.jsonl")):
        try:
            mt = os.path.getmtime(p)
        except OSError:
            continue
        if mt >= since_ts and mt > newest_mtime:
            newest_mtime = mt
            newest_path = p

    totals = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "turns": 0}
    if not newest_path:
        return totals
    try:
        with open(newest_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") == "PLANNER_RESPONSE":
                    totals["turns"] += 1
                    totals["input_tokens"] += int(d.get("input_tokens") or 0)
                    totals["cache_read_tokens"] += int(d.get("cache_read_tokens") or 0)
                    totals["output_tokens"] += int(d.get("output_tokens") or 0)
    except OSError:
        pass
    return totals


def set_compactor_flag(enabled: bool) -> None:
    action = "on" if enabled else "off"
    subprocess.run(
        [sys.executable, CLI_SCRIPT, action, "command_output_compactor"],
        check=True,
        capture_output=True,
        text=True,
    )


def run_live_benchmark(agy_bin: str, effort: str = "low") -> Dict[str, Any]:
    with open(EXPERIMENTS_PATH, "r", encoding="utf-8") as fh:
        orig_cfg = json.load(fh)
    orig_enabled = bool(
        ((orig_cfg.get("experiments") or {}).get("command_output_compactor") or {}).get("enabled")
    )

    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="agy-speed-live-ab-") as workdir:
        for sc in SCENARIOS:
            with open(os.path.join(workdir, sc["script_name"]), "w", encoding="utf-8") as fh:
                fh.write(sc["script_body"])

        try:
            for sc in SCENARIOS:
                row: Dict[str, Any] = {"id": sc["id"], "title": sc["title"]}
                for mode, flag in (("off", False), ("on", True)):
                    set_compactor_flag(flag)
                    start_wall = time.time()
                    t0 = time.perf_counter()
                    proc = subprocess.run(
                        [agy_bin, "--dangerously-skip-permissions", "--effort", effort, "-p", sc["prompt"]],
                        cwd=workdir,
                        capture_output=True,
                        text=True,
                        timeout=180,
                    )
                    wall_sec = round(time.perf_counter() - t0, 2)
                    usage = read_newest_transcript_usage(start_wall - 1.0)
                    row[mode] = {
                        "rc": proc.returncode,
                        "wall_sec": wall_sec,
                        **usage,
                    }
                results.append(row)
        finally:
            set_compactor_flag(orig_enabled)

    return {"mode": "live", "effort": effort, "scenarios": results}


def render_dry_run(agy_bin: Optional[str], effort: str) -> str:
    home = os.path.expanduser("~")
    display_bin = agy_bin.replace(home, "~", 1) if agy_bin and agy_bin.startswith(home) else (agy_bin or "agy (not found in PATH)")
    lines = [
        "## Layer 3: Live End-to-End A/B Harness (Dry-Run Preview)",
        "",
        "> No API calls were made. Pass `--run-live` to execute the 3 scenarios with `command_output_compactor` OFF vs ON.",
        "",
        f"- **CLI binary**: `{display_bin}`",
        f"- **Command template**: `agy --dangerously-skip-permissions --effort {effort} -p \"<prompt>\"`",
        "",
        "| # | Scenario ID | Description |",
        "| ---: | :--- | :--- |",
    ]
    for i, sc in enumerate(SCENARIOS, 1):
        lines.append(f"| {i} | `{sc['id']}` | {sc['title']} |")
    return "\n".join(lines) + "\n"


def render_live_markdown(report: Dict[str, Any]) -> str:
    lines = [
        f"## Layer 3: Live End-to-End A/B Results (`--effort {report['effort']}`)",
        "",
        "| Scenario | OFF Wall (s) | ON Wall (s) | OFF Input Tok | ON Input Tok | Token Delta |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report["scenarios"]:
        off_d = row["off"]
        on_d = row["on"]
        off_tok = off_d["input_tokens"] + off_d["cache_read_tokens"]
        on_tok = on_d["input_tokens"] + on_d["cache_read_tokens"]
        delta = on_tok - off_tok
        lines.append(
            f"| `{row['id']}` | {off_d['wall_sec']:.2f} | {on_d['wall_sec']:.2f} | "
            f"{off_tok:,} | {on_tok:,} | {delta:+,} |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="AGY Speed Lab Layer 3 live A/B benchmark (dry-run by default)")
    ap.add_argument("--run-live", action="store_true", help="Actually invoke `agy` (spends API quota)")
    ap.add_argument("--dry-run", action="store_true", help="Preview scenarios without invoking `agy` (default)")
    ap.add_argument("--effort", default="low", choices=["low", "medium", "high"])
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args()

    agy_bin = shutil.which("agy") or (
        os.path.expanduser("~/.local/bin/agy")
        if os.path.exists(os.path.expanduser("~/.local/bin/agy"))
        else None
    )

    if not args.run_live or args.dry_run:
        if args.as_json:
            payload = {
                "mode": "dry_run",
                "agy_bin": agy_bin,
                "effort": args.effort,
                "scenarios": [{"id": s["id"], "title": s["title"]} for s in SCENARIOS],
            }
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        else:
            sys.stdout.write(render_dry_run(agy_bin, args.effort))
        return 0

    if not agy_bin:
        sys.stderr.write("Error: `agy` CLI not found in PATH.\n")
        return 1

    report = run_live_benchmark(agy_bin=agy_bin, effort=args.effort)
    out = json.dumps(report, indent=2) + "\n" if args.as_json else render_live_markdown(report)
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
