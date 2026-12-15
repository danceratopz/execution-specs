"""
Tests for ecrecover of an account that
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851)
moves to an ECDSA-disabled delegation, under
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151).

`SETSELFDELEGATE` only records the new indicator, and the account's code
changes when the top-level frame ends. ecrecover reads the account's code,
so it returns the signer until that write and withholds it afterwards,
unless the account vouches for the signature from its delegate code.

An account without code gets the same indicator from the set-delegate
operation of the EIP-8141 default code, written when its frame ends.
"""

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    DelegationDesignation,
    Fork,
    Frame,
    FrameFlag,
    FrameReceipt,
    FrameStatus,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
)

from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from .helpers import (
    INPUT_SIZE,
    SENTINEL,
    VOUCH_ARGS_OFFSET,
    VOUCH_CODE,
    signed_input,
    store_recovery,
    vouch_slot,
    write_vouch,
)
from .spec import ref_spec_8151

REFERENCE_SPEC_GIT_PATH = ref_spec_8151.git_path
REFERENCE_SPEC_VERSION = ref_spec_8151.version

# Both EIPs activate in the same fork.
pytestmark = pytest.mark.valid_from("EIP8151")

LOAD_INPUT = Op.CALLDATACOPY(0, 0, INPUT_SIZE)
"""Copy the ecrecover input that the call data starts with into memory."""

SET_DELEGATE = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
"""Delegate code that runs the instruction with its first call data word."""

DELEGATE_OFFSET = VOUCH_ARGS_OFFSET
"""Memory word, past the input and the output, holding the new delegate."""


def run_instruction(account: Address, new_delegate: Address) -> Bytecode:
    """
    Call `account`, whose delegate code is `SET_DELEGATE`, with
    `new_delegate`, leaving whether the call succeeded on the stack.
    """
    return Op.MSTORE(DELEGATE_OFFSET, new_delegate) + Op.CALL(
        address=account, args_offset=DELEGATE_OFFSET, args_size=32
    )


def default_code_frames(
    fork: Fork, delegate: Address, ending: str
) -> tuple[list[Frame], list[FrameStatus]]:
    """
    Return `SENDER` frames whose first runs the set-delegate operation of
    the default code for `delegate`, and how each ends: the write stays
    when `ending` is `written`. When it is `unrolled`, a second frame of
    the same atomic batch runs `delegate`, which must revert, as the
    sender, and so undoes the write.
    """
    if ending not in ("written", "unrolled"):
        raise ValueError(f"unknown case: {ending}")
    unrolled = ending == "unrolled"
    operation = Frame.sender(
        data=FrameSpec.SET_DELEGATE_SELECTOR + delegate,
        flags=FrameFlag.ATOMIC_BATCH if unrolled else FrameFlag(0),
        # The operation pays for the indicator it writes.
        state_gas_limit=fork.gas_costs().AUTH_BASE,
    )
    if unrolled:
        # Without the indicator this frame would succeed, as a call to
        # an account without code does. An unrolled frame keeps the
        # status it ended with.
        return [operation, Frame.sender()], [
            FrameStatus.SUCCESS,
            FrameStatus.FAILURE,
        ]
    return [operation], [FrameStatus.SUCCESS]


def probe(
    pre: Alloc, output: int | Address, *, label: str
) -> tuple[Address, Account]:
    """
    Return a contract that recovers the input in its call data and stores
    the outcome, and its post-state when ecrecover returns `output`.
    """
    storage = Storage()
    contract = pre.deploy_contract(
        LOAD_INPUT + store_recovery(storage, output, label=label),
        storage=storage.canary(),
    )
    return contract, Account(storage=storage)


def account_after(signer: EOA, delegate: Address, ending: str) -> Account:
    """Return the signer's post-state: the indicator only if written."""
    if ending == "written":
        return Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(delegate)
        )
    return Account(code=b"")


def test_signer_returned_until_the_indicator_is_written(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that ecrecover still returns an account that has run
    `SETSELFDELEGATE`, for as long as the transaction's frame has not ended
    and written the ECDSA-disabled indicator.
    """
    signer = pre.fund_eoa(
        delegation=pre.deploy_contract(SET_DELEGATE),
        delegation_designation=DelegationDesignation.ECDSA_ENABLED,
    )
    new_delegate = pre.deploy_contract(Op.STOP)

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + store_recovery(storage, signer, label="before_instruction")
        + Op.SSTORE(
            storage.store_next(1, "instruction_call"),
            run_instruction(signer, new_delegate),
        )
        + store_recovery(storage, signer, label="after_instruction"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            # The indicator written when the transaction ends shows that
            # the instruction recorded it before the second recovery.
            signer: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
        },
        tx=tx,
    )


def test_signer_withheld_from_the_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that, within one frame transaction, ecrecover returns an account
    in the frame where it runs `SETSELFDELEGATE` and withholds it in the
    next frame, which follows the write of the ECDSA-disabled indicator.
    """
    signer = pre.fund_eoa(
        delegation=pre.deploy_contract(SET_DELEGATE),
        delegation_designation=DelegationDesignation.ECDSA_ENABLED,
    )
    new_delegate = pre.deploy_contract(Op.STOP)
    sender = pre.fund_eoa()

    writing_storage = Storage()
    writing_probe = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(
            writing_storage.store_next(1, "instruction_call"),
            run_instruction(signer, new_delegate),
        )
        + store_recovery(writing_storage, signer, label="before_write"),
        storage=writing_storage.canary(),
    )
    later_storage = Storage()
    later_probe = pre.deploy_contract(
        LOAD_INPUT
        + store_recovery(later_storage, SENTINEL, label="after_write"),
        storage=later_storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(target=writing_probe, data=signed_input(signer)),
            Frame.default(target=later_probe, data=signed_input(signer)),
        ],
    )

    state_test(
        pre=pre,
        post={
            writing_probe: Account(storage=writing_storage),
            later_probe: Account(storage=later_storage),
            signer: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "disabled_in",
    [
        pytest.param(
            "pre_state",
            # On a live network the pre-state's delegation is set by an
            # authorization, which cannot write the ECDSA-disabled
            # designation.
            marks=pytest.mark.execute(
                pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
            ),
        ),
        "earlier_frame",
        "default_code_frame",
    ],
)
def test_disabled_account_vouches_from_delegate_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    disabled_in: str,
) -> None:
    """
    Test that ecrecover withholds an ECDSA-disabled account until its
    delegate code, running as the account, vouches for the signature,
    whether the account starts out disabled or an earlier frame of the
    transaction disables it, with `SETSELFDELEGATE` or, for an account
    without code, with the default code's set-delegate operation.
    """
    vouch_delegate = pre.deploy_contract(VOUCH_CODE)
    if disabled_in == "pre_state":
        signer = pre.fund_eoa(
            delegation=vouch_delegate,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
        )
    elif disabled_in == "earlier_frame":
        signer = pre.fund_eoa(
            delegation=pre.deploy_contract(SET_DELEGATE),
            delegation_designation=DelegationDesignation.ECDSA_ENABLED,
        )
    elif disabled_in == "default_code_frame":
        signer = pre.fund_eoa()
    else:
        raise ValueError(f"unknown case: {disabled_in}")
    slot = vouch_slot(signed_input(signer))

    storage = Storage()
    code = (
        LOAD_INPUT
        + store_recovery(storage, SENTINEL, label="unvouched")
        + Op.SSTORE(
            storage.store_next(1, "vouch_call"), write_vouch(signer, slot)
        )
        + store_recovery(storage, signer, label="vouched")
    )
    caller = pre.deploy_contract(code, storage=storage.canary())

    disabling: list[Frame]
    if disabled_in == "default_code_frame":
        # The account sends the transaction, and its default code writes
        # the indicator that the next frame meets.
        sender = signer
        disabling, _ = default_code_frames(fork, vouch_delegate, "written")
    else:
        sender = pre.fund_eoa()
        # The account runs the instruction, and the end of this frame
        # writes the indicator that the next frame meets.
        disabling = [
            Frame.default(
                target=signer, data=Hash(vouch_delegate, left_padding=True)
            )
        ]
    if disabled_in == "pre_state":
        tx = Transaction(to=caller, data=signed_input(signer), sender=sender)
    else:
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.verify(),
                *disabling,
                # The witnesses are more new slots than a frame's default
                # state gas pays for.
                Frame.default(
                    target=caller,
                    data=signed_input(signer),
                    state_gas_limit=code.state_cost(fork),
                ),
            ],
        )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    vouch_delegate
                )
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize("ending", ["written", "unrolled"])
def test_signer_withheld_after_the_default_code_operation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: str,
) -> None:
    """
    Test that ecrecover returns an account without code in the frame
    before the default code's set-delegate operation and withholds it in
    the frame after the operation wrote the ECDSA-disabled indicator, and
    that it returns the account again once a failed atomic batch has
    undone the write.
    """
    signer = pre.fund_eoa()
    delegate = pre.deploy_contract(Op.REVERT(0, 0))
    frames, statuses = default_code_frames(fork, delegate, ending)
    earlier_probe, earlier = probe(pre, signer, label="before_operation")
    later_probe, later = probe(
        pre,
        SENTINEL if ending == "written" else signer,
        label="after_operation",
    )
    success = FrameStatus.SUCCESS

    tx = Transaction(
        sender=signer,
        frames=[
            Frame.proof(signer),
            Frame.verify(),
            Frame.default(target=earlier_probe, data=signed_input(signer)),
            *frames,
            Frame.default(target=later_probe, data=signed_input(signer)),
        ],
        expected_receipt=TransactionReceipt(
            frame_receipts=[
                FrameReceipt(status=status)
                for status in [success, success, success, *statuses, success]
            ]
        ),
    )

    state_test(
        pre=pre,
        post={
            earlier_probe: earlier,
            later_probe: later,
            signer: account_after(signer, delegate, ending),
        },
        tx=tx,
    )


@pytest.mark.parametrize("ending", ["written", "unrolled"])
def test_signer_withheld_from_the_next_transaction_after_the_default_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: str,
) -> None:
    """
    Test that, in the next transaction of the block, ecrecover withholds
    an account to which the default code's set-delegate operation gave an
    ECDSA-disabled delegation, and returns an account whose operation a
    failed atomic batch undid.
    """
    signer = pre.fund_eoa()
    delegate = pre.deploy_contract(Op.REVERT(0, 0))
    frames, statuses = default_code_frames(fork, delegate, ending)
    later_probe, later = probe(
        pre,
        SENTINEL if ending == "written" else signer,
        label="next_transaction",
    )
    success = FrameStatus.SUCCESS

    disabling = Transaction(
        sender=signer,
        frames=[Frame.proof(signer), Frame.verify(), *frames],
        expected_receipt=TransactionReceipt(
            frame_receipts=[
                FrameReceipt(status=status)
                for status in [success, success, *statuses]
            ]
        ),
    )
    recovering = Transaction(
        to=later_probe, data=signed_input(signer), sender=pre.fund_eoa()
    )

    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[disabling, recovering])],
        post={
            later_probe: later,
            signer: account_after(signer, delegate, ending),
        },
    )
