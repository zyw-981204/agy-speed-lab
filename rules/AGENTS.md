---
trigger: always_on
---

# AGY Speed Lab — Performance & Token Hygiene Rules (auto-generated)

> Managed by `experiments.json` via `agy-speed` (`agy-speed on|off|sync`).
> Master kill-switch: `agy plugin disable agy-speed-lab`.

## 1. Command output hygiene and parallel tool calls
- Prefer bounded shell queries (`--limit`, `head -n 40`, `tail -n 60`, `jq -c`, or `grep`) when running verbose diagnostic CLIs (`git log`, `docker logs`, `kubectl`, `npm`, `pytest`).
- Run independent read-only checks as parallel `run_command` calls in the same turn — each call gets its own ~10 KB host output budget; do not stitch unrelated large outputs into a single command with `echo` separators.
- When `agy-speed-lab` compacts a noisy command log (`>9 KB`), rely on the extracted error blocks and line-number omission markers first, and only inspect the spill file via targeted line ranges (`StartLine`/`EndLine` or `sed -n`) if deeper context is needed.

## 2. Offload heavy read-only scans to `Flash` subagents (`>=150k` guard)
- Keep architecture decisions, code edits, debugging root-cause analysis, and code reviews on full model depth (`Model: "inherit"`).
- Whenever main-session context reaches `>=150k` tokens OR a task requires scanning `>=3` large files, logs, docs, or screenshots for fact extraction, delegate the read-only extraction to `invoke_subagent(TypeName="research", Model="flash")` returning a concise (`<=20`-line) text-only summary.
- For batch screenshot/UI audits (`>=3` images) or non-pixel-critical screenshots in a `>=150k`-token session, always inspect images inside a `flash` research subagent rather than loading bulk binary media into the main context.
- When a long interactive session exceeds `~180k` tokens after completing a milestone, suggest running `/compact` manually while the prompt cache is still warm (`<60m`).
