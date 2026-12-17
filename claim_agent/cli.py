"""Command line entry point.

    python -m claim_agent.cli --list
    python -m claim_agent.cli CLM-1001                     # LLM-simulated payer
    python -m claim_agent.cli CLM-1001 --behavior contradictory
    python -m claim_agent.cli CLM-1002 --payer human       # you type the payer's replies
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from .config import Settings
from .llm import check_llm_key, make_llm
from .observability import Tracing
from .render import note_markdown
from .runner import InteractiveSession, load_claims, run_follow_up
from .schemas import Turn
from .state import Deps


def _print_turn(turn: Turn) -> None:
    print(f"[{turn.index:02d}] {turn.speaker.value.upper():6} {turn.text}", flush=True)


def main(argv: list[str] | None = None) -> int:
    from payer_sim import BEHAVIORS, make_payer  # the CLI wires the simulator in; the agent never imports it

    parser = argparse.ArgumentParser(description="Unpaid claim follow-up agent")
    parser.add_argument("claim_id", nargs="?")
    parser.add_argument("--list", action="store_true", help="list the test claims")
    parser.add_argument("--payer", choices=["sim", "human"], default="sim")
    parser.add_argument("--behavior", choices=sorted(BEHAVIORS), default="cooperative")
    parser.add_argument("--as-of", help="pretend today is this date (YYYY-MM-DD)")
    args = parser.parse_args(argv)

    claims = load_claims()
    if args.list or not args.claim_id:
        for c in claims.values():
            print(f"{c.claim_id}  {c.payer_name:38} {c.status_on_file}")
        return 0
    claim = claims[args.claim_id]
    settings = Settings.from_env()
    ok, message = check_llm_key(settings.provider)
    if not ok:
        print(message, file=sys.stderr)
        return 2
    print(f"Model: {settings.provider}/{settings.model}", flush=True)
    llm = make_llm(settings)
    as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
    tracing = Tracing.start()
    tracing.extra_tags.append(f"behavior:{args.behavior}")

    if args.payer == "human":
        session = InteractiveSession(claim, Deps(llm=llm, payer=None, settings=settings), as_of=as_of, tracing=tracing)
        message = session.start()
        while message is not None:
            print(f"\nAGENT: {message}")
            reply = input("PAYER (... for no answer)> ")
            message = session.reply("" if reply.strip() == "..." else reply)
        note = session.note
        trace_url = session.trace_url
    else:
        payer = make_payer(
            claim.claim_id, claim.payer_name, args.behavior, model=settings.payer_model, provider=settings.provider,
            thinking_level=settings.thinking_level,
        )
        result = run_follow_up(
            claim,
            Deps(llm=llm, payer=payer, settings=settings),
            as_of=as_of,
            tracing=tracing,
            on_turn=_print_turn,
        )
        note, trace_url = result.note, result.trace_url

    print("\n" + note_markdown(note) if note else "\nNo note produced.")
    if trace_url:
        print(f"\nLangfuse trace: {trace_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
