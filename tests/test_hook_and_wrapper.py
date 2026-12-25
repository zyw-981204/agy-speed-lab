import base64
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import cmd_compact_wrap as wrap  # noqa: E402
import pre_tool_compact_hook as hook  # noqa: E402

HOOK_SCRIPT = os.path.join(SCRIPTS_DIR, "pre_tool_compact_hook.py")
WRAPPER_SCRIPT = os.path.join(SCRIPTS_DIR, "cmd_compact_wrap.py")


def simulate_host_native_truncation(text: str) -> str:
    """Simulate Antigravity host truncation: triggers >10,261B, keeps ~4.87KB head + ~4.92KB tail."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= 10261:
        return text
    head = raw[:4980].decode("utf-8", errors="ignore")
    tail = raw[-5030:].decode("utf-8", errors="ignore")
    return head + "\n<truncated by simulated host>\n" + tail


class TestPreToolHook(unittest.TestCase):
    def _run_hook(self, raw_stdin: str, exp_path: str = "") -> dict:
        env = os.environ.copy()
        if exp_path:
            env["AGY_SPEED_LAB_EXPERIMENTS"] = exp_path
        proc = subprocess.run(
            [sys.executable, HOOK_SCRIPT],
            input=raw_stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0)
        return json.loads(proc.stdout)

    def test_fail_open_on_bad_input(self):
        self.assertEqual(self._run_hook(""), {})
        self.assertEqual(self._run_hook("{not valid json"), {})
        self.assertEqual(self._run_hook("[]"), {})

    def test_skips_non_run_command_and_tiny_or_async_cmds(self):
        cfg = {"enabled": True, "max_bytes": 9216, "max_lines": 0, "holdout_pct": 0}
        self.assertEqual(hook.process_payload({"toolCall": {"name": "read_file", "args": {}}}, cfg), {})

        skip_cases = [
            {"CommandLine": "pwd", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "id -u", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "top -l 1", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "git status", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "pytest tests/", "IsDaemon": True, "WaitMsBeforeAsync": 5000},
            {"CommandLine": "pytest tests/", "WaitMsBeforeAsync": 500},
            {"CommandLine": "tail -f /var/log/app.log", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "ssh user@host ls", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "agy status", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "python3 server.py &", "WaitMsBeforeAsync": 5000},
            {"CommandLine": "python3 scripts/cmd_compact_wrap.py --b64 abc", "WaitMsBeforeAsync": 5000},
        ]
        for args in skip_cases:
            res = hook.process_payload({"toolCall": {"name": "run_command", "args": args}}, cfg)
            self.assertEqual(res, {}, f"Expected skip for {args}")

    def test_prefix_word_boundary_multiline_and_compound_fixes(self):
        cfg = {
            "enabled": True,
            "max_bytes": 9216,
            "max_lines": 0,
            "holdout_pct": 0,
            "extra_skip_prefixes": ["ego-browser ", "mytool "],
            "extra_skip_substrings": ["--stream-live"],
        }
        # Multi-line heredoc with extra_skip_prefixes MUST be skipped
        multiline_ego = "ego-browser eval <<'EOF'\nconsole.log('hi')\nEOF"
        self.assertEqual(
            hook.process_payload({"toolCall": {"name": "run_command", "args": {"CommandLine": multiline_ego, "WaitMsBeforeAsync": 5000}}}, cfg),
            {},
        )
        self.assertEqual(
            hook.process_payload({"toolCall": {"name": "run_command", "args": {"CommandLine": "mytool run", "WaitMsBeforeAsync": 5000}}}, cfg),
            {},
        )
        self.assertEqual(
            hook.process_payload({"toolCall": {"name": "run_command", "args": {"CommandLine": "curl --stream-live http://x", "WaitMsBeforeAsync": 5000}}}, cfg),
            {},
        )

        # Commands starting with 'id' or 'top' as substrings MUST NOT be falsely skipped
        for cmd in ("identify image.png", "topological-sort input.txt", "mkdir -p dist && npm test"):
            res = hook.process_payload(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
                cfg,
            )
            self.assertIn("overwrite", res, f"Should wrap command: {cmd!r}")

    def test_unquoted_background_amp_skips_mid_command_bg_without_false_positives(self):
        cfg = {"enabled": True, "max_bytes": 9216, "max_lines": 0, "holdout_pct": 0}
        bg_skip_cases = [
            "npm run dev & sleep 1; curl http://localhost:3000",
            "python3 server.py &",
            "(npm run dev &) && sleep 1",
            "cmd 2>&1 &",
            "cmd &>/dev/null &",
        ]
        for cmd in bg_skip_cases:
            self.assertTrue(hook.has_unquoted_background_amp(cmd), f"Expected bg amp detected for: {cmd!r}")
            res = hook.process_payload(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
                cfg,
            )
            self.assertEqual(res, {}, f"Expected skip for background command: {cmd!r}")

        wrap_cases = [
            "cmd1 && cmd2",
            "cmd 2>&1",
            "cmd 1>&2",
            "cmd <&0",
            "cmd &> /tmp/out",
            "cmd &>> /tmp/out",
            "cmd1 |& grep err",
            'echo "a & b"',
            'echo "a & b" && ls',
            "grep 'foo&bar' f",
            r"echo foo\&bar",
        ]
        for cmd in wrap_cases:
            self.assertFalse(hook.has_unquoted_background_amp(cmd), f"False positive bg amp for: {cmd!r}")
            res = hook.process_payload(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
                cfg,
            )
            self.assertIn("overwrite", res, f"Should wrap non-background command: {cmd!r}")

    def test_holdout_20_percent_control_group(self):
        cfg = {"enabled": True, "max_bytes": 9216, "max_lines": 0, "holdout_pct": 20}
        skipped = 0
        wrapped = 0
        for i in range(200):
            sid = f"conv-synthetic-{i:04d}"
            payload = {
                "conversationId": sid,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -vv", "WaitMsBeforeAsync": 5000}},
            }
            res1 = hook.process_payload(payload, cfg)
            res2 = hook.process_payload(payload, cfg)
            # Deterministic across repeated calls in the same session
            self.assertEqual(res1, res2)
            if res1 == {}:
                skipped += 1
            else:
                wrapped += 1
        # Expect around 20% (+/- 10%) holdout across 200 sessions
        self.assertGreaterEqual(skipped, 20)
        self.assertLessEqual(skipped, 65)
        self.assertEqual(skipped + wrapped, 200)

        # holdout_pct=0 disables holdout completely
        cfg_zero = dict(cfg, holdout_pct=0)
        for i in range(20):
            payload = {
                "conversationId": f"conv-synthetic-{i:04d}",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -vv", "WaitMsBeforeAsync": 5000}},
            }
            self.assertIn("overwrite", hook.process_payload(payload, cfg_zero))

    def test_disabled_flag_skips_wrapping(self):
        cfg = {"enabled": False}
        res = hook.process_payload(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -vv", "WaitMsBeforeAsync": 5000}}},
            cfg,
        )
        self.assertEqual(res, {})

    def test_skips_sensitive_and_destructive_commands(self):
        cfg = {"enabled": True, "max_bytes": 9216, "max_lines": 0, "holdout_pct": 0}
        sensitive_cases = [
            "echo probe ~/.ssh/id_rsa",
            "cat /tmp/fake/.ssh/id_ed25519",
            "cat .env && ls",
            "grep KEY .env.local",
            "cat ~/.config/home-secrets/foo",
            "security find-generic-password -w -s demo",
            "echo ok && rm -rf /tmp/demo",
            "sudo ls -la",
            "git status && git push --force origin main",
            "git reset --hard HEAD~1",
            "echo line1\ncat ~/.ssh/id_rsa\necho line3",
        ]
        for cmd in sensitive_cases:
            res = hook.process_payload(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
                cfg,
            )
            self.assertEqual(res, {}, f"Expected sensitive/destructive bypass for: {cmd!r}")

    def test_wraps_verbose_command_with_v02_flags_and_no_allow_decision(self):
        cmd = "pytest -vv tests/ && echo 'done $HOME'"
        res = hook.process_payload(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
            {
                "enabled": True,
                "max_bytes": 9216,
                "max_lines": 0,
                "live_notice_sec": 10,
                "spill_ttl_hours": 12,
                "enabled_classes": ["noisy"],
                "holdout_pct": 0,
            },
        )
        self.assertNotIn("decision", res)
        wrapped = res["overwrite"]["CommandLine"]
        self.assertIn("cmd_compact_wrap.py", wrapped)
        self.assertIn("--max-bytes 9216", wrapped)
        self.assertIn("--max-lines 0", wrapped)
        self.assertIn("--enabled-classes noisy", wrapped)
        self.assertNotIn("--b64", wrapped)
        tokens = shlex.split(wrapped)
        sep_idx = tokens.index("--")
        self.assertEqual(tokens[sep_idx + 1], cmd)


class TestCmdCompactWrap(unittest.TestCase):
    def _exec_wrap(
        self,
        cmd: str,
        cache_dir: str,
        max_bytes: int = 9216,
        max_lines: int = 0,
        ttl_hours: int = 24,
        enabled_classes: str = "noisy",
        live_notice_sec: int = 12,
        extra_env: dict = None,
    ):
        env = os.environ.copy()
        env["AGY_SPEED_LAB_CACHE_DIR"] = cache_dir
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [
                sys.executable,
                WRAPPER_SCRIPT,
                "--max-bytes",
                str(max_bytes),
                "--max-lines",
                str(max_lines),
                "--live-notice-sec",
                str(live_notice_sec),
                "--spill-ttl-hours",
                str(ttl_hours),
                "--enabled-classes",
                enabled_classes,
                "--",
                cmd,
            ],
            capture_output=True,
            env=env,
            timeout=15,
        )

    def test_plaintext_roundtrip_preserves_quotes_vars_heredoc_and_legacy_b64(self):
        with tempfile.TemporaryDirectory() as td:
            cmd = (
                "printf '%s\\n' \"dq $HOME\" 'sq $HOME' \"$(echo nested)\" && "
                "cat <<'EOF'\nline with 'single' and \"double\" quotes\nEOF"
            )
            res = hook.process_payload(
                {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd, "WaitMsBeforeAsync": 5000}}},
                {"enabled": True, "max_bytes": 9216, "max_lines": 0, "holdout_pct": 0},
            )
            wrapped = res["overwrite"]["CommandLine"]
            env = os.environ.copy()
            env["AGY_SPEED_LAB_CACHE_DIR"] = td
            p_raw = subprocess.run(wrap.resolve_shell_argv(cmd), capture_output=True, env=env, timeout=10)
            p_wrap = subprocess.run(wrap.resolve_shell_argv(wrapped), capture_output=True, env=env, timeout=10)
            self.assertEqual(p_wrap.returncode, p_raw.returncode)
            self.assertEqual(p_wrap.stdout, p_raw.stdout)

            # Verify legacy --b64 remains backward compatible
            b64_cmd = base64.b64encode(b"echo legacy_b64_ok; exit 7").decode("ascii")
            p_b64 = subprocess.run(
                [sys.executable, WRAPPER_SCRIPT, "--b64", b64_cmd],
                capture_output=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(p_b64.returncode, 7)
            self.assertEqual(p_b64.stdout, b"legacy_b64_ok\n")

    def test_small_output_and_no_line_cliff_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            # 320 short lines (~4.5 KB) MUST pass through untouched when max_lines=0
            cmd = "python3 -c \"for i in range(320): print(f'row {i:03d} ok')\"; exit 37"
            proc = self._exec_wrap(cmd, td, max_bytes=9216, max_lines=0)
            self.assertEqual(proc.returncode, 37)
            self.assertEqual(len(proc.stdout.splitlines()), 320)
            self.assertNotIn(b"[agy-speed-lab compacted:", proc.stdout)
            self.assertFalse(os.path.exists(os.path.join(td, "spills")))

    def test_9kb_cap_prevents_host_double_truncation_and_preserves_any_position_errors(self):
        # Test errors at L40, L200, L345, L750 in 1000-line log (140 chars/line = 140KB)
        lines = []
        for i in range(1, 1001):
            if i == 40:
                lines.append("ERROR: early_buried_err_L40 " + "a" * 60)
            elif i == 345:
                lines.append("ERROR: mid_buried_err_L345 " + "b" * 60)
            elif i == 750:
                lines.append("ERROR: late_buried_err_L750 " + "c" * 60)
            else:
                lines.append(f"INFO step {i:04d} processing module payload " + "z" * 95)
        raw = ("\n".join(lines) + "\n").encode("utf-8")

        out, compacted = wrap.compact_bytes(raw, rc=1, max_bytes=9216, max_lines=0, spill_path="/tmp/test.log")
        self.assertTrue(compacted)
        self.assertLessEqual(len(out.encode("utf-8")), 9216)
        # Pass through simulated Antigravity 10,261B host truncation -> untouched!
        host_seen = simulate_host_native_truncation(out)
        self.assertEqual(host_seen, out)
        for marker in ("early_buried_err_L40", "mid_buried_err_L345", "late_buried_err_L750"):
            self.assertIn(marker, host_seen)

    def test_gap_visibility_invariant_no_silent_line_jumps(self):
        # 100 lines x 300B = 30KB with NO errors (exact P0 #2 repro from audit!)
        lines = [f"LINE_{i:03d}_START " + ("x" * 270) + f" LINE_{i:03d}_END" for i in range(1, 101)]
        raw = ("\n".join(lines) + "\n").encode("utf-8")
        out, compacted = wrap.compact_bytes(raw, rc=0, max_bytes=9216, max_lines=0, spill_path="/tmp/s.log")
        self.assertTrue(compacted)
        self.assertLessEqual(len(out.encode("utf-8")), 9216)

        # Verify every jump between printed LINE_NNN markers is separated by an explicit omission marker
        out_lines = out.splitlines()
        prev_num = None
        saw_gap_since_prev = False
        for ol in out_lines:
            if "--- [omitted L" in ol:
                saw_gap_since_prev = True
                continue
            m = re.search(r"LINE_(\d{3})_START", ol)
            if m:
                cur = int(m.group(1))
                if prev_num is not None and cur > prev_num + 1:
                    self.assertTrue(
                        saw_gap_since_prev,
                        f"Silent line jump from L{prev_num} to L{cur} without omission marker!",
                    )
                prev_num = cur
                saw_gap_since_prev = False
        self.assertIn("--- [omitted L", out)
        self.assertIn("sed -n '", out)

    def test_error_regex_avoids_false_positives_and_includes_context(self):
        self.assertFalse(wrap.is_error_line("Summary: 0 failed, 42 passed"))
        self.assertFalse(wrap.is_error_line("Running request with timeout=30s"))
        self.assertFalse(wrap.is_error_line("open(path, errors='replace')"))
        self.assertTrue(wrap.is_error_line("Summary: 2 failed, 40 passed"))
        self.assertTrue(wrap.is_error_line("src/app.ts(10,2): error TS2322: bad type"))

        # Verify +/-2 context lines around buried error are included
        lines = [f"build step {i:04d} " + "w" * 50 for i in range(1, 301)]
        lines[149] = "CTX_BEFORE_1: preparing compile unit"
        lines[150] = "ERROR: root_cause_boom"
        lines[151] = "CTX_AFTER_1: stack detail frame"
        raw = ("\n".join(lines) + "\n").encode("utf-8")
        out, compacted = wrap.compact_bytes(raw, rc=1, max_bytes=9216, max_lines=0, spill_path="/tmp/c.log")
        self.assertTrue(compacted)
        self.assertIn("CTX_BEFORE_1", out)
        self.assertIn("root_cause_boom", out)
        self.assertIn("CTX_AFTER_1", out)

    def test_cr_progress_spinners_consistent_between_memory_and_disk(self):
        raw_lines = [
            f"step {i:03d}: 10%\rstep {i:03d}: 50%\rstep {i:03d}: 100% done " + "k" * 40
            for i in range(1, 251)
        ]
        raw_bytes = ("\n".join(raw_lines) + "\n").encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "cr.log")
            with open(p, "wb") as fh:
                fh.write(raw_bytes)
            mem_out, _ = wrap.compact_bytes(raw_bytes, rc=0, max_bytes=4096, max_lines=0, spill_path=p)
            disk_out = wrap.build_compacted_output(p, len(raw_bytes), rc=0, max_bytes=4096, max_lines=0)
            self.assertIn("compacted: 250 lines /", disk_out)
            self.assertEqual(mem_out, disk_out)

    def test_enospc_mid_stream_preserves_first_and_second_part_and_mid_errors(self):
        # Simulate open_spill_file returning a file handle that succeeds on initial
        # spill promotion (clearing mem_chunks), then fails with ENOSPC on the next write.
        class FailingSpillFile:
            def __init__(self, path):
                self.path = path
                self.flushed_once = False

            def write(self, data):
                if self.flushed_once:
                    raise OSError(28, "No space left on device")
                return len(data)

            def flush(self):
                self.flushed_once = True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            script = os.path.join(td, "enospc_gen.py")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import sys, time\n"
                    "print('FIRST_PART_ALPHA', flush=True)\n"
                    "for i in range(120):\n"
                    "    print(f'build log line {i:04d} ' + 'a' * 80, flush=True)\n"
                    "time.sleep(1.2)\n"
                    "print('ERROR: MID_ENOSPC_CANARY', flush=True)\n"
                    "for i in range(120):\n"
                    "    print(f'build log line {i+120:04d} ' + 'b' * 80, flush=True)\n"
                    "print('SECOND_PART_OMEGA', flush=True)\n"
                )
            fake_path = os.path.join(td, "fake.log")
            with (
                mock.patch.object(wrap, "open_spill_file", return_value=(fake_path, FailingSpillFile(fake_path))),
                mock.patch.object(sys, "argv", [
                    "cmd_compact_wrap.py",
                    "--max-bytes", "9216",
                    "--max-lines", "0",
                    "--live-notice-sec", "1",
                    "--enabled-classes", "noisy",
                    "--",
                    f"python3 '{script}'",
                ]),
            ):
                buf = tempfile.SpooledTemporaryFile()
                fake_stdout = mock.MagicMock()
                fake_stdout.buffer = buf
                with mock.patch.object(sys, "stdout", fake_stdout):
                    rc = wrap.main()
                buf.seek(0)
                out = buf.read().decode("utf-8")
                self.assertEqual(rc, 0)
                self.assertIn("FIRST_PART_ALPHA", out)
                self.assertIn("MID_ENOSPC_CANARY", out)
                self.assertIn("SECOND_PART_OMEGA", out)
                self.assertIn("full_log=<unavailable: write-failed>", out)
                self.assertLessEqual(len(out.encode("utf-8")), 9216)

    def test_enospc_mid_stream_unknown_class_never_silently_drops_first_half(self):
        class FailingSpillFile:
            def __init__(self, path):
                self.path = path
                self.flushed_once = False

            def write(self, data):
                if self.flushed_once:
                    raise OSError(28, "No space left on device")
                return len(data)

            def flush(self):
                self.flushed_once = True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            script = os.path.join(td, "enospc_unknown.py")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import sys, time\n"
                    "words = ['alpha','bravo','charlie','delta','echo','foxtrot','golf','hotel','india','juliet','kilo','lima','mike','november','oscar','papa','quebec','romeo','sierra','tango']\n"
                    "domains = ['storage','network','gateway','cache','scheduler','queue','replica','router','proxy','worker','daemon','watcher','indexer','scanner']\n"
                    "print('UNKNOWN_HEAD_CANARY_ALPHA', flush=True)\n"
                    "for i in range(110):\n"
                    "    w1 = words[i % len(words)]\n"
                    "    d1 = domains[(i // len(words)) % len(domains)]\n"
                    "    w2 = words[(i * 5 + 3) % len(words)]\n"
                    "    print(f'Report {w1}_{d1}_{w2}: component {d1}-{w1} verified clean on socket {w2} slot {i}.', flush=True)\n"
                    "time.sleep(1.2)\n"
                    "for i in range(110, 220):\n"
                    "    w1 = words[i % len(words)]\n"
                    "    d1 = domains[(i // len(words)) % len(domains)]\n"
                    "    w2 = words[(i * 5 + 3) % len(words)]\n"
                    "    print(f'Report {w1}_{d1}_{w2}: component {d1}-{w1} verified clean on socket {w2} slot {i}.', flush=True)\n"
                    "print('UNKNOWN_TAIL_CANARY_OMEGA', flush=True)\n"
                    "raise SystemExit(17)\n"
                )
            fake_path = os.path.join(td, "fake_unknown.log")
            with (
                mock.patch.object(wrap, "open_spill_file", return_value=(fake_path, FailingSpillFile(fake_path))),
                mock.patch.object(sys, "argv", [
                    "cmd_compact_wrap.py",
                    "--max-bytes", "9216",
                    "--max-lines", "0",
                    "--live-notice-sec", "1",
                    "--enabled-classes", "noisy",
                    "--",
                    f"python3 '{script}'",
                ]),
            ):
                buf = tempfile.SpooledTemporaryFile()
                fake_stdout = mock.MagicMock()
                fake_stdout.buffer = buf
                with mock.patch.object(sys, "stdout", fake_stdout):
                    rc = wrap.main()
                buf.seek(0)
                out = buf.read().decode("utf-8")
                self.assertEqual(rc, 17)
                self.assertIn("UNKNOWN_HEAD_CANARY_ALPHA", out)
                self.assertIn("UNKNOWN_TAIL_CANARY_OMEGA", out)
                self.assertIn("--- [omitted L", out)
                self.assertIn("full_log=<unavailable: write-failed>", out)
                self.assertLessEqual(len(out.encode("utf-8")), 9216)

    def test_readonly_over_256kb_preserves_mid_error_and_exact_line_count(self):
        with tempfile.TemporaryDirectory() as td:
            gen_300k = os.path.join(td, "gen_300k.py")
            with open(gen_300k, "w", encoding="utf-8") as fh:
                fh.write(
                    "print('HEAD_MARKER_ALPHA')\n"
                    "for i in range(1, 4601):\n"
                    "    if i == 2300:\n"
                    "        print('ERROR: deep_ro_middle_canary_L2301')\n"
                    "    else:\n"
                    "        print(f'stream line {i:05d} ' + 'y' * 65)\n"
                    "print('TAIL_MARKER_OMEGA')\n"
                    "raise SystemExit(7)\n"
                )
            p_big = self._exec_wrap(f"python3 '{gen_300k}'", "/dev/null/ro", max_bytes=9216, max_lines=0)
            self.assertEqual(p_big.returncode, 7)
            self.assertNotIn(b"Traceback", p_big.stderr)
            big_text = p_big.stdout.decode("utf-8")
            self.assertIn("[agy-speed-lab compacted: 4602 lines /", big_text)
            self.assertIn("full_log=<unavailable: read-only>", big_text)
            self.assertIn("HEAD_MARKER_ALPHA", big_text)
            self.assertIn("L2301: ERROR: deep_ro_middle_canary_L2301", big_text)
            self.assertIn("TAIL_MARKER_OMEGA", big_text)
            self.assertLessEqual(len(p_big.stdout), 9216)

    def test_background_grandchild_does_not_hang_eof(self):
        with tempfile.TemporaryDirectory() as td:
            t0 = time.monotonic()
            proc = self._exec_wrap("sleep 5 & echo hi", td)
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"hi\n")
            self.assertLess(elapsed, 1.5, f"Wrapper hung waiting for background grandchild: {elapsed:.2f}s")

    def test_signal_exit_codes_posix_128_plus_sig(self):
        with tempfile.TemporaryDirectory() as td:
            p_kill = self._exec_wrap("kill -9 $$", td)
            self.assertEqual(p_kill.returncode, 137)
            p_term = self._exec_wrap("kill -15 $$", td)
            self.assertEqual(p_term.returncode, 143)

    def test_permissions_0700_and_0600_and_env_redaction(self):
        self.assertEqual(wrap.extract_cmd_name("API_KEY=secret123 FOO=bar env -u X nice -n 5 pytest -vv"), "pytest")
        self.assertEqual(wrap.extract_cmd_name("TOKEN=ghp_abc123 /tmp/private_tool --run"), "other")
        self.assertEqual(wrap.extract_cmd_name('"/Users/u/Library/Application Support/foo/python3" --arg'), "python3")
        self.assertEqual(wrap.extract_cmd_name('"/Users/u/Library/Application Support/foo/custom_bin" --arg'), "other")
        self.assertEqual(wrap.extract_cmd_name('echo "unclosed'), "echo")

        with tempfile.TemporaryDirectory() as td:
            script = os.path.join(td, "gen_noisy.py")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(
                    "for i in range(400):\n"
                    "    print(f'compiling module {i:04d} ' + 'a' * 70)\n"
                )
            cmd = f"SECRET_KEY=supersecret_do_not_log python3 '{script}'"
            proc = self._exec_wrap(cmd, td, max_bytes=9216, max_lines=0)
            self.assertEqual(proc.returncode, 0)

            spill_dir = os.path.join(td, "spills")
            self.assertEqual(stat.S_IMODE(os.stat(spill_dir).st_mode), 0o700)
            spills = os.listdir(spill_dir)
            self.assertEqual(len(spills), 1)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(spill_dir, spills[0])).st_mode), 0o600)

            stats_path = os.path.join(td, "compact_stats.jsonl")
            self.assertEqual(stat.S_IMODE(os.stat(stats_path).st_mode), 0o600)
            with open(stats_path, "r", encoding="utf-8") as fh:
                raw_stats = fh.read()
            self.assertNotIn("SECRET_KEY", raw_stats)
            self.assertNotIn("supersecret", raw_stats)
            rec = json.loads(raw_stats.strip())
            self.assertEqual(rec["cmd"], "python3")
            self.assertEqual(rec["action"], "compacted")
            self.assertEqual(rec["cls"], "noisy")

    def test_content_classifier_and_class_passthrough(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. 25KB JSON -> structured -> passthrough, zero spill, action=passthrough_class
            json_payload = json.dumps({"ok": True, "items": [{"id": i, "v": "x" * 60} for i in range(300)]}) + "\n"
            json_path = os.path.join(td, "data.json")
            with open(json_path, "w", encoding="utf-8") as fh:
                fh.write(json_payload)
            p_json = self._exec_wrap(f"cat '{json_path}'", td, max_bytes=9216, max_lines=0, enabled_classes="noisy")
            self.assertEqual(p_json.returncode, 0)
            self.assertEqual(p_json.stdout.decode("utf-8"), json_payload)
            self.assertFalse(os.path.exists(os.path.join(td, "spills")))

            # 2. 20KB plain varied inspection text -> unknown -> passthrough, zero spill
            words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo", "lima", "mike", "november", "oscar", "papa", "quebec", "romeo", "sierra", "tango"]
            domains = ["storage", "network", "gateway", "cache", "scheduler", "queue", "replica", "router", "proxy", "worker", "daemon", "watcher", "indexer", "scanner"]
            plain_lines = []
            idx = 0
            while len("\n".join(plain_lines).encode("utf-8")) < 21000:
                w1 = words[idx % len(words)]
                d1 = domains[(idx // len(words)) % len(domains)]
                w2 = words[(idx * 5 + 3) % len(words)]
                plain_lines.append(f"Check {w1}_{d1}_{w2}: host component {d1}-{w1} verified active on socket {w2}.")
                idx += 1
            plain_payload = "\n".join(plain_lines) + "\n"
            plain_path = os.path.join(td, "inspect.txt")
            with open(plain_path, "w", encoding="utf-8") as fh:
                fh.write(plain_payload)
            p_plain = self._exec_wrap(f"cat '{plain_path}'", td, max_bytes=9216, max_lines=0, enabled_classes="noisy")
            self.assertEqual(p_plain.returncode, 0)
            self.assertEqual(p_plain.stdout.decode("utf-8"), plain_payload)
            self.assertFalse(os.path.exists(os.path.join(td, "spills")))

            # Check compact_stats.jsonl recorded both class passthroughs
            with open(os.path.join(td, "compact_stats.jsonl"), "r", encoding="utf-8") as fh:
                recs = [json.loads(ln) for ln in fh if ln.strip()]
            self.assertEqual(len(recs), 2)
            self.assertEqual((recs[0]["action"], recs[0]["cls"]), ("passthrough_class", "structured"))
            self.assertEqual((recs[1]["action"], recs[1]["cls"]), ("passthrough_class", "unknown"))

            # 3. Verify diff classification
            diff_sample = "diff --git a/foo.py b/foo.py\n--- a/foo.py\n+++ b/foo.py\n@@ -1,3 +1,3 @@\n-old\n+new\n"
            self.assertEqual(wrap.classify_output(diff_sample), "diff")

    def test_source_code_and_file_view_not_misclassified_as_noisy(self):
        with open(WRAPPER_SCRIPT, "r", encoding="utf-8") as fh:
            raw_source = fh.read()
        sample = raw_source[: wrap.SAMPLE_CAP_BYTES]
        self.assertEqual(wrap.classify_output(sample, cmd="cat scripts/cmd_compact_wrap.py"), "unknown")
        self.assertEqual(wrap.classify_output(sample, cmd=""), "unknown")

        with tempfile.TemporaryDirectory() as td:
            proc = self._exec_wrap(
                f"cat '{WRAPPER_SCRIPT}'",
                td,
                max_bytes=9216,
                max_lines=0,
                enabled_classes="noisy",
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.decode("utf-8"), raw_source)
            self.assertFalse(os.path.exists(os.path.join(td, "spills")))

    def test_utf8_output_under_ascii_locale_does_not_crash(self):
        with tempfile.TemporaryDirectory() as td:
            utf8_log = os.path.join(td, "utf8.log")
            with open(utf8_log, "w", encoding="utf-8") as fh:
                for i in range(400):
                    fh.write(f"compiling 中文日志 {i:04d} ✓ " + "a" * 60 + "\n")
            proc = self._exec_wrap(
                f"cat '{utf8_log}'",
                td,
                max_bytes=9216,
                max_lines=0,
                extra_env={"LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "ascii"},
            )
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn(b"UnicodeEncodeError", proc.stderr)
            self.assertIn("中文日志", proc.stdout.decode("utf-8"))

    def test_spill_ttl_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            spill_dir = os.path.join(td, "spills")
            os.makedirs(spill_dir, exist_ok=True)
            old_file = os.path.join(spill_dir, "old.log")
            fresh_file = os.path.join(spill_dir, "fresh.log")
            with open(old_file, "w", encoding="utf-8") as fh:
                fh.write("old")
            with open(fresh_file, "w", encoding="utf-8") as fh:
                fh.write("fresh")
            old_ts = time.time() - 48 * 3600
            os.utime(old_file, (old_ts, old_ts))

            removed = wrap.prune_old_spills(ttl_hours=24, spill_dir=spill_dir)
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(old_file))
            self.assertTrue(os.path.exists(fresh_file))


if __name__ == "__main__":
    unittest.main()
