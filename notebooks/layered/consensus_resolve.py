"""Fix the tours several staged runs agree on and solve again for the trips they leave.

usage: python consensus_resolve.py DIR [DIR ...] [--run RUN_DIR] [--min-runs N] [--per-tour 10]
                                   [--seed 100] [--time-limit 600] [--seq-penalty P [--seq-tol 0.1]
                                   [--seq-extra 2]] [--save DIR]

Each DIR is the `--save` folder of a `staged_rounds.py` run. A tour chosen by at least `--min-runs`
of them (default all) is fixed, as often as the least of those runs used it. What is left is
a smaller problem: the OD less the trips of the fixed tours, the distance windows and the quota
per number of legs less what they delivered. Its candidates are

  - the other tours of the union of the runs that still have trips in every cell, and
  - with `--per-tour` above 0, a new Markov pool for the trips left (`remnant_rounds.pool`, the
    chain counts less those of the fixed tours as the shares),

and the model of `od2trs.optimise` is solved on them starting from the best run's solution, so it
can't end below that run. With `--seq-penalty` the model also has a soft row per sequence of
time periods, its target the survey's share of the tours (an input, like the chain shares) less
the fixed tours'.
Reported next to the runs: the fixed tours alone and the whole.
"""

import argparse
import dataclasses
import logging
import time
from pathlib import Path

import numpy as np
import pandas as pd
import remnant_rounds as rr
import staged_rounds as sf
from chains_berlin import DEFAULT_RUN
from merge_solutions import Scorer, key_of, read_run, union
from scipy import sparse

from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("consensus_resolve")


def taken(tours: pd.DataFrame, times: np.ndarray, cells: int) -> np.ndarray:
    """Trips of each OD cell used by `tours` used `times` times."""
    flat, lengths = tt.flatten_odpairids(tours)
    return np.bincount(flat, weights=np.repeat(times, lengths), minlength=cells).astype(np.int64)


def sequences(tours: pd.DataFrame, od_ids: pd.DataFrame) -> np.ndarray:
    """The sequence of time periods of each tour, as text."""
    return tt.expand_tours(tours, od_ids)["Timeperiods"].map(";".join).to_numpy()


def with_sequence_rows(
    m: opt.Model, codes: np.ndarray, target: pd.Series, tol: float, extra: int, penalty: float
) -> opt.Model:
    """`m` plus a soft row per time-period sequence of the candidates: the tours of that sequence
    used, within `target` +/- `tol` (and `extra` tours), at `penalty` per tour outside. A slack
    below the lower bound (+1) and one above the upper (-1) per row, as `rr.soften`."""
    present = np.unique(codes)
    k, n = len(present), len(codes)
    want = target.reindex(present, fill_value=0).to_numpy(float)
    rows = sparse.csc_matrix(
        (np.ones(n), (np.searchsorted(present, codes), np.arange(n))), shape=(k, m.matrix.shape[1])
    )
    first = m.matrix.shape[0]
    slack = sparse.csc_matrix(
        (np.tile([1.0, -1.0], k), (first + np.repeat(np.arange(k), 2), np.arange(2 * k))),
        shape=(first + k, 2 * k),
    )
    return dataclasses.replace(
        m,
        matrix=sparse.hstack([sparse.vstack([m.matrix, rows], format="csc"), slack], format="csc"),
        row_lower=np.concatenate([m.row_lower, np.maximum(0, np.floor(want * (1 - tol)) - extra)]),
        row_upper=np.concatenate([m.row_upper, np.ceil(want * (1 + tol)) + extra]),
        cost=np.concatenate([m.cost, np.full(2 * k, penalty)]),
        x_lower=np.concatenate([m.x_lower, np.zeros(2 * k)]),
        x_upper=np.concatenate([m.x_upper, np.full(2 * k, np.inf)]),
        integer=np.concatenate([m.integer, np.zeros(2 * k, dtype=bool)]),
    )


def start_with_slack(m: opt.Model, start: np.ndarray, n_slack: int) -> np.ndarray:
    """`start` for the tour columns and, for the last `n_slack` / 2 soft rows, the slack that
    makes it feasible there."""
    k = n_slack // 2
    x = np.zeros(m.matrix.shape[1])
    x[: len(start)] = start
    act = (m.matrix[-k:, : len(start)] @ start) if k else np.zeros(0)
    low, up = m.row_lower[-k:], m.row_upper[-k:]
    x[-n_slack:][0::2] = np.maximum(0, low - act)
    x[-n_slack:][1::2] = np.maximum(0, act - up)
    return x


def main(folders: list[Path], run: Path, args: argparse.Namespace) -> None:
    started = time.monotonic()
    p = rr.load(run, 0.0, True)
    bounds, quota = rr.window(p), sf.quotas(p)
    pool, solutions = union([read_run(f) for f in folders])
    od_ids = p.od.astype({"Odpairid": int})
    total = int(p.od["Trips"].sum())
    log.info("pool: %s distinct tours of %d runs", f"{len(pool):,}", len(folders))

    # the tours that enough runs chose, as often as the least of those runs used them
    used = np.array(solutions)
    count = (used > 0).sum(axis=0)
    fixed_mask = count >= args.min_runs
    fixed_times = np.where(fixed_mask, np.where(used > 0, used, used.max()).min(axis=0), 0)
    fixed = pool[fixed_mask].assign(Timesused=fixed_times[fixed_mask])
    log.info(
        "fixed: %s tours chosen by %d runs or more, used %s times",
        f"{len(fixed):,}", args.min_runs, f"{int(fixed['Timesused'].sum()):,}",
    )  # fmt: skip

    left = np.zeros(len(p.cell_dist), dtype=np.int64)
    left[p.od["Odpairid"].to_numpy()] = p.od["Trips"].to_numpy()
    left -= taken(fixed, fixed["Timesused"].to_numpy(np.int64), len(left))
    if (left < 0).any():
        raise SystemExit("the fixed tours use a cell more often than it has trips")
    od_left = rr.left_over(p, left)
    delivered = fixed.groupby("Distrgroupid")["Timesused"].sum().reindex(bounds.index, fill_value=0)
    quota_left = quota - fixed.groupby("Nolegs")["Timesused"].sum().reindex(
        quota.index, fill_value=0
    )
    log.info(
        "left: %s of %s trips, tours by legs %s",
        f"{left.sum():,}", f"{total:,}", quota_left.to_dict(),
    )  # fmt: skip

    # candidates: the rest of the union that can still be used, and a new pool for the trips left
    rest = pool[~fixed_mask]
    rest = rest[sf.still_possible(rest, od_left)]
    parts = [rest]
    if args.per_tour > 0:
        counts = p.chain_shares * p.ntrs
        by_chain = fixed.groupby(fixed["Acts"].map(tuple))["Timesused"].sum()
        counts = (counts - by_chain.reindex(counts.index, fill_value=0)).clip(lower=0)
        tours_left = float(od_left.xs("FromHome", level="Direction")["Trips"].sum())
        shares = counts / tours_left
        log.info("new pool for %s tours left, %s per tour", f"{counts.sum():,.0f}", args.per_tour)
        fresh = rr.pool(
            dataclasses.replace(p, chain_shares=shares),
            od_left, args.per_tour, args.seed, len(pool) + 1,
        )  # fmt: skip
        known = set(key_of(pool))
        fresh = fresh[[k not in known for k in key_of(fresh)]]
        parts.append(fresh)
    candidates = pd.concat(parts)
    log.info(
        "candidates: %s (%s from the runs, %s new)",
        f"{len(candidates):,}", f"{len(rest):,}", f"{len(candidates) - len(rest):,}",
    )  # fmt: skip

    model = opt.build_model(candidates, od_left, p.ntrs)
    headroom = pd.DataFrame(
        {"lower": (bounds["lower"] - delivered).clip(lower=0), "upper": bounds["upper"] - delivered}
    )
    model = rr.with_distribution_rows(model, candidates, headroom)
    caps = {int(n): float(max(q, 0)) for n, q in quota_left.items()}
    model = sf.with_quotas(model, candidates["Nolegs"].to_numpy(), caps)

    codes = None
    if args.seq_penalty is not None:  # soft target: the survey's time-period sequences
        codes = sequences(candidates, od_ids)
        target = p.seq_shares * p.ntrs  # tours per sequence expected from the survey
        target = target.sub(
            pd.Series(fixed["Timesused"].to_numpy(), index=sequences(fixed, od_ids))
            .groupby(level=0)
            .sum(),
            fill_value=0,
        ).clip(lower=0)
        model = with_sequence_rows(
            model, codes, target, args.seq_tol, args.seq_extra, args.seq_penalty
        )
        log.info(
            "time-period sequence rows: %d, targets for %s tours",
            len(np.unique(codes)), f"{target.sum():,.0f}",
        )  # fmt: skip

    # the best run's tours that are not fixed are a feasible start
    covered = [float((r * pool["Nolegs"].to_numpy()).sum()) for r in solutions]
    best = int(np.argmax(covered))
    start = np.zeros(len(candidates))
    in_pool = candidates.index.isin(pool.index)
    start[in_pool] = solutions[best][pool.index.get_indexer(candidates.index[in_pool])]
    if codes is not None:
        start = start_with_slack(model, start, 2 * len(np.unique(codes)))
    result = sf.solve_warm(model, start, args.time_limit, p.solver_options)
    if result is None:
        log.info("no solution with hard windows, solving with soft ones")
        result = sf.solve_warm(
            rr.soften(model, args.penalty), start, args.time_limit, p.solver_options
        )
    if result is None:
        raise SystemExit("no solution")
    chosen = candidates.assign(Timesused=result)
    chosen = chosen[chosen["Timesused"] > 0]
    final = pd.concat([fixed, chosen])

    # score on the pool of everything that was considered
    everything = pd.concat([pool, candidates[~candidates.index.isin(pool.index)]])
    score = Scorer(p, everything)

    def vector(tours: pd.DataFrame) -> np.ndarray:
        x = np.zeros(len(everything), dtype=np.int64)
        x[everything.index.get_indexer(tours.index)] = tours["Timesused"].to_numpy(np.int64)
        return x

    rows = [
        score.row(f.name, np.pad(x, (0, len(everything) - len(x))))
        for f, x in zip(folders, solutions, strict=True)
    ]
    rows.append(score.row("fixed tours only", vector(fixed)))
    rows.append(score.row("fixed + resolve", vector(final)))
    print(pd.DataFrame(rows).round(4).to_string(index=False))
    tvds = rr.marginal_tvds(
        p, tt.expand_tours(final, od_ids).assign(Timesused=final["Timesused"].to_numpy())
    )
    print("marginal tvds:", {k: round(v, 4) for k, v in tvds.items()})
    print(f"\n{len(final):,} distinct tours, {time.monotonic() - started:.0f} s")
    if args.save is not None:
        args.save.mkdir(parents=True, exist_ok=True)
        io.write_tours(final, args.save / "final.parquet", od_ids)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("folders", nargs="+", type=Path, help="--save folders of staged runs")
    parser.add_argument("--run", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--min-runs", type=int, help="runs that must agree (default all)")
    parser.add_argument("--per-tour", type=float, default=10.0, help="new candidates per tour left")
    parser.add_argument("--seed", type=int, default=100)
    parser.add_argument("--time-limit", type=float, default=600.0)
    parser.add_argument("--penalty", type=float, default=1.0)
    parser.add_argument(
        "--seq-penalty", type=float, help="soft rows on the time-period sequences at this penalty"
    )
    parser.add_argument("--seq-tol", type=float, default=0.1, help="relative window of the rows")
    parser.add_argument("--seq-extra", type=int, default=2, help="tours added to each window")
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    args.min_runs = args.min_runs or len(args.folders)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("od2trs.optimise.highs").setLevel(logging.WARNING)
    main(args.folders, args.run, args)
