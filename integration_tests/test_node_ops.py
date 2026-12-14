"""Node operations: restarts, start-up flags, and the CLI's own checks."""

import re
import subprocess
import time

import pytest
import requests
from web3 import Web3

from .network import (
    FollowerNode,
    default_genesis,
    dev_node,
    generate_dev_genesis,
    node_log,
    patched_node,
    resolve_tempo_bin,
    running,
)

pytestmark = pytest.mark.slow

RECONNECT_URL = re.compile(r"connecting to upstream node failed.* url=(\S+)")


def test_restart_resumes_from_persisted_state(tmp_path):
    with running(dev_node(tmp_path, log_name="run1.log"), want_block=5) as node:
        w3 = Web3(Web3.HTTPProvider(node.rpc_url))
        height = w3.eth.block_number
        block2_hash = w3.eth.get_block(2)["hash"]

    # Same datadir: the chain resumes with identical history instead of resetting to genesis.
    with running(dev_node(tmp_path, log_name="run2.log"), want_block=height) as node:
        w3 = Web3(Web3.HTTPProvider(node.rpc_url))
        assert w3.eth.block_number >= height
        assert w3.eth.get_block(2)["hash"] == block2_hash


def test_a_zero_consensus_duration_is_refused(tmp_path):
    """A duration flag must be positive: zero stops the node at parse time (#7941)."""
    node = dev_node(tmp_path, extra_args=["--consensus.wait-for-proposal", "0s"])
    result = subprocess.run(node.command(), capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "duration must be greater than zero" in result.stderr


def _refused(command: list[str]) -> str:
    """The stderr of ``command`` refusing to start; a node that starts instead fails the test."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        pytest.fail("the node started instead of refusing its flags")
    assert result.returncode != 0
    return result.stderr


def test_a_network_reserve_percentile_below_50_is_refused(tmp_path):
    """The proposal budget flags are checked before the node starts (#8468)."""
    node = dev_node(tmp_path, extra_args=["--consensus.network-reserve-percentile", "40"])
    assert "network reserve percentile (40) must be between 50 and 100, inclusive" in _refused(node.command())


def test_a_zero_faucet_private_key_is_refused(tmp_path):
    """A zero faucet key stops the node at parse time instead of panicking it at startup."""
    zero_key = "0x" + "00" * 32
    command = dev_node(tmp_path).command()
    command[command.index("--faucet.private-key") + 1] = zero_key
    assert f"invalid value '{zero_key}' for '--faucet.private-key" in _refused(command)


@pytest.mark.parametrize("debug_client", [["--debug.rpc-consensus-url", "ws://127.0.0.1:9"], ["--debug.etherscan"]])
def test_a_debug_consensus_client_is_refused_beside_the_consensus_engine(tmp_path, debug_client):
    """A certified follower runs the consensus engine, whose forkchoice a debug client would contend (#9152)."""
    node = FollowerNode(
        upstream="ws://127.0.0.1:9",
        datadir=tmp_path / "node",
        log_path=tmp_path / "node.log",
        extra_args=debug_client,
    )
    assert "only allowed with --dev or --follow.nocertify" in _refused(node.command())


def test_a_follower_logs_only_the_origin_of_its_upstream(tmp_path):
    """#9499: the reconnect warning leaves out the URL's credentials, path and query."""
    node = FollowerNode(
        upstream="ws://user:secret@127.0.0.1:9/path?token=secret",
        genesis=generate_dev_genesis(tmp_path / "genesis", dkg=True),
        datadir=tmp_path / "node",
        log_path=tmp_path / "node.log",
    )
    with running(node, timeout=60, want_block=0):
        deadline = time.monotonic() + 30
        while not (urls := RECONNECT_URL.findall(node_log(node))) and time.monotonic() < deadline:
            time.sleep(0.5)
    assert set(urls) == {"ws://127.0.0.1:9"}


def _consensus_info(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([resolve_tempo_bin(), "consensus", "info", *args], capture_output=True, text=True, timeout=60)


def test_consensus_info_refuses_a_chain_the_rpc_is_not_on(tempo):
    """``--chain`` naming another chain than the RPC serves is an error, not a warning (#8025)."""
    result = _consensus_info("--rpc-url", tempo.rpc_url, "--chain", "testnet")
    assert result.returncode != 0
    # The cause of the failure, not a line beginning ``warning:`` before some later one.
    cause = rf"^\s*--chain spec has chain id \d+ but RPC returned {tempo.chain_id}$"
    assert re.search(cause, result.stderr, re.MULTILINE), result.stderr


def test_consensus_info_needs_an_rpc_url_for_a_local_chain():
    """A chain spec file names no RPC, so ``--rpc-url`` is required rather than mainnet's assumed (#8025)."""
    result = _consensus_info("--chain", str(default_genesis()))
    assert result.returncode != 0
    assert "--chain spec has no default RPC URL; pass --rpc-url explicitly" in result.stderr


def test_a_dev_chain_builds_on_a_genesis_ahead_of_the_clock(tmp_path):
    """The dev miner stamps a block one millisecond past a parent the clock has not reached, so a genesis
    an hour ahead does not hold the chain for the hour (#8189)."""
    node = patched_node(tmp_path, default_genesis(), lambda spec: spec.update(timestamp=hex(int(time.time()) + 3600)))
    with running(node, timeout=60, want_block=3):
        w3 = Web3(Web3.HTTPProvider(node.rpc_url))
        blocks = [w3.eth.get_block(number) for number in range(4)]
        stamps = [block["timestamp"] * 1000 + int(block["timestampMillisPart"], 16) for block in blocks]
        assert [later - earlier for earlier, later in zip(stamps, stamps[1:])] == [1, 1, 1]


def test_payload_prewarming_turns_back_on(tmp_path):
    """#9190: ``--builder.disable-prewarming`` takes a value, so ``=false`` undoes #9175's default."""
    with running(dev_node(tmp_path, extra_args=["--builder.disable-prewarming=false"]), timeout=60, want_block=3):
        pass


@pytest.mark.parametrize(
    ("flags", "expected"),
    [([], (200, 403, 200)), (["--http.vhosts", "rpc.example.com"], (403, 200, 200))],
    ids=["default", "listed"],
)
def test_a_loopback_listener_answers_only_hosts_it_knows(tmp_path, flags, expected):
    """reth #28824: a name other than localhost gets 403 unless ``--http.vhosts`` lists it. A list replaces
    localhost; an IP address always passes, and a port never counts."""
    node = dev_node(tmp_path, extra_args=flags)
    node.http_addr = "127.0.0.1"  # --tidx binds 0.0.0.0, where any host passes
    call = {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}
    with running(node):
        hosts = (f"localhost:{node.http_port}", "rpc.example.com:443", f"127.0.0.1:{node.http_port}")
        statuses = [requests.post(node.rpc_url, json=call, headers={"Host": h}, timeout=10).status_code for h in hosts]
        assert tuple(statuses) == expected
