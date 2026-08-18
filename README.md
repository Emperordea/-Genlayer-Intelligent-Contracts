# EvidenceEscrow

A GenLayer Intelligent Contract primitive: an escrow that releases funds based
on adjudicated proof, not a trusted third party.

## The problem this solves

Traditional escrow needs a human or centralized arbiter to look at evidence
and decide whether a deal's conditions were met — a freelancer's delivered
work, a shipment's proof of delivery, a completed milestone. That arbiter is
a single point of trust and failure.

Traditional smart contract escrow avoids the arbiter but can only check
things that are already on-chain and exactly formatted (a signature, a
token balance, a hash match). It can't look at a webpage, a GitHub commit,
a tracking page, or a delivered document and judge whether it *actually*
satisfies a plain-language condition like "the landing page is live and
includes the client's logo."

`EvidenceEscrow` is built for the space in between: conditions that are
verifiable by looking at public evidence, but not reducible to an exact
on-chain check. GenLayer validators do that look-and-judge step themselves,
independently, and only finalize when they agree — so no single party
(including the payee submitting evidence) decides the outcome.

## How consensus is actually used here

This is the part that matters most for a "primitive," so it's worth being
explicit:

1. **`adjudicate()`** wraps the entire evidence-gathering step —
   `gl.get_webpage(evidence_url)` plus the judgment of whether that content
   satisfies `release_criteria` — inside `gl.eq_principle.prompt_non_comparative`.
   This means every validator fetches the page itself and independently
   forms a verdict; the leader's proposed verdict is only accepted once
   validators agree it's a reasonable read of the same evidence.

2. **The equivalence criteria are shape-and-substance constraints, not a
   rubber stamp.** The `criteria` string passed to the equivalence principle
   requires the response to (a) start with an exact `RELEASE:`/`REFUND:`
   token, (b) cite something concrete from the fetched page, and (c) follow
   logically from the stated release criteria. A validator whose own fetch
   produces a verdict that doesn't meet those criteria votes against the
   leader's proposal — this is what keeps the check from degrading into "the
   LLM said something plausible-sounding."

3. **Deterministic checks stay deterministic.** Deadlines, attempt counts,
   and access control (`only the payer`, `only the payee`) are plain state
   comparisons — no LLM, no equivalence principle, no non-determinism. Only
   the actual evidence judgment goes through consensus. This split is
   deliberate: consensus is expensive and should be reserved for the part of
   the contract that genuinely can't be resolved deterministically.

4. **The dispute path is a second, independently-run consensus round**, not
   a rubber-stamp override. `dispute()` re-runs
   `gl.eq_principle.prompt_non_comparative` with *both* the original evidence
   and the payer's counter-evidence in the prompt, and requires the verdict
   to explicitly compare the two. This means a payee can't win simply by
   being first — a payer who can produce genuine counter-evidence (e.g. "the
   linked deliverable is a broken 404, here's a screenshot hosted at X") can
   force a real re-adjudication.

## Why this is a primitive, not a demo

- It has **no fixed subject matter**. `release_criteria` and `evidence_url`
  are supplied at deployment time in plain language — this is not "was this
  football match won" (a one-off demo), it's the shape of *any* proof-gated
  payment: freelance milestones, bug bounty payouts, delivery confirmations,
  content licensing, grant disbursements, etc.
- It has a **complete, auditable state machine** (see the docstring in
  `evidence_escrow.py`) with explicit terminal states, not just a happy path.
- It handles **the failure modes a one-off demo usually skips**: a payee who
  never submits evidence (timeout refund), a payee who submits weak evidence
  repeatedly (bounded attempts), and a payee who wins adjudication on
  evidence that turns out to be misleading (dispute window).
- It **emits events** at every state transition so front ends and indexers
  can build on it without polling `get_status()`.

## State machine

```
AWAITING_FUNDING
  --fund()--> AWAITING_EVIDENCE

AWAITING_EVIDENCE
  --submit_evidence()--> EVIDENCE_SUBMITTED
  --deadline passed, claim_timeout_refund()--> REFUNDED

EVIDENCE_SUBMITTED
  --adjudicate(), verdict RELEASE--> PENDING_DISPUTE
  --adjudicate(), verdict REFUND--> EVIDENCE_REJECTED

EVIDENCE_REJECTED
  --submit_evidence() again (attempts remain, before deadline)--> EVIDENCE_SUBMITTED
  --attempts exhausted or deadline passed, claim_timeout_refund()--> REFUNDED

PENDING_DISPUTE
  --dispute window elapses, finalize_release()--> RELEASED
  --dispute() within window, re-adjudicated RELEASE--> RELEASED
  --dispute() within window, re-adjudicated REFUND--> REFUNDED
```

`RELEASED` and `REFUNDED` are terminal.

## Method reference

| Method | Caller | Description |
|---|---|---|
| `fund()` *(payable)* | payer | Deposits the escrowed amount, starts the evidence window. |
| `submit_evidence(evidence_url)` | payee | Registers the public URL where proof of completion lives. |
| `adjudicate()` | anyone | Triggers consensus evaluation of the current evidence against the criteria. |
| `dispute(counter_evidence_url)` | payer | Within the dispute window, forces re-adjudication with counter-evidence. |
| `finalize_release()` | anyone | After the dispute window closes with no dispute, releases funds to the payee. |
| `claim_timeout_refund()` | anyone | Refunds the payer if the payee failed to deliver satisfying evidence in time. |
| `get_status()` / `get_amount()` / `get_evidence_url()` / `get_counter_evidence_url()` / `get_release_criteria()` / `get_evidence_attempts()` / `get_deadlines()` / `get_verdict_log()` | anyone (view) | Read current state, including the full history of adjudication verdicts. |

`get_verdict_log()` is worth calling out: every adjudication round — accepted
or rejected — is appended with the model's stated reasoning, so the contract
carries its own audit trail rather than requiring an off-chain indexer to
reconstruct why a decision was made.

## Design decisions and trade-offs

- **One escrow per deployment.** Keeps the state machine small enough to
  read in one sitting and to test exhaustively. A factory contract that
  deploys many `EvidenceEscrow` instances is a natural extension, left out
  on purpose so this primitive stays legible.
- **Time-bounded dispute, not stake-bonded.** A stake-and-slash dispute
  mechanism is more resistant to a well-funded bad actor, but it adds a
  second asset/economic design surface to a primitive whose job is
  demonstrating the evidence-adjudication pattern clearly. Swapping in
  bonded disputes is a reasonable extension for a production fork.
- **Bounded evidence attempts (`MAX_EVIDENCE_ATTEMPTS = 3`).** Without a
  cap, a payee could resubmit indefinitely, exhausting the payer's patience
  as a form of soft griefing. Three attempts balances "genuine mistakes
  happen" against "the payee doesn't get unlimited tries."
- **`gl.message.datetime`, not off-chain timestamps.** Deadlines compare
  against the transaction's own consensus-agreed timestamp, so no oracle or
  external clock dependency is introduced for time logic.

## Example deployment

```python
# Constructor args:
# payee: str                     - address string of the party being paid
# release_criteria: str          - plain-language condition for release
# evidence_window_seconds: int   - how long the payee has to submit evidence
# dispute_window_seconds: int    - how long the payer has to contest a RELEASE verdict

EvidenceEscrow(
    payee="0xPayeeAddressHere",
    release_criteria=(
        "The evidence URL shows a publicly accessible landing page for "
        "'Acme Corp' that includes a working contact form and at least "
        "three product sections."
    ),
    evidence_window_seconds=7 * 24 * 60 * 60,   # 7 days
    dispute_window_seconds=2 * 24 * 60 * 60,    # 2 days
)
```

Then:
1. Payer calls `fund()` with the agreed native-token amount attached.
2. Payee builds the deliverable, publishes it, calls
   `submit_evidence("https://acme-corp-demo.example.com")`.
3. Anyone (typically a keeper, or either party) calls `adjudicate()`.
4. If the verdict is `RELEASE`, the payer has `dispute_window_seconds` to
   call `dispute()` with counter-evidence; otherwise anyone can call
   `finalize_release()` once the window passes.

## Security considerations / known limitations

- **Evidence URL availability at adjudication time is trusted.** If the
  payee controls a URL and changes its content between submission and
  `adjudicate()`, validators only see what's live when they fetch it. This
  is inherent to any evidence-URL-based design (on-chain or off); the
  dispute window is the mitigation, not a full solution. Integrators with
  higher assurance needs should require content-addressed evidence (e.g. an
  IPFS CID) instead of a mutable URL.
- **`adjudicate()` and `finalize_release()` are permissionless by design** —
  this keeps the contract from depending on either party to move the
  process forward, but it also means a third party can trigger adjudication
  at a moment convenient to them. Since the criteria are content-based, not
  timing-based, this is not expected to change the outcome, but integrators
  should be aware of it.
- **This contract does not itself rate-limit `dispute()` re-adjudication
  cost.** In production, wrapping `dispute()` with a small required deposit
  (forfeit on a losing dispute) is a straightforward addition if griefing
  via disputes becomes a concern.

## Files

- `contracts/evidence_escrow.py` — the contract.
- `tests/test_evidence_escrow.py` — test outline covering the full state
  machine, written against the `gltest` framework's conventions. See the
  header comment in that file for how to adapt it to your local GenLayer
  Studio / testnet setup.
