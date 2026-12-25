#!/usr/bin/env python3
"""PreToolUse hook for run_command: wraps potentially verbose commands with cmd_compact_wrap.py.

Designed for <25ms startup and strict fail-open semantics: on any parse/IO/runtime
error, emits '{}' and exits 0 so tool execution is never blocked.
"""
import hashlib
import json
import os
import re
import shlex
import sys
from typing import Any, Dict, List

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
PLUGIN_ROOT = os.path.dirname(SCRIPT_DIR)
DEFAULT_EXPERIMENTS_PATH = os.path.join(PLUGIN_ROOT, "experiments.json")
WRAPPER_PATH = os.path.join(SCRIPT_DIR, "cmd_compact_wrap.py")

# Guaranteed tiny or interactive commands skipped ONLY when run as a simple
# single command (exact first command word; never skips compound commands like
# `mkdir -p dist && npm test`, and never prefix-matches `identify` or `topological`).
SINGLE_CMD_SKIP_NAMES = frozenset({
    "pwd",
    "whoami",
    "date",
    "uname",
    "id",
    "true",
    "false",
    "which",
    "mkdir",
    "rm",
    "mv",
    "cp",
    "chmod",
    "chown",
    "touch",
    "ln",
    "sleep",
    "kill",
    "pkill",
    "top",
    "htop",
    "vim",
    "vi",
    "nano",
    "less",
    "more",
    "watch",
})

# Interactive, daemonized, remote-shell, or nested-agent commands skipped
# whenever they are the leading command (including multi-line / heredoc calls).
ALWAYS_SKIP_CMD_NAMES = frozenset({
    "sudo",
    "security",
    "agy",
    "agy-speed",
    "claude",
    "codex",
    "ssh",
    "scp",
    "sftp",
    "rsync",
    "tmux",
    "screen",
    "nohup",
    "setsid",
})

SKIP_SUBSTRINGS = (
    "cmd_compact_wrap.py",
    "tail -f",
    "tail -F",
    "journalctl -f",
    "docker logs -f",
    "kubectl logs -f",
    "docker exec -it",
    "docker run -it",
)

TINY_GIT_RE = re.compile(
    r"^git\s+(?:status|branch|rev-parse|add|commit|checkout|switch|stash|remote|config)\b"
)
# Never wrap sensitive/credential or destructive commands so downstream security
# hooks and host approval rules always inspect the exact unmodified CommandLine.
SENSITIVE_OR_DESTRUCTIVE_RE = re.compile(
    r"(?i)("
    r"\.ssh/id_|id_rsa|id_ed25519|id_ecdsa|id_dsa|"
    r"(?:^|[\s/'\":=])\.env(?:\.|\b|$)|"
    r"home-secrets|/etc/shadow|\.aws/credentials|\.netrc|\.npmrc|\.pypirc|"
    r"keychain|security\s+find-[a-z0-9_-]*password|"
    r"\brm\s+(?:-[a-z]*[rf]|--recursive|--force)\b|"
    r"\bsudo\b|\bdd\s+if=|\bmkfs\b|\bshutdown\b|\breboot\b|"
    r"\bgit\s+push\b|\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-z]*f"
    r")"
)

_SESSION_ID_KEYS = (
    "conversationId",
    "conversation_id",
    "sessionId",
    "session_id",
    "transcriptPath",
    "transcript_path",
)
_SESSION_ENV_KEYS = (
    "AGY_CONVERSATION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "AGY_SESSION_ID",
    "CONVERSATION_ID",
    "ORCA_SESSION_ID",
)


def load_cfg(experiments_path: str = "") -> Dict[str, Any]:
    path = experiments_path or os.environ.get("AGY_SPEED_LAB_EXPERIMENTS") or DEFAULT_EXPERIMENTS_PATH
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return (data.get("experiments") or {}).get("command_output_compactor") or {}
    except Exception:
        return {}


def has_unquoted_background_amp(cmd: str) -> bool:
    """Return True if cmd contains any unquoted single '&' background operator.

    Skips single-quoted strings, double-quoted strings, backslash escapes, shell
    comments, logical '&&', combined redirection '&>' / '&>>', fd redirections
    '>&' / '<&' (e.g. '2>&1', '1>&2'), and '|&' pipes.
    """
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch == "#" and (i == 0 or cmd[i - 1] in " \t\n;|&("):
                nl = cmd.find("\n", i)
                if nl == -1:
                    break
                i = nl + 1
                continue
            if ch == "&":
                # Logical AND: &&
                if i + 1 < n and cmd[i + 1] == "&":
                    i += 2
                    continue
                # Combined redirect: &> or &>>
                if i + 1 < n and cmd[i + 1] == ">":
                    i += 2
                    continue
                # FD redirection or stderr pipe: >&, <&, |& (covers 2>&1, 1>&2, <&0, |&)
                if i > 0 and cmd[i - 1] in (">", "<", "|"):
                    i += 1
                    continue
                return True
        i += 1
    return False


def _has_compound_operator(cmd: str) -> bool:
    """Return True if cmd contains unquoted shell chaining operators (&&, ||, ;, |)."""
    in_sq = False
    in_dq = False
    esc = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch in (";", "|"):
                return True
            if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
                return True
        i += 1
    return False


def _leading_tokens(line: str) -> List[str]:
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def _matches_extra_prefix(first_line: str, pref: str) -> bool:
    p_clean = pref.strip()
    if not p_clean:
        return False
    if first_line == p_clean:
        return True
    if first_line.startswith(p_clean):
        nxt = first_line[len(p_clean)]
        # Enforce word boundary unless the prefix already ends with a delimiter
        if nxt.isspace() or not p_clean[-1].isalnum():
            return True
    return False


def extract_session_id(payload: Dict[str, Any]) -> str:
    containers = [payload]
    for k in ("context", "session", "metadata", "toolCall"):
        sub = payload.get(k)
        if isinstance(sub, dict):
            containers.append(sub)
    for container in containers:
        for key in _SESSION_ID_KEYS:
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                s = val.strip()
                if key in ("transcriptPath", "transcript_path"):
                    # Normalize transcript path to stable parent session key
                    norm = os.path.normpath(s)
                    parts = norm.split(os.sep)
                    if ".system_generated" in parts:
                        idx = parts.index(".system_generated")
                        if idx > 0:
                            return parts[idx - 1]
                    return norm
                return s
    for env_key in _SESSION_ENV_KEYS:
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    return ""


def is_holdout_session(session_id: str, holdout_pct: int) -> bool:
    if holdout_pct <= 0 or not session_id:
        return False
    if holdout_pct >= 100:
        return True
    digest = hashlib.sha256(f"agy-speed-lab-holdout:{session_id}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:4], "big") % 100
    return bucket < holdout_pct


def should_skip(cmd: str, args: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    if not cmd or not cmd.strip():
        return True
    if args.get("IsDaemon") is True:
        return True
    wait_ms = args.get("WaitMsBeforeAsync")
    if isinstance(wait_ms, (int, float)) and wait_ms <= 1200:
        # Caller explicitly requests immediate async backgrounding
        return True

    extra_subs = cfg.get("extra_skip_substrings") or []
    all_subs = SKIP_SUBSTRINGS + tuple(str(s) for s in extra_subs if s)
    if any(sub in cmd for sub in all_subs):
        return True

    if has_unquoted_background_amp(cmd):
        return True

    if SENSITIVE_OR_DESTRUCTIVE_RE.search(cmd):
        return True

    stripped = cmd.strip()
    first_line = stripped.splitlines()[0].strip()

    # Check user-configured extra_skip_prefixes on the first line so multi-line /
    # heredoc invocations (e.g. `ego-browser eval <<'EOF'...`) are properly skipped.
    extra_prefs = cfg.get("extra_skip_prefixes") or []
    for pref in extra_prefs:
        if pref and _matches_extra_prefix(first_line, str(pref)):
            return True

    tokens = _leading_tokens(first_line)
    if not tokens:
        return True
    first_cmd = os.path.basename(tokens[0])

    if first_cmd in ALWAYS_SKIP_CMD_NAMES:
        return True

    is_multiline = "\n" in stripped
    is_compound = _has_compound_operator(stripped)

    if not is_multiline and not is_compound:
        if first_cmd in SINGLE_CMD_SKIP_NAMES:
            return True
        if first_cmd == "command" and len(tokens) >= 2 and tokens[1] == "-v":
            return True
        if TINY_GIT_RE.match(stripped):
            return True

    return False


def _format_enabled_classes(cfg: Dict[str, Any]) -> str:
    raw = cfg.get("enabled_classes")
    if raw is None:
        return "noisy"
    if isinstance(raw, str):
        return raw.strip() or "noisy"
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
        return ",".join(items) if items else "noisy"
    return "noisy"


def process_payload(payload: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    if cfg.get("enabled") is not True:
        return {}

    tc = payload.get("toolCall") or {}
    if not isinstance(tc, dict) or tc.get("name") != "run_command":
        return {}

    args = tc.get("args") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        return {}

    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or should_skip(cmd, args, cfg):
        return {}

    # 20% native control group (holdout): skip wrapping entire session deterministically
    holdout_pct = int(cfg.get("holdout_pct", 0))
    if holdout_pct > 0:
        session_id = extract_session_id(payload)
        if is_holdout_session(session_id, holdout_pct):
            return {}

    max_bytes = int(cfg.get("max_bytes", 9216))
    max_lines = int(cfg.get("max_lines", 0))
    live_notice_sec = int(cfg.get("live_notice_sec", 12))
    spill_ttl_hours = int(cfg.get("spill_ttl_hours", 24))
    enabled_classes = _format_enabled_classes(cfg)

    # Pass the original command in plaintext via POSIX shlex.quote after `--`
    # so downstream security/audit PreToolUse hooks can still inspect the raw
    # command, and omit `decision` so we never override ask/deny policies.
    wrapped = (
        f"python3 {shlex.quote(WRAPPER_PATH)}"
        f" --max-bytes {max_bytes}"
        f" --max-lines {max_lines}"
        f" --live-notice-sec {live_notice_sec}"
        f" --spill-ttl-hours {spill_ttl_hours}"
        f" --enabled-classes {shlex.quote(enabled_classes)}"
        f" -- {shlex.quote(cmd)}"
    )

    return {
        "overwrite": {
            "CommandLine": wrapped,
        },
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            sys.stdout.write("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            sys.stdout.write("{}")
            return 0
        out = process_payload(payload, load_cfg())
        sys.stdout.write(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        sys.stdout.write("{}")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.stdout.write("{}")
        sys.exit(0)
