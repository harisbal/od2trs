# What the layered-graph prototypes showed

Berlin validation, H3 resolution 8, vehicle tours only (`validation/matsim_berlin`).
Every pipeline result below (staged runs, consensus, sequence rows, the 1% and 10% runs) is H3
resolution 8 (about 1,500 cells over Berlin). Resolution 7 appears only in the uncalibrated r7 run
(`berlin-1pct-h3r7-veh-intra-l6`: intrazonal legs kept, up to 6 legs, no distance rows) used to
compare solvers; the pipeline has not been run at r7. The OD is the
sum of the legs of the truth tours; the truth is used for scoring only. Scores are tour
precision / recall / F1 on a tour's origin zones, time periods and purposes (strict: one wrong
zone is a miss), and the share of OD trips covered by the chosen tours.

## The process

```
OD  ──►  layered graph per home zone and activity chain      (layered_sparse.py)
         forward/backward BFS trim it to edges on a complete tour;
         a Markov chain (probability of getting home) samples tours
     ──►  staged_rounds.py: by number of legs, with look-ahead   (several seeds)
         candidates ≈ 10 per expected tour, the MIP of od2trs.optimise
         maximises the trips covered, with distance windows and a quota per size
     ──►  consensus_resolve.py: fix the tours every run chose,
         solve the trips left with soft rows on the time-period sequences
```

`identify.py` runs the lot. It needs, besides the OD and the zone costs, three **survey inputs**:

| input | file in `inputs/` | role |
|---|---|---|
| tours per number of legs and distance group | `distr_obs.csv` | quota per size, distance windows |
| share of the tours per activity chain | `chain_shares.csv` | which chains to build, with what budget |
| share of the tours per sequence of time periods | `timeperiods_seq_shares.csv` | soft target of the last step |

All three come from the same survey (here a sample of the persons, `distr_obs.mode = sample`).
A chain missing from the survey cannot be built; a 19k-person survey of Berlin misses none
of the 33 chains and 0.1% of the time-period-sequence mass.

## Results (1% sample, 26,480 tours, 60,794 trips; first table: inputs taken from the truth)

| method | covered | F1 |
|---|---|---|
| old enumeration + MIP (406k candidates, 1800 s) | 98.4% | 0.937 |
| layered pool, remnant rounds | 99.1% | 0.933 |
| staged, look-ahead, one run | 98.7–99.15% | 0.924–0.935 |
| merge of six staged runs | 99.67% | 0.938 |
| consensus fixed, rest solved again | 99.71% | 0.9384 |
| + soft rows on the time-period sequences | **99.72%** | **0.9456** |

Same pipeline with **survey inputs only** (`berlin-1pct-h3r8-veh-dist-survey`: distance
distribution, chains and sequences from a sample of 18.7k persons, as 5% of the persons would be
at 10%):

| setting | covered | precision | recall | F1 |
|---|---|---|---|---|
| six staged runs, 100 candidates per tour | 98.8–99.2% | 0.932–0.939 | 0.924–0.934 | 0.928–0.936 |
| + consensus, re-solve, sequence rows | **99.70%** | **0.950** | **0.948** | **0.9487** |
| single runs, 10 candidates per tour | 96.6–96.7% | 0.906–0.910 | 0.880–0.884 | 0.893–0.897 |
| three runs of those + consensus, sequence rows | **98.81%** | **0.938** | **0.928** | **0.9331** |

## Respecting the calibration distributions

For a real application the truth does not exist, so the measure that carries over is how closely
the tours reproduce the calibration distributions of the survey (`calibration.py`, deviation from
the target as total variation distance). Exact tours matter little for it. The consensus step takes
soft rows on four distributions, a tour outside the window costing one leg of coverage
(`consensus_resolve.py --seq-penalty --chain-penalty --distance-penalty --chain-distance-penalty 1`;
the distance rows replace the hard windows, and their window is relative to the group).
1% survey run, six staged runs at 100 candidates per tour, deviation from the target:

| distribution | sequence rows only | all four soft |
|---|---|---|
| distance group per number of legs | 0.0095 | **0.0048** |
| distance within 2 / 3 / 4 legs | 0.0064 / 0.0108 / 0.0486 | **0.0033 / 0.0071 / 0.0175** |
| activity chain | 0.0108 | **0.0046** |
| time-period sequence | 0.0159 | 0.0159 |
| chain x distance group (121 groups) | 0.0227 | **0.0129** |
| distance within chain (mean) | 0.0181 | **0.0109** |
| trips covered | 99.70% | 99.52% |
| tour F1 (validation) | 0.9487 | 0.9470 |

The deviation roughly halves for a coverage cost of 0.2 points. Keeping the hard distance windows
instead of soft ones gives the same (0.0052, coverage 99.50%). The targets come from a survey, so
they carry sampling noise: forcing them moves the output a little away from the truth in some
cases and towards it in others (chain: 0.0092 -> 0.0033 from the truth; time-period sequence
unchanged). The time-period sequence did not move with a ±10% window; a tighter window or a
higher penalty is the next thing to try.

## What we learned

**Candidates.** Simple-path enumeration cannot revisit a node (W>O>W inside one period) and
explodes at 5 legs. The layered graph holds every truth tour (26,480 of 26,480). Markov sampling
that draws until it has *m distinct* tours per home and chain is as good as taking the top m by
probability (m=100: 99.2% of the truth tours in the pool, 4-leg 89%), and needs no enumeration;
uniform sampling is clearly worse on 4-leg tours (80%). Ten candidates per home and chain (113k
tours) is too few: the model is infeasible. In the staged runs a chain gets ten candidates per tour
it is expected to have (`--per-tour 10`).

**The solver is the limit, not the pool.** HiGHS with the default simplex never finishes the root
LP on these models; `mip_lp_solver = "ipm"` is needed (41.7% → 96% covered). The LP bound is
99.2% and does not move with looser distribution rows: the gap is primal. More time does not help
(3 h = 30 min). CPLEX on NEOS covers 94.3% of an *uncalibrated* r7 model in an hour where HiGHS
gets 66–71% in 10 min–2 h; HiGHS is workable only when the model is small (the staged stages).

**Few distribution groups.** Fewer groups (16, distance × number of legs) beat 667 groups
(98.4% vs 96.0%): the finer the windows, the harder the primal problem. Dimensions that are not
constrained still come out close (time-period sequence 0.02).

**A stage must see what the shorter tours need.** Longest-first without look-ahead leaves 82%
covered: 4-leg precision 4.5%, because the choice among N-leg tours is nearly arbitrary and uses
the non-home-based trips the shorter tours need. With look-ahead (the model holds all sizes, only
the current one is committed) 98.7–99.15%. Smallest-first is as good as longest-first.

**The Markov sample is not a target.** A capacity-blind Markov population is no closer to the
truth than a uniform one for the distributions per size (TVD 0.20 vs 0.22 at 3 legs), and uses
trips beyond the cell's capacity in 52% of the draws. The information is in the exact cover of
the OD, which only the MIP enforces. Use the Markov chain to sample candidates, not as a prior.

**Runs differ, their agreement is informative.** The pool seed matters more than the order. The
22,500 tours all six runs chose are 98.4% truth tours; those chosen by one run only are 18%. Fixing
the consensus and solving the ~10k trips left on a new pool gives a smaller, easier problem.

**What is left is ambiguity, and a target resolves it.** Many tours cover the same trips; nothing
in "maximise trips covered" prefers the right one. Soft rows on the time-period sequences
(window ±10% + 2, penalty = one leg) halved that marginal's distance to the truth (0.019 → 0.009)
and raised F1 by 0.007, with no loss of coverage. Without any such target (r7, no distance rows)
the marginal sits at 0.14 whatever the solver. Only 2-leg tours are recovered well then (precision
0.76), as they are all in the pool.

**Intrazonal legs and 5+ legs.** `keep_intrazonal` works in the layered graph (self-loops); the
old search never builds them. 5-leg tours exist in the r7 run (631 tours) but are 0.5% in the
pool at 10 candidates per tour: judge long tours by link match, not exact match.

## Applicability

- The truth enters only through the three survey inputs; scoring aside, nothing else. With the
  inputs taken from a survey instead of the truth the result is as good (F1 0.9487 vs 0.9456).
- The cheap setting (10 candidates per tour) loses about 0.015 F1 and 1 point of coverage and uses
  a tenth of the candidates: the consensus and sequence steps recover most of what the small pool
  loses (single runs 0.89–0.90).
- Needed from real data: a tour survey (chains, time-period sequences, distance by number of
  legs), the OD by purpose/direction/period and zone costs.
- Not tested: noisy surveys beyond `distr_obs.mode = noise`, tours longer than 4 legs in a run,
  walk/bike tours (the OD here is vehicle only), other cities.

## The 10% sample (`berlin-10pct-h3r8-veh-survey`, prepared, not yet run)

`validation/matsim_berlin/experiment_10pct.toml`: the same settings as the 1% runs, survey of 5%
of the persons (about 19k, as the 1% control). 272,801 tours and 624,615 trips (10.3 times the
1%), 499,882 OD cells (8.5 times; 85% of them have one trip), 1,428 zones, 30 chains, 187
time-period sequences, quotas 14,352 / 48,916 / 209,534 tours of 4 / 3 / 2 legs.

Scale probe of the candidate pool (10 candidates per tour, one process, while another job used
the machine):

| | 1% | 10% |
|---|---|---|
| candidates | 70,826 | 909,788 (273k / 487k / 150k of 2 / 3 / 4 legs) |
| time to build the pool | 155 s | 522 s |
| truth tours in the pool | 95.2% | **80.1%** |
| of them 2 / 3 / 4 legs | 100 / 92 / 39% | 100 / **19 / 1.6%** |
| model (rows x columns, nonzeros) | 58k x 71k, 210k | 481k x 910k, 2.6 M |

Memory of the pool phase: about 3.5 GB over the baseline for one run (15 GB machine).

**Reading.** At the same density the pool holds much less of the truth at 10%: a denser OD has
many more paths per home zone and chain, so ten candidates per tour reach a much smaller share of
the exact tours. Exact tour recall of the long tours will therefore be low (an upper bound of 0.80
for the recall), while the trips covered and the marginals may still be good, since many different
tours cover the same trips. Expect the tour F1 to be lower than at 1% and judge the 10% run on the
coverage, the marginals and the link match (consecutive legs), not on the exact tours.

**Plan.**
1. Pilot: one staged run, `python staged_rounds.py RUN --lookahead --incremental --per-tour 10
   --time-limit 3600 --save RUN/identify/staged-long-s0`. The first (joint) stage has the whole
   model above; the 1% runs spent their time limit there. Look at the coverage and at how far the
   solver gets in an hour.
2. If the pilot covers 95% or more: `python identify.py RUN --seeds 3 --parallel 2 --time-limit 3600`.
3. Quality knobs, in the order to try them: more candidates per tour (30; the pool and the model
   grow linearly, 2.7 M columns), the stratified pool (candidates per chain and sequence of time
   periods, `stratified.py`, in progress), more seeds for the consensus.

## Operations

- Python: `.venv/bin/python`. Long runs under `systemd-inhibit --what=sleep:idle`.
- Memory: the pool phase uses 8 workers; start runs about 4 minutes apart (`identify.py --stagger`).
  Five concurrent runs hit the limit on 15 GB.
- HiGHS needs `mip_lp_solver = "ipm"`; the first (joint) stage stalls at its time limit, later
  ones solve to optimality in seconds.
- `pkill -f` kills the shell that contains the pattern; use `pgrep -f "[p]attern" | xargs kill`.
