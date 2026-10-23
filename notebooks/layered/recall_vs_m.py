"""How many candidate tours per home zone and chain does it take to cover the truth?

usage: python recall_vs_m.py [RUN_DIR]

For every (home zone, truth chain) with tours in the layered graph, builds at most m candidates
with three strategies and counts the truth tours among them. If the graph has at most m tours,
all of them are candidates (recall 1).

    markov   draws of `sample_tour` (trips * beta) until m distinct tours, repeats discarded
    uniform  the same with draws that give every tour of the graph the same chance
    top      the m tours with the highest probability under the Markov chain

Run from this folder or the repository root; RUN_DIR is a validation run (see chains_berlin.py).
"""

import sys
import zlib
from collections import Counter, defaultdict
from multiprocessing import Pool
from pathlib import Path

import layered_sparse as ls
import numpy as np
import pandas as pd
from chains_berlin import DEFAULT_RUN, load

MS = (10, 30, 100, 300, 1000, 3000)
STRATEGIES = ("markov", "uniform", "top")
MAX_ENUMERATED = 50_000  # the `top` strategy lists every tour of a (home, chain)
HOME_CHUNKS = 4
MAX_DRAWS = 20  # per candidate: stop after MAX_DRAWS * m draws if the graph keeps repeating tours

_layers = None
_truth = None


def _init(od, tps, truth):
    global _layers, _truth
    _layers = ls.Layers(od, tps)
    _truth = truth


def truth_keys(truth: pd.DataFrame, layers: ls.Layers) -> dict:
    """{(chain, home): Counter of tours}; a tour is the (zone, tp) of the arrival of each leg."""
    zone = {z: i for i, z in enumerate(layers.zones)}
    tp = {t: i for i, t in enumerate(layers.tps)}
    keys = defaultdict(Counter)
    for t in truth.itertuples():
        dests = [*t.Origs[1:], t.Origs[0]]
        key = tuple((zone[d], tp[u]) for d, u in zip(dests, t.Timeperiods, strict=True))
        keys[tuple(t.Acts), zone[t.Origs[0]]][key] += 1
    return keys


def completions(Ct, home: int) -> list[np.ndarray]:
    """`cnt[i][z, t]`: the number of tours that continue from node (z, t) of layer i."""
    N, K = Ct[0][0].shape[0], len(Ct[0])
    cnt = [None] * len(Ct) + [np.zeros((N, K))]
    cnt[-1][home, :] = 1
    for i in reversed(range(len(Ct))):
        cnt[i] = ls.from_now(ls.by_period(Ct[i], cnt[i + 1]))
    return cnt


def candidates(strategy, m, Ct, W, beta, cnt, ranked, home, rng) -> set:
    if strategy == "top":
        return {tuple(t[1:]) for t in ranked[:m]}
    # markov: edges by the trips; otherwise edges weighted 1, nodes by the tours that continue
    graph, weights = (W, beta) if strategy == "markov" else (Ct, cnt)
    found = set()
    for _ in range(MAX_DRAWS * m):  # a repeat is discarded, so the list has m distinct tours
        found.add(tuple(ls.sample_tour(graph, weights, home, rng)[1:]))
        if len(found) == m:
            break
    return found


def run_task(task):
    """{(strategy, m, legs): [candidates, truth tours covered]} for some homes of one chain."""
    chain, homes = task
    acts, legs = list(chain), len(chain) - 1
    rng = np.random.default_rng([zlib.crc32(">".join(chain).encode()), homes[0]])
    totals = defaultdict(lambda: [0, 0])
    for home in homes:
        W = _layers.legs(acts, home)
        if W is None:
            continue
        C = ls.connectivity(W, home)
        Ct = ls.trim(C, ls.forward(C, home), ls.backward(C, home))
        n_tours = ls.count_tours(Ct, home)
        if n_tours == 0:
            continue
        truth = _truth.get((chain, home), Counter())
        beta, den = ls.completion(W, home)
        cnt = completions(Ct, home)
        ranked = None
        for m in MS:
            for strategy in STRATEGIES:
                if n_tours <= m:
                    found, covered = n_tours, sum(truth.values())
                else:
                    if strategy == "top" and ranked is None:
                        if n_tours > MAX_ENUMERATED:
                            continue
                        tours = ls.list_tours(Ct, home)
                        prob = [ls.tour_probability(W, den, t, beta[0][home, 0]) for t in tours]
                        ranked = [tours[i] for i in np.argsort(prob)[::-1]]
                    found_set = candidates(strategy, m, Ct, W, beta, cnt, ranked, home, rng)
                    found, covered = len(found_set), sum(truth[k] for k in found_set if k in truth)
                totals[strategy, m, legs][0] += found
                totals[strategy, m, legs][1] += covered
    return dict(totals)


def main(run: Path) -> None:
    od, truth, tps = load(run)
    layers = ls.Layers(od, tps)
    keys = truth_keys(truth.assign(Acts=truth["Acts"].map(tuple)), layers)
    homes = layers.homes
    chains = truth["Acts"].map(tuple).value_counts().index
    tasks = [(c, homes[i::HOME_CHUNKS]) for c in chains for i in range(HOME_CHUNKS)]

    totals = defaultdict(lambda: [0, 0])
    with Pool(initializer=_init, initargs=(od, tps, keys)) as pool:
        for part in pool.imap_unordered(run_task, tasks, chunksize=1):
            for k, (found, covered) in part.items():
                totals[k][0] += found
                totals[k][1] += covered

    n_truth = truth["Nolegs"].value_counts()
    rows = []
    for (strategy, m, legs), (found, covered) in sorted(totals.items()):
        rows.append((strategy, m, legs, found, covered, covered / n_truth[legs]))
    table = pd.DataFrame(rows, columns=["strategy", "m", "legs", "candidates", "covered", "recall"])
    by_legs = table.pivot_table(index=["strategy", "m"], columns="legs", values="recall")
    cand_4 = (
        table[table["legs"] == 4].set_index(["strategy", "m"])["candidates"].rename("cand 4 legs")
    )
    overall = table.groupby(["strategy", "m"]).agg(
        candidates=("candidates", "sum"), covered=("covered", "sum")
    )
    overall["recall"] = overall["covered"] / n_truth.sum()
    out = pd.concat(
        [overall[["candidates", "recall"]], by_legs.add_prefix("recall "), cand_4], axis=1
    )
    print(out.round(4).to_string())


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_RUN)
