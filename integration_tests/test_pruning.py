"""Pruned nodes: an RPC with small receipt and lookup windows, and localnets of ``--full`` or ``--minimal``
validators, which stay inside those presets' windows (10,064 and 64,864 blocks)."""

import pytest

from .conftest import supervisord_net
from .network import DEAD_UPSTREAM, PERSISTENCE_THRESHOLD, FollowerNode, dev_node, running, validator_peers
from .utils import funded, new_account, poll_height, rpc, rpc_result, send_call, transfer_call, wait_height

pytestmark = pytest.mark.slow

PRUNE = ["--prune.receipts.distance", "64", "--prune.transaction-lookup.distance", "64"]
# Receipts live in static files, which pruning deletes whole; small files let a short chain lose some.
# The pruner runs as blocks are saved, here as often as reth's default saves them.
SMALL_FILES = ["--static-files.blocks-per-file.receipts", "32", PERSISTENCE_THRESHOLD, "25"]
# The window, a whole file, and the blocks a save batches before the pruner runs.
PAST_WINDOW = 200


async def _transfer(w3, signer) -> tuple[str, int]:
    receipt = await send_call(w3, await w3.eth.chain_id, signer, **transfer_call(new_account().address, 1))
    return receipt["transactionHash"].to_0x_hex(), receipt["blockNumber"]


async def _assert_forgotten(w3, tx_hash: str, block: int) -> None:
    for method, param in [
        ("eth_getTransactionReceipt", tx_hash),
        ("eth_getTransactionByHash", tx_hash),
        ("eth_getBlockReceipts", hex(block)),
    ]:
        assert await rpc_result(w3, method, [param]) is None, method
    logs = await w3.provider.make_request("eth_getLogs", [{"fromBlock": hex(block), "toBlock": hex(block)}])
    assert logs["error"] == {"code": 4444, "message": "pruned history unavailable"}


class TestPrunedRpc:
    async def test_answers_null_past_its_window(self, tmp_path):
        node = dev_node(tmp_path, extra_args=[*PRUNE, *SMALL_FILES])
        with running(node):
            async with rpc(node) as w3:
                signer = await funded(w3)
                old, block = await _transfer(w3, signer)
                wait_height(node.rpc_url, block + PAST_WINDOW)
        # Restarted, so the RPC's caches don't answer what the disk no longer has.
        with running(node):
            async with rpc(node) as w3:
                await _assert_forgotten(w3, old, block)
                # Bodies aren't pruned.
                assert (await rpc_result(w3, "eth_getBlockByNumber", [hex(block), False]))["transactions"] == [old]
                # Sent now: one from before the restart could leave the window while the node comes back.
                recent, _ = await _transfer(w3, signer)
                assert (await rpc_result(w3, "eth_getTransactionReceipt", [recent]))["status"] == "0x1"

    async def test_can_be_switched_on_for_an_archive_datadir(self, tmp_path):
        node = dev_node(tmp_path, extra_args=SMALL_FILES)
        with running(node):
            async with rpc(node) as w3:
                old, block = await _transfer(w3, await funded(w3))
                wait_height(node.rpc_url, block + PAST_WINDOW)
        node.extra_args += PRUNE
        with running(node):
            # The pruner runs as blocks are saved.
            wait_height(node.rpc_url, poll_height(node.rpc_url) + 60)
        with running(node):
            async with rpc(node) as w3:
                await _assert_forgotten(w3, old, block)


@pytest.mark.consensus
class TestPrunedValidators:
    @pytest.fixture(scope="class", params=["--full", "--minimal"])
    @classmethod
    def mode(cls, request) -> str:
        return request.param

    @pytest.fixture(scope="class")
    @classmethod
    def net(cls, request, tmp_path_factory, mode):
        """Four validators that all prune with ``mode``."""
        yield from supervisord_net(request, tmp_path_factory.mktemp(f"pruned{mode}"), 4, patch_node_flags=[mode])

    def test_a_stopped_one_catches_up(self, net):
        node0, node3 = net.node_rpc_url("node0"), net.node_rpc_url("node3")
        assert net.stop_node("node3")
        try:
            missed = wait_height(node0, poll_height(node0) + 30)
        finally:
            assert net.start_node("node3")
        wait_height(node3, missed + 5, timeout=180)

    @pytest.mark.parametrize("live", [True, False], ids=["live-upstream", "dead-upstream"])
    def test_a_pruned_follower_syncs_from_them(self, net, mode, tmp_path, live):
        """With its upstream dead, the backlog can only come from the validators over devp2p."""
        node0 = net.node_rpc_url("node0")
        backlog = wait_height(node0, poll_height(node0) + 20)
        follower = FollowerNode(
            upstream=net.node_ws_url("node0") if live else DEAD_UPSTREAM,
            trusted_peers=validator_peers(net),
            datadir=tmp_path / "follower",
            log_path=tmp_path / "follower.log",
            genesis=net.data_dir / "genesis.json",
            extra_args=[mode],
        )
        with running(follower, timeout=180, want_block=backlog + 5):
            pass
