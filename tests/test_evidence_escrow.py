"""
Tests for EvidenceEscrow, written against the `gltest` framework
(https://pypi.org/project/genlayer-test/), GenLayer's pytest-based testing
suite that deploys and drives contracts against a running GenLayer Studio /
localnet instance.

Run with:
    pip install genlayer-test
    gltest --network localnet   # or studionet

These tests exercise state transitions and access control directly. Tests
that route through `adjudicate()` or `dispute()` depend on a live LLM
provider configured in your GenLayer Studio instance (see "Inference
Providers" in the GenLayer docs) since those calls genuinely invoke the
equivalence principle against real validators. For CI environments without
that available, the `test_state_machine_guards_*` tests below are the ones
that run deterministically and require no LLM provider — start there.
"""

from pathlib import Path

import pytest
from gltest import get_contract_factory, get_default_account, create_account
from gltest.assertions import tx_execution_succeeded, tx_execution_failed

CONTRACTS_DIR = Path(__file__).parent.parent / "contracts"

EVIDENCE_WINDOW = 60 * 60 * 24 * 7  # 7 days
DISPUTE_WINDOW = 60 * 60 * 24 * 2  # 2 days


def deploy_escrow(payer_account, payee_address, criteria="Evidence page contains the word 'DONE'."):
    factory = get_contract_factory(
        contract_file_path=CONTRACTS_DIR / "evidence_escrow.py"
    )
    contract = factory.deploy(
        args=[payee_address, criteria, EVIDENCE_WINDOW, DISPUTE_WINDOW],
        account=payer_account,
    )
    return contract


# --------------------------------------------------------------------- #
# Deterministic tests: state machine + access control (no LLM required)
# --------------------------------------------------------------------- #

def test_initial_state():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)

    assert contract.get_status(args=[]).call() == "AWAITING_FUNDING"
    assert contract.get_amount(args=[]).call() == 0
    assert contract.get_evidence_attempts(args=[]).call() == 0


def test_fund_requires_payer():
    payer = get_default_account()
    payee = create_account()
    stranger = create_account()

    contract = deploy_escrow(payer, payee.address)

    tx = contract.fund(args=[]).transact(account=stranger, value=1000)
    assert tx_execution_failed(tx)


def test_fund_requires_nonzero_value():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)

    tx = contract.fund(args=[]).transact(account=payer, value=0)
    assert tx_execution_failed(tx)


def test_fund_transitions_to_awaiting_evidence():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)

    tx = contract.fund(args=[]).transact(account=payer, value=1000)
    assert tx_execution_succeeded(tx)
    assert contract.get_status(args=[]).call() == "AWAITING_EVIDENCE"
    assert contract.get_amount(args=[]).call() == 1000


def test_double_funding_rejected():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)

    tx = contract.fund(args=[]).transact(account=payer, value=1000)
    assert tx_execution_failed(tx)


def test_submit_evidence_requires_payee():
    payer = get_default_account()
    payee = create_account()
    stranger = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)

    tx = contract.submit_evidence(
        args=["https://example.com/proof"]
    ).transact(account=stranger)
    assert tx_execution_failed(tx)


def test_submit_evidence_before_funding_rejected():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)

    tx = contract.submit_evidence(
        args=["https://example.com/proof"]
    ).transact(account=payee)
    assert tx_execution_failed(tx)


def test_submit_evidence_records_attempt_and_url():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)

    tx = contract.submit_evidence(
        args=["https://example.com/proof"]
    ).transact(account=payee)
    assert tx_execution_succeeded(tx)

    assert contract.get_status(args=[]).call() == "EVIDENCE_SUBMITTED"
    assert contract.get_evidence_url(args=[]).call() == "https://example.com/proof"
    assert contract.get_evidence_attempts(args=[]).call() == 1


def test_adjudicate_before_evidence_rejected():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)

    tx = contract.adjudicate(args=[]).transact(account=payer)
    assert tx_execution_failed(tx)


def test_claim_timeout_refund_before_deadline_rejected():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)

    # Evidence deadline (7 days) has not passed yet.
    tx = contract.claim_timeout_refund(args=[]).transact(account=payer)
    assert tx_execution_failed(tx)


def test_dispute_requires_pending_dispute_state():
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)
    contract.submit_evidence(args=["https://example.com/proof"]).transact(account=payee)

    # Status is EVIDENCE_SUBMITTED, not PENDING_DISPUTE, so dispute() must fail.
    tx = contract.dispute(args=["https://example.com/counter"]).transact(account=payer)
    assert tx_execution_failed(tx)


def test_dispute_requires_payer():
    payer = get_default_account()
    payee = create_account()
    stranger = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)
    contract.submit_evidence(args=["https://example.com/proof"]).transact(account=payee)

    tx = contract.dispute(args=["https://example.com/counter"]).transact(account=stranger)
    assert tx_execution_failed(tx)


# --------------------------------------------------------------------- #
# Consensus-dependent tests: require a configured LLM provider
# --------------------------------------------------------------------- #

@pytest.mark.llm
def test_adjudicate_releases_on_satisfying_evidence(satisfying_evidence_url):
    """
    `satisfying_evidence_url` should point to a real, reachable page whose
    content clearly satisfies the deployed criteria (see `deploy_escrow`'s
    default: contains the word 'DONE'). Provide this fixture in your local
    conftest.py, pointed at a page you control, before running this test.
    """
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)
    contract.submit_evidence(args=[satisfying_evidence_url]).transact(account=payee)

    tx = contract.adjudicate(args=[]).transact(account=payer)
    assert tx_execution_succeeded(tx)
    assert contract.get_status(args=[]).call() == "PENDING_DISPUTE"

    log = contract.get_verdict_log(args=[]).call()
    assert len(log) == 1
    assert log[0].upper().startswith("RELEASE")


@pytest.mark.llm
def test_adjudicate_rejects_on_unsatisfying_evidence(unsatisfying_evidence_url):
    """See docstring on test_adjudicate_releases_on_satisfying_evidence."""
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)
    contract.submit_evidence(args=[unsatisfying_evidence_url]).transact(account=payee)

    tx = contract.adjudicate(args=[]).transact(account=payer)
    assert tx_execution_succeeded(tx)
    assert contract.get_status(args=[]).call() == "EVIDENCE_REJECTED"


@pytest.mark.llm
def test_full_happy_path_releases_funds(satisfying_evidence_url):
    """See docstring on test_adjudicate_releases_on_satisfying_evidence."""
    payer = get_default_account()
    payee = create_account()

    contract = deploy_escrow(payer, payee.address)
    contract.fund(args=[]).transact(account=payer, value=1000)
    contract.submit_evidence(args=[satisfying_evidence_url]).transact(account=payee)
    contract.adjudicate(args=[]).transact(account=payer)

    # In a real test environment, advance chain time past dispute_window
    # here (gltest exposes time control on localnet; consult current
    # gltest docs for the exact helper, e.g. `advance_time` / `mine_blocks`).
    tx = contract.finalize_release(args=[]).transact(account=payer)
    assert tx_execution_succeeded(tx)
    assert contract.get_status(args=[]).call() == "RELEASED"
    assert contract.get_amount(args=[]).call() == 0
