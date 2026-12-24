"""Launch and manage a local ``tempo node --dev`` (the ``tempo-dev-up`` recipe) for e2e tests."""

from __future__ import annotations

import atexit
import functools
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import requests
from web3 import Web3

# Accounts prefunded in the generated dev genesis. --dev ignores baked-in validator,
# which is only there to satisfy the generator.
DEV_GENESIS_ACCOUNTS = 20

# Prefunded dev key the faucet sends from, and the TIP-20 stablecoin it funds.
FAUCET_PRIVATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
FAUCET_TOKEN = "0x20c0000000000000000000000000000000000000"
FAUCET_AMOUNT = 1_000_000_000_000_000

DEFAULT_HTTP_PORT = 8545
# How reth names a port it could not bind, such as "address 0.0.0.0:62459 (listener service) is already in use".
PORT_TAKEN = re.compile(r"address \S+:(\d+) \([^)]*\) is already in use")

# A follower's upstream that refuses: the discard port, so no block comes over websocket.
DEAD_UPSTREAM = "ws://127.0.0.1:9"

# reth sizes its thread pools to the host and computes state roots in parallel from five cores up, so an idle
# dev node on a workstation keeps a core busy. Four is what a CI runner has.
CPU_CORES = ("--cpu-cores", "4")

# Blocks a node holds in memory before it saves them. reth's 25 are a second of 50 ms blocks, and a dozen dev
# nodes syncing one disk that often start five times slower, so each gets 200. A stopping node saves them all.
PERSISTENCE_THRESHOLD = "--engine.persistence-threshold"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def resolve_bin(name: str, env_var: str) -> str:
    """``$<env_var>``, else ``name`` on PATH, else raise."""
    path = os.environ.get(env_var) or shutil.which(name)
    if not path:
        raise RuntimeError(f"the devnet needs {name} (set ${env_var} or put it on PATH)")
    return path


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def node_log(node) -> str:
    return _ANSI.sub("", node.log_path.read_text())


def terminate_process_group(proc: subprocess.Popen | None, *, timeout: float = 15) -> None:
    """SIGTERM the process's group, escalating to SIGKILL on timeout; no-op if already gone."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=timeout)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def resolve_tempo_bin() -> str:
    return resolve_bin("tempo", "TEMPO_BIN")


def resolve_xtask_bin() -> str:
    return resolve_bin("tempo-xtask", "TEMPO_XTASK_BIN")


def run_binary(binary: str, *args: str, timeout: float = 300, env=None) -> subprocess.CompletedProcess[str]:
    """Run ``binary`` to completion; a nonzero exit raises with the tail of its output."""
    done = subprocess.run(
        [binary, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, env=env
    )
    if done.returncode != 0:
        output = (done.stdout + done.stderr)[-4000:]
        raise RuntimeError(f"{Path(binary).name} {args[0]} failed (exit {done.returncode}):\n{output}")
    return done


@functools.lru_cache(maxsize=1)
def node_help() -> str:
    """``tempo node --help``, to tell which flags this tempo takes."""
    return run_binary(resolve_tempo_bin(), "node", "--help").stdout


def _poll_rpc(
    rpc_url: str, *, timeout: float, want_block: int, want_timestamp: int | None = None, check_alive=None
) -> int:
    """Poll ``rpc_url`` until ``block >= want_block`` and, if given, ``want_timestamp``; return its chain id.
    ``check_alive`` raises once the node dies."""
    w3 = Web3(Web3.HTTPProvider(rpc_url))
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        if check_alive:
            check_alive()
        try:
            if w3.is_connected() and w3.eth.block_number >= want_block:
                if want_timestamp is None or w3.eth.get_block("latest")["timestamp"] >= want_timestamp:
                    return w3.eth.chain_id
        except Exception as e:  # noqa: BLE001 - RPC not up yet
            last_err = e
        time.sleep(0.1)
    raise TimeoutError(f"tempo RPC {rpc_url} not ready after {timeout}s (last error: {last_err})")


@functools.lru_cache(maxsize=1)
def _genesis_help() -> str:
    return run_binary(resolve_xtask_bin(), "generate-genesis", "--help").stdout


def xtask_forks() -> tuple[str, ...]:
    """The ``tN_time`` forks the installed ``tempo-xtask`` can schedule, oldest first, read off its flags so a
    test that schedules a newer fork can skip."""
    forks = re.findall(r"--t(\d+)([a-z]?)-time", _genesis_help())
    # Numeric sort, point releases after their base: t1 < t1a < t2 < ... < t9 < t10.
    return tuple(f"t{num}{point}_time" for num, point in sorted(forks, key=lambda f: (int(f[0]), f[1])))


def xtask_nvnm_forks() -> tuple[str, ...]:
    """As :func:`xtask_forks`, for NVNM's lane (``n1_time``, ...), which has its own order."""
    return tuple(f"n{n}_time" for n in sorted(map(int, re.findall(r"--n(\d+)-time", _genesis_help()))))


def fork_flags(fork_times: dict[str, int]) -> list[str]:
    """xtask's flags for ``fork_times``: ``t10_time`` becomes ``--t10-time <ts>``. Refuses a fork it cannot
    schedule."""
    known = xtask_forks() + xtask_nvnm_forks()
    if unknown := sorted(set(fork_times) - set(known)):
        raise ValueError(f"tempo-xtask cannot schedule {unknown}; it knows {list(known)}")
    return [a for name, ts in fork_times.items() for a in (f"--{name.replace('_', '-')}", str(ts))]


def fork_schedule(fork: str, activation: int) -> dict[str, int]:
    """Activate ``fork`` and every later fork at ``activation``, leaving earlier ones at genesis; later
    forks have to be named, since xtask starts an unnamed one at genesis, ahead of ``fork``."""
    order = xtask_forks()
    return {f: activation for f in order[order.index(fork) :]}


def gas_token_flags(admin: str) -> list[str]:
    """xtask's flags for a genesis that pays fees in the temporary deployment gas token ``admin`` issues."""
    return ["--deployment-gas-token", "--deployment-gas-token-admin", admin]


def genesis_alloc(genesis: Path) -> dict[str, dict]:
    """The accounts of ``genesis``, keyed by lowercase address."""
    return {address.lower(): account for address, account in json.loads(genesis.read_text())["alloc"].items()}


def generate_dev_genesis(
    output_dir: Path,
    *,
    fork_times: dict[str, int] | None = None,
    hardfork: str | None = None,
    chain_id: int | None = None,
    epoch_length: int | None = None,
    anchoring: bool = False,
    anchoring_owner: str | None = None,
    zone_owner: str | None = None,
    gas_token_admin: str | None = None,
    validator_address: str | None = None,
    fee_wallets: tuple[str, str] | None = None,
    pathusd_balances: Path | None = None,
    dkg: bool = False,
) -> Path:
    """The dev genesis: ``$TEMPO_GENESIS`` or the one already in ``output_dir`` when every option is
    default, else generated there by ``tempo-xtask``.

    ``fork_times`` (``{"t10_time": <unix seconds>}``) goes through xtask, which keys parts of the alloc off
    each activation; ``hardfork`` (``"T12"``) leaves every later fork off; ``epoch_length`` lets a long run
    pass the boundary a single validator halts at; ``fee_wallets`` are the devshare and buyback wallets the
    fee split pays; ``pathusd_balances`` is a JSON file of address to the nUSD it is minted; ``dkg`` keeps the
    DKG outcome in the header, which a follower needs.
    """
    genesis = output_dir / "genesis.json"
    options = [
        *(fork_flags(fork_times) if fork_times else ()),
        *(("--hardfork", hardfork) if hardfork else ()),
        *(("--chain-id", str(chain_id)) if chain_id is not None else ()),
        *(("--epoch-length", str(epoch_length)) if epoch_length is not None else ()),
        *(("--anchoring",) if anchoring else ()),
        *(("--anchoring-owner", anchoring_owner) if anchoring_owner else ()),
        *(("--zone-owner", zone_owner) if zone_owner else ()),
        *(gas_token_flags(gas_token_admin) if gas_token_admin else ()),
        *(("--validator-addresses", validator_address) if validator_address else ()),
        *(("--fee-devshare", fee_wallets[0], "--fee-buyback", fee_wallets[1]) if fee_wallets else ()),
        *(("--pathusd-balances", str(pathusd_balances)) if pathusd_balances else ()),
    ]
    if not options and not dkg:
        # Only a default genesis may be supplied or reused: neither a prebuilt nor a leftover
        # file can be trusted to carry a particular schedule, chain id or epoch length.
        env_genesis = os.environ.get("TEMPO_GENESIS")
        if env_genesis:
            return Path(env_genesis).resolve()
        if genesis.exists():
            return genesis
    output_dir.mkdir(parents=True, exist_ok=True)
    run_binary(
        resolve_xtask_bin(),
        "generate-genesis",
        *("--output", str(output_dir), "--accounts", str(DEV_GENESIS_ACCOUNTS), "--seed", "0"),
        *("--validators", "127.0.0.1:30303"),
        *(() if dkg else ("--no-dkg-in-genesis",)),
        # xtask starts a new genesis on every lane fork; a suite names the ones it wants in `fork_times`.
        *(("--nvnm-hardfork", "baseline") if "--nvnm-hardfork" in _genesis_help() else ()),
        *options,
    )
    return genesis


@functools.lru_cache(maxsize=1)
def default_genesis() -> Path:
    """A dev genesis for a node built without an explicit one, once per process (see generate_dev_genesis)."""
    directory = tempfile.mkdtemp(prefix="tempo-genesis-")
    atexit.register(shutil.rmtree, directory, ignore_errors=True)  # or every worker of every run leaves one
    return generate_dev_genesis(Path(directory))


class TempoNode:
    """A locally launched ``tempo node --dev`` instance."""

    def __init__(
        self,
        *,
        datadir: Path,
        log_path: Path,
        http_port: int | None = None,
        ws_port: int | None = None,
        p2p_port: int | None = None,
        genesis: Path | None = None,
        binary: str | None = None,
        block_time: str | None = None,
        extra_args: list[str] | None = None,
    ):
        self.datadir = Path(datadir)
        self.log_path = Path(log_path)
        # Free ports unless given, so nodes can run side by side.
        given = {"http_port": http_port, "ws_port": ws_port, "p2p_port": p2p_port}
        self._picked = {"auth_port", *(name for name, port in given.items() if not port)}
        self.http_port, self.ws_port, self.p2p_port = (port or free_port() for port in given.values())
        self.auth_port = free_port()
        self.genesis = Path(genesis) if genesis else default_genesis()
        self.binary = binary or resolve_tempo_bin()
        self.block_time = block_time or os.environ.get("TEMPO_BLOCK_TIME", "50ms")
        # Loopback by default so a test node is never exposed on the network; --tidx
        # sets 0.0.0.0 because its container reaches the node from outside loopback.
        self.http_addr = os.environ.get("TEMPO_HTTP_ADDR", "127.0.0.1")
        # Flags only one test's node wants, such as an index it is the subject of.
        self.extra_args = list(extra_args or [])
        self.proc: subprocess.Popen | None = None
        self.chain_id: int | None = None

    def _common_args(self, *, http_addr: str = "127.0.0.1", http_api: str = "all") -> list[str]:
        return [
            self.binary,
            "node",
            "--chain",
            str(self.genesis),
            "--datadir",
            str(self.datadir),
            "--http",
            "--http.addr",
            http_addr,
            "--http.port",
            str(self.http_port),
            "--http.api",
            http_api,
            "--port",
            str(self.p2p_port),
            "--authrpc.port",
            str(self.auth_port),
            "--ipcdisable",  # nodes on one host would share /tmp/reth.ipc
            *(CPU_CORES if CPU_CORES[0] in node_help() else ()),
        ]

    def command(self) -> list[str]:
        return [
            *self._common_args(http_addr=self.http_addr),
            "--dev",
            "--dev.block-time",
            self.block_time,
            "--ws",
            "--ws.addr",
            "127.0.0.1",
            "--ws.port",
            str(self.ws_port),
            "--ws.api",
            "all",
            "--disable-discovery",
            "--engine.disable-precompile-cache",
            "--builder.gaslimit",
            "3000000000",
            # max-tasks must be 1 when the engine shares the sparse trie with the builder.
            "--builder.max-tasks",
            "1",
            "--builder.deadline",
            "3",
            "--faucet.enabled",
            "--faucet.private-key",
            FAUCET_PRIVATE_KEY,
            "--faucet.amount",
            str(FAUCET_AMOUNT),
            "--faucet.address",
            FAUCET_TOKEN,
            "--faucet.node-address",
            f"http://127.0.0.1:{self.http_port}",
            *(() if PERSISTENCE_THRESHOLD in self.extra_args else (PERSISTENCE_THRESHOLD, "200")),
            *self.extra_args,
        ]

    def start(self) -> "TempoNode":
        self.datadir.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "w")
        log.write(" ".join(self.command()) + "\n")
        log.flush()
        self.proc = subprocess.Popen(
            self.command(),
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(self.genesis.parent),
            start_new_session=True,
        )
        return self

    def wait_for_rpc(
        self, timeout: float = 180.0, want_block: int = 1, want_timestamp: int | None = None, *, retries: int = 2
    ) -> TempoNode:
        """Poll the HTTP RPC until ``block >= want_block`` and, if given, ``want_timestamp``; cache the chain id.
        A node that exits because another process took one of its picked ports starts again on a fresh one."""

        def check_alive():
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"node exited early (code {self.proc.returncode}); see {self.log_path}")

        try:
            self.chain_id = _poll_rpc(
                self.rpc_url,
                timeout=timeout,
                want_block=want_block,
                want_timestamp=want_timestamp,
                check_alive=check_alive,
            )
        except RuntimeError:
            port = int(taken[1]) if (taken := PORT_TAKEN.search(node_log(self))) else None
            lost = next((name for name in self._picked if getattr(self, name) == port), None)
            if lost is None or not retries:
                raise
            setattr(self, lost, free_port())
            return self.start().wait_for_rpc(timeout, want_block, want_timestamp, retries=retries - 1)
        return self

    def stop(self) -> None:
        terminate_process_group(self.proc)
        self.proc = None

    @property
    def rpc_url(self) -> str:
        return f"http://127.0.0.1:{self.http_port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.ws_port}"


class FollowerNode(TempoNode):
    """A ``--follow`` node: it makes no blocks, taking them from ``upstream`` over websocket and,
    with ``--consensus.devp2p.finalizations``, from ``trusted_peers`` over devp2p."""

    def __init__(self, *, upstream: str, trusted_peers: list[str] = (), discovery: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.upstream = upstream
        self.trusted_peers = list(trusted_peers)
        self.discovery = discovery

    def command(self) -> list[str]:
        return [
            *self._common_args(http_api="eth,net,web3"),
            "--follow",
            self.upstream,
            *(("--trusted-peers", ",".join(self.trusted_peers)) if self.trusted_peers else ()),
            *(("--discovery.port", str(self.p2p_port)) if self.discovery else ("--disable-discovery",)),
            *self.extra_args,
        ]


class ValidatorNode(TempoNode):
    """A validator joining a running network: a signing key, and no share until the next DKG."""

    def __init__(self, *, signing_key: Path, ingress: str, trusted_peers: list[str], **kwargs):
        super().__init__(**kwargs)
        self.signing_key = Path(signing_key)
        self.ingress = ingress
        self.trusted_peers = trusted_peers
        self.metrics_port = free_port()

    def command(self) -> list[str]:
        return [
            *self._common_args(),
            "--consensus.signing-key",
            str(self.signing_key),
            "--consensus.listen-address",
            self.ingress,
            "--consensus.metrics-address",
            f"127.0.0.1:{self.metrics_port}",
            "--consensus.use-local-defaults",  # or it never dials loopback, a private address
            "--trusted-peers",
            ",".join(self.trusted_peers),
            "--disable-discovery",
            *self.extra_args,
        ]

    def is_signer(self) -> bool:
        """Whether it has started an epoch holding a share, by its consensus metrics."""
        try:
            text = requests.get(f"http://127.0.0.1:{self.metrics_port}/metrics", timeout=5).text
        except requests.RequestException:
            return False
        counts = re.findall(r"^\S*epoch_manager_how_often_signer_total(?:\{[^}]*\})? (\S+)$", text, re.MULTILINE)
        return any(float(count) > 0 for count in counts)


def dev_node(
    base: Path,
    *,
    log_name: str = "node.log",
    fork_times: dict[str, int] | None = None,
    chain_id: int | None = None,
    gas_token_admin: str | None = None,
    fee_wallets: tuple[str, str] | None = None,
    pathusd_balances: Path | None = None,
    **kwargs,
) -> TempoNode:
    """A ``--dev`` node in ``base/devnet/node0`` beside a fresh ``genesis.json``."""
    devnet = base / "devnet"
    genesis = generate_dev_genesis(
        devnet,
        fork_times=fork_times,
        chain_id=chain_id,
        gas_token_admin=gas_token_admin,
        fee_wallets=fee_wallets,
        pathusd_balances=pathusd_balances,
    )
    return TempoNode(datadir=devnet / "node0", log_path=devnet / log_name, genesis=genesis, **kwargs)


def patched_node(base: Path, genesis: Path, patch) -> TempoNode:
    """A node in ``base`` on a copy of ``genesis`` that ``patch`` edits in place."""
    spec = json.loads(genesis.read_text())
    patch(spec)
    copy = base / "genesis.json"
    copy.write_text(json.dumps(spec))
    return TempoNode(datadir=base / "node0", log_path=base / "node.log", genesis=copy)


def activate(node: TempoNode, *forks: str, **config) -> int:
    """Restart ``node`` with ``forks`` due the next second and ``config`` in its chain config, as a release that
    schedules them does; returns their time, once a block is past it."""
    assert node.genesis != default_genesis(), "the default genesis is shared"
    node.stop()  # first, so that no block is past the activation
    activation = int(time.time()) + 1
    spec = json.loads(node.genesis.read_text())
    spec["config"] |= {re.sub("_(.)", lambda m: m[1].upper(), fork): activation for fork in forks} | config
    node.genesis.write_text(json.dumps(spec))
    node.start().wait_for_rpc(want_timestamp=activation)
    return activation


@contextmanager
def running(node, **wait):
    """Run ``node`` for the block, once ``wait_for_rpc(**wait)`` returns."""
    try:
        yield node.start().wait_for_rpc(**wait)
    finally:
        node.stop()


def validator_peers(cluster) -> list[str]:
    """The localnet validators' enodes at the loopback address they listen on, not the NAT one they advertise."""
    return [
        re.sub(
            r"@[^:]+:",
            "@127.0.0.1:",
            Web3(Web3.HTTPProvider(cluster.node_rpc_url(v.moniker))).geth.admin.node_info()["enode"],
        )
        for v in cluster.config.validators
    ]


class ExternalNode:
    """An already-running node (``--tempo-rpc``), left running: ``stop()`` does nothing."""

    def __init__(self, rpc_url: str, ws_url: str | None = None):
        self.rpc_url = rpc_url
        self.ws_url = ws_url
        self.chain_id: int | None = None

    def wait_for_rpc(self, timeout: float = 60.0, want_block: int = 1) -> "ExternalNode":
        """Poll the RPC until it answers with ``block >= want_block``; cache the chain id."""
        self.chain_id = _poll_rpc(self.rpc_url, timeout=timeout, want_block=want_block)
        return self

    def stop(self) -> None:  # not ours — leave it running
        pass
