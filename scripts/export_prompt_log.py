"""Export the prompt log for submission: every prompt typed into Claude Code, in order,
unedited, followed by the agent's own prompts.

Reads Claude Code's raw session logs (~/.claude/projects/<project>/*.jsonl). Your text
is copied exactly as typed, including pasted blocks. Only text Claude Code itself adds
to a message (blocks wrapped in <system-reminder> or IDE context tags) and tool results
are left out, because you did not type them. Use --all-blocks to include those too.

    .venv/bin/python scripts/export_prompt_log.py            # writes prompt_log.md
    .venv/bin/python scripts/export_prompt_log.py out.md --all-blocks
    .venv/bin/python scripts/export_prompt_log.py --session 9218053a   # one session only (id prefix)
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARNESS_BLOCK = re.compile(r"^\s*<(system-reminder|ide_selection|ide_opened_file|command-[a-z-]+)>", re.S)


def project_log_dirs() -> list[Path]:
    base = Path.home() / ".claude" / "projects"
    slug = str(ROOT).replace("/", "-")
    candidates = {slug, slug.replace("-Desktop-", "-desktop-")}
    return [base / c for c in candidates if (base / c).is_dir()]


def user_prompts(all_blocks: bool) -> list[tuple[str, str, str]]:
    rows = []
    for directory in project_log_dirs():
        for path in directory.glob("*.jsonl"):
            for line in path.read_text().splitlines():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg = entry.get("message") or {}
                if entry.get("type") != "user" or msg.get("role") != "user" or entry.get("isMeta"):
                    continue
                content = msg.get("content")
                blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
                if any(b.get("type") == "tool_result" for b in blocks if isinstance(b, dict)):
                    continue
                texts = [
                    b["text"]
                    for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text"
                    and (all_blocks or not HARNESS_BLOCK.match(b["text"]))
                ]
                if texts:
                    rows.append((entry.get("timestamp", ""), path.stem, "\n\n".join(texts)))
    rows.sort(key=lambda r: r[0])
    # The log can hold the same prompt twice (same timestamp and text); keep one copy.
    seen: set[tuple[str, str]] = set()
    unique = []
    for ts, session, text in rows:
        if (ts, text) not in seen:
            seen.add((ts, text))
            unique.append((ts, session, text))
    return unique


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", nargs="?", default=str(ROOT / "prompt_log.md"))
    parser.add_argument("--all-blocks", action="store_true")
    parser.add_argument("--session", action="append", default=[], help="keep only sessions whose id starts with this")
    args = parser.parse_args()

    prompts = user_prompts(args.all_blocks)
    if args.session:
        prompts = [r for r in prompts if any(r[1].startswith(prefix) for prefix in args.session)]
    scope = f"Session {', '.join(args.session)} only. " if args.session else ""
    out = ["# Prompt log", "", f"Exported from the raw Claude Code session logs. {scope}Prompts are verbatim and in order.", ""]
    out.append("## Part 1: prompts given to the coding tool (Claude Code)")
    out.append("")
    for i, (ts, session, text) in enumerate(prompts, 1):
        out += [f"### Prompt {i} ({ts}, session {session[:8]})", "", "````text", text, "````", ""]
    out.append("## Part 2: the agent's own prompts (as used at runtime)")
    out.append("")
    for path in sorted((ROOT / "claim_agent" / "prompts").glob("*.txt")) + [ROOT / "payer_sim" / "payer_rep_v1.txt"]:
        out += [f"### {path.relative_to(ROOT)}", "", "````text", path.read_text().strip(), "````", ""]
    Path(args.output).write_text("\n".join(out))
    print(f"wrote {args.output}: {len(prompts)} prompts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
