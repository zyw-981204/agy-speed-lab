# AGY Speed Lab — Benchmark Results (v0.2.0)

> **Reproducibility & Privacy**: Every table below was produced directly by `benchmarks/run_microbench.py` and `benchmarks/replay_local_history.py` on a real developer workstation across 14 days of local Antigravity transcripts (652 sessions, 30,106 planner turns). Layer 2 outputs aggregate numeric counts only — zero prompts, commands, file paths, or session identifiers are retained.

```bash
# Reproduce Layer 1 (deterministic, zero API cost, <5s)
python3 benchmarks/run_microbench.py --markdown

# Reproduce Layer 2 on your own local Antigravity & Orca history (zero API cost)
python3 benchmarks/replay_local_history.py --days 14 --markdown

# Preview Layer 3 live A/B scenarios (dry-run by default; pass --run-live to execute)
python3 benchmarks/live_ab_bench.py
```

---

## Layer 1: Deterministic Microbenchmark (v0.2, Zero API Cost)

### 1.1 PreToolUse Hook Overhead

| Hook Path | Runs | Valid | p50 (ms) | p95 (ms) | Mean (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `skipped_tiny` | 40 | 40/40 | 17.29 | 17.66 | 17.25 |
| `wrapped_cmd` | 40 | 40/40 | 17.29 | 18.20 | 17.40 |

### 1.2 Class-Aware Compaction Suite (9KB Cap, `enabled_classes=noisy`)

| Workload | Class | Raw Bytes | Output Bytes | Action | Error Recall | Exit Code | Overhead (ms) |
| :--- | :---: | ---: | ---: | :---: | ---: | :---: | ---: |
| `pytest_buried_failure` | `noisy` | 34,547 | 9,197 | compacted (`<=9KB`) | 100% | 1 (OK) | 46.6 |
| `bundler_build_ansi` | `noisy` | 82,283 | 9,212 | compacted (`<=9KB`) | 100% | 1 (OK) | 54.1 |
| `progress_spam_dups` | `noisy` | 35,374 | 192 | compacted (`<=9KB`) | 100% | 0 (OK) | 50.1 |
| `minified_json_40kb` | `structured` | 44,290 | 44,290 | exact passthrough | 100% | 0 (OK) | 46.1 |
| `git_diff_large` | `diff` | 36,456 | 36,456 | exact passthrough | 100% | 0 (OK) | 44.1 |
| `plain_inspection_20kb` | `unknown` | 21,003 | 21,003 | exact passthrough | 100% | 0 (OK) | 42.5 |
| `small_passthrough` | `small` | 110 | 110 | exact passthrough | 100% | 42 (OK) | 32.8 |

- **Noisy workloads (3 compacted)**: raw `152,204 B` → `18,601 B` (raw `-87.8%`; vs native `min(raw, 9830B)` baseline `29,490 B`: `-36.9%`).
- **Fidelity checks**: Classifier `100%` | Error Recall `100%` | Exit Code `100%` | Exact Passthrough + Zero Unwanted Spill `100%` | Hard `<=9KB` Cap (No Host Double-Truncation) `100%`.

---

## Layer 2: Privacy-Preserving Local Transcript Replay (Last 14 Days)

- **Dataset scope**: 652 sessions, 30,106 planner turns (aggregate counts only; zero prompts, commands, or paths retained).

### 2.1 Prompt Cache TTL Decay Curve (Read-Only Guide for Manual `/compact`)

| Turn Gap | Samples | Median Cache Hit % | Mean Cache Hit % | Zero-Hit % |
| :--- | ---: | ---: | ---: | ---: |
| `0-2m` | 27,145 | 97.9% | 94.9% | 0.4% |
| `2-10m` | 1,438 | 98.3% | 89.4% | 7.0% |
| `10-25m` | 327 | 98.5% | 86.1% | 11.9% |
| `25-45m` | 112 | 98.3% | 82.1% | 16.1% |
| `45-60m` | 36 | 96.3% | 59.5% | 38.9% |
| `60-90m` | 44 | 0.0% | 39.8% | 59.1% |
| `90-180m` | 54 | 0.0% | 12.6% | 87.0% |
| `>180m` | 143 | 0.0% | 0.0% | 100.0% |

**Key takeaway**: Median prompt-cache hit rate stays **96.3%–98.5%** up to 60 minutes idle, then drops to **0.0%** past 60 minutes (59.1%–100.0% zero-hit turns). Run manual `/compact` after completing a milestone (`>=180k` tokens) while the prompt cache is still warm.

### 2.2 Context Size vs LLM Latency & Throughput (TPS) Cliff

| Context Size | Samples | Median LLM (s) | Mean LLM (s) | p90 LLM (s) | Median TPS | Mean TPS |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `<150k` | 12,471 | 7.00 | 12.18 | 23.00 | 84.8 | 96.6 |
| `150k-300k` | 9,016 | 10.00 | 14.20 | 26.00 | 72.9 | 96.4 |
| `>=300k` | 4,757 | 12.00 | 15.62 | 27.00 | 64.0 | 84.1 |

**Key takeaway**: Growing from `<150k` to `>=300k` context increases median turn latency by **+71.4%** (`7.00s → 12.00s`) and drops median output throughput by **-24.5%** (`84.8 → 64.0 TPS`).

### 2.3 Retroactive Class-Aware Compaction Replay (vs Native `min(raw, 9830B)` Baseline)

| Segment | Commands | Raw Size (KB) | Native Kept (KB) | Post-Compaction (KB) | Inc. Saved vs Native (KB) | Inc. Savings % | Est. Inc. Tokens Saved |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Pass-through (`<=9KB`) | 13,147 | 25,665.6 | 25,665.6 | 25,665.6 | 0.0 | 0.0% | 0 |
| Class Pass-through (non-enabled class → host) | 252 | 3,452.4 | 2,390.3 | 2,390.3 | 0.0 | 0.0% | 0 |
| Compacted (`>9KB`, class `noisy`) | 37 | 652.8 | 351.9 | 291.5 | 60.4 | 17.2% | 15,471 |
| **Total Replayed** | 13,436 | 29,770.9 | 28,407.8 | 28,347.4 | 60.4 | 0.2% | 15,471 |

- *(Excluded 958 already-compacted and 1,379 natively-truncated outputs from replay to avoid double-counting.)*

### 2.4 Why v0.2 Switched from Blanket 6KB Capping to Class-Aware 9KB + 20% Holdout

Historical dual re-read audit (primarily from the legacy v0.1 blanket 6KB/120-line policy):

| Group | Oversized Outputs | Unique Files Re-read | Re-read Rate % | Extra Re-read Turns | **Extra Turns / 100 Oversized** |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Legacy `compactor` (`spills/cmd-*`) | 958 | 456 | 47.6% | 470 | **49.1** |
| `native_truncation` (`steps/*/output.txt`) | 1,379 | 322 | 23.4% | 349 | **25.3** |

- **Empirical lesson**: Blanket 6KB compaction triggered re-reads on **47.6%** of compacted commands (especially structured queries, scripts, and inspection outputs), while Antigravity's native truncation triggers around **10,261 B** (keeping ~4.87 KB head + ~4.92 KB tail).
- **v0.2 fix**: Hard cap at **9,216 B** (zero host double-truncation), drop line-count cliffs (`max_lines: 0`), compact **only `noisy`** build/test/install logs, pass all other classes through cleanly, and maintain a **20% deterministic session holdout** so future reports can verify whether `noisy`-only compaction beats native truncation on extra re-read turns.
- **Comparison caveat**: `native_truncation` currently mixes all output classes and non-holdout sessions; stratified holdout evaluation is required for causal comparisons once sufficient v0.2 sessions accumulate.

---

## Layer 3: Live End-to-End A/B Harness

`benchmarks/live_ab_bench.py` provides 3 self-contained live scenarios (`log_debugging`, `json_inspection`, `multi_step_check`) comparing `command_output_compactor` OFF vs ON via `agy --dangerously-skip-permissions --effort low -p ...`. It defaults to `--dry-run` to avoid accidental API spend; pass `--run-live` to execute live A/B trials in an isolated temporary workspace.
