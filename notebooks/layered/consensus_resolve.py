"""Fix the tours several staged runs agree on and solve again for the trips they leave.

usage: python consensus_resolve.py DIR [DIR ...] [--run RUN_DIR] [--min-runs N] [--per-tour 10]
                                   [--seed 100] [--time-limit 600] [--save DIR]
                                   [--seq-penalty P] [--chain-penalty P] [--distance-penalty P]
                                   [--chain-distance-penalty P] [--soft-tol 0.1] [--soft-extra 2]

Each DIR is the `--save` folder of a `staged_rounds.py` run. A tour chosen by at least `--min-runs`
of them (default all) is fixed, as often as the least of those runs used it. What is left is
a smaller problem: the OD less the trips of the fixed tours, the distance windows and the quota
per number of legs less what they delivered. Its candidates are

  - the other tours of the union of the runs that still have trips in every cell, and
  - with `--per-tour` above 0, a new Markov pool for the trips left (`remnant_rounds.pool`, the
    chain counts less those of the fixed tours as the shares),

and the model of `od2trs.optimise` is solved on them starting from the best run's solution, so it
can't end below that run. A penalty option adds soft rows (`calibration.with_soft_rows`) on one
calibration distribution: the sequences of time periods, the activity chains, the distance groups
per number of legs (in place of the hard windows) or per activity chain. The target of a group is
the survey's share of the tours (an input, like the chain shares) less what the fixed tours
deliver, the window `--soft-tol` of it plus `--soft-extra` tours, and a tour outside costs the
penalty. Reported: the runs, the fixed tours alone and the whole, and the calibration scorecard.
"""

import argparse
import dataclasses
import logging
import time
from pathlib import Path

import calibration as cal
import numpy as np
import pandas as pd
import remnant_rounds as rr
import staged_rounds as sf
from chains_berlin import DEFAULT_RUN
from merge_solutions import Scorer, key_of, read_run, union

from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("consensus_resolve")


def taken(tours: pd.DataFrame, times: np.ndarray, cells: int) -> np.ndarray:
    """Trips of each OD cell used by `tours` used `times` times."""
    flat, lengths = tt.flatten_odpairids(tours)
    return np.bincount(flat, weights=np.repeat(times, lengths), minlength=cells).astype(np.int64)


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
    if args.distance_penalty is None:  # hard windows on the distance groups
        headroom = pd.DataFrame(
            {
                "lower": (bounds["lower"] - delivered).clip(lower=0),
                "upper": bounds["upper"] - delivered,
            }
        )
        model = rr.with_distribution_rows(model, candidates, headroom)
    caps = {int(n): float(max(q, 0)) for n, q in quota_left.items()}
    model = sf.with_quotas(model, candidates["Nolegs"].to_numpy(), caps)

    # soft rows on the calibration distributions the penalties ask for; the target of a group is
    # the survey's share of the tours less what the fixed tours deliver
    penalties = {
        "distance|legs": args.distance_penalty,
        "chain": args.chain_penalty,
        "time-period sequence": args.seq_penalty,
        "chain|distance": args.chain_distance_penalty,
    }
    penalties = {k: v for k, v in penalties.items() if v is not None}
    chain_distance = cal.chain_distance_target(run)
    if "chain|distance" in penalties and chain_distance is None:
        raise SystemExit("no chain_distance_shares.csv in the inputs: prepare the run again")
    n_soft = 0
    if penalties:
        want = {k: v * p.ntrs for k, v in cal.targets_of(p, chain_distance).items()}
        mine = cal.keys_of(p, tt.expand_tours(candidates, od_ids))
        have = cal.keys_of(p, tt.expand_tours(fixed, od_ids))
        for name, penalty in penalties.items():
            target = (
                want[name]
                .sub(cal.shares(have[name], fixed["Timesused"].to_numpy(float)), fill_value=0)
                .clip(lower=0)
            )
            model = cal.with_soft_rows(
                model, mine[name], target, args.soft_tol, args.soft_extra, penalty
            )
            n_soft += len(np.unique(mine[name]))
            log.info(
                "soft rows on %s: %d, targets for %s tours, penalty %s",
                name, len(np.unique(mine[name])), f"{target.sum():,.0f}", penalty,
            )  # fmt: skip

    # the best run's tours that are not fixed are a feasible start
    covered = [float((r * pool["Nolegs"].to_numpy()).sum()) for r in solutions]
    best = int(np.argmax(covered))
    start = np.zeros(len(candidates))
    in_pool = candidates.index.isin(pool.index)
    start[in_pool] = solutions[best][pool.index.get_indexer(candidates.index[in_pool])]
    if n_soft:
        start = cal.start_with_slack(model, start, n_soft)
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
    card = cal.scorecard(p, final, od_ids, chain_distance)
    print(f"\ncalibration scorecard (trips covered {card.attrs['covered']:.4f}):")
    print(card.round(4).fillna("").to_string(index=False))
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
    for name, what in [
        ("seq", "the sequences of time periods"),
        ("chain", "the activity chains"),
        ("distance", "the distance groups per number of legs (replaces the hard windows)"),
        ("chain-distance", "the distance groups per activity chain"),
    ]:
        parser.add_argument(f"--{name}-penalty", type=float, help=f"soft rows on {what}")
    parser.add_argument("--soft-tol", type=float, default=0.1, help="relative window of the rows")
    parser.add_argument("--soft-extra", type=int, default=2, help="tours added to each window")
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    args.min_runs = args.min_runs or len(args.folders)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("od2trs.optimise.highs").setLevel(logging.WARNING)
    main(args.folders, args.run, args)
