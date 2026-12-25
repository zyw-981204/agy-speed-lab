import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
BENCH_DIR = os.path.join(REPO_ROOT, "benchmarks")
for d in (SCRIPTS_DIR, BENCH_DIR):
    if d not in sys.path:
        sys.path.insert(0, d)

import cli  # noqa: E402
import replay_local_history as replay  # noqa: E402
import run_microbench as microbench  # noqa: E402


class TestCliAndBenchmarks(unittest.TestCase):
    def test_cli_on_off_sync_updates_rules_and_hooks(self):
        with tempfile.TemporaryDirectory() as td:
            exp_path = os.path.join(td, "experiments.json")
            rules_path = os.path.join(td, "rules", "AGENTS.md")
            hooks_path = os.path.join(td, "hooks.json")
            shutil.copy(os.path.join(REPO_ROOT, "experiments.json"), exp_path)
            shutil.copy(os.path.join(REPO_ROOT, "hooks.json"), hooks_path)

            with (
                mock.patch.object(cli, "EXPERIMENTS_PATH", exp_path),
                mock.patch.object(cli, "RULES_PATH", rules_path),
                mock.patch.object(cli, "HOOKS_PATH", hooks_path),
            ):
                # Sync initial ON state
                self.assertEqual(cli.main(["sync"]), 0)
                self.assertTrue(os.path.exists(rules_path))
                self.assertTrue(cli.get_hook_enabled(hooks_path))
                with open(rules_path, "r", encoding="utf-8") as fh:
                    content = fh.read()
                self.assertIn("trigger: always_on", content)
                self.assertIn("parallel `run_command`", content)
                self.assertIn(">9 KB", content)
                self.assertNotIn("Combine short, independent", content)
                self.assertNotIn("idle auto-compaction", content)

                # Turn off command_output_compactor -> hooks.json enabled becomes False
                # AND rules/AGENTS.md stops mentioning compaction/spill!
                self.assertEqual(cli.main(["off", "command_output_compactor"]), 0)
                self.assertFalse(cli.get_hook_enabled(hooks_path))
                with open(rules_path, "r", encoding="utf-8") as fh:
                    content_off = fh.read()
                self.assertNotIn("spill", content_off)
                self.assertNotIn("compacts a noisy", content_off)
                self.assertIn("parallel `run_command`", content_off)

                # Turn off all -> rules/AGENTS.md removed
                self.assertEqual(cli.main(["off", "all"]), 0)
                self.assertFalse(os.path.exists(rules_path))
                self.assertFalse(cli.get_hook_enabled(hooks_path))

                # Turn on all -> rules & hook restored
                self.assertEqual(cli.main(["on", "all"]), 0)
                self.assertTrue(os.path.exists(rules_path))
                self.assertTrue(cli.get_hook_enabled(hooks_path))

    def test_migrate_experiments_from_v01_preserves_custom_skips(self):
        legacy_cfg = {
            "version": 1,
            "experiments": {
                "command_output_compactor": {
                    "enabled": True,
                    "max_bytes": 16384,
                    "max_lines": 260,
                    "live_notice_sec": 12,
                    "spill_ttl_hours": 24,
                    "extra_skip_prefixes": ["ego-browser "],
                    "extra_skip_substrings": ["--live"],
                },
                "idle_auto_compact": {"enabled": False, "min_tokens": 180000},
                "flash_subagent_offload_rules": {"enabled": True},
                "output_hygiene_rules": {"enabled": True},
            },
        }
        migrated, changed = cli.migrate_experiments_data(legacy_cfg)
        self.assertTrue(changed)
        self.assertEqual(migrated["version"], 2)
        self.assertNotIn("idle_auto_compact", migrated["experiments"])
        comp = migrated["experiments"]["command_output_compactor"]
        self.assertEqual(comp["max_bytes"], 9216)
        self.assertEqual(comp["max_lines"], 0)
        self.assertEqual(comp["enabled_classes"], ["noisy"])
        self.assertEqual(comp["holdout_pct"], 20)
        self.assertEqual(comp["extra_skip_prefixes"], ["ego-browser "])
        self.assertEqual(comp["extra_skip_substrings"], ["--live"])

        # Custom non-legacy max_bytes is preserved
        custom_cfg = {
            "version": 1,
            "experiments": {
                "command_output_compactor": {"enabled": True, "max_bytes": 8000, "max_lines": 0},
            },
        }
        migrated2, _ = cli.migrate_experiments_data(custom_cfg)
        self.assertEqual(migrated2["experiments"]["command_output_compactor"]["max_bytes"], 8000)

    def test_microbench_100_percent_fidelity(self):
        report = microbench.run_all(hook_runs=5)
        s = report["summary"]
        self.assertTrue(s["all_passed"], f"Microbench summary failed: {json.dumps(s)}")
        self.assertTrue(s["classifier_accuracy_100"])
        self.assertTrue(s["error_recall_100"])
        self.assertTrue(s["exit_code_fidelity_100"])
        self.assertTrue(s["byte_cap_fidelity_100"])
        self.assertTrue(s["passthrough_exact_100"])

    def test_replay_dual_reread_north_star_slow_cmd_cutover_and_privacy(self):
        with tempfile.TemporaryDirectory() as td:
            cli_brain = os.path.join(td, "cli-brain")
            orca_brain = os.path.join(td, "orca", "agy-sessions", "inst-1", "brain")

            spill_a = "cmd-20261224-000001-100-000001.log"
            spill_b = "cmd-20261224-000002-100-000002.log"
            spill_outside = "cmd-20261220-999999-100-000009.log"
            secret_path = f"/Users/secret_user/.cache/agy-speed-lab/spills/{spill_a}"
            secret_path_b = f"/Users/secret_user/.cache/agy-speed-lab/spills/{spill_b}"
            secret_path_out = f"/Users/secret_user/.cache/agy-speed-lab/spills/{spill_outside}"
            native_path_1 = "/Users/secret_user/.gemini/antigravity-cli/brain/sess-secret-beta/.system_generated/steps/12/output.txt"
            native_path_2 = "/Users/secret_user/.gemini/antigravity-cli/brain/sess-secret-beta/.system_generated/steps/15/output.txt"

            # Session 1 (CLI):
            # - 1 slow compacted output (with leading live-notice line) -> spill_a, re-read across 2 turns
            # - 1 turn reading an out-of-window spill (must NOT inflate reread_turns!)
            # - 1 noisy raw >9KB output to exercise compaction replay + honest incremental savings
            s1_dir = os.path.join(cli_brain, "sess-secret-alpha", ".system_generated", "logs")
            os.makedirs(s1_dir, exist_ok=True)
            noisy_raw = "\n".join(f"compiling module {i:04d} " + "x" * 60 for i in range(400)) + "\n"
            s1_steps = [
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-22T10:00:00Z",
                    "input_tokens": 20000,
                    "cache_read_tokens": 0,
                    "output_tokens": 120,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "secret_cmd_alpha"}}],
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-12-22T10:00:02Z",
                    "exit_code": 0,
                    "content": (
                        "Command exited with code 0.\n\nCommand output:\n"
                        f"[agy-speed-lab] command still running (>12s); live output: {secret_path}\n"
                        f"[agy-speed-lab compacted: 400 lines / 32.0KB | exit=0 | full_log={secret_path}]\n"
                        "head\n"
                    ),
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-12-22T10:00:04Z",
                    "exit_code": 0,
                    "content": "Command exited with code 0.\n\nCommand output:\n" + noisy_raw,
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-22T10:00:10Z",
                    "input_tokens": 5000,
                    "cache_read_tokens": 20000,
                    "output_tokens": 80,
                    "tool_calls": [{"name": "read_file", "args": {"Path": secret_path, "StartLine": 1, "EndLine": 50}}],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-22T10:00:20Z",
                    "input_tokens": 5000,
                    "cache_read_tokens": 22000,
                    "output_tokens": 60,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"grep ERR {secret_path}"}}],
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-22T10:00:30Z",
                    "input_tokens": 5000,
                    "cache_read_tokens": 22000,
                    "output_tokens": 60,
                    "tool_calls": [{"name": "read_file", "args": {"Path": secret_path_out}}],
                },
            ]
            for fn in ("transcript.jsonl", "transcript_full.jsonl"):
                with open(os.path.join(s1_dir, fn), "w", encoding="utf-8") as fh:
                    for st in s1_steps:
                        fh.write(json.dumps(st) + "\n")

            # Session 2 (Orca):
            # - 1 compacted output (spill_b), NOT re-read
            # - 2 native-truncated outputs (steps/12/output.txt & steps/15/output.txt), step 12 re-read once
            s2_dir = os.path.join(orca_brain, "sess-secret-beta", ".system_generated", "logs")
            os.makedirs(s2_dir, exist_ok=True)
            s2_steps = [
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-23T11:00:00Z",
                    "input_tokens": 15000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "secret_cmd_beta"}}],
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-12-23T11:00:03Z",
                    "exit_code": 0,
                    "content": (
                        "Command exited with code 0.\n\nCommand output:\n"
                        f"[agy-speed-lab compacted: 350 lines / 28.0KB | exit=0 | full_log={secret_path_b}]\n"
                        "head\n"
                    ),
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-12-23T11:00:05Z",
                    "exit_code": 0,
                    "content": (
                        "The tool's output was truncated due to being too long. "
                        f"You can find the full output in a file at file://{native_path_1}\n"
                        "Command exited with code 0.\n\nCommand output:\npreview1\n"
                    ),
                },
                {
                    "type": "GENERIC",
                    "created_at": "2026-12-23T11:00:08Z",
                    "exit_code": 0,
                    "content": (
                        "The tool's output was truncated due to being too long. "
                        f"You can find the full output in a file at file://{native_path_2}\n"
                        "Command exited with code 0.\n\nCommand output:\npreview2\n"
                    ),
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-23T11:00:15Z",
                    "input_tokens": 5000,
                    "cache_read_tokens": 18000,
                    "output_tokens": 70,
                    "tool_calls": [{"name": "read_file", "args": {"Path": native_path_1, "StartLine": 1, "EndLine": 80}}],
                },
            ]
            for fn in ("transcript.jsonl", "transcript_full.jsonl"):
                with open(os.path.join(s2_dir, fn), "w", encoding="utf-8") as fh:
                    for st in s2_steps:
                        fh.write(json.dumps(st) + "\n")

            orca_glob = os.path.join(td, "orca", "agy-sessions", "*", "brain")
            with (
                mock.patch.object(replay, "DEFAULT_BRAIN_DIR", cli_brain),
                mock.patch.object(replay, "ORCA_BRAIN_GLOBS", (orca_glob,)),
            ):
                rep_all = replay.analyze_history(
                    brain_dir=None,
                    days=3650,
                    since_iso="2026-12-23T00:00:00Z",
                    include_orca=True,
                )
                self.assertEqual(rep_all["sessions_scanned"], 2)

                # Compactor group: 2 compacted outputs (incl. slow live-notice), 1 unique reread, 2 turns (outside spill excluded!)
                sra = rep_all["spill_reread_audit"]
                self.assertEqual(sra["compacted_outputs"], 2)
                self.assertEqual(sra["unique_spills_reread"], 1)
                self.assertEqual(sra["reread_rate_pct"], 50.0)
                self.assertEqual(sra["reread_turns"], 2)
                self.assertEqual(sra["extra_turns_per_100"], 100.0)

                # Native truncation group: 2 native truncated, 1 unique reread, 1 turn -> 50.0 extra turns/100
                nra = rep_all["native_reread_audit"]
                self.assertEqual(nra["native_truncated_outputs"], 2)
                self.assertEqual(nra["unique_outputs_reread"], 1)
                self.assertEqual(nra["reread_rate_pct"], 50.0)
                self.assertEqual(nra["reread_turns"], 1)
                self.assertEqual(nra["extra_turns_per_100"], 50.0)

                # North Star comparison
                ns = rep_all["north_star_reread_comparison"]
                self.assertEqual(ns["compactor"], 100.0)
                self.assertEqual(ns["native_truncation"], 50.0)
                self.assertEqual(ns["delta_compactor_minus_native"], 50.0)

                # Replay honest baseline check: native_kept_bytes == 9830 for the 1 replayed noisy 32KB output
                comp = rep_all["compaction_replay"]["compacted"]
                self.assertEqual(comp["count"], 1)
                self.assertEqual(comp["native_kept_bytes"], 9830)
                self.assertLessEqual(comp["out_bytes"], 9216)

                # Cutover includes already-compacted outputs in cmd_samples
                self.assertEqual(rep_all["cutover"]["before"]["cmd_samples"], 2)
                self.assertEqual(rep_all["cutover"]["after"]["cmd_samples"], 3)

                # Strict privacy check on both JSON and Markdown outputs
                json_out = json.dumps(rep_all)
                md_out = replay.render_markdown(rep_all)
                self.assertIn("### 2.4 Dual Re-read Audit & North Star Comparison", md_out)
                self.assertIn("`native_truncation`", md_out)
                for text_out in (json_out, md_out):
                    for forbidden in (
                        spill_a,
                        spill_b,
                        spill_outside,
                        "secret_user",
                        "sess-secret-alpha",
                        "sess-secret-beta",
                        "secret_cmd_alpha",
                        "secret_cmd_beta",
                        td,
                    ):
                        self.assertNotIn(forbidden, text_out)


if __name__ == "__main__":
    unittest.main()
