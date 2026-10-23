"""Is a Markov-chain population a good proxy for the distributions per tour size?

usage: python markov_proxy.py [RUN_DIR] [REPS]

Draws a synthetic population from the layered graph and compares it with the truth tours, per
number of legs N. The assumed inputs are the shares of the activity chains (taken from the truth)
and the OD; nothing else of the truth is used. The number of tours follows from the trips:
K = trips / sum(n * share of n-leg tours).

    markov   home zone of a chain in proportion to the tours the Markov chain expects there
             (trips of the first leg * probability of getting home), tours drawn with `sample_tour`
    uniform  home zone in proportion to its number of tours, every tour of the graph equally likely

Reported per N (mean over REPS repetitions, TVD = total variation distance to the truth):
    dist       TVD of the Distance_grp distribution (what distr_obs.csv calibrates)
    tp         TVD of the sequence of time periods (not calibrated in the 16-group run)
    tp|chain   the same within each chain, weighted by the chain's share
    floor      TVD between two repetitions of the proxy (sampling noise at this size)
    raked      `tp` after reweighting the sample so that Distance_grp matches distr_obs.csv,
               and the target mass in Distance_grp bins the sample never reaches
    overuse    share of the drawn trips beyond the trips of their OD cell (draws are with
               replacement; capacity is not tracked)
`flat` is a baseline for `dist`: the Distance_grp distribution summed over N, used for every N.
"""

import sys
import zlib
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

import layered_sparse as ls
import numpy as np
import pandas as pd
from chains_berlin import DEFAULT_RUN, load
from recall_vs_m import completions

STRATEGIES = ("markov", "uniform")
BINS = [0.0, 2000.0, 5000.0, 10000.0, 20000.0, 40000.0, np.inf]
SEED = 0

_layers = None
_dist = None
_quota = None
_reps = None


def _init(od, tps, dist, quota, reps):
    global _layers, _dist, _quota, _reps
    _layers = ls.Layers(od, tps)
    _dist, _quota, _reps = dist, quota, reps


def distance_bin(distance: float) -> int:
    """Index of the interval (a, b] of BINS that holds `distance`."""
    return int(np.searchsorted(BINS[1:], distance, side="left"))


def distance_matrix(run: Path, layers: ls.Layers) -> np.ndarray:
    """Centroid distance between every pair of zones (inf where the costs file has none)."""
    costs = pd.read_csv(run / "inputs/costs.csv")
    zone = {z: i for i, z in enumerate(layers.zones)}
    costs = costs[costs["Orig"].isin(zone) & costs["Dest"].isin(zone)]
    dist = np.full((layers.N, layers.N), np.inf)
    dist[costs["Orig"].map(zone), costs["Dest"].map(zone)] = costs["Distance"]
    return dist


def build(acts: list[str], home: int):
    """(W, Ct, beta, den, tours) of a home zone and chain, or None if it has no tour."""
    W = _layers.legs(acts, home)
    if W is None:
        return None
    C = ls.connectivity(W, home)
    Ct = ls.trim(C, ls.forward(C, home), ls.backward(C, home))
    tours = ls.count_tours(Ct, home)
    if tours == 0:
        return None
    beta, den = ls.completion(W, home)
    return W, Ct, beta, den, tours


def run_task(chain):
    """{(strategy, rep): (records, edge usage)} of one chain over all its home zones.

    A record is (legs, chain, periods, Distance_grp) -> number of tours."""
    acts, n = list(chain), len(chain) - 1
    legs = [
        (ls.purpose_of(a, b), ls.direction_of(i, n))
        for i, (a, b) in enumerate(zip(acts, acts[1:], strict=False))
    ]
    homes = _layers.homes
    seed = zlib.crc32(">".join(chain).encode())

    weights = {s: np.zeros(len(homes)) for s in STRATEGIES}
    for j, home in enumerate(homes):
        built = build(acts, home)
        if built is not None:
            _, _, beta, den, tours = built
            weights["markov"][j] = den[0][home, 0] * beta[0][home, 0]
            weights["uniform"][j] = tours

    alloc = {}  # (strategy, rep) -> tours per home zone
    for si, s in enumerate(STRATEGIES):
        if weights[s].sum() == 0:
            continue
        for r in range(_reps):
            rng = np.random.default_rng([seed, SEED, si, r])
            alloc[s, r] = rng.multinomial(_quota[chain], weights[s] / weights[s].sum())

    out = {key: (Counter(), Counter()) for key in alloc}
    for j, home in enumerate(homes):
        if not any(a[j] for a in alloc.values()):
            continue
        W, Ct, beta, _, _ = build(acts, home)
        cnt = completions(Ct, home)
        rng = np.random.default_rng([seed, SEED, 99, j])
        for (s, r), a in alloc.items():
            records, edges = out[s, r]
            for _ in range(a[j]):
                tour = (
                    ls.sample_tour(W, beta, home, rng)
                    if s == "markov"
                    else ls.sample_tour(Ct, cnt, home, rng)
                )
                zones = [home, *(z for z, _ in tour[1:])]
                tps = tuple(t for _, t in tour[1:])
                distance = _dist[zones[:-1], zones[1:]].sum()
                records[n, chain, tps, distance_bin(distance)] += 1
                for i, (purpose, direction) in enumerate(legs):
                    edges[purpose, direction, zones[i], zones[i + 1], tps[i]] += 1
    return out


# --- the truth ------------------------------------------------------------------------------------


def truth_records(truth: pd.DataFrame, layers: ls.Layers, dist: np.ndarray) -> pd.DataFrame:
    zone = {z: i for i, z in enumerate(layers.zones)}
    tp = {t: i for i, t in enumerate(layers.tps)}
    rows = []
    for t in truth.itertuples():
        zones = [zone[z] for z in (*t.Origs, t.Origs[0])]
        tps = tuple(tp[u] for u in t.Timeperiods)
        rows.append(
            (t.Nolegs, tuple(t.Acts), tps, distance_bin(dist[zones[:-1], zones[1:]].sum()), 1)
        )
    return frame(Counter(r[:4] for r in rows))


def frame(records: Counter) -> pd.DataFrame:
    df = pd.DataFrame(
        [(*k, v) for k, v in records.items()], columns=["n", "chain", "tps", "bin", "w"]
    )
    df["w"] = df["w"].astype(float)
    return df


# --- comparison -----------------------------------------------------------------------------------


def shares(df: pd.DataFrame, cols: list[str]) -> pd.Series:
    g = df.groupby(cols)["w"].sum()
    return g / g.sum() if g.sum() > 0 else g


def tvd(p: pd.Series, q: pd.Series) -> float:
    return 0.5 * float(p.sub(q, fill_value=0).abs().sum())


def tvd_by_chain(a: pd.DataFrame, b: pd.DataFrame, cols: list[str], weight: pd.Series) -> float:
    """TVD of the `cols` distribution within each chain, weighted by the chain's `weight`."""
    total = 0.0
    for chain, w in weight.items():
        pa, pb = a[a["chain"] == chain], b[b["chain"] == chain]
        if len(pa) and len(pb):
            total += w * tvd(shares(pa, cols), shares(pb, cols))
    return total


def rake(df: pd.DataFrame, target: pd.Series) -> tuple[pd.DataFrame, pd.Series]:
    """Weights so that P(Distance_grp | legs) equals `target`; also, per N, the target mass in
    bins the sample never reaches."""
    cur = df.groupby(["n", "bin"])["w"].sum()
    cur = cur / cur.groupby("n").transform("sum")
    factor = (target / cur).dropna()
    out = df.join(factor.rename("f"), on=["n", "bin"])
    out["w"] = out["w"] * out["f"].fillna(0.0)
    missing = target[~target.index.isin(cur.index)].groupby("n").sum()
    return out.drop(columns="f"), missing


def overuse(edges: Counter, od_trips: dict) -> float:
    used = sum(edges.values())
    return sum(max(0, v - od_trips.get(k, 0)) for k, v in edges.items()) / used


def main(run: Path, reps: int) -> None:
    od, truth, tps = load(run)
    layers = ls.Layers(od, tps)
    dist = distance_matrix(run, layers)
    truth["chain"] = truth["Acts"].map(tuple)
    ref = truth_records(truth, layers, dist)

    # assumed inputs: chain shares, number of tours from the trips
    chain_share = truth["chain"].value_counts(normalize=True)
    legs_per_tour = sum((len(c) - 1) * s for c, s in chain_share.items())
    total_tours = od["Trips"].sum() / legs_per_tour
    quota = {c: int(round(total_tours * s)) for c, s in chain_share.items()}
    print(
        f"tours from the trips: {total_tours:,.0f} (truth {len(truth):,}), "
        f"drawn {sum(quota.values()):,}"
    )

    target = pd.read_csv(run / "inputs/distr_obs.csv")
    labels = {str(iv): i for i, iv in enumerate(pd.IntervalIndex.from_breaks(BINS))}
    target["bin"] = target["Distance_grp"].map(labels)
    target = target.set_index(["Nolegs", "bin"])["Percentage"]
    target.index.names = ["n", "bin"]
    target = target / target.groupby("n").transform("sum")

    od_norm = od.assign(Direction=od["Direction"].replace({"NonHomeBased": "NonHome"}))
    zone = {z: i for i, z in enumerate(layers.zones)}
    tpi = {t: i for i, t in enumerate(layers.tps)}
    od_trips = {
        (r.Purpose, r.Direction, zone[r.Orig], zone[r.Dest], tpi[r.Timeperiod]): r.Trips
        for r in od_norm.itertuples()
    }

    draws = {
        key: [Counter(), Counter()] for key in ((s, r) for s in STRATEGIES for r in range(reps))
    }
    with Pool(initializer=_init, initargs=(od, tps, dist, quota, reps)) as pool:
        for part in pool.imap_unordered(run_task, list(quota), chunksize=1):
            for key, (records, edges) in part.items():
                draws[key][0].update(records)
                draws[key][1].update(edges)

    flat = ref.groupby("bin")["w"].sum() / ref["w"].sum()
    rows = []
    for n in sorted(ref["n"].unique()):
        r_n = ref[ref["n"] == n]
        w_chain = shares(r_n, ["chain"])
        flat_row = {"N": n, "who": "flat", "dist": tvd(shares(r_n, ["bin"]), flat)}
        rows.append(flat_row)
        for s in STRATEGIES:
            samples = [frame(draws[s, r][0]) for r in range(reps)]
            samples = [df[df["n"] == n] for df in samples]
            metrics = {
                "dist": [],
                "tp": [],
                "tp|chain": [],
                "raked tp": [],
                "unreachable": [],
                "overuse": [],
            }
            for r, df in enumerate(samples):
                metrics["dist"].append(tvd(shares(df, ["bin"]), shares(r_n, ["bin"])))
                metrics["tp"].append(tvd(shares(df, ["tps"]), shares(r_n, ["tps"])))
                metrics["tp|chain"].append(tvd_by_chain(df, r_n, ["tps"], w_chain))
                full = frame(draws[s, r][0])
                rk, missing = rake(full, target)
                rk = rk[rk["n"] == n]
                metrics["raked tp"].append(tvd(shares(rk, ["tps"]), shares(r_n, ["tps"])))
                metrics["unreachable"].append(float(missing.get(n, 0.0)))
                metrics["overuse"].append(overuse(draws[s, r][1], od_trips))
            floor = (
                np.mean(
                    [
                        tvd(shares(samples[a], ["tps"]), shares(samples[b], ["tps"]))
                        for a in range(reps)
                        for b in range(a + 1, reps)
                    ]
                )
                if reps > 1
                else np.nan
            )
            rows.append(
                {
                    "N": n,
                    "who": s,
                    **{k: float(np.mean(v)) for k, v in metrics.items()},
                    "tp floor": floor,
                }
            )
    table = pd.DataFrame(rows).set_index(["N", "who"])
    print(table.round(4).to_string())


if __name__ == "__main__":
    main(
        Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_RUN,
        int(sys.argv[2]) if len(sys.argv) > 2 else 3,
    )
