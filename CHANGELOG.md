# Changelog

All notable changes to `agy-speed-lab` are documented in this file.

## [0.2.0] - 2026-12-25

### Breaking Changes
- **Removed `idle_auto_compact` daemon** (`scripts/idle_compactor.py`, `agy-speed install-daemon` / `uninstall-daemon`, `./install.sh --with-daemon`): avoids concurrent-write risks against live Antigravity/Orca sessions. `agy-speed report` retains the read-only Prompt Cache TTL decay curve, and `rules/AGENTS.md` guides manual `/compact` at `>=180k`-token milestones. `./install.sh` and `./uninstall.sh` automatically clean up any legacy v0.1 launchd/systemd units.
- **Hard 9 KB cap & removed line-count cliff**: default compaction thresholds changed from `6144 B / 120 lines` to `max_bytes: 9216` and `max_lines: 0` (staying safely below Antigravity's ~10.2 KB native truncation trigger to prevent host double-truncation of compacted error blocks).
- **Content-class-aware compaction**: added `classify_output()` (`noisy | diff | structured | unknown`) with `enabled_classes: ["noisy"]` by default. Non-enabled classes (`structured`, `diff`, `unknown`, source files) pass through untouched with zero spill overhead.
- **Reversed command-stitching rule**: `rules/AGENTS.md` now encourages parallel independent read-only `run_command` tool calls (each gets an independent ~10 KB host budget) instead of stitching unrelated checks into one command.

### Added
- **20% deterministic session holdout (`holdout_pct: 20`)** in `pre_tool_compact_hook.py` to establish a native-truncation control baseline.
- **Single-pass `StreamingExtractor`** in `cmd_compact_wrap.py`: preserves exact `L{n}` line numbers, first/last error blocks (`+/-2` context lines), test summaries, and explicit `--- [omitted L{a}-L{b} ...] ---` gap markers across read-only sandboxes (`>256 KB`) and mid-stream `ENOSPC` write failures.
- **Dual Re-read Audit & Orca discovery** in `benchmarks/replay_local_history.py`: automatically discovers `~/.gemini/antigravity-cli/brain` plus Orca Antigravity session dirs (`--no-orca` to opt out), compares `spills/cmd-*` vs `.system_generated/steps/*/output.txt` re-read turns per 100 oversized outputs, and computes incremental savings against the honest `min(raw, 9830B)` native baseline.
- **`agy-speed migrate`**: automatically invoked by `./install.sh` to migrate v0.1 `experiments.json` files while preserving custom `extra_skip_prefixes` / `extra_skip_substrings`.
- **CI upgrade**: updated `.github/workflows/ci.yml` matrix to Python `3.10`, `3.12`, `3.13` with an isolated `./install.sh && agy-speed status && ./uninstall.sh` smoke test.

### Fixed
- **Read-only sandbox & mid-stream `ENOSPC` fail-open**: `cmd_compact_wrap.py` no longer crashes with `PermissionError` in read-only subagents and never silently drops the first half of non-`noisy` outputs when spill writing fails mid-stream.
- **Background process safety**: lexically skips wrapping commands containing any unquoted standalone `&` (e.g. `npm run dev & sleep 1; curl ...`) while still wrapping `&&`, `2>&1`, `&>`, and quoted `&`; added short non-blocking EOF drain and POSIX `128 + signum` signal exit codes.
- **Privacy & permissions**: `extract_cmd_name()` strips leading `VAR=val` env assignments and records only allowlisted command names (fallback `"other"`); tightened spill directory/file permissions to `0700`/`0600`; removed hardcoded denylist entries from `tests/test_sanitization.py` (replaced with optional `AGY_SPEED_LAB_DENYLIST_FILE` + generic privacy regexes).
- **Disk vs memory consistency**: unified `newline="\n"` on spill reads so `\r` progress redraws behave identically across disk and memory paths.
