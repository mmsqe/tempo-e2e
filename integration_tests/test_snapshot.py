"""Snapshots: `tempo snapshot-manifest` archives a stopped node, `tempo download` restores it.

Consensus state is always packaged (#9526), so a follower's datadir can be archived and a dev node's, which
holds no finalizations, cannot.
"""

import functools
import json
import re
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from web3 import Web3

from .network import FollowerNode, dev_node, free_port, node_log, resolve_tempo_bin, run_binary, running
from .utils import poll_height

pytestmark = [pytest.mark.tempo, pytest.mark.slow]


def _snapshot(datadir: Path, archives: Path, chain_id: int, *args: str) -> dict:
    """Archive a stopped node's datadir; return the manifest."""
    run_binary(
        resolve_tempo_bin(),
        "snapshot-manifest",
        *("--source-datadir", str(datadir), "--output-dir", str(archives)),
        *("--chain-id", str(chain_id)),  # reth's default is 1
        *args,
    )
    return json.loads((archives / "manifest.json").read_text())


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def _download(archives: Path, datadir: Path, genesis: Path, *args: str) -> None:
    """Serve `archives` over HTTP and download them into `datadir`."""
    handler = functools.partial(_QuietHandler, directory=str(archives))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run_binary(
                resolve_tempo_bin(),
                "download",
                *("--chain", str(genesis), "--datadir", str(datadir)),
                *("--manifest-url", f"http://127.0.0.1:{server.server_port}/manifest.json"),
                "--archive",  # every component, no interactive picker
                *args,
            )
        finally:
            server.shutdown()


def test_a_dev_node_cannot_be_archived(tmp_path):
    """Not with ``--skip-consensus`` either, which is ignored now."""
    node = dev_node(tmp_path)
    with running(node, want_block=3):
        pass

    with pytest.raises(RuntimeError, match="no finalization certificates found") as refused:
        _snapshot(node.datadir, tmp_path / "snapshot", node.chain_id, "--chain", str(node.genesis), "--skip-consensus")
    assert "deprecated flag `--skip-consensus` ignored" in str(refused.value)


@pytest.mark.consensus
def test_a_restored_follower_resumes_from_the_snapshot_anchor(consensus_net, tmp_path):
    if not hasattr(consensus_net, "node_ws_url"):
        pytest.skip("needs the supervisord localnet (--consensus)")
    genesis = consensus_net.data_dir / "genesis.json"
    # Validators advertise their NAT address but listen on loopback.
    peers = [
        re.sub(
            r"@[^:]+:",
            "@127.0.0.1:",
            Web3(Web3.HTTPProvider(consensus_net.node_rpc_url(v.moniker))).geth.admin.node_info()["enode"],
        )
        for v in consensus_net.config.validators
    ]

    def follower(name: str) -> FollowerNode:
        return FollowerNode(
            upstream=consensus_net.node_ws_url("node0"),
            trusted_peers=peers,
            datadir=tmp_path / name,
            log_path=tmp_path / f"{name}.log",
            genesis=genesis,
            http_port=free_port(),
        )

    source = follower("source")
    target = max(poll_height(consensus_net.node_rpc_url("node0")), 30)
    with running(source, timeout=120, want_block=target):
        w3 = Web3(Web3.HTTPProvider(source.rpc_url))
        # The finalized marker the consensus half anchors on lands after the payloads; until then it is null.
        deadline = time.time() + 60
        while time.time() < deadline:
            finalized = w3.provider.make_request("eth_getBlockByNumber", ["finalized", False])["result"]
            if finalized and int(finalized["number"], 16) >= target:
                break
            time.sleep(0.5)
        last = w3.eth.get_block("latest")

    manifest = _snapshot(source.datadir, tmp_path / "snapshot", source.chain_id, "--chain", str(genesis))
    assert manifest["block"] >= last["number"], f"snapshot ends at {manifest['block']}, had {last['number']}"
    _download(tmp_path / "snapshot", tmp_path / "restored", genesis)

    restored = follower("restored")
    with running(restored, timeout=120, want_block=manifest["block"] + 5):
        assert Web3(Web3.HTTPProvider(restored.rpc_url)).eth.get_block(last["number"])["hash"] == last["hash"]
    floor = re.search(r"selected finalized startup range floor_height=(\d+)", node_log(restored))
    assert floor and int(floor[1]) == manifest["consensus"]["anchor_finalization_height"], (
        "did not start from the anchor"
    )
