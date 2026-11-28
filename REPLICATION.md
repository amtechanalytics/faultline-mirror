# Replication package

This repository accompanies the manuscript "FAULTLINE: a change-typed expert system for predicting the functional and protection impact of provider schema changes across layered data warehouses". It is anonymised for double-anonymised review.

## What is here
- `paper/`, `rh/`, `config/`, `tests/`, `pilot/`, `tools/`: the harness that builds the warehouses, generates the change events, runs the execution oracle, FAULTLINE, the fixed policies and the language-model arms, and writes the run records. `README.md` describes the study design.
- `runs/full/`: the per-event run records of the full run, with the frozen-clock oracle (§4.3 of the paper):
  - `events.jsonl`: the 664 change events;
  - `oracle.jsonl`: oracle labels per element (functional; protection under P0, P1, P2);
  - `static.jsonl`: predictions of FAULTLINE, its two ablations, column lineage, name match and table closure;
  - `impact.jsonl`: language-model impact replies (parsed and raw), with token usage and cost;
  - `maintain.jsonl` and `verify.jsonl`: language-model repairs and their verification builds;
  - `diag_port_gate.json`, `diag_oracle_done.json`, `aggregate.json`: port gate and run diagnostics.
- `runs/shared/`: the TLC parquet-footer census failures, the DAComp port-gate records per pipeline (Table A1), and `wh/<warehouse>/base.json` with the planner lineage of each warehouse (used for the construct strata; base snapshots are not included).
- `results/`: every table of the paper, computed from `runs/` only.
- `results_original_clock/`: the result tables of the same run under the original, clock-dependent oracle (Table B1).

## Tables and files
| Paper | File |
|---|---|
| Table 3 (events) | `runs/full/events.jsonl` |
| Table 4 (functional impact) | `results/t1_functional.csv`, contrasts in `results/t2_contrasts.csv` |
| Table 5 (per held-out warehouse) | `results/t8_splits.csv`; warehouse-level sign test and cluster bootstrap in `results/t13_warehouse.csv` |
| Impacted-only F1 (§5.1) | `results/t11_impacted_only.csv` |
| Table 6 (outcome classes) | `results/t12_outcome_classes.csv`, confusion matrices in `results/t12b_confusion.csv` |
| Construct strata, ablations (§5.2) | `results/t9_strata.csv`, `results/t1_functional.csv` |
| Core-rules projection (§5.2) | `results/t15_core_rules.csv` (`paper/core_rules.py`) |
| Table 7 (gate regret) | `results/t6_gate_regret.csv` |
| Tables 8–9 (exposure), H3 | `results/t3_exposure.csv`, `results/t3b_h3.csv` |
| P1 exposure prediction (§5.4) | `results/t4_protection_pred.csv` |
| Table 10 (repairs), H6 | `results/t5_maintainer.csv`, `results/t5b_mcnemar.csv` |
| A/A replicate, reply format (§5.6) | `results/t7_aa.csv`, `results/t10_reply_format.csv` |
| No-op check (§4.3) | `results/t14_noop_check.csv` |
| Audit items (§4.3, §5.5) | `results/audit_sheet.csv` (items and automatic labels; rater columns blank) |
| Table A1 | `runs/full/diag_port_gate.json`, `runs/shared/port/` |
| Table B1 | `results_original_clock/` against `results/` |

## Reproducing the tables
Python 3.11 or later; install the pinned packages first: `pip install -r requirements.txt`.
```
python3 -c "from paper import analysis; analysis.analyze()"     # tables t1-t14 from runs/full -> results/
python3 -m paper.core_rules runs/full results/t15_core_rules.csv  # core-rules projection (t15)
```
Both read only the run records and reproduce the files in `results/` byte for byte (bootstrap seed 20261109, 10,000 resamples).

Re-running the experiment itself needs PostgreSQL 16, the public source data (NYC TLC trip records, CMS Medicare Physician & Other Practitioners by Provider and Service, jaffle-shop-classic, DAComp-DE) and API keys for the four language models; see `README.md` and `config/`.

## Data sources and licences
- NYC TLC trip records: public NYC open data; not re-hosted here (the harness downloads pinned files).
- CMS Medicare Physician & Other Practitioners by Provider and Service: US government data; not re-hosted here.
- jaffle-shop-classic (dbt Labs): Apache-2.0, pinned commit.
- DAComp-DE (Lei et al., ICLR 2026): MIT.
The run records contain element identifiers, labels, model replies and patched SQL; they contain no source-data rows.
