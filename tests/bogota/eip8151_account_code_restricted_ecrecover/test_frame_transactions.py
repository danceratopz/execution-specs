"""
Tests for ecrecover inside the frames of an
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame transaction under
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151).

The secp256k1 protocol verifier evaluates a proof frame without looking at
the signer's code, while ecrecover in a frame withholds a signer whose code
is not a delegation designation. The sender starts the transaction warm,
and a proof frame leaves its signer cold. A frame that succeeds leaves the
accounts it accessed warm for the frames after it.
"""

from typing import Callable

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountExpectation,
    BlockAccessListExpectation,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    FrameOutcome,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141
from .helpers import (
    INPUT_SIZE,
    OUTPUT_OFFSET,
    SENTINEL,
    fund_signer,
    recover,
    signed_input,
)
from .spec import Spec, ref_spec_8151

REFERENCE_SPEC_GIT_PATH = ref_spec_8151.git_path
REFERENCE_SPEC_VERSION = ref_spec_8151.version

pytestmark = pytest.mark.valid_from("EIP8151")

APPROVE_ALL = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
"""Code of a sender that approves the transaction unconditionally."""


@pytest.mark.parametrize(
    "sender_has_code",
    [
        pytest.param(False, id="empty-code"),
        pytest.param(True, id="contract", marks=pytest.mark.pre_alloc_mutable),
    ],
)
def test_proof_frame_ignores_signer_code(
    state_test: StateTestFiller,
    pre: Alloc,
    sender_has_code: bool,
) -> None:
    """
    Test that the protocol accepts the sender's secp256k1 proof frame
    whatever the sender's code, while ecrecover of the same key in a later
    frame withholds a sender whose code is not a delegation designation.
    """
    sender = pre.fund_eoa(code=APPROVE_ALL if sender_has_code else None)

    # Empty output leaves the sentinel in the output word.
    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(storage.store_next(1, "success"), recover())
        + Op.SSTORE(
            storage.store_next(
                SENTINEL if sender_has_code else int.from_bytes(sender),
                "output",
            ),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(target=probe, data=signed_input(sender)),
        ],
    )

    # The probe's storage shows the transaction was included.
    state_test(pre=pre, post={probe: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_delta,call_succeeds",
    [
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "signer_is_sender",
    [
        pytest.param(True, id="sender"),
        pytest.param(False, id="proof-frame-signer"),
    ],
)
def test_frame_signer_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    signer_is_sender: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that ecrecover in a frame prices the transaction sender's code
    check warm, and a second proof frame's signer cold, even though the
    protocol recovered that signer while evaluating the proof frame. The
    proof frame reads no account: its signer enters the block access list
    only when ecrecover pays for the access.
    """
    sender = pre.fund_eoa()
    proof_signer = pre.fund_eoa()
    signer = sender if signer_is_sender else proof_signer

    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(
                gas=fork.ecrecover_gas(
                    recovered=True, address_warm=signer_is_sender
                )
                + gas_delta
            ),
        ),
        storage=storage.canary(),
    )

    # The probe runs before any frame enters the sender, so only the
    # transaction's initial warm set prices the code check.
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(proof_signer),
            Frame.default(target=probe, data=signed_input(signer)),
            Frame.verify(),
        ],
    )

    proof_signer_read = not signer_is_sender and call_succeeds
    state_test(
        pre=pre,
        post={probe: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                proof_signer: (
                    BalAccountExpectation.empty()
                    if proof_signer_read
                    else None
                )
            }
        ),
    )


@pytest.mark.parametrize(
    "gas_delta,call_succeeds",
    [
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "helper_exit,signer_warm",
    [
        pytest.param(Op.STOP, True, id="helper"),
        # A failed frame leaves the warm set as it found it.
        pytest.param(Op.REVERT(0, 0), False, id="reverted-helper"),
    ],
)
@pytest.mark.parametrize(
    "helper_access",
    [
        pytest.param("balance", id="balance"),
        pytest.param("recovery", id="recovery"),
    ],
)
def test_earlier_frame_warms_signer(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    helper_access: str,
    helper_exit: Bytecode,
    signer_warm: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that a frame which reads a signer's balance or recovers it leaves
    the signer warm for ecrecover in a later frame, and that a frame which
    reverts leaves it cold.
    """
    sender = pre.fund_eoa()
    signer = pre.fund_eoa()

    if helper_access == "balance":
        access = Op.POP(Op.BALANCE(signer))
    elif helper_access == "recovery":
        access = Op.CALLDATACOPY(0, 0, INPUT_SIZE) + Op.POP(recover())
    else:
        raise ValueError(f"unknown helper access: {helper_access}")
    helper = pre.deploy_contract(access + helper_exit)

    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(
                gas=fork.ecrecover_gas(
                    recovered=True, address_warm=signer_warm
                )
                + gas_delta
            ),
        )
        + Op.SSTORE(
            storage.store_next(
                signer if call_succeeds else SENTINEL, "output"
            ),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=storage.canary(),
    )

    # A frame transaction has no access list, so only a frame can warm
    # the signer.
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.default(target=helper, data=signed_input(signer)),
            Frame.default(target=probe, data=signed_input(signer)),
            Frame.verify(),
        ],
    )

    # The helper's read of the signer stays recorded when its frame
    # reverts.
    state_test(
        pre=pre,
        post={probe: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={signer: BalAccountExpectation.empty()}
        ),
    )


@pytest.mark.parametrize(
    "gas_delta,call_succeeds",
    [
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "terminator_exit,signer_warm",
    [
        pytest.param(Op.STOP, True, id="committed"),
        # The frame that recovered the signer succeeded, and the batch
        # then undid it.
        pytest.param(Op.REVERT(0, 0), False, id="unrolled"),
    ],
)
def test_unrolled_batch_leaves_signer_cold(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    terminator_exit: Bytecode,
    signer_warm: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that a signer recovered in a frame of an atomic batch is warm for a
    later frame when the batch commits and cold when it is unrolled, while
    the read stays in the block access list either way.
    """
    sender = pre.fund_eoa()
    signer = pre.fund_eoa()

    recoverer = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE) + Op.POP(recover()) + Op.STOP
    )
    terminator = pre.deploy_contract(terminator_exit)

    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(
                gas=fork.ecrecover_gas(
                    recovered=True, address_warm=signer_warm
                )
                + gas_delta
            ),
        )
        + Op.SSTORE(
            storage.store_next(
                signer if call_succeeds else SENTINEL, "output"
            ),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(
                flags=Spec8141.ATOMIC_BATCH_FLAG,
                target=recoverer,
                data=signed_input(signer),
            ),
            Frame.default(target=terminator),
            Frame.default(target=probe, data=signed_input(signer)),
        ],
    )

    state_test(
        pre=pre,
        post={probe: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={signer: BalAccountExpectation.empty()}
        ),
    )


@pytest.mark.parametrize(
    "gas_limit_delta,frame_succeeds",
    [
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "build_frame",
    [
        pytest.param(Frame.default, id="default-frame"),
        pytest.param(Frame.sender, id="sender-frame"),
    ],
)
def test_frame_targets_ecrecover(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    build_frame: Callable[..., Frame],
    gas_limit_delta: int,
    frame_succeeds: bool,
) -> None:
    """
    Test that a frame whose target is ecrecover pays the recovery of a cold
    signer on top of its entry, warming and reading the signer, and that
    with one gas less it halts before either.
    """
    sender = pre.fund_eoa()
    signer = pre.fund_eoa()

    # A later frame sees the signer warm only if the recovery was paid:
    # one gas less than the cold price recovers a warm signer only. The
    # witness slot starts and stays non-zero, so the probe's frame writes
    # no new state whichever way the call goes.
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            0,
            Op.ADD(
                1,
                recover(
                    gas=fork.ecrecover_gas(recovered=True, address_warm=False)
                    - 1
                ),
            ),
        ),
        storage={0: SENTINEL},
    )
    probe_storage = {0: 2 if frame_succeeds else 1}

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            build_frame(
                target=Spec.ECRECOVER,
                data=signed_input(signer),
                # The precompiles seed the warm set.
                warm=True,
                execution_gas=fork.ecrecover_gas(
                    recovered=True, address_warm=False
                ),
                gas_limit_delta=gas_limit_delta,
                outcome=(
                    FrameOutcome.SUCCESS
                    if frame_succeeds
                    else FrameOutcome.HALT
                ),
            ),
            # Only the frame at ecrecover has its gas pinned.
            Frame.default(
                target=probe, data=signed_input(signer), pin_gas=False
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        post={probe: Account(storage=probe_storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                signer: (
                    BalAccountExpectation.empty() if frame_succeeds else None
                )
            }
        ),
    )


@pytest.mark.parametrize(
    "owner_has_code",
    [
        pytest.param(False, id="balance-only"),
        pytest.param(
            True,
            id="contract",
            marks=[pytest.mark.pre_alloc_mutable, pytest.mark.exception_test],
        ),
    ],
)
def test_verify_frame_recovers_owner(
    state_test: StateTestFiller,
    pre: Alloc,
    owner_has_code: bool,
) -> None:
    """
    Test that a contract sender whose `VERIFY` frame approves only when
    ecrecover returns its owner invalidates the transaction once the
    owner has code that is not a delegation designation.
    """
    owner = fund_signer(pre, has_code=owner_has_code)
    sender = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.POP(recover())
        + Conditional(
            condition=Op.EQ(Op.MLOAD(OUTPUT_OFFSET), owner),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
        balance=10**18,
    )

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(data=signed_input(owner))],
        error=(
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
            if owner_has_code
            else None
        ),
    )

    state_test(
        pre=pre,
        post={sender: Account(nonce=1 if owner_has_code else 2)},
        tx=tx,
    )


@pytest.mark.parametrize(
    "gas_delta,approves",
    [
        pytest.param(0, True, id="exact"),
        pytest.param(
            -1, False, id="minus-one", marks=pytest.mark.exception_test
        ),
    ],
)
@pytest.mark.parametrize(
    "warming_frame",
    [
        pytest.param(False, id="cold-owner"),
        pytest.param(True, id="warming-verify-frame"),
    ],
)
def test_verify_frame_recovery_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    warming_frame: bool,
    gas_delta: int,
    approves: bool,
) -> None:
    """
    Test that ecrecover in a `VERIFY` frame prices the owner cold, and warm
    once an earlier `VERIFY` frame has read the owner's balance: a contract
    sender that forwards one gas less than the price cannot recover its
    owner, which invalidates the transaction.
    """
    owner = pre.fund_eoa()
    sender = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.POP(
            recover(
                gas=fork.ecrecover_gas(
                    recovered=True, address_warm=warming_frame
                )
                + gas_delta
            )
        )
        + Conditional(
            condition=Op.EQ(Op.MLOAD(OUTPUT_OFFSET), owner),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
        balance=10**18,
    )

    # The warming frame only reads the owner and approves nothing.
    warming_frames = []
    if warming_frame:
        warmer = pre.deploy_contract(Op.POP(Op.BALANCE(owner)) + Op.STOP)
        warming_frames.append(
            Frame.verify(flags=Spec8141.APPROVE_NONE, target=warmer)
        )

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[*warming_frames, Frame.verify(data=signed_input(owner))],
        error=(
            None
            if approves
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )

    # Only an approved transaction increments the sender's nonce, and
    # only an included one has a block access list.
    state_test(
        pre=pre,
        post={sender: Account(nonce=2 if approves else 1)},
        tx=tx,
        expected_block_access_list=(
            BlockAccessListExpectation(
                account_expectations={owner: BalAccountExpectation.empty()}
            )
            if approves
            else None
        ),
    )
