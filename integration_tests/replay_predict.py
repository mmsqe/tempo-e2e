"""Predicts a records replay from its ramp: when it ends, where it trails the ramp and the nUSD it spends.

    .venv/bin/python -m integration_tests.replay_predict [REGISTRY...] [--ramp DATE:PER_DAY,...] [--per-block N]
    uv run --no-sync --with matplotlib python -m integration_tests.replay_predict --png predict.png

The REGISTRYs, REPLAY_FIRST_ID, REPLAY_RAMP and REPLAY_PER_BLOCK are `replay records`'s; unset, the last two come
from systemd/replay.env.example.
"""

import argparse
import json
import math
import os
from bisect import bisect_left
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from eth_contract.erc20 import ERC20
from tempo.constants import FEE_MANAGER_ADDRESS, PATH_USD

from .replay import AHEAD, BASE_FEE_CAP, BASE_FEE_FLOOR, FEE_GATE, GAS_PER_RECORD, TX_GAS_CAP, Node, schedule
from .tempo_vs_export import EXPORT

PACKED = 4.9  # records a transaction on a lifted lane, where the corpus took 2.44M transactions
GAS_TARGET = 10_000_000  # TIP-1067's
STEP = 60  # seconds
SPAN = 100_000  # blocks a log query may cover, by a node's default
EXAMPLE = Path(__file__).parent.parent / "systemd" / "replay.env.example"
COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"]  # one a line


class Run(NamedTuple):
    points: list[tuple]  # (seconds from the ramp's start, rows on chain, nUSD spent) after each STEP from 0, to the end
    behind: float | None  # the seconds at which it first trails the ramp
    over: float | None  # the seconds at which it first would pass the gas target


def simulate(due, rows: int, start: float, block_time: float, a_block: float, lifted: bool) -> Run:
    """A replay of `rows` alone on its lane and never stopped, for a year at most: each STEP it sends what the ramp
    `due` allows, at most `a_block` records a block. A record costs GAS_PER_RECORD, at the floor in a STEP whose
    blocks stay under the gas target. Past it a `lifted` lane pays the base fee cap, which the fee reaches in
    minutes, and `send` holds a normal one to about the target at under FEE_GATE, as measured."""
    blocks = STEP / block_time
    lane, target = a_block * blocks, GAS_TARGET * blocks / GAS_PER_RECORD  # records a STEP
    most, past = (lane, BASE_FEE_CAP) if lifted else (min(lane, target), FEE_GATE)
    points, behind, over = [(0, 0.0, 0.0)], None, None
    while points[-1][1] < rows and len(points) <= 365 * 86400 // STEP:
        t, sent, spent = points[-1]
        t += STEP
        want = min(due(start + t), rows) - sent
        n = min(want, most)
        fee = past if min(want, lane) > target else BASE_FEE_FLOOR
        if behind is None and want - n >= 1:
            behind = t
        if over is None and fee != BASE_FEE_FLOOR:
            over = t
        if sent + n >= rows:  # the last row goes out part way through this STEP, at the pace it could keep
            t -= STEP * (1 - n / min(due(start + t) - sent, most))
        points.append((t, sent + n, spent + n * GAS_PER_RECORD * fee / 1e18))
    return Run(points, behind, over)


def held(node: Node, rids: list[int], rows: int, start: float, size: int, payer: str | None) -> list[tuple]:
    """Points as a `Run`'s, read from the node about every `size` seconds of its blocks, from the ramp's start to the
    block that holds all `rows` of registries `rids`, or else its head. The nUSD is how far `payer`'s balance has
    fallen, plus what it was sent since and less what it sent those senders, so neither a top-up nor a drain that is
    refunded moves it, though nUSD it sends anyone else counts as spent; None without a payer."""

    def count(n: int) -> int:
        return sum(node.record_counts(rids, hex(n)))

    head = int(node.rpc("eth_blockNumber"), 16)
    lo = bisect_left(range(head + 1), start, key=node.timestamp)
    if lo > head:
        return []
    hi = min(head, lo + bisect_left(range(lo, head + 1), rows, key=count))
    every = max(1, round(size * (hi - lo) / max(1, node.timestamp(hi) - node.timestamp(lo))))
    blocks = [*range(lo, hi, every), hi]
    if not payer:
        return [(node.timestamp(n) - start, count(n), None) for n in blocks]

    def word(address: str) -> str:
        return "0x" + address[2:].lower().rjust(64, "0")

    def transfers(sender, to) -> list[dict]:
        """The nUSD transfers of the blocks whose sender and recipient topics are these."""
        topics = ["0x" + ERC20.events.Transfer.topic.hex(), sender, to]
        return [
            log
            for a in range(lo, hi + 1, SPAN)
            for log in node.rpc(
                "eth_getLogs",
                {"address": PATH_USD, "topics": topics, "fromBlock": hex(a), "toBlock": hex(min(a + SPAN - 1, hi))},
            )
        ]

    # A fee's refund is no transfer, so what `payer` was sent is a top-up or a drain coming back. The fee manager is
    # no such sender: the transfers to it are the fees.
    got = transfers(None, word(payer))
    senders = sorted({log["topics"][1] for log in got} - {word(FEE_MANAGER_ADDRESS)})
    back = transfers(word(payer), senders) if senders else []
    moves = [
        (int(log["blockNumber"], 16), int(log["data"], 16) * sign)
        for logs, sign in ((got, 1), (back, -1))
        for log in logs
    ]
    before = node.balance(payer, hex(max(lo - 1, 0)))
    return [
        (
            node.timestamp(n) - start,
            count(n),
            (before - node.balance(payer, hex(n)) + sum(v for b, v in moves if b <= n)) / 1e6,
        )
        for n in blocks
    ]


def plot(path: str, title: str, start: float, size: int, unit: str, rows: int, lines: dict, limits: dict) -> None:
    """Rows on chain, rows a `unit` and nUSD spent for each of `lines`, a label to its points, with `limits`, each a
    label to rows a `unit`, across the rates."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.ticker import EngFormatter

    surface, muted, grid, axis = "#fcfcfb", "#898781", "#e1e0d9", "#c3c2b7"
    fig, axes = plt.subplots(3, 1, figsize=(10, 11), facecolor=surface, sharex=True, gridspec_kw={"hspace": 0.3})
    on_chain, rate, cost = axes
    for ax, name in zip(axes, ("Rows on chain", f"Rows a {unit}", "nUSD spent")):
        ax.set_facecolor(surface)
        ax.set_title(name, loc="left", fontsize=12, fontweight="bold")
        ax.grid(axis="y", color=grid, linewidth=0.8)
        ax.spines[["top", "right", "left"]].set_visible(False)
        ax.spines["bottom"].set_color(axis)
        ax.tick_params(length=0, colors=muted)
        ax.yaxis.set_major_formatter(EngFormatter(sep=""))

    top = 0.0
    for (label, points), color in zip(lines.items(), COLORS):
        dates = [datetime.fromtimestamp(start + t, UTC) for t, _, _ in points]
        style = {"color": color, "linewidth": 2, "marker": "o" if len(points) == 1 else None}  # one point is no line
        on_chain.plot(dates, [n for _, n, _ in points], label=label, **style)
        # Each rate is over its own span, so a part of a `unit` does not draw as a fall; a few blocks give none.
        spans = zip(dates[1:], points[1:], points)
        rates = [(d, (n - m) * size / (t - s)) for d, (t, n, _), (s, m, _) in spans if t - s >= size / 2]
        rate.plot([d for d, _ in rates], [r for _, r in rates], **style)
        top = max([top, *(r for _, r in rates)])
        if points[-1][2] is not None:
            cost.plot(dates, [c for _, _, c in points], **style)
    for label, limit in limits.items():
        if limit <= 2 * top:  # one far above the lines would flatten them
            rate.axhline(limit, color=muted, linewidth=1, linestyle=(0, (4, 3)))
            rate.text(0.005, limit, label, transform=rate.get_yaxis_transform(), va="bottom", color=muted, fontsize=9)

    on_chain.axhline(rows, color=axis, linewidth=1)
    for ax in axes:
        ax.set_ylim(bottom=0)
    dated = mdates.ConciseDateFormatter(cost.xaxis.get_major_locator(), tz=UTC, show_offset=False)
    cost.xaxis.set_major_formatter(dated)
    cost.set_xlabel("UTC", color=muted, loc="right")
    on_chain.legend(frameon=False, loc="center left")
    fig.suptitle(title, x=0.125, y=0.94, ha="left", fontsize=13, fontweight="bold")
    fig.savefig(path, dpi=150, bbox_inches="tight", facecolor=surface)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("registries", nargs="*", metavar="REGISTRY", help="ids or names; none means every one")
    ap.add_argument("--ramp", default=os.getenv("REPLAY_RAMP"), help="DATE:PER_DAY,...")
    ap.add_argument("--per-block", type=int, default=os.getenv("REPLAY_PER_BLOCK") or None)
    ap.add_argument("--block-times", default="0.55", help="seconds, comma-separated: a prediction for each")
    ap.add_argument("--lane-gas", type=int, default=30_000_000, help="the general lane's gas a block")
    ap.add_argument("--png", help="draw it to this file; needs matplotlib")
    ap.add_argument("--rpc", default=os.getenv("TEMPO_RPC", "http://127.0.0.1:8545"))
    ap.add_argument("--actual", action="store_true", help="add what the node at --rpc holds since the ramp began")
    ap.add_argument("--payer", help="for --actual: the wallet that pays for the records, to add its nUSD spent")
    args = ap.parse_args()
    if AHEAD < 0:
        ap.error("REPLAY_FIRST_ID is a registry id: 1 or more")
    if args.png and len(args.block_times.split(",")) + args.actual > len(COLORS):
        ap.error(f"--png draws {len(COLORS)} lines at most, the node's among them: give fewer --block-times")
    if not (args.ramp and args.per_block):  # read only then: the replay's image leaves the example out
        example = dict(line.split("=", 1) for line in EXAMPLE.read_text().splitlines() if line and line[0] != "#")
        args.ramp = args.ramp or example["REPLAY_RAMP"]
        args.per_block = args.per_block or int(example["REPLAY_PER_BLOCK"])

    names = [r["name"] for r in json.loads((EXPORT / "registries.json").read_text())]
    records = {f["registry"]: f["records"] for f in json.loads((EXPORT / "manifest.json").read_text())["files"]}
    ids = {str(i + AHEAD): i for i in range(1, len(names) + 1)} | {name: i for i, name in enumerate(names, 1)}
    if wrong := [r for r in args.registries if r not in ids]:
        ap.error(f"not a court registry's id or name: {' '.join(wrong)}")
    # Each once, as `replay records` takes them.
    rids = sorted({ids[r] for r in args.registries}) or list(range(1, len(names) + 1))
    rows = sum(records[names[i - 1]] for i in rids)
    # A lifted lane, as `Node.lifted` tells one, packs records under each transaction's TX_GAS_CAP; a normal one
    # takes a record a transaction, declared at its estimate plus 10%.
    if lifted := args.lane_gas >= 100 * TX_GAS_CAP:
        a_block = min(args.per_block, args.lane_gas // TX_GAS_CAP) * PACKED
    else:
        a_block = min(args.per_block, args.lane_gas * 10 // (GAS_PER_RECORD * 11))
    due = schedule(args.ramp, 1.0, 0)
    start = min(
        datetime.fromisoformat(p.rsplit(":", 1)[0]).replace(tzinfo=UTC).timestamp() for p in args.ramp.split(",")
    )
    runs = {b: simulate(due, rows, start, b, a_block, lifted) for b in map(float, args.block_times.split(","))}
    span = max(run.points[-1][0] for run in runs.values())
    size, unit = next(((s, u) for s, u in ((86400, "day"), (3600, "hour")) if span >= 7 * s), (60, "minute"))

    def at(t: float) -> str:
        return f"{datetime.fromtimestamp(start + t, UTC):%Y-%m-%d %H:%M} UTC, {unit} {math.ceil(t / size)}"

    title = f"{rows:,} rows, REPLAY_PER_BLOCK={args.per_block}: up to {a_block:,.0f} records a block"
    print(title)
    over = "at the base fee cap" if lifted else "held to the gas target"
    lines, k = {}, size // STEP  # a label to the points listed and drawn: one a `unit`, and the last
    for b, run in runs.items():
        t, sent, spent = run.points[-1]
        print(
            f"{b:g} s blocks: "
            + (f"done {at(t)}" if sent >= rows else "not done in a year")
            + (f"; behind the ramp from {at(run.behind)}" if run.behind else "; keeps up with the ramp")
            + f"; {spent:,.0f} nUSD"
            + (f", {over} from {at(run.over)}" if run.over else "")
        )
        last = run.points[-1:] if (len(run.points) - 1) % k else []
        lines[f"{b:g} s blocks, {spent:,.0f} nUSD"] = run.points[::k] + last
    print("\nby (UTC)        " + "".join(f"{f'rows @{b:g} s':>14}{f'nUSD @{b:g} s':>14}" for b in runs))
    for i in range(5, max(map(len, lines.values())), 5):
        cells = (p[min(i, len(p) - 1)] for p in lines.values())
        print(
            f"{datetime.fromtimestamp(start + i * size, UTC):%Y-%m-%d %H:%M}"
            + "".join(f"{n:>14,.0f}{c:>14,.0f}" for _, n, c in cells)
        )

    node = held(Node(args.rpc), [i + AHEAD for i in rids], rows, start, size, args.payer) if args.actual else []
    if args.actual and not (node and node[-1][1]):
        print("\nthe node: no rows landed since the ramp began")
    elif node:
        t, n, spent = node[-1]
        first = next(iter(runs.values())).points  # the first prediction, read between its two points around `t`
        i = min(int(t // STEP), len(first) - 2)
        (s, *a), (u, *b) = first[i], first[i + 1]
        want, pay = (x + (y - x) * min(1.0, (t - s) / (u - s)) for x, y in zip(a, b))
        # Against a record at least, and its cost at the floor: the prediction starts from nothing.
        pay = max(pay, GAS_PER_RECORD * BASE_FEE_FLOOR / 1e18)
        paid = "" if spent is None else f"; {spent:,.0f} nUSD spent, {spent / pay - 1:+.1%}"
        print(f"\nthe node at {at(t)}: {n:,} rows, {n / max(want, 1) - 1:+.1%} on the first prediction{paid}")
        lines["the node" + ("" if spent is None else f", {spent:,.0f} nUSD")] = node
    if args.png:
        limits = {f"{a_block:,.0f} records a block at {b:g} s": a_block * size / b for b in runs}
        limits |= {f"the gas target at {b:g} s": GAS_TARGET / GAS_PER_RECORD * size / b for b in runs}
        plot(args.png, title, start, size, unit, rows, lines, limits)
        print(f"\ndrew {args.png}")


if __name__ == "__main__":
    main()
