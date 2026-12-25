#!/usr/bin/env python3
"""Unified CLI (`agy-speed`) for the `agy-speed-lab` Antigravity plugin (v0.2).

Usage:
  agy-speed status                       Show plugin switches, hooks sync, and compaction stats
  agy-speed on  <flag|all>               Enable a feature flag (or all) and sync rules/hooks
  agy-speed off <flag|all>               Disable a feature flag (or all) and sync rules/hooks
  agy-speed sync                         Regenerate rules/AGENTS.md and sync hooks.json from experiments.json
  agy-speed migrate                      Migrate an older experiments.json schema in place to v0.2 defaults
  agy-speed report [--days N] [--since ISO] [--no-orca] [--json]
                                         Run local transcript latency/cache/compaction replay report
  agy-speed enable-plugin                Run `agy plugin enable agy-speed-lab`
  agy-speed disable-plugin               Run `agy plugin disable agy-speed-lab`
"""
import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict, Tuple

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
PLUGIN_NAME = "agy-speed-lab"
EXPERIMENTS_PATH = os.path.join(PLUGIN_ROOT, "experiments.json")
RULES_PATH = os.path.join(PLUGIN_ROOT, "rules", "AGENTS.md")
HOOKS_PATH = os.path.join(PLUGIN_ROOT, "hooks.json")
BENCHMARKS_DIR = os.path.join(PLUGIN_ROOT, "benchmarks")

GEMINI_CONFIG_PATH = os.path.expanduser("~/.gemini/config/config.json")
AGY_BIN = shutil.which("agy") or (
    os.path.expanduser("~/.local/bin/agy")
    if os.path.exists(os.path.expanduser("~/.local/bin/agy"))
    else "agy"
)
CACHE_DIR = os.path.expanduser(os.environ.get("AGY_SPEED_LAB_CACHE_DIR") or "~/.cache/agy-speed-lab")
COMPACT_STATS = os.path.join(CACHE_DIR, "compact_stats.jsonl")

HOOK_KEY = "agy-command-output-compactor"
DEFAULT_MAX_BYTES = 9216
DEFAULT_MAX_LINES = 0
DEFAULT_ENABLED_CLASSES = ["noisy"]
DEFAULT_HOLDOUT_PCT = 20
NATIVE_TRUNCATION_KEEP_BYTES = 9830

LEGACY_MAX_BYTES = {6144, 16384}
LEGACY_MAX_LINES = {120, 260}

COMPACTOR_V2_DESC = (
    "Class-aware PreToolUse wrapper for run_command: passes <=9KB outputs and non-noisy classes "
    "(diff/structured/unknown) untouched to the host, compacts noisy >9KB build/test logs into "
    "header + buried error blocks (+/-2 context) + tail with explicit line-number gaps, and holds "
    "out 20% of sessions as a native control group."
)
HYGIENE_V2_DESC = (
    "Command output hygiene and parallel read-only tool call guidelines so each call gets its own "
    "~10KB host output budget."
)


def load_experiments(path: str = "") -> Dict[str, Any]:
    target = path or EXPERIMENTS_PATH
    with open(target, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_experiments(data: Dict[str, Any], path: str = "") -> None:
    target = path or EXPERIMENTS_PATH
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, target)


def migrate_experiments_data(data: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Migrate v0.1 experiments.json in place to v0.2 schema while preserving user customizations."""
    out = copy.deepcopy(data) if isinstance(data, dict) else {}
    changed = False

    if out.get("version", 1) < 2:
        out["version"] = 2
        changed = True

    exps = out.setdefault("experiments", {})
    if not isinstance(exps, dict):
        exps = {}
        out["experiments"] = exps
        changed = True

    if "idle_auto_compact" in exps:
        del exps["idle_auto_compact"]
        changed = True

    comp = exps.get("command_output_compactor")
    if isinstance(comp, dict):
        old_mb = comp.get("max_bytes")
        if old_mb is None or old_mb in LEGACY_MAX_BYTES:
            if old_mb != DEFAULT_MAX_BYTES:
                comp["max_bytes"] = DEFAULT_MAX_BYTES
                changed = True
        old_ml = comp.get("max_lines")
        if old_ml is None or old_ml in LEGACY_MAX_LINES:
            if old_ml != DEFAULT_MAX_LINES:
                comp["max_lines"] = DEFAULT_MAX_LINES
                changed = True
        if "enabled_classes" not in comp:
            comp["enabled_classes"] = list(DEFAULT_ENABLED_CLASSES)
            changed = True
        if "holdout_pct" not in comp:
            comp["holdout_pct"] = DEFAULT_HOLDOUT_PCT
            changed = True
        if "extra_skip_prefixes" not in comp:
            comp["extra_skip_prefixes"] = []
            changed = True
        if "extra_skip_substrings" not in comp:
            comp["extra_skip_substrings"] = []
            changed = True
        if comp.get("description") != COMPACTOR_V2_DESC:
            comp["description"] = COMPACTOR_V2_DESC
            changed = True

    hyg = exps.get("output_hygiene_rules")
    if isinstance(hyg, dict) and hyg.get("description") != HYGIENE_V2_DESC:
        hyg["description"] = HYGIENE_V2_DESC
        changed = True

    return out, changed


def migrate_experiments_file(path: str = "") -> bool:
    target = path or EXPERIMENTS_PATH
    data = load_experiments(target)
    migrated, changed = migrate_experiments_data(data)
    if changed:
        save_experiments(migrated, target)
    return changed


def get_master_enabled(config_path: str = "") -> bool:
    cpath = config_path or GEMINI_CONFIG_PATH
    if not os.path.exists(cpath):
        return True
    try:
        with open(cpath, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        entry = (cfg.get("plugins") or {}).get(PLUGIN_NAME)
        if isinstance(entry, dict) and "enabled" in entry:
            return bool(entry["enabled"])
    except Exception:
        pass
    return True


def render_rules(data: Dict[str, Any], rules_path: str = "") -> bool:
    rpath = rules_path or RULES_PATH
    exps = data.get("experiments") or {}
    blocks = []

    comp_cfg = exps.get("command_output_compactor") or {}
    comp_enabled = bool(comp_cfg.get("enabled"))
    max_bytes = int(comp_cfg.get("max_bytes", DEFAULT_MAX_BYTES))
    max_lines = int(comp_cfg.get("max_lines", DEFAULT_MAX_LINES))
    max_kb_str = f"{max_bytes // 1024}" if max_bytes % 1024 == 0 else f"{max_bytes / 1024:.1f}"

    if (exps.get("output_hygiene_rules") or {}).get("enabled"):
        hygiene_lines = [
            "## 1. Command output hygiene and parallel tool calls",
            "- Prefer bounded shell queries (`--limit`, `head -n 40`, `tail -n 60`, `jq -c`, or `grep`) when running verbose diagnostic CLIs (`git log`, `docker logs`, `kubectl`, `npm`, `pytest`).",
            "- Run independent read-only checks as parallel `run_command` calls in the same turn — each call gets its own ~10 KB host output budget; do not stitch unrelated large outputs into a single command with `echo` separators.",
        ]
        if comp_enabled:
            limit_desc = f"`>{max_kb_str} KB` / `>{max_lines}` lines" if max_lines > 0 else f"`>{max_kb_str} KB`"
            hygiene_lines.append(
                f"- When `agy-speed-lab` compacts a noisy command log ({limit_desc}), rely on the extracted error blocks and line-number omission markers first, and only inspect the spill file via targeted line ranges (`StartLine`/`EndLine` or `sed -n`) if deeper context is needed."
            )
        blocks.append("\n".join(hygiene_lines))

    if (exps.get("flash_subagent_offload_rules") or {}).get("enabled"):
        blocks.append(
            "## 2. Offload heavy read-only scans to `Flash` subagents (`>=150k` guard)\n"
            "- Keep architecture decisions, code edits, debugging root-cause analysis, and code reviews on full model depth (`Model: \"inherit\"`).\n"
            "- Whenever main-session context reaches `>=150k` tokens OR a task requires scanning `>=3` large files, logs, docs, or screenshots for fact extraction, delegate the read-only extraction to `invoke_subagent(TypeName=\"research\", Model=\"flash\")` returning a concise (`<=20`-line) text-only summary.\n"
            "- For batch screenshot/UI audits (`>=3` images) or non-pixel-critical screenshots in a `>=150k`-token session, always inspect images inside a `flash` research subagent rather than loading bulk binary media into the main context.\n"
            "- When a long interactive session exceeds `~180k` tokens after completing a milestone, suggest running `/compact` manually while the prompt cache is still warm (`<60m`)."
        )

    os.makedirs(os.path.dirname(rpath), exist_ok=True)
    if not blocks:
        if os.path.exists(rpath):
            os.remove(rpath)
        return False

    header = (
        "---\n"
        "trigger: always_on\n"
        "---\n\n"
        "# AGY Speed Lab — Performance & Token Hygiene Rules (auto-generated)\n\n"
        "> Managed by `experiments.json` via `agy-speed` (`agy-speed on|off|sync`).\n"
        "> Master kill-switch: `agy plugin disable agy-speed-lab`.\n\n"
    )
    with open(rpath, "w", encoding="utf-8") as fh:
        fh.write(header + "\n\n".join(blocks) + "\n")
    return True


def sync_hooks(data: Dict[str, Any], hooks_path: str = "") -> bool:
    hpath = hooks_path or HOOKS_PATH
    exps = data.get("experiments") or {}
    enabled = bool((exps.get("command_output_compactor") or {}).get("enabled"))
    if not os.path.exists(hpath):
        return False
    try:
        with open(hpath, "r", encoding="utf-8") as fh:
            hdata = json.load(fh)
        entry = hdata.get(HOOK_KEY)
        if isinstance(entry, dict):
            entry["enabled"] = enabled
            tmp = hpath + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(hdata, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, hpath)
        return enabled
    except Exception:
        return False


def get_hook_enabled(hooks_path: str = "") -> bool:
    hpath = hooks_path or HOOKS_PATH
    if not os.path.exists(hpath):
        return False
    try:
        with open(hpath, "r", encoding="utf-8") as fh:
            hdata = json.load(fh)
        return bool((hdata.get(HOOK_KEY) or {}).get("enabled"))
    except Exception:
        return False


def read_compactor_savings(stats_path: str = "") -> Dict[str, int]:
    spath = stats_path or COMPACT_STATS
    res = {
        "compacted_cnt": 0,
        "passthrough_class_cnt": 0,
        "orig_bytes": 0,
        "out_bytes": 0,
        "raw_saved_bytes": 0,
        "native_kept_bytes": 0,
        "inc_saved_bytes": 0,
    }
    if not os.path.exists(spath):
        return res
    with open(spath, "r", encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            try:
                r = json.loads(ln)
            except Exception:
                continue
            action = r.get("action", "compacted")
            if action == "passthrough_class":
                res["passthrough_class_cnt"] += 1
                continue
            orig = int(r.get("orig_bytes", 0))
            out = int(r.get("out_bytes", 0))
            native_base = min(orig, NATIVE_TRUNCATION_KEEP_BYTES)
            res["compacted_cnt"] += 1
            res["orig_bytes"] += orig
            res["out_bytes"] += out
            res["raw_saved_bytes"] += max(0, orig - out)
            res["native_kept_bytes"] += native_base
            res["inc_saved_bytes"] += max(0, native_base - out)
    return res


def cmd_status() -> int:
    data = load_experiments()
    master = get_master_enabled()
    hook_on = get_hook_enabled()
    flag_hook = bool(((data.get("experiments") or {}).get("command_output_compactor") or {}).get("enabled"))
    hook_sync = "synced" if hook_on == flag_hook else "OUT OF SYNC (run `agy-speed sync`)"

    print(f"=== Plugin: {PLUGIN_NAME} ===")
    print(f"Master switch (~/.gemini/config/config.json): {'ON' if master else 'OFF (paused)'}")
    print(f"Generated rules (rules/AGENTS.md): {'present' if os.path.exists(RULES_PATH) else 'absent'}")
    print(f"PreToolUse hook (hooks.json): {'ON' if hook_on else 'OFF'} ({hook_sync})")

    print("\nFeature Flags (experiments.json):")
    for k, v in (data.get("experiments") or {}).items():
        st = "ON " if v.get("enabled") else "OFF"
        extra = ""
        if k == "command_output_compactor":
            mb = int(v.get("max_bytes", DEFAULT_MAX_BYTES))
            ml = int(v.get("max_lines", DEFAULT_MAX_LINES))
            kb_s = f"{mb // 1024}KB" if mb % 1024 == 0 else f"{mb / 1024:.1f}KB"
            ml_s = "off" if ml <= 0 else f"<={ml}"
            cls_raw = v.get("enabled_classes", DEFAULT_ENABLED_CLASSES)
            cls_s = ",".join(cls_raw) if isinstance(cls_raw, list) else str(cls_raw)
            ho = int(v.get("holdout_pct", DEFAULT_HOLDOUT_PCT))
            extra = f" [max<={kb_s}, lines={ml_s}, classes={cls_s}, holdout={ho}%]"
        print(f"  [{st}] {k}{extra}")
        if v.get("description"):
            print(f"        {v['description']}")

    st_stats = read_compactor_savings()
    cnt = st_stats["compacted_cnt"]
    pt_cnt = st_stats["passthrough_class_cnt"]
    if cnt or pt_cnt:
        inc_saved = st_stats["inc_saved_bytes"]
        native_base = st_stats["native_kept_bytes"]
        inc_pct = (inc_saved / native_base * 100.0) if native_base else 0.0
        raw_orig = st_stats["orig_bytes"]
        raw_out = st_stats["out_bytes"]
        print(
            f"\nCommand output compactor stats: {cnt} compacted, {pt_cnt} class-passthrough | "
            f"raw {raw_orig / 1024:.1f}KB -> {raw_out / 1024:.1f}KB | "
            f"incremental vs native (~9.6KB cap): {inc_saved / 1024:.1f}KB ({inc_pct:.1f}%, ~{inc_saved // 4:,} tokens)"
        )
    else:
        print("\nCommand output compactor stats: no oversized outputs recorded yet")
    return 0


def cmd_report(extra_args) -> int:
    replay_script = os.path.join(BENCHMARKS_DIR, "replay_local_history.py")
    if not os.path.exists(replay_script):
        print(f"Error: {replay_script} not found.", file=sys.stderr)
        return 1
    cmd = [sys.executable, replay_script] + list(extra_args)
    return subprocess.call(cmd)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="agy-speed", description="Manage the agy-speed-lab Antigravity plugin")
    sub = ap.add_subparsers(dest="command")

    sub.add_parser("status", help="Show switches, hooks sync, and compaction stats")

    p_on = sub.add_parser("on", help="Enable a feature flag or 'all'")
    p_on.add_argument("target", help="Feature flag name or 'all'")

    p_off = sub.add_parser("off", help="Disable a feature flag or 'all'")
    p_off.add_argument("target", help="Feature flag name or 'all'")

    sub.add_parser("sync", help="Regenerate rules/AGENTS.md and sync hooks.json")
    sub.add_parser("migrate", help="Migrate existing experiments.json to v0.2 defaults")
    sub.add_parser("enable-plugin", help="Enable plugin via `agy plugin enable agy-speed-lab`")
    sub.add_parser("disable-plugin", help="Disable plugin via `agy plugin disable agy-speed-lab`")

    p_rep = sub.add_parser("report", help="Run local latency, cache TTL, and compaction replay report")
    p_rep.add_argument("--days", type=int, default=14)
    p_rep.add_argument("--since", default=None)
    p_rep.add_argument("--no-orca", action="store_true", help="Exclude Orca agy-sessions directories")
    p_rep.add_argument("--json", action="store_true")
    p_rep.add_argument("--markdown", action="store_true")

    args = ap.parse_args(argv)
    cmd = args.command or "status"

    if cmd == "status":
        return cmd_status()

    if cmd == "migrate":
        changed = migrate_experiments_file()
        data = load_experiments()
        present = render_rules(data)
        hook_on = sync_hooks(data)
        print(
            f"Migrated experiments.json (changed={changed}); "
            f"synced rules/AGENTS.md (present={present}) and hooks.json (enabled={hook_on})"
        )
        return 0

    if cmd == "sync":
        data = load_experiments()
        present = render_rules(data)
        hook_on = sync_hooks(data)
        print(f"Synced rules/AGENTS.md (present={present}) and hooks.json (enabled={hook_on})")
        return 0

    if cmd == "enable-plugin":
        return subprocess.call([AGY_BIN, "plugin", "enable", PLUGIN_NAME])

    if cmd == "disable-plugin":
        return subprocess.call([AGY_BIN, "plugin", "disable", PLUGIN_NAME])

    if cmd in ("on", "off"):
        val = cmd == "on"
        data = load_experiments()
        exps = data.get("experiments") or {}
        if args.target == "all":
            for v in exps.values():
                v["enabled"] = val
        elif args.target in exps:
            exps[args.target]["enabled"] = val
        else:
            print(f"Unknown flag: {args.target}. Available: {', '.join(exps.keys())}, all", file=sys.stderr)
            return 2
        save_experiments(data)
        present = render_rules(data)
        hook_on = sync_hooks(data)
        print(f"Set {args.target} -> {'ON' if val else 'OFF'} (rules/AGENTS.md present={present}, hook={hook_on})")
        return 0

    if cmd == "report":
        extra = ["--days", str(args.days)]
        if args.since:
            extra += ["--since", args.since]
        if args.no_orca:
            extra.append("--no-orca")
        if args.json:
            extra.append("--json")
        elif args.markdown:
            extra.append("--markdown")
        return cmd_report(extra)

    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
