"""Event logs and filters."""

import asyncio

import pytest
from tempo.constants import PATH_USD

from .utils import TRANSFER_TOPIC, new_account, rpc_result, send_call, transfer_call

pytestmark = pytest.mark.tempo


async def test_transfer_emits_transfer_log(w3, chain_id, funded_account):
    receipt = await send_call(w3, chain_id, funded_account, **transfer_call(new_account().address, 5))
    block = receipt["blockNumber"]
    logs = await w3.eth.get_logs({"fromBlock": block, "toBlock": block, "address": PATH_USD})
    assert any(log["topics"][0] == TRANSFER_TOPIC for log in logs)


async def test_get_logs_over_block_range(w3, chain_id, funded_account):
    first = await send_call(w3, chain_id, funded_account, **transfer_call(new_account().address, 1))
    second = await send_call(w3, chain_id, funded_account, **transfer_call(new_account().address, 2))
    logs = await w3.eth.get_logs(
        {
            "fromBlock": first["blockNumber"],
            "toBlock": second["blockNumber"],
            "address": PATH_USD,
            "topics": [TRANSFER_TOPIC],
        }
    )
    blocks = {log["blockNumber"] for log in logs}
    assert first["blockNumber"] in blocks and second["blockNumber"] in blocks


async def test_block_filter_reports_new_blocks(w3):
    block_filter = await w3.eth.filter("latest")
    await asyncio.sleep(2.5)  # dev block time is 1s
    changes = await w3.eth.get_filter_changes(block_filter.filter_id)
    assert len(changes) >= 1


async def test_log_filter_captures_transfer(w3, chain_id, funded_account):
    log_filter = await w3.eth.filter({"address": PATH_USD, "topics": [TRANSFER_TOPIC]})
    await send_call(w3, chain_id, funded_account, **transfer_call(new_account().address, 7))
    changes = await w3.eth.get_filter_changes(log_filter.filter_id)
    assert len(changes) >= 1
    assert changes[0]["topics"][0] == TRANSFER_TOPIC


async def test_a_log_query_names_at_most_1000_addresses_or_topics_a_position(w3):
    """reth #28985: 1,000 distinct addresses at most, and 1,000 topics in one position."""
    addresses = [f"0x{i:040x}" for i in range(1, 1002)]
    topics = [f"0x{i:064x}" for i in range(1, 1002)]
    latest = {"fromBlock": "latest", "toBlock": "latest"}
    for method, query, message in (
        ("eth_getLogs", latest | {"address": addresses}, "query exceeds max addresses 1000"),
        ("eth_getLogs", latest | {"topics": [None, topics]}, "query exceeds max topics per position 1000"),
        ("eth_newFilter", {"address": addresses}, "query exceeds max addresses 1000"),
    ):
        error = (await w3.provider.make_request(method, [query])).get("error") or {}
        assert (error.get("code"), error.get("message")) == (-32602, message), (method, error)
    assert await rpc_result(w3, "eth_getLogs", [latest | {"address": addresses[:1000] * 2}]) == []
