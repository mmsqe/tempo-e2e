"""EVM contract deployment and calls via tempo (0x76) transactions."""

import pytest

from .utils import RETURN_42_INIT, RETURN_42_RUNTIME, deploy_contract

pytestmark = pytest.mark.tempo


async def test_a_deployment_stores_code_that_answers_at_its_own_address(w3, chain_id, funded_account):
    pk = funded_account.key.hex()
    receipt, address = await deploy_contract(w3, chain_id=chain_id, private_key=pk, bytecode=RETURN_42_INIT)
    assert receipt["status"] == 1
    assert await w3.eth.get_code(address) == RETURN_42_RUNTIME
    assert int((await w3.eth.call({"to": address, "data": "0x"})).hex(), 16) == 42

    _, again = await deploy_contract(w3, chain_id=chain_id, private_key=pk, bytecode=RETURN_42_INIT)
    assert again != address
