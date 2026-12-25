# AGY Speed Lab (`agy-speed-lab`)

[![CI](https://github.com/zyw-981204/agy-speed-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/zyw-981204/agy-speed-lab/actions/workflows/ci.yml)

**Zero-dependency latency & token-efficiency toolkit for Antigravity CLI (`agy`) — v0.2.**

English | [简体中文](README.zh-CN.md) | [Benchmarks](benchmarks/RESULTS.md) | [Changelog](CHANGELOG.md)

Long coding sessions in CLI agents slow down for three measurable reasons:
1. **Noisy build/test logs hide errors and waste re-read turns**: Antigravity's native truncation triggers around **10 KB** (keeping ~4.87 KB head + ~4.92 KB tail), dropping buried mid-log errors and forcing extra round-trips to read `output.txt`.
2. **Stitched shell commands starve output budgets**: combining unrelated read-only checks into one `run_command` forces them to share a single ~10 KB cap instead of running in parallel with independent budgets.
3. **Fat sessions hit a latency & cache cliff**: once context grows past 150k–300k tokens, turn latency climbs and after >60 minutes idle, prompt cache expires.

`agy-speed-lab` is a pure Python 3.10+ stdlib native Antigravity plugin (zero `pip` dependencies, Linux & macOS) that targets these bottlenecks with strict invariants and a dual-metric benchmark suite.

---

## What Changed in v0.2

- **Hard 9 KB cap (`max_bytes: 9216`), no line-count cliff (`max_lines: 0`)**: stays safely below Antigravity's 10,261 B native truncation trigger so the host never double-truncates compacted error blocks.
- **Content-class-aware compaction (`enabled_classes: ["noisy"]`)**: classifies oversized outputs into `noisy | diff | structured | unknown`. By default, only `noisy` build/test/install logs are compacted; `diff`, `structured` (JSON/DOM/tables/CSV), and `unknown` outputs pass through untouched to the host with zero spill overhead.
- **20% native control group (`holdout_pct: 20`)**: deterministically hashes session IDs so 20% of sessions bypass the wrapper completely, accumulating a holdout baseline for `extra turns per 100 oversized outputs` between `compactor` and `native_truncation` (note: aggregate `native_truncation` counts in `agy-speed report` currently mix all output classes and non-holdout sessions, so causal comparisons require stratified evaluation once sufficient holdout data has accumulated).
- **Single-pass streaming extractor with explicit gap markers**: preserves exact `L{n}` line numbers, first + last error blocks (`+/-2` context lines), and test summaries even under read-only filesystems or mid-stream `ENOSPC`, and guarantees an explicit omission marker (`sed -n 'a,bp' <spill>`) for every non-contiguous gap.
- **Parallel read-only tool-call rule**: replaces the old command-stitching guidance so independent checks run in parallel with separate ~10 KB budgets.
- **Removed `idle_auto_compact` daemon**: avoids concurrent-write risks against live Antigravity/Orca sessions; `agy-speed report` retains the read-only Prompt Cache TTL decay curve to guide manual `/compact` at milestones (`>=180k` tokens).

---

## Quick Start

### Install (Linux & macOS)

```bash
git clone https://github.com/zyw-981204/agy-speed-lab.git
cd agy-speed-lab
./install.sh                # installs plugin + ~/.local/bin/agy-speed (auto-migrates v0.1 configs)
```

### Verify & Inspect Your Own History

```bash
agy-speed status            # switches, hook sync, compaction & class-passthrough stats
agy-speed report --days 14  # dual spill vs output.txt re-read audit + TTL decay + latency cliff
```

### Toggle Features Independently

```bash
agy-speed off command_output_compactor # disable wrapper & remove compaction hint from rules
agy-speed on  command_output_compactor # enable wrapper
agy-speed sync                         # regenerate rules/AGENTS.md and sync hooks.json
agy-speed disable-plugin               # native Antigravity master kill-switch
```

---

## Architecture & Modules

All modules live in one plugin and can be toggled independently via `experiments.json` (`agy-speed on|off <flag>`):

| Module / Component | Role |
| :--- | :--- |
| **`command_output_compactor`** (`scripts/pre_tool_compact_hook.py` + `scripts/cmd_compact_wrap.py`) | Intercepts verbose `run_command` calls via plaintext POSIX `shlex.quote` (`-- <cmd>`), bypasses sensitive/destructive commands and 20% holdout sessions untouched, classifies >9 KB outputs (`noisy` compacted, others passed through without spills), preserves buried error blocks (`+/-2` lines) + exact gap markers within `<=9,216 B`, uses `0700`/`0600` spill permissions, allowlisted command stats, POSIX `128+sig` exit codes, and non-blocking drain so background grandchildren never hang EOF. |
| **`output_hygiene_rules` & `flash_subagent_offload_rules`** (`rules/AGENTS.md`) | Auto-generated from `experiments.json`: encourages parallel independent read-only `run_command` calls, bounded diagnostic flags, Flash subagent offloading (`>=150k` or `>=3` large files/screenshots), and manual `/compact` at milestones (`>=180k`). |
| **Benchmark Suite** (`benchmarks/`) | Layer 1 deterministic microbench (`run_microbench.py`), Layer 2 privacy-preserving transcript replay (`replay_local_history.py` comparing `spills/cmd-*` vs `.system_generated/steps/*/output.txt` with North Star extra turns per 100 oversized outputs and honest `min(raw, 9830B)` baseline), and Layer 3 opt-in live A/B harness (`live_ab_bench.py`). |

---

## Configuration (`experiments.json`)

- `command_output_compactor`: `max_bytes` (`9216`), `max_lines` (`0`), `enabled_classes` (`["noisy"]`), `holdout_pct` (`20`), `live_notice_sec` (`12`), `spill_ttl_hours` (`24`), `extra_skip_prefixes` (`[]`), `extra_skip_substrings` (`[]`).
- `flash_subagent_offload_rules`: `enabled` (`true`).
- `output_hygiene_rules`: `enabled` (`true`).

---

## Testing & Uninstall

```bash
# Run full unit + invariant + benchmark fidelity + sanitization suite
python3 -m unittest discover -s tests -v

# Run Layer 1 deterministic microbenchmark
python3 benchmarks/run_microbench.py --markdown

# Uninstall plugin and CLI symlink (also cleans up any legacy v0.1 daemon units)
./uninstall.sh
```

## License

MIT — see [`LICENSE`](LICENSE).
