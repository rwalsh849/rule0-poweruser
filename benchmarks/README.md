# Rule 0 Multi-Model & Effort-Tier Benchmark Toolkit

> Pure-stdlib local benchmark harness and statistical analyzer for testing whether mechanical `rule0` / `sdid` / `test-audit` violation counts, retry/thrash loops, and send-backs reliably detect underpowered coding agents before human review or post-merge rework.

## Components

- `benchmarks/eval_effort_harness.py` — Isolated Git worktree / orphan-archive replay harness, per-attempt mechanical gate evaluator (`rule0 guard`, `rule0 test-audit`, `sdid spec`, `rule0 review-pack`, test suite, diff micro-mutation), holdout / post-rework test overlay evaluator, leak-guard sanitizer, and JSONL logger.
- `benchmarks/sdid_ablation.py` — Airtight `no_sdid` and `prose_design_doc_only` (`DESIGN.md`) orphan-export sandbox builder & leakage verifiers (`verify_no_sdid_leakage()`, `verify_prose_design_doc_only()`), 2-arm/3-arm paired McNemar significance analyzer, and Model-Downgrade Equivalence reporter.
- `benchmarks/rule0_enforcement_ablation.py` — Airtight 3-arm Rule 0 enforcement causal ablation (`spec_only_polite` vs. `spec_only_yelling` vs. `rule0_enforced`) holding `spec/` constant while stripping all Rule 0 context, configs, hooks, and CLIs in control arms, with fail-closed sandbox & transcript leakage audits (`verify_no_rule0_leakage()`, `audit_transcript_rule0_isolation()`), blinded post-hoc `rule0 guard`/`test-audit`/`sdid spec` grading, and paired 3-arm McNemar analysis.
- `benchmarks/agentbench_pilot.py` — Reproducible ETH Zurich AGENTbench (`eth-sri/agentbench`) pilot ablation harness & analyzer (`rwalsh849/rule0#395`): deterministic stratified 36-task (`3` tasks × `12` repos) selector, `NONE` / `HUMAN` / `RULE0_L1` / `HUMAN_RULE0_L1` sandbox preparer & fail-closed isolation verifier, zero-config pure-stdlib `rule0` pre-submit diff gate (`guard --check-diff` + `test-audit --check-diff` + optional `--mutate-diff`), ETH Zurich Docker grading adapter, blinded post-hoc hygiene auditor for passing patches, and paired McNemar / `[Rule0ThrashAdvisory]` ROC-AUC reporter.
- `benchmarks/grade_subagent_ablation.py` — Reusable incremental subagent-transcript grader, fail-closed transcript sandbox-isolation auditor (`audit_transcript_sandbox_isolation()`), and leak-guarded anonymized JSONL/JSON bundle exporter (`grade` and `export-bundle` CLI subcommands).
- `benchmarks/eval_effort_analyze.py` — Pure-stdlib statistical analyzer computing exact ROC-AUC, PR-AUC, Spearman/Pearson correlations, permutation p-values, single- and multi-signal escalation threshold grid search, counterfactual `low` -> `high` escalation lift simulation, discriminating-oracle & effort-separation sensitivity analysis, paired SDID ablation breakdowns, and anonymized JSON + Markdown reports.
- `benchmarks/reports/issue_276_empirical_report.md` — Strictly anonymized 144-run empirical effort & escalation benchmark report (`12` historical issues × `4` model families × `3` effort tiers across `4` anonymized repos; raw data in `issue_276_runs_anonymized.jsonl` and `issue_276_analysis.json`).
- `benchmarks/reports/sdid_ablation_v1_report.md` — Strictly anonymized 64-run (`32`-pair, `0`-leak) causal SDID ablation report (`8` historical issues × `2` arms `no_sdid` vs. `with_sdid_active` × `4` models/efforts across `4` anonymized repos; raw data in `sdid_ablation_v1_runs_anonymized.jsonl` and `sdid_ablation_v1_analysis.json`).
- `benchmarks/reports/sdid_ablation_v2_three_arm_report.md` — Strictly anonymized 54-run (`18`-triplet, `0`-leak) 3-arm SDID ablation report isolating static `prose_design_doc_only` (`DESIGN.md`) from `no_sdid` and `with_sdid_active` (`6` historical public-contract issues × `3` arms × `3` Gemini tiers including `Carbon High`, `Neon High`, and `Hydrogen Medium` across `5` anonymized repos; raw data in `sdid_ablation_v2_three_arm_runs_anonymized.jsonl` and `sdid_ablation_v2_three_arm_analysis.json`).

## Anonymization & Safety Guarantees

1. **Zero Pollution of Live Repositories:** Every replay runs inside an isolated detached `git worktree` checked out at exact `base_commit`, and holdout evaluation runs inside a separate throwaway worktree cleaned up in `finally`.
2. **Exact Historical Context Replay:** Agents receive only the original pre-issue prompt and repository state at `base_commit` — zero future commits, zero rework hints, and zero holdout test files.
3. **Fail-Closed Leak Guard:** Both `eval_effort_harness.py` and `eval_effort_analyze.py` refuse to write any public JSONL/JSON/Markdown artifact containing configured `forbidden_leak_tokens`, local host paths, or non-allowlisted GitHub repository URLs.
4. **Public-Contract Holdout Tests (Anti-Brittleness Rule):** When authoring or curating `holdout_files` for benchmarks or SDID ablation runs, anchor assertions on **public entry points, CLI/HTTP wire payloads, JSON schemas, and observable fail-closed behavior** rather than unpinned private helper names or internal dataclass fields. Empirical ablation runs showed that clean, gate-passing implementations frequently fail historical PR tests solely because those tests import unpinned private symbols — turning a behavioral oracle into a brittle naming check.

## Quick Usage

### 1. Validate a Local Manifest (Keep Private Repo Mappings Outside Git)

```bash
python3 benchmarks/eval_effort_harness.py validate-manifest \
  --manifest /path/to/local_manifest.json
```

### 2. Automated Matrix Run (Pluggable Agent CLI)

```bash
python3 benchmarks/eval_effort_harness.py run \
  --manifest /path/to/local_manifest.json \
  --models "model-a,model-b" \
  --efforts "low,medium,high" \
  --agent-cmd "my-agent --model {model} --effort {effort} --prompt {prompt_file} --feedback {feedback_file} --cwd {worktree}" \
  --worktree-root /tmp/rule0_bench_wt \
  --output-dir /tmp/rule0_bench_out
```

### 3. Step-by-Step Interactive / Subagent Protocol

```bash
python3 benchmarks/eval_effort_harness.py prepare \
  --manifest /path/to/local_manifest.json --task-id task_01 --model model-a --effort low \
  --worktree-root /tmp/rule0_bench_wt

# ... agent edits files in worktree ...

python3 benchmarks/eval_effort_harness.py evaluate-attempt \
  --manifest /path/to/local_manifest.json --state-file <state.json> --attempts-jsonl attempts.jsonl

python3 benchmarks/eval_effort_harness.py evaluate-holdout \
  --manifest /path/to/local_manifest.json --state-file <state.json>

python3 benchmarks/eval_effort_harness.py finalize \
  --manifest /path/to/local_manifest.json --state-file <state.json> --runs-jsonl runs.jsonl

python3 benchmarks/eval_effort_harness.py cleanup --state-file <state.json>
```

### 4. Statistical Analysis & Report Generation

```bash
python3 benchmarks/eval_effort_analyze.py \
  --runs-jsonl /tmp/rule0_bench_out/runs.jsonl \
  --json-out /tmp/rule0_bench_out/analysis.json \
  --md-out /tmp/rule0_bench_out/report.md
```

### 5. ETH Zurich AGENTbench × `rule0` Stratified Pilot (`rwalsh849/rule0#395`)

```bash
# 1. Fetch eth-sri/agentbench and select a deterministic 36-task (3 x 12 repos) pilot manifest
python3 benchmarks/agentbench_pilot.py fetch-manifest \
  --output /tmp/agentbench_pilot_full.json \
  --agent-safe-output /tmp/agentbench_pilot_agent_safe.json

# 2. Prepare an isolated sandbox for an arm (NONE | HUMAN | RULE0_L1 | HUMAN_RULE0_L1)
python3 benchmarks/agentbench_pilot.py prepare \
  --manifest /tmp/agentbench_pilot_full.json \
  --instance-id <instance_id> \
  --arm RULE0_L1 \
  --repo-dir /path/to/local/repo \
  --work-dir /tmp/agentbench_wt/<instance_id>_RULE0_L1 \
  --rule0-pkg-dir /path/to/rule0/rule0

# 3. Run the zero-config pre-submit mechanical diff gate
python3 benchmarks/agentbench_pilot.py check-gate \
  --sandbox-dir /tmp/agentbench_wt/<instance_id>_RULE0_L1/repo \
  --base-ref <base_sha> \
  --rule0-parent-dir /tmp/agentbench_wt/<instance_id>_RULE0_L1/repo/.rule0_eval_runtime

# 4. Grade a submitted patch in Docker + run blinded post-hoc rule0 hygiene audit
python3 benchmarks/agentbench_pilot.py evaluate-patch \
  --manifest /tmp/agentbench_pilot_full.json \
  --instance-id <instance_id> \
  --patch-file /tmp/submitted.patch \
  --repo-dir /path/to/local/repo \
  --rule0-pkg-dir /path/to/rule0/rule0

# 5. Analyze pilot JSONL runs and render JSON + Markdown report
python3 benchmarks/agentbench_pilot.py analyze \
  --runs-jsonl /tmp/agentbench_pilot_runs.jsonl \
  --json-out /tmp/agentbench_pilot_analysis.json \
  --md-out /tmp/agentbench_pilot_report.md
```
