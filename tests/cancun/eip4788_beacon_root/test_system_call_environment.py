"""
Tests the environment of the protocol's system calls, introduced by
[EIP-4788: Beacon block root in the EVM](https://eips.ethereum.org/EIPS/eip-4788)
and used by every later system contract.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Fork,
    Op,
    Storage,
    SystemCallPhase,
    Transaction,
)

from .spec import ref_spec_4788

REFERENCE_SPEC_GIT_PATH = ref_spec_4788.git_path
REFERENCE_SPEC_VERSION = ref_spec_4788.version

# The EIP-6110 deposit contract is a system contract that no system call
# reaches.
DEPOSIT_CONTRACT_ADDRESS = Address(0x00000000219AB540356CBB839CBE05303D7705FA)


@pytest.mark.pre_alloc_mutable
@pytest.mark.valid_from("Cancun")
@pytest.mark.with_all_system_contracts(
    selector=lambda system_contract: (
        system_contract != DEPOSIT_CONTRACT_ADDRESS
    )
)
def test_system_call_gas_price(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    system_contract: Address,
) -> None:
    """
    Test that `GASPRICE` returns zero inside a system call, in a block with
    a non-zero base fee.
    """
    assert (
        fork.system_contract_call_phases()[system_contract]
        is not SystemCallPhase.NONE
    ), "the block makes no system call to this contract"

    storage = Storage()
    # A system call pays no fee, so its gas price is zero, not the base fee.
    code = (
        Op.SSTORE(storage.store_next(0, "gas_price"), Op.GASPRICE)
        + Op.SSTORE(storage.store_next(1, "system_call_ran"), 1)
        + Op.STOP
    )
    pre[system_contract] = Account(
        code=code, nonce=1, storage=storage.canary()
    )

    sender = pre.fund_eoa()
    recipient = pre.fund_eoa(amount=1)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[Transaction(sender=sender, to=recipient, value=1)])
        ],
        post={
            system_contract: Account(storage=storage),
            recipient: Account(balance=2),
        },
    )
