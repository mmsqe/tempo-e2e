"""Pytest fixtures and options for the tempo e2e suite."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import pytest
import yaml
from tempo.devnet.cli import init as devnet_init
from tempo.devnet.cluster import ClusterCLI
from tempo.devnet.ports import PORTS_PER_NODE
from tempo.devnet.supervisor import SUPERVISOR_CONFIG_FILE
from web3 import Web3

from . import tidx as tidx_mod
from .docker_cluster import DockerCluster
from .drivers import get_driver
from .drivers.base import CAP_CONSENSUS_NET, CAP_INDEXER, CAP_TEMPO_NATIVE
from .network import (
    ExternalNode,
    dev_node,
    fork_schedule,
    free_port,
    resolve_tempo_bin,
    resolve_xtask_bin,
    running,
    xtask_forks,
)
from .utils import FAR_FUTURE, RETURN_42_RUNTIME, active_forks, deploy_contract, init_code, new_account, rpc

if not os.environ.get("TMPDIR", "").startswith("/tmp"):
    os.environ["TMPDIR"] = "/tmp"
    tempfile.tempdir = "/tmp"


# Marks that stand for a capability, so `-m tempo` also selects by what a backend must support.
_MARK_CAPABILITY = {"tempo": CAP_TEMPO_NATIVE, "consensus": CAP_CONSENSUS_NET}


def pytest_configure(config):
    config.addinivalue_line("markers", "requires(cap): skip unless the active --backend advertises capability `cap`")
    # tidx indexes the node from a container, so the node has to listen off-loopback.
    # Set before the `tempo` fixture builds the command line.
    if config.getoption("--tidx"):
        os.environ["TEMPO_HTTP_ADDR"] = "0.0.0.0"
    if config.getoption("--tempo-bin"):
        os.environ["TEMPO_BIN"] = config.getoption("--tempo-bin")


# Session fixtures too costly to start on every worker.
SHARED = ("consensus_net", "two_network_net", "tidx", "held_back")


def _worker_group(item) -> str | None:
    """The tests ``item`` shares a worker with under ``-n``: the users of its ``SHARED`` fixture, else its module
    when a fixture there outlives a test. Without either it runs wherever a worker is free."""
    if shared := next((name for name in SHARED if name in item.fixturenames), None):
        return shared
    scopes = {defs[-1].scope for defs in item._fixtureinfo.name2fixturedefs.values() if defs}
    return item.module.__name__.rpartition(".")[2] if scopes & {"class", "module", "package"} else None


@pytest.hookimpl(tryfirst=True)  # xdist reads the groups in its own hook
def pytest_collection_modifyitems(config, items):
    """Skip tests whose required capabilities the active backend lacks, and group them for ``-n``."""
    caps = get_driver(config.getoption("--backend")).capabilities()
    # Orthogonal to --tidx: a second index alongside the node does not make the node's
    # own handlers answer, so the differential tests need both flags.
    if config.getoption("--indexer"):
        caps |= {CAP_INDEXER}
    for item in items:
        required = {cap for mark, cap in _MARK_CAPABILITY.items() if item.get_closest_marker(mark)}
        required |= {arg for mark in item.iter_markers("requires") for arg in mark.args}
        missing = required - caps
        if missing:
            item.add_marker(
                pytest.mark.skip(reason=f"backend {config.getoption('--backend')!r} lacks {sorted(missing)}")
            )
        if group := _worker_group(item):
            item.add_marker(pytest.mark.xdist_group(group))


@pytest.fixture(scope="session")
def driver(request):
    """The active backend driver (``--backend`` / ``$E2E_BACKEND``, default tempo)."""
    return get_driver(request.config.getoption("--backend"))


@pytest.fixture(scope="session")
def tempo(request, driver, tmp_path_factory):
    """The session's node: a fresh dev node from the backend, or the running one ``--tempo-rpc`` names."""
    rpc_url = request.config.getoption("--tempo-rpc")
    if rpc_url:
        yield ExternalNode(rpc_url, request.config.getoption("--tempo-ws")).wait_for_rpc()
        return

    base = tmp_path_factory.mktemp(driver.name)
    with running(driver.dev_node(base, log_name=f"{driver.name}.log")) as node:
        yield node
    if request.config.getoption("--clean-data"):
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
async def w3(tempo):
    async with rpc(tempo) as client:
        yield client


@pytest.fixture
def chain_id(tempo) -> int:
    return tempo.chain_id


@pytest.fixture(scope="session")
def held_back(tmp_path_factory):
    """``held_back("t13_time")``: a dev node running every fork before T13 and none from it on, to show a
    fork's change against the session node; started on first use and shared."""
    nodes = {}
    with contextlib.ExitStack() as stack:

        def node(fork: str):
            if fork not in nodes:
                if fork not in xtask_forks():
                    pytest.skip(f"tempo-xtask cannot schedule {fork}")
                base = tmp_path_factory.mktemp(f"pre_{fork}")
                held = dev_node(base, log_name=f"pre_{fork}.log", fork_times=fork_schedule(fork, FAR_FUTURE))
                nodes[fork] = stack.enter_context(running(held))
            return nodes[fork]

        yield node


@pytest.fixture
async def pre_t14(tempo, held_back):
    """A client of a node short of T14: the session node when it is, else ``held_back``'s."""
    async with rpc(tempo) as w3:
        current = "T14" in await active_forks(w3)
    async with rpc(held_back("t14_time") if current else tempo) as w3:
        yield w3


@pytest.fixture(scope="session")
def tidx(request, driver, tempo, tmp_path_factory):
    """tempoxyz/tidx indexing the session node (``--tidx``); skips without docker or its image."""
    if not request.config.getoption("--tidx"):
        pytest.skip("tidx oracle not requested (pass --tidx)")
    # tidx decodes tempo's block shape, not plain Ethereum's: it requires the
    # `timestampMillis` header field tempo adds, and its sync loop errors on every
    # batch without it. Checked here rather than left to the readiness timeout, which
    # would otherwise burn three minutes and report a generic "did not come up".
    if CAP_TEMPO_NATIVE not in driver.capabilities():
        pytest.skip(f"tidx only decodes tempo-format blocks; backend {driver.name!r} serves plain Ethereum ones")
    try:
        tidx_mod.preflight()
    except tidx_mod.TidxUnavailable as e:
        pytest.skip(str(e))

    base = tmp_path_factory.mktemp("tidx")
    stack = tidx_mod.Tidx(
        base,
        chain_id=tempo.chain_id,
        rpc_url=tidx_mod.rpc_url_for_container(tempo.rpc_url),
        api_port=free_port(),
    )
    try:
        try:
            stack.up().wait_for_block(0)  # the first block landing proves the whole path works
        except tidx_mod.TidxUnavailable as e:
            pytest.skip(f"tidx did not come up: {e}")
        yield stack
    finally:
        stack.down()
        if request.config.getoption("--clean-data"):
            shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def account():
    return new_account()


@pytest.fixture
async def funded_account(w3, driver):
    acct = new_account()
    await driver.fund(w3, acct.address, 10_000_000_000_000_000)
    return acct


@pytest.fixture
def deploy(w3, chain_id, funded_account):
    """Deploys a runtime from the funded account, returning its address."""

    async def deploy(runtime: bytes) -> str:
        pk = funded_account.key.hex()
        return (await deploy_contract(w3, chain_id=chain_id, private_key=pk, bytecode=init_code(runtime)))[1]

    return deploy


@pytest.fixture
async def target(deploy):
    """A contract returning the word 42."""
    return await deploy(RETURN_42_RUNTIME)


# -- consensus localnet lifecycle (client-side; tempo-devnet only does init) --


def _start_supervisord(cluster: ClusterCLI) -> subprocess.Popen:
    """Launch supervisord (nodaemon) for the cluster as a child process."""
    ini = cluster.data_dir / SUPERVISOR_CONFIG_FILE
    log = open(cluster.data_dir / "supervisord.out", "a")
    return subprocess.Popen(
        [sys.executable, "-m", "supervisor.supervisord", "-c", str(ini)],
        stdout=log,
        stderr=subprocess.STDOUT,
    )


def _wait_all_running(cluster: ClusterCLI, timeout: float = 30.0) -> None:
    """Wait for the control socket, then for every node to launch."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if all(p["statename"] in ("RUNNING", "STARTING") for p in cluster.status()):
                return
        except Exception:  # noqa: BLE001 - supervisord still booting
            pass
        time.sleep(0.5)
    raise RuntimeError(f"supervisord did not start all nodes; see {cluster.data_dir}")


def _wait_until(cluster, ready, what: str, timeout: float) -> None:
    """Poll ``ready()`` until it holds, failing at once if a node crashes."""
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        if crashed := _crashed_nodes(cluster):
            raise RuntimeError(f"nodes crashed: {crashed}; see {cluster.data_dir}")
        try:
            if ready():
                return
        except Exception as e:  # noqa: BLE001 - still coming up
            last_err = e
        time.sleep(1.0)
    raise TimeoutError(f"{what} within {timeout}s (last error: {last_err})")


def _wait_for_finalization(cluster, timeout: float = 120.0) -> None:
    """Wait until node0 finalizes a block and every validator serves one; a validator that cannot start fails here."""
    clients = [Web3(Web3.HTTPProvider(cluster.node_rpc_url(v.moniker))) for v in cluster.config.validators]

    def finalized():
        latest = (clients[0].provider.make_request("consensus_getLatest", []).get("result") or {}).get("finalized")
        return latest and latest.get("view", 0) >= 1 and all(w3.eth.block_number >= 1 for w3 in clients)

    _wait_until(cluster, finalized, "consensus did not finalize", timeout)


def _crashed_nodes(cluster) -> list[str]:
    """List nodes that have died, for either cluster backend."""
    if isinstance(cluster, DockerCluster):
        return cluster.crashed()
    return [p["name"] for p in cluster.status() if p["statename"] in ("FATAL", "EXITED")]


def _shutdown(cluster: ClusterCLI, proc: subprocess.Popen | None) -> None:
    """Stop all nodes and supervisord itself; reap the child."""
    if proc is None:
        return
    try:
        cluster.supervisor.shutdown()
    except Exception:  # noqa: BLE001 - socket already gone
        proc.terminate()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def _run_devnet_init(base, config: dict, *, gen_compose_file: bool):
    """Write ``config`` to ``base/devnet.yaml``, run ``tempo-devnet init``, return ``data_dir``."""
    config_path = base / "devnet.yaml"
    config_path.write_text(yaml.dump(config, default_flow_style=False))
    data_dir = base / "data"
    try:
        devnet_init(data=str(data_dir), config=str(config_path), force=True, gen_compose_file=gen_compose_file)
    except SystemExit as e:  # devnet_init exits on failure; surface it to pytest
        raise RuntimeError(f"tempo-devnet init failed (exit {e.code}); see {base}") from e
    return data_dir


def _free_base_ports(count: int) -> list[int]:
    """``count`` free base ports, ten apart, from this worker's own range: workers that ask the kernel for one at
    the same moment get neighbours, and a localnet takes ``PORTS_PER_NODE`` from each base port on."""

    def free(port: int) -> bool:
        with socket.socket() as s:
            return s.connect_ex(("127.0.0.1", port)) != 0

    start = 20_000 + 500 * int(os.environ.get("PYTEST_XDIST_WORKER", "gw0")[2:])
    for first in range(start, start + 500 - 10 * count, 10):
        bases = [first + 10 * i for i in range(count)]
        if all(free(base + offset) for base in bases for offset in range(PORTS_PER_NODE)):
            return bases
    raise RuntimeError(f"no {count} free base ports from {start} on")


def _devnet_config(ports: list[int], *, docker: dict | None = None, **extra) -> dict:
    """A ``tempo-devnet`` config with a validator per free base port, in ``docker`` or on the host without IPC."""
    config = {
        "chain_id": 1337,
        "seed": 0,
        "tempo_bin": "tempo" if docker else resolve_tempo_bin(),
        "tempo_xtask_bin": resolve_xtask_bin(),
        "validators": [{"host": "127.0.0.1", "port": port, "moniker": f"node{i}"} for i, port in enumerate(ports)],
        **extra,
    }
    if docker:
        config["docker"] = docker
    else:
        config["patch_node_flags"] = ["--ipcdisable", *extra.get("patch_node_flags", [])]
    return config


@pytest.fixture(scope="session")
def consensus_net(request, tmp_path_factory):
    """A localnet under supervisord (``--consensus``) or docker compose (``--consensus-docker``); both
    handles expose the same node controls."""
    docker = request.config.getoption("--consensus-docker")
    if not (docker or request.config.getoption("--consensus")):
        pytest.skip("consensus localnet not requested (pass --consensus or --consensus-docker)")
    if docker:
        _skip_unless_docker_image(request)

    base = tmp_path_factory.mktemp("consensus-docker" if docker else "consensus")
    validators = request.config.getoption("--consensus-validators")
    if not docker:
        yield from supervisord_net(request, base, validators, accounts=200, epoch_length=100)
        return
    image = {"image": request.config.getoption("--tempo-image"), "network": "tempo-devnet"}
    config = _devnet_config(_free_base_ports(validators), docker=image, accounts=200, epoch_length=100)
    data_dir = _run_devnet_init(base, config, gen_compose_file=True)
    yield from _serve_docker_cluster(request, base, data_dir, _wait_for_finalization, label="docker consensus localnet")


def supervisord_net(request, base, validators: int, *, accounts: int = 20, **extra):
    """A ``validators``-node localnet under supervisord; skips without ``--consensus``."""
    if not request.config.getoption("--consensus"):
        pytest.skip("consensus localnet not requested (pass --consensus)")
    cluster, proc = None, None
    try:
        for attempts_left in reversed(range(5)):  # on fresh ports: another process can take one before launch
            config = _devnet_config(_free_base_ports(validators), accounts=accounts, **extra)
            cluster = ClusterCLI(_run_devnet_init(base, config, gen_compose_file=False))
            try:
                proc = _start_supervisord(cluster)
                _wait_all_running(cluster)
                _wait_for_finalization(cluster)
                break
            except (RuntimeError, TimeoutError):
                _shutdown(cluster, proc)
                if not attempts_left:
                    raise
        yield cluster
    finally:
        _shutdown(cluster, proc)
        if request.config.getoption("--clean-data"):
            shutil.rmtree(base, ignore_errors=True)


def _skip_unless_docker_image(request) -> None:
    if shutil.which("docker") is None:
        pytest.skip("--consensus-docker requested but the docker CLI is not available")
    image = request.config.getoption("--tempo-image")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode != 0:
        pytest.skip(
            f"--consensus-docker: image {image!r} not found locally. Build/pull it first "
            f"(e.g. `docker buildx bake tempo --load`), or point --tempo-image/$TEMPO_IMAGE at an existing image."
        )


def _serve_docker_cluster(request, base, data_dir, wait_ready, *, label):
    """Bring up ``data_dir``'s compose stack and yield it once ready, with compose and container logs
    on failure."""
    cluster = DockerCluster(data_dir)
    try:
        try:
            cluster.up()
            cluster.start_log_followers()  # stream each container's logs to <node>/node.log
            wait_ready(cluster)
        except (RuntimeError, TimeoutError, subprocess.CalledProcessError) as e:
            detail = ""
            if isinstance(e, subprocess.CalledProcessError) and e.stderr:
                detail += f"\n[compose stderr]\n{e.stderr.strip()}"
            logs = cluster.logs(tail=40)
            if logs.strip():
                detail += f"\n[container logs]\n{logs.strip()}"
            raise RuntimeError(f"{label} failed to start:{detail or ' (no output)'}") from e
        yield cluster
    finally:
        cluster.stop_log_followers()
        cluster.down()
        if request.config.getoption("--clean-data"):
            shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope="session")
def num_validators(request) -> int:
    """Validator count of the consensus localnet (see ``--consensus-validators``)."""
    return request.config.getoption("--consensus-validators")


@pytest.fixture
def max_faults(num_validators) -> int:
    """Validators that can be down while consensus keeps quorum (BFT: n = 3f + 1); skips when none can."""
    faults = (num_validators - 1) // 3
    if faults < 1:
        pytest.skip(f"need >=4 validators to tolerate a fault (have {num_validators})")
    return faults


@pytest.fixture
async def consensus_w3(consensus_net):
    async with rpc(consensus_net.node_rpc_url("node0")) as client:
        yield client


TWO_NET_FOLLOWER = "follower0"
TWO_NET_PROXY = "proxy0"
TWO_NET_PUBLIC = "public0"


def _init_two_network_devnet(request, base):
    """Init the docker-only two-network devnet: validators, a follower, a P2P proxy and a public node."""
    n = request.config.getoption("--consensus-validators")
    # n validator port-blocks + 3 more for the follower, proxy, and public node
    # host-published ports (each service needs a full 6-port block).
    ports = _free_base_ports(n + 3)
    val_ports, follow_port, proxy_port, public_port = ports[:n], ports[n], ports[n + 1], ports[n + 2]
    config = _devnet_config(
        val_ports,
        accounts=200,
        epoch_length=100,
        docker={
            "image": request.config.getoption("--tempo-image"),
            "validator_network": {"name": "tempo-2net-validators", "subnet": "10.90.0.0/24"},
            "public_network": {"name": "tempo-2net-public", "subnet": "10.91.0.0/24"},
            "follow_nodes": [{"moniker": TWO_NET_FOLLOWER, "port": follow_port}],
            "p2p_proxies": [{"moniker": TWO_NET_PROXY, "port": proxy_port}],
            "public_nodes": [{"moniker": TWO_NET_PUBLIC, "port": public_port}],
        },
    )
    return _run_devnet_init(base, config, gen_compose_file=True)


def _wait_public_node_synced(cluster, timeout: float = 150.0) -> None:
    """Wait until the public node syncs block 1 from the follower; validators' RPC is not reachable
    from the host."""
    w3 = Web3(Web3.HTTPProvider(cluster.node_rpc_url(TWO_NET_PUBLIC)))
    _wait_until(cluster, lambda: w3.eth.block_number >= 1, "public node did not sync", timeout)


@pytest.fixture(scope="session")
def two_network_net(request, tmp_path_factory):
    """The two-network devnet (``--consensus-docker``); reach a node with ``cluster.node_rpc_url(moniker)``."""
    if not request.config.getoption("--consensus-docker"):
        pytest.skip("two-network topology requires --consensus-docker")
    _skip_unless_docker_image(request)

    base = tmp_path_factory.mktemp("two-network")
    data_dir = _init_two_network_devnet(request, base)
    yield from _serve_docker_cluster(request, base, data_dir, _wait_public_node_synced, label="two-network devnet")
