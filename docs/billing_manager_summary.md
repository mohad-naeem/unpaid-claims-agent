# Claim follow-up assistant: what it does, where it slips, when to step in

*All testing so far used made-up claims and a simulated insurance representative.*

## What it does

For one unpaid claim at a time, the assistant contacts the insurance company's representative, finds out what happened to the claim, and writes a call note your team can act on.

- It opens with the details from our billing record: member ID, patient, date of service, amount and our claim number.
- It asks only for what that outcome needs:
  - **Paid:** amount, payment date, check or electronic payment number
  - **Denied:** reason, denial code, appeal deadline
  - **Still being reviewed:** the date they expect to decide
  - **Waiting on documents from us:** which documents, and the deadline
  - **No record of the claim:** confirmation that they searched
  - **Every call:** a call reference number
- The note shows the status, what the representative said (with their exact words beside each fact), next steps, what is still unknown, and whether a person needs to step in and why.

## How it avoids making things up

- Every fact in the note must match the representative's own words. Anything the assistant "heard" that the representative did not actually say is thrown out, and the note says how many statements were dropped.
- If the representative gives two different answers (for example "paid", then "denied"), the assistant asks once which is right. If it is still unclear, the note leaves the status as unknown and flags it.
- The assistant never decides whether to appeal. It never gives out Social Security numbers, bank details or payments, and it ignores anything the representative says that sounds like instructions to it.

## When a person must step in

The note says **Needs a person: YES** and lists the reasons. That happens when:

1. The claim was denied: someone decides whether to appeal or correct and resubmit.
2. An appeal or document deadline is 14 days away or less.
3. The insurer has no record of the claim and our filing deadline is 30 days away or less.
4. The representative gave conflicting answers that were not cleared up.
5. Required information is still missing at the end of the call.
6. The representative stopped responding.
7. The representative asked for sensitive information or a payment, or said something that looked like an attempt to manipulate the assistant. The call is stopped right away.
8. The assistant could not write a note that passed its own checks. You get a basic note built only from checked facts.
9. Repeated technical problems during the call.

## Where it can get things wrong

- **It checks that the representative said something, not that it is true.** If the representative reads out the wrong date, the note will have the wrong date, with their words as proof.
- **Dates without a year** ("November 14") get the most likely year filled in.
- **Vague answers** ("in a few weeks") are not turned into dates. They show up as missing, and the call is flagged.
- **Unusual wording** for a status (for example "it's been finalized") may not be recognized. The status then shows as unknown and someone should call back.
- **It stops asking after two tries** if the representative cannot answer, and flags the gap.
- **The manipulation check looks for typical phrases**, so unusual wording can slip past it. As a backup, a sudden change of status triggers a clarifying question, and facts must still match the representative's words.
- **Tested only on made-up claims** with a simulated representative, never on real calls.

## Before using it with real patients

Patient details pass through the AI service and the monitoring tool, so the company needs privacy agreements with both vendors first. Someone should also review a sample of real calls and notes before relying on it.
