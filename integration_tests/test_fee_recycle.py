"""A payer that every validator names its fee recipient gets its fees back before NVNM's N1, which the replay
collects and `replay check` allows for, on mainnet's config: no N1, both fee wallets named."""

import functools
import re
from datetime import UTC, datetime, timedelta

import pytest
from eth_contract.erc20 import ERC20
from tempo.constants import PATH_USD

from .abi import FEE, VALIDATOR_CONFIG_V2
from .conftest import supervisord_net
from .replay import BASE_FEE_CAP, BASE_FEE_FLOOR, Node, check, recycle
from .utils import (
    GENESIS_ADMIN,
    PLAIN_CALL_GAS,
    mnemonic_account,
    new_account,
    rpc_all,
    send_call,
    send_calls,
    transfer_call,
    wait_for_block,
)

pytestmark = pytest.mark.tempo

SENDS = 12  # the payer's transfers
LEFT = 4_000  # what a drain leaves it, in millionths of nUSD: a transfer's fee at the cap, and less than SENDS' fees


@pytest.fixture
def recycle_net(request, tmp_path_factory):
    flags = ["--nvnm-hardfork", "baseline", "--fee-devshare", new_account().address]
    flags += ["--fee-buyback", new_account().address]
    yield from supervisord_net(request, tmp_path_factory.mktemp("recycle-net"), 4, patch_genesis_flags=flags)


async def held(w3, account: str, block: int | None = None) -> tuple[int, int]:
    """``account``'s nUSD and what FeeManager holds for it, at ``block`` or the latest."""
    return (
        await ERC20.fns.balanceOf(account).call(w3, to=PATH_USD, block_identifier=block),
        await FEE.fns.collectedFees(account, PATH_USD).call(w3, block_identifier=block),
    )


def looked(net, address: str, per_day: int = 1_000_000, rows: int = 10_000_000) -> tuple[float, list[str], list[str]]:
    """The nUSD `replay check` says a run from ``address`` needs, what it finds wrong with it and the payouts it
    reports: ``rows`` rows, from an hour on at ``per_day`` a day."""
    ramp = f"{datetime.now(UTC) + timedelta(hours=1):%Y-%m-%dT%H:%M:%S}:{per_day}"
    *_, paid, status, problems = check(Node(net.node_rpc_url("node0")), address, ramp, rows, 1.0, None)
    return float(re.search(r", ([\d,.]+) needed", status)[1].replace(",", "")), problems, paid


@pytest.mark.consensus
async def test_a_payer_named_every_fee_recipient_gets_its_fees_back(recycle_net):
    anyone, payer = mnemonic_account(18), new_account()
    async with rpc_all([recycle_net.node_rpc_url(v.moniker) for v in recycle_net.config.validators]) as nodes:
        w3 = nodes[0]
        chain_id = await w3.eth.chain_id
        # Named by nobody, it is short of the week ahead, with a third of that in hand too.
        week, *_ = looked(recycle_net, payer.address)
        await send_call(w3, chain_id, anyone, PATH_USD, ERC20.fns.transfer(payer.address, int(week / 3 * 1e6)).data)
        assert len(looked(recycle_net, payer.address)[1]) == 1

        validators = await VALIDATOR_CONFIG_V2.fns.getActiveValidators().call(w3)
        for named, v in enumerate(validators, 1):  # the validator admin's calls
            await send_call(w3, chain_id, GENESIS_ADMIN, VALIDATOR_CONFIG_V2.fns.setFeeRecipient(v[5], payer.address))
            if 2 * named == len(validators):  # named by half: the last day's rows in full, and half the six before
                assert 0.55 < looked(recycle_net, payer.address)[0] / looked(recycle_net, anyone.address)[0] < 0.6

        last = await w3.eth.block_number
        b0, c0 = await held(w3, payer.address, last)
        for i in range(SENDS):  # through each node in turn: every validator proposes some, even with no pool gossip
            node = nodes[i % len(nodes)]
            await wait_for_block(node, last)  # it takes the nonce from the transfer before
            sent = await send_call(node, chain_id, payer, PATH_USD, ERC20.fns.transfer(new_account().address, 1).data)
            last = sent["blockNumber"]
        await wait_for_block(w3, last)
        b1, c1 = await held(w3, payer.address, last)
        assert c1 - c0 == b0 - b1 - SENDS > 0  # every fee it paid is held for it, none set aside
        day, problems, _ = looked(recycle_net, payer.address)
        assert problems == []  # so a third pays for the busiest day, all it spends before a payout
        # However few days its rows take, the busiest counts in full: here six such days' rows, all due in one.
        assert 5 < looked(recycle_net, payer.address, 24_000_000, 6_000_000)[0] / day < 7

        # Held fees pay for nothing: with less in the wallet than is held for it, a payout is due, and what the
        # drain left does not pay for a day either.
        key, replay = payer.key.hex(), Node(recycle_net.node_rpc_url("node0"))

        def move(amount: int):
            """Sends ``anyone`` nUSD of the payer's, at a fee the little it keeps still pays."""
            fees = {"gas_limit": PLAIN_CALL_GAS, "max_fee_per_gas": BASE_FEE_CAP, "max_priority_fee_per_gas": 0}
            calls = [transfer_call(anyone.address, amount)]
            return send_calls(w3, chain_id=chain_id, private_key=key, calls=calls, **fees)

        assert (await move(b1 - LEFT))["status"] == 1
        _, (_, due), _ = looked(recycle_net, payer.address)
        assert "paid out" in due

        # The replay has its own wallet paid out; the payout's fee is held for it in turn. At the cap the little it
        # has does not pay for one, which the node refuses, so `check` reports one payout alone.
        assert recycle(replay, key, chain_id, PATH_USD, BASE_FEE_CAP) is None
        pay_out = functools.partial(recycle, replay, key, chain_id, PATH_USD, 2 * BASE_FEE_FLOOR)
        b2, c2 = await held(w3, payer.address)
        await w3.eth.wait_for_transaction_receipt(payout := pay_out())
        b3, c3 = await held(w3, payer.address)
        assert b3 + c3 == b2 + c2 and c3 < b3
        assert looked(recycle_net, payer.address)[2] == [f"{c2 / 1e6:,.2f} nUSD of held fees paid out in {payout}"]
        assert pay_out() is None  # nothing is due now
        assert len(looked(recycle_net, payer.address)[1]) == 1  # paid out, it still cannot pay for a day

        # Only a failed write to the anchoring contract stops a run, not another transaction of its key.
        failed = await move(2 * b3)
        assert failed["status"] == 0
        assert replay.check(payer.address, failed["blockNumber"] - 1, failed["blockNumber"]) == failed["blockNumber"]
