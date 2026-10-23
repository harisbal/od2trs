"""Identify tours from an OD: several staged runs, then fix their consensus and solve the rest.

usage: python identify.py RUN_DIR [--seeds 6] [--parallel 2] [--stagger 240] [--per-tour 10]
                                  [--time-limit 900] [--seq-penalty 1] [--dry-run]
                                  [--chain-penalty 1] [--distance-penalty 1]
                                  [--chain-distance-penalty 1]

RUN_DIR is a validation run (see `validation/matsim_berlin`) with the OD, the costs and the survey
inputs: `distr_obs.csv` (tours per number of legs and distance group), `chain_shares.csv` and
`timeperiods_seq_shares.csv`. The truth tours are used for scoring only.

  1. `--seeds` runs of `staged_rounds.py --lookahead --incremental`, alternating the order (long
     tours first, short tours first) and with a seed each for the candidates. At most
     `--parallel` at a time, each started `--stagger` seconds after the one before: the
     candidate pool of a run takes most of the memory while it is built.
  2. `consensus_resolve.py` on them: the tours all the runs chose are fixed and the trips left
     are solved again, with soft rows on the calibration distributions: sequences of time
     periods, activity chains, distance groups per number of legs and per chain (the
     `--*-penalty` options; `calibration.py` scores the result).

`--per-tour` is the candidates per tour of the quota. 10 is the cheap setting (three runs on the 1%
sample: 98.8% of the trips covered, tour F1 0.933); 100 costs ten times the candidates for 99.7% and
0.949 (six runs).

Everything goes to `RUN_DIR/identify/`: `staged-*/` (the tours of each stage),
`consensus/final.parquet` and a log per step. A run that is started again continues: finished
stages are read, not solved. `--dry-run` prints the commands.
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent


def staged_command(run: Path, out: Path, order: str, seed: int, args: argparse.Namespace) -> list:
    return [
        sys.executable, str(HERE / "staged_rounds.py"), str(run),
        "--lookahead", "--incremental", "--order", order, "--seed", str(seed),
        "--per-tour", str(args.per_tour), "--time-limit", str(args.time_limit),
        "--save", str(out),
    ]  # fmt: skip


def main(run: Path, args: argparse.Namespace) -> None:
    root = run / "identify"
    jobs = []
    for seed in range(args.seeds):
        order = "long" if seed % 2 == 0 else "short"
        out = root / f"staged-{order}-s{seed}"
        jobs.append((out, staged_command(run, out, order, seed, args)))
    consensus = [
        sys.executable, str(HERE / "consensus_resolve.py"), *(str(o) for o, _ in jobs),
        "--run", str(run), "--save", str(root / "consensus"),
        "--per-tour", str(args.fresh_per_tour), "--time-limit", str(args.time_limit),
    ]  # fmt: skip
    has_chain_distance = (run / "inputs/chain_distance_shares.csv").exists()
    if not has_chain_distance and args.chain_distance_penalty is not None:
        print("no chain_distance_shares.csv in the inputs: no soft rows on the distance per chain")
    for name in ["seq", "chain", "distance", "chain_distance"]:
        penalty = getattr(args, f"{name}_penalty")
        if penalty is not None and (name != "chain_distance" or has_chain_distance):
            consensus += [f"--{name.replace('_', '-')}-penalty", str(penalty)]
    if args.dry_run:
        for _, command in jobs:
            print(" ".join(command))
        print(" ".join(consensus))
        return

    root.mkdir(parents=True, exist_ok=True)
    running: list[tuple[subprocess.Popen, Path]] = []
    for out, command in jobs:
        while len(running) >= args.parallel:
            running = [(p, o) for p, o in running if p.poll() is None]
            time.sleep(5)
        out.mkdir(parents=True, exist_ok=True)
        print(f"start {out.name}", flush=True)
        log = open(out.with_suffix(".log"), "a")  # noqa: SIM115
        running.append((subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT), out))
        time.sleep(args.stagger)
    failed = []
    for process, out in running:
        if process.wait() != 0:
            failed.append(out.name)
    if failed:
        raise SystemExit(f"runs failed: {failed}; see the logs in {root}")

    (root / "consensus").mkdir(exist_ok=True)
    print("consensus", flush=True)
    with open(root / "consensus.log", "w") as log:
        status = subprocess.call(consensus, stdout=log, stderr=subprocess.STDOUT)
    print((root / "consensus.log").read_text().split("pool:")[-1])
    if status:
        raise SystemExit(f"consensus_resolve failed; see {root / 'consensus.log'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", type=Path)
    parser.add_argument("--seeds", type=int, default=6)
    parser.add_argument("--parallel", type=int, default=2)
    parser.add_argument("--stagger", type=float, default=240.0, help="seconds between run starts")
    parser.add_argument(
        "--per-tour", type=float, default=10.0, help="candidates per tour of the quota, staged runs"
    )
    parser.add_argument(
        "--fresh-per-tour", type=float, default=10.0, help="candidates per tour left, consensus"
    )
    parser.add_argument("--time-limit", type=float, default=900.0, help="seconds per stage")
    for name in ["seq", "chain", "distance", "chain-distance"]:
        parser.add_argument(
            f"--{name}-penalty",
            type=float,
            default=1.0,
            help=f"soft rows on the {name} distribution (consensus_resolve)",
        )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    main(args.run, args)
