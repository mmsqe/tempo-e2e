"""Replay the old chain's US court data into a node as transactions: the court registries the export lists, in
the old chain's id order and renumbered from REPLAY_FIRST_ID, which is 1 unless other registries were made here
first, then each one's records in write order, so record ids, versions and checksum lookups come out as the old
chain has them. A rerun resumes.

    .venv/bin/python -m integration_tests.replay registries
    .venv/bin/python -m integration_tests.replay ids
    .venv/bin/python -m integration_tests.replay grant [REGISTRY...]
    .venv/bin/python -m integration_tests.replay records [REGISTRY...] [--ramp DATE:PER_DAY,...]
    .venv/bin/python -m integration_tests.replay revoke [REGISTRY...]
    .venv/bin/python -m integration_tests.replay handover [REGISTRY...] --owner ADDRESS
    .venv/bin/python -m integration_tests.replay verify [REGISTRY...]
    .venv/bin/python -m integration_tests.replay check --ramp DATE:PER_DAY,...

A REGISTRY is a court registry's id here or its name; none means every one. REPLAY_KEY signs, or the key in the
file REPLAY_KEY_FILE names, and the REGISTRYs of its `records` must be the first ones. Given
REPLAY_WRITERS, comma-separated addresses, `grant` gives each the editor role on its share of the registries,
balanced by rows, `records` under a writer's key writes only its share, and `revoke` takes the roles back.
Rows come from NVNMCHAIN_EXPORT_DIR, and a court registry the old chain at NVNMCHAIN_API has written to since
stops the run. Records go under one 2D nonce key, each of whose nonces lands once and in order, so a second run
at the same time cannot write one twice. A stop that needs a person exits 3; any other failure is safe to rerun,
and a service may restart it. A writing command whose node stops serving starts over once it is back, or exits
after 10 minutes. A key that validators name their fee recipient has its fees paid back to it as it sends.

`check` watches the `records` run of the wallet REPLAY_ADDRESS, REPLAY_ROWS rows in all, every 5 minutes until
it is done, and reports one that has stopped, trails its ramp, runs low on nUSD, is due a payout of the fees held
for it, or had a record fail while it watched, and each payout made. Given TELEGRAM_BOT_TOKEN, it posts those
to the chat TELEGRAM_CHAT_ID, payouts and an hourly status without a sound, and the run's end. For one of
REPLAY_WRITERS, REPLAY_ROWS is that writer's rows and REPLAY_ALL_ROWS every writer's, so it is held to its share of
the ramp. It counts the wallet's record transactions, so a lane that packs records stops it.
"""

import argparse
import csv
import gzip
import http.client
import itertools
import json
import multiprocessing
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from collections import Counter, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import requests
from eth_abi import decode, encode
from eth_account import Account
from eth_contract.erc20 import ERC20
from eth_utils import keccak
from tempo import Builder, Signer, serialize, sign_transaction
from tempo.constants import FEE_MANAGER_ADDRESS, NONCE_ADDRESS, PATH_USD, VALIDATOR_CONFIG_V2_ADDRESS
from web3 import HTTPProvider

from .abi import ANCHORING, ANCHORING_ADDRESS, FEE, NONCE, VALIDATOR_CONFIG_V2
from .anchoring import Page, Record, Registry, bech32
from .tempo_vs_export import ADMIN, CHUNK, EXPORT, FIRST_SEEDED_ID, RECORD, VERSIONS, reader_code

API = os.getenv("NVNMCHAIN_API", "https://api.nvnmchain.io")
SEED_HEIGHT = 2_046_500  # the old chain's block at the export's SEEDED_AT
BASE_FEE_CAP = 12_000_000_000  # TIP-1067's ceiling; a fee under it stalls once full blocks raise the base fee
BASE_FEE_FLOOR = BASE_FEE_CAP // 20  # TIP-1067's floor
FEE_GATE = BASE_FEE_FLOOR * 5 // 4  # the base fee over which a normal lane's blocks get no transactions
TX_GAS_CAP = 30_000_000
GAS_PER_RECORD = 4_470_000  # the corpus' mean: 0.00268 nUSD a record at the floor, measured on a normal lane
WINDOW = 512  # unconfirmed transactions kept in the pool, which holds 1,024 of one nonce key by default
RESEND = 10  # seconds between resends of the oldest sent transaction while it has not landed
STALL = 60  # seconds it may go unlanded before the run exits
OUTAGE = 600  # seconds a node may go without serving before the run exits
FRESH = 10  # seconds a node's head may trail the clock: restarted, it serves an old head until it has caught up
KNOWN = ("already known", "replacement transaction underpriced")  # a send the node already holds, as after a restart
NONCE_KEY = int.from_bytes(b"replay")  # the 2D nonce key records go under
PAYOUT_KEY = int.from_bytes(b"payout")  # the one a key's payouts to itself go under, apart from all it sends
WORKERS = max(1, (os.cpu_count() or 4) - 4)  # signers or verifiers, leaving cores to a node on the same machine
PAGE = 200
REPLAYED = {"timestamp", "created_at", "creator"}  # what the replay sets itself
QUIET = 180  # seconds a check allows without a block, or a record while rows are due: about a stall's restart
EVERY = 300  # seconds between checks
LOG_SPAN = 1000  # blocks a check's log query covers: 20 records a block stay under a node's 20,000 logs a reply
SUMMARY = 3600  # seconds between status lines
BEHIND = 3600  # seconds of its ramp a run may trail: heavy registries alone trail it by minutes
RUNWAY = 7 * 86400  # seconds of the ramp ahead that the wallet's nUSD must pay for
PAYOUT = 86400  # seconds of them it pays for in full even if every fee comes back, which a payout does later
HALT = 3
OFFSET = FIRST_SEEDED_ID - 1  # the old chain's registries before the court ones, which do not carry over
try:
    AHEAD = int(os.getenv("REPLAY_FIRST_ID", 1)) - 1  # the registries made here before the court ones
except ValueError:
    AHEAD = -1  # main halts on it, as on an id below 1


def halt(why: str) -> NoReturn:
    print(why, file=sys.stderr, flush=True)
    raise SystemExit(HALT)


def fetch(path: str, params: dict) -> dict:
    """One answer of the old chain's API, which refuses Python's default User-Agent. Its gateway times out
    when several writers start at once, so a 5xx, a 429 or a timeout is retried for a few minutes."""
    url = f"{API}/{path}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": "tempo-e2e"})
    for wait in (5, 10, 20, 40, 80, None):
        try:
            with urllib.request.urlopen(request, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if wait is None or (e.code < 500 and e.code != 429):
                raise
        except (urllib.error.URLError, TimeoutError):
            if wait is None:
                raise
        time.sleep(wait)


def written_since_seed() -> set[int]:
    """The registries the old chain has added a record to or changed one in after the seed height."""
    ids = set()
    for event in ("add_record", "update_record_status"):
        for page in itertools.count(1):  # a page past the last is an error, so `total` ends it
            query = {"query": f"{event}.registry_id EXISTS AND tx.height>{SEED_HEIGHT}", "limit": 100, "page": page}
            answer = fetch("cosmos/tx/v1beta1/txs", query)
            for tx in answer["tx_responses"]:
                for e in tx["events"]:
                    if e["type"] == event:
                        ids |= {int(a["value"]) for a in e["attributes"] if a["key"] == "registry_id"}
            if page * 100 >= int(answer["total"]):
                break
    return ids


def old_registries() -> list[Registry]:
    """Every registry of the old chain, whose JSON leaves empty fields out and quotes integers."""
    rows = []
    while True:
        query = {"pagination.limit": PAGE, "pagination.offset": len(rows)}
        page = fetch("NVNM-Chain/nvnmchain/anchoring/v1/registries", query)["registries"]
        rows += [Registry(*(int(r[f]) if f == "id" else r.get(f, "") for f in Registry._fields)) for r in page]
        if len(page) < PAGE:
            break
    assert [r.id for r in rows] == list(range(1, len(rows) + 1)), "the old chain's ids have a gap"
    return rows


def rows_of(registry: Registry, seeded: dict[int, dict]) -> list[Record]:
    """A registry's records from the export, in write order. No export file repeats a checksum, so each row is
    its own record."""
    rid, entry = registry.id, seeded[registry.id]
    assert entry["registry"] == registry.name, f"registry {rid} is {registry.name}, the export's {entry}"
    with gzip.open(EXPORT / entry["file"], "rt") as f:
        return [
            Record(r["uri"], r["checksum"], r["checksumAlgo"], r["metadata"], "", r["status"], i, 1, True, rid)
            for i, r in enumerate(map(json.loads, f), 1)
        ]


class Unavailable(RuntimeError):
    """A node's internal error, its answer to a call while it shuts down."""


DOWN = (Unavailable, requests.ConnectionError, requests.Timeout)  # a node that is not serving


class Node:
    def __init__(self, url: str, timeout: float = 300):
        self.url = url
        self.provider = HTTPProvider(url, request_kwargs={"timeout": timeout})
        self.reader = None
        self.served = 0.0  # when it last answered

    def rpc(self, method: str, *params):
        return self.batch(method, [list(params)])[0]

    def batch(self, method: str, params: list[list], *allowed: str) -> list:
        """The node's results in order; an error raises, but one with an `allowed` message gives None."""
        if not params:  # a node answers an empty batch with one error, not a list
            return []
        replies = self.provider.make_batch_request([(method, p) for p in params])
        for reply in replies:
            if "error" in reply and reply["error"].get("message") not in allowed:
                error = Unavailable if reply["error"].get("code") == -32603 else RuntimeError
                raise error(f"{method}: {reply['error']}")
        self.served = time.time()
        return [r.get("result") for r in replies]

    def wait(self, until: float) -> bool:
        """Whether, by `until`, the node answers a call at a head under FRESH seconds old."""
        probe = Node(self.url, FRESH)  # an answer slower than that is no fresh head either
        while time.time() < until:
            time.sleep(5)  # what the failed start sent lands before the next one reads its nonce
            try:
                head = int(probe.rpc("eth_getBlockByNumber", "latest", False)["timestamp"], 16)
                probe.balance(PATH_USD, "latest")
            except DOWN:
                continue
            if time.time() - head < FRESH:
                return time.time() < until
        return False

    def nonce(self, address: str, block: str = "latest", nonce_key: int = 0) -> int:
        """`address`'s next nonce at `block`: the protocol's, or a 2D `nonce_key`'s."""
        if not nonce_key:
            return int(self.rpc("eth_getTransactionCount", address, block), 16)
        data = "0x" + NONCE.fns.getNonce(address, nonce_key).data.hex()
        return int(self.rpc("eth_call", {"to": NONCE_ADDRESS, "data": data}, block), 16)

    def balance(self, address: str, block: str) -> int:
        """`address`'s nUSD at `block`, in millionths."""
        data = "0x" + ERC20.fns.balanceOf(address).data.hex()
        return int(self.rpc("eth_call", {"to": PATH_USD, "data": data}, block), 16)

    def timestamp(self, n: int) -> int:
        return int(self.rpc("eth_getBlockByNumber", hex(n), False)["timestamp"], 16)

    def lifted(self) -> bool:
        """Whether the general lane is far wider than one transaction, as a rehearsal's is."""
        limit = self.rpc("eth_getBlockByNumber", "latest", False)["mainBlockGeneralGasLimit"]
        return int(limit, 16) >= 100 * TX_GAS_CAP

    def check(self, address: str, after: int, until: int) -> int:
        """Stops on any of `address`'s transactions to the contract that failed in blocks after..until, and returns
        `until`: a failed one still took its nonce, so every record sent after it took the wrong id."""
        address, contract = address.lower(), ANCHORING_ADDRESS.lower()
        for receipts in self.batch("eth_getBlockReceipts", [[hex(n)] for n in range(after + 1, until + 1)]):
            for r in receipts:
                # A receipt's `to` is the first call's.
                if r["status"] != "0x1" and r["from"].lower() == address and r["to"] == contract:
                    halt(f"{r['transactionHash']} failed: rebuild the chain, the ids after it are off")
        return until

    def calls(self, datas: list[bytes], override: dict | None = None) -> list[bytes]:
        """One request of `eth_call`s to the contract, answered in order."""
        tail = ["latest"] + ([override] if override else [])
        outs = self.batch("eth_call", [[{"to": ANCHORING_ADDRESS, "data": "0x" + d.hex()}, *tail] for d in datas])
        if "0x" in outs:  # every write would succeed and be lost, so nothing may be sent
            halt(f"{ANCHORING_ADDRESS} answered nothing: no anchoring implementation is deployed behind it")
        return [bytes.fromhex(out[2:]) for out in outs]

    def call(self, data: bytes, override: dict | None = None) -> bytes:
        return self.calls([data], override)[0]

    def record_counts(self, rids: list[int], block: str) -> list[int]:
        """`_recordCount[rid]` of each at `block`, from the mapping at slot 5."""
        slots = ["0x" + keccak(encode(["uint256"] * 2, [rid, 5])).hex() for rid in rids]
        words = self.batch("eth_getStorageAt", [[ANCHORING_ADDRESS, slot, block] for slot in slots])
        return [int(word, 16) for word in words]

    def registries(self) -> list[Registry]:
        rows = []
        while True:
            fn = ANCHORING.fns.registries(0, Page(offset=len(rows), limit=PAGE))
            page = fn.decode(self.call(fn.data))[0]
            rows += page
            if len(page) < PAGE:
                return rows

    def versions(self, rid: int, start: int, count: int) -> list[tuple]:
        """Every version of records start..start+count-1, through tempo_vs_export's bulk reader laid over the
        contract, the chunk halved whenever a call runs out of gas: 500 long records exceed the call's 50M."""
        self.reader = self.reader or {ANCHORING_ADDRESS: {"code": reader_code()}}
        rows, at, chunk = [], start, CHUNK
        while at < start + count:
            n = min(chunk, start + count - at)
            try:
                rows += decode(
                    [RECORD + "[]"], self.call(VERSIONS + encode(["uint64"] * 3, [rid, at, n]), self.reader)
                )[0]
            except RuntimeError as e:
                if "out of gas" not in str(e) or chunk == 1:
                    raise
                chunk //= 2
                continue
            at += n
        return rows


def gas_bound(record: Record) -> int:
    """At most what adding `record` costs: TIP-1000's 250k for each slot its strings, timestamp, packed integers
    and index entries could newly take, plus 1M; measured gas stays within 200k of the slots alone."""
    lengths = [
        len(s.encode()) for s in (record.uri, record.checksum, record.checksum_algo, record.metadata, record.status)
    ]
    return 250_000 * (sum(0 if n == 0 else 1 if n < 32 else 1 + (n + 31) // 32 for n in lengths) + 7) + 1_000_000


def remaining(registry: Registry, rows: list[Record], done: int):
    """Each of `rows` after the `done` the node holds, as calldata and a gas bound."""
    if done < len(rows):
        print(f"{registry.name}: {done} of {len(rows)} rows here", flush=True)
    yield from ((ANCHORING.fns.addRecord(r).data, gas_bound(r)) for r in rows[done:])


def packed(calls):
    """Consecutive calls grouped while their bounds fit one transaction; order is kept, so the ids they take are
    too."""
    batch, total = [], 0
    for data, bound in calls:
        if batch and total + bound > TX_GAS_CAP:
            yield batch
            batch, total = [], 0
        batch.append(data)
        total += bound
    if batch:
        yield batch


SIGNER: tuple  # a pool worker's signer, chain id, fee token and nonce key


def _signer(key: str, chain_id: int, token: str, nonce_key: int) -> None:
    global SIGNER
    SIGNER = Signer(key), chain_id, token, nonce_key


def _tx(signer, chain_id: int, token: str, nonce_key: int, nonce: int, to: str, datas, gas: int, fee: int) -> str:
    """A signed tempo transaction calling `to` once for each calldata."""
    tx = Builder().chain_id(chain_id).gas_limit(gas).max_fee_per_gas(fee).max_priority_fee_per_gas(0)
    tx = tx.nonce(nonce).nonce_key(nonce_key).fee_token(token)
    for data in datas:
        tx.add_call(to=to, value=0, data=data)
    return serialize(sign_transaction(tx.build(), signer))


def _sign(job: tuple[int, list[bytes], int, int]) -> str:
    """A transaction calling the contract, signed in a pool worker."""
    nonce, datas, gas, fee = job
    return _tx(*SIGNER, nonce, ANCHORING_ADDRESS, datas, gas, fee)


def recycle(node: Node, key: str, chain_id: int, token: str, fee: int) -> str | None:
    """Has the fee manager pay the key's wallet the fees held for it, once they pass half of what it has, and gives
    the transaction's hash. While a fork holds them the call fails, and nothing is sent."""
    address = Account.from_key(key).address
    pay, kept = (fn(address, PATH_USD).data for fn in (FEE.fns.distributeFees, FEE.fns.collectedFees))
    held = int(node.rpc("eth_call", {"to": FEE_MANAGER_ADDRESS, "data": "0x" + kept.hex()}, "latest"), 16)
    if 2 * held <= node.balance(address, "latest"):
        return None
    nonce = node.nonce(address, nonce_key=PAYOUT_KEY)
    call = {"from": address, "to": FEE_MANAGER_ADDRESS, "data": "0x" + pay.hex(), "nonceKey": hex(PAYOUT_KEY)}
    estimate = node.provider.make_request("eth_estimateGas", [call | {"nonce": hex(nonce)}])
    if "error" in estimate:
        return None
    gas = int(estimate["result"], 16) * 11 // 10
    raw = _tx(Signer(key), chain_id, token, PAYOUT_KEY, nonce, FEE_MANAGER_ADDRESS, [pay], gas, fee)
    # Refused, say for want of its fee, it is left to the next look.
    return node.provider.make_request("eth_sendRawTransaction", [raw]).get("result")


def split(registries: list[Registry], rows: dict[int, int], k: int) -> list[list[Registry]]:
    """`registries` in k shares of about equal rows, each in id order: the largest goes first, each to the share
    with the fewest rows so far."""
    shares, totals = [[] for _ in range(k)], [0] * k
    for r in sorted(registries, key=lambda r: (-rows[r.id], r.id)):
        i = totals.index(min(totals))
        shares[i].append(r)
        totals[i] += rows[r.id]
    return [sorted(share) for share in shares]


def schedule(spec: str, share: float, done: int):
    """What a writer with `share` of the rows, `done` of them on chain, may have sent by a time: the rows due since
    the first point of `DATE:PER_DAY,...` in UTC, linear between the points and held after the last, so a stop is
    made up. A service's unset variable arrives as an empty spec, which stops rather than send unpaced."""
    try:
        parsed = [
            (datetime.fromisoformat(when), float(per_day))
            for when, per_day in (point.rsplit(":", 1) for point in spec.split(","))
        ]
    except ValueError:
        halt(f"--ramp {spec!r} is not DATE:PER_DAY,...")
    if any(when.utcoffset() for when, _ in parsed):  # read as UTC, it would start the ramp hours off
        halt(f"--ramp {spec!r} has a UTC offset: write its times in UTC")
    points = sorted((when.replace(tzinfo=UTC).timestamp(), per_day * share / 86400) for when, per_day in parsed)

    def due(now: float) -> float:
        total = max(0.0, now - points[-1][0]) * points[-1][1] - done
        for (t0, r0), (t1, r1) in itertools.pairwise(points):
            if (d := min(now, t1) - t0) > 0:
                total += d * (r0 + (r1 - r0) * d / (2 * (t1 - t0)))
        return total

    return due


def send(node: Node, key: str, calls, per_block: int, label: str, pace=None, nonce_key=0, nonce=None) -> None:
    """Sends the calls in order from one key, at most `per_block` transactions a block, which workers sign up to a
    block ahead so each goes out as its block starts. A lane far wider than one transaction is filled by declared gas
    anyway, so there every transaction declares the cap and packs calls under it by their bounds; a normal lane needs
    each call's estimate to fit several a block. `pace(now)`, the records this run may have sent by `now`, holds the
    calls to it. On a normal lane a block whose base fee is over FEE_GATE gets none: the replay waits out a busy
    chain, and what the pace owes goes out once the fee falls. The transactions take `nonce_key`'s nonces from
    `nonce` on: by default the protocol's, from its next free one. Every EVERY seconds the key's wallet has what
    `recycle` finds held for it paid out."""
    address = Account.from_key(key).address
    chain_id = int(node.rpc("eth_chainId"), 16)
    fee = max(2 * int(node.rpc("eth_gasPrice"), 16), BASE_FEE_CAP)
    fn = FEE.fns.userTokens(address)
    token = fn.decode(
        bytes.fromhex(node.rpc("eth_call", {"to": FEE_MANAGER_ADDRESS, "data": "0x" + fn.data.hex()}, "latest")[2:])
    )
    token = PATH_USD if int(token, 16) == 0 else token
    lifted = node.lifted()
    txs = packed(calls) if lifted else ([data] for data, _ in calls)
    call = {"from": address, "to": ANCHORING_ADDRESS, "nonceKey": hex(nonce_key)}
    nonce = node.nonce(address, "pending") if nonce is None else nonce
    checked = int(node.rpc("eth_blockNumber"), 16)
    last_block, budget, sent, start, signed, held, recycled = None, 0, 0, time.time(), [], 0, 0.0
    flying, seen, since, tries, dearer = deque(), nonce, time.time(), 0, fee  # jobs sent and not landed, oldest first

    def landed() -> int:
        """The key's next nonce on chain. A resend is dearer, so it replaces the copy the node holds at that nonce,
        which a pool before tempo#9266 can park for good."""
        nonlocal seen, since, tries, dearer
        now = node.nonce(address, nonce_key=nonce_key)
        for _ in range(min(now - seen, len(flying))):
            flying.popleft()
        if now != seen or not flying:
            seen, since, tries, dearer = now, time.time(), 0, fee
        elif (waited := time.time() - since) > STALL:
            sys.exit(f"{label}: nonce {now} has not landed in {STALL}s, though sent again {tries} times")
        elif waited > RESEND * (tries + 1):
            tries += 1
            for _ in range(STALL // RESEND):  # enough to pass the copy a stalled run left
                dearer = dearer * 11 // 10 + 1  # a replacement needs 10% more than what it replaces
                if node.batch("eth_sendRawTransaction", [[pool.apply(_sign, [(*flying[0], dearer)])]], *KNOWN)[0]:
                    print(f"{label}: nonce {now} resent at {dearer / fee:.2f}x the fee after {waited:.0f}s", flush=True)
                    break
        return now

    with multiprocessing.Pool(WORKERS, _signer, (key, chain_id, token, nonce_key)) as pool:
        while True:
            block = int(node.rpc("eth_blockNumber"), 16)
            if block != last_block:
                last_block, budget = block, per_block
                checked = node.check(address, checked, block)
                if time.time() - recycled >= EVERY:
                    recycled = time.time()
                    recycle(node, key, chain_id, token, fee)
                if not lifted:  # a rehearsal's wide lane pays the cap by design
                    base_fee = int(node.rpc("eth_getBlockByNumber", hex(block), False)["baseFeePerGas"], 16)
                    if FEE_GATE < base_fee <= BASE_FEE_CAP:  # a fixed pre-T7 fee, over the cap, never falls
                        budget, held = 0, held + 1
                    # What is in the pool lands whatever the fee, so it holds at most per_block.
                    budget = max(0, budget - (nonce - len(signed) - landed()))
            out, signed = signed[:budget], signed[budget:]
            for part in itertools.batched(out, 250):
                node.batch("eth_sendRawTransaction", [[raw] for raw, _ in part], *KNOWN)
                flying += (job for _, job in part)
            budget -= len(out)
            room = min(WINDOW - (nonce - landed()), per_block - len(signed))
            if pace:
                room = min(room, int(pace(time.time())) - sent)
            chunk = list(itertools.islice(txs, max(room, 0)))
            if lifted:
                gases = [TX_GAS_CAP] * len(chunk)
            else:
                # Told its nonce: a nonce key's first costs 250k more than its later ones.
                estimates = node.batch(
                    "eth_estimateGas",
                    [[{**call, "data": "0x" + data.hex(), "nonce": hex(nonce + i)}] for i, [data] in enumerate(chunk)],
                )
                gases = [min(TX_GAS_CAP, int(e, 16) * 11 // 10) for e in estimates]
            jobs = [(nonce + i, tx, g) for i, (tx, g) in enumerate(zip(chunk, gases))]
            signed += zip(pool.map(_sign, [(*job, fee) for job in jobs], chunksize=25), jobs)
            rows = sum(map(len, chunk))
            nonce, sent = nonce + len(chunk), sent + rows
            if sent // 10_000 != (sent - rows) // 10_000:
                print(
                    f"{label}: {sent} sent, block {block}, {sent / (time.time() - start):.0f}/s, {held} blocks held",
                    flush=True,
                )
            if chunk:
                continue
            if room > 0 and not signed:
                break
            time.sleep(0.2 if pace else 0.01)  # nothing to sign yet, or what is signed waits for the next block
        while landed() < nonce:  # in the pool's block: a resend signs there
            time.sleep(0.2)
    node.check(address, checked, int(node.rpc("eth_blockNumber"), 16))
    print(f"{label}: {sent} confirmed in {time.time() - start:.0f}s, {held} blocks held for the base fee", flush=True)


def differ(ours: list, theirs: list, fields: tuple[str, ...]) -> tuple[Counter, int]:
    """How many rows differ in each field, and how many of those differences, plus rows only one side has, are
    not the replay's own."""
    tally = Counter(f for mine, old in zip(ours, theirs) for f, a, b in zip(fields, mine, old) if a != b)
    return tally, abs(len(ours) - len(theirs)) + sum(n for f, n in tally.items() if f not in REPLAYED)


def report(what: str, here: int, there: int, tally: Counter) -> None:
    listed = ", ".join(f"{f} {n}" for f, n in tally.items()) or "none"
    print(f"{what}: {here} here, {there} on the old chain; fields that differ: {listed}", flush=True)


VERIFIER: tuple  # a pool worker's node and the seeded court registries' export entries


def _verifier(url: str, seeded: dict[int, dict]) -> None:
    global VERIFIER
    VERIFIER = Node(url), seeded


def _verified(registry: Registry) -> tuple[Counter, int, int, int, list[str]]:
    """One registry checked in a pool worker: `differ`'s tally and count, the rows here and on the old chain,
    and the checksums its records hold."""
    node, seeded = VERIFIER
    want = rows_of(registry, seeded)
    got = node.versions(registry.id, 1, (want[-1].record_id if want else 0) + 1)
    tally, wrong = differ(got, want, Record._fields)
    return tally, wrong, len(got), len(want), [r.checksum for r in want if r.index == 1]


def verify(node: Node, old: list[Registry], chosen: list[Registry], seeded: dict[int, dict]) -> int:
    """Every court registry, the chosen ones' records, and the order a checksum several of them hold lists them in."""
    here = node.registries()[AHEAD : AHEAD + len(old)]
    tally, bad = differ(here, old, Registry._fields)
    report("registries", len(here), len(old), tally)

    ours, theirs, total, held, start = 0, 0, Counter(), {}, time.time()
    with multiprocessing.Pool(WORKERS, _verifier, (node.url, seeded)) as pool:
        checked = zip(chosen, pool.imap(_verified, chosen))
        for i, (registry, (tally, wrong, got, want, checksums)) in enumerate(checked, 1):
            if wrong:
                report(registry.name, got, want, tally)
            bad, ours, theirs, total = bad + wrong, ours + got, theirs + want, total + tally
            for checksum in checksums:
                held.setdefault(checksum, []).append(registry.id)
            if i % 100 == 0 and i < len(chosen):
                print(f"verify: {i} of {len(chosen)} registries, {ours} rows in {time.time() - start:.0f}s", flush=True)
    report(f"records of {len(chosen)} registries", ours, theirs, total)

    # The old chain lists a checksum's registries by id; the contract in the order their first versions landed.
    shared, missing, unordered = [(c, ids) for c, ids in held.items() if len(ids) > 1], 0, 0
    for i in range(0, len(shared), 100):
        chunk = shared[i : i + 100]
        fns = [ANCHORING.fns.records(0, c, 0, 0, Page(limit=50)) for c, _ in chunk]
        for (_, ids), fn, out in zip(chunk, fns, node.calls([fn.data for fn in fns])):
            here = [r[9] for r in fn.decode(out)[0] if r[9] in ids]
            if len(here) < len(ids):  # a registry's copy has not landed yet
                missing += 1
            elif here != ids:
                unordered += 1
    print(
        f"checksums several of them hold: {len(shared)}, missing here: {missing}, listed out of id order: {unordered}",
        flush=True,
    )
    return bad + missing + unordered


def check(
    node: Node, address: str, ramp: str, rows: int, share: float, seen: tuple[int, int, int] | None
) -> tuple[tuple[int, int, int], int, list[str], str, list[str]]:
    """The next check's `seen`, then the rows written by the records run of `address`, `rows` rows on `share` of
    `ramp`, the payouts of held fees to it since `seen`, its status and what is wrong with it, read from the chain
    alone. `seen` is a check's head, the nonce there and how far the nonces have run ahead of the records; the first
    check takes None."""
    if node.lifted():  # packed there, the records outnumber the transactions the nonce counts
        halt("check counts a record a transaction, which a lifted lane packs")
    now, head = time.time(), int(node.rpc("eth_blockNumber"), 16)
    quiet = max(bisect_right(range(head + 1), now - QUIET, key=node.timestamp) - 1, 0)  # the last block QUIET old
    written, earlier = node.nonce(address, hex(head), NONCE_KEY), node.nonce(address, hex(quiet), NONCE_KEY)
    # A failed record takes its nonce too, so the nonces since `seen`, or since QUIET ago, are held against the
    # wallet's AddRecord events. Payouts to it in those blocks are news, whoever sent them.
    since, base, ahead = seen or (quiet, earlier, 0)
    wallet, token = ("0x" + a[2:].lower().rjust(64, "0") for a in (address, PATH_USD))
    logs = (
        {"address": ANCHORING_ADDRESS, "topics": ["0x" + ANCHORING.events.AddRecord.topic.hex(), wallet]},
        {"address": FEE_MANAGER_ADDRESS, "topics": ["0x" + FEE.events.FeesDistributed.topic.hex(), wallet, token]},
    )
    spans = [(a, min(a + LOG_SPAN - 1, head)) for a in range(since + 1, head + 1, LOG_SPAN)]
    found = node.batch("eth_getLogs", [[f | {"fromBlock": hex(a), "toBlock": hex(b)}] for f in logs for a, b in spans])
    added, payouts = found[: len(spans)], found[len(spans) :]
    ahead += written - base - sum(map(len, added))
    paid = [
        f"{int(log['data'], 16) / 1e6:,.2f} nUSD of held fees paid out in {log['transactionHash']}"
        for span in payouts
        for log in span
    ]
    due = schedule(ramp, share, 0)
    owed = int(min(due(now), rows)) - written
    late = now - bisect_right(range(int(now)), written, key=due)  # seconds since the ramp passed what is written
    balance = node.balance(address, hex(head)) / 1e6
    # With no NVNM fork scheduled, a fee goes whole to its block's fee recipient and anyone may have it paid out, so
    # a wallet that validators name gets `back` of its fees, `held` until then. The schedule tells, not a payout
    # going through: N1 splits a fee and holds it, and a fork that pays out again need not undo the split.
    held = back = 0.0
    forks = (node.batch("tempo_forkSchedule", [[]], "Method not found")[0] or {}).get("schedule")
    if forks is not None and not any(fork["name"].startswith("N") for fork in forks):
        kept = {"to": FEE_MANAGER_ADDRESS, "data": "0x" + FEE.fns.collectedFees(address, PATH_USD).data.hex()}
        active = VALIDATOR_CONFIG_V2.fns.getActiveValidators()
        validators = {"to": VALIDATOR_CONFIG_V2_ADDRESS, "data": "0x" + active.data.hex()}
        kept, validators = node.batch("eth_call", [[kept, hex(head)], [validators, hex(head)]])
        held = int(kept, 16) / 1e6
        recipients = [v[4].lower() for v in active.decode(bytes.fromhex(validators[2:]))]
        back = recipients.count(address.lower()) / max(len(recipients), 1)
    # Priced at the recent base fee, not by how far the balance fell, which other transfers move too.
    fees = node.rpc("eth_feeHistory", hex(1000), hex(head), [])["baseFeePerGas"]
    each = GAS_PER_RECORD * sum(int(f, 16) for f in fees) / len(fees) / 1e18
    # The rows on chain by the end of each PAYOUT of the runway. By then the wallet has paid for all of them, and has
    # `back` of what the ones before that PAYOUT cost back.
    by = (min(due(now + t), rows) for t in range(PAYOUT, RUNWAY + 1, PAYOUT))
    there = list(itertools.accumulate(by, max, initial=written))
    need = each * max(b - written - back * (a - written) for a, b in itertools.pairwise(there))
    funds = f"{balance:,.2f} nUSD" + (f" and {held:,.2f} held" if held else "")
    status = f"{written:,} of {rows:,} rows, {max(owed, 0):,} due, {funds}, {need:,.2f} needed"
    problems = []
    if ahead:
        problems.append(f"record transactions outnumber records by {ahead}: one failed, and the ids after it are off")
    if (idle := now - node.timestamp(head)) > QUIET:
        problems.append(f"no block in {idle / 60:.0f} min")
    if owed > 0 and written == earlier:
        problems.append(f"no record in {QUIET // 60} min with {owed:,} rows due")
    if owed > 0 and late > BEHIND:
        problems.append(f"{late / 3600:.1f} h behind its ramp, {owed:,} rows")
    if need > balance + held:
        problems.append(f"{funds}, {need:,.2f} needed for the next {RUNWAY // 86400} days at {each:.5f} each")
    if held > balance:  # held fees pay for nothing
        problems.append(f"{funds}: have the held fees paid out with distributeFees")
    return (head, written, ahead), written, paid, status, problems


def tell(text: str, quiet: bool = False) -> None:
    """Prints `text`, and posts it to Telegram given TELEGRAM_BOT_TOKEN, `quiet` without a sound."""
    print(text, flush=True)
    if token := os.getenv("TELEGRAM_BOT_TOKEN"):
        message = {"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text, "disable_notification": quiet}
        body = json.dumps(message).encode()
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            urllib.request.urlopen(urllib.request.Request(url, body, {"content-type": "application/json"}), timeout=30)
        except urllib.error.HTTPError as e:  # Telegram's answer, without the URL, which holds the token
            try:
                why = e.read().decode(errors="replace")[:200]
            except (OSError, http.client.HTTPException):  # an answer that stalls or is cut off
                why = e.reason
            print(f"telegram refused it: {e.code} {why}", file=sys.stderr, flush=True)
        # Also a reply that stalls, is cut off or is not HTTP, which urllib raises as it is.
        except (OSError, http.client.HTTPException) as e:
            print(f"telegram unreachable: {e}", file=sys.stderr, flush=True)
    else:
        print("not posted: TELEGRAM_BOT_TOKEN is not in the environment", file=sys.stderr, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["registries", "ids", "grant", "records", "revoke", "handover", "verify", "check"])
    ap.add_argument("registries", nargs="*", help="ids or names, for all but registries, ids and check; none means all")
    ap.add_argument("--rpc", default=os.getenv("TEMPO_RPC", "http://127.0.0.1:8545"))
    ap.add_argument(
        "--per-block",
        type=int,
        default=os.getenv("REPLAY_PER_BLOCK", 2),
        help="transactions a block, also after a stop, and none while the base fee is a quarter over its floor; "
        "2 records a block stay under TIP-1067's 10M gas target",
    )
    ap.add_argument("--ramp", help="for records and check: DATE:PER_DAY,... in UTC, the writers' rate together")
    ap.add_argument("--owner", help="for handover: the address that takes each registry's admin role from the key")
    args = ap.parse_args()
    try:  # an image sets VCS_REF; a checkout, as systemd runs, has its HEAD
        ref = os.getenv("VCS_REF") or subprocess.check_output(
            ["git", "-C", Path(__file__).parent, "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
        )
    except (OSError, subprocess.CalledProcessError):
        ref = "unknown"
    print(f"replay {args.cmd} at commit {ref.strip()}", file=sys.stderr, flush=True)

    node = Node(args.rpc)
    if args.cmd == "ids":
        out = csv.writer(sys.stdout)
        out.writerow(["id", "name"])
        out.writerows(r[:2] for r in node.registries())
        return
    if args.cmd == "check":
        try:
            address, rows = os.environ["REPLAY_ADDRESS"], int(os.environ["REPLAY_ROWS"])
            share = rows / int(os.getenv("REPLAY_ALL_ROWS", rows))  # as `records` gives a writer the ramp
        except (KeyError, ValueError, ZeroDivisionError):
            halt("check needs REPLAY_ADDRESS, REPLAY_ROWS and, for one of several writers, REPLAY_ALL_ROWS")
        posted, seen = 0.0, None  # when a status line last went out, and the last check's `seen`
        while True:
            try:
                seen, written, paid, status, problems = check(node, address, args.ramp or "", rows, share, seen)
            except Exception as e:  # a check that cannot run is news too
                written, paid, status, problems = 0, [], "unknown", [f"check failed: {e}"]
            print(f"{datetime.now(UTC):%H:%M:%S} check: {status}", flush=True)
            for payout in paid:
                tell(f"replay: {payout}", quiet=True)
            if problems:
                tell("\n".join(f"replay: {p}" for p in problems))
            elif written >= rows:
                tell(f"replay: done, {status}")
                return
            elif time.time() - posted >= SUMMARY:
                tell(f"replay: {status}", quiet=True)
                posted = time.time()
            time.sleep(EVERY)
    if AHEAD < 0:  # an empty contract would pass the check of the registries here
        halt("REPLAY_FIRST_ID is a registry id: 1 or more")
    names = json.loads((EXPORT / "registries.json").read_text())
    court = old_registries()[OFFSET : OFFSET + len(names)]
    assert [r.name for r in court] == [r["name"] for r in names], "the export's registries are not one run of ids"
    old = [r._replace(id=r.id - OFFSET + AHEAD) for r in court]
    chosen = old
    if args.registries:
        found = {arg: [r for r in old if str(r.id) == arg or r.name == arg] for arg in args.registries}
        if wrong := [arg for arg, matches in found.items() if len(matches) != 1]:
            halt(f"not one court registry's id or name: {' '.join(wrong)}")
        # Once each: named twice, a registry's last rows would be sent again and land as second versions.
        chosen = sorted({matches[0] for matches in found.values()})
    files = {f["registry"]: f for f in json.loads((EXPORT / "manifest.json").read_text())["files"]}
    seeded = {r.id: files[r.name] for r in old}
    # Rows come from the export alone, so one the old chain added since would be left out.
    if changed := sorted({i - OFFSET + AHEAD for i in written_since_seed()} & seeded.keys()):
        halt("written on the old chain since the export: " + " ".join(seeded[i]["registry"] for i in changed))

    if args.cmd == "verify":
        raise SystemExit(1 if verify(node, old, chosen, seeded) else 0)

    down = time.time()  # when the node stopped serving
    while True:
        began = time.time()
        try:
            return run(node, args, old, chosen, seeded)
        except DOWN as e:
            # It served this start only if it went on answering for a stall's length: one request can hang longer.
            if node.served - began > STALL:
                down = time.time()
            print(f"{args.cmd}: {e}; starting over once the node serves again", file=sys.stderr, flush=True)
            if not node.wait(down + OUTAGE):
                raise


def run(node: Node, args: argparse.Namespace, old: list[Registry], chosen: list[Registry], seeded: dict) -> None:
    """One start of a writing command, which resumes from what the node holds."""
    try:
        key = (os.getenv("REPLAY_KEY") or Path(os.environ["REPLAY_KEY_FILE"]).read_text()).strip()
        address = Account.from_key(key).address
    except (OSError, KeyError, ValueError):  # the error stays unprinted: its message could hold the key
        halt("no usable key in REPLAY_KEY or REPLAY_KEY_FILE")
    creator = bech32(address)
    print(f"signing as {creator}" + ("" if creator == ADMIN else f", not {ADMIN}"), flush=True)
    # Registries and roles resume from what landed: wait out this key's pending transactions, which a node
    # restart drops.
    while args.cmd != "records" and node.nonce(address, "pending") > node.nonce(address):
        time.sleep(0.5)
    # Each court registry must sit at its id here, or roles and records would go to another registry.
    here = [r[1] for r in node.registries()]
    made = here[AHEAD : AHEAD + len(old)]
    if len(here) < AHEAD or made != [r.name for r in old[: len(made)]]:
        halt(f"the registries here from id {AHEAD + 1} on are not the court ones in order: check REPLAY_FIRST_ID")
    if args.cmd == "registries":
        todo = old[len(made) :]
        print(f"{len(made)} court registries here, {len(todo)} to send", flush=True)
        # A registry each to a transaction: there are only a few thousand.
        calls = ((ANCHORING.fns.addRegistry(r.name, r.description, r.metadata).data, TX_GAS_CAP) for r in todo)
        send(node, key, calls, args.per_block, "registries")
        return

    writers = [w.lower() for w in os.getenv("REPLAY_WRITERS", "").split(",") if w]
    rows = {r.id: seeded[r.id]["records"] for r in chosen}
    shares = dict(zip(writers, split(chosen, rows, len(writers)))) if writers else {}

    def holding(pairs: list[tuple[int, str]], *roles: str) -> list[bool]:
        """Whether each address holds any of `roles` on its registry."""
        held = [False] * len(pairs)
        for role in roles:
            calls = [ANCHORING.fns.hasRole(keccak(f"registry:{rid}:{role}".encode()), who).data for rid, who in pairs]
            held = [h or any(out) for h, out in zip(held, node.calls(calls))]
        return held

    def send_roles(cmd: str, role: str, pairs: list[tuple[int, str]]) -> None:
        """Grants or revokes `role` for each address on its registry. Pairs already done are skipped, so a rerun
        sends what is left."""
        held = holding(pairs, role)
        if cmd == "grant":
            fn, todo = ANCHORING.fns.grantRole, [p for p, h in zip(pairs, held) if not h]
        else:
            fn, todo = ANCHORING.fns.revokeRole, [p for p, h in zip(pairs, held) if h]
        print(f"{len(todo)} of {len(pairs)} roles to {cmd}", flush=True)
        send(node, key, ((fn(rid, "", who, role).data, TX_GAS_CAP) for rid, who in todo), args.per_block, cmd)

    if args.cmd in ("grant", "revoke"):
        send_roles(args.cmd, "editor", [(r.id, w) for w, share in shares.items() for r in share])
        return
    if args.cmd == "handover":
        if not args.owner or args.owner.lower() == address.lower():
            halt("handover needs --owner, an address other than the key's")
        # Grant first: the contract refuses to revoke a registry's last admin.
        send_roles("grant", "admin", [(r.id, args.owner) for r in chosen])
        send_roles("revoke", "admin", [(r.id, address) for r in chosen])
        return

    if writers:
        if (chosen := shares.get(address.lower())) is None:
            halt(f"{address} is not one of REPLAY_WRITERS")
        if not all(holding([(r.id, address) for r in chosen], "editor")):  # else every write would fail on chain
            halt(f"{address} lacks the editor role on part of its share: grant first")
    elif chosen != old[: len(chosen)]:
        # So nonce n is the n-th row whatever a run names, and a checksum several registries hold lands in id order.
        halt("records go in id order: name the first registries to stop early, or none")
    elif not all(holding([(r.id, address) for r in chosen], "admin", "editor")):
        halt(f"{address} lacks the admin or editor role on part of the registries: the wrong key?")
    mine = sum(rows[r.id] for r in chosen)
    # The nonce and every count are read at one block, so a second run signs the same record for the same nonce.
    # Where a transaction is one record they must agree, the one wallet's over every court registry and a writer's
    # over its share: a failed one took a nonce and added nothing. A lifted lane packs records, so a rehearsal
    # relies on `verify`.
    block = node.rpc("eth_blockNumber")
    have = dict(zip(seeded, node.record_counts(list(seeded), block)))
    done = sum(have[r.id] for r in chosen)
    nonce, landed = node.nonce(address, block, NONCE_KEY), done if writers else sum(have.values())
    if nonce != landed and not node.lifted():
        halt(f"{nonce} record transactions but {landed} records: one failed, or something else wrote a record")
    # Each writer takes the ramp in proportion to its rows, so they all finish together. With none left it would
    # only hold the run until it reached the rows on chain.
    pace = schedule(args.ramp, mine / sum(rows.values()), done) if args.ramp is not None and done < mine else None
    due = f"{max(0, pace(time.time())):,.0f} due now" if pace else "unpaced"
    print(f"writing {len(chosen)} registries, {mine} rows, {due}", flush=True)
    calls = itertools.chain.from_iterable(remaining(r, rows_of(r, seeded), have[r.id]) for r in chosen)
    send(node, key, calls, args.per_block, "records", pace, NONCE_KEY, nonce)


if __name__ == "__main__":
    main()
