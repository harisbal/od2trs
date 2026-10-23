"""How well tours respect the calibration distributions, and soft rows that steer them there.

usage: python calibration.py RUN_DIR TOURS.parquet [TOURS.parquet ...]

The calibration distributions are the survey inputs of a run: tours per distance group and
number of legs (`distr_obs.csv`), per activity chain (`chain_shares.csv`), per sequence of time
periods (`timeperiods_seq_shares.csv`) and per chain and distance group
(`chain_distance_shares.csv`). `scorecard` measures the total variation distance (0 = identical,
1 = disjoint) between the shares of the tours used and each target; it needs no truth. The
columns marked (validation) compare with the truth tours, which a real application has not got.

`with_soft_rows` adds a soft row per group of one distribution to an `od2trs.optimise` model: the
tours of the group used must stay within the target count +/- a relative window (plus a few
tours), and each tour outside it costs `penalty`. See `consensus_resolve.py`.
"""

import argparse
import dataclasses
import logging
from pathlib import Path

import numpy as np
import pandas as pd
import remnant_rounds as rr
from scipy import sparse

from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("calibration")
SEP = io.SEQ_SEP


# --- the targets and the keys of tours ------------------------------------------------------------


def chain_distance_target(run: Path) -> pd.Series | None:
    """Share of the tours per `chain|distance group`, from the survey of the run (None for runs
    prepared before it existed)."""
    path = run / "inputs/chain_distance_shares.csv"
    if not path.exists():
        return None
    t = pd.read_csv(path)
    return pd.Series(t["Percentage"].to_numpy(), index=t["chain"] + "|" + t["Distance_grp"])


def group_ids(p: rr.Problem, distance: pd.Series, legs: pd.Series) -> np.ndarray:
    """Distribution group of each tour (-1: none), as `rr.pool` assigns them."""
    code = p.bins.get_indexer(pd.cut(distance, p.bins))
    longest = p.gid_table.shape[1]
    gid = p.gid_table[np.maximum(code, 0), np.minimum(legs.to_numpy(), longest - 1)]
    return np.where((code >= 0) & (legs.to_numpy() < longest), gid, -1)


def chain_text(acts: pd.Series) -> pd.Series:
    return acts.map(SEP.join)


def distance_label(p: rr.Problem, distance: pd.Series) -> pd.Series:
    return pd.cut(distance, p.distance_bins).astype(str)


def keys_of(p: rr.Problem, tours: pd.DataFrame) -> dict[str, np.ndarray]:
    """The key of each tour in the four distributions. `tours` is an expanded table (the truth,
    or `tt.expand_tours` of a compact one)."""
    chain = chain_text(tours["Acts"])
    return {
        "distance|legs": group_ids(p, tours["Distance"], tours["Nolegs"]),
        "chain": chain.to_numpy(),
        "time-period sequence": tours["Timeperiods"].map(SEP.join).to_numpy(),
        "chain|distance": (chain + "|" + distance_label(p, tours["Distance"])).to_numpy(),
    }


def targets_of(p: rr.Problem, chain_distance: pd.Series | None) -> dict[str, pd.Series]:
    """The target share of each group of the four distributions."""
    obs = p.distr_obs.reset_index().groupby("Distrgroupid")["Percentage"].first()
    chains = p.chain_shares.copy()
    chains.index = [SEP.join(c) for c in chains.index]
    out = {
        "distance|legs": obs / obs.sum(),
        "chain": chains,
        "time-period sequence": p.seq_shares,
    }
    if chain_distance is not None:
        out["chain|distance"] = chain_distance
    return out


# --- the scorecard --------------------------------------------------------------------------------


def tvd(a: pd.Series, b: pd.Series) -> float:
    a, b = a / a.sum(), b / b.sum()
    both = a.index.union(b.index)
    return 0.5 * float((a.reindex(both, fill_value=0) - b.reindex(both, fill_value=0)).abs().sum())


def shares(keys: np.ndarray, weights: np.ndarray) -> pd.Series:
    return pd.Series(weights, dtype=float).groupby(keys).sum()


def scorecard(
    p: rr.Problem, tours: pd.DataFrame, od_ids: pd.DataFrame, chain_distance: pd.Series | None
) -> pd.DataFrame:
    """Deviation of the tours used (`tours` with `Timesused`) from each calibration target."""
    model = tt.expand_tours(tours, od_ids)
    weights = tours["Timesused"].to_numpy(float)
    got = keys_of(p, model)
    truth = keys_of(p, p.truth)
    targets = targets_of(p, chain_distance)
    rows = []
    for name, target in targets.items():
        mine = shares(got[name], weights)
        real = shares(truth[name], np.ones(len(p.truth)))
        if name == "distance|legs":  # groups outside the targets (-1) are not compared
            mine, real = mine.drop(-1, errors="ignore"), real.drop(-1, errors="ignore")
        rows.append(
            {
                "distribution": name,
                "groups": len(target),
                "deviation from target": tvd(target, mine),
                "(validation) target from truth": tvd(target, real),
                "(validation) output from truth": tvd(mine, real),
            }
        )
    # the distance distribution within each number of legs, and within each chain
    legs = model["Nolegs"].to_numpy()
    for n in sorted(p.distr_obs.index.get_level_values("Nolegs").unique()):
        sel = (legs == n) & (got["distance|legs"] >= 0)
        want = targets["distance|legs"][
            p.distr_obs.reset_index().query("Nolegs == @n")["Distrgroupid"].unique()
        ]
        rows.append(
            {
                "distribution": f"distance within {n} legs",
                "groups": len(want),
                "deviation from target": tvd(want, shares(got["distance|legs"][sel], weights[sel])),
            }
        )
    if chain_distance is not None:  # tours-weighted mean over chains of the distance TVD
        chains = pd.Series(chain_distance.index.str.split("|").str[0], index=chain_distance.index)
        mine = shares(got["chain|distance"], weights)
        within, total = 0.0, 0.0
        for chain, want in chain_distance.groupby(chains):
            have = mine[mine.index.str.startswith(chain + "|")]
            within += want.sum() * (tvd(want, have) if len(have) else 1.0)
            total += want.sum()
        rows.append(
            {
                "distribution": "distance within chain (mean)",
                "groups": len(chain_distance),
                "deviation from target": within / total,
            }
        )
    covered = float((tours["Nolegs"] * tours["Timesused"]).sum()) / float(p.od["Trips"].sum())
    out = pd.DataFrame(rows)
    out.attrs["covered"] = covered
    return out


def load(run: Path) -> tuple[rr.Problem, pd.DataFrame, pd.Series | None]:
    p = rr.load(run, 0.0, True)
    return p, p.od.astype({"Odpairid": int}), chain_distance_target(run)


# --- soft rows ------------------------------------------------------------------------------------


def with_soft_rows(
    m: opt.Model, codes: np.ndarray, target: pd.Series, tol: float, extra: int, penalty: float
) -> opt.Model:
    """`m` plus a soft row per group of the candidates (`codes`, one per tour column): the tours
    of the group used, within `target` (a count per group) +/- `tol` (and `extra` tours), at
    `penalty` per tour outside. A slack below the lower bound (+1) and one above the upper (-1)
    per row, as `rr.soften`. Groups without a target must stay within `extra` tours."""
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


def start_with_slack(m: opt.Model, start: np.ndarray, n_soft: int) -> np.ndarray:
    """`start` for the tour columns and, for the last `n_soft` soft rows, the slack that makes
    it feasible there."""
    x = np.zeros(m.matrix.shape[1])
    x[: len(start)] = start
    if n_soft:
        act = m.matrix[-n_soft:, : len(start)] @ start
        low, up = m.row_lower[-n_soft:], m.row_upper[-n_soft:]
        x[-2 * n_soft :][0::2] = np.maximum(0, low - act)
        x[-2 * n_soft :][1::2] = np.maximum(0, act - up)
    return x


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", type=Path)
    parser.add_argument("tours", type=Path, nargs="+")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    problem, ids, cd = load(args.run)
    for path in args.tours:
        card = scorecard(problem, io.read_tours(path), ids, cd)
        print(f"\n{path}  (trips covered {card.attrs['covered']:.4f})")
        print(card.round(4).fillna("").to_string(index=False))
