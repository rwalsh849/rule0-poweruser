# Changelog

## 0.5.1 (2027-01-02)

Drop-in patch release hardening the ETH Zurich AGENTbench warm Docker grader against empty repo baselines and orphaned child processes on timeout (`#78`, PR #79, `Refs rwalsh849/rule0#395`).

### Fixed
- **Empty-Baseline Repo Suite Skipping & Inside-Container Timeout Enforcement (`benchmarks/agentbench_pilot.py`, `tests/test_agentbench_pilot.py` — `#78`, PR #79):**
  - `_grade_single_patch_in_container()` now skips executing `repo_test_commands` automatically when `repo_test_after_pr_patch` is empty (`{}`), recording `"repo_test_skipped_empty_baseline": True` (with opt-in `force_empty_repo_baseline: bool = False`).
  - Added `wrap_container_timeout(cmd, timeout_s)` wrapping container `setup_script`, `repo_test_commands`, and `test_commands` with inside-container `timeout -k 10 <limit> bash -lc <quoted_cmd>` (falling back cleanly if `timeout` is absent) plus `+20s` host grace, treating exit codes `124`/`137` as fail-closed `timeout_exceeded` so timed-out runs never leave orphaned `pytest` processes inside warm multi-arm containers.

### Upgrade Notes
- **Drop-in patch release (`0.5.0` → `0.5.1`):** Zero breaking CLI, config, or workflow changes for existing `poweruser` repositories.
- **Recommended companion trio:** `pip install -U "rule0==2.10.0" "rule0-sdid==0.20.0" "rule0-poweruser==0.5.1"`.

## 0.5.0 (2027-01-02)

Minor feature & hardening release adding the **ETH Zurich AGENTbench × `rule0` pilot ablation harness** with warm Docker container evaluation, `HumanPlanner` injection, and pre-release cold-audit hardening (`Refs rwalsh849/rule0#395`, PR #72, PR #73, PR #74).

### Added & Hardened
- **ETH Zurich AGENTbench × `rule0` Pilot Ablation Harness (`benchmarks/agentbench_pilot.py`, `benchmarks/README.md`, `tests/test_agentbench_pilot.py` — PR #72, PR #73, PR #74):**
  - Added 3-arm (`NONE`, `HUMAN`, `RULE0_L1`) pilot ablation harness with HuggingFace dataset loader, zero-config `rule0` sandbox mount, held-out test isolation verifier, `HumanPlanner` guide injection, and warm Docker multi-arm patch grading.
  - Hardened via Pre-Release Tier-2 Zero-Context Cold Audit (PR #74): added direct CLI `sys.path` bootstrap, Git worktree-safe `rev-parse --git-path info/exclude` with zero host `.git/config` mutation, `shlex.quote`-escaped `env_path_prefix` + comment-safe `{ ... } && { ... }` shell grouping, fail-closed repo regression scoring when `test_results.json` is missing/empty, multi-arm warm-container lifetime sizing with deterministic `--name` cleanup, `TimeoutExpired` handling, fail-closed `git reset --hard && git clean -fdx && git checkout -f` ordering, and dotfile-safe `removeprefix("./")` path normalization.

### Upgrade Notes
- **Drop-in minor release (`0.4.0` → `0.5.0`):** Zero breaking CLI, config, or workflow changes for existing `poweruser` repositories.
- **Recommended companion trio:** `pip install -U "rule0==2.10.0" "rule0-sdid==0.20.0" "rule0-poweruser==0.5.0"`.

## 0.4.0 (2027-01-01)

Minor security release adding a canonical fail-closed **Public-Repo PR Author, Same-Repo Head, and Head-SHA Guard** across rolling train and queue PR operations, aligned with `rule0 v2.9.0` (`#69`, PR #70).

### Added & Hardened
- **Canonical Fail-Closed PR Trust & TOCTOU Guard (`poweruser/pr_guard.py`, `poweruser/config.py`, `spec/schemas/poweruser_config.schema.json` — `#69`, PR #70):**
  - Added `rule0.enforce_public_pr_author_guard` (`bool`, default `true`) and `rule0.trusted_pr_authors` (`tuple[str, ...]`, default `()`) with strict GitHub login validation.
  - Added canonical fail-closed validation verifying `author.login`, `isCrossRepository == False`, `headRepositoryOwner.login == repo owner` (and REST `head.repo.full_name`), and 40-hex `headRefOid` on `PUBLIC` repositories.
  - Added single-PR human opt-in `--allow-external-pr <N>` (never waiving corrupt metadata or SHA checks) and structured JSON `pr_trust_audit` logs on reject/skip/override.
- **Train & Queue Enforcement with Head-SHA Pinning (`poweruser/train.py`, `poweruser/_queue_lifecycle.py`, `poweruser/_queue_watch.py`, `poweruser/queue.py`, `tests/test_train.py`, `tests/test_queue.py`, `tests/test_queue_watch.py` — `#69`, PR #70):**
  - Enforced PR trust verification across `poweruser train`, `queue watch` (`_fetch_open_prs_for_train`), `retarget-pr`, `promote`, `label-pr`, and `sync-pr-issues`.
  - Pinned `FETCH_HEAD` and `refs/heads/pr-<N>` against verified `headRefOid`, merged exact pinned commit SHAs to avoid tag shadowing, and pinned `gh pr merge` with `--match-head-commit <sha>` to close TOCTOU race windows.

### Upgrade Notes
- **New default-ON security behavior (`0.3.1` → `0.4.0`):** On `PUBLIC` GitHub repositories, `poweruser train` and queue PR commands now require PRs to be authored by the repository owner (`OWNER`) or accounts listed in `rule0.trusted_pr_authors`, originate from a same-repo head branch (`isCrossRepository == False`), and match their verified 40-hex `headRefOid`. Pass `--allow-external-pr <N>` to explicitly process a single human-reviewed external PR, or set `"rule0": {"enforce_public_pr_author_guard": false}` in `.agents/rule0.json` to opt out. Private/internal repositories are unaffected.
- **Recommended companion trio:** `pip install -U "rule0==2.9.0" "rule0-sdid==0.19.0" "rule0-poweruser==0.4.0"`.

## 0.3.1 (2027-01-01)

Drop-in patch release fixing `audit_send_back_count` transcript extraction, tightening S3 graduation finding accuracy (`taxonomy v1.2`), and adding Rust safety idiom coverage plus `--lang`, `--since`, and `--exclude-category` filters to `poweruser graduation-audit` (PR #67).

### Fixed
- **`audit_send_back_count` Extraction Offset & False Positives (`poweruser/_subagent_faults.py`, `tests/test_graduation_audit.py` — PR #67):**
  - Replaced `"sender=" in content[:200]` with `_SYSTEM_MSG_SENDER_RE` over the first 400 characters so the 201-character Antigravity `SYSTEM_MESSAGE` preamble no longer hides `sender=`.
  - Skips the first inter-agent `SYSTEM_MESSAGE` (initial task brief) and suppresses `PASS`/`CLEAN`/`GO`/`FIX_NOW: 0` verdicts and coordinator re-verification prompts.
- **S3 Graduation Finding Inflation (`poweruser/graduation_audit.py` — PR #67):**
  - Added `_decode_message_blob()` to unwrap double-JSON-encoded `send_message` payloads and unescape literal `\n` sequences so finding lines are matched individually instead of matching all categories on a single line.
  - Added `_is_clean_report_blob()` and tightened `_ZERO_FINDING_LINE_RE` to exclude `CLEAN`/`PASS`/`GO` re-verification reports and zero-blocker summaries.

### Added
- **Rust Safety Idiom Coverage & Report Filters (`poweruser/graduation_audit.py`, `tests/test_graduation_audit.py` — PR #67):**
  - Added `rust_safety_idioms` (`let _ =`, `.ok()`, `unwrap`, `expect`, `panic!`, `unsafe`, narrowing `as` casts, `Mutex` poison, `CARGO_TARGET_DIR`, `build.rs`) with `cargo clippy` + `rule0 guard` Rust `src/bin/` targets, and expanded `broad_except_fail_open` for Rust swallowers.
  - Added idempotent `lang` column (`rust`/`python`/`mixed`/`unknown`) on `session_s3_findings`, `by_lang` per-category breakdown, and CLI flags `--lang`, `--since`, and `--exclude-category`.
  - Bumped `GRADUATION_TAXONOMY_VERSION` to `"1.2"`.

### Upgrade Notes
- **Automatic re-indexing (`0.3.0` → `0.3.1`):** Running `poweruser graduation-audit` will automatically migrate `session_s3_findings` (adding `lang`) and re-index cached transcripts under taxonomy `v1.2`.
- **Recommended companion trio:** `pip install -U "rule0==2.8.0" "rule0-sdid==0.18.0" "rule0-poweruser==0.3.1"`.

## 0.3.0 (2026-12-31)

Minor security release aligning `poweruser queue list`, `next`, and `claim` with `rule0 v2.7.0`'s default-on **Public-Repo Issue Author Trust Guard** (`#64`, PR #65).

### Added
- **Public-Repo Issue Author Trust Guard in Queue Operations (`poweruser/config.py`, `poweruser/_queue_lifecycle.py`, `poweruser/queue.py`, `tests/test_queue.py` — `#64`, PR #65):**
  - Added `rule0.enforce_public_issue_author_guard` (`bool`, default `true`) and `rule0.trusted_issue_authors` (`tuple[str, ...]`, default `()`) to `Rule0RefConfig`.
  - Added pure-stdlib `is_trusted_public_issue_author()`, `is_github_repo_public()`, `filter_public_repo_issues()`, and `check_public_repo_issue_claim_author()`.
  - Updated `list_queue()` (backing `list`, `next`, and `watch`) and `claim_issue()` to exclude untrusted external issues and fail closed (`[PublicIssueAuthorGuard]`) on `PUBLIC` GitHub repositories while leaving `PRIVATE`/`INTERNAL` repos, opt-out configs, and local JSONL trackers unaffected.

### Upgrade Notes
- **New default-ON behavior (`0.2.16` → `0.3.0`):** On `PUBLIC` GitHub repositories, `poweruser queue list`/`next`/`claim` now only consider issues authored by the repository owner (`OWNER`) or accounts listed in `rule0.trusted_issue_authors`. Set `"rule0": {"enforce_public_issue_author_guard": false}` in `.agents/rule0.json` to opt out. Private/internal repositories and local JSONL queues are unaffected.
- **Recommended companion trio:** `pip install -U "rule0==2.7.0" "rule0-sdid==0.17.0" "rule0-poweruser==0.3.0"`.

## 0.2.16 (2026-12-31)

Drop-in patch release adding incremental SQLite S3-to-S1 graduation auditing (`poweruser graduation-audit`) and `audit_send_back_count` tracking for pre-main audit send-backs (`#61`, PR #62).

### Added
- **Incremental S3-to-S1 Graduation Audit (`poweruser/graduation_audit.py`, `poweruser/cli.py`, `poweruser/subagent_stats.py`, `tests/test_graduation_audit.py` — `#61`, PR #62):**
  - Added idempotent SQLite tables `session_s3_graduation_state` and `session_s3_findings` keyed by `(conversation_id, classifier_version, log_mtime_ns, log_size_bytes)` so rolling 30-day audits analyze each completed audit transcript once and skip already-analyzed sessions on subsequent runs.
  - Added `poweruser graduation-audit [--days N] [--json] [--recompute]` CLI reporting recurring S3 audit finding categories, per-repo counts, S3-to-S1 CLI graduation candidates, and audit send-back summaries.
- **Audit Send-Back Count Tracking (`poweruser/_subagent_faults.py`, `poweruser/subagent_stats.py`, `tests/test_graduation_audit.py` — `#61`, PR #62):**
  - Added `audit_send_back_count` extraction and SQLite column migration on `subagent_sessions` to count `NO-GO` / send-back audit verdicts per session alongside `s3_audit_verdict`.

### Upgrade Notes
- **Drop-in patch release (`0.2.15` → `0.2.16`):** Zero breaking CLI, SQLite schema, or config changes. Existing SQLite databases auto-migrate idempotently on first open; run `poweruser subagent-sync --repair-metadata` to backfill `audit_send_back_count` on historical sessions.
- **Recommended companion trio:** `pip install -U "rule0==2.6.0" "rule0-sdid==0.16.0" "rule0-poweruser==0.2.16"`.

## 0.2.15 (2026-12-30)

Drop-in patch release adding the 3-arm Rule 0 enforcement causal ablation harness (`spec_only_polite` vs `spec_only_yelling` vs `rule0_enforced`, `#52`, PR #53), filtered `.venv` & script stripping + `PLANNER_RESPONSE` transcript auditing (PR #55), unstripped post-hoc oracle reconciliation (PR #56), and `holdout_worktree` `.venv` symlinking before blinded post-hoc gates (`#59`, PR #60).

### Added & Fixed
- **3-Arm Rule 0 Enforcement Causal Ablation Harness (`benchmarks/rule0_enforcement_ablation.py`, `benchmarks/eval_effort_harness.py`, `benchmarks/grade_subagent_ablation.py`, `benchmarks/eval_effort_analyze.py`, `tests/test_rule0_enforcement_ablation.py` — `#52`, `#59`, PR #53, PR #55, PR #56, PR #60):**
  - Added symmetric `spec_only_polite`, `spec_only_yelling`, and `rule0_enforced` sandbox preparation across both `single_shot` and `send_back_loop` modes with filtered `.venv` linking, zero-leakage control feedback, and `PLANNER_RESPONSE` transcript leakage auditing.
  - Reconciled single-attempt enforcement gate fields against the blinded unstripped post-hoc oracle and symlinked source repo `.venv` into `holdout_worktree` before post-hoc `guard`/`sdid` checks so `runtime_schema_command` executes cleanly against repo dependencies.

### Upgrade Notes
- **Drop-in patch release (`0.2.14` → `0.2.15`):** Zero breaking CLI, SQLite schema, or config changes.
- **Recommended companion trio:** `pip install -U "rule0==2.5.0" "rule0-sdid==0.16.0" "rule0-poweruser==0.2.15"`.

## 0.2.14 (2026-12-30)

Drop-in patch release preventing silent SQLite telemetry DB path divergence when `RULE0_POWERUSER_SUBAGENT_DB` (or repo config) points outside `~/.local/share/rule0-poweruser/subagent_stats.sqlite` (`#51`, PR #54).

### Added & Fixed
- **Active DB Path Resolver & Stale-Default Divergence Warning (`poweruser/config.py`, `poweruser/cli.py`, `poweruser/subagent_stats.py`, `tests/test_subagent_stats.py` — PR #54, closes #51):**
  - Added `poweruser subagent-db-path [--json]` and `poweruser subagent-report --print-db-path` so scripts, hooks, and scheduled automations dynamically resolve the active SQLite telemetry DB path instead of hardcoding `~/.local/share/rule0-poweruser/subagent_stats.sqlite`.
  - Added `detect_stale_default_subagent_db()` and `warn_if_stale_default_db()` to emit a `stderr` warning and attach `stale_default_db` metadata in `subagent-sync` / `subagent-report` whenever a separate stale file sits at the default path while an external DB is active (ignoring symlinks pointing to the active DB).

### Upgrade Notes
- **Drop-in patch release (`0.2.13` → `0.2.14`):** Zero breaking CLI, SQLite schema, or config changes. Update any scripts or scheduled prompts that hardcode `~/.local/share/rule0-poweruser/subagent_stats.sqlite` to use `DB="$(poweruser subagent-db-path)"`.
- **Recommended companion trio:** `pip install -U "rule0==2.3.14" "rule0-sdid==0.14.4" "rule0-poweruser==0.2.14"`.

## 0.2.13 (2026-12-29)

Drop-in patch release adding PR-authorship provenance (`author` vs. `integrator` vs. `observer`) in `session_pr_faults` (`#46`), `taxonomy_version`/`rule0_version` stamping with `fault-sync --recompute-existing` and stale-taxonomy warnings (`#47`), single-pass `build_scorecard_series()` backfill dispatch (`#48`), and opt-in crash-resilient wave checkpointing (`wave-checkpoint`) plus outer supervisor revival preflight (`revive-check`, `#49`, PR #50).

### Added & Fixed
- **PR Authorship Provenance (`poweruser/_subagent_faults.py`, `tests/test_subagent_faults.py` — PR #50, closes #46):**
  - Tagged PR URLs opened via `gh pr create` / `Creating pull request for` as `role: "author"` vs. `role: "reference"` in `pr_numbers_json` and idempotently migrated `session_pr_faults` with `link_role` (`author` | `integrator` | `observer`), restricting model/effort S4/S5 escape attribution to distinct authored PRs while reporting excluded integrator/observer link counts.
- **Taxonomy Versioning & `--recompute-existing` (`poweruser/_subagent_faults.py`, `tests/test_subagent_faults.py` — PR #50, closes #47):**
  - Added `taxonomy_version` (`"2.0"`) and `rule0_version` columns to `repo_fault_snapshots` (migrating legacy rows as `'1.0'`), added `poweruser fault-sync --recompute-existing`, and surfaced stale-taxonomy warnings in `poweruser subagent-report`.
- **Single-Pass Historical Backfill Dispatch (`poweruser/_subagent_faults.py`, `tests/test_subagent_faults.py` — PR #50, closes #48):**
  - Wired `_invoke_rule0_scorecard_series()` to dispatch `rule0.scorecard.build_scorecard_series()` once per `(repo, window_days)` batch (partitioning prior-day `offline=0` rows under `--recompute-existing` cleanly) with transparent per-offset fallback on older `rule0` versions.
- **Wave Checkpointing & Outer Revival Preflight (`poweruser/_queue_watch.py`, `poweruser/queue.py`, `standards/WORK_QUEUE_AND_TRAIN.md`, `spec/capabilities/CAP-002.md`, `tests/test_queue_watch.py` — PR #50, closes #49):**
  - Added opt-in atomic checkpointing (`poweruser queue wave-checkpoint`, `wait-next --checkpoint-path auto|<relpath>`) defaulting to `<common_gitdir>/poweruser_wave_state.json` (failing closed on symlinks and `..` traversal) and fail-closed `poweruser queue revive-check` (`revive` | `idle` | `governor_stop`) for outer `launchd`/`cron`/`/schedule` supervisors.

### Upgrade Notes
- **Drop-in patch release (`0.2.12` → `0.2.13`):** Zero breaking CLI, SQLite, or config changes. Existing SQLite databases auto-migrate idempotently on first open; run `poweruser subagent-sync --repair-metadata && poweruser fault-sync --recompute-existing` to upgrade historical sessions to `author` PR provenance and refresh pre-`v2.0` snapshots.
- **Recommended companion trio:** `pip install -U "rule0==2.3.14" "rule0-sdid==0.14.4" "rule0-poweruser==0.2.13"`.

## 0.2.12 (2026-12-29)

Drop-in patch release adding strictly opt-in S0–S5 fault-catch telemetry, S1/S3 reconciliation, session-to-PR joins, and historical backfill (`poweruser fault-sync`, `subagent-sync --with-fault-catches`, `#42`, PR #44) plus the zero-token-burn reactive queue poller (`poweruser queue wait-next`), stale-claim auditor (`poweruser queue audit-stale`), and configurable context/quota governors (`#43`, PR #45).

### Added
- **Opt-In S0–S5 Fault-Catch Telemetry, Reconciliation & Backfill (`poweruser/_subagent_faults.py`, `poweruser/subagent_stats.py`, `poweruser/config.py`, `poweruser/train.py`, `poweruser/cli.py`, `tests/test_subagent_faults.py` — PR #44, closes #42):**
  - Added `subagent_stats.log_fault_catches: bool = False` (strictly off by default) and `fault_catch_repos`, local transcript PR/S1/S3 signal extraction (zero network calls), idempotent `repo_fault_snapshots` + `session_pr_faults` SQLite tables with fail-closed `s5_observability`, S1/S3 reconciliation without double-counting, `poweruser fault-sync`, and opt-in S3 train failure friction logging.
- **Zero-Burn Reactive Queue Poller, Stale-Claim Auditor & Configurable Governors (`poweruser/_queue_watch.py`, `poweruser/queue.py`, `poweruser/config.py`, `standards/WORK_QUEUE_AND_TRAIN.md`, `adapters/antigravity/skills/start-sdlc-session/SKILL.md`, `tests/test_queue_watch.py` — PR #45, closes #43):**
  - Added `poweruser queue wait-next` (zero-LLM-token background long-poll waking on `claimable_now`, `needs_spec`, `--watch-prs`, or `preempt_labels`) and `poweruser queue audit-stale [--max-age-hours H] [--release]` (protecting active local Git worktrees).
  - Added configurable governors in `QueueConfig` + CLI overrides: `watch_max_context_tokens` (default `200,000`), `watch_min_quota_pct` (default `5.0%`), `watch_max_waves` (default `10`), `watch_poll_interval_seconds` (default `60`), and `stale_claim_max_age_hours` (default `4.0`).

### Upgrade Notes
- **Drop-in patch release (`0.2.11` → `0.2.12`):** Zero breaking CLI, SQLite schema, or config changes. `subagent_stats.log_fault_catches` defaults to `false`; existing SQLite databases auto-migrate idempotently on first open.
- **Recommended companion trio:** `pip install -U "rule0==2.3.13" "rule0-sdid==0.14.3" "rule0-poweruser==0.2.12"`.

## 0.2.11 (2026-12-29)

Drop-in patch release adding agent vs. CLI vs. `rule0`-ecosystem execution-time breakdown telemetry to `poweruser subagent-stats` (`poweruser/_subagent_timing.py`, PR #40) and updating multi-worker SDLC orchestration standards for multi-car worktrain batching, parallel PR CI + warm-worker Cold-Audit fix loops, and evidence-backed advisory tab rollover (PR #41).

### Added & Changed
- **Agent vs. CLI vs. `rule0` Execution-Time Breakdown Telemetry (`poweruser/_subagent_timing.py`, `poweruser/subagent_stats.py`, `spec/capabilities/CAP-004.md`, `tests/test_subagent_stats.py` — PR #40):**
  - Added pure-stdlib `poweruser/_subagent_timing.py` classifying per-turn agent think/generation time, non-`rule0` CLI time, `rule0`-ecosystem CLI time (`rule0`, `sdid`, `poweruser`, `guard.py`, `review_pack.py`), non-CLI tool time, and idle/wait gaps from transcript logs.
  - Added 13 SQLite timing columns to `subagent_sessions` with automatic idempotent `ALTER TABLE` migration in `open_db()`, historical backfill support via `poweruser subagent-sync --repair-metadata`, and formatted execution-time breakdown reporting in `poweruser subagent-report`.
- **Multi-Car Worktrain Batching, Warm Cold-Audit Fix Loop & Advisory Rollover (`standards/WORK_QUEUE_AND_TRAIN.md`, `skills/pr-integration-train/SKILL.md`, `standards/SUBAGENT_MODEL_ROUTING.md` — PR #41):**
  - Documented multi-car worktrain batching, parallel PR CI + warm-worker Cold-Audit fix loops (dispatching Cold Audits in parallel with CI and reusing warm workers for targeted fixes), and advisory-only tab rollover backed by empirical `quota-audit` evidence.

### Upgrade Notes
- **Drop-in patch release (`0.2.10` → `0.2.11`):** Zero breaking CLI or config changes; existing SQLite telemetry databases migrate automatically on first open. Run `poweruser subagent-sync --repair-metadata` after upgrading to backfill execution-time breakdown columns on historical sessions.
- **Recommended companion trio:** `pip install -U "rule0==2.3.12" "rule0-sdid==0.14.2" "rule0-poweruser==0.2.11"`.

## 0.2.10 (2026-12-28)

Drop-in patch release adding strictly read-only SQLite WAL reporting (`--hours` / `--since` Python UTC ISO-8601 window filtering) and a structured `--anomalies` digest (Markdown + `--json`) to `poweruser subagent-report` (`#37`, PR #38).

### Added & Fixed
- **Read-Only Window Digests & `--anomalies` Section in `subagent-report` (`poweruser/subagent_stats.py`, `spec/capabilities/CAP-004.md`, `tests/test_subagent_stats.py` — PR #38, closes #37):**
  - Switched `generate_report()` to `_open_db_readonly()` (`?mode=ro` with a strict `SQLITE_CANTOPEN` / `SQLITE_READONLY` fallback to `?immutable=1` only when no non-empty `-wal` or `-journal` sidecar is present), avoiding macOS `sqlite3 -readonly` `SQLITE_CANTOPEN (14)` failures on cleanly checkpointed WAL databases while failing closed on live WAL sidecars, corrupt DBs, or missing `subagent_sessions`.
  - Added `--hours <float>`, `--since <ISO-8601>`, `--anomalies`, and `--top-n <N>` to `poweruser subagent-report`, normalizing UTC ISO-8601 timestamps in Python (`'T'`/`' '`, `'Z'`, explicit offsets, date-only) to avoid SQLite `'T' > ' '` over-counting and emitting window activity by `repo_alias` and `(model_family, effort_tier)` with `>=5m` cache-wipe rates, top friction/BCU/peak-context outliers, `model_switched = 1` sessions, and metadata health counts.

### Upgrade Notes
- **Drop-in patch release (`0.2.9` → `0.2.10`):** Zero breaking CLI, SQLite schema, or config changes.
- **Recommended companion trio:** `pip install -U "rule0==2.3.10" "rule0-sdid==0.13.4" "rule0-poweruser==0.2.10"`.

## 0.2.9 (2026-12-28)

Drop-in patch release adding the 3-arm SDID causal ablation harness (`prose_design_doc_only`), anonymized 54-run empirical report, and `audit_repo_model_pins()` stale model-pin drift auditor (`#9`, PR #33), and honoring existing canonical `area:*` PR labels in `poweruser queue label-pr` before failing closed (`#32`, PR #34).

### Added & Fixed
- **3-Arm SDID Causal Ablation, 54-Run Empirical Report & Stale Model-Pin Drift Audit (`benchmarks/sdid_ablation.py`, `benchmarks/eval_effort_harness.py`, `benchmarks/grade_subagent_ablation.py`, `benchmarks/reports/sdid_ablation_v2_three_arm_*`, `poweruser/subagent_stats.py`, `standards/SUBAGENT_MODEL_ROUTING.md`, `adapters/antigravity/skills/start-sdlc-session/SKILL.md`, `spec/architecture/system_graph.json`, `spec/capabilities/{CAP-004,CAP-005}.md` — PR #33, closes #9):**
  - Added the `prose_design_doc_only` control arm (`synthesize_prose_design_doc()`, `verify_prose_design_doc_only()`), multi-arm pairwise comparisons, and `benchmarks/grade_subagent_ablation.py` (with fail-closed transcript sandbox-isolation and corrupt-JSONL auditing).
  - Published strictly anonymized 54-run (`18` matched triplets) 3-arm empirical results confirming mechanical SDID outperforms static monolithic `DESIGN.md` (`+16.3%` Jaccard, `+14.9%` Recall, `p = 0.0156`; `+62.0%` Jaccard and `3/3` vs `0/3` runtime boundary-schema parity on schema-contracted tasks).
  - Added repo-confined, non-symlink `audit_repo_model_pins(repo_root)` (wired into `generate_report(..., repo_root=...)` and `poweruser subagent-report --repo-root .`) to flag lingering hardcoded `hydrogen`/`helium` model pins.
- **Honor Existing Canonical `area:*` PR Labels in `label-pr` (`poweruser/_queue_lifecycle.py`, `poweruser/queue.py`, `spec/capabilities/CAP-002.md`, `tests/test_pr_area_fallback_train_cache_and_prune.py` — PR #34, closes #32):**
  - Preserves explicit `--area`, file-glob matching, and referenced-issue inheritance as primary sources (still unioning newly touched subsystems), while succeeding idempotently (`source: "existing_pr_labels"`, `added_labels: []`) when unmapped-file PRs already carry canonical `area:*` labels. Non-canonical or empty labels still fail closed with `WorkQueueError`.

### Upgrade Notes
- **Drop-in patch release (`0.2.8` → `0.2.9`):** Zero breaking CLI, SQLite schema, or config changes.
- **Recommended companion trio:** `pip install -U "rule0==2.3.9" "rule0-sdid==0.13.3" "rule0-poweruser==0.2.9"`.

## 0.2.8 (2026-12-27)

Drop-in patch release adding referenced issue/PR `area:*` label inheritance for `tests/**`-only PRs (`infer_pr_areas`, `poweruser queue label-pr`), integrating `poweruser train` with `rule0`'s fail-closed `HEAD^{tree}` guard pass cache and optional `--auto-select-tests` (`#28`), and adding `--prune` to `poweruser worktree` and `poweruser bootstrap` fetches alongside remote branch hygiene guidance (`#29`) (PR #30).

### Added & Fixed
- **PR `area:*` Label Fallback & `label-pr` CLI (`poweruser/_queue_lifecycle.py`, `poweruser/queue.py`, `spec/capabilities/CAP-002.md`, `tests/test_pr_area_fallback_train_cache_and_prune.py` — PR #30, closes #28):**
  - Added `extract_pr_referenced_issue_and_pr_numbers()`, `infer_pr_areas()`, `label_pr()`, `GitHubTracker.list_pr_files()`, and CLI subcommand `poweruser queue label-pr <pr> [--area ...] [--files ...] [--pr-title ...] [--pr-body ...] [--dry-run]`.
  - When changed file globs return empty (e.g. `tests/**`-only follow-up PRs), inherits canonical `area:*` labels from referenced `#<N>` issues and PRs (`issues/<N>`, `pull/<N>`, `#<N>`), strictly filtering out non-canonical labels and failing closed with `--area` guidance if none match.
- **Train `HEAD^{tree}` Guard Cache Reuse & `--auto-select-tests` (`poweruser/train.py`, `spec/capabilities/CAP-003.md`, `tests/test_pr_area_fallback_train_cache_and_prune.py` — PR #30, closes #28):**
  - Updated `poweruser train` to invoke `rule0 guard --check` without hardcoding `--no-cache` by default so clean committed trees reuse `rule0>=2.3.8`'s fail-closed `HEAD^{tree}` pass cache across `train`, `pre-push integrate/train`, and `pre-push main`, while adding an explicit `--no-cache` flag for forced cold sweeps.
  - Added opt-in `--auto-select-tests` backed by `rule0 select-tests --json` so targeted train sweeps automatically include tests referencing modified non-Python config/infra assets.
- **Fetch `--prune` Parity & Remote Branch Hygiene Docs (`poweruser/worktree.py`, `poweruser/bootstrap.py`, `standards/WORK_QUEUE_AND_TRAIN.md`, `skills/close-the-worktree/SKILL.md`, `spec/capabilities/CAP-003.md`, `tests/test_pr_area_fallback_train_cache_and_prune.py` — PR #30, closes #29):**
  - Passed `--prune` (`git fetch origin --prune --quiet`) in both `poweruser/worktree.py` and `poweruser/bootstrap.py` for parity with `poweruser/train.py` while keeping `poweruser worktree` strictly local-only.
  - Documented `gh repo edit --delete-branch-on-merge` and `git config --global fetch.prune true` in `standards/WORK_QUEUE_AND_TRAIN.md` and `skills/close-the-worktree/SKILL.md`.

### Upgrade Notes
- **Drop-in patch release (`0.2.7` → `0.2.8`):** Zero breaking CLI, SQLite schema, or config changes. Pairs with `rule0>=2.3.8` for `HEAD^{tree}` pass-cache reuse and `rule0 select-tests`.
- **Recommended companion trio:** `pip install -U "rule0==2.3.8" "rule0-sdid==0.13.3" "rule0-poweruser==0.2.8"`.

## 0.2.7 (2026-12-27)

Drop-in patch release splitting intentional `[SpecPreEditContext]` SDID context surface-and-retry hook injections out of `hook_deny_count` into a dedicated `context_inject_count` column in `subagent_sessions` (PR #26).

### Added & Fixed
- **Separate `context_inject_count` Telemetry Column (`poweruser/subagent_stats.py`, `spec/capabilities/CAP-004.md`, `tests/test_subagent_stats.py` — PR #26):**
  - Added `context_inject_count INTEGER NOT NULL DEFAULT 0` to `subagent_sessions` with idempotent `ALTER TABLE` migration in `open_db()` for existing SQLite databases.
  - Classified `[SpecPreEditContext] Loaded SDID context ...` and deduplicated `[SpecPreEditContext] Context for node...` `PreToolUse` hook events into `context_inject_count` while keeping real policy blocks (including `[SpecPreEditContext] Spec validation failed ...`, `[SpecUnmappedTarget]`, `[Rule 0 ...]`) in `hook_deny_count`.
  - Exposed `mean_context_injects` in `generate_report()` and wired historical backfill into `repair_db_metadata()` (`poweruser subagent-sync --repair-metadata`).

### Upgrade Notes
- **Drop-in patch release (`0.2.6` → `0.2.7`):** Zero breaking CLI or config changes; existing SQLite databases are migrated automatically on first open. Run `poweruser subagent-sync --repair-metadata --prune-roots` after upgrading to backfill `context_inject_count` on historical rows.
- **Recommended companion trio:** `pip install -U "rule0==2.3.7" "rule0-sdid==0.13.1" "rule0-poweruser==0.2.7"`.

## 0.2.6 (2026-12-27)

Drop-in patch release adding strict `.agents/rule0.json` governance wiring over `poweruser/`, explicitly annotating external transcript/hook JSONL and `rule0` plugin-seam boundaries, and fixing `SpecRefConfig` test coercion for `rule0-sdid>=0.12.0` compatibility (PR #24).

### Fixed & Added
- **Explicit `.agents/rule0.json` Governance Wiring & Boundary Hygiene (`.agents/rule0.json`, `poweruser/_subagent_metadata.py`, `poweruser/subagent_hook.py`, `poweruser/subagent_stats.py`, `poweruser/rule0_plugin.py`, `poweruser/train.py`, `poweruser/_compat.py`, `tests/test_queue_spec_first_funnel.py` — PR #24):**
  - Committed `.agents/rule0.json` scanning `["poweruser"]` with `check_unsafe_path_strip: true`, `check_runtime_airgap: true`, `cold_audit_policy: "advise"`, `spec.enforce_module_coverage: true`, and `test_audit` timing budgets (`mutation_workers: 4`).
  - Explicitly annotated external harness-transcript/hook JSONL boundary handlers and intentional `rule0` interop seams with narrow `# rule0-ok:` reasons, and coerced `ProjectConfig` via `sdid.config.coerce_project_config()` in `tests/test_queue_spec_first_funnel.py`.

### Upgrade Notes
- **Drop-in patch release (`0.2.5` → `0.2.6`):** Zero breaking CLI, SQLite schema, or config changes.
- **Recommended companion trio:** `pip install -U "rule0==2.3.5" "rule0-sdid==0.12.1" "rule0-poweruser==0.2.6"`.

## 0.2.5 (2026-12-27)

Drop-in patch release aligning `poweruser queue sync-pr-issues` with `cleanup-merged-issues` strictly on closing-keyword references (PR #22, closes #18) and updating empirical subagent/swarm model routing defaults to prefer `Gemini Neon (High)` for swarm workers and generally avoid `Gemini Helium` (PR #21).

### Fixed & Changed
- **Symmetric Closing-Keyword Issue Lifecycle (`poweruser/_queue_lifecycle.py`, `poweruser/queue.py`, `spec/capabilities/CAP-002.md`, `tests/test_queue.py` — PR #22, closes #18):**
  - Scoped both `pr-open:*` labeling and the fail-closed `blocked`/`needs-decision` PR gate in `sync-pr-issues` strictly to closing-keyword references (`Closes`/`Fixes`/`Resolves #<N>`), matching `cleanup-merged-issues` so informational `Refs #<N>` / `Part of #<N>` mentions never block PR sync or leave stranded `pr-open:*` locks after merge.
  - Added `extract_pr_closing_issues()` and hardened `_CLOSING_KEYWORD_PREFIX` / `_strip_code_and_noise_markup()` against newline-crossing false matches, hyphen/underscore compound words (`hot-fix #10`), and stripped-markup adjacency fabrication.
- **Empirical Subagent & `/swarm` Model Routing Defaults (`standards/SUBAGENT_MODEL_ROUTING.md`, `skills/subagent-routing/SKILL.md`, `adapters/antigravity/skills/start-sdlc-session/SKILL.md`, `poweruser/subagent_stats.py`, `tests/test_subagent_stats.py` — PR #21):**
  - Added `--session-mode swarm` to `poweruser route` / `recommend_model()`, defaulting long-lived/sleeping swarm workers to `gemini-neon (high)` (or `gemini-carbon (low)` with `--budget first_pass_clean`) based on live production SQLite telemetry (`1,757` sessions).
  - Replaced `gemini-helium` defaults in `recommend_model()` and routing docs with cache-durable `gemini-neon` / `gemini-carbon` tiers.

### Upgrade Notes
- **Behavioral alignment (`0.2.4` → `0.2.5`):** `poweruser queue sync-pr-issues` now ignores non-closing `Refs #<N>` / bare `#<N>` mentions and operates strictly on closing keywords (`Closes`/`Fixes`/`Resolves #<N>`). Existing PRs using `Closes #<N>` are unaffected; informational `Refs #<N>` links will no longer receive `pr-open:*` labels or fail on `blocked`/`needs-decision`.
- **Recommended companion trio:** `pip install -U "rule0==2.3.3" "rule0-sdid==0.12.0" "rule0-poweruser==0.2.5"`.

## 0.2.4 (2026-12-27)

Drop-in patch release adding a `.venv`/worktree-safe Antigravity `Stop` subagent telemetry hook & `--install` helper, header-anchored live command-failure/tool-error/hook-deny/follow-up/model-switch counters, normalized live `task_type` & `requested_model_label` / `model_family` extraction, and true non-idle `active_seconds` computation (PR #19).

### Added & Fixed
- **`.venv`/Worktree-Safe Antigravity `Stop` Hook & Installer (`poweruser/subagent_hook.py`, `adapters/antigravity/hooks.json`, `spec/capabilities/CAP-004.md`, `tests/test_subagent_stats.py` — PR #19):**
  - Replaced bare `"poweruser-subagent-hook || python3 -m poweruser.subagent_hook"` with `build_antigravity_subagent_hook_command()` resolving repository root (`git rev-parse --show-toplevel` + non-git `.agents/` fallback), worktree common root, configured `venv_candidates`, `PATH`, user/Homebrew bins, and `importlib.util.find_spec("poweruser.subagent_hook")` probes (`</dev/null`), degrading strictly fail-open (`{"continue": true}`, exit `0`) if uninstalled.
  - Added fail-closed `install_antigravity_subagent_hook()` + CLI `poweruser subagent-hook --install [--repo-root .]` (preserving unrelated hook groups and rejecting nonexistent repo roots, corrupt JSON, and symlinked `.agents/` or `hooks.json`).
- **Live Quality Counters, Normalized `task_type`, Model Normalization & Sleep-Free `active_seconds` (`poweruser/_subagent_metadata.py`, `poweruser/subagent_stats.py`, `tests/test_subagent_stats.py` — PR #19):**
  - Added auto-migrated SQLite columns (`failed_command_count`, `tool_error_count`, `hook_deny_count`, `followup_message_count`, `model_switched`, `distinct_models_json`) with header-anchored transcript extractors and surfaced averages in `generate_report()`.
  - Added word-boundary `infer_live_task_type(role, subagent_type)` taxonomy, defaulted omitted `invoke_subagent` `Model` args to `"inherit"`, canonicalized `"Gemini 4 <Family> (<Effort>)"` labels, and collapsed `-tiered` model IDs into their base `model_family`.
  - Fixed `active_seconds` / `attempt1_active_seconds` to exclude `>= 180s` idle/swarm sleep pauses instead of adding `180s` per pause, and extended `repair_db_metadata()` to backfill all updated columns across existing live rows.

### Upgrade Notes
- **Drop-in patch release (`0.2.3` → `0.2.4`):** Zero breaking CLI, SQLite schema, or config changes; `open_db()` auto-migrates existing databases via `ALTER TABLE ADD COLUMN`.
- **Enabling continuous `Stop` hook logging:** Run `poweruser subagent-hook --install --repo-root .` inside each Antigravity repository (merges cleanly alongside `rule0`'s `.agents/hooks.json` guard hooks).
- **Backfilling historical SQLite rows:** Run `poweruser subagent-sync --repair-metadata --prune-roots` to populate `task_type`, live failure/deny/follow-up counters, canonical `requested_model_label`/`model_family`, and sleep-free `active_seconds` across existing rows.
- **Recommended companion trio:** `pip install -U "rule0==2.3.2" "rule0-sdid==0.11.1" "rule0-poweruser==0.2.4"`.

## 0.2.3 (2026-12-26)

Drop-in patch release adding `--github-event-path` / `--event-path` and `--pr-body-file` to `poweruser queue sync-pr-issues` so GitHub Actions issue-lifecycle workflows never hit Linux `MAX_ARG_STRLEN` (`E2BIG`) on large (> 128 KiB) PR bodies (PR #16, closes #13; paired with `rule0 v2.3.2`).

### Fixed & Added
- **File- & Event-Based PR Metadata Loading in `sync-pr-issues` (`poweruser/_queue_lifecycle.py`, `poweruser/queue.py`, `spec/capabilities/CAP-002.md`, `tests/test_queue.py` — PR #16, closes #13):**
  - Added `--github-event-path` / `--event-path` and `--pr-body-file` flags to `poweruser queue sync-pr-issues` (plus implicit `GITHUB_EVENT_PATH` fallback when `--pr-body`, `--pr-body-file`, and `PR_BODY` are unset) so PR bodies exceeding Linux's 128 KiB `execve()` per-string limit are read directly from disk.
  - Hardened file loading fail-closed via atomic `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` + `fstat` regular-file checks, ancestor-symlink rejection, UTF-8 decoding validation, mutually exclusive `--pr-body`/`--pr-body-file` enforcement, and strict `pull_request.title`/`pull_request.body` JSON validation.
  - Preserved backward compatibility for `--pr-title`/`--pr-body` and `PR_TITLE`/`PR_BODY` while ensuring explicit CLI flags override ambient environment variables.

### Upgrade Notes
- **Drop-in patch release (`0.2.2` → `0.2.3`):** Zero breaking CLI, SQLite schema, or config changes.
- **Updating `rule0-issue-lifecycle.yml`:** Pair with `rule0==2.3.2` (which drops `PR_BODY`/`PR_TITLE` from `env:` and invokes `sync-pr-issues --github-event-path "$GITHUB_EVENT_PATH"` with default `poweruser_ref: "v0.2.3"`).
- **Recommended companion trio:** `pip install -U "rule0==2.3.2" "rule0-sdid==0.11.1" "rule0-poweruser==0.2.3"`.

## 0.2.2 (2026-12-26)

Drop-in patch release fixing subagent SQLite telemetry metadata hygiene (canonical `repo_alias`, cycle-free parent inference, `role`/`subagent_type` extraction, Antigravity camelCase `Stop` hook support, and `--repair-metadata` backfill) and suppressing spec-gap telemetry on automated `queue create` validation calls (PR #14).

### Fixed & Added
- **Canonical `repo_alias`, Cycle-Free Parent Inference & Role Extraction (`poweruser/_subagent_metadata.py`, `poweruser/subagent_stats.py`, `poweruser/subagent_hook.py`, `spec/architecture/system_graph.json`, `tests/test_subagent_stats.py` — PR #14):**
  - Resolved worktree and repo paths via `git rev-parse --git-common-dir` + `.agents/rule0.json` `repo_name`, normalized `*_worktrees`/`*_wt_*`/`*_mirror` suffixes, and rejected bare filenames, generic subdirectory names, and deleted ephemeral worktree names (`swarm-*-<hex>`, `subagent-*-<hex>`).
  - Restricted `sender=<uuid>` parent inference to pre-turn-1 messages (excluding `USER_EXPLICIT` / `USER_INPUT` root sessions) and added `repair_parent_cycles_in_db()` to break self-loops, 2-cycles, and reverse-chronological parent links.
  - Indexed parent `invoke_subagent` (`Role`, `TypeName`, `workspaceUris`) and `swarm(action="add")` (`name`, `model_display_name`, `workspace`) results + opening swarm board assignments to populate `role`, `subagent_type`, and `requested_model_label`.
  - Updated `subagent_hook.py` to accept both Antigravity camelCase (`transcriptPath`, `conversationId`, `rootConversationId`, `modelName`) and snake_case hook payloads, skip explicit root sessions, and resolve canonical `repo_alias` from `cwd`.
  - Added `poweruser subagent-sync --repair-metadata [--prune-roots]` to repair historical `live_hook` / `live_sync` rows in-place without modifying benchmark rows.
- **Programmatic Queue Telemetry Suppression (`poweruser/_queue_spec_first.py`, `tests/test_queue_spec_first_funnel.py` — PR #14):**
  - Exported `RULE0_DISABLE_TELEMETRY=1` in `_invoke_spec_context_cli()` so automated `queue create --files` target checks do not pollute `rule0_spec_gaps.jsonl`.

### Upgrade Notes
- **Drop-in patch release (`0.2.1` → `0.2.2`):** Zero breaking CLI, SQLite schema, or config changes.
- **Cleaning existing telemetry DBs:** Run `poweruser subagent-sync --repair-metadata` (add `--prune-roots` to remove any previously-ingested root coordinator rows) to backfill canonical `repo_alias`, `role`, `subagent_type`, and break legacy parent cycles in-place.
- **Recommended companion trio:** `pip install -U "rule0==2.3.1" "rule0-sdid==0.11.1" "rule0-poweruser==0.2.2"`.

## 0.2.1 (2026-12-26)

Drop-in patch release fixing `upsert_session()` matching-SHA `eval_overlay` preservation and `no_sdid` `.agents/rule0.json` holdout merging (`#6`), migrating the Level-3 Antigravity `start-sdlc-session` skill from `rule0` (`rwalsh849/rule0#287`), publishing the anonymized 64-run SDID causal ablation report, and adding quality-first routing guidance.

### Fixed
- **SQLite `eval_overlay` Upsert & `no_sdid` `.agents/rule0.json` Holdout Merge (`poweruser/subagent_stats.py`, `benchmarks/eval_effort_harness.py`, `tests/test_sdid_ablation.py` — PR #7, closes #6):**
  - Updated `upsert_session()` to compare incoming non-null overlay fields against existing rows on matching `transcript_sha256` with explicit `_SOURCE_KIND_PRIORITY` (`live_sync < live_hook < benchmark_eval < benchmark_ablation`), ensuring live-hook rows are cleanly enriched by benchmark overlays without ever being downgraded by subsequent `live_sync` rescans.
  - Updated `evaluate_holdout()` in `no_sdid` mode to deep-merge only the candidate's JSON delta on `.agents/rule0.json` relative to `sandbox_base_commit` onto `base_commit`'s unstripped config when `strip_sdid_surface()` causes a patch context conflict (failing closed on any other conflict or malformed JSON).

### Added & Updated
- **Migrated Level-3 Antigravity Skill (`adapters/antigravity/skills/start-sdlc-session/SKILL.md`, `README.md` — PR #11, companion to `rwalsh849/rule0#287`):**
  - Moved the Level-3 `/swarm` rolling-train adapter skill into `rule0-poweruser` alongside `queue`, `train`, `worktree`, `bootstrap`, and `quota-audit`.
- **Anonymized 64-Run SDID Ablation Report & Quality-First Routing Guidance (`benchmarks/reports/sdid_ablation_v1_*`, `standards/SUBAGENT_MODEL_ROUTING.md`, `skills/subagent-routing/SKILL.md`, `benchmarks/README.md`, `README.md` — PR #8, PR #10):**
  - Published the strictly anonymized, leak-checked 64-run (`32`-pair, `0`-leak) SDID causal ablation dataset and report alongside the 144-run effort benchmark, updated routing guidance (always pre-surface `--context-for`, pair `Carbon High` with SDID, keep `Helium Low` off `M`+ implementation), and documented the public-contract holdout test rule.

### Upgrade Notes
- **Drop-in patch release (`0.2.0` → `0.2.1`):** Zero breaking CLI, SQLite schema, or config changes.
- Operators referencing `adapters/antigravity/skills/start-sdlc-session/SKILL.md` from `rule0` should point to `rule0-poweruser/adapters/antigravity/skills/start-sdlc-session/SKILL.md`.
- Upgrade via `pip install -U "rule0-poweruser==0.2.1"` (or `pip install -U "rule0[poweruser]==2.1.2" "rule0-poweruser>=0.2.1"`).

## 0.2.0 (2026-12-26)

Dogfooded SDID self-spec (`spec/`) with CI/release spec gates, airtight SDID causal ablation mode with paired analyzer & SQLite telemetry columns, and pre-release fail-closed config/ablation hardening.

### Added
- **Dogfooded SDID Self-Spec & CI/Release Gates (`spec/`, `.agents/sdid.json`, `.github/workflows/{ci,release}.yml` — PR #2, closes #1):**
  - Added a 6-node `spec/` architecture (`CAP-001`..`CAP-006`, `DEC-001`, `system_graph.json`, `poweruser_config.schema.json`, `SPEC_INDEX.md`, `spec_graph.json`) enforced mechanically in CI and release workflows via `sdid spec --check --check-index-fresh --check-graph-imports --strict-undeclared-deps --check-module-coverage`.
- **SDID Causal Ablation Mode & Paired Analyzer (`benchmarks/sdid_ablation.py`, `benchmarks/eval_effort_harness.py`, `benchmarks/eval_effort_analyze.py`, `poweruser/subagent_stats.py`, `tests/test_sdid_ablation.py` — PR #4, closes #3):**
  - Added orphan-export anti-leakage sandbox (`export_orphan_repo`, `verify_no_sdid_leakage`), paired `with_sdid` vs `without_sdid` ablation analyzer, and additive SQLite telemetry columns for causal measurement.
- **Equal Documentation of All 4 Opt-In Hook/Sync Scopes:** Removed stale `SubagentStop` references and documented all 4 opt-in hook/sync scopes consistently.

### Fixed (Pre-Release Cold-Audit Hardening)
- **Fail-Closed Level-3 Config Validation (`poweruser/config.py`):** Added strict boolean/integer type checks (rejecting booleans for integers and strings for booleans), `train.pr_refspec_template` safety validation (requiring `{pr}` and rejecting traversal/spaces/colons), and `queue.tracker_backend == "custom"` → non-empty `queue.tracker_module` enforcement.
- **Expanded SDID Ablation Anti-Leakage Verification (`benchmarks/sdid_ablation.py`):** Extended `verify_no_sdid_leakage()` to audit `.rule0.json`, `CLAUDE.md`, `GEMINI.md`, and `.agents/rules/*.md` alongside `.agents/rule0.json` and `AGENTS.md`.

### Upgrade Notes
- **Backwards-compatible minor release (`0.1.0` → `0.2.0`):** Compatible with `rule0>=2.1.0` (where `plugins.poweruser.{queue,train,worktree}` takes precedence over legacy top-level sections).
- Upgrade via `pip install -U "rule0-poweruser==0.2.0"` (or `pip install -U "rule0[poweruser]==2.1.0"`).

## 0.1.0 (2026-12-26) — Initial Extraction & Subagent Optimization Release

### Added
- **Level-3 Multi-Worker SDLC (extracted from `rwalsh849/rule0`):** `poweruser queue`, `poweruser train`, `poweruser worktree`, `poweruser bootstrap`, `poweruser tracker`, `poweruser quota-audit`, plus `standards/WORK_QUEUE_AND_TRAIN.md`, `standards/LONG_JOB_MONITORING.md`, and Level-3 skills (`work-queue`, `pr-integration-train`, `close-the-worktree`).
- **Continuous Subagent Telemetry & Routing (`poweruser/subagent_stats.py`, `poweruser/subagent_hook.py`):** Pure-stdlib SQLite ledger (`subagent_sessions`, `pricing_profiles`, `v_model_effort_summary`), idempotent SHA-256 Antigravity transcript ingestion (`poweruser subagent-sync`), live pricing/cache-cost analyzer (`poweruser subagent-report`), deterministic routing calculator (`poweruser route`), and optional fail-open Antigravity `Stop` hook (`poweruser subagent-hook`).
- **Empirically Calibrated Routing Guide:** `standards/SUBAGENT_MODEL_ROUTING.md` and `skills/subagent-routing/SKILL.md`.
- **Multi-Model & Effort-Tier Benchmark Toolkit:** `benchmarks/eval_effort_harness.py`, `benchmarks/eval_effort_analyze.py`, and the strictly anonymized 144-run empirical report (`benchmarks/reports/issue_276_*`).
- **`rule0.plugins` Entry-Point Integration:** `poweruser/rule0_plugin.py`.

### Upgrade Notes
- Users migrating Level-3 SDLC commands from `rule0` should install `rule0-poweruser` (or `pip install "rule0[poweruser]"`) and replace `rule0 queue` / `rule0 train` / `rule0 worktree` / `rule0 bootstrap` / `rule0 quota-audit` with `poweruser queue` / `poweruser train` / `poweruser worktree` / `poweruser bootstrap` / `poweruser quota-audit`. Existing `.agents/rule0.json` configs require zero edits.
