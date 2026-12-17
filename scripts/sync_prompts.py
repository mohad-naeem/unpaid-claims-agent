"""Save the local prompt files to Langfuse Prompt Management as versions.

For each prompt, compares the local file with the version currently carrying the label.
Creates a new Langfuse version (with that label) only when the text differs, so
re-running is safe and versions mean real changes.

    .venv/bin/python scripts/sync_prompts.py                    # label: production
    .venv/bin/python scripts/sync_prompts.py --label staging    # try a change without affecting runs
    .venv/bin/python scripts/sync_prompts.py --dry-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from claim_agent.observability import langfuse_enabled  # noqa: E402
from claim_agent.prompts import PROMPT_DIR, PROMPTS  # noqa: E402
from payer_sim.simulator import PROMPT_NAME as PAYER_PROMPT_NAME  # noqa: E402
from payer_sim.simulator import PROMPT_PATH as PAYER_PROMPT_PATH  # noqa: E402


def all_prompts() -> list[tuple[str, Path, str]]:
    items = [(name, PROMPT_DIR / filename, "agent") for name, filename in PROMPTS.values()]
    items.append((PAYER_PROMPT_NAME, PAYER_PROMPT_PATH, "payer-simulator"))
    return items


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="production")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not langfuse_enabled():
        print("Langfuse is not configured; nothing to sync.")
        return 1

    from langfuse import get_client

    client = get_client()
    for name, path, role in all_prompts():
        text = path.read_text().strip()
        try:
            current = client.get_prompt(name, label=args.label, type="text", cache_ttl_seconds=0, max_retries=1)
        except Exception:
            current = None  # not in Langfuse yet
        if current is not None and current.prompt.strip() == text:
            print(f"unchanged  {name:26} v{current.version} ({args.label})")
            continue
        if args.dry_run:
            print(f"would push {name:26} from {path.relative_to(ROOT)}")
            continue
        created = client.create_prompt(
            name=name,
            prompt=text,
            labels=[args.label],
            type="text",
            tags=["unpaid-claims-agent", role],
            commit_message=f"sync from {path.relative_to(ROOT)}",
        )
        was = f"v{current.version}" if current is not None else "new"
        print(f"pushed     {name:26} {was} -> v{created.version} ({args.label})")
    client.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
