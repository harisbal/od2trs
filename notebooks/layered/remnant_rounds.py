"""Optimise, then optimise again on the trips the optimiser left over.

usage: python remnant_rounds.py [RUN_DIR] [--rounds 3] [--m 100] [--strategy markov]
                                [--time-limit 600]

Round 1 builds the candidate tours from the layered graph of the whole OD and solves the model
of `od2trs.optimise`. The trips of the OD cells that the chosen tours did not use are the
remnant. Each next round builds the graph and its Markov chains from the remnant alone (its
edge probabilities follow the trips that are left), takes candidates from it and solves for the
remnant only. The distribution constraints keep their global window: a group may still receive
what its window leaves after the tours of the earlier rounds.

RUN_DIR is a validation run (see chains_berlin.py); its od2trs/config.toml gives the settings and
the activity chains are those of its truth tours.
"""

import argparse
import dataclasses
import json
import logging
import math
import time
import zlib
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

import layered_sparse as ls
import numpy as np
import pandas as pd
from chains_berlin import DEFAULT_RUN
from recall_vs_m import MAX_ENUMERATED, candidates
from scipy import sparse

from od2trs import distributions as distr
from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("remnant_rounds")

HOME_CHUNKS = 4

_layers = None
_lookup = None


def _init(od, tps, lookup):
    global _layers, _lookup
    _layers = ls.Layers(od, tps)
    _lookup = lookup


def run_task(task):
    """(chain, OD cell ids `[tour, leg]`, loops) of the candidates of some homes of one chain."""
    chain, homes, strategy, m, seed = task
    acts, n = list(chain), len(chain) - 1
    legs = [
        (ls.purpose_of(a, b), ls.direction_of(i, n))
        for i, (a, b) in enumerate(zip(acts, acts[1:], strict=False))
    ]
    rng = np.random.default_rng([zlib.crc32(">".join(chain).encode()), homes[0], seed])
    zones, tps = _layers.zones, _layers.tps
    ids, loops = [], []
    for home in homes:
        W = _layers.legs(acts, home)
        if W is None:
            continue
        C = ls.connectivity(W, home)
        Ct = ls.trim(C, ls.forward(C, home), ls.backward(C, home))
        n_tours = ls.count_tours(Ct, home)
        if n_tours == 0:
            continue
        beta, den = ls.completion(W, home)
        if n_tours <= m:
            found = {tuple(t[1:]) for t in ls.list_tours(Ct, home)}
        else:
            ranked, how = None, strategy
            if strategy == "top":
                if n_tours <= MAX_ENUMERATED:
                    tours = ls.list_tours(Ct, home)
                    prob = [ls.tour_probability(W, den, t, beta[0][home, 0]) for t in tours]
                    ranked = [tours[i] for i in np.argsort(prob)[::-1]]
                else:
                    how = "markov"
            found = candidates(how, m, Ct, W, beta, None, ranked, home, rng)
        for tour in found:
            stops = [(home, 0), *tour]
            ids.append(
                [
                    _lookup[(*legs[i], zones[z], zones[d], tps[u])]
                    for i, ((z, _), (d, u)) in enumerate(zip(stops, stops[1:], strict=False))
                ]
            )
            loops.append(max(Counter(z for z, _ in stops[:-1]).values()) - 1)
    return chain, np.array(ids, dtype=np.int32).reshape(-1, n), np.array(loops, dtype=np.int16)


# --- the problem ----------------------------------------------------------------------------------


@dataclasses.dataclass
class Problem:
    od: pd.DataFrame  # indexed by the OD key, with Odpairid and Trips
    tps: list[str]
    cell_dist: np.ndarray  # distance of each OD cell by Odpairid
    lookup: dict  # (purpose, direction, orig, dest, tp) -> Odpairid
    distr_obs: pd.DataFrame
    ntrs: int
    tolerance: float
    solver_options: dict
    bins: pd.IntervalIndex  # distance groups in ascending order
    gid_table: np.ndarray  # [bin, legs] -> Distrgroupid, -1 for none
    chains: list[tuple[str, ...]]
    truth: pd.DataFrame


def load(run: Path) -> Problem:
    cfg = json.loads((run / "od2trs/config.toml").read_text())  # written as json
    tc, oc = cfg["tours"], cfg["optimisation"]
    if tc["distr_dims"] != ["Distance_grp"]:
        raise ValueError("The prototype assigns distribution groups by distance only")
    tps = list(tc["timeperiods"])
    inputs = run / "inputs"
    od = io.read_od(
        inputs / "od.parquet",
        tc["trips_thresh"],
        tc["purpose_groups"],
        tps,
        tc.get("keep_intrazonal", False),
    )
    if "Transport" in od.index.names:
        raise ValueError("The prototype does not handle OD cells with a transport")

    ntrs = int(od.xs(tc["directions"]["from_home"], level="Direction")["Trips"].sum())
    distr_obs = distr.read_distr_obs(inputs / "distr_obs.csv", tc["distr_dims"], ntrs)
    distr_obs = distr.filter_lowpercent_groups(
        distr_obs, tc["max_legs"], tc["max_costs"], tc["excl_distr_od_perc"]
    )
    ntrs = int(distr_obs["Size"].sum())

    cells = od.reset_index().astype({"Timeperiod": str})
    cells["Direction"] = cells["Direction"].replace({"NonHomeBased": "NonHome"})
    keys = zip(
        cells["Purpose"],
        cells["Direction"],
        cells["Orig"],
        cells["Dest"],
        cells["Timeperiod"],
        strict=True,
    )
    lookup = dict(zip(keys, cells["Odpairid"], strict=True))
    costs = io.read_costs(inputs / "costs.csv")["Distance"]
    cell_dist = np.full(int(cells["Odpairid"].max()) + 1, np.nan)
    pairs = pd.MultiIndex.from_arrays([cells["Orig"], cells["Dest"]])
    cell_dist[cells["Odpairid"].to_numpy()] = costs.reindex(pairs).to_numpy()

    grp = distr_obs.index.get_level_values("Distance_grp")
    bins = pd.IntervalIndex(grp.categories).sort_values()
    gid_table = np.full((len(bins), int(distr_obs.index.get_level_values("Nolegs").max()) + 1), -1)
    rows = distr_obs.reset_index()
    for iv, nolegs, gid, perc in zip(
        rows["Distance_grp"], rows["Nolegs"], rows["Distrgroupid"], rows["Percentage"], strict=True
    ):
        if perc > 0:
            gid_table[bins.get_loc(iv), nolegs] = gid

    truth = pd.read_parquet(run / "truth_tours.parquet")
    chains = list(truth["Acts"].map(tuple).value_counts().index)
    return Problem(
        od, tps, cell_dist, lookup, distr_obs, ntrs, oc["distribution_tolerance"],
        oc["solver_options"], bins, gid_table, chains, truth,
    )  # fmt: skip


# --- candidates of a (remnant) OD -----------------------------------------------------------------


def pool(p: Problem, od_left: pd.DataFrame, strategy: str, m: int, seed: int, first_id: int):
    """The candidate tours of `od_left` that fall in a distribution group, as the compact tours
    table of `od2trs.tourtable` with Distance and Distrgroupid."""
    frame = od_left.reset_index().astype({"Timeperiod": str})
    homes = ls.Layers(frame, p.tps).homes
    tasks = [
        (c, homes[i::HOME_CHUNKS], strategy, m, seed) for c in p.chains for i in range(HOME_CHUNKS)
    ]
    parts = []
    with Pool(initializer=_init, initargs=(frame, p.tps, p.lookup)) as workers:
        for chain, ids, loops in workers.imap_unordered(run_task, tasks, chunksize=1):
            if len(ids):
                parts.append((chain, ids, loops))

    nolegs, odpairids, acts, loopscnt, dists, gids = [], [], [], [], [], []
    for chain, ids, loops in parts:
        dist = np.round(p.cell_dist[ids].sum(axis=1), 3)
        code = p.bins.get_indexer(pd.cut(dist, p.bins))  # -1 outside the groups
        gid = np.where(
            code >= 0, p.gid_table[code, min(len(chain) - 1, p.gid_table.shape[1] - 1)], -1
        )
        keep = (gid >= 0) & (len(chain) - 1 < p.gid_table.shape[1])
        nolegs += [len(chain) - 1] * int(keep.sum())
        odpairids += [tuple(r) for r in ids[keep]]
        acts += [chain] * int(keep.sum())
        loopscnt += loops[keep].tolist()
        dists += dist[keep].tolist()
        gids += gid[keep].tolist()
    index = pd.RangeIndex(first_id, first_id + len(nolegs), name="Tourid")
    return tt.compact_table(
        nolegs, odpairids, acts, loopscnt, index, {"Distance": dists, "Distrgroupid": gids}
    )


# --- the model of a round -------------------------------------------------------------------------


def window(p: Problem) -> pd.DataFrame:
    """Lower and upper number of tours of each distribution group (as in `opt.build_model`)."""
    prec = len(str(p.tolerance).split(".")[1])
    percs = p.distr_obs.round(prec).reset_index().set_index("Distrgroupid")["Percentage"]
    lower = percs.map(lambda x: max(0, math.floor((x - p.tolerance) * p.ntrs)))
    upper = percs.map(lambda x: math.ceil((x + p.tolerance) * p.ntrs))
    return pd.DataFrame({"lower": lower, "upper": upper}).groupby(level=0).first()


def with_distribution_rows(m: opt.Model, tours: pd.DataFrame, bounds: pd.DataFrame) -> opt.Model:
    """`m` plus a row per distribution group that has tours: the times its tours are used."""
    groups = tours["Distrgroupid"].to_numpy()
    present = np.unique(groups)
    rank = np.searchsorted(present, groups)
    rows = sparse.csc_matrix(
        (np.ones(len(groups)), (rank, np.arange(len(groups)))), shape=(len(present), len(groups))
    )
    first = m.matrix.shape[0]
    return dataclasses.replace(
        m,
        matrix=sparse.vstack([m.matrix, rows], format="csc"),
        row_lower=np.concatenate([m.row_lower, bounds.loc[present, "lower"].to_numpy(float)]),
        row_upper=np.concatenate([m.row_upper, bounds.loc[present, "upper"].to_numpy(float)]),
        distr_rows=np.arange(first, first + len(present)),
    )


def short(tours: pd.DataFrame, m: opt.Model, headroom: pd.DataFrame) -> None:
    """Log the groups whose lower bound the candidates cannot reach even if every tour were used
    as often as its scarcest cell allows (one reason for an infeasible model)."""
    capacity = (
        pd.Series(m.x_upper[: len(tours)], index=tours.index).groupby(tours["Distrgroupid"]).sum()
    )
    lacking = headroom.loc[capacity.index]  # groups without candidates have no row
    lacking = lacking[lacking["lower"] > capacity].assign(capacity=capacity)
    log.info(
        "groups with a lower bound above what the candidates can supply: %d\n%s",
        len(lacking),
        lacking,
    )


def same_rows(a: opt.Model, b: opt.Model) -> bool:
    """Whether two models have the same distribution rows (up to their order)."""

    def rows(m):
        r = m.matrix.tocsr()[m.distr_rows]
        return sorted(
            (tuple(r.indices[r.indptr[i] : r.indptr[i + 1]]), m.row_lower[k], m.row_upper[k])
            for i, k in enumerate(m.distr_rows)
        )

    return rows(a) == rows(b)


# --- rounds ---------------------------------------------------------------------------------------


def left_over(p: Problem, left: np.ndarray) -> pd.DataFrame:
    """The OD of the cells that have trips left."""
    trips = left[p.od["Odpairid"].to_numpy()]
    return p.od.assign(Trips=trips)[trips >= 1]


def tour_keys(tours: pd.DataFrame, times: pd.Series | None = None) -> Counter:
    """Tours as a multiset of (origins, periods, purposes), as `evaluate.py` compares them; each
    tour counts `times` times (default once)."""
    keys = zip(tours["Origs"], tours["Timeperiods"], tours["Purposes"], strict=True)
    counts = Counter()
    for key, n in zip(keys, np.ones(len(tours), int) if times is None else times, strict=True):
        counts[tuple(map(tuple, key))] += int(n)
    return counts


def match(truth: Counter, model: Counter) -> tuple[float, float, float]:
    hit = sum((truth & model).values())
    precision, recall = hit / max(sum(model.values()), 1), hit / sum(truth.values())
    f1 = 2 * precision * recall / (precision + recall) if hit else 0.0
    return precision, recall, f1


def solve_round(p, od_left, bounds, delivered, r, strategy, m, first_id, time_limit):
    """(chosen tours with Timesused, number of candidates) of one round; None if there is none."""
    tours = pool(p, od_left, strategy, m, r, first_id)
    if tours.empty:
        log.info("round %d: no candidate tours in the remnant", r)
        return None
    model = opt.build_model(tours, od_left, p.ntrs)
    headroom = pd.DataFrame(
        {"lower": (bounds["lower"] - delivered).clip(lower=0), "upper": bounds["upper"] - delivered}
    )
    model = with_distribution_rows(model, tours, headroom)
    if r == 1:
        reference = opt.build_model(tours, od_left, p.ntrs, p.distr_obs, p.tolerance)
        assert same_rows(model, reference), "distribution rows differ from opt.build_model"
    timesused = opt.solve(model, time_limit, p.solver_options)
    if timesused is None:
        log.info("round %d: no feasible solution (infeasible, or the time limit)", r)
        short(tours, model, headroom)
        return None
    used = tours.assign(Timesused=timesused)
    return used[used["Timesused"] > 0], len(tours)


def main(
    run: Path, rounds: int, m: int, strategy: str, time_limit: float, save: Path | None
) -> None:
    p = load(run)
    bounds = window(p)
    truth = tour_keys(p.truth)
    total = int(p.od["Trips"].sum())
    left = np.zeros(len(p.cell_dist), dtype=np.int64)
    left[p.od["Odpairid"].to_numpy()] = p.od["Trips"].to_numpy()
    delivered = pd.Series(0, index=bounds.index)  # tours used per distribution group
    chosen, table, next_id = [], [], 1
    od_ids = p.od.astype({"Odpairid": int})
    if save is not None:
        save.mkdir(parents=True, exist_ok=True)

    for r in range(1, rounds + 1):
        start = time.monotonic()
        saved = save / f"round{r}.parquet" if save is not None else None
        if saved is not None and saved.exists():
            used = io.read_tours(saved)
            candidates_n, seconds = int(used["Candidates"].iloc[0]), int(used["Seconds"].iloc[0])
            log.info("round %d: read from %s", r, saved)
        else:
            result = solve_round(
                p, left_over(p, left), bounds, delivered, r, strategy, m, next_id, time_limit
            )
            if result is None:
                break
            used, candidates_n = result
            seconds = round(time.monotonic() - start)
            if used.empty:
                log.info("round %d: the optimiser used no tour", r)
                break
            if saved is not None:
                io.write_tours(used.assign(Candidates=candidates_n, Seconds=seconds), saved, od_ids)
        next_id = max(next_id, int(used.index.max()) + 1)

        flat, lengths = tt.flatten_odpairids(used)
        times = np.repeat(used["Timesused"].to_numpy(np.int64), lengths)
        taken = np.bincount(flat, weights=times, minlength=len(left)).astype(np.int64)
        assert (taken <= left).all(), "a cell is used more often than it has trips"
        left -= taken
        delivered = delivered.add(used.groupby("Distrgroupid")["Timesused"].sum(), fill_value=0)
        chosen.append(used)

        all_used = tt.expand_tours(pd.concat(chosen), od_ids)
        precision, recall, f1 = match(truth, tour_keys(all_used, all_used["Timesused"]))
        shares = delivered / delivered.sum()
        wanted = p.distr_obs.set_index("Distrgroupid")["Percentage"].groupby(level=0).sum()
        tvd = 0.5 * float(
            (shares.reindex(wanted.index, fill_value=0) - wanted / wanted.sum()).abs().sum()
        )
        table.append(
            {
                "round": r,
                "candidates": candidates_n,
                "tours used": int(used["Timesused"].sum()),
                "trips": int((used["Nolegs"] * used["Timesused"]).sum()),
                "covered": 1 - left.sum() / total,
                "left trips": int(left.sum()),
                "precision": precision,
                "recall": recall,
                "f1": f1,
                "tvd distance": tvd,
                "seconds": seconds,
            }
        )
        print(pd.DataFrame(table).round(4).to_string(index=False), flush=True)
        if left.sum() == 0:
            break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", nargs="?", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--m", type=int, default=100, help="candidates per home zone and chain")
    parser.add_argument("--strategy", choices=["markov", "top"], default="markov")
    parser.add_argument("--time-limit", type=float, default=600.0, help="seconds per round")
    parser.add_argument(
        "--save",
        type=Path,
        help="folder for the chosen tours of each round; "
        "rounds found there are read instead of solved",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("od2trs.optimise.highs").setLevel(logging.WARNING)
    main(args.run, args.rounds, args.m, args.strategy, args.time_limit, args.save)
