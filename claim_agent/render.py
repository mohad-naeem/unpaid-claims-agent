"""Plain-text rendering of transcripts and call notes for people."""

from __future__ import annotations

from .rules import STATUS_LABELS
from .schemas import FIELD_LABELS, CallNote, FactField, Turn


# What each graph step is doing, in plain words (shown live in the app).
NODE_LABELS: dict[str, str] = {
    "start_call": "Opening the call",
    "payer_respond": "Waiting for the payer's reply",
    "nudge_payer": "Checking the payer is still on the line",
    "screen_reply": "Screening the reply for unsafe content",
    "extract_facts": "Pulling facts out of the reply (AI)",
    "update_ledger": "Checking for conflicting answers",
    "route": "Deciding what to ask next",
    "compose_question": "Writing the next question (AI)",
    "end_call": "Ending the call",
    "assess_outcome": "Applying the escalation rules",
    "draft_note": "Writing the call note (AI)",
    "validate_note": "Checking the note against the transcript",
    "fallback_note": "Building a fallback note from verified facts",
}


def transcript_text(turns: list[Turn]) -> str:
    return "\n".join(f"[{t.index:02d}] {t.speaker.value.upper():6} {t.text}" for t in turns)


def note_markdown(note: CallNote) -> str:
    lines = [
        f"## Call note: {note.claim_id} ({note.payer_name})",
        "",
        f"**Status:** {STATUS_LABELS[note.claim_status]}  ",
        f"**Outcome:** {note.call_outcome.value.replace('_', ' ')}  ",
        f"**Needs a person:** {'YES' if note.escalation_required else 'no'}",
        "",
    ]
    if note.escalation_required:
        lines.append("### Why a person needs to step in")
        lines += [f"- {d}" for d in note.escalation_details]
        lines.append("")
    lines.append("### Summary")
    lines.append(note.summary)
    lines.append("")
    facts = [
        (f, getattr(note, f.value))
        for f in FactField
        if f != FactField.CLAIM_STATUS and note.has_value(f)
    ]
    if facts:
        lines.append("### What the payer told us")
        for field, value in facts:
            shown = ", ".join(value) if isinstance(value, list) else value
            quote = next((e.quote for e in note.evidence if e.field == field), "")
            lines.append(f"- **{FIELD_LABELS[field].capitalize()}:** {shown}  \n  _\"{quote}\"_")
        lines.append("")
    lines.append("### Next steps")
    lines += [f"{i}. {s}" for i, s in enumerate(note.next_steps, 1)]
    if note.missing_information:
        lines.append("")
        lines.append("### Still unknown")
        lines += [f"- {FIELD_LABELS[f]}" for f in note.missing_information]
    if note.unverified_statements_dropped:
        lines.append("")
        lines.append(
            f"_{note.unverified_statements_dropped} statement(s) the AI proposed were dropped because the payer's "
            "words did not support them._"
        )
    lines.append("")
    lines.append(f"_Written by: {note.generated_by} ({note.model}); turns used: {note.agent_turns}_")
    return "\n".join(lines)
