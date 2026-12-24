"""The tempo_fundAddress faucet RPC."""

import pytest
from eth_contract.erc20 import ERC20
from tempo.constants import PATH_USD

from .network import FAUCET_AMOUNT
from .utils import fund, new_account

pytestmark = pytest.mark.requires("faucet")


async def test_each_funding_sends_the_faucet_amount(w3):
    """It answers with the hashes of what it sent; a second funding adds to the first."""
    acct = new_account()
    for fundings in (1, 2):
        hashes = await fund(w3, acct.address)
        assert isinstance(hashes, list) and len(hashes) >= 1
        assert await ERC20.fns.balanceOf(acct.address).call(w3, to=PATH_USD) == fundings * FAUCET_AMOUNT
