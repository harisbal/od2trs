"""Optimise by number of legs, longest tours first, each stage on the trips the earlier ones left.

usage: python staged_rounds.py [RUN_DIR] [--per-tour 10] [--time-limit 600] [--quota-slack 0]
                               [--order long|short] [--lookahead [--incremental]] [--seed 0]
                               [--distribution hard|soft|none] [--penalty 1]
                               [--cleanup 1]
                               [--save DIR]

The observed distance distribution per number of legs (`distr_obs.csv`) says how many tours of
each length there are, and how long they are. For the longest tour size N, down to the shortest:

  1. the candidates are Markov samples of the layered graph of the trips left (chains of N legs,
     their shares an input as in `remnant_rounds.py`), `--per-tour` times the quota of tours;
  2. the model of `od2trs.optimise` is solved on them: maximise the trips covered, each OD cell's
     trips as the bound, the distance windows of the groups of N legs, and at most `quota` tours
     (`--quota-slack` allows a share more). If the hard windows are infeasible, the stage is
     solved again with soft windows (`--penalty` per tour outside);
  3. the cells' trips used by the chosen tours are taken off the OD.

`--order short` goes from the shortest size to the longest instead.

With `--lookahead` the model of step 2 also holds the candidates of every size still to come
(each with its own quota and windows), but only the tours of size N are kept. Without it a
stage knows nothing of what the shorter ones need, and the tours it picks among those of its own
size are nearly arbitrary: they use up trips the true shorter tours need.

With `--incremental` the candidates are built once, at the first stage; each later stage drops
the committed tours and the candidates whose cells are used up, and starts the solver from the
solution of the stage before (`setSolution`), which stays feasible for the sizes still to come.

Long tours go first because only they can use the non-home-based trips: what the 2-leg tours of
the last stage find left must be home-based trips. A stage that cannot reach its quota leaves
trips for the shorter ones. `--cleanup K` then runs K rounds of `remnant_rounds.py` (all chains,
distribution windows less what the stages delivered) on whatever is still left.

`--distribution none` drops the windows (quotas then follow the chain shares). RUN_DIR is a
validation run (see chains_berlin.py). With `--save DIR` the chosen tours of each stage are
written there, and a stage found there is read instead of solved.
"""

import argparse
import dataclasses
import logging
import time
from collections import Counter
from pathlib import Path

import highspy
import numpy as np
import pandas as pd
import remnant_rounds as rr
from chains_berlin import DEFAULT_RUN
from scipy import sparse

from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("staged_rounds")
CACHE: dict = {}  # --incremental: the candidates and solution of the last stage


def quotas(p: rr.Problem) -> pd.Series:
    """Tours per number of legs, longest first: the group sizes of the observed distribution or,
    without one, the chain shares times the number of tours."""
    if p.distr_obs is not None:
        tours = p.distr_obs.groupby("Nolegs")["Size"].sum()
    else:
        legs = np.array([len(c) - 1 for c in p.chain_shares.index])
        tours = p.chain_shares.groupby(legs).sum() * p.ntrs
    return tours.round().astype(int).sort_index(ascending=False)


def stage_shares(p: rr.Problem, legs: int, quota: int, tours_left: float) -> pd.Series:
    """Chain shares for `rr.pool`, which gives a chain `share x tours_left` tours to expect: the
    chains of `legs` legs share the quota in proportion to their input shares."""
    chains = p.chain_shares[np.array([len(c) - 1 == legs for c in p.chain_shares.index])]
    return chains / chains.sum() * quota / tours_left


def with_quotas(m: opt.Model, legs: np.ndarray, caps: dict[int, float]) -> opt.Model:
    """`m` plus a row per number of legs: the tours of that length used (`legs` per tour), at
    most its cap."""
    n, k = len(m.tour_ids), len(caps)
    rows = [np.flatnonzero(legs == length) for length in caps]
    cols = np.concatenate(rows)
    ids = np.repeat(np.arange(k), [len(r) for r in rows])
    extra = sparse.csc_matrix((np.ones(len(cols)), (ids, cols)), shape=(k, m.matrix.shape[1]))
    assert n == len(legs)
    return dataclasses.replace(
        m,
        matrix=sparse.vstack([m.matrix, extra], format="csc"),
        row_lower=np.concatenate([m.row_lower, np.full(k, -np.inf)]),
        row_upper=np.concatenate([m.row_upper, np.ceil(np.array(list(caps.values())))]),
    )


def solve_warm(m: opt.Model, start: np.ndarray | None, time_limit: float, options: dict):
    """`opt.solve` with a starting solution for the tour columns (zero for any slack column).
    Logs whether the start is feasible and what the solver made of it."""
    lp = highspy.HighsLp()
    lp.num_row_, lp.num_col_ = m.matrix.shape
    lp.col_cost_, lp.col_lower_, lp.col_upper_ = m.cost, m.x_lower, m.x_upper
    lp.row_lower_, lp.row_upper_ = m.row_lower, m.row_upper
    lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
    lp.a_matrix_.start_ = m.matrix.indptr.astype(np.int32)
    lp.a_matrix_.index_ = m.matrix.indices.astype(np.int32)
    lp.a_matrix_.value_ = m.matrix.data
    lp.integrality_ = [
        highspy.HighsVarType.kInteger if i else highspy.HighsVarType.kContinuous for i in m.integer
    ]
    lp.offset_ = m.offset
    h = highspy.Highs()
    h.setOptionValue("log_to_console", False)
    h.setOptionValue("time_limit", float(time_limit))
    for name, value in options.items():
        h.setOptionValue(name, value)
    h.passModel(lp)
    if start is not None:
        x = np.zeros(m.matrix.shape[1])
        x[: len(start)] = start
        rows = m.matrix @ x
        feasible = bool(
            (rows >= m.row_lower - 1e-6).all()
            and (rows <= m.row_upper + 1e-6).all()
            and (x <= m.x_upper + 1e-6).all()
        )
        solution = highspy.HighsSolution()
        solution.col_value = x.tolist()
        h.setSolution(solution)
        log.info(
            "warm start: feasible %s, trips covered %s",
            feasible,
            f"{-float(m.cost @ x):,.0f}",
        )
    h.run()
    info = h.getInfo()
    if info.primal_solution_status != highspy.SolutionStatus.kSolutionStatusFeasible:
        return None
    log.info(
        "solver: %s, trips covered %s, bound %s",
        h.modelStatusToString(h.getModelStatus()),
        f"{m.offset - info.objective_function_value:,.0f}",
        f"{m.offset - info.mip_dual_bound:,.0f}",
    )
    values = np.rint(np.asarray(h.getSolution().col_value)[: len(m.tour_ids)]).astype(int)
    return pd.Series(values, index=m.tour_ids.rename("Tourid"), name="Timesused")


def still_possible(tours: pd.DataFrame, od_left: pd.DataFrame) -> pd.Series:
    """Whether every OD cell of each tour still has trips."""
    flat, lengths = tt.flatten_odpairids(tours)
    has_trips = np.zeros(int(max(flat.max(), od_left["Odpairid"].max())) + 1, dtype=bool)
    has_trips[od_left["Odpairid"].to_numpy()] = True
    starts = np.concatenate([[0], np.cumsum(lengths)[:-1]])
    return pd.Series(np.minimum.reduceat(has_trips[flat], starts).astype(bool), index=tours.index)


def solve_stage(p, od_left, legs, quota, bounds, delivered, args, seed, first_id):
    """(chosen tours with Timesused, number of candidates) of one stage, or None."""
    tours_left = float(od_left.xs("FromHome", level="Direction")["Trips"].sum())
    # with look-ahead the model also holds the shorter tours (their quotas are whole: nothing
    # shorter has been delivered), so that the long tours chosen leave something they can use
    later = (lambda n: n <= legs) if args.order == "long" else (lambda n: n >= legs)
    sizes = {n: q for n, q in quotas(p).items() if later(n)} if args.lookahead else {legs: quota}
    shares = pd.concat([stage_shares(p, n, q, tours_left) for n, q in sizes.items()])
    start = None
    if args.incremental and CACHE:  # the pool and solution of the last stage, less what is used up
        tours = CACHE["tours"]
        tours = tours[tours["Nolegs"].isin(sizes) & still_possible(tours, od_left)]
        start = CACHE["x"].reindex(tours.index).fillna(0).to_numpy()
    else:
        tours = rr.pool(
            dataclasses.replace(p, chain_shares=shares), od_left, args.per_tour, seed, first_id
        )
    if tours.empty:
        log.info("%d legs: no candidate tours", legs)
        return None
    log.info(
        "%d legs: %s candidates (by legs %s), quota %d",
        legs, f"{len(tours):,}", tours["Nolegs"].value_counts().sort_index().to_dict(), quota,
    )  # fmt: skip

    model = opt.build_model(tours, od_left, p.ntrs)
    if p.distr_obs is not None and args.distribution != "none":
        headroom = pd.DataFrame(
            {
                "lower": (bounds["lower"] - delivered).clip(lower=0),
                "upper": bounds["upper"] - delivered,
            }
        )
        model = rr.with_distribution_rows(model, tours, headroom)
    caps = {n: q * (1 + args.quota_slack) for n, q in sizes.items()}
    model = with_quotas(model, tours["Nolegs"].to_numpy(), caps)

    soft = args.distribution == "soft"
    solve = lambda m: solve_warm(m, start, args.time_limit, p.solver_options)  # noqa: E731
    timesused = solve(rr.soften(model, args.penalty) if soft else model)
    if timesused is None and args.distribution == "hard":
        log.info("%d legs: no solution with hard windows, solving with soft ones", legs)
        timesused = solve(rr.soften(model, args.penalty))
    if timesused is None:
        return None
    if args.incremental:
        CACHE.update(tours=tours, x=timesused)
    used = tours.assign(Timesused=timesused)
    return used[(used["Timesused"] > 0) & (used["Nolegs"] == legs)], len(tours)


def main(run: Path, args: argparse.Namespace) -> None:
    p = rr.load(run, args.chain_noise, args.distribution != "none")
    grouped = p.distr_obs is not None
    bounds = rr.window(p) if grouped else None
    quota = quotas(p)
    log.info("tours by legs (quota): %s", quota.to_dict())

    truth = rr.tour_keys(p.truth)
    total = int(p.od["Trips"].sum())
    left = np.zeros(len(p.cell_dist), dtype=np.int64)
    left[p.od["Odpairid"].to_numpy()] = p.od["Trips"].to_numpy()
    delivered = pd.Series(0, index=bounds.index) if grouped else None
    od_ids = p.od.astype({"Odpairid": int})
    chosen, table, next_id = [], [], 1
    if args.save is not None:
        args.save.mkdir(parents=True, exist_ok=True)

    ordered = quota.sort_index(ascending=args.order == "short")
    stages = [(legs, int(q)) for legs, q in ordered.items()] + [(None, None)] * args.cleanup
    for k, (legs, q) in enumerate(stages, start=1):
        label = f"{legs} legs" if legs else f"cleanup {k - len(quota)}"
        start = time.monotonic()
        saved = args.save / f"stage{k}.parquet" if args.save is not None else None
        if saved is not None and saved.exists():
            used = io.read_tours(saved)
            candidates_n, seconds = int(used["Candidates"].iloc[0]), int(used["Seconds"].iloc[0])
            log.info("%s: read from %s", label, saved)
        else:
            od_left = rr.left_over(p, left)
            if legs:
                result = solve_stage(
                    p, od_left, legs, q, bounds, delivered, args, k + 1000 * args.seed, next_id
                )
            else:  # a round of remnant_rounds: all chains, the windows less what was delivered;
                # soft, as the stages may not have reached the lower bounds
                soft = args.penalty if args.distribution != "none" else None
                result = rr.solve_round(
                    p, od_left, bounds, delivered, 10 + k, args.per_tour, next_id,
                    args.time_limit, soft, None, None, "lp",
                )  # fmt: skip
            if result is None:
                log.info("%s: no solution, stopping", label)
                break
            used, candidates_n = result
            seconds = round(time.monotonic() - start)
            if used.empty:
                log.info("%s: the optimiser used no tour", label)
                break
            if saved is not None:
                io.write_tours(used.assign(Candidates=candidates_n, Seconds=seconds), saved, od_ids)
        next_id = max(next_id, int(used.index.max()) + 1)

        flat, lengths = tt.flatten_odpairids(used)
        times = np.repeat(used["Timesused"].to_numpy(np.int64), lengths)
        taken = np.bincount(flat, weights=times, minlength=len(left)).astype(np.int64)
        assert (taken <= left).all(), "a cell is used more often than it has trips"
        left -= taken
        chosen.append(used)

        all_used = tt.expand_tours(pd.concat(chosen), od_ids)
        precision, recall, f1 = rr.match(truth, rr.tour_keys(all_used, all_used["Timesused"]))
        n_used = int(used["Timesused"].sum())
        row = {"stage": label, "quota": q, "candidates": candidates_n, "tours used": n_used}
        if legs:
            stage_truth = rr.tour_keys(p.truth[p.truth["Nolegs"] == legs])
            stage_used = tt.expand_tours(used, od_ids)
            stage_p, stage_r, _ = rr.match(
                stage_truth, rr.tour_keys(stage_used, stage_used["Timesused"])
            )
            row |= {"of quota": n_used / q, "P legs": stage_p, "R legs": stage_r}
        od_now = rr.left_over(p, left)
        non_home = od_now.index.get_level_values("Direction") == "NonHomeBased"
        row |= {
            "covered": 1 - left.sum() / total,
            "left trips": int(left.sum()),
            "left non-home": int(od_now.loc[non_home, "Trips"].sum()),
            "precision": precision,
            "recall": recall,
            "f1": f1,
        }
        if grouped:
            delivered = delivered.add(used.groupby("Distrgroupid")["Timesused"].sum(), fill_value=0)
            if legs:  # distance distribution of this size against the observed one
                obs = p.distr_obs.reset_index()
                wanted = obs[obs["Nolegs"] == legs].set_index("Distrgroupid")["Percentage"]
                got = (
                    used.groupby("Distrgroupid")["Timesused"]
                    .sum()
                    .reindex(wanted.index, fill_value=0)
                )
                row["tvd dist|legs"] = 0.5 * float(
                    (got / got.sum() - wanted / wanted.sum()).abs().sum()
                )
        table.append({**row, "seconds": seconds})
        print(pd.DataFrame(table).round(4).to_string(index=False), flush=True)
        if left.sum() == 0:
            break

    chains = Counter()
    for chain, n in zip(all_used["Acts"], all_used["Timesused"], strict=True):
        chains[tuple(chain)] += int(n)
    shares = pd.Series(chains.values(), index=pd.Index(list(chains), tupleize_cols=False))
    tvd = 0.5 * float(
        (shares.reindex(p.chain_shares.index, fill_value=0) / shares.sum() - p.chain_shares)
        .abs()
        .sum()
    )
    print(f"\nfinal: covered {1 - left.sum() / total:.4f}, tour P/R/F1 "
          f"{precision:.4f}/{recall:.4f}/{f1:.4f}, tvd chains {tvd:.4f}")  # fmt: skip


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", nargs="?", type=Path, default=DEFAULT_RUN)
    parser.add_argument(
        "--per-tour", type=float, default=10.0, help="candidates per tour of the quota"
    )
    parser.add_argument(
        "--chain-noise", type=float, default=0.0, help="sd of log-normal noise on chain shares"
    )
    parser.add_argument("--time-limit", type=float, default=600.0, help="seconds per stage")
    parser.add_argument(
        "--quota-slack", type=float, default=0.0, help="share of tours above the quota allowed"
    )
    parser.add_argument(
        "--order", choices=["long", "short"], default="long", help="which tour size goes first"
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="with --lookahead: keep the pool, each stage starts from the last one's solution",
    )
    parser.add_argument(
        "--lookahead", action="store_true", help="each stage's model also holds the shorter tours"
    )
    parser.add_argument("--distribution", choices=["none", "hard", "soft"], default="hard")
    parser.add_argument(
        "--penalty", type=float, default=1.0, help="soft: cost per tour outside a window"
    )
    parser.add_argument(
        "--cleanup", type=int, default=1, help="rounds of remnant_rounds after the stages"
    )
    parser.add_argument("--seed", type=int, default=0, help="another seed gives another pool")
    parser.add_argument("--save", type=Path, help="folder for the tours of each stage")
    args = parser.parse_args()
    if args.incremental and not args.lookahead:
        parser.error("--incremental needs --lookahead")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("od2trs.optimise.highs").setLevel(logging.WARNING)
    main(args.run, args)
