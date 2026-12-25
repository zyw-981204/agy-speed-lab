#!/usr/bin/env python3
"""Layer 2 Benchmark: Privacy-preserving local Antigravity transcript replay (v0.2).

Reads local Antigravity CLI and Orca session transcripts (`brain/*/.system_generated/logs/`)
and outputs AGGREGATE numeric tables only. NEVER prints prompts, command text,
file paths, workspace names, usernames, or session IDs.

Produces up to 5 empirical tables:
1. Prompt Cache TTL Decay Curve (read-only guide for when to run manual `/compact`)
2. Context Size vs Latency & TPS Cliff (<150k, 150k-300k, >=300k)
3. Retroactive Command Output Compaction Replay (class-aware, honest incremental
   savings against `min(raw_bytes, 9830)` alongside raw byte volume)
4. Dual Re-read Audit & North Star Comparison: `spills/cmd-*` (compactor group)
   vs `.system_generated/steps/*/output.txt` (Antigravity native truncation group),
   measuring extra re-read turns per 100 oversized outputs.
5. Optional Before/After Cutover Comparison (--since ISO)
"""
import argparse
import glob
import json
import os
import re
import statistics
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from cmd_compact_wrap import (  # noqa: E402
    DEFAULT_ENABLED_CLASSES,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    NATIVE_TRUNCATION_KEEP_BYTES,
    SAMPLE_CAP_BYTES,
    classify_output,
    compact_bytes,
    exceeds_limits,
    parse_enabled_classes,
    should_compact_class,
)

DEFAULT_BRAIN_DIR = os.path.expanduser("~/.gemini/antigravity-cli/brain")
ORCA_BRAIN_GLOBS = (
    os.path.expanduser("~/Library/Application Support/orca/agy-sessions/*/brain"),
    os.path.expanduser("~/.config/orca/agy-sessions/*/brain"),
)

GAP_BUCKETS = [
    ("0-2m", 0.0, 2.0),
    ("2-10m", 2.0, 10.0),
    ("10-25m", 10.0, 25.0),
    ("25-45m", 25.0, 45.0),
    ("45-60m", 45.0, 60.0),
    ("60-90m", 60.0, 90.0),
    ("90-180m", 90.0, 180.0),
    (">180m", 180.0, float("inf")),
]

CTX_BUCKETS = [
    ("<150k", 0, 150_000),
    ("150k-300k", 150_000, 300_000),
    (">=300k", 300_000, 10**12),
]

# MULTILINE so slow commands with a leading live-notice line still match!
ALREADY_COMPACTED_RE = re.compile(r"^\[[a-z0-9_-]+\s+compacted:\s+\d+\s+lines\s*/", re.I | re.M)
EXIT_CODE_RE = re.compile(r"Command exited with code (-?\d+)\.")
SPILL_NAME_RE = re.compile(r"spills/(cmd-[0-9A-Za-z._-]+\.log)")
NATIVE_TRUNC_HEAD_RE = re.compile(r"The tool's output was truncated due to being too long", re.I)
NATIVE_OUTPUT_PATH_RE = re.compile(r"(?:([0-9A-Za-z._-]+)/)?\.system_generated/steps/(\d+)/output\.txt")


def discover_brain_dirs(
    brain_dir: Optional[str] = None,
    include_orca: bool = True,
    brain_dirs: Optional[List[str]] = None,
) -> List[str]:
    """Return deduplicated brain directories to scan."""
    raw_dirs: List[str] = []
    if brain_dirs is not None:
        raw_dirs.extend(brain_dirs)
    elif brain_dir is not None:
        raw_dirs.append(brain_dir)
    else:
        raw_dirs.append(DEFAULT_BRAIN_DIR)
        if include_orca:
            for pattern in ORCA_BRAIN_GLOBS:
                raw_dirs.extend(sorted(glob.glob(os.path.expanduser(pattern))))

    seen = set()
    resolved: List[str] = []
    for d in raw_dirs:
        if not d:
            continue
        expanded = os.path.expanduser(d)
        if not os.path.isdir(expanded):
            continue
        rp = os.path.realpath(expanded)
        if rp not in seen:
            seen.add(rp)
            resolved.append(expanded)
    return resolved


def parse_ms(iso: Optional[str]) -> Optional[int]:
    if not iso or not isinstance(iso, str):
        return None
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[idx]


def extract_command_output(content: str) -> Optional[str]:
    marker = "Command output:\n"
    idx = content.find(marker)
    if idx == -1:
        return None
    return content[idx + len(marker):]


def load_jsonl_steps(path: str, min_ts_ms: Optional[int]) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if min_ts_ms is not None:
                    ts = parse_ms(d.get("created_at"))
                    if ts is not None and ts < min_ts_ms:
                        continue
                steps.append(d)
    except OSError:
        return []
    return steps


def analyze_history(
    brain_dir: Optional[str] = None,
    days: int = 14,
    since_iso: Optional[str] = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    include_orca: bool = True,
    brain_dirs: Optional[List[str]] = None,
    enabled_classes: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    min_ts_ms = now_ms - days * 86400 * 1000 if days > 0 else None
    since_ms = parse_ms(since_iso) if since_iso else None
    eff_classes = (
        frozenset(enabled_classes)
        if enabled_classes is not None
        else frozenset(DEFAULT_ENABLED_CLASSES)
    )

    gap_samples: Dict[str, List[float]] = {name: [] for name, _, _ in GAP_BUCKETS}
    ctx_latencies: Dict[str, List[float]] = {name: [] for name, _, _ in CTX_BUCKETS}
    ctx_tps: Dict[str, List[float]] = {name: [] for name, _, _ in CTX_BUCKETS}

    # Replay command output stats
    cmd_passthrough_cnt = 0
    cmd_passthrough_raw = 0
    cmd_passthrough_native = 0
    cmd_class_passthrough_cnt = 0
    cmd_class_passthrough_raw = 0
    cmd_class_passthrough_native = 0
    class_passthrough_breakdown: Dict[str, int] = {"diff": 0, "structured": 0, "unknown": 0, "noisy": 0}
    cmd_compacted_cnt = 0
    cmd_compacted_raw = 0
    cmd_compacted_native = 0
    cmd_compacted_out = 0
    cmd_compacted_inc_saved = 0
    cmd_already_compacted = 0
    cmd_native_truncated = 0
    cmd_double_truncated = 0

    # Dual Re-read Audit (ephemeral in-memory IDs; only aggregate counts ever emitted)
    compacted_spill_ids: Set[str] = set()
    all_reread_spill_ids: Set[str] = set()
    turn_spill_refs: List[Set[str]] = []

    native_output_ids: Set[Tuple[str, str]] = set()
    all_reread_native_ids: Set[Tuple[str, str]] = set()
    turn_native_refs: List[Set[Tuple[str, str]]] = []

    # Optional before/after cutover buckets
    cutover: Dict[str, Dict[str, List[float]]] = {
        "before": {"lat": [], "tps": [], "ctx": [], "cache_hit": [], "cmd_bytes": []},
        "after": {"lat": [], "tps": [], "ctx": [], "cache_hit": [], "cmd_bytes": []},
    }

    sessions_scanned = 0
    turns_scanned = 0

    scan_dirs = discover_brain_dirs(
        brain_dir=brain_dir,
        include_orca=include_orca,
        brain_dirs=brain_dirs,
    )
    tr_files: List[str] = []
    seen_tr_real = set()
    for bdir in scan_dirs:
        for tr_path in sorted(glob.glob(os.path.join(bdir, "*", ".system_generated", "logs", "transcript.jsonl"))):
            rp = os.path.realpath(tr_path)
            if rp not in seen_tr_real:
                seen_tr_real.add(rp)
                tr_files.append(tr_path)

    for sess_idx, tr_path in enumerate(tr_files):
        try:
            if min_ts_ms is not None and (os.path.getmtime(tr_path) * 1000.0) < min_ts_ms:
                continue
        except OSError:
            continue

        steps = load_jsonl_steps(tr_path, min_ts_ms)
        if not steps:
            continue
        sessions_scanned += 1
        sess_fallback_key = f"s{sess_idx}"

        # 1 & 2: Cache TTL Decay + Context vs Latency/TPS
        planner_indices = [i for i, s in enumerate(steps) if s.get("type") == "PLANNER_RESPONSE"]
        turns_scanned += len(planner_indices)

        prev_planner_ts: Optional[int] = None
        prev_planner_ctx = 0
        last_planner_step_idx = -1

        for k, pi in enumerate(planner_indices):
            s = steps[pi]
            ts = parse_ms(s.get("created_at"))
            inp = int(s.get("input_tokens") or 0)
            cache_r = int(s.get("cache_read_tokens") or 0)
            out_tok = int(s.get("output_tokens") or 0)
            ctx = inp + cache_r
            hit_pct = (cache_r / ctx * 100.0) if ctx > 0 else 0.0

            had_cp = False
            if last_planner_step_idx >= 0:
                for mid_i in range(last_planner_step_idx + 1, pi):
                    if steps[mid_i].get("type") == "CHECKPOINT":
                        had_cp = True
                        break

            if (
                not had_cp
                and prev_planner_ts is not None
                and ts is not None
                and prev_planner_ctx >= 10_000
                and ctx > 0
            ):
                gap_min = (ts - prev_planner_ts) / 60000.0
                if 0.0 <= gap_min <= 7 * 24 * 60:
                    for bname, lo, hi in GAP_BUCKETS:
                        if lo <= gap_min < hi:
                            gap_samples[bname].append(hit_pct)
                            break

            if ts is not None:
                prev_planner_ts = ts
                prev_planner_ctx = ctx
                last_planner_step_idx = pi

            nxt = planner_indices[k + 1] if k + 1 < len(planner_indices) else len(steps)
            calls = s.get("tool_calls") or []
            gen_ts = []
            for j in range(pi + 1, nxt):
                st = steps[j].get("type")
                if st == "USER_INPUT":
                    break
                if st == "GENERIC":
                    gt = parse_ms(steps[j].get("created_at"))
                    if gt is not None:
                        gen_ts.append(gt)

            llm_sec: Optional[float] = None
            tps_val: Optional[float] = None
            if calls and gen_ts and ts is not None:
                dt = (min(gen_ts) - ts) / 1000.0
                if 0.2 <= dt <= 600.0:
                    llm_sec = dt
                    if out_tok > 0 and dt >= 0.5:
                        tps_val = out_tok / dt
                    for bname, lo, hi in CTX_BUCKETS:
                        if lo <= ctx < hi:
                            ctx_latencies[bname].append(dt)
                            if tps_val is not None:
                                ctx_tps[bname].append(tps_val)
                            break

            if since_ms is not None and ts is not None and ctx > 0:
                bucket = "after" if ts >= since_ms else "before"
                cutover[bucket]["ctx"].append(float(ctx))
                cutover[bucket]["cache_hit"].append(hit_pct)
                if llm_sec is not None:
                    cutover[bucket]["lat"].append(llm_sec)
                if tps_val is not None:
                    cutover[bucket]["tps"].append(tps_val)

        # 3 & 4: Retroactive Command Output Compaction Replay + Dual Re-read Audit
        full_path = os.path.join(os.path.dirname(tr_path), "transcript_full.jsonl")
        replay_steps = load_jsonl_steps(full_path, min_ts_ms) if os.path.exists(full_path) else steps

        for st in replay_steps:
            st_type = st.get("type")
            if st_type == "PLANNER_RESPONSE":
                tcs = st.get("tool_calls") or []
                t_spills: Set[str] = set()
                t_natives: Set[Tuple[str, str]] = set()
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    tc_args = tc.get("args")
                    if tc_args is None:
                        continue
                    args_str = tc_args if isinstance(tc_args, str) else json.dumps(tc_args, ensure_ascii=False)
                    if "spills/cmd-" in args_str:
                        t_spills.update(SPILL_NAME_RE.findall(args_str))
                    if ".system_generated/steps/" in args_str and "output.txt" in args_str:
                        for conv_k, step_n in NATIVE_OUTPUT_PATH_RE.findall(args_str):
                            t_natives.add((conv_k or sess_fallback_key, step_n))
                if t_spills:
                    turn_spill_refs.append(t_spills)
                    all_reread_spill_ids.update(t_spills)
                if t_natives:
                    turn_native_refs.append(t_natives)
                    all_reread_native_ids.update(t_natives)
                continue

            if st_type != "GENERIC":
                continue
            content = st.get("content")
            if not isinstance(content, str):
                continue
            raw_output = extract_command_output(content)
            if raw_output is None:
                continue
            if "exit_code" in st:
                rc = int(st.get("exit_code") or 0)
            else:
                m_rc = EXIT_CODE_RE.search(content[:800])
                if not m_rc:
                    continue
                rc = int(m_rc.group(1))

            raw_bytes = raw_output.encode("utf-8", errors="replace")
            raw_len = len(raw_bytes)

            # Record actual injected command output bytes for ALL run_command steps
            # (including already-compacted outputs) so cutover before/after is unbiased.
            if since_ms is not None:
                st_ts = parse_ms(st.get("created_at"))
                if st_ts is not None:
                    b = "after" if st_ts >= since_ms else "before"
                    cutover[b]["cmd_bytes"].append(float(raw_len))

            head_slice = raw_output[:1024]
            is_compacted = bool(ALREADY_COMPACTED_RE.search(head_slice))
            is_native_trunc = bool(NATIVE_TRUNC_HEAD_RE.search(content[:600]))
            m_native = NATIVE_OUTPUT_PATH_RE.search(content[:900]) if is_native_trunc else None

            if is_compacted:
                cmd_already_compacted += 1
                m_spill = SPILL_NAME_RE.search(head_slice)
                if m_spill:
                    compacted_spill_ids.add(m_spill.group(1))
                if is_native_trunc:
                    cmd_double_truncated += 1
                continue

            if is_native_trunc:
                cmd_native_truncated += 1
                if m_native:
                    native_output_ids.add((m_native.group(1) or sess_fallback_key, m_native.group(2)))
                continue

            raw_lines = raw_bytes.count(b"\n")
            native_base = min(raw_len, NATIVE_TRUNCATION_KEEP_BYTES)
            if not exceeds_limits(raw_len, raw_lines, max_bytes, max_lines):
                cmd_passthrough_cnt += 1
                cmd_passthrough_raw += raw_len
                cmd_passthrough_native += native_base
                continue

            sample_txt = raw_bytes[:SAMPLE_CAP_BYTES].decode("utf-8", errors="replace")
            cls = classify_output(sample_txt)
            if not should_compact_class(cls, eff_classes):
                cmd_class_passthrough_cnt += 1
                cmd_class_passthrough_raw += raw_len
                cmd_class_passthrough_native += native_base
                class_passthrough_breakdown[cls] = class_passthrough_breakdown.get(cls, 0) + 1
                continue

            compacted_text, was_compacted = compact_bytes(
                raw_bytes=raw_bytes,
                rc=rc,
                max_bytes=max_bytes,
                max_lines=max_lines,
                spill_path="<spill>",
            )
            out_len = len(compacted_text.encode("utf-8", errors="ignore"))
            if not was_compacted:
                cmd_passthrough_cnt += 1
                cmd_passthrough_raw += raw_len
                cmd_passthrough_native += native_base
            else:
                cmd_compacted_cnt += 1
                cmd_compacted_raw += raw_len
                cmd_compacted_native += native_base
                cmd_compacted_out += out_len
                cmd_compacted_inc_saved += max(0, native_base - out_len)

    # Format summary tables
    cache_curve = []
    for bname, _, _ in GAP_BUCKETS:
        arr = gap_samples[bname]
        zero_cnt = sum(1 for x in arr if x <= 0.01)
        cache_curve.append(
            {
                "gap_bucket": bname,
                "samples": len(arr),
                "median_hit_pct": round(statistics.median(arr), 1) if arr else 0.0,
                "mean_hit_pct": round(statistics.mean(arr), 1) if arr else 0.0,
                "zero_hit_pct": round(zero_cnt / len(arr) * 100.0, 1) if arr else 0.0,
            }
        )

    ctx_cliff = []
    for bname, _, _ in CTX_BUCKETS:
        lats = ctx_latencies[bname]
        tpss = ctx_tps[bname]
        ctx_cliff.append(
            {
                "ctx_bucket": bname,
                "samples": len(lats),
                "median_llm_sec": round(statistics.median(lats), 2) if lats else 0.0,
                "mean_llm_sec": round(statistics.mean(lats), 2) if lats else 0.0,
                "p90_llm_sec": round(percentile(lats, 0.90), 2) if lats else 0.0,
                "median_tps": round(statistics.median(tpss), 1) if tpss else 0.0,
                "mean_tps": round(statistics.mean(tpss), 1) if tpss else 0.0,
            }
        )

    total_cmd_cnt = cmd_passthrough_cnt + cmd_class_passthrough_cnt + cmd_compacted_cnt
    total_cmd_raw = cmd_passthrough_raw + cmd_class_passthrough_raw + cmd_compacted_raw
    total_cmd_native = cmd_passthrough_native + cmd_class_passthrough_native + cmd_compacted_native
    total_cmd_out = cmd_passthrough_raw + cmd_class_passthrough_native + cmd_compacted_out
    compacted_raw_saved = max(0, cmd_compacted_raw - cmd_compacted_out)
    total_raw_saved = max(0, total_cmd_raw - (cmd_passthrough_raw + cmd_class_passthrough_raw + cmd_compacted_out))

    replay_summary = {
        "passthrough": {
            "count": cmd_passthrough_cnt,
            "raw_bytes": cmd_passthrough_raw,
            "native_kept_bytes": cmd_passthrough_native,
            "out_bytes": cmd_passthrough_raw,
            "saved_bytes": 0,
            "incremental_saved_bytes": 0,
            "savings_pct": 0.0,
            "incremental_savings_pct": 0.0,
            "est_tokens_saved": 0,
        },
        "passthrough_class": {
            "count": cmd_class_passthrough_cnt,
            "raw_bytes": cmd_class_passthrough_raw,
            "native_kept_bytes": cmd_class_passthrough_native,
            "out_bytes": cmd_class_passthrough_native,
            "saved_bytes": 0,
            "incremental_saved_bytes": 0,
            "savings_pct": 0.0,
            "incremental_savings_pct": 0.0,
            "est_tokens_saved": 0,
            "by_class": class_passthrough_breakdown,
        },
        "compacted": {
            "count": cmd_compacted_cnt,
            "raw_bytes": cmd_compacted_raw,
            "native_kept_bytes": cmd_compacted_native,
            "out_bytes": cmd_compacted_out,
            "saved_bytes": compacted_raw_saved,
            "incremental_saved_bytes": cmd_compacted_inc_saved,
            "savings_pct": round((compacted_raw_saved / cmd_compacted_raw * 100.0) if cmd_compacted_raw else 0.0, 1),
            "incremental_savings_pct": round(
                (cmd_compacted_inc_saved / cmd_compacted_native * 100.0) if cmd_compacted_native else 0.0, 1
            ),
            "est_tokens_saved": cmd_compacted_inc_saved // 4,
            "raw_est_tokens_saved": compacted_raw_saved // 4,
        },
        "total": {
            "count": total_cmd_cnt,
            "raw_bytes": total_cmd_raw,
            "native_kept_bytes": total_cmd_native,
            "out_bytes": total_cmd_out,
            "saved_bytes": total_raw_saved,
            "incremental_saved_bytes": cmd_compacted_inc_saved,
            "savings_pct": round((total_raw_saved / total_cmd_raw * 100.0) if total_cmd_raw else 0.0, 1),
            "incremental_savings_pct": round(
                (cmd_compacted_inc_saved / total_cmd_native * 100.0) if total_cmd_native else 0.0, 1
            ),
            "est_tokens_saved": cmd_compacted_inc_saved // 4,
        },
        "already_compacted_skipped": cmd_already_compacted,
        "native_truncated_observed": cmd_native_truncated,
    }

    cutover_summary = None
    if since_iso is not None and since_ms is not None:
        cutover_summary = {"since": since_iso}
        for label in ("before", "after"):
            c = cutover[label]
            cutover_summary[label] = {
                "turns": len(c["ctx"]),
                "mean_ctx_k": round(statistics.mean(c["ctx"]) / 1000.0, 1) if c["ctx"] else 0.0,
                "median_cache_hit_pct": round(statistics.median(c["cache_hit"]), 1) if c["cache_hit"] else 0.0,
                "median_llm_sec": round(statistics.median(c["lat"]), 2) if c["lat"] else 0.0,
                "mean_llm_sec": round(statistics.mean(c["lat"]), 2) if c["lat"] else 0.0,
                "p90_llm_sec": round(percentile(c["lat"], 0.90), 2) if c["lat"] else 0.0,
                "median_tps": round(statistics.median(c["tps"]), 1) if c["tps"] else 0.0,
                "cmd_samples": len(c["cmd_bytes"]),
                "mean_cmd_bytes": round(statistics.mean(c["cmd_bytes"]), 1) if c["cmd_bytes"] else 0.0,
            }

    # Consistent population scope for BOTH unique re-read count and re-read turns
    unique_spills_reread = len(compacted_spill_ids & all_reread_spill_ids)
    compactor_reread_turns = sum(1 for refs in turn_spill_refs if refs & compacted_spill_ids)
    spill_denom = len(compacted_spill_ids) or cmd_already_compacted
    compactor_reread_rate = round((unique_spills_reread / spill_denom * 100.0) if spill_denom else 0.0, 1)
    compactor_turns_per_100 = round((compactor_reread_turns / spill_denom * 100.0) if spill_denom else 0.0, 1)

    unique_native_reread = len(native_output_ids & all_reread_native_ids)
    native_reread_turns = sum(1 for refs in turn_native_refs if refs & native_output_ids)
    native_denom = len(native_output_ids) or cmd_native_truncated
    native_reread_rate = round((unique_native_reread / native_denom * 100.0) if native_denom else 0.0, 1)
    native_turns_per_100 = round((native_reread_turns / native_denom * 100.0) if native_denom else 0.0, 1)

    spill_reread_audit = {
        "compacted_outputs": cmd_already_compacted,
        "double_truncated_outputs": cmd_double_truncated,
        "unique_spills_reread": unique_spills_reread,
        "reread_rate_pct": compactor_reread_rate,
        "reread_turns": compactor_reread_turns,
        "extra_turns_per_100": compactor_turns_per_100,
    }
    native_reread_audit = {
        "native_truncated_outputs": cmd_native_truncated,
        "unique_outputs_reread": unique_native_reread,
        "reread_rate_pct": native_reread_rate,
        "reread_turns": native_reread_turns,
        "extra_turns_per_100": native_turns_per_100,
    }

    return {
        "window_days": days,
        "sessions_scanned": sessions_scanned,
        "turns_scanned": turns_scanned,
        "compaction_thresholds": {
            "max_bytes": max_bytes,
            "max_lines": max_lines,
            "enabled_classes": sorted(eff_classes),
            "native_keep_bytes_baseline": NATIVE_TRUNCATION_KEEP_BYTES,
        },
        "cache_ttl_decay": cache_curve,
        "context_latency_cliff": ctx_cliff,
        "compaction_replay": replay_summary,
        "spill_reread_audit": spill_reread_audit,
        "native_reread_audit": native_reread_audit,
        "north_star_reread_comparison": {
            "metric": "extra_reread_turns_per_100_oversized_outputs",
            "compactor": compactor_turns_per_100,
            "native_truncation": native_turns_per_100,
            "delta_compactor_minus_native": round(compactor_turns_per_100 - native_turns_per_100, 1),
            "caveat": (
                "native_truncation currently aggregates all output classes and non-holdout sessions, "
                "whereas compactor covers enabled_classes only; treat raw delta as directional until "
                "sufficient 20% holdout data is evaluated by class."
            ),
        },
        "cutover": cutover_summary,
    }


def render_markdown(rep: Dict[str, Any]) -> str:
    lines = [
        f"## Layer 2: Privacy-Preserving Local Transcript Replay (Last {rep['window_days']} Days)",
        "",
        f"- **Dataset scope**: {rep['sessions_scanned']:,} sessions, {rep['turns_scanned']:,} planner turns (aggregate counts only; zero prompts, commands, or paths retained).",
        "",
        "### 2.1 Prompt Cache TTL Decay Curve (Read-Only Guide for Manual `/compact`)",
        "",
        "| Turn Gap | Samples | Median Cache Hit % | Mean Cache Hit % | Zero-Hit % |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for row in rep["cache_ttl_decay"]:
        lines.append(
            f"| `{row['gap_bucket']}` | {row['samples']:,} | {row['median_hit_pct']:.1f}% | "
            f"{row['mean_hit_pct']:.1f}% | {row['zero_hit_pct']:.1f}% |"
        )

    lines.extend(
        [
            "",
            "### 2.2 Context Size vs LLM Latency & Throughput (TPS) Cliff",
            "",
            "| Context Size | Samples | Median LLM (s) | Mean LLM (s) | p90 LLM (s) | Median TPS | Mean TPS |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for row in rep["context_latency_cliff"]:
        lines.append(
            f"| `{row['ctx_bucket']}` | {row['samples']:,} | {row['median_llm_sec']:.2f} | "
            f"{row['mean_llm_sec']:.2f} | {row['p90_llm_sec']:.2f} | "
            f"{row['median_tps']:.1f} | {row['mean_tps']:.1f} |"
        )

    cr = rep["compaction_replay"]
    th = rep.get("compaction_thresholds") or {}
    th_bytes = int(th.get("max_bytes", DEFAULT_MAX_BYTES))
    th_lines = int(th.get("max_lines", DEFAULT_MAX_LINES))
    th_kb = f"{th_bytes // 1024}KB" if th_bytes % 1024 == 0 else f"{th_bytes / 1024:.1f}KB"
    th_cls = ",".join(th.get("enabled_classes") or list(DEFAULT_ENABLED_CLASSES))
    pt_label = f"Pass-through (`<={th_kb}`)" if th_lines <= 0 else f"Pass-through (`<={th_kb}` & `<={th_lines}` lines)"
    cp_label = f"Compacted (`>{th_kb}`, class `{th_cls}`)" if th_lines <= 0 else f"Compacted (`>{th_kb}` or `>{th_lines}` lines, `{th_cls}`)"

    lines.extend(
        [
            "",
            f"### 2.3 Retroactive Command Output Compaction Replay (vs Native `min(raw, {NATIVE_TRUNCATION_KEEP_BYTES}B)` Baseline)",
            "",
            "| Segment | Commands | Raw Size (KB) | Native Kept (KB) | Post-Compaction (KB) | Inc. Saved vs Native (KB) | Inc. Savings % | Est. Inc. Tokens Saved |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for key, label in (
        ("passthrough", pt_label),
        ("passthrough_class", "Class Pass-through (non-enabled class -> host)"),
        ("compacted", cp_label),
        ("total", "**Total Replayed**"),
    ):
        seg = cr[key]
        lines.append(
            f"| {label} | {seg['count']:,} | {seg['raw_bytes'] / 1024:,.1f} | "
            f"{seg['native_kept_bytes'] / 1024:,.1f} | {seg['out_bytes'] / 1024:,.1f} | "
            f"{seg['incremental_saved_bytes'] / 1024:,.1f} | "
            f"{seg['incremental_savings_pct']:.1f}% | {seg['est_tokens_saved']:,} |"
        )
    if cr["already_compacted_skipped"] > 0 or cr.get("native_truncated_observed", 0) > 0:
        lines.append(
            f"\n- *(Excluded {cr['already_compacted_skipped']:,} already-compacted and "
            f"{cr.get('native_truncated_observed', 0):,} natively-truncated outputs from replay to avoid double-counting.)*"
        )

    sra = rep.get("spill_reread_audit") or {}
    nra = rep.get("native_reread_audit") or {}
    ns = rep.get("north_star_reread_comparison") or {}
    lines.extend(
        [
            "",
            "### 2.4 Dual Re-read Audit & North Star Comparison (`compactor` vs `native_truncation`)",
            "",
            "| Group | Oversized Outputs | Unique Files Re-read | Re-read Rate % | Extra Re-read Turns | **Extra Turns / 100 Oversized** |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
            f"| `compactor` (`spills/cmd-*`) | {sra.get('compacted_outputs', 0):,} | {sra.get('unique_spills_reread', 0):,} | "
            f"{sra.get('reread_rate_pct', 0.0):.1f}% | {sra.get('reread_turns', 0):,} | **{sra.get('extra_turns_per_100', 0.0):.1f}** |",
            f"| `native_truncation` (`steps/*/output.txt`) | {nra.get('native_truncated_outputs', 0):,} | {nra.get('unique_outputs_reread', 0):,} | "
            f"{nra.get('reread_rate_pct', 0.0):.1f}% | {nra.get('reread_turns', 0):,} | **{nra.get('extra_turns_per_100', 0.0):.1f}** |",
            "",
            f"- **North Star Delta (`compactor - native_truncation`)**: `{ns.get('delta_compactor_minus_native', 0.0):+.1f}` extra turns per 100 oversized outputs (lower is better; negative means compactor beats native truncation).",
            f"- **Comparison caveat**: `native_truncation` currently mixes all output classes and non-holdout sessions while `compactor` covers `enabled_classes` (`{th_cls}`) only; use stratified evaluation after accumulating 20% holdout sessions for causal comparisons.",
            f"- **Double-truncated compacted outputs observed**: {sra.get('double_truncated_outputs', 0):,} (should stay `0` after v0.2 9KB cap).",
        ]
    )

    if rep.get("cutover"):
        cut = rep["cutover"]
        lines.extend(
            [
                "",
                f"### 2.5 Before vs After Cutover (`{cut['since']}`)",
                "",
                "| Window | Turns | Mean Context (k) | Median Cache Hit % | Median LLM (s) | Mean LLM (s) | p90 LLM (s) | Median TPS | Mean Cmd Bytes |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for label in ("before", "after"):
            c = cut[label]
            lines.append(
                f"| `{label}` | {c['turns']:,} | {c['mean_ctx_k']:.1f} | {c['median_cache_hit_pct']:.1f}% | "
                f"{c['median_llm_sec']:.2f} | {c['mean_llm_sec']:.2f} | {c['p90_llm_sec']:.2f} | "
                f"{c['median_tps']:.1f} | {c['mean_cmd_bytes']:.0f} |"
            )

    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="AGY Speed Lab Layer 2 privacy-preserving local transcript replay")
    ap.add_argument(
        "--brain-dir",
        default=None,
        help="Scan only this single brain directory (default: auto-discover Antigravity CLI + Orca sessions)",
    )
    ap.add_argument("--no-orca", action="store_true", help="Exclude Orca agy-sessions directories during auto-discovery")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--since", default=None, help="Optional ISO cutover timestamp for before/after table")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ap.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    ap.add_argument("--enabled-classes", default=",".join(DEFAULT_ENABLED_CLASSES))
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--save", default="")
    args = ap.parse_args()

    rep = analyze_history(
        brain_dir=args.brain_dir,
        days=args.days,
        since_iso=args.since,
        max_bytes=args.max_bytes,
        max_lines=args.max_lines,
        include_orca=not args.no_orca,
        enabled_classes=parse_enabled_classes(args.enabled_classes),
    )
    out = json.dumps(rep, indent=2) + "\n" if args.as_json else render_markdown(rep)
    if args.save:
        os.makedirs(os.path.dirname(os.path.abspath(args.save)), exist_ok=True)
        with open(args.save, "w", encoding="utf-8") as fh:
            fh.write(out)
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
