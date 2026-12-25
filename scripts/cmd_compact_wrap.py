#!/usr/bin/env python3
"""Command output compactor wrapper for agy-speed-lab (v0.2).

Executes a shell command while preserving CWD, environment, stdin, signal
forwarding (SIGTERM/SIGINT), and normalized POSIX exit code (128+sig).
- Small outputs (<= max_bytes, and <= max_lines if max_lines > 0) pass through
  byte-for-byte unchanged.
- Oversized outputs are classified by content (+ command fallback) into
  `noisy | diff | structured | unknown`. Classes not in `enabled_classes`
  (default: `noisy`) pass through untouched to the host without writing a spill.
- Compacted outputs run a single-pass streaming extractor (head + buried error
  blocks with +/-2 lines context + summaries + tail) that stays accurate even
  under read-only filesystems or mid-stream ENOSPC, strictly obeys <= max_bytes
  (default 9,216 B, below Antigravity's 10,261 B native truncation cliff), and
  emits explicit line-number omission markers for every non-contiguous gap.
"""
import argparse
import base64
import errno
import io
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from typing import Dict, Iterable, List, Optional, Set, Tuple

DEFAULT_CACHE_DIR = os.path.expanduser("~/.cache/agy-speed-lab")
DEFAULT_MAX_BYTES = 9216  # 9 KB: safely below Antigravity's 10,261 B native truncation cliff
DEFAULT_MAX_LINES = 0  # 0 disables the line-count cliff; >0 remains supported
DEFAULT_ENABLED_CLASSES = ("noisy",)
ALL_CLASSES = frozenset(("noisy", "diff", "structured", "unknown"))
NATIVE_TRUNCATION_KEEP_BYTES = 9830  # Measured Antigravity native retained preview size
MEM_CAP_BYTES = 256 * 1024  # Switch to direct disk spill above 256 KB
SAMPLE_CAP_BYTES = 32 * 1024  # First 32 KB retained for content classification
READONLY_SPILL_MARKER = "<unavailable: read-only>"
WRITE_FAILED_SPILL_MARKER = "<unavailable: write-failed>"

ANSI_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")

# Patterns scrubbed before ERROR_RE matching to prevent false positives like "0 failed" or "timeout=30"
_BENIGN_ERROR_NOISE_RE = re.compile(
    r"(?i)(?:"
    r"\b0\s+(?:failed|errors?|failures?|warnings?)\b|"
    r"\b(?:failed|errors?|failures?)\s*[:=]\s*0\b|"
    r"(?:--)?\btimeout\s*[:=]\s*\d+(?:\.\d+)?[a-z]*\b|"
    r"\berrors\s*=\s*['\"]?(?:ignore|replace|strict|backslashreplace)['\"]?|"
    r"\b(?:no|zero|without)\s+(?:errors?|failures?)\b|"
    r"\b(?:on_?error|error_?handler|error_?count|error_?code)\b"
    r")"
)

# Tier 1: High-priority error/failure/traceback lines (never crowded out by warnings)
ERROR_RE = re.compile(
    r"(?i)(?:\berror\b|error:|\bfail(?:ed|ure)?\b|\bexception\b|\btraceback\b|\bpanic\b|\bfatal\b|"
    r"\bassert(?:ion)?\s*error\b|permission denied|connection refused|\btimed out\b|\berrno\b|"
    r"\benoent\b|\beconn[a-z]*\b|\bsegfault\b|\boom\b|exit (?:code|status)\s+[1-9]|"
    r"✗|✘|\[FAIL\]|\bFAIL\b|\bFAILED\b|"
    r"\bTS\d{4}\b|\b(?:Syntax|Type|Value|Runtime|Key|Index|Attribute|Assertion|Import|"
    r"ModuleNotFound|Name|FileNotFound|OS|IO|ZeroDivision)Error\b|"
    r"^\s*E\s+\S|^\s*at\s+\S+:\d+|^\s*File \".+\", line \d+)"
)

# Test/build summary lines preserved alongside error blocks
SUMMARY_RE = re.compile(
    r"(?i)(?:"
    r"\b\d+\s+(?:passed|failed|skipped|errors?)\b.*\bin\s+\d|"
    r"^\s*(?:Tests|Test Suites|Snapshots|Time):\s+|"
    r"^\s*test result:\s+(?:ok|FAILED)\b|"
    r"^\s*Ran \d+ tests? in\b|"
    r"^\s*(?:Build|Compilation)\s+(?:failed|succeeded|completed)\b|"
    r"^\s*(?:FAIL|PASS)\s+\S+|"
    r"^\s*Found \d+ errors?\b"
    r")"
)

# Tier 2: Secondary diagnostic lines (warnings)
WARN_RE = re.compile(r"(?i)(?:\bwarn(?:ing)?\b|\bdeprecated\b)")

# Normalization patterns for deduplicating repetitive lines while preserving error codes
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_DUR_RE = re.compile(r"\b\d+(?:\.\d+)?m?s\b")
_DIGITS_RE = re.compile(r"\d+")

# Classifier regexes
_DIFF_GIT_RE = re.compile(r"^diff --git \S+ \S+", re.M)
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.M)
_DIFF_MINUS_RE = re.compile(r"^--- (?:a/|/dev/null|\S+)", re.M)
_DIFF_PLUS_RE = re.compile(r"^\+\+\+ (?:b/|/dev/null|\S+)", re.M)
_JSON_OBJ_START_RE = re.compile(r'^\{\s*(?:"[^"\n]*"\s*:|\})')
_JSON_ARR_START_RE = re.compile(r'^\[\s*(?:\{|\[|"|-?\d|true\b|false\b|null\b|\])')
_HTML_TAG_RE = re.compile(
    r"</?(?:div|span|html|head|body|table|tr|td|th|script|style|section|main|header|footer|ul|ol|li|form|input|button|nav|article)\b",
    re.I,
)
_MD_TABLE_ROW_RE = re.compile(r"^\s*\|.+\|\s*$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")
_BARE_CR_RE = re.compile(r"\r(?!\n)")
_NOISY_CONTENT_RE = re.compile(
    r"(?:"
    r"===+ test session starts ===+|"
    r"::test_\S+\s+(?:PASSED|FAILED|SKIPPED|ERROR|XFAIL)|"
    r"^(?:PASS|FAIL)\s+\S+|"
    r"^(?:Test Suites|Tests):\s+\d+|"
    r"^---\s+(?:PASS|FAIL):\s+\S+|"
    r"^===\s+RUN\s+\S+|"
    r"^test result:\s+(?:ok|FAILED)\.|"
    r"\bvite v\d+\.\d+|building for production\.\.\.|transforming modules\.\.\.|"
    r"\bwebpack \d+\.\d+|WARNING in \S+|error TS\d{4}:|"
    r"^\s*Compiling \S+ v\d|"
    r"^\s*Finished (?:dev|release|test) \[|"
    r"^Collecting \S+|Successfully installed \S+|"
    r"added \d+ packages? in \d|npm (?:warn|notice|ERR!)|"
    r"^Step \d+/\d+ :|^#\d+ (?:\[\d+/\d+\]|DONE )|"
    r"\b\d+ failed,\s+\d+ passed\b|\b\d+ passed in \d"
    r")",
    re.M,
)

_NOISY_CMD_NAMES = frozenset({
    "pytest", "py.test", "vitest", "jest", "mocha", "npm", "pnpm", "yarn", "bun",
    "pip", "pip3", "uv", "poetry", "cargo", "mvn", "gradle", "gradlew",
    "make", "cmake", "ninja", "tsc", "vite", "webpack", "esbuild", "eslint",
    "ruff", "mypy", "brew", "apt", "apt-get",
})

_FILE_VIEW_CMDS = frozenset({"cat", "head", "tail", "sed", "awk", "nl", "bat"})
_LOG_PATH_RE = re.compile(
    r"(?i)(?:\.(?:log|out|err|trace)\b|/logs?/|\b(?:syslog|dmesg|messages|output\.txt)\b)"
)
_REAL_TEST_SUMMARY_RE = re.compile(
    r"(?im)^(?:"
    r"=+\s*\d+\s+(?:failed|passed|errors?|skipped).*?=+|"
    r"(?:Tests|Test Suites):\s+\d+|"
    r"test result:\s+(?:ok|FAILED)\.\s+\d+\s+passed|"
    r"Ran \d+ tests? in \d"
    r")"
)
_CODE_SYNTAX_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:async\s+)?def\s+\w+\s*\(|"
    r"class\s+\w+[\s(:{<]|"
    r"(?:from\s+[\w.]+\s+)?import\s+[\w{*]|"
    r"export\s+(?:default\s+)?(?:function|class|const|let|var|type|interface|enum|async)\b|"
    r"(?:async\s+)?function\s+\w+\s*\(|"
    r"(?:const|let|var)\s+\w+\s*(?::[^=]+)?=|"
    r"(?:pub\s+)?(?:fn|struct|enum|impl|trait|mod)\s+\w+|"
    r"func\s+(?:\([^)]+\)\s*)?\w+\s*\(|"
    r"package\s+\w+|"
    r"#include\s+[<\"][^>\"]+[>\"]|"
    r"#!/usr/bin/(?:env\s+)?(?:python|node|bash|sh|zsh)"
    r")"
)

_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPER_CMDS = frozenset({"env", "command", "time", "nice"})
_WRAPPER_FLAG_WITH_ARG = {
    "nice": {"-n"},
    "env": {"-u", "-C", "-S"},
}

# Only allow generic, well-known command names in compact_stats.jsonl so secrets
# or custom internal paths can never be persisted to disk.
SAFE_CMD_ALLOWLIST = frozenset({
    "python", "python3", "pytest", "py.test", "pip", "pip3", "uv", "poetry",
    "ruff", "mypy", "flake8", "black", "isort",
    "node", "npm", "npx", "pnpm", "yarn", "bun", "deno", "tsc", "tsx", "vite",
    "vitest", "jest", "mocha", "eslint", "prettier", "webpack", "esbuild",
    "next", "nuxt", "wrangler",
    "cargo", "rustc", "rustup", "go", "gofmt", "golangci-lint",
    "java", "javac", "mvn", "gradle", "gradlew", "dotnet", "swift", "xcodebuild",
    "clang", "gcc", "g++", "make", "cmake", "ninja", "bazel",
    "git", "gh", "hg", "svn",
    "docker", "docker-compose", "podman", "kubectl", "helm", "terraform", "ansible",
    "bash", "sh", "zsh", "fish", "dash",
    "cat", "head", "tail", "less", "grep", "rg", "ag", "fd", "find", "ls", "tree",
    "wc", "sort", "uniq", "cut", "awk", "sed", "tr", "diff", "patch", "jq", "yq",
    "xargs", "tee", "printf", "echo",
    "curl", "wget", "dig", "nslookup", "ping", "traceroute", "nc", "lsof", "ps",
    "df", "du", "free", "vm_stat", "uptime", "sysctl", "launchctl", "systemctl",
    "journalctl", "dmesg", "sw_vers", "uname", "stat", "file", "strings",
    "tar", "zip", "unzip", "gzip", "gunzip", "zstd", "rsync", "cp", "mv", "rm",
    "mkdir", "chmod", "chown", "ln", "touch",
    "sqlite3", "psql", "mysql", "redis-cli", "mongosh",
    "brew", "apt", "apt-get", "dpkg", "yum", "dnf", "pacman", "apk",
    "ffmpeg", "ffprobe", "convert", "magick",
    "agy", "agy-speed", "orca", "claude", "codex", "opencode",
    "ruby", "bundle", "rake", "php", "composer", "perl", "lua", "zig", "elixir", "mix",
})


def get_cache_paths() -> Tuple[str, str, str]:
    cache_dir = os.path.expanduser(os.environ.get("AGY_SPEED_LAB_CACHE_DIR") or DEFAULT_CACHE_DIR)
    spill_dir = os.path.join(cache_dir, "spills")
    stats_path = os.path.join(cache_dir, "compact_stats.jsonl")
    return cache_dir, spill_dir, stats_path


def _ensure_private_dir(path: str) -> None:
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def normalize_exit_code(rc: int) -> int:
    if rc < 0:
        return 128 + (-rc)
    return rc


def resolve_shell_argv(orig_cmd: str) -> List[str]:
    shell = os.environ.get("SHELL", "").strip()
    if shell and os.path.isfile(shell) and os.access(shell, os.X_OK):
        name = os.path.basename(shell)
        if name == "zsh":
            return [shell, "-o", "NO_NOMATCH", "-c", orig_cmd]
        if name in ("bash", "sh", "dash", "ksh"):
            return [shell, "-c", orig_cmd]
    bash_bin = shutil.which("bash")
    if bash_bin:
        return [bash_bin, "-c", orig_cmd]
    return ["/bin/sh", "-c", orig_cmd]


def parse_enabled_classes(spec: Optional[str]) -> frozenset:
    if not spec:
        return frozenset(DEFAULT_ENABLED_CLASSES)
    raw = str(spec).strip().lower()
    if raw == "all":
        return ALL_CLASSES
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if "all" in parts:
        return ALL_CLASSES
    valid = [p for p in parts if p in ALL_CLASSES]
    return frozenset(valid)


def should_compact_class(cls: str, enabled_classes: Iterable[str]) -> bool:
    enabled = set(enabled_classes)
    if "all" in enabled:
        return True
    return cls in enabled


def exceeds_limits(byte_count: int, line_count: int, max_bytes: int, max_lines: int) -> bool:
    if byte_count > max_bytes:
        return True
    if max_lines > 0 and line_count > max_lines:
        return True
    return False


def clean_text_line(line: str) -> str:
    line = line.rstrip("\n")
    line = ANSI_RE.sub("", line)
    if "\r" in line:
        parts = [p for p in line.split("\r") if p.strip()]
        line = parts[-1] if parts else ""
    return line.rstrip()


def clip_long_line(line: str, limit: int = 380) -> str:
    if len(line) <= limit:
        return line
    head = max(40, limit * 2 // 3)
    tail = max(20, limit - head - 30)
    omitted = len(line) - head - tail
    if omitted <= 0:
        return line
    return f"{line[:head]} ... [+{omitted} chars] ... {line[-tail:]}"


def is_error_line(clean_line: str) -> bool:
    if not clean_line:
        return False
    scrubbed = _BENIGN_ERROR_NOISE_RE.sub(" ", clean_line)
    return bool(ERROR_RE.search(scrubbed))


def is_summary_line(clean_line: str) -> bool:
    if not clean_line:
        return False
    return bool(SUMMARY_RE.search(clean_line))


def _norm_error_key(line: str) -> str:
    s = line[:160]
    s = _TS_RE.sub("<TS>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _DUR_RE.sub("<DUR>", s)
    return s


def _norm_template_key(line: str) -> str:
    s = line[:140]
    s = _TS_RE.sub("<TS>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _DUR_RE.sub("<DUR>", s)
    return _DIGITS_RE.sub("#", s)


def _extract_subcommand_names(cmd: str) -> List[Tuple[str, str]]:
    """Return list of (basename, second_token) across compound shell segments."""
    if not cmd or not cmd.strip():
        return []
    result: List[Tuple[str, str]] = []
    for seg in re.split(r"&&|\|\||[;|\n]", cmd):
        seg = seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        idx = 0
        while idx < len(toks):
            tok = toks[idx]
            if _ENV_ASSIGN_RE.match(tok):
                idx += 1
                continue
            base = os.path.basename(tok)
            if base in _WRAPPER_CMDS:
                idx += 1
                flag_arg_set = _WRAPPER_FLAG_WITH_ARG.get(base, set())
                while idx < len(toks) and toks[idx].startswith("-"):
                    f = toks[idx]
                    idx += 1
                    if f in flag_arg_set and idx < len(toks):
                        idx += 1
                continue
            nxt = toks[idx + 1] if idx + 1 < len(toks) else ""
            result.append((base.lower(), nxt.lower()))
            break
    return result


def classify_output(sample_text: str, cmd: str = "") -> str:
    """Classify oversized command output as `noisy | diff | structured | unknown`.

    Content signals always take precedence over command hints so e.g. `npm run dump-json`
    still classifies as `structured` and `git diff` classifies as `diff`.
    """
    if not sample_text:
        return "unknown"

    clean_sample = ANSI_RE.sub("", sample_text)

    # 1. Unified diff
    if _DIFF_GIT_RE.search(clean_sample):
        return "diff"
    hunk_count = len(_DIFF_HUNK_RE.findall(clean_sample))
    if hunk_count >= 2 or (
        hunk_count >= 1 and _DIFF_MINUS_RE.search(clean_sample) and _DIFF_PLUS_RE.search(clean_sample)
    ):
        return "diff"

    # 2. Structured data (JSON / JSONL / HTML / DOM / Markdown tables / CSV / TSV)
    stripped = clean_sample.lstrip()
    if stripped.startswith("{") and _JSON_OBJ_START_RE.match(stripped):
        return "structured"
    if stripped.startswith("[") and _JSON_ARR_START_RE.match(stripped):
        return "structured"

    non_empty_lines = [clean_text_line(ln) for ln in clean_sample.split("\n") if ln.strip()]
    sample_lines = non_empty_lines[:40]
    if len(sample_lines) >= 5:
        jsonl_hits = sum(1 for ln in sample_lines if ln.startswith("{") and ln.endswith("}"))
        if jsonl_hits / len(sample_lines) >= 0.8:
            return "structured"

    head_low = stripped[:64].lower()
    if head_low.startswith(("<!doctype html", "<html", "<?xml", "<svg")):
        return "structured"
    if len(_HTML_TAG_RE.findall(clean_sample[:8192])) >= 6:
        return "structured"

    if len(sample_lines) >= 3:
        md_rows = [ln for ln in sample_lines if _MD_TABLE_ROW_RE.match(ln)]
        if len(md_rows) >= 3 and any(_MD_TABLE_SEP_RE.match(ln) and "-" in ln for ln in md_rows):
            return "structured"

    if len(sample_lines) >= 8 and not _NOISY_CONTENT_RE.search(clean_sample):
        for sep, min_cols in (("\t", 2), (",", 3)):
            counts = [ln.count(sep) for ln in sample_lines]
            if counts:
                counts_sorted = sorted(counts)
                med = counts_sorted[len(counts_sorted) // 2]
                if med >= min_cols:
                    matching = sum(1 for c in counts if c == med)
                    if matching / len(counts) >= 0.75:
                        return "structured"

    has_cr = len(_BARE_CR_RE.findall(sample_text)) >= 2
    has_ansi = len(ANSI_RE.findall(sample_text)) >= 5
    has_real_summary = bool(_REAL_TEST_SUMMARY_RE.search(clean_sample))

    # Avoid false-positive `noisy` classification on source code files whose
    # string/regex literals happen to match build/test patterns.
    if not has_cr and not has_ansi and not has_real_summary:
        code_hits = sum(1 for ln in non_empty_lines if _CODE_SYNTAX_LINE_RE.match(ln))
        if code_hits >= 5:
            return "unknown"

    consec_dups = 0
    if len(non_empty_lines) >= 15:
        for i in range(1, len(non_empty_lines)):
            if non_empty_lines[i] == non_empty_lines[i - 1]:
                consec_dups += 1

    subcmds = _extract_subcommand_names(cmd)
    if (
        subcmds
        and all(base in _FILE_VIEW_CMDS for base, _ in subcmds)
        and not _LOG_PATH_RE.search(cmd)
        and not has_cr
        and not has_ansi
        and not has_real_summary
        and consec_dups < 8
    ):
        return "unknown"

    # 3. Noisy build / test / install / spinner / repetitive logs
    if has_cr or has_ansi:
        return "noisy"
    if _NOISY_CONTENT_RE.search(clean_sample):
        return "noisy"

    if len(non_empty_lines) >= 15:
        if consec_dups >= 8:
            return "noisy"
        normed = [_norm_template_key(ln) for ln in non_empty_lines]
        if len(set(normed)) / len(normed) <= 0.40:
            return "noisy"

    # Secondary command-based hint for noisy build/test tools
    for base, sub in subcmds:
        if base in _NOISY_CMD_NAMES:
            return "noisy"
        if base == "go" and sub in ("test", "build", "vet", "mod"):
            return "noisy"
        if base == "docker" and sub in ("build", "buildx", "compose", "pull", "push"):
            return "noisy"

    return "unknown"


def prune_old_spills(ttl_hours: int, spill_dir: Optional[str] = None) -> int:
    if spill_dir is None:
        _, spill_dir, _ = get_cache_paths()
    if not os.path.isdir(spill_dir):
        return 0
    cutoff = time.time() - ttl_hours * 3600
    removed = 0
    try:
        for name in os.listdir(spill_dir):
            path = os.path.join(spill_dir, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def open_spill_file(ttl_hours: int):
    cache_dir, spill_dir, _ = get_cache_paths()
    _ensure_private_dir(cache_dir)
    _ensure_private_dir(spill_dir)
    prune_old_spills(ttl_hours, spill_dir=spill_dir)
    ts = time.strftime("%Y%m%d-%H%M%S")
    for attempt in range(8):
        uniq = f"{os.getpid()}-{(time.monotonic_ns() + attempt) % 1000000:06d}"
        path = os.path.join(spill_dir, f"cmd-{ts}-{uniq}.log")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            return path, os.fdopen(fd, "wb")
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "Unable to allocate unique spill filename")


def format_size(n: int) -> str:
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f}KB"
    return f"{n / (1024 * 1024):.1f}MB"


def _utf8_slice_head(data: bytes, max_len: int) -> bytes:
    if max_len <= 0 or not data:
        return b""
    if len(data) <= max_len:
        return data
    return data[:max_len].decode("utf-8", errors="ignore").encode("utf-8")


def _gap_marker(start_ln: int, end_ln: int, spill_path: str) -> str:
    cnt = end_ln - start_ln + 1
    unit = "line" if cnt == 1 else "lines"
    if spill_path and not spill_path.startswith("<unavailable"):
        return f"--- [omitted L{start_ln}-L{end_ln} ({cnt} {unit}); inspect: sed -n '{start_ln},{end_ln}p' {shlex.quote(spill_path)}] ---"
    reason = "write-failed" if "write-failed" in (spill_path or "") else "read-only"
    return f"--- [omitted L{start_ln}-L{end_ln} ({cnt} {unit}); full log unavailable ({reason})] ---"


class _ErrorBlock:
    __slots__ = ("core_ln", "lines")

    def __init__(self, core_ln: int, initial_lines: List[Tuple[int, str]]) -> None:
        self.core_ln = core_ln
        self.lines: Dict[int, str] = {ln: txt for ln, txt in initial_lines}

    def add_line(self, ln: int, txt: str) -> None:
        if ln not in self.lines:
            self.lines[ln] = txt


class StreamingExtractor:
    """Single-pass streaming line extractor that preserves accurate line numbers,
    head/tail windows, first/last buried error blocks (+/-2 context lines), and
    test/build summaries without ever needing to hold the entire log in memory.
    """

    def __init__(
        self,
        head_cap: int = 80,
        tail_cap: int = 80,
        first_err_cap: int = 16,
        last_err_cap: int = 16,
        context_lines: int = 2,
        track_clean_lines: bool = True,
        clean_byte_cap: int = 128 * 1024,
    ) -> None:
        self.head_cap = head_cap
        self.tail_cap = tail_cap
        self.first_err_cap = first_err_cap
        self.last_err_cap = last_err_cap
        self.context_lines = context_lines

        self.total_lines = 0
        self.orig_bytes = 0
        self.sample_bytes = bytearray()
        self._partial = bytearray()

        self.head_lines: List[Tuple[int, str]] = []
        self.tail_lines: deque = deque(maxlen=tail_cap)
        self._prev_ctx: deque = deque(maxlen=context_lines)

        self.first_error_blocks: List[_ErrorBlock] = []
        self._first_err_keys: Set[str] = set()
        self.last_error_blocks: deque = deque(maxlen=last_err_cap)
        self._last_err_keys: deque = deque(maxlen=last_err_cap)
        self.summary_lines: deque = deque(maxlen=8)
        self._summary_seen: Set[str] = set()
        self._pending_after: List[Tuple[_ErrorBlock, int]] = []

        # Track cleaned + consecutive-duplicate-collapsed lines for small-after-cleanup passthrough
        self._track_clean = track_clean_lines
        self._clean_byte_cap = clean_byte_cap
        self._clean_lines: List[str] = []
        self._clean_bytes = 0
        self._prev_clean: Optional[str] = None
        self._dup_count = 0
        self._finished = False

    def feed_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.orig_bytes += len(chunk)
        if len(self.sample_bytes) < SAMPLE_CAP_BYTES:
            take = SAMPLE_CAP_BYTES - len(self.sample_bytes)
            self.sample_bytes.extend(chunk[:take])

        self._partial.extend(chunk)
        start = 0
        buf = self._partial
        while True:
            nl = buf.find(b"\n", start)
            if nl == -1:
                break
            raw_line = bytes(buf[start:nl]).decode("utf-8", errors="replace")
            self._ingest_line(raw_line)
            start = nl + 1
        if start > 0:
            del buf[:start]

    def feed_text_lines(self, lines_iter: Iterable[str]) -> None:
        for raw_line in lines_iter:
            line_no_nl = raw_line[:-1] if raw_line.endswith("\n") else raw_line
            if len(self.sample_bytes) < SAMPLE_CAP_BYTES:
                b = raw_line.encode("utf-8", errors="replace")
                take = SAMPLE_CAP_BYTES - len(self.sample_bytes)
                self.sample_bytes.extend(b[:take])
            self._ingest_line(line_no_nl)
        self._finish_clean_dups()
        self._finished = True

    def finish(self) -> None:
        if self._finished:
            return
        if self._partial:
            raw_line = bytes(self._partial).decode("utf-8", errors="replace")
            self._partial.clear()
            self._ingest_line(raw_line)
        self._finish_clean_dups()
        self._finished = True

    def _finish_clean_dups(self) -> None:
        if self._track_clean and self._dup_count > 1:
            note = f"  ... (previous line repeated {self._dup_count} times)"
            self._clean_lines.append(note)
            self._clean_bytes += len(note.encode("utf-8", errors="ignore")) + 1
        self._dup_count = 0

    def _ingest_line(self, raw_line: str) -> None:
        self.total_lines += 1
        ln = self.total_lines
        cl = clean_text_line(raw_line)

        if self._track_clean:
            if cl == self._prev_clean and cl != "":
                self._dup_count += 1
            else:
                if self._dup_count > 1:
                    note = f"  ... (previous line repeated {self._dup_count} times)"
                    self._clean_lines.append(note)
                    self._clean_bytes += len(note.encode("utf-8", errors="ignore")) + 1
                self._clean_lines.append(cl)
                self._clean_bytes += len(cl.encode("utf-8", errors="ignore")) + 1
                self._prev_clean = cl
                self._dup_count = 1
                if self._clean_bytes > self._clean_byte_cap:
                    self._track_clean = False
                    self._clean_lines.clear()

        clipped = clip_long_line(cl)
        if len(self.head_lines) < self.head_cap:
            self.head_lines.append((ln, clipped))
        self.tail_lines.append((ln, clipped))

        # Populate post-context lines for recently captured error blocks
        if self._pending_after:
            still_pending: List[Tuple[_ErrorBlock, int]] = []
            for blk, rem in self._pending_after:
                blk.add_line(ln, clipped)
                if rem > 1:
                    still_pending.append((blk, rem - 1))
            self._pending_after = still_pending

        if cl:
            if is_error_line(cl):
                norm = _norm_error_key(cl)
                ctx_init = list(self._prev_ctx) + [(ln, clipped)]
                if len(self.first_error_blocks) < self.first_err_cap:
                    if norm not in self._first_err_keys:
                        self._first_err_keys.add(norm)
                        blk = _ErrorBlock(ln, ctx_init)
                        self.first_error_blocks.append(blk)
                        if self.context_lines > 0:
                            self._pending_after.append((blk, self.context_lines))
                else:
                    if norm not in self._last_err_keys:
                        self._last_err_keys.append(norm)
                        blk = _ErrorBlock(ln, ctx_init)
                        self.last_error_blocks.append(blk)
                        if self.context_lines > 0:
                            self._pending_after.append((blk, self.context_lines))
            elif is_summary_line(cl):
                norm = _norm_error_key(cl)
                if norm not in self._summary_seen:
                    self._summary_seen.add(norm)
                    self.summary_lines.append((ln, clipped))

        self._prev_ctx.append((ln, clipped))

    def sample_text(self) -> str:
        return bytes(self.sample_bytes).decode("utf-8", errors="replace")

    def try_clean_passthrough(self, max_bytes: int, max_lines: int) -> Optional[str]:
        if not self._track_clean:
            return None
        cleaned_text = "\n".join(self._clean_lines) + ("\n" if self._clean_lines else "")
        cleaned_bytes = len(cleaned_text.encode("utf-8", errors="ignore"))
        if not exceeds_limits(cleaned_bytes, len(self._clean_lines), max_bytes, max_lines):
            return cleaned_text
        return None

    def render_compacted(
        self,
        rc: int,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_lines: int = DEFAULT_MAX_LINES,
        spill_path: str = "<spill>",
        orig_bytes: Optional[int] = None,
        allow_clean_passthrough: bool = True,
    ) -> str:
        self.finish()
        eff_orig_bytes = self.orig_bytes if orig_bytes is None else orig_bytes

        if allow_clean_passthrough:
            cleaned = self.try_clean_passthrough(max_bytes, max_lines)
            if cleaned is not None:
                return cleaned

        total_lines = self.total_lines
        header = (
            f"[agy-speed-lab compacted: {total_lines} lines / {format_size(eff_orig_bytes)} | "
            f"exit={rc} | full_log={spill_path}]"
        )

        # Render helper enforcing the strict gap-visibility invariant:
        # ANY discontinuity (next_ln > prev_ln + 1, or missing leading/trailing lines)
        # MUST emit an explicit omission marker with exact 1-indexed line bounds.
        def _render_selected(selected: Dict[int, str], highlighted: Set[int]) -> str:
            parts = [header]
            if total_lines == 0:
                return header + "\n"
            sorted_lns = sorted(selected.keys())
            if not sorted_lns:
                parts.append(_gap_marker(1, total_lines, spill_path))
                return "\n".join(parts) + "\n"

            # Determine contiguous head prefix (1..head_contig_end) and tail suffix (tail_contig_start..total_lines)
            head_contig_end = 0
            for ln in sorted_lns:
                if ln == head_contig_end + 1:
                    head_contig_end = ln
                else:
                    break

            tail_contig_start = total_lines + 1
            for ln in reversed(sorted_lns):
                if ln == tail_contig_start - 1:
                    tail_contig_start = ln
                else:
                    break

            if sorted_lns[0] > 1:
                parts.append(_gap_marker(1, sorted_lns[0] - 1, spill_path))

            prev_ln: Optional[int] = None
            for ln in sorted_lns:
                if prev_ln is not None and ln > prev_ln + 1:
                    parts.append(_gap_marker(prev_ln + 1, ln - 1, spill_path))
                txt = selected[ln]
                in_mid = (ln > head_contig_end) and (ln < tail_contig_start)
                if in_mid or (ln in highlighted and in_mid):
                    parts.append(f"L{ln}: {txt}")
                else:
                    parts.append(txt)
                prev_ln = ln

            if sorted_lns[-1] < total_lines:
                parts.append(_gap_marker(sorted_lns[-1] + 1, total_lines, spill_path))

            return "\n".join(parts) + "\n"

        def _encoded_len(s: str) -> int:
            return len(s.encode("utf-8", errors="ignore"))

        selected: Dict[int, str] = {}
        highlighted: Set[int] = set()

        def _try_add_lines(items: List[Tuple[int, str]], mark_highlight: bool = False) -> bool:
            added_keys = [ln for ln, _ in items if ln not in selected]
            if not added_keys:
                if mark_highlight:
                    for ln, _ in items:
                        highlighted.add(ln)
                return True
            for ln, txt in items:
                if ln not in selected:
                    selected[ln] = txt
            if mark_highlight:
                for ln, _ in items:
                    highlighted.add(ln)
            if _encoded_len(_render_selected(selected, highlighted)) <= max_bytes:
                return True
            for ln in added_keys:
                selected.pop(ln, None)
                if mark_highlight:
                    highlighted.discard(ln)
            return False

        # Priority 1: Interleave first errors + last errors + summaries so both
        # early failures and late failures/summaries are preserved under tight caps.
        ordered_blocks: List[_ErrorBlock] = []
        first_list = list(self.first_error_blocks)
        last_list = list(reversed(self.last_error_blocks))
        seen_core: Set[int] = set()
        max_pair = max(len(first_list), len(last_list))
        for i in range(max_pair):
            if i < len(first_list) and first_list[i].core_ln not in seen_core:
                ordered_blocks.append(first_list[i])
                seen_core.add(first_list[i].core_ln)
            if i < len(last_list) and last_list[i].core_ln not in seen_core:
                ordered_blocks.append(last_list[i])
                seen_core.add(last_list[i].core_ln)

        # First pass: reserve core error lines + summaries if there are many errors,
        # OR add full +/-2 context blocks directly when they fit.
        # Adding core summaries first ensures test summaries never get starved.
        for ln, txt in reversed(self.summary_lines):
            _try_add_lines([(ln, txt)], mark_highlight=True)

        # Add full error blocks (core + +/-2 context); if full block doesn't fit, fall back to core line only.
        for blk in ordered_blocks:
            blk_items = sorted(blk.lines.items(), key=lambda kv: kv[0])
            if not _try_add_lines(blk_items, mark_highlight=True):
                core_txt = blk.lines.get(blk.core_ln)
                if core_txt is not None:
                    _try_add_lines([(blk.core_ln, core_txt)], mark_highlight=True)

        # Priority 2: Fill remaining budget up to max_bytes with contiguous head & tail
        # (~60% tail, ~40% head cadence) so we maximize useful context within 9 KB.
        head_list = list(self.head_lines)
        tail_rev = list(reversed(self.tail_lines))
        h_idx = 0
        t_idx = 0
        head_open = len(head_list) > 0
        tail_open = len(tail_rev) > 0

        # Cadence: 3 tail lines, then 2 head lines, repeating until both stop
        cadence = ("tail", "tail", "head", "tail", "head")
        step = 0
        while head_open or tail_open:
            side = cadence[step % len(cadence)]
            step += 1
            if side == "tail":
                if not tail_open:
                    continue
                if t_idx >= len(tail_rev):
                    tail_open = False
                    continue
                ln, txt = tail_rev[t_idx]
                t_idx += 1
                if not _try_add_lines([(ln, txt)]):
                    tail_open = False
            else:
                if not head_open:
                    continue
                if h_idx >= len(head_list):
                    head_open = False
                    continue
                ln, txt = head_list[h_idx]
                h_idx += 1
                if not _try_add_lines([(ln, txt)]):
                    head_open = False

        out = _render_selected(selected, highlighted)
        out_b = out.encode("utf-8", errors="ignore")
        if len(out_b) <= max_bytes:
            return out

        # Extreme fallback (e.g. tiny max_bytes < header + marker length): hard UTF-8 cap
        return _utf8_slice_head(out_b, max_bytes).decode("utf-8", errors="ignore")


def compact_lines_iter(
    lines_iter: Iterable[str],
    orig_bytes: int,
    rc: int,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    spill_path: str = "<spill>",
    allow_clean_passthrough: bool = True,
) -> str:
    extractor = StreamingExtractor(
        track_clean_lines=allow_clean_passthrough and orig_bytes <= 512 * 1024,
        clean_byte_cap=max(max_bytes * 2, 32 * 1024),
    )
    extractor.feed_text_lines(lines_iter)
    return extractor.render_compacted(
        rc=rc,
        max_bytes=max_bytes,
        max_lines=max_lines,
        spill_path=spill_path,
        orig_bytes=orig_bytes,
        allow_clean_passthrough=allow_clean_passthrough,
    )


def build_compacted_output(
    spill_path: str,
    orig_bytes: int,
    rc: int,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
) -> str:
    # Always pass newline="\n" so carriage-return progress spinners (\r) are NOT split into fake lines
    with open(spill_path, "r", encoding="utf-8", errors="replace", newline="\n") as fh:
        return compact_lines_iter(
            lines_iter=fh,
            orig_bytes=orig_bytes,
            rc=rc,
            max_bytes=max_bytes,
            max_lines=max_lines,
            spill_path=spill_path,
        )


def compact_bytes(
    raw_bytes: bytes,
    rc: int = 0,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    spill_path: str = "<spill>",
    cmd: str = "",
    enabled_classes: Optional[Iterable[str]] = None,
) -> Tuple[str, bool]:
    """In-memory helper for benchmarks and tests. Returns (text, was_compacted)."""
    orig_bytes = len(raw_bytes)
    raw_lines = raw_bytes.count(b"\n")
    if not exceeds_limits(orig_bytes, raw_lines, max_bytes, max_lines):
        return raw_bytes.decode("utf-8", errors="replace"), False

    if enabled_classes is not None:
        sample = raw_bytes[:SAMPLE_CAP_BYTES].decode("utf-8", errors="replace")
        cls = classify_output(sample, cmd=cmd)
        if not should_compact_class(cls, enabled_classes):
            return raw_bytes.decode("utf-8", errors="replace"), False

    extractor = StreamingExtractor(
        track_clean_lines=orig_bytes <= 512 * 1024,
        clean_byte_cap=max(max_bytes * 2, 32 * 1024),
    )
    extractor.feed_bytes(raw_bytes)
    compacted = extractor.render_compacted(
        rc=rc,
        max_bytes=max_bytes,
        max_lines=max_lines,
        spill_path=spill_path,
        orig_bytes=orig_bytes,
        allow_clean_passthrough=True,
    )
    return compacted, True


def extract_cmd_name(cmd: str) -> str:
    """Return a sanitized allowlisted command name or 'other'.

    Skips leading environment variable assignments (KEY=val) and wrapper commands
    (env/command/time/nice) so credentials or private paths are never logged.
    """
    raw = cmd.strip()
    if not raw:
        return "other"
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = os.path.basename(tok)
        if base in _WRAPPER_CMDS:
            idx += 1
            flag_args = _WRAPPER_FLAG_WITH_ARG.get(base, set())
            while idx < len(tokens) and tokens[idx].startswith("-"):
                f = tokens[idx]
                idx += 1
                if f in flag_args and idx < len(tokens):
                    idx += 1
            continue
        cand = base.lower()
        return cand if cand in SAFE_CMD_ALLOWLIST else "other"
    return "other"


def record_stat(
    cmd: str,
    orig_bytes: int,
    out_bytes: int,
    rc: int,
    action: str = "compacted",
    cls: str = "unknown",
) -> None:
    try:
        cache_dir, _, stats_path = get_cache_paths()
        _ensure_private_dir(cache_dir)
        head_tok = extract_cmd_name(cmd)
        native_baseline = min(orig_bytes, NATIVE_TRUNCATION_KEEP_BYTES)
        rec = {
            "ts": int(time.time()),
            "cmd": head_tok[:32],
            "action": action,
            "cls": cls,
            "orig_bytes": orig_bytes,
            "out_bytes": out_bytes,
            "saved_bytes": max(0, orig_bytes - out_bytes),
            "inc_saved_bytes": max(0, native_baseline - out_bytes) if action == "compacted" else 0,
            "rc": rc,
        }
        line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(stats_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        try:
            os.chmod(stats_path, 0o600)
        except OSError:
            pass
    except Exception:
        pass


def _write_stdout_text(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
    sys.stdout.buffer.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description="AGY Speed Lab command output compactor wrapper (v0.2)")
    ap.add_argument("cmd", nargs="?", default=None, help="Plaintext UTF-8 shell command (preferred after '--')")
    ap.add_argument("--b64", default=None, help="Legacy Base64-encoded UTF-8 shell command")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ap.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    ap.add_argument("--live-notice-sec", type=int, default=12)
    ap.add_argument("--spill-ttl-hours", type=int, default=24)
    ap.add_argument(
        "--enabled-classes",
        default=",".join(DEFAULT_ENABLED_CLASSES),
        help="Comma-separated output classes to compact (noisy,diff,structured,unknown) or 'all'",
    )
    args = ap.parse_args()

    if args.cmd is not None:
        orig_cmd = args.cmd
    elif args.b64 is not None:
        try:
            orig_cmd = base64.b64decode(args.b64).decode("utf-8")
        except Exception as exc:
            sys.stderr.write(f"[agy-speed-lab] failed to decode command: {exc}\n")
            return 2
    else:
        sys.stderr.write("[agy-speed-lab] missing command argument (pass '-- <cmd>' or '--b64 <payload>')\n")
        return 2

    enabled_classes = parse_enabled_classes(args.enabled_classes)

    # Stay in caller's process group (no start_new_session=True) so host SIGKILL on the
    # process group terminates child processes too, while forwarding SIGTERM/SIGINT directly.
    proc = subprocess.Popen(
        resolve_shell_argv(orig_cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )

    def _forward_signal(signum, _frame):
        try:
            proc.send_signal(signum)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    signal.signal(signal.SIGTERM, _forward_signal)
    signal.signal(signal.SIGINT, _forward_signal)

    start_ts = time.monotonic()
    mem_chunks: List[bytes] = []
    # Retain raw bytes up to max_bytes even if live_notice spills early, so small-output
    # passthrough never loses data on mid-stream ENOSPC.
    small_raw_buf = bytearray()
    small_raw_capped = False
    orig_bytes = 0
    raw_lines = 0
    spill_path: Optional[str] = None
    spill_fh = None
    spill_failed = False
    spill_write_failed = False
    raw_incomplete = False
    noticed_live = False

    extractor = StreamingExtractor(
        track_clean_lines=True,
        clean_byte_cap=max(args.max_bytes * 2, 32 * 1024),
    )

    def _close_discard_spill(fh_obj, path_str: Optional[str]) -> None:
        if fh_obj is not None:
            try:
                fh_obj.close()
            except OSError:
                pass
        if path_str:
            try:
                os.remove(path_str)
            except OSError:
                pass

    def _try_promote_to_spill(extra_chunk: bytes = b"") -> bool:
        nonlocal spill_path, spill_fh, spill_failed, spill_write_failed
        if spill_failed or spill_fh is not None:
            return spill_fh is not None
        p_new: Optional[str] = None
        fh_new = None
        try:
            p_new, fh_new = open_spill_file(args.spill_ttl_hours)
            for c in mem_chunks:
                fh_new.write(c)
            if extra_chunk:
                fh_new.write(extra_chunk)
            fh_new.flush()
            mem_chunks.clear()
            spill_path = p_new
            spill_fh = fh_new
            return True
        except OSError:
            if fh_new is not None:
                spill_write_failed = True
            _close_discard_spill(fh_new, p_new)
            spill_path = None
            spill_fh = None
            spill_failed = True
            return False

    def _ingest_chunk(chunk: bytes) -> None:
        nonlocal orig_bytes, raw_lines, spill_path, spill_fh, spill_failed, spill_write_failed, raw_incomplete, small_raw_capped
        orig_bytes += len(chunk)
        raw_lines += chunk.count(b"\n")
        extractor.feed_bytes(chunk)

        if not small_raw_capped:
            if len(small_raw_buf) + len(chunk) <= args.max_bytes:
                small_raw_buf.extend(chunk)
            else:
                small_raw_capped = True
                small_raw_buf.clear()

        if spill_fh is not None:
            try:
                spill_fh.write(chunk)
                spill_fh.flush()
                return
            except OSError:
                _close_discard_spill(spill_fh, spill_path)
                spill_fh = None
                spill_path = None
                spill_failed = True
                spill_write_failed = True
                raw_incomplete = True
                mem_chunks.clear()
                return
        if spill_failed:
            if not raw_incomplete and orig_bytes <= MEM_CAP_BYTES:
                mem_chunks.append(chunk)
            else:
                if mem_chunks:
                    mem_chunks.clear()
                raw_incomplete = True
            return
        if orig_bytes > MEM_CAP_BYTES:
            if not _try_promote_to_spill(extra_chunk=chunk):
                mem_chunks.clear()
                raw_incomplete = True
        else:
            mem_chunks.append(chunk)

    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    try:
        os.set_blocking(fd, False)
    except OSError:
        pass

    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)

    child_exited_at: Optional[float] = None
    last_data_after_exit: Optional[float] = None
    DRAIN_MAX_SEC = 0.30
    DRAIN_IDLE_SEC = 0.08

    try:
        while True:
            timeout = 0.05 if child_exited_at is not None else 0.25
            events = sel.select(timeout=timeout)
            got_eof = False
            got_data = False

            if events:
                while True:
                    try:
                        chunk = os.read(fd, 8192)
                    except BlockingIOError:
                        break
                    except OSError:
                        got_eof = True
                        break
                    if not chunk:
                        got_eof = True
                        break
                    got_data = True
                    _ingest_chunk(chunk)

            if got_eof:
                break

            now = time.monotonic()
            if proc.poll() is not None:
                if child_exited_at is None:
                    child_exited_at = now
                    last_data_after_exit = now
                elif got_data:
                    last_data_after_exit = now
                if (now - child_exited_at) >= DRAIN_MAX_SEC or (
                    last_data_after_exit is not None and (now - last_data_after_exit) >= DRAIN_IDLE_SEC
                ):
                    break
            elif (
                not noticed_live
                and args.live_notice_sec > 0
                and (now - start_ts) >= args.live_notice_sec
            ):
                if spill_fh is None and not spill_failed:
                    _try_promote_to_spill()
                if spill_path:
                    live_target = spill_path
                elif spill_write_failed:
                    live_target = WRITE_FAILED_SPILL_MARKER
                else:
                    live_target = READONLY_SPILL_MARKER
                sys.stderr.write(
                    f"[agy-speed-lab] command still running (>{args.live_notice_sec}s); "
                    f"live output: {live_target}\n"
                )
                sys.stderr.flush()
                noticed_live = True
    finally:
        sel.close()
        try:
            proc.stdout.close()
        except OSError:
            pass
        rc = normalize_exit_code(proc.wait())

    extractor.finish()

    if spill_fh is not None:
        try:
            spill_fh.close()
        except OSError:
            _close_discard_spill(None, spill_path)
            spill_path = None
            spill_failed = True
            spill_write_failed = True
            raw_incomplete = True
        spill_fh = None

    # Fast path 1: small output passes through byte-for-byte unchanged (no spill kept)
    if not exceeds_limits(orig_bytes, raw_lines, args.max_bytes, args.max_lines):
        if spill_path:
            try:
                with open(spill_path, "rb") as fh:
                    while True:
                        buf = fh.read(65536)
                        if not buf:
                            break
                        sys.stdout.buffer.write(buf)
                sys.stdout.buffer.flush()
                try:
                    os.remove(spill_path)
                except OSError:
                    pass
                return rc
            except OSError:
                _close_discard_spill(None, spill_path)
                spill_path = None
                # Fall through to small_raw_buf / mem_chunks
        if not small_raw_capped:
            sys.stdout.buffer.write(bytes(small_raw_buf))
            sys.stdout.buffer.flush()
            return rc
        for c in mem_chunks:
            sys.stdout.buffer.write(c)
        sys.stdout.buffer.flush()
        return rc

    # Fast path 2 (v0.2): classify output; non-enabled classes pass through untouched
    # without creating or keeping any spill file.
    cls = classify_output(extractor.sample_text(), cmd=orig_cmd)
    if not should_compact_class(cls, enabled_classes):
        passthrough_ok = False
        if spill_path and not spill_failed:
            try:
                with open(spill_path, "rb") as fh:
                    while True:
                        buf = fh.read(65536)
                        if not buf:
                            break
                        sys.stdout.buffer.write(buf)
                sys.stdout.buffer.flush()
                passthrough_ok = True
            except OSError:
                passthrough_ok = False
                spill_failed = True
                spill_write_failed = True
                raw_incomplete = True
            finally:
                try:
                    os.remove(spill_path)
                except OSError:
                    pass
                spill_path = None
        elif not raw_incomplete and mem_chunks and orig_bytes <= MEM_CAP_BYTES:
            for c in mem_chunks:
                sys.stdout.buffer.write(c)
            sys.stdout.buffer.flush()
            passthrough_ok = True

        if passthrough_ok:
            record_stat(orig_cmd, orig_bytes, orig_bytes, rc, action="passthrough_class", cls=cls)
            return rc
        # If raw bytes are incomplete (mid-stream spill write/read failure or >MEM_CAP_BYTES
        # under read-only), never pass through truncated fragments silently; fall through to
        # the streaming summary with explicit line-number omission markers.

    # Compacted path: persist spill if not yet written
    if spill_path is None and not spill_failed:
        p_new: Optional[str] = None
        fh_new = None
        try:
            p_new, fh_new = open_spill_file(args.spill_ttl_hours)
            for c in mem_chunks:
                fh_new.write(c)
            fh_new.close()
            fh_new = None
            spill_path = p_new
            mem_chunks.clear()
        except OSError:
            if fh_new is not None:
                spill_write_failed = True
            _close_discard_spill(fh_new, p_new)
            spill_path = None
            spill_failed = True

    if spill_path and not spill_failed:
        effective_spill = spill_path
    elif spill_write_failed:
        effective_spill = WRITE_FAILED_SPILL_MARKER
    else:
        effective_spill = READONLY_SPILL_MARKER

    compacted = extractor.render_compacted(
        rc=rc,
        max_bytes=args.max_bytes,
        max_lines=args.max_lines,
        spill_path=effective_spill,
        orig_bytes=orig_bytes,
        allow_clean_passthrough=(not raw_incomplete) and (not spill_failed or orig_bytes <= MEM_CAP_BYTES),
    )

    out_bytes = len(compacted.encode("utf-8", errors="ignore"))
    record_stat(orig_cmd, orig_bytes, out_bytes, rc, action="compacted", cls=cls)
    _write_stdout_text(compacted)
    return rc


if __name__ == "__main__":
    sys.exit(main())
