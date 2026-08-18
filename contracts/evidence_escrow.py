# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""
EvidenceEscrow — a GenLayer Intelligent Contract primitive.

Two parties (payer, payee) agree on plain-language release criteria and a
public URL where proof of completion will be published. Funds sit in the
contract until validators — not a trusted third party — reach consensus on
whether the evidence at that URL actually satisfies the criteria.

This is deliberately a single-escrow primitive (one deployment = one deal).
A factory contract can deploy many of these; that composition is left to
the integrator, and kept out of this primitive to keep the state machine
easy to audit.

State machine
-------------
AWAITING_FUNDING
    -> (payer calls fund())            -> AWAITING_EVIDENCE

AWAITING_EVIDENCE
    -> (payee calls submit_evidence())  -> EVIDENCE_SUBMITTED
    -> (evidence_deadline passes, payee never submitted)
                                         -> anyone calls claim_timeout_refund() -> REFUNDED

EVIDENCE_SUBMITTED
    -> (anyone calls adjudicate())
         verdict RELEASE  -> PENDING_DISPUTE (challenge window opens)
         verdict REFUND   -> EVIDENCE_REJECTED

EVIDENCE_REJECTED
    -> (payee calls submit_evidence() again, attempts remain, before deadline)
                                         -> EVIDENCE_SUBMITTED
    -> (attempts exhausted OR deadline passed)
                                         -> anyone calls claim_timeout_refund() -> REFUNDED

PENDING_DISPUTE
    -> (dispute window elapses, nobody disputed)
                                         -> anyone calls finalize_release() -> RELEASED
    -> (payer calls dispute() within the window, with counter-evidence)
         re-adjudicated verdict RELEASE -> RELEASED
         re-adjudicated verdict REFUND  -> REFUNDED

RELEASED / REFUNDED are terminal.

Why this needs real consensus (not a thin LLM wrapper)
--------------------------------------------------------
The contract never trusts a single call to a language model. Every verdict
is produced through `gl.eq_principle.prompt_non_comparative`, so each
validator independently fetches the evidence page and independently judges
whether it satisfies the criteria; the transaction only finalizes once
validators agree the leader's verdict meets the stated criteria. The
criteria passed to the equivalence principle are deliberately strict about
output *shape* (must start with RELEASE or REFUND, must cite a concrete
reason grounded in the fetched page) so validators are checking substance,
not rubber-stamping a free-form answer.

The dispute path exists because a single adjudication round, however
well-specified, can be gamed by a payee who controls the URL's content at
call time. Giving the payer one bonded-by-time (not bonded-by-stake, to
keep this primitive simple) window to present counter-evidence and force
re-adjudication is what makes this "evidence-based escrow" rather than
"escrow that trusts whoever calls adjudicate() first".
"""

from genlayer import *
import typing
import collections.abc


STATUS_AWAITING_FUNDING = "AWAITING_FUNDING"
STATUS_AWAITING_EVIDENCE = "AWAITING_EVIDENCE"
STATUS_EVIDENCE_SUBMITTED = "EVIDENCE_SUBMITTED"
STATUS_EVIDENCE_REJECTED = "EVIDENCE_REJECTED"
STATUS_PENDING_DISPUTE = "PENDING_DISPUTE"
STATUS_RELEASED = "RELEASED"
STATUS_REFUNDED = "REFUNDED"

MAX_EVIDENCE_ATTEMPTS = u256(3)


class FundsDeposited(gl.Event):
    def __init__(self, payer: Address, amount: u256, /):
        ...


class EvidenceSubmitted(gl.Event):
    def __init__(self, evidence_url: str, attempt: u256, /):
        ...


class Adjudicated(gl.Event):
    def __init__(self, verdict: str, /):
        ...


class Disputed(gl.Event):
    def __init__(self, counter_evidence_url: str, /):
        ...


class Released(gl.Event):
    def __init__(self, payee: Address, amount: u256, /):
        ...


class Refunded(gl.Event):
    def __init__(self, payer: Address, amount: u256, /):
        ...


class EvidenceEscrow(gl.Contract):
    payer: Address
    payee: Address
    amount: u256
    status: str

    release_criteria: str
    evidence_url: str
    counter_evidence_url: str
    verdict_log: DynArray[str]
    evidence_attempts: u256

    evidence_window_seconds: u256
    evidence_deadline: u256  # unix timestamp, set once funded
    dispute_window_seconds: u256
    dispute_deadline: u256  # unix timestamp, set once adjudication proposes RELEASE

    def __init__(
        self,
        payee: str,
        release_criteria: str,
        evidence_window_seconds: int,
        dispute_window_seconds: int,
    ):
        self.payer = gl.message.sender_address
        self.payee = Address(payee)
        self.amount = u256(0)
        self.status = STATUS_AWAITING_FUNDING

        self.release_criteria = release_criteria
        self.evidence_url = ""
        self.counter_evidence_url = ""
        self.verdict_log = DynArray[str]()
        self.evidence_attempts = u256(0)

        self.evidence_window_seconds = u256(evidence_window_seconds)
        self.evidence_deadline = u256(0)  # set on fund()
        self.dispute_window_seconds = u256(dispute_window_seconds)
        self.dispute_deadline = u256(0)

    # ------------------------------------------------------------------ #
    # Funding
    # ------------------------------------------------------------------ #

    @gl.public.write.payable
    def fund(self) -> None:
        if gl.message.sender_address != self.payer:
            raise gl.vm.UserError("only the payer can fund this escrow")
        if self.status != STATUS_AWAITING_FUNDING:
            raise gl.vm.UserError("escrow already funded")
        if gl.message.value == 0:
            raise gl.vm.UserError("must send a nonzero amount")

        self.amount = u256(gl.message.value)
        now = u256(int(gl.message.datetime.timestamp()))
        self.evidence_deadline = now + self.evidence_window_seconds
        self.status = STATUS_AWAITING_EVIDENCE

        FundsDeposited(self.payer, self.amount).emit()

    # ------------------------------------------------------------------ #
    # Evidence submission
    # ------------------------------------------------------------------ #

    @gl.public.write
    def submit_evidence(self, evidence_url: str) -> None:
        if gl.message.sender_address != self.payee:
            raise gl.vm.UserError("only the payee can submit evidence")
        if self.status not in (STATUS_AWAITING_EVIDENCE, STATUS_EVIDENCE_REJECTED):
            raise gl.vm.UserError("not currently accepting evidence")

        now = u256(int(gl.message.datetime.timestamp()))
        if now > self.evidence_deadline:
            raise gl.vm.UserError("evidence deadline has passed")
        if self.evidence_attempts >= MAX_EVIDENCE_ATTEMPTS:
            raise gl.vm.UserError("no evidence attempts remaining")

        self.evidence_url = evidence_url
        self.evidence_attempts = self.evidence_attempts + u256(1)
        self.status = STATUS_EVIDENCE_SUBMITTED

        EvidenceSubmitted(evidence_url, self.evidence_attempts).emit()

    # ------------------------------------------------------------------ #
    # Adjudication (the core consensus step)
    # ------------------------------------------------------------------ #

    @gl.public.write
    def adjudicate(self) -> str:
        if self.status != STATUS_EVIDENCE_SUBMITTED:
            raise gl.vm.UserError("no submitted evidence awaiting adjudication")

        criteria = self.release_criteria
        url = self.evidence_url

        def get_input() -> str:
            page_text = gl.get_webpage(url, mode="text")
            return (
                f"Escrow release criteria:\n{criteria}\n\n"
                f"Content fetched from the evidence URL ({url}):\n"
                f"{page_text[:6000]}"
            )

        verdict = gl.eq_principle.prompt_non_comparative(
            get_input,
            task=(
                "You are adjudicating a fund release. Decide whether the "
                "fetched page content demonstrates that the release criteria "
                "have been met. Respond in exactly this format: the single "
                "word RELEASE or REFUND, a colon, then one sentence "
                "explaining which specific part of the page content drove "
                "your decision."
            ),
            criteria="""
            The response starts with exactly RELEASE: or REFUND:
            The explanation references concrete content from the fetched page, not generic reasoning
            The explanation logically follows from comparing that content to the stated release criteria
            The response is at most two sentences
            """,
        )

        self.verdict_log.append(verdict)
        Adjudicated(verdict).emit()

        if verdict.strip().upper().startswith("RELEASE"):
            now = u256(int(gl.message.datetime.timestamp()))
            self.dispute_deadline = now + self.dispute_window_seconds
            self.status = STATUS_PENDING_DISPUTE
        else:
            self.status = STATUS_EVIDENCE_REJECTED

        return verdict

    # ------------------------------------------------------------------ #
    # Dispute path
    # ------------------------------------------------------------------ #

    @gl.public.write
    def dispute(self, counter_evidence_url: str) -> str:
        if gl.message.sender_address != self.payer:
            raise gl.vm.UserError("only the payer can dispute")
        if self.status != STATUS_PENDING_DISPUTE:
            raise gl.vm.UserError("nothing pending dispute")

        now = u256(int(gl.message.datetime.timestamp()))
        if now > self.dispute_deadline:
            raise gl.vm.UserError("dispute window has closed")

        self.counter_evidence_url = counter_evidence_url
        Disputed(counter_evidence_url).emit()

        criteria = self.release_criteria
        evidence_url = self.evidence_url

        def get_input() -> str:
            original_page = gl.get_webpage(evidence_url, mode="text")
            counter_page = gl.get_webpage(counter_evidence_url, mode="text")
            return (
                f"Escrow release criteria:\n{criteria}\n\n"
                f"Payee's evidence, fetched from {evidence_url}:\n"
                f"{original_page[:4000]}\n\n"
                f"Payer's counter-evidence, fetched from {counter_evidence_url}:\n"
                f"{counter_page[:4000]}"
            )

        verdict = gl.eq_principle.prompt_non_comparative(
            get_input,
            task=(
                "You are resolving a dispute over a fund release. Weigh the "
                "payee's evidence against the payer's counter-evidence and "
                "the release criteria. Respond in exactly this format: the "
                "single word RELEASE or REFUND, a colon, then one sentence "
                "explaining what in the counter-evidence changed or "
                "confirmed the original verdict."
            ),
            criteria="""
            The response starts with exactly RELEASE: or REFUND:
            The explanation directly compares the two pieces of evidence, not just one
            The explanation logically follows from the release criteria
            The response is at most two sentences
            """,
        )

        self.verdict_log.append(f"DISPUTE: {verdict}")
        Adjudicated(verdict).emit()

        if verdict.strip().upper().startswith("RELEASE"):
            self._release()
        else:
            self._refund()

        return verdict

    @gl.public.write
    def finalize_release(self) -> None:
        if self.status != STATUS_PENDING_DISPUTE:
            raise gl.vm.UserError("nothing pending finalization")

        now = u256(int(gl.message.datetime.timestamp()))
        if now <= self.dispute_deadline:
            raise gl.vm.UserError("dispute window still open")

        self._release()

    # ------------------------------------------------------------------ #
    # Timeout / refund path
    # ------------------------------------------------------------------ #

    @gl.public.write
    def claim_timeout_refund(self) -> None:
        if self.status not in (STATUS_AWAITING_EVIDENCE, STATUS_EVIDENCE_REJECTED):
            raise gl.vm.UserError("escrow is not in a refundable state")

        now = u256(int(gl.message.datetime.timestamp()))
        deadline_passed = now > self.evidence_deadline
        attempts_exhausted = self.evidence_attempts >= MAX_EVIDENCE_ATTEMPTS

        if self.status == STATUS_AWAITING_EVIDENCE and not deadline_passed:
            raise gl.vm.UserError("evidence deadline has not passed yet")
        if self.status == STATUS_EVIDENCE_REJECTED and not (deadline_passed or attempts_exhausted):
            raise gl.vm.UserError("payee may still resubmit evidence")

        self._refund()

    # ------------------------------------------------------------------ #
    # Internal settlement helpers
    # ------------------------------------------------------------------ #

    def _release(self) -> None:
        payout = self.amount
        self.amount = u256(0)
        self.status = STATUS_RELEASED
        gl.ContractAt(self.payee).emit_transfer(value=payout)
        Released(self.payee, payout).emit()

    def _refund(self) -> None:
        payout = self.amount
        self.amount = u256(0)
        self.status = STATUS_REFUNDED
        gl.ContractAt(self.payer).emit_transfer(value=payout)
        Refunded(self.payer, payout).emit()

    # ------------------------------------------------------------------ #
    # Views
    # ------------------------------------------------------------------ #

    @gl.public.view
    def get_status(self) -> str:
        return self.status

    @gl.public.view
    def get_amount(self) -> int:
        return int(self.amount)

    @gl.public.view
    def get_evidence_url(self) -> str:
        return self.evidence_url

    @gl.public.view
    def get_counter_evidence_url(self) -> str:
        return self.counter_evidence_url

    @gl.public.view
    def get_release_criteria(self) -> str:
        return self.release_criteria

    @gl.public.view
    def get_evidence_attempts(self) -> int:
        return int(self.evidence_attempts)

    @gl.public.view
    def get_deadlines(self) -> TreeMap[str, typing.Any]:
        return {
            "evidence_deadline": int(self.evidence_deadline),
            "dispute_deadline": int(self.dispute_deadline),
        }

    @gl.public.view
    def get_verdict_log(self) -> collections.abc.Sequence[str]:
        return self.verdict_log
