# Layered-graph tour identification (prototypes)

Candidate tours of one home zone and one activity chain, found on a layered graph instead of by
enumeration: forward and backward BFS trim the graph to the edges on a complete tour, counting
and a Markov chain (probability of getting home) work on the trimmed graph, and sampling picks
tours with the right probabilities.

`FINDINGS.md` summarises what the prototypes showed and how the pipeline is meant to be used.

Start with `../layered_walkthrough.ipynb`, which follows the process on a toy OD, step by step,
including how the CSR matrices work. `../layered_tour_graph.ipynb` is the exercise version
(graph construction given, the algorithms are stubs).

| file | |
|---|---|
| `layered_sparse.py` | The implementation: one scipy CSR matrix per leg and time period. Use this one. |
| `chains_berlin.py` | Tours per activity chain on the Berlin validation OD, and the recall of the truth tours. |
| `recall_vs_m.py` | How many candidates per home zone and chain (Markov sampling, uniform sampling, top-m) it takes to cover the truth tours. |
| `identify.py` | **The pipeline**: several `staged_rounds.py` runs (seeds, long and short first), then `consensus_resolve.py` on them. Start here for a run. |
| `remnant_rounds.py` | Markov-sampled candidates (a budget per activity chain from the chain shares), the model of `od2trs.optimise` without distribution constraints by default, then again on the trips left over. Also the loader (`load`) and the model pieces the other scripts import. `--export DIR` writes the model as LP/MPS, `--solution FILE` reads a solver's answer. |
| `staged_rounds.py` | Solves by number of legs, with look-ahead (the model holds the shorter sizes too, only the current size is kept), a quota of tours per size from the observed distribution. `--incremental` builds the pool once and warm starts each stage. |
| `merge_solutions.py` | The union of the tours of several staged runs in one model; reports how many tours the runs agree on. |
| `consensus_resolve.py` | Fixes the tours all runs chose and solves again for the trips left, on the rest of the union plus a new pool, with soft rows on the calibration distributions (`--seq-penalty`, `--chain-penalty`, `--distance-penalty`, `--chain-distance-penalty`). |
| `calibration.py` | The scorecard: how far the tours are from each calibration distribution (distance per number of legs, chains, time-period sequences, distance per chain), no truth needed, with the truth as a validation column. `python calibration.py RUN TOURS.parquet`. Also the soft-row builder `consensus_resolve.py` uses. |
| `markov_proxy.py` | The check that a capacity-blind Markov population is no better than a uniform one as a target for the distributions (see `FINDINGS.md`). |
| `neos.py` | Submit a model file to the NEOS Server (dry run by default), wait for it and fetch the results. Credentials from `.env` (ignored by git). |
| `tours_to_qgis.py`, `build_qgis_project.py` | Export the tours of a run to a GeoPackage and a QGIS project (the second needs PyQGIS from the system Python). |
| `reference/tours_numpy_tp.py` | The same with dense `N x N x K` arrays (readable, slow on real data). |
| `reference/tours_numpy.py` | Dense, without time periods. |
| `reference/tours_graph.py` | Plain Python graph: adjacency lists and BFS. |
| `reference/tours_rs/` | Rust version (CSR per leg, no dependencies): `cargo run --release -- ../toy_od.csv A Home,Work,Other,Work,Home`. |
| `reference/toy_od.csv`, `toy_od_tp.csv` | The toy OD, without and with time periods. |

The reference versions run from their folder, e.g.
`uv run --no-project --with numpy python tours_numpy_tp.py toy_od_tp.csv A Home,Work,Other,Work,Home`.
