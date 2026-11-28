# Generation certificate — failure-mode register

Every row is one way the run can fail and how it is guaranteed not to. Levels:
**G-SANDBOX** = executed in the generation sandbox (evidence: test or command) ·
**G-STATIC** = checked by inspection/static analysis only ·
**PREP** = checked online by the Mac prep report before launch ·
**PILOT** = cannot be proven before the instance; a pilot test with the same id runs in the pilot rung ·
**CANARY** = only observable at volume; enforced by the canary gate and re-projection.
Paper-specific rows are appended below the base rows with ids continuing each group.

| ID | Group | Failure mode | Guarantee | Evidence / test |
|---|---|---|---|---|
| D01 | dataset | pinned record resolves to the expected title and file | G-SANDBOX | metadata fetched at approach time; title/file/size written to config/data_pins.json |
| D02 | dataset | download fails, is partial, empty, wrong size or wrong sha256 | PILOT | pilot/test_D02_download.py over runs/datacheck.json; resumable download + hash cache in rh/datapins.py |
| D03 | dataset | wrong rows, columns, encoding or duplicate keys | PILOT | pilot/test_D03_shape.py; unit tests tests/test_datapins.py cover each failure class |
| D04 | dataset | each failure class actually stops the run | G-SANDBOX | tests/test_datapins.py::test_failures (sha, size, columns, rows, encoding, missing file), dup keys, zip member |
| D05 | dataset | git pin: wrong commit, missing required path, file-count mismatch, cache not reused on resume | G-SANDBOX | tests/test_v102_pins.py (local bare repo: right/wrong commit, missing path, count mismatch, resume); real clone checked by pilot/test_D02_download.py |
| D06 | dataset | binary pin: size, sha256, host checksum mismatch; content changed after first lock; unpack fails | G-SANDBOX | tests/test_v102_pins.py (size, sha, checksum_url, lock-then-mismatch, tar.gz unpack); real download checked by pilot/test_D02_download.py |
| D08 | dataset | zip archive uses a compression Python cannot read (Deflate64); git pin reports no size | G-SANDBOX | datapins falls back to system unzip (installed on the instance), git pins report checkout size; tests/test_v104_repair_coverage.py |
| A01 | api | key missing or invalid for a provider | PILOT | pilot/test_A01_auth.py; PREP A04 checks the same keys from the Mac |
| A02 | api | model id mistyped or not offered | PILOT | pilot/test_A02_model_ids.py; PREP A04 |
| A03 | api | real reply does not parse under the stage schema for some (arm, model) | PILOT | pilot/test_A03_schema.py over runs/pilot/<stage>.jsonl |
| A04 | api | empty or truncated output silently accepted | G-SANDBOX | tests/test_vendors.py::test_parse_openai_cached_split_and_empty, test_parse_anthropic_usage_and_truncation; rh/cells.py rejects truncated; an empty, non-truncated reply is asked again up to 2 times, each attempt paid (tests/test_v102_parallel.py::test_empty_reply_is_asked_again_and_paid) |
| A05 | api | parse failures pile up unnoticed | G-SANDBOX | rh/cells.py ParseMonitor (rolling floor) + gate parse rate; tests/test_ladder.py |
| A06 | api | batch submit/poll/results/cancel misbehaves at the vendor; a batch cancelled by kill.sh loses or double-pays requests on resume | CANARY | fake batch path in tests/test_ladder.py::test_full_ladder; cancelled-batch resume (finished items kept once, unprocessed ones resubmitted) in tests/test_v102_parallel.py::test_kill_cancels_batch_then_resume_resubmits_only_unprocessed; real batches first run in the canary |
| A07 | api | rate limits hit at planned concurrency | PILOT | pilot/test_A07_ratelimit.py (headers present, >= 30% headroom); token bucket per model in rh/vendors.py |
| A08 | api | prompt cache not used | PILOT | pilot/test_A08_cache.py for stages with cache: true; exempt below 1024 prefix tokens (prep L13); the first call per (model, prefix) runs alone so the cache is warm before the rest; Groq/xAI caching is best effort, so a miss there is a pilot warning, not a failure |
| A09 | api | transient 429/5xx not retried, or 4xx retried forever | G-SANDBOX | tests/test_vendors.py::test_retry_on_429_then_success, test_400_is_not_retried |
| A10 | api | vendor request/response shapes wrong (cache_control, token param, no sampling) | G-SANDBOX | tests/test_vendors.py request/parse tests with real-shape fixtures |
| C01 | config | invalid or placeholder configuration | G-SANDBOX | rh/config.py validate; tests/test_ledger_config.py; prep L05 |
| C02 | config | sampling parameters sent | G-SANDBOX | tests/test_ledger_config.py::test_sampling_params_rejected; builders never add them |
| C03 | config | codename inconsistent across folder/README/config | G-STATIC | prep L06 |
| C04 | config | README names a venue/publisher or AI use; attribution in files or commits | G-STATIC | prep L07, L08, L09; commit-msg hook strips trailers |
| C05 | config | projected spend above ceiling or pilot ceiling | G-SANDBOX | prep L12 projection; ledger hard check before every call (tests/test_ledger_config.py) |
| C06 | config | high budget tier used without approval | G-SANDBOX | tests/test_ledger_config.py::test_high_tier_needs_approval |
| C07 | config | prompt + output exceeds a model's context | G-STATIC | prep L13 per-call token limits |
| S01 | stages | zero or implausible counts pass silently | G-SANDBOX | rh/gates.py (zero cells, group coverage, min_rows); tests/test_ladder.py |
| S02 | stages | duplicate cells (double ingestion) | G-SANDBOX | tests/test_ladder.py::test_duplicate_cells_fail_the_gate |
| S03 | stages | crash loses work or repeats paid calls on resume | G-SANDBOX | tests/test_ladder.py::test_crash_then_resume_has_no_duplicate_calls |
| S04 | stages | concurrent ledger writes corrupt spend | G-SANDBOX | tests/test_ledger_config.py::test_ceiling_enforced_and_lock_integrity |
| S05 | stages | kill marker not seen | PILOT | pilot/test_S05_killpoll.py (real bucket read); tests/test_ladder.py::test_kill_flag_stops_then_resume |
| S06 | stages | S3 backup not working | PILOT | pilot/test_S06_backup.py |
| S07 | stages | notifications not delivered | PILOT | pilot/test_S07_mail.py (sends a TEST mail) |
| S08 | stages | dead, stalled or looping runner; wall-clock overrun; repair step leaves untested edits running or a request for a human ignored | G-SANDBOX | tests/test_monitor_gates_misc.py (restart, executor, dead, budget, done, stall, kill, wall, uncommitted edits reverted, needs-human ends the run) |
| S09 | stages | budget stop turned into a repairable failure (executor spends more) | G-SANDBOX | tests/test_ladder.py::test_budget_ceiling_stops_run (exit 10, terminal) |
| S12 | stages | pilot does not exercise every combination of the full run (model, arm, lane, declared dims; local-stage units), so a failure is first met in the canary or the full run | PREP | prep L15 (rh.coverage on the fixture pins) and the pilot rung's coverage check before any spend; selection groups by the whole dimension tuple; tests/test_v104_repair_coverage.py |
| S13 | stages | repair loop stops after a fixed count although each failure is new; or loops on the same failure (repair step guessing) | G-SANDBOX | rh/repair.py signature policy: new failure always repaired, same failure once more then stop, oscillation counted, caps per run; tests/test_monitor_gates_misc.py |
| S14 | stages | a reply with no content counted as a parse failure (hides a model behaviour, trips the parse floor) | G-SANDBOX | status empty_reply, excluded from the parse rate, empty_reply_ceiling gate; tests/test_v104_repair_coverage.py |
| S15 | stages | heartbeat flush race between worker threads (temp file shared, FileNotFoundError ends the stage) | G-SANDBOX | write_json temp name per thread + flush lock; tests/test_v104_repair_coverage.py::test_heartbeat_many_threads |
| I01 | infra | Mac caller is admin or wrong profile | PREP | prep A01 (role research-<codename>-runner) |
| I02 | infra | IAM permissions insufficient | PREP | prep A02 simulate-principal-policy over config/iam-required.json |
| I03 | infra | secret keys missing or expiring before the run ends | PREP | prep A03 |
| I04 | infra | wrong Python / no venv | PREP | prep L01 |
| I05 | infra | executor subscription token missing/expired or command broken on the instance | PILOT | pilot/test_I05_executor.py (one-turn request through the real wrapper) |
| I06 | infra | instance not using its own role | PILOT | pilot/test_I06_instance_role.py |
| I07 | infra | GitHub push or S3/SNS access missing | PREP | prep A05, A06, A07 |
| I08 | infra | results lost at the end | G-SANDBOX | rh/backup.py final tarball sha256 round-trip; tests/test_ladder.py::test_full_ladder |
| I09 | infra | the repair step's SELFCHECK cannot pass on the instance (clone differs from the Mac, live environment leaks) | PILOT | pilot/test_I09_selfcheck.py runs tools/selfcheck.sh from the clone in the pilot rung |
| I10 | infra | repair loop (watchdog -> repair step -> self-check -> commit -> push -> restart) never exercised for real; a repair commit lost or overwritten on the Mac | G-SANDBOX | tests/test_monitor_gates_misc.py (same crash twice -> repair step at once); tests/test_v103_prep.py::test_repair_drill_fails_pilot_only_when_armed_and_asked; _tools tests/test_new_paper.py (repairs pulled, a zip that undoes them refused); live drill: aws-up.sh <codename> --inject-fault |
| I11 | infra | a check the chat's sandbox could not run (no pytest, no network) is first met on the instance | PREP | the chat lists it in certificate/sandbox_gaps.json; `launch.sh` runs the whole online prep on the Mac, repairs code failures with the repair executor under the signature policy, writes <codename>-certification-report.md, and launches only on PREP PASS (_tools tests/test_launch_certify.py) |
| D07 | dataset | TLC parquet slices unreadable, or a column the models, overlay or census need is missing; slice smaller than planned | PILOT | pilot/test_D07_tlc_parquet.py over runs/shared/files/tlc/catalog.json (20,000 rows per trip provider) |
| D09 | dataset | CMS API slice short, holding another state, or still carrying the AMA CPT text | PILOT | pilot/test_D09_cms_slices.py (5,000 rows per state, scope tokens per state, HCPCS_Desc dropped) |
| D10 | dataset | held-out projects not found in the archives, or excluded without a recorded reason (port gate) | PILOT | pilot/test_D10_port_gate.py over runs/shared/port_gate.json; fallback below 3 DAComp-DE projects is pre-registered |
| D13 | dataset | DAComp-DE task layout (evolution-task pipelines, plain DuckDB SQL) not loaded, or ported models silently dropped | G-SANDBOX | paper/dacomp.py + paper/pgcompat.sql: port measured on a 500-row excerpt of all 50 evolution tasks on live PostgreSQL 16 (29 pipelines, 10 enter); every excluded model and pipeline is recorded with its error in runs/shared/port (fixture: twilio and xero enter, 5 xero models and all of youtube excluded with reasons) |
| D11 | dataset | jaffle-shop-classic pin resolves to another commit or tree | G-SANDBOX | real shallow fetch of fd7bfaca through rh.datapins.verify_all in the sandbox: 5 models under models/**, required seeds present |
| D12 | dataset | fixture files change bytes (line endings) and the dry run reads other data | G-SANDBOX | LF-only fixtures with exact size and sha256 in config/data_pins.fixture.json; `* -text`; prep L10 |
| A11 | api | impact replies name elements outside the given universe, misuse wildcards or omit the gate | PILOT | pilot/test_A11_impact_ids.py (unknown ids <= 20% per model) |
| A12 | api | maintainer replies patch models that do not exist, or a patch cannot be verified | PILOT | pilot/test_A12_patches.py over runs/pilot/verify.jsonl |
| A13 | api | a reply with missing or extra keys, an unknown class or a malformed id is accepted | G-SANDBOX | tests/test_paper_faultline.py::test_schema_impact_invalid, test_schema_maintain_invalid (strict schemas, valid and invalid cases) |
| A14 | api | adaptive thinking exhausts max_tokens and replies are truncated | G-STATIC | max_output_tokens 16,000-20,000 per model (>= 3x the planned average output); truncation rejected by rh/cells.py and checked by pilot A03 |
| A15 | api | a model explains before the JSON object (run 3: claude-sonnet-5-5, 5 of 25 pilot replies), so the parse floor stops a sound run, or prose replies are silently mixed with compliant ones | G-SANDBOX | paper/llm.py _reply_json: the object must be the final content of the reply; prose before it is accepted and flagged prose_prefix, counted per stage, model and arm in results/t10_reply_format.csv; tests/test_paper_faultline.py::test_schema_impact_after_prose, test_schema_maintain_valid |
| C10 | config | natural stratum empty, or census footers throttled by the CDN (run 2: HTTP 403 on a footer range) | PILOT | paced requests, explicit byte ranges, 6 retries with backoff; months still unreadable are recorded in runs/shared/census_failures.json and allowed up to 2% (census gate); pilot/test_C10_natural.py (>= 240 provider-months, failures <= 2%, natural events present, all on tlc) |
| C11 | config | plan.yaml counts out of line with the event design, so the projection is wrong | CANARY | canary re-projects the full run from the real full cell plan (events known after the pilot) and real token counts |
| S20 | stages | PostgreSQL missing or not starting on the instance; column privileges, row-level security or invoker views not enforced | PILOT | pilot/test_S20_postgres.py (live database: allowed rows only, denied column fails, invoker view filtered) |
| S21 | stages | the oracle is not a pure function of the files (labels differ on a second replay) | PILOT | pilot/test_S21_replay_determinism.py (two replays of a pilot event, identical labels) |
| S22 | stages | pilot or canary events are not the first k of one fixed order, or a later stage sees other items | PILOT | pilot/test_S22_probes.py (events, oracle, static and impact use the same probe set) |
| S23 | stages | a plan-only cell (built before the events exist, for coverage and projection) reaches a vendor | G-SANDBOX | tests/test_paper_faultline.py::test_no_coverage_only_cell_was_sent over the fixture ladder |
| S24 | stages | the analysis is not deterministic | G-SANDBOX | tests/test_paper_faultline.py::test_analysis_is_byte_reproducible (pure-Python statistics with fixed seeds) |
| S25 | stages | a machine without PostgreSQL cannot run the dry run | G-SANDBOX | tests/fixtures/pg_replay.json.gz recorded from a live PostgreSQL 16 run of the fixture ladder in the sandbox; tests/test_paper_faultline.py::test_fixture_ladder_passes replays it |
| S26 | stages | an oracle replay or patch verification raises and the event is silently dropped | G-SANDBOX | errors are rows (status error / verify error) and the oracle and verify gates fail above 1% / 2%; fixture ladder |
| S27 | stages | before any change the lineage policy already exposes data, so change-caused labels are measured against a leaky base | PILOT | pilot/test_S27_base_protection.py over the base scans of every warehouse |
| S28 | stages | a step that writes no progress (pilot tests, one slow sync call, the full cell build after a restart) outlasts the stall limit, and the monitor restarts the runner every minute (run 3) | G-SANDBOX | config/gates.yaml stall_minutes 60, above the I09 (30 min) and I05 (5 min) pilot-test timeouts plus one 600 s call; build_impact computes element universes once per (warehouse, provider); tests/test_paper_faultline.py::test_stall_limit_covers_progress_free_steps |
| S29 | stages | the planner inlines a CTE read once under a short alias (`from email_aggregated e`) and prints it as a subquery scan; its columns are positioned in use order, so lineage points at the wrong column and P2 leaves a protected column readable (run 4 pilot S27, dacomp_greenhouse: primary_email traced to user_id) | G-SANDBOX | paper/lineage.py Namer._cte_of_alias traces the alias to its CTE (ambiguous aliases fall back); tests/test_paper_faultline.py::test_inlined_cte_alias_is_traced_to_its_cte; live check on the 6 entered DAComp pipelines: 51 of 2,117 columns corrected, none else changed; pilot S27 |
| S30 | stages | a model reads the current time (current_timestamp, current_date, now(), getdate(), today()); the base snapshot and an event's replay are built at different times, so its output differs with no change and the oracle labels time-dependent elements as changed (run 5: 46 columns in 4 DAComp warehouses; 40 elements on 4 no-op reorders in dacomp_lever) | G-SANDBOX | paper/dacomp.py freeze_clock (applied by dialect() to every model) and paper/oracle.py _patched (maintainer patches) rewrite each reading of the clock outside string literals and comments to public.fl_now() (v9: comments skipped too, after an apostrophe in a comment left int_lever__posting_performance.calculated_at unfrozen in the v8 re-label: 12 elements, 2 of them on no-op reorders), which paper/pgcompat.sql defines as the fixed instant FROZEN_NOW in every build; results/t14_noop_check.csv counts elements labelled changed by no-op reorders on by-name providers (expected 0); tests/test_paper_faultline.py::test_clock_is_frozen_in_both_builds; tests/fixtures/pg_replay.json.gz re-recorded from live PostgreSQL 16 |

## Verdict

Template: every G-SANDBOX row is covered by a passing test in tests/; G-STATIC rows are enforced by the
prep report; PREP rows run online on the Mac before launch; PILOT rows each have a pilot test that runs
in the pilot rung on the instance; A06 (real vendor batches) is first exercised by the canary.
A paper adds its own rows (its datasets, schemas, arms, stage counts) with the same discipline.

faultline: study rows D07, D09-D13, A11-A15, C10-C11 and S20-S30 above. CERTIFICATE PASS (rh.certificate check, 11 Nov 2026).
