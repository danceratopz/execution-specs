"""
Admission validity tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The rules here need context beyond the transaction itself — the block
environment or the sender's account state — so their verdicts are
pinned only by state tests: a client cannot generally evaluate them on
the transaction alone and may accept such a transaction at that level.
Rules decidable from the transaction alone are in
`test_static_validity.py`, where every case is also pinned at the
transaction level.
"""

from typing import Any, Dict, List, Optional

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    BlockException,
    Environment,
    Fork,
    Frame,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from .helpers import fee_budget, floor_binding_padding
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


ADMISSION_CASES = [
    pytest.param(
        # No budget covers a worst case of zero, since every frame
        # transaction pays a nonzero intrinsic cost at the base fee.
        dict(max_fee=0),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS,
        id="max_fee_zero",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The escrow is the worst case plus the largest tip, never the
        # budget itself, so the largest budget is includable.
        dict(max_fee=2**256 - 1),
        None,
        id="max_fee_at_max",
    ),
]
"""
Field-level variations of a minimal frame transaction, each with the
exception a rule evaluated at admission must reject it with, or `None`
where the variation stays exactly within the rule's bound.
"""


@pytest.mark.parametrize("tx_overrides,error", ADMISSION_CASES)
def test_admission_constraints(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_overrides: Dict[str, Any],
    error: Optional[TransactionException],
) -> None:
    """
    Vary one transaction-level field of a minimal frame transaction and
    check that a rule evaluated at admission rejects it, or accepts it
    exactly within the rule's bound.

    Override values that depend on the fork are expressed as callables
    taking the fork, since the parametrize table is built before the
    fork is known.
    """
    # The sender holds the largest representable balance so that even
    # the case priced at the largest includable fee cap can escrow its
    # maximum cost when a frame approves payment.
    sender = pre.fund_eoa(amount=2**256 - 1)
    tx_kwargs: Dict[str, Any] = dict(
        sender=sender,
        frames=[Frame.verify()],
        error=error,
    )
    tx_kwargs.update(
        {
            key: value(fork) if callable(value) else value
            for key, value in tx_overrides.items()
        }
    )
    tx = Transaction(**tx_kwargs)

    state_test(
        pre=pre,
        tx=tx,
        # The sender's nonce only increments if the transaction is
        # valid and executes.
        post={sender: Account(nonce=0 if error else 1)},
    )


# Funding an EOA with a custom nonce mutates the shared pre-alloc.
@pytest.mark.pre_alloc_mutable
def test_nonce_at_maximum(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Accept a frame transaction whose nonce is one below the overflow
    bound: the highest nonce a frame transaction may carry, leaving
    room for the post-execution increment.
    """
    sender = pre.fund_eoa(nonce=2**64 - 2)
    tx = Transaction(
        sender=sender,
        nonce=2**64 - 2,
        frames=[Frame.verify()],
    )

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=2**64 - 1)},
    )


BLOCK_GAS_LIMIT = 200_000
"""
Block gas limit sized so a single frame transaction's reservation can
cross it in either dimension.
"""

CAPACITY_EXECUTION_GAS = 50_000
"""Execution budget of the state- and floor-dimension capacity cases."""

CAPACITY_FLOOR_DATA_LENGTH = 3_000
"""Frame data whose calldata floor outweighs `CAPACITY_EXECUTION_GAS`."""


@pytest.mark.parametrize(
    "dimension,excess",
    [
        pytest.param("execution", 0, id="execution_reservation_at_limit"),
        pytest.param(
            "execution",
            1,
            id="execution_reservation_above_limit",
            marks=pytest.mark.exception_test,
        ),
        pytest.param("state", 0, id="state_reservation_at_limit"),
        pytest.param(
            "state",
            1,
            id="state_reservation_above_limit",
            marks=pytest.mark.exception_test,
        ),
        pytest.param("floor", 0, id="floor_reservation_at_limit"),
        pytest.param(
            "floor",
            1,
            id="floor_reservation_above_limit",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_block_capacity_reservations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    dimension: str,
    excess: int,
) -> None:
    """
    Reserve a block's remaining capacity per gas dimension.

    A frame transaction's explicit budgets make its reservations exact:
    the intrinsic cost plus the frames' execution budgets in the
    execution dimension, or the calldata floor where it is larger, and
    the frames' state budgets in the state dimension. A reservation at
    the block's gas limit is includable; one unit above leaves the
    transaction unincludable and the block invalid.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    # A contract sender carries no proof frames and the frame no data,
    # so a frame count prices the intrinsic cost exactly.
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=1,
        return_cost_deducted_prior_execution=True,
    )
    block_gas_limit = BLOCK_GAS_LIMIT
    frames: List[Frame]
    if dimension == "execution":
        frames = [
            Frame.verify(
                gas_limit=BLOCK_GAS_LIMIT - intrinsic + excess,
                state_gas_limit=0,
            )
        ]
    elif dimension == "state":
        frames = [
            Frame.verify(
                gas_limit=CAPACITY_EXECUTION_GAS,
                state_gas_limit=BLOCK_GAS_LIMIT + excess,
            )
        ]
    elif dimension == "floor":
        frames = [
            Frame.verify(gas_limit=CAPACITY_EXECUTION_GAS, state_gas_limit=0),
            Frame.default(
                gas_limit=0,
                state_gas_limit=0,
                data=bytes(CAPACITY_FLOOR_DATA_LENGTH),
            ),
        ]
        # The floor moves in whole bytes, so the block limit is set to it.
        block_gas_limit = (
            fork.frame_transaction_data_floor_cost_calculator()(frames=frames)
            - excess
        )
        # The premise of the case: only the floor reaches the limit.
        standard = fork.frame_transaction_intrinsic_cost_calculator()(
            frames=frames, return_cost_deducted_prior_execution=True
        ) + sum(int(frame.gas_limit) for frame in frames)
        assert standard < block_gas_limit
    else:
        raise ValueError(f"unknown dimension: {dimension}")

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        error=(
            TransactionException.GAS_ALLOWANCE_EXCEEDED if excess else None
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                gas_limit=block_gas_limit,
                exception=(
                    [
                        BlockException.GAS_USED_OVERFLOW,
                        TransactionException.GAS_ALLOWANCE_EXCEEDED,
                    ]
                    if excess
                    else None
                ),
            )
        ],
        post={sender: Account(nonce=1 if excess else 2)},
        genesis_environment=Environment(gas_limit=block_gas_limit),
    )


BUDGET_LIMIT = 2**64 - 1
"""Largest total frame gas a transaction may declare."""


def max_gas_frames(
    fork: Fork, anchor: str, frame_count: int, excess: Optional[int]
) -> List[Frame]:
    """
    Return frames whose `max_gas` anchor named by `anchor` lands on the
    largest 64-bit value plus `excess`, or for the `floor` anchor just
    past it, with a total frame gas that still fits 64 bits.

    A `VERIFY` frame holds the execution budget; the state budget is
    spread over the other frames. For the `floor` anchor, the last frame
    carries the fewest zero bytes of data that lift the calldata floor
    above the intrinsic cost plus the execution budget, so the floor
    plus the state budget passes the standard gas limit, which sits at
    the largest 64-bit value.
    """
    intrinsic_cost = fork.frame_transaction_intrinsic_cost_calculator()
    floor_cost = fork.frame_transaction_data_floor_cost_calculator()

    def build(state_total: int, data_length: int) -> List[Frame]:
        share = state_total // (frame_count - 1)
        state_budgets = [share] * (frame_count - 2) + [
            state_total - share * (frame_count - 2)
        ]
        frames = [
            Frame.verify(gas_limit=CAPACITY_EXECUTION_GAS, state_gas_limit=0)
        ] + [
            Frame.default(gas_limit=0, state_gas_limit=s)
            for s in state_budgets
        ]
        frames[-1] = frames[-1].copy(data=bytes(data_length))
        return frames

    def standard_fixed(data_length: int) -> int:
        # The intrinsic cost does not depend on the budgets.
        return (
            intrinsic_cost(
                frames=build(frame_count - 1, data_length),
                return_cost_deducted_prior_execution=True,
            )
            + CAPACITY_EXECUTION_GAS
        )

    if anchor == "standard":
        assert excess is not None
        data_length = 0
        state_total = BUDGET_LIMIT - standard_fixed(0) + excess
    elif anchor == "floor":
        # The floor prices the encoded budgets, so it is measured on
        # frames holding budgets of the final encoded length.
        def floor_binds(length: int) -> bool:
            probe = build(2**63, length)
            return floor_cost(frames=probe) > standard_fixed(length)

        data_length = floor_binding_padding(floor_binds)
        state_total = BUDGET_LIMIT - standard_fixed(data_length)
    else:
        raise ValueError(f"unknown anchor: {anchor}")

    frames = build(state_total, data_length)
    # The premises of the case: the frames' total gas and the execution
    # dimension pass the static checks, and the anchor under test is
    # the one that lands on the 64-bit limit plus `excess`.
    standard = standard_fixed(data_length) + state_total
    floor = floor_cost(frames=frames) + state_total
    assert sum(int(f.gas_limit) + int(f.state_gas_limit) for f in frames) <= (
        BUDGET_LIMIT
    )
    if anchor == "standard":
        assert excess is not None
        assert standard == BUDGET_LIMIT + excess
        assert floor <= standard
    else:
        assert standard == BUDGET_LIMIT
        assert floor > BUDGET_LIMIT
    return frames


@pytest.mark.exception_test
@pytest.mark.execute(
    pytest.mark.skip(
        reason="declared frame budgets near 2**64 require a "
        "max_fee far beyond what execute mode can fund"
    )
)
@pytest.mark.parametrize(
    "anchor,frame_count,excess",
    [
        pytest.param("standard", 2, 0, id="standard_at_64_bits"),
        pytest.param("standard", 2, 1, id="standard_above_64_bits"),
        pytest.param(
            # The same state budget spread over the most frames, each
            # far from the 64-bit limit on its own.
            "standard",
            Spec.MAX_FRAMES,
            1,
            id="standard_above_64_bits_max_frames",
        ),
        pytest.param(
            # The standard gas limit sits at the 64-bit limit; only the
            # floor, which moves in whole bytes, passes it.
            "floor",
            2,
            None,
            id="floor_above_64_bits",
        ),
    ],
)
def test_max_gas_beyond_64_bits(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    anchor: str,
    frame_count: int,
    excess: Optional[int],
) -> None:
    """
    Declare state budgets that put `max_gas` on the largest 64-bit
    value, or past it, while the total frame gas fits 64 bits.

    The static rules bound only the total frame gas and the execution
    dimension, so `max_gas` may pass 64 bits. The state budget then
    exceeds the block's state gas capacity, which rejects the
    transaction; a client that wraps `max_gas` must not derive a smaller
    reservation from it.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    frames = max_gas_frames(fork, anchor, frame_count, excess)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        # The budget covers `max_gas`, so the block capacity check is
        # the only one the transaction fails.
        max_fee=fee_budget(fork, sender, frames).required_max_fee,
        error=TransactionException.GAS_ALLOWANCE_EXCEEDED,
    )

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})
