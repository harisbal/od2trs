"""Optimise, then optimise again on the trips the optimiser left over.

usage: python remnant_rounds.py [RUN_DIR] [--rounds 3] [--per-tour 10] [--chain-noise 0]
                                [--time-limit 600] [--save DIR]
                                [--distribution none|hard|soft] [--penalty P]
                                [--export DIR [--export-format lp|mps]] [--solution FILE]

Round 1 builds the candidate tours from the layered graph of the whole OD and solves the model
of `od2trs.optimise`. The trips of the OD cells that the chosen tours did not use are the
remnant. Each next round builds the graph and its Markov chains from the remnant alone (its
edge probabilities follow the trips that are left), takes candidates from it and solves for the
remnant only. The distribution constraints keep their global window: a group may still receive
what its window leaves after the tours of the earlier rounds.

Candidates are Markov samples (distinct tours; the graph is far too big to list). The activity
chains and their shares are an input, here the shares of the truth tours (`--chain-noise` makes
them approximate). A chain is expected to need `share x tours` tours and gets `--per-tour` times
that many candidates, spread over the home zones in proportion to the tours each can host.

By default there are no distribution constraints (`--distribution none`): the model maximises
the trips covered, with each OD cell's trips as the bound, and tours longer than `max_costs` are
left out. `hard` and `soft` add the observed distance distribution as windows around each group's
share (`soft`: `--penalty` per tour outside a window).

`--export DIR` builds the model of round 1, writes it (`model.lp` or `model.mps`, columns
`c0, c1, ...` in the order of `tours.parquet`) and stops, e.g. to submit it to NEOS (neos.py).
`--solution FILE`, with the same `--export DIR`, reads a solver's solution of that model and
reports it as round 1; later rounds are solved here.

RUN_DIR is a validation run (see chains_berlin.py). Its settings are those of its od2trs run
(od2trs/config.toml) or, if it has none, the ones its experiment gives.
"""

import argparse
import dataclasses
import json
import logging
import math
import re
import sys
import time
import zipfile
import zlib
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

import highspy
import layered_sparse as ls
import numpy as np
import pandas as pd
from chains_berlin import DEFAULT_RUN
from scipy import sparse

from od2trs import distributions as distr
from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("remnant_rounds")

HOME_CHUNKS = 4
MAX_DRAWS = 20  # per candidate: give up after MAX_DRAWS * m draws if tours keep repeating
HARNESS = Path(__file__).parents[2] / "validation/matsim_berlin"

_layers = None
_lookup = None


def _init(od, tps, lookup):
    global _layers, _lookup
    _layers = ls.Layers(od, tps)
    _lookup = lookup


def run_task(task):
    """(chain, OD cell ids `[tour, leg]`, loops) of the candidates of some homes of one chain;
    `homes` is a list of (home zone, candidates)."""
    chain, homes, seed = task
    acts, n = list(chain), len(chain) - 1
    legs = [
        (ls.purpose_of(a, b), ls.direction_of(i, n))
        for i, (a, b) in enumerate(zip(acts, acts[1:], strict=False))
    ]
    rng = np.random.default_rng([zlib.crc32(">".join(chain).encode()), homes[0][0], seed])
    zones, tps = _layers.zones, _layers.tps
    ids, loops = [], []
    for home, m in homes:
        W = _layers.legs(acts, home)
        if W is None:
            continue
        C = ls.connectivity(W, home)
        Ct = ls.trim(C, ls.forward(C, home), ls.backward(C, home))
        n_tours = ls.count_tours(Ct, home)
        if n_tours == 0:
            continue
        if n_tours <= m:
            found = {tuple(t[1:]) for t in ls.list_tours(Ct, home)}
        else:
            beta, _ = ls.completion(W, home)
            found = set()
            for _ in range(MAX_DRAWS * m):  # a repeat is discarded: m distinct tours
                found.add(tuple(ls.sample_tour(W, beta, home, rng)[1:]))
                if len(found) == m:
                    break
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
    distr_obs: pd.DataFrame | None  # None: no distribution constraints
    max_distance: float  # tours above it are left out
    ntrs: int
    tolerance: float
    solver_options: dict
    bins: pd.IntervalIndex | None  # distance groups in ascending order
    gid_table: np.ndarray | None  # [bin, legs] -> Distrgroupid, -1 for none
    chain_shares: pd.Series  # share of the tours of each activity chain (input)
    truth: pd.DataFrame
    distance_bins: list[float]  # for the distance marginal
    seq_shares: pd.Series | None = None  # share of the tours per sequence of time periods (input)


def config_of(run: Path) -> dict:
    """The od2trs settings of a run: those of its finished od2trs run or, if it has none, the
    ones its experiment gives (defaults filled in)."""
    saved = run / "od2trs/config.toml"
    if saved.exists():
        return json.loads(saved.read_text())  # written as json
    sys.path.insert(0, str(HARNESS))
    import prepare
    from experiment import Experiment

    from od2trs.config import Config

    raw = json.loads((run / "experiment.json").read_text())
    bins = raw["distr_obs"]["distance_bins"]  # the open end was written as null
    raw["distr_obs"]["distance_bins"] = [math.inf if b is None else b for b in bins]
    exp = Experiment.model_validate(raw)
    return Config.model_validate(prepare.od2trs_config(exp, run)).model_dump(mode="json")


def observed_shares(inputs: Path, truth: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Shares of the tours per activity chain and per sequence of time periods: those of the
    survey (`chain_shares.csv`, `timeperiods_seq_shares.csv` in the inputs), or, for runs
    prepared before they existed, of the truth tours."""
    chains, seqs = inputs / "chain_shares.csv", inputs / "timeperiods_seq_shares.csv"
    if chains.exists() and seqs.exists():
        c, t = pd.read_csv(chains), pd.read_csv(seqs)
        shares = pd.Series(
            c["Percentage"].to_numpy(), index=[tuple(v.split(io.SEQ_SEP)) for v in c["chain"]]
        )
        seq = pd.Series(t["Percentage"].to_numpy(), index=t["timeperiods_seq"])
    else:
        log.warning("no survey shares in %s: taking them from the truth tours", inputs)
        shares = truth["Acts"].map(tuple).value_counts(normalize=True)
        seq = truth["Timeperiods"].map(io.SEQ_SEP.join).value_counts(normalize=True)
    shares.index = pd.Index(list(shares.index), tupleize_cols=False)  # chains, not a MultiIndex
    return shares, seq


def load(run: Path, chain_noise: float = 0.0, with_distribution: bool = False) -> Problem:
    cfg = config_of(run)
    tc, oc = cfg["tours"], cfg["optimisation"]
    if with_distribution and tc["distr_dims"] != ["Distance_grp"]:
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
    distr_obs = None
    if with_distribution:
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

    bins = gid_table = None
    if distr_obs is not None:
        grp = distr_obs.index.get_level_values("Distance_grp")
        bins = pd.IntervalIndex(grp.categories).sort_values()
        longest = int(distr_obs.index.get_level_values("Nolegs").max())
        gid_table = np.full((len(bins), longest + 1), -1)
        rows = distr_obs.reset_index()
        for iv, nolegs, gid, perc in zip(
            rows["Distance_grp"],
            rows["Nolegs"],
            rows["Distrgroupid"],
            rows["Percentage"],
            strict=True,
        ):
            if perc > 0:
                gid_table[bins.get_loc(iv), nolegs] = gid

    truth = pd.read_parquet(run / "truth_tours.parquet")
    shares, seq_shares = observed_shares(inputs, truth)
    if chain_noise:  # an approximate input: each share times a log-normal factor
        noise = np.random.default_rng(0).lognormal(0.0, chain_noise, len(shares))
        shares = shares * noise / (shares * noise).sum()
    solver_options = oc["solver_options"] or {"mip_lp_solver": "ipm"}
    edges = json.loads((run / "experiment.json").read_text())["distr_obs"]["distance_bins"]
    distance_bins = [math.inf if b is None else b for b in edges]  # the open end is null
    return Problem(
        od, tps, cell_dist, lookup, distr_obs, tc["max_costs"].get("Distance", math.inf), ntrs,
        oc["distribution_tolerance"], solver_options, bins, gid_table, shares, truth, distance_bins,
        seq_shares,
    )  # fmt: skip


# --- candidates of a (remnant) OD -----------------------------------------------------------------


def hosts(layers: ls.Layers, chain: tuple[str, ...]) -> np.ndarray:
    """Per zone, how many tours of the chain it can host: the smaller of its from-home trips of
    the first purpose and its to-home trips of the last."""
    n = len(chain) - 1
    first = layers.S.get((ls.purpose_of(chain[0], chain[1]), ls.direction_of(0, n)))
    last = layers.S.get((ls.purpose_of(chain[-2], chain[-1]), ls.direction_of(n - 1, n)))
    if first is None or last is None:
        return np.zeros(layers.N)
    leaving = sum(np.asarray(m.sum(axis=1)).ravel() for m in first)
    arriving = sum(np.asarray(m.sum(axis=0)).ravel() for m in last)
    return np.minimum(leaving, arriving)


def allocate(layers: ls.Layers, chain: tuple[str, ...], budget: float) -> list[tuple[int, int]]:
    """(home zone, candidates) for `budget` candidates of the chain, spread over the zones that
    can host it in proportion to the tours they can host, and at least one each."""
    weight = hosts(layers, chain)
    homes = np.flatnonzero(weight)
    if not len(homes):
        return []
    m = np.maximum(1, np.rint(budget * weight[homes] / weight[homes].sum())).astype(int)
    return list(zip(homes.tolist(), m.tolist(), strict=True))


def pool(p: Problem, od_left: pd.DataFrame, per_tour: float, seed: int, first_id: int):
    """The candidate tours of `od_left` (within `max_distance`, and in a distribution group if
    there are distribution constraints), as the compact tours table of `od2trs.tourtable` with
    Distance (and Distrgroupid). A chain gets `per_tour` times the tours it is expected to have
    (its share of the tours left) as candidates."""
    frame = od_left.reset_index().astype({"Timeperiod": str})
    layers = ls.Layers(frame, p.tps)
    tours_left = float(od_left.xs("FromHome", level="Direction")["Trips"].sum())
    tasks = []
    for chain, share in p.chain_shares.items():
        homes = allocate(layers, chain, per_tour * share * tours_left)
        tasks += [
            (chain, homes[i::HOME_CHUNKS], seed)
            for i in range(HOME_CHUNKS)
            if homes[i::HOME_CHUNKS]
        ]
    parts = []
    with Pool(initializer=_init, initargs=(frame, p.tps, p.lookup)) as workers:
        for chain, ids, loops in workers.imap_unordered(run_task, tasks, chunksize=1):
            if len(ids):
                parts.append((chain, ids, loops))

    nolegs, odpairids, acts, loopscnt, dists, gids = [], [], [], [], [], []
    for chain, ids, loops in parts:
        dist = np.round(p.cell_dist[ids].sum(axis=1), 3)
        legs = len(chain) - 1
        if p.gid_table is None:
            keep = dist <= p.max_distance
        else:
            code = p.bins.get_indexer(pd.cut(dist, p.bins))  # -1 outside the groups
            gid = np.where(code >= 0, p.gid_table[code, min(legs, p.gid_table.shape[1] - 1)], -1)
            keep = (gid >= 0) & (legs < p.gid_table.shape[1])
            gids += gid[keep].tolist()
        nolegs += [legs] * int(keep.sum())
        odpairids += [tuple(r) for r in ids[keep]]
        acts += [chain] * int(keep.sum())
        loopscnt += loops[keep].tolist()
        dists += dist[keep].tolist()
    index = pd.RangeIndex(first_id, first_id + len(nolegs), name="Tourid")
    extra = {"Distance": dists} | ({"Distrgroupid": gids} if p.gid_table is not None else {})
    return tt.compact_table(nolegs, odpairids, acts, loopscnt, index, extra)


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


def soften(m: opt.Model, penalty: float) -> opt.Model:
    """Let each distribution row leave its window, at `penalty` per tour outside it: a slack
    below the lower bound (+1) and one above the upper (-1) per row, as `opt.build_model` does."""
    k = len(m.distr_rows)
    slack = sparse.csc_matrix(
        (np.tile([1.0, -1.0], k), (np.repeat(m.distr_rows, 2), np.arange(2 * k))),
        shape=(m.matrix.shape[0], 2 * k),
    )
    return dataclasses.replace(
        m,
        cost=np.concatenate([m.cost, np.full(2 * k, penalty)]),
        x_lower=np.concatenate([m.x_lower, np.zeros(2 * k)]),
        x_upper=np.concatenate([m.x_upper, np.full(2 * k, np.inf)]),
        integer=np.concatenate([m.integer, np.zeros(2 * k, dtype=bool)]),
        matrix=sparse.hstack([m.matrix, slack], format="csc"),
    )


def short(tours: pd.DataFrame, m: opt.Model, headroom: pd.DataFrame) -> None:
    """Log the groups whose lower bound the candidates cannot reach even if every tour were used
    as often as its scarcest cell allows (one reason for an infeasible model)."""
    capacity = (
        pd.Series(m.x_upper[: len(tours)], index=tours.index).groupby(tours["Distrgroupid"]).sum()
    )
    lacking = headroom.loc[capacity.index].assign(capacity=capacity)  # no candidates, no row
    lacking = lacking[lacking["lower"] > lacking["capacity"]]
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


def write_model(m: opt.Model, path: Path) -> None:
    """Write the model as `.lp` or `.mps`; its columns are named c0, c1, ... in tour order."""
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
    h.passModel(lp)
    h.writeModel(str(path))
    if path.suffix == ".lp":  # HiGHS ends the file with an empty `semi` section; readers may balk
        text = path.read_text()
        path.write_text(
            text.replace("\nsemi\nend", "\nend") if text.rstrip().endswith("semi\nend") else text
        )


def read_solution(path: Path, tours: pd.Index) -> pd.Series:
    """Times used per tour from a solver's solution of an exported model. Understands the lines
    `c12 1` (Gurobi .sol, SCIP) and `<variable name="c12" ... value="1"/>` (CPLEX .sol); columns
    after the tours (slacks) are ignored."""
    if path.suffix == ".zip":  # solver-output.zip of NEOS: its first .sol file
        with zipfile.ZipFile(path) as archive:
            name = next(n for n in archive.namelist() if n.endswith(".sol"))
            text = archive.read(name).decode()
    else:
        text = path.read_text()
    found = re.findall(r"^\s*c(\d+)\s+([-+0-9.eE]+)\b", text, flags=re.MULTILINE)
    found += re.findall(r'name="c(\d+)"[^>]*?value="([-+0-9.eE]+)"', text)
    if not found:
        raise ValueError(f"No values of the columns c0, c1, ... found in {path}")
    values = np.zeros(len(tours), dtype=np.int64)
    for column, value in found:
        if int(column) < len(tours):
            values[int(column)] = round(float(value))
    return pd.Series(values, index=tours.rename("Tourid"), name="Timesused")


def marginal_tvds(p: Problem, model: pd.DataFrame) -> dict[str, float]:
    """Total variation distance between the shares of the truth tours and of the model tours
    (each counted `Timesused` times) in the marginals the validation compares: the number of
    legs, the sequences of time periods and purposes, the distance group, and also the activity
    chain and the home zone. `model` is the expanded tours table."""

    def seq(column: pd.Series) -> pd.Series:
        return column.map(lambda v: ";".join(v))

    def distance(tours: pd.DataFrame) -> pd.Series:
        return pd.cut(tours["Distance"], p.distance_bins).astype(str)

    truth = p.truth
    keys = {
        "Nolegs": (truth["Nolegs"], model["Nolegs"]),
        "Timeperiods_seq": (seq(truth["Timeperiods"]), seq(model["Timeperiods"])),
        "Purposes_seq": (seq(truth["Purposes"]), seq(model["Purposes"])),
        "Distance_grp": (distance(truth), distance(model)),
        "Acts_seq": (seq(truth["Acts"]), seq(model["Acts"])),
        "Home zone": (truth["Origs"].map(lambda v: v[0]), model["Origs"].map(lambda v: v[0])),
    }
    out = {}
    for name, (wanted, got) in keys.items():
        a = wanted.value_counts(normalize=True)
        b = model["Timesused"].groupby(got.to_numpy()).sum()
        b = b / b.sum()
        both = a.index.union(b.index)
        out[name] = 0.5 * float(
            (a.reindex(both, fill_value=0) - b.reindex(both, fill_value=0)).abs().sum()
        )
    return out


def solve_round(
    p, od_left, bounds, delivered, r, per_tour, first_id, time_limit, penalty, export, solution, fmt
):
    """(chosen tours with Timesused, number of candidates) of one round; None to stop (no tours,
    no solution, or the model was exported)."""
    if solution is not None and r == 1:
        tours = io.read_tours(export / "tours.parquet")
        timesused = read_solution(solution, tours.index)
        log.info("round 1: %d columns from %s", len(tours), solution)
    else:
        tours = pool(p, od_left, per_tour, r, first_id)
        if tours.empty:
            log.info("round %d: no candidate tours in the remnant", r)
            return None
        log.info(
            "round %d: %s candidates (by legs: %s)",
            r,
            f"{len(tours):,}",
            tours["Nolegs"].value_counts().sort_index().to_dict(),
        )
        model = opt.build_model(tours, od_left, p.ntrs)
        headroom = None
        if p.distr_obs is not None:
            headroom = pd.DataFrame(
                {
                    "lower": (bounds["lower"] - delivered).clip(lower=0),
                    "upper": bounds["upper"] - delivered,
                }
            )
            model = with_distribution_rows(model, tours, headroom)
            if r == 1:
                reference = opt.build_model(tours, od_left, p.ntrs, p.distr_obs, p.tolerance)
                assert same_rows(model, reference), "distribution rows differ from opt.build_model"
            if penalty is not None:
                model = soften(model, penalty)
        if export is not None and r == 1:
            export.mkdir(parents=True, exist_ok=True)
            write_model(model, export / f"model.{fmt}")
            io.write_tours(tours, export / "tours.parquet", p.od.astype({"Odpairid": int}))
            size = (export / f"model.{fmt}").stat().st_size
            log.info(
                "exported %d columns to %s (model.%s: %.1f MB)", len(tours), export, fmt, size / 1e6
            )
            return None
        timesused = opt.solve(model, time_limit, p.solver_options)
        if timesused is None:
            log.info("round %d: no feasible solution (infeasible, or the time limit)", r)
            if headroom is not None:
                short(tours, model, headroom)
            return None
    used = tours.assign(Timesused=timesused)
    return used[used["Timesused"] > 0], len(tours)


def main(
    run: Path,
    rounds: int,
    per_tour: float,
    chain_noise: float,
    time_limit: float,
    distribution: str,
    penalty: float,
    export: Path | None,
    fmt: str,
    solution: Path | None,
    save: Path | None,
) -> None:
    p = load(run, chain_noise, distribution != "none")
    grouped = p.distr_obs is not None
    soft = penalty if distribution == "soft" else None
    bounds = window(p) if grouped else None
    truth = tour_keys(p.truth)
    total = int(p.od["Trips"].sum())
    left = np.zeros(len(p.cell_dist), dtype=np.int64)
    left[p.od["Odpairid"].to_numpy()] = p.od["Trips"].to_numpy()
    delivered = pd.Series(0, index=bounds.index) if grouped else None  # tours used per group
    chosen, table, marginals, next_id = [], [], [], 1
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
                p,
                left_over(p, left),
                bounds,
                delivered,
                r,
                per_tour,
                next_id,
                time_limit,
                soft,
                export,
                solution,
                fmt,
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
        chosen.append(used)

        all_used = tt.expand_tours(pd.concat(chosen), od_ids)
        precision, recall, f1 = match(truth, tour_keys(all_used, all_used["Timesused"]))
        chains = Counter()
        for chain, n in zip(all_used["Acts"], all_used["Timesused"], strict=True):
            chains[tuple(chain)] += int(n)
        chain_tvd = 0.5 * float(
            (pd.Series(chains.values(), index=pd.Index(list(chains), tupleize_cols=False))
             .reindex(p.chain_shares.index, fill_value=0) / sum(chains.values())
             - p.chain_shares).abs().sum()
        )  # fmt: skip
        row = {
            "round": r,
            "candidates": candidates_n,
            "tours used": int(used["Timesused"].sum()),
            "trips": int((used["Nolegs"] * used["Timesused"]).sum()),
            "covered": 1 - left.sum() / total,
            "left trips": int(left.sum()),
            "precision": precision,
            "recall": recall,
            "f1": f1,
        }
        if grouped:
            delivered = delivered.add(used.groupby("Distrgroupid")["Timesused"].sum(), fill_value=0)
            shares = delivered / delivered.sum()
            wanted = p.distr_obs.set_index("Distrgroupid")["Percentage"].groupby(level=0).sum()
            row["tvd distance"] = 0.5 * float(
                (shares.reindex(wanted.index, fill_value=0) - wanted / wanted.sum()).abs().sum()
            )
        table.append({**row, "tvd chains": chain_tvd, "seconds": seconds})
        print(pd.DataFrame(table).round(4).to_string(index=False), flush=True)
        marginals.append({"round": r, **marginal_tvds(p, all_used)})
        print("marginals (total variation distance to the truth):")
        print(pd.DataFrame(marginals).round(4).to_string(index=False), flush=True)
        if left.sum() == 0:
            break


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", nargs="?", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument(
        "--per-tour",
        type=float,
        default=10.0,
        help="candidates per tour a chain is expected to have",
    )
    parser.add_argument(
        "--chain-noise", type=float, default=0.0, help="sd of the log-normal noise on chain shares"
    )
    parser.add_argument("--time-limit", type=float, default=600.0, help="seconds per round")
    parser.add_argument(
        "--distribution",
        choices=["none", "hard", "soft"],
        default="none",
        help="distance distribution as constraints: none (default), hard windows, soft windows",
    )
    parser.add_argument(
        "--penalty", type=float, default=1.0, help="soft: cost per tour outside a window"
    )
    parser.add_argument("--export", type=Path, help="write the model of round 1 to this folder")
    parser.add_argument("--export-format", choices=["lp", "mps"], default="lp")
    parser.add_argument(
        "--solution", type=Path, help="a solver's solution of the model in --export (round 1)"
    )
    parser.add_argument(
        "--save",
        type=Path,
        help="folder for the chosen tours of each round; "
        "rounds found there are read instead of solved",
    )
    args = parser.parse_args()
    if args.solution and not args.export:
        parser.error("--solution needs --export (the folder with the model's tours)")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("od2trs.optimise.highs").setLevel(logging.WARNING)
    main(
        args.run,
        args.rounds,
        args.per_tour,
        args.chain_noise,
        args.time_limit,
        args.distribution,
        args.penalty,
        args.export,
        args.export_format,
        args.solution,
        args.save,
    )
