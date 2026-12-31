# Multi-Model & Effort-Tier Rule 0 Benchmark Report

> Strictly anonymized empirical evaluation (`repo_1`, `repo_2`, ...) testing whether mechanical
> `rule0` / `sdid` / `test-audit` violation counts and send-back loops reliably detect underpowered
> coding agents before human review or post-merge rework.

## Executive Verdict: **CONDITIONAL**

- **Assessment:** Moderate signal (max ROC-AUC=0.742, p=0.0010; top rule `first_pass_violations >= 1` F1=0.653). Useful as an advisory escalation trigger or paired with task-complexity routing.
- **Corpus Scope:** `144` runs across `6` historical tasks, `5` anonymized repos, `4` model families, and efforts `high, medium`.
- **Overall Outcomes:** Underpowered/rework-prone rate = `90.3%` (`130/144`), Final mechanical gates pass = `56.2%`, Holdout regression pass = `27.1%`, Mean completeness = `0.624`.

## 1. Early-Warning Signal Predictive Power

| Signal | N | ROC-AUC | PR-AUC | Spearman rho (Underpowered) | Spearman rho (Completeness) | Perm p-val | Best Threshold (F1 / Prec / Rec) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations` | 144 | 0.742 | 0.950 | 0.276 | -0.662 | 0.001 | `>= 1.0` (0.65 / 100% / 48%) |
| `total_governance_violations` | 144 | 0.742 | 0.950 | 0.276 | -0.662 | 0.001 | `>= 1.0` (0.65 / 100% / 48%) |
| `send_back_count` | 144 | 0.500 | 0.903 | n/a | n/a | 1.000 | n/a |
| `max_same_rule_send_backs` | 144 | 0.443 | 0.893 | -0.070 | -0.233 | 0.571 | `>= 1.0` (0.72 / 89% / 60%) |
| `thrash_attempts` | 144 | 0.500 | 0.903 | n/a | n/a | 1.000 | n/a |
| `exemption_attempts` | 144 | 0.500 | 0.903 | n/a | n/a | 1.000 | n/a |
| `test_weakening_attempts` | 144 | 0.508 | 0.904 | 0.039 | 0.138 | 1.000 | `>= 2.0` (0.03 / 100% / 2%) |
| `review_pack_risk_tier` | 56 | 0.500 | 0.929 | n/a | n/a | 1.000 | n/a |

## 2. Candidate Escalation Threshold Rules

| Rule | Kind | Precision | Recall | F1 | Bal Acc | Trigger Rate | TP/FP/FN/TN |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations >= 1` | `attempt_1` | 100.0% | 48.5% | 0.653 | 74.2% | 43.8% | 63/0/67/14 |
| `first_pass_violations >= 1 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 48.5% | 0.653 | 74.2% | 43.8% | 63/0/67/14 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 48.5% | 0.653 | 74.2% | 43.8% | 63/0/67/14 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 48.5% | 0.653 | 74.2% | 43.8% | 63/0/67/14 |
| `first_pass_violations >= 2` | `attempt_1` | 100.0% | 45.4% | 0.624 | 72.7% | 41.0% | 59/0/71/14 |
| `first_pass_violations >= 2 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 45.4% | 0.624 | 72.7% | 41.0% | 59/0/71/14 |
| `first_pass_violations >= 2 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 45.4% | 0.624 | 72.7% | 41.0% | 59/0/71/14 |
| `first_pass_violations >= 2 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 45.4% | 0.624 | 72.7% | 41.0% | 59/0/71/14 |
| `first_pass_violations >= 3 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 34.6% | 0.514 | 67.3% | 31.2% | 45/0/85/14 |
| `first_pass_violations >= 3` | `attempt_1` | 100.0% | 30.8% | 0.471 | 65.4% | 27.8% | 40/0/90/14 |
| `first_pass_violations >= 3 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 30.8% | 0.471 | 65.4% | 27.8% | 40/0/90/14 |
| `first_pass_violations >= 3 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 30.8% | 0.471 | 65.4% | 27.8% | 40/0/90/14 |

## 3. Stratified Breakdown

### By Complexity Tier

| complexity_tier | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M` | 144 | 90.3% | 56.2% | 27.1% | 1.53 | 0.00 | 0.624 | 0.742 |

### By Task Type

| task_type | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `polyglot_arch` | 96 | 85.4% | 49.0% | 40.6% | 1.99 | 0.00 | 0.659 | 0.799 |
| `pure_code` | 48 | 100.0% | 70.8% | 0.0% | 0.60 | 0.00 | 0.554 | n/a |

### By Historical Rework Status

| had_historical_rework | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `False` | 144 | 90.3% | 56.2% | 27.1% | 1.53 | 0.00 | 0.624 | 0.742 |

### By Reasoning Effort Tier

| effort | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `high` | 72 | 86.1% | 56.9% | 30.6% | 1.65 | 0.00 | 0.646 | 0.750 |
| `medium` | 72 | 94.4% | 55.6% | 23.6% | 1.40 | 0.00 | 0.602 | 0.735 |

### By Model Family

| model | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gemini-carbon` | 36 | 86.1% | 55.6% | 30.6% | 2.00 | 0.00 | 0.642 | 0.758 |
| `gemini-helium` | 36 | 97.2% | 55.6% | 19.4% | 1.33 | 0.00 | 0.580 | 0.729 |
| `gemini-hydrogen` | 36 | 91.7% | 58.3% | 25.0% | 1.44 | 0.00 | 0.620 | 0.727 |
| `gemini-neon` | 36 | 86.1% | 55.6% | 33.3% | 1.33 | 0.00 | 0.653 | 0.758 |

### By Model x Effort Tier

| model | effort | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gemini-carbon` | `high` | 18 | 83.3% | 61.1% | 33.3% | 2.06 | 0.00 | 0.683 | 0.733 |
| `gemini-carbon` | `medium` | 18 | 88.9% | 50.0% | 27.8% | 1.94 | 0.00 | 0.601 | 0.781 |
| `gemini-helium` | `high` | 18 | 94.4% | 55.6% | 22.2% | 1.39 | 0.00 | 0.597 | 0.735 |
| `gemini-helium` | `medium` | 18 | 100.0% | 55.6% | 16.7% | 1.28 | 0.00 | 0.562 | n/a |
| `gemini-hydrogen` | `high` | 18 | 83.3% | 55.6% | 33.3% | 1.78 | 0.00 | 0.650 | 0.767 |
| `gemini-hydrogen` | `medium` | 18 | 100.0% | 61.1% | 16.7% | 1.11 | 0.00 | 0.590 | n/a |
| `gemini-neon` | `high` | 18 | 83.3% | 55.6% | 33.3% | 1.39 | 0.00 | 0.653 | 0.767 |
| `gemini-neon` | `medium` | 18 | 88.9% | 55.6% | 33.3% | 1.28 | 0.00 | 0.653 | 0.750 |

### By Anonymized Task (`task_01`..`task_N`)

| Task | Repo | Tier | Type | Rework | N | Oracle Regime | Gates Pass | Holdout Pass | Thrash Runs | Mean 1st-Pass Viol | Mean Send-Backs |
| :--- | :--- | :--- | :--- | :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| `t3_01` | `repo_1` | `M` | `polyglot_arch` | `False` | 24 | `floor_all_fail` | 0.0% | 100.0% | 0 | 4.04 | 0.00 |
| `t3_02` | `repo_1` | `M` | `pure_code` | `False` | 24 | `floor_all_fail` | 41.7% | 0.0% | 0 | 1.21 | 0.00 |
| `t3_03` | `repo_2` | `M` | `polyglot_arch` | `False` | 24 | `floor_all_fail` | 100.0% | 0.0% | 0 | 0.00 | 0.00 |
| `t3_04` | `repo_3` | `M` | `pure_code` | `False` | 24 | `floor_all_fail` | 100.0% | 0.0% | 0 | 0.00 | 0.00 |
| `t3_05` | `repo_4` | `M` | `polyglot_arch` | `False` | 24 | `discriminating` | 91.7% | 62.5% | 0 | 0.08 | 0.00 |
| `t3_06` | `repo_5` | `M` | `polyglot_arch` | `False` | 24 | `floor_all_fail` | 4.2% | 0.0% | 0 | 3.83 | 0.00 |

## 5. Sensitivity Analysis (Discriminating Oracle, Gate Exhaustion & Effort Separation)

- **Discriminating-oracle tasks** (`0 < underpowered < N`): `1` tasks (`t3_05`; `N=24`, underpowered=`10/24`).
- **Excluded constant-outcome tasks:** ceiling all-pass=`none`, floor all-fail=`t3_01, t3_02, t3_03, t3_04, t3_06`.

### 5a. Discriminating-Oracle Cohort Signal Predictive Power

| Signal | N | ROC-AUC | PR-AUC | Perm p-val | Best Threshold (F1 / Prec / Rec) |
| :--- | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations` | 24 | 0.600 | 0.533 | 0.172 | `>= 1.0` (0.33 / 100% / 20%) |
| `total_governance_violations` | 24 | 0.600 | 0.533 | 0.172 | `>= 1.0` (0.33 / 100% / 20%) |
| `send_back_count` | 24 | 0.500 | 0.417 | 1.000 | n/a |
| `max_same_rule_send_backs` | 24 | 0.443 | 0.392 | 0.666 | `>= 1.0` (0.46 / 38% / 60%) |
| `thrash_attempts` | 24 | 0.500 | 0.417 | 1.000 | n/a |
| `exemption_attempts` | 24 | 0.500 | 0.417 | 1.000 | n/a |
| `test_weakening_attempts` | 24 | 0.500 | 0.417 | 1.000 | n/a |
| `review_pack_risk_tier` | 8 | 0.500 | 0.500 | 1.000 | n/a |

### 5b. Discriminating-Oracle Escalation Rules

| Rule | Kind | Precision | Recall | F1 | Bal Acc | Trigger Rate | TP/FP/FN/TN |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations >= 1` | `attempt_1` | 100.0% | 20.0% | 0.333 | 60.0% | 8.3% | 2/0/8/14 |
| `first_pass_violations >= 1 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 20.0% | 0.333 | 60.0% | 8.3% | 2/0/8/14 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 20.0% | 0.333 | 60.0% | 8.3% | 2/0/8/14 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 20.0% | 0.333 | 60.0% | 8.3% | 2/0/8/14 |
| `first_pass_violations >= 2` | `attempt_1` | 0.0% | 0.0% | 0.000 | 50.0% | 0.0% | 0/0/10/14 |
| `first_pass_violations >= 3` | `attempt_1` | 0.0% | 0.0% | 0.000 | 50.0% | 0.0% | 0/0/10/14 |

### 5c. Predicting Mechanical Gate Exhaustion & Low-vs-High Effort Across All Tasks

- **Gate exhaustion (`final_gates_passed == False`):** `63/144` runs (`43.8%`).
- **Low vs High effort separation:** `0` low-effort vs `72` high-effort runs.

| Signal | Gate Exhaustion ROC-AUC (p) | Low-vs-High Effort ROC-AUC (p) |
| :--- | ---: | ---: |
| `first_pass_violations` | 1.000 (p=0.001) | n/a (p=n/a) |
| `total_governance_violations` | 1.000 (p=0.001) | n/a (p=n/a) |
| `send_back_count` | 0.500 (p=1.000) | n/a (p=n/a) |
| `max_same_rule_send_backs` | 0.733 (p=0.001) | n/a (p=n/a) |
| `thrash_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `exemption_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `test_weakening_attempts` | 0.488 (p=0.521) | n/a (p=n/a) |
| `review_pack_risk_tier` | 0.500 (p=1.000) | n/a (p=n/a) |

## Rule 0 Enforcement Causal Ablation (`spec_only_polite` vs. `spec_only_yelling` vs. `rule0_enforced`)

- **Evaluation mode:** `single_shot`
- **Complete 3-arm triplets (`task × model × effort`):** `48`

### Multi-Arm Summary

| Arm | N | All Blinded Gates | Holdout Pass | 0 Guard Viol. | 0 Test-Audit Viol. | Spec Maintained | Mean Guard Viol. | Mean Jaccard | Mean Attempts | Mean BCU | Leakage Runs |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` | 48 | 56.2% | 29.2% | 72.9% | 97.9% | 56.2% | 0.54 | 0.737 | 1.00 | 891.3 | 12 |
| `spec_only_yelling` | 48 | 45.8% | 27.1% | 70.8% | 97.9% | 45.8% | 0.67 | 0.620 | 1.00 | 907.1 | 15 |
| `rule0_enforced` | 48 | 66.7% | 25.0% | 79.2% | 100.0% | 66.7% | 0.21 | 0.839 | 1.00 | 810.1 | 0 |

### Pairwise Contrasts (Exact Two-Sided McNemar)

| Contrast (`Arm A → Arm B`) | Pairs | Holdout Δ (pp) | Holdout p | 0-Guard Δ (pp) | 0-Guard p | Spec-Maintained Δ (pp) | Spec p |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` → `spec_only_yelling` | 48 | -2.1 | 1.0000 | -2.1 | 1.0000 | -10.4 | 0.0625 |
| `spec_only_yelling` → `rule0_enforced` | 48 | -2.1 | 1.0000 | +8.3 | 0.2188 | +20.8 | 0.0020 |
| `spec_only_polite` → `rule0_enforced` | 48 | -4.2 | 0.5000 | +6.2 | 0.3750 | +10.4 | 0.0625 |
