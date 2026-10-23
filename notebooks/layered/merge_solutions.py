"""One model over the tours several staged runs chose, solved cold and from the best run's solution.

usage: python merge_solutions.py DIR [DIR ...] [--run RUN_DIR] [--time-limit 600]
                                 [--distribution hard|soft] [--penalty 1] [--variants cold,warm]

Each DIR is the `--save` folder of a `staged_rounds.py` run (`stage*.parquet`, the tours it chose
and how often). Every one of those runs is a solution of the whole problem, so the union of
their tours is a pool that holds each of them. The model of `od2trs.optimise` is built on that
pool (all trips of the OD, the distance windows, a cap per number of legs from the observed
distribution) and solved

    cold   from scratch
    warm   starting from the solution of the best run

and reported next to the runs themselves. Also reported: the tours that every run chose, and
how many of them are tours of the truth, against the tours only one run chose.
"""

import argparse
import logging
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
import remnant_rounds as rr
import staged_rounds as sf
from chains_berlin import DEFAULT_RUN

from od2trs import io
from od2trs import optimise as opt
from od2trs import tourtable as tt

log = logging.getLogger("merge_solutions")


def read_run(folder: Path) -> pd.DataFrame:
    """The tours a staged run chose, all its stages."""
    files = sorted(folder.glob("stage*.parquet"), key=lambda f: int(f.stem.removeprefix("stage")))
    if not files:
        raise FileNotFoundError(f"no stage*.parquet in {folder}")
    return pd.concat([io.read_tours(f) for f in files])


def key_of(tours: pd.DataFrame) -> list[tuple]:
    """A tour is its chain and the OD cells of its legs."""
    return list(
        zip(
            (tuple(a) for a in tours["Acts"]),
            (tuple(int(c) for c in o) for o in tours["Odpairids"]),
            strict=True,
        )
    )


def union(runs: list[pd.DataFrame]) -> tuple[pd.DataFrame, list[np.ndarray]]:
    """The pool of the distinct tours of all runs and, per run, the times each is used."""
    keys = [key_of(r) for r in runs]
    position, take = {}, []  # tour -> its place in the pool; per run, the rows that are new
    for run_keys in keys:
        new = []
        for i, key in enumerate(run_keys):
            if key not in position:
                position[key] = len(position)
                new.append(i)
        take.append(new)
    columns = ["Nolegs", "Odpairids", "Acts", "Loopscnt", "Distance", "Distrgroupid"]
    pool = pd.concat([run.iloc[new][columns] for run, new in zip(runs, take, strict=True)])
    pool.index = pd.RangeIndex(1, len(pool) + 1, name="Tourid")
    solutions = []
    for run, run_keys in zip(runs, keys, strict=True):
        x = np.zeros(len(pool), dtype=np.int64)
        np.add.at(x, [position[k] for k in run_keys], run["Timesused"].to_numpy(np.int64))
        solutions.append(x)
    return pool, solutions


class Scorer:
    """Coverage and match with the truth of a solution on the pool."""

    def __init__(self, p: rr.Problem, pool: pd.DataFrame):
        self.p, self.pool = p, pool
        self.od_ids = p.od.astype({"Odpairid": int})
        self.total = int(p.od["Trips"].sum())
        self.truth = rr.tour_keys(p.truth)
        self.expanded = tt.expand_tours(pool, self.od_ids)
        self.keys = [
            tuple(map(tuple, k))
            for k in zip(
                self.expanded["Origs"],
                self.expanded["Timeperiods"],
                self.expanded["Purposes"],
                strict=True,
            )
        ]
        self.wanted = p.distr_obs.set_index("Distrgroupid")["Percentage"]

    def row(self, label: str, x: np.ndarray) -> dict:
        chosen = x > 0
        used = self.pool[chosen].assign(Timesused=x[chosen])
        trips = int((used["Nolegs"] * used["Timesused"]).sum())
        model = Counter()
        for key, n in zip(
            (k for k, c in zip(self.keys, chosen, strict=True) if c), x[chosen], strict=True
        ):
            model[key] += int(n)
        precision, recall, f1 = rr.match(self.truth, model)
        got = (
            used.groupby("Distrgroupid")["Timesused"].sum().reindex(self.wanted.index, fill_value=0)
        )
        tvd = 0.5 * float((got / got.sum() - self.wanted / self.wanted.sum()).abs().sum())
        return {
            "solution": label,
            "tours": int(x.sum()),
            "covered": trips / self.total,
            "left trips": self.total - trips,
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "tvd distance": tvd,
        }

    def agreement(self, solutions: list[np.ndarray]) -> pd.DataFrame:
        """Tours chosen by every run, by some but not all, and by one, with the share that are
        truth tours."""
        chosen = np.array([x > 0 for x in solutions])
        count = chosen.sum(axis=0)
        in_truth = np.array([k in self.truth for k in self.keys])
        rows = []
        for label, mask in [
            (f"all {len(solutions)} runs", count == len(solutions)),
            ("some but not all", (count > 1) & (count < len(solutions))),
            ("one run only", count == 1),
        ]:
            if mask.any():
                rows.append(
                    {
                        "chosen by": label,
                        "tours": int(mask.sum()),
                        "truth": float(in_truth[mask].mean()),
                    }
                )
        return pd.DataFrame(rows)


def main(folders: list[Path], run: Path, args: argparse.Namespace) -> None:
    p = rr.load(run, 0.0, True)
    bounds = rr.window(p)
    quota = sf.quotas(p)
    runs = [read_run(f) for f in folders]
    pool, solutions = union(runs)
    log.info(
        "pool: %s distinct tours of %s runs (%s)",
        f"{len(pool):,}",
        len(runs),
        ", ".join(f"{len(r):,}" for r in runs),
    )
    score = Scorer(p, pool)
    rows = [score.row(f.name, x) for f, x in zip(folders, solutions, strict=True)]
    print(score.agreement(solutions).round(4).to_string(index=False))

    model = opt.build_model(pool, p.od, p.ntrs)
    model = rr.with_distribution_rows(model, pool, bounds)
    caps = {int(n): float(q) for n, q in quota.items()}
    model = sf.with_quotas(model, pool["Nolegs"].to_numpy(), caps)

    best = int(np.argmax([r["covered"] for r in rows]))
    for variant in args.variants.split(","):
        start = solutions[best] if variant == "warm" else None
        soft = args.distribution == "soft"
        solve = lambda m, start=start: sf.solve_warm(  # noqa: E731
            m, start, args.time_limit, p.solver_options
        )
        timesused = solve(rr.soften(model, args.penalty) if soft else model)
        if timesused is None and args.distribution == "hard":
            log.info("%s: no solution with hard windows, solving with soft ones", variant)
            timesused = solve(rr.soften(model, args.penalty))
        if timesused is None:
            log.info("%s: no solution", variant)
            continue
        rows.append(score.row(f"union, {variant}", timesused.to_numpy()))
        print(pd.DataFrame(rows).round(4).to_string(index=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("folders", nargs="+", type=Path, help="--save folders of staged runs")
    parser.add_argument("--run", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--time-limit", type=float, default=600.0)
    parser.add_argument("--distribution", choices=["hard", "soft"], default="hard")
    parser.add_argument("--penalty", type=float, default=1.0)
    parser.add_argument("--variants", default="cold,warm", help="cold, warm or both (comma list)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("od2trs.optimise.highs").setLevel(logging.WARNING)
    main(args.folders, args.run, args)
