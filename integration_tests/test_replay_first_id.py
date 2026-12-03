"""Replay numbers the court registries from REPLAY_FIRST_ID."""

import gzip
import json
import os
import subprocess
import sys

import pytest

from . import replay
from .anchoring import Registry, genesis_with_anchoring, new_registry, records, registries
from .network import TempoNode, free_port, running
from .replay import HALT, OFFSET
from .utils import funded, rpc

pytestmark = [pytest.mark.tempo, pytest.mark.anchoring]

COURTS = {"us-ca1": ["a", "b", "shared"], "us-ca10": ["shared", "c"]}  # each court registry's checksums, in write order


@pytest.fixture
def node(tmp_path):
    """A dev node with the contract in genesis and no registry."""
    genesis = genesis_with_anchoring(tmp_path)
    node = TempoNode(datadir=tmp_path / "node0", log_path=tmp_path / "node.log", genesis=genesis, http_port=free_port())
    with running(node):
        yield node


@pytest.fixture
def export(tmp_path, monkeypatch):
    """COURTS as an export, and as the old chain's registries after its OFFSET others."""
    path = tmp_path / "export"
    path.mkdir()
    files = []
    for name, checksums in COURTS.items():
        row = {"checksumAlgo": "sha256", "metadata": '{"by":"tempo-e2e"}', "status": "Active"}
        rows = [row | {"uri": f"u/{c}", "checksum": c} for c in checksums]
        with gzip.open(path / f"{name}.jsonl.gz", "wt") as f:
            f.write("".join(json.dumps(row) + "\n" for row in rows))
        files.append({"registry": name, "file": f"{name}.jsonl.gz", "records": len(rows)})
    (path / "registries.json").write_text(json.dumps([{"name": name} for name in COURTS]))
    (path / "manifest.json").write_text(json.dumps({"files": files}))
    names = [f"other-{i}" for i in range(OFFSET)] + list(COURTS)
    old = [Registry(i, name, "", "", "", "") for i, name in enumerate(names, 1)]
    monkeypatch.setattr(replay, "EXPORT", path)
    monkeypatch.setenv("NVNMCHAIN_EXPORT_DIR", str(path))  # a spawned pool worker imports the module anew
    monkeypatch.setattr(replay, "old_registries", lambda: old)
    monkeypatch.setattr(replay, "written_since_seed", set)


async def test_court_registries_follow_the_ones_made_first(node, export, monkeypatch, capsys):
    def run(cmd: str, first_id: int) -> int | None:
        """`replay cmd` with REPLAY_FIRST_ID `first_id`, and what it exits with."""
        monkeypatch.setattr(replay, "AHEAD", first_id - 1)
        monkeypatch.setattr(sys, "argv", ["replay", cmd, "--rpc", node.rpc_url])
        try:
            return replay.main()
        except SystemExit as e:
            return e.code

    async with rpc(node) as w3:
        chain_id = await w3.eth.chain_id
        key = await funded(w3)
        monkeypatch.setenv("REPLAY_KEY", key.key.hex())
        assert run("registries", 0) == HALT  # ids start at 1
        # The replay key owns registry 1 too, so only the order check keeps court records out of it.
        assert await new_registry(w3, chain_id, key, "whitepapers") == 1

        assert run("registries", 1) == HALT  # registry 1 is not a court registry
        assert run("registries", 3) == HALT  # only one registry is here
        assert [r.name for r in await registries(w3)] == ["whitepapers"]
        assert run("registries", 2) is None
        assert await new_registry(w3, chain_id, key, "later") == 4
        assert [r.name for r in await registries(w3)] == ["whitepapers", *COURTS, "later"]

        assert run("records", 1) == HALT
        assert run("records", 2) is None
        assert [[r.checksum for r in await records(w3, rid)] for rid in (1, 2, 3, 4)] == [[], *COURTS.values(), []]
        assert [r.registry_id for r in await records(w3, checksum="shared")] == [2, 3]
        assert run("verify", 2) == 0
        assert run("verify", 1) == 1

        # A write on the old chain still names its court registry.
        monkeypatch.setattr(replay, "written_since_seed", lambda: {OFFSET + 2})
        capsys.readouterr()
        assert run("verify", 2) == HALT
        assert capsys.readouterr().err.strip().endswith("since the export: us-ca10")


@pytest.mark.parametrize("first_id", ["", "two"])
def test_a_first_id_that_is_no_number_halts(first_id):
    """With the exit code a service does not restart on."""
    env = os.environ | {"REPLAY_FIRST_ID": first_id}
    done = subprocess.run([sys.executable, "-m", "integration_tests.replay", "verify"], env=env, capture_output=True)
    assert done.returncode == HALT, done.stderr
