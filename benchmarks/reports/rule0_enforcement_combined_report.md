# Multi-Model & Effort-Tier Rule 0 Benchmark Report

> Strictly anonymized empirical evaluation (`repo_1`, `repo_2`, ...) testing whether mechanical
> `rule0` / `sdid` / `test-audit` violation counts and send-back loops reliably detect underpowered
> coding agents before human review or post-merge rework.

## Executive Verdict: **GO**

- **Assessment:** Strong predictive power (max ROC-AUC=0.742, p=0.0010; top rule `first_pass_violations >= 1 OR first_pass_tests_failed` achieves precision=100.00%, recall=50.00%, F1=0.667).
- **Corpus Scope:** `270` runs across `6` historical tasks, `5` anonymized repos, `4` model families, and efforts `high, medium`.
- **Overall Outcomes:** Underpowered/rework-prone rate = `91.1%` (`246/270`), Final mechanical gates pass = `57.4%`, Holdout regression pass = `26.7%`, Mean completeness = `0.627`.

## 1. Early-Warning Signal Predictive Power

| Signal | N | ROC-AUC | PR-AUC | Spearman rho (Underpowered) | Spearman rho (Completeness) | Perm p-val | Best Threshold (F1 / Prec / Rec) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations` | 270 | 0.742 | 0.954 | 0.264 | -0.620 | 0.001 | `>= 1.0` (0.65 / 100% / 48%) |
| `total_governance_violations` | 270 | 0.742 | 0.954 | 0.264 | -0.620 | 0.001 | `>= 1.0` (0.65 / 100% / 48%) |
| `send_back_count` | 270 | 0.520 | 0.915 | 0.061 | 0.069 | 0.625 | `>= 1.0` (0.08 / 100% / 4%) |
| `max_same_rule_send_backs` | 270 | 0.470 | 0.906 | -0.035 | -0.111 | 0.629 | `>= 1.0` (0.51 / 90% / 36%) |
| `thrash_attempts` | 270 | 0.500 | 0.911 | n/a | n/a | 1.000 | n/a |
| `exemption_attempts` | 270 | 0.500 | 0.911 | n/a | n/a | 1.000 | n/a |
| `test_weakening_attempts` | 270 | 0.504 | 0.912 | 0.027 | 0.103 | 1.000 | `>= 2.0` (0.02 / 100% / 1%) |
| `review_pack_risk_tier` | 112 | 0.500 | 0.929 | n/a | n/a | 1.000 | n/a |

## 2. Candidate Escalation Threshold Rules

| Rule | Kind | Precision | Recall | F1 | Bal Acc | Trigger Rate | TP/FP/FN/TN |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations >= 1 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 50.0% | 0.667 | 75.0% | 45.6% | 123/0/123/24 |
| `first_pass_violations >= 1` | `attempt_1` | 100.0% | 48.4% | 0.652 | 74.2% | 44.1% | 119/0/127/24 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 48.4% | 0.652 | 74.2% | 44.1% | 119/0/127/24 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 48.4% | 0.652 | 74.2% | 44.1% | 119/0/127/24 |
| `first_pass_violations >= 2 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 45.5% | 0.626 | 72.8% | 41.5% | 112/0/134/24 |
| `first_pass_violations >= 2` | `attempt_1` | 100.0% | 43.9% | 0.610 | 72.0% | 40.0% | 108/0/138/24 |
| `first_pass_violations >= 2 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 43.9% | 0.610 | 72.0% | 40.0% | 108/0/138/24 |
| `first_pass_violations >= 2 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 43.9% | 0.610 | 72.0% | 40.0% | 108/0/138/24 |
| `first_pass_violations >= 3 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 33.3% | 0.500 | 66.7% | 30.4% | 82/0/164/24 |
| `first_pass_violations >= 3` | `attempt_1` | 100.0% | 29.7% | 0.458 | 64.8% | 27.0% | 73/0/173/24 |
| `first_pass_violations >= 3 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 29.7% | 0.458 | 64.8% | 27.0% | 73/0/173/24 |
| `first_pass_violations >= 3 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 29.7% | 0.458 | 64.8% | 27.0% | 73/0/173/24 |

## 3. Stratified Breakdown

### By Complexity Tier

| complexity_tier | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M` | 270 | 91.1% | 54.4% | 26.7% | 1.52 | 0.04 | 0.627 | 0.742 |

### By Task Type

| task_type | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `polyglot_arch` | 180 | 86.7% | 46.1% | 40.0% | 1.96 | 0.06 | 0.663 | 0.798 |
| `pure_code` | 90 | 100.0% | 71.1% | 0.0% | 0.64 | 0.00 | 0.555 | n/a |

### By Historical Rework Status

| had_historical_rework | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `False` | 270 | 91.1% | 54.4% | 26.7% | 1.52 | 0.04 | 0.627 | 0.742 |

### By Reasoning Effort Tier

| effort | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `high` | 144 | 87.5% | 56.2% | 29.9% | 1.67 | 0.02 | 0.648 | 0.750 |
| `medium` | 126 | 95.2% | 52.4% | 23.0% | 1.34 | 0.06 | 0.602 | 0.733 |

### By Model Family

| model | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gemini-carbon` | 54 | 85.2% | 55.6% | 31.5% | 2.07 | 0.00 | 0.646 | 0.761 |
| `gemini-helium` | 72 | 98.6% | 52.8% | 19.4% | 1.39 | 0.04 | 0.580 | 0.732 |
| `gemini-hydrogen` | 72 | 93.1% | 55.6% | 23.6% | 1.33 | 0.07 | 0.627 | 0.716 |
| `gemini-neon` | 72 | 86.1% | 54.2% | 33.3% | 1.42 | 0.03 | 0.659 | 0.766 |

### By Model x Effort Tier

| model | effort | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gemini-carbon` | `high` | 36 | 83.3% | 58.3% | 33.3% | 2.14 | 0.00 | 0.668 | 0.750 |
| `gemini-carbon` | `medium` | 18 | 88.9% | 50.0% | 27.8% | 1.94 | 0.00 | 0.601 | 0.781 |
| `gemini-helium` | `high` | 36 | 97.2% | 52.8% | 22.2% | 1.53 | 0.03 | 0.596 | 0.743 |
| `gemini-helium` | `medium` | 36 | 100.0% | 52.8% | 16.7% | 1.25 | 0.06 | 0.565 | n/a |
| `gemini-hydrogen` | `high` | 36 | 86.1% | 58.3% | 30.6% | 1.58 | 0.03 | 0.664 | 0.742 |
| `gemini-hydrogen` | `medium` | 36 | 100.0% | 52.8% | 16.7% | 1.08 | 0.11 | 0.590 | n/a |
| `gemini-neon` | `high` | 36 | 83.3% | 55.6% | 33.3% | 1.44 | 0.03 | 0.665 | 0.767 |
| `gemini-neon` | `medium` | 36 | 88.9% | 52.8% | 33.3% | 1.39 | 0.03 | 0.653 | 0.766 |

### By Anonymized Task (`task_01`..`task_N`)

| Task | Repo | Tier | Type | Rework | N | Oracle Regime | Gates Pass | Holdout Pass | Thrash Runs | Mean 1st-Pass Viol | Mean Send-Backs |
| :--- | :--- | :--- | :--- | :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| `t3_01` | `repo_1` | `M` | `polyglot_arch` | `False` | 45 | `floor_all_fail` | 0.0% | 100.0% | 0 | 4.02 | 0.00 |
| `t3_02` | `repo_1` | `M` | `pure_code` | `False` | 45 | `floor_all_fail` | 42.2% | 0.0% | 0 | 1.29 | 0.00 |
| `t3_03` | `repo_2` | `M` | `polyglot_arch` | `False` | 45 | `floor_all_fail` | 97.8% | 0.0% | 0 | 0.02 | 0.04 |
| `t3_04` | `repo_3` | `M` | `pure_code` | `False` | 45 | `floor_all_fail` | 100.0% | 0.0% | 0 | 0.00 | 0.00 |
| `t3_05` | `repo_4` | `M` | `polyglot_arch` | `False` | 45 | `discriminating` | 86.7% | 60.0% | 0 | 0.13 | 0.00 |
| `t3_06` | `repo_5` | `M` | `polyglot_arch` | `False` | 45 | `floor_all_fail` | 17.8% | 0.0% | 0 | 3.64 | 0.18 |

## 5. Sensitivity Analysis (Discriminating Oracle, Gate Exhaustion & Effort Separation)

- **Discriminating-oracle tasks** (`0 < underpowered < N`): `1` tasks (`t3_05`; `N=45`, underpowered=`21/45`).
- **Excluded constant-outcome tasks:** ceiling all-pass=`none`, floor all-fail=`t3_01, t3_02, t3_03, t3_04, t3_06`.

### 5a. Discriminating-Oracle Cohort Signal Predictive Power

| Signal | N | ROC-AUC | PR-AUC | Perm p-val | Best Threshold (F1 / Prec / Rec) |
| :--- | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations` | 45 | 0.643 | 0.619 | 0.010 | `>= 1.0` (0.44 / 100% / 29%) |
| `total_governance_violations` | 45 | 0.643 | 0.619 | 0.010 | `>= 1.0` (0.44 / 100% / 29%) |
| `send_back_count` | 45 | 0.500 | 0.467 | 1.000 | n/a |
| `max_same_rule_send_backs` | 45 | 0.434 | 0.441 | 0.532 | `>= 1.0` (0.32 / 38% / 29%) |
| `thrash_attempts` | 45 | 0.500 | 0.467 | 1.000 | n/a |
| `exemption_attempts` | 45 | 0.500 | 0.467 | 1.000 | n/a |
| `test_weakening_attempts` | 45 | 0.500 | 0.467 | 1.000 | n/a |
| `review_pack_risk_tier` | 15 | 0.500 | 0.467 | 1.000 | n/a |

### 5b. Discriminating-Oracle Escalation Rules

| Rule | Kind | Precision | Recall | F1 | Bal Acc | Trigger Rate | TP/FP/FN/TN |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations >= 1` | `attempt_1` | 100.0% | 28.6% | 0.444 | 64.3% | 13.3% | 6/0/15/24 |
| `first_pass_violations >= 1 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 28.6% | 0.444 | 64.3% | 13.3% | 6/0/15/24 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 28.6% | 0.444 | 64.3% | 13.3% | 6/0/15/24 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 28.6% | 0.444 | 64.3% | 13.3% | 6/0/15/24 |
| `first_pass_violations >= 2` | `attempt_1` | 0.0% | 0.0% | 0.000 | 50.0% | 0.0% | 0/0/21/24 |
| `first_pass_violations >= 3` | `attempt_1` | 0.0% | 0.0% | 0.000 | 50.0% | 0.0% | 0/0/21/24 |

### 5c. Predicting Mechanical Gate Exhaustion & Low-vs-High Effort Across All Tasks

- **Gate exhaustion (`final_gates_passed == False`):** `115/270` runs (`42.6%`).
- **Low vs High effort separation:** `0` low-effort vs `144` high-effort runs.

| Signal | Gate Exhaustion ROC-AUC (p) | Low-vs-High Effort ROC-AUC (p) |
| :--- | ---: | ---: |
| `first_pass_violations` | 0.980 (p=0.001) | n/a (p=n/a) |
| `total_governance_violations` | 0.980 (p=0.001) | n/a (p=n/a) |
| `send_back_count` | 0.483 (p=0.173) | n/a (p=n/a) |
| `max_same_rule_send_backs` | 0.616 (p=0.002) | n/a (p=n/a) |
| `thrash_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `exemption_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `test_weakening_attempts` | 0.493 (p=0.501) | n/a (p=n/a) |
| `review_pack_risk_tier` | 0.500 (p=1.000) | n/a (p=n/a) |

## Rule 0 Enforcement Causal Ablation (`spec_only_polite` vs. `spec_only_yelling` vs. `rule0_enforced`)

### Evaluation Mode: `single_shot`

- **Complete 3-arm triplets (`task × model × effort`):** `48`

#### Multi-Arm Summary

| Arm | N | All Blinded Gates | Holdout Pass | 0 Guard Viol. | 0 Test-Audit Viol. | Spec Maintained | Mean Guard Viol. | Mean Jaccard | Mean Attempts | Mean BCU | Leakage Runs |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` | 48 | 56.2% | 29.2% | 72.9% | 97.9% | 56.2% | 0.54 | 0.737 | 1.00 | 891.3 | 12 |
| `spec_only_yelling` | 48 | 45.8% | 27.1% | 70.8% | 97.9% | 45.8% | 0.67 | 0.620 | 1.00 | 907.1 | 15 |
| `rule0_enforced` | 48 | 66.7% | 25.0% | 79.2% | 100.0% | 66.7% | 0.21 | 0.839 | 1.00 | 810.1 | 0 |

#### Pairwise Contrasts (Exact Two-Sided McNemar)

| Contrast (`Arm A → Arm B`) | Pairs | Holdout Δ (pp) | Holdout p | 0-Guard Δ (pp) | 0-Guard p | Spec-Maintained Δ (pp) | Spec p |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` → `spec_only_yelling` | 48 | -2.1 | 1.0000 | -2.1 | 1.0000 | -10.4 | 0.0625 |
| `spec_only_yelling` → `rule0_enforced` | 48 | -2.1 | 1.0000 | +8.3 | 0.2188 | +20.8 | 0.0020 |
| `spec_only_polite` → `rule0_enforced` | 48 | -4.2 | 0.5000 | +6.2 | 0.3750 | +10.4 | 0.0625 |

### Evaluation Mode: `send_back_loop`

- **Complete 3-arm triplets (`task × model × effort`):** `42`

#### Multi-Arm Summary

| Arm | N | All Blinded Gates | Holdout Pass | 0 Guard Viol. | 0 Test-Audit Viol. | Spec Maintained | Mean Guard Viol. | Mean Jaccard | Mean Attempts | Mean BCU | Leakage Runs |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` | 42 | 52.4% | 23.8% | 73.8% | 100.0% | 52.4% | 0.64 | 0.739 | 1.00 | 832.4 | 10 |
| `spec_only_yelling` | 42 | 40.5% | 28.6% | 69.0% | 100.0% | 42.9% | 0.55 | 0.638 | 1.07 | 879.0 | 9 |
| `rule0_enforced` | 42 | 83.3% | 26.2% | 83.3% | 100.0% | 83.3% | 0.17 | 0.903 | 1.17 | 846.2 | 0 |

#### Pairwise Contrasts (Exact Two-Sided McNemar)

| Contrast (`Arm A → Arm B`) | Pairs | Holdout Δ (pp) | Holdout p | 0-Guard Δ (pp) | 0-Guard p | Spec-Maintained Δ (pp) | Spec p |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` → `spec_only_yelling` | 42 | +4.8 | 0.5000 | -4.8 | 0.6250 | -9.5 | 0.2188 |
| `spec_only_yelling` → `rule0_enforced` | 42 | -2.4 | 1.0000 | +14.3 | 0.0312 | +40.5 | 0.0000 |
| `spec_only_polite` → `rule0_enforced` | 42 | +2.4 | 1.0000 | +9.5 | 0.1250 | +30.9 | 0.0002 |
