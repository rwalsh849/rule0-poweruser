# Multi-Model & Effort-Tier Rule 0 Benchmark Report

> Strictly anonymized empirical evaluation (`repo_1`, `repo_2`, ...) testing whether mechanical
> `rule0` / `sdid` / `test-audit` violation counts and send-back loops reliably detect underpowered
> coding agents before human review or post-merge rework.

## Executive Verdict: **GO**

- **Assessment:** Strong predictive power (max ROC-AUC=0.741, p=0.0110; top rule `first_pass_violations >= 1 OR first_pass_tests_failed` achieves precision=100.00%, recall=51.72%, F1=0.682).
- **Corpus Scope:** `126` runs across `6` historical tasks, `5` anonymized repos, `4` model families, and efforts `high, medium`.
- **Overall Outcomes:** Underpowered/rework-prone rate = `92.1%` (`116/126`), Final mechanical gates pass = `58.7%`, Holdout regression pass = `26.2%`, Mean completeness = `0.631`.

## 1. Early-Warning Signal Predictive Power

| Signal | N | ROC-AUC | PR-AUC | Spearman rho (Underpowered) | Spearman rho (Completeness) | Perm p-val | Best Threshold (F1 / Prec / Rec) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations` | 126 | 0.741 | 0.959 | 0.250 | -0.568 | 0.011 | `>= 1.0` (0.65 / 100% / 48%) |
| `total_governance_violations` | 126 | 0.741 | 0.959 | 0.250 | -0.568 | 0.011 | `>= 1.0` (0.65 / 100% / 48%) |
| `send_back_count` | 126 | 0.543 | 0.927 | 0.086 | 0.104 | 0.619 | `>= 1.0` (0.16 / 100% / 9%) |
| `max_same_rule_send_backs` | 126 | 0.543 | 0.927 | 0.086 | 0.104 | 0.619 | `>= 1.0` (0.16 / 100% / 9%) |
| `thrash_attempts` | 126 | 0.500 | 0.921 | n/a | n/a | 1.000 | n/a |
| `exemption_attempts` | 126 | 0.500 | 0.921 | n/a | n/a | 1.000 | n/a |
| `test_weakening_attempts` | 126 | 0.500 | 0.921 | n/a | n/a | 1.000 | n/a |
| `review_pack_risk_tier` | 56 | 0.500 | 0.929 | n/a | n/a | 1.000 | n/a |

## 2. Candidate Escalation Threshold Rules

| Rule | Kind | Precision | Recall | F1 | Bal Acc | Trigger Rate | TP/FP/FN/TN |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations >= 1 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 51.7% | 0.682 | 75.9% | 47.6% | 60/0/56/10 |
| `first_pass_violations >= 1` | `attempt_1` | 100.0% | 48.3% | 0.651 | 74.1% | 44.4% | 56/0/60/10 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 48.3% | 0.651 | 74.1% | 44.4% | 56/0/60/10 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 48.3% | 0.651 | 74.1% | 44.4% | 56/0/60/10 |
| `first_pass_violations >= 2 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 45.7% | 0.627 | 72.8% | 42.1% | 53/0/63/10 |
| `first_pass_violations >= 2` | `attempt_1` | 100.0% | 42.2% | 0.594 | 71.1% | 38.9% | 49/0/67/10 |
| `first_pass_violations >= 2 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 42.2% | 0.594 | 71.1% | 38.9% | 49/0/67/10 |
| `first_pass_violations >= 2 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 42.2% | 0.594 | 71.1% | 38.9% | 49/0/67/10 |
| `first_pass_violations >= 3 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 31.9% | 0.484 | 66.0% | 29.4% | 37/0/79/10 |
| `first_pass_violations >= 3` | `attempt_1` | 100.0% | 28.4% | 0.443 | 64.2% | 26.2% | 33/0/83/10 |
| `first_pass_violations >= 3 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 28.4% | 0.443 | 64.2% | 26.2% | 33/0/83/10 |
| `first_pass_violations >= 3 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 28.4% | 0.443 | 64.2% | 26.2% | 33/0/83/10 |

## 3. Stratified Breakdown

### By Complexity Tier

| complexity_tier | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M` | 126 | 92.1% | 52.4% | 26.2% | 1.51 | 0.08 | 0.631 | 0.741 |

### By Task Type

| task_type | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `polyglot_arch` | 84 | 88.1% | 42.9% | 39.3% | 1.92 | 0.12 | 0.668 | 0.797 |
| `pure_code` | 42 | 100.0% | 71.4% | 0.0% | 0.69 | 0.00 | 0.555 | n/a |

### By Historical Rework Status

| had_historical_rework | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `False` | 126 | 92.1% | 52.4% | 26.2% | 1.51 | 0.08 | 0.631 | 0.741 |

### By Reasoning Effort Tier

| effort | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `high` | 72 | 88.9% | 55.6% | 29.2% | 1.69 | 0.04 | 0.651 | 0.750 |
| `medium` | 54 | 96.3% | 48.1% | 22.2% | 1.26 | 0.13 | 0.603 | 0.731 |

### By Model Family

| model | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gemini-carbon` | 18 | 83.3% | 55.6% | 33.3% | 2.22 | 0.00 | 0.653 | 0.767 |
| `gemini-helium` | 36 | 100.0% | 50.0% | 19.4% | 1.44 | 0.08 | 0.581 | n/a |
| `gemini-hydrogen` | 36 | 94.4% | 52.8% | 22.2% | 1.22 | 0.14 | 0.634 | 0.706 |
| `gemini-neon` | 36 | 86.1% | 52.8% | 33.3% | 1.50 | 0.06 | 0.665 | 0.774 |

### By Model x Effort Tier

| model | effort | N | Underpowered | 1st-Pass Green | Holdout Pass | Mean 1st-Pass Viol | Mean Send-Backs | Mean Completeness | AUC (Viol) |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `gemini-carbon` | `high` | 18 | 83.3% | 55.6% | 33.3% | 2.22 | 0.00 | 0.653 | 0.767 |
| `gemini-helium` | `high` | 18 | 100.0% | 50.0% | 22.2% | 1.67 | 0.06 | 0.595 | n/a |
| `gemini-helium` | `medium` | 18 | 100.0% | 50.0% | 16.7% | 1.22 | 0.11 | 0.567 | n/a |
| `gemini-hydrogen` | `high` | 18 | 88.9% | 61.1% | 27.8% | 1.39 | 0.06 | 0.678 | 0.719 |
| `gemini-hydrogen` | `medium` | 18 | 100.0% | 44.4% | 16.7% | 1.06 | 0.22 | 0.590 | n/a |
| `gemini-neon` | `high` | 18 | 83.3% | 55.6% | 33.3% | 1.50 | 0.06 | 0.678 | 0.767 |
| `gemini-neon` | `medium` | 18 | 88.9% | 50.0% | 33.3% | 1.50 | 0.06 | 0.653 | 0.781 |

### By Anonymized Task (`task_01`..`task_N`)

| Task | Repo | Tier | Type | Rework | N | Oracle Regime | Gates Pass | Holdout Pass | Thrash Runs | Mean 1st-Pass Viol | Mean Send-Backs |
| :--- | :--- | :--- | :--- | :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: |
| `t3_01` | `repo_1` | `M` | `polyglot_arch` | `False` | 21 | `floor_all_fail` | 0.0% | 100.0% | 0 | 4.00 | 0.00 |
| `t3_02` | `repo_1` | `M` | `pure_code` | `False` | 21 | `floor_all_fail` | 42.9% | 0.0% | 0 | 1.38 | 0.00 |
| `t3_03` | `repo_2` | `M` | `polyglot_arch` | `False` | 21 | `floor_all_fail` | 95.2% | 0.0% | 0 | 0.05 | 0.10 |
| `t3_04` | `repo_3` | `M` | `pure_code` | `False` | 21 | `floor_all_fail` | 100.0% | 0.0% | 0 | 0.00 | 0.00 |
| `t3_05` | `repo_4` | `M` | `polyglot_arch` | `False` | 21 | `discriminating` | 81.0% | 57.1% | 0 | 0.19 | 0.00 |
| `t3_06` | `repo_5` | `M` | `polyglot_arch` | `False` | 21 | `floor_all_fail` | 33.3% | 0.0% | 0 | 3.43 | 0.38 |

## 5. Sensitivity Analysis (Discriminating Oracle, Gate Exhaustion & Effort Separation)

- **Discriminating-oracle tasks** (`0 < underpowered < N`): `1` tasks (`t3_05`; `N=21`, underpowered=`11/21`).
- **Excluded constant-outcome tasks:** ceiling all-pass=`none`, floor all-fail=`t3_01, t3_02, t3_03, t3_04, t3_06`.

### 5a. Discriminating-Oracle Cohort Signal Predictive Power

| Signal | N | ROC-AUC | PR-AUC | Perm p-val | Best Threshold (F1 / Prec / Rec) |
| :--- | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations` | 21 | 0.682 | 0.697 | 0.085 | `>= 1.0` (0.53 / 100% / 36%) |
| `total_governance_violations` | 21 | 0.682 | 0.697 | 0.085 | `>= 1.0` (0.53 / 100% / 36%) |
| `send_back_count` | 21 | 0.500 | 0.524 | 1.000 | n/a |
| `max_same_rule_send_backs` | 21 | 0.500 | 0.524 | 1.000 | n/a |
| `thrash_attempts` | 21 | 0.500 | 0.524 | 1.000 | n/a |
| `exemption_attempts` | 21 | 0.500 | 0.524 | 1.000 | n/a |
| `test_weakening_attempts` | 21 | 0.500 | 0.524 | 1.000 | n/a |
| `review_pack_risk_tier` | 7 | 0.500 | 0.429 | 1.000 | n/a |

### 5b. Discriminating-Oracle Escalation Rules

| Rule | Kind | Precision | Recall | F1 | Bal Acc | Trigger Rate | TP/FP/FN/TN |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| `first_pass_violations >= 1` | `attempt_1` | 100.0% | 36.4% | 0.533 | 68.2% | 19.1% | 4/0/7/10 |
| `first_pass_violations >= 1 OR first_pass_tests_failed` | `attempt_1` | 100.0% | 36.4% | 0.533 | 68.2% | 19.1% | 4/0/7/10 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 2` | `composite` | 100.0% | 36.4% | 0.533 | 68.2% | 19.1% | 4/0/7/10 |
| `first_pass_violations >= 1 OR same_rule_send_backs >= 3` | `composite` | 100.0% | 36.4% | 0.533 | 68.2% | 19.1% | 4/0/7/10 |
| `first_pass_violations >= 2` | `attempt_1` | 0.0% | 0.0% | 0.000 | 50.0% | 0.0% | 0/0/11/10 |
| `first_pass_violations >= 3` | `attempt_1` | 0.0% | 0.0% | 0.000 | 50.0% | 0.0% | 0/0/11/10 |

### 5c. Predicting Mechanical Gate Exhaustion & Low-vs-High Effort Across All Tasks

- **Gate exhaustion (`final_gates_passed == False`):** `52/126` runs (`41.3%`).
- **Low vs High effort separation:** `0` low-effort vs `72` high-effort runs.

| Signal | Gate Exhaustion ROC-AUC (p) | Low-vs-High Effort ROC-AUC (p) |
| :--- | ---: | ---: |
| `first_pass_violations` | 0.955 (p=0.001) | n/a (p=n/a) |
| `total_governance_violations` | 0.955 (p=0.001) | n/a (p=n/a) |
| `send_back_count` | 0.465 (p=0.194) | n/a (p=n/a) |
| `max_same_rule_send_backs` | 0.465 (p=0.194) | n/a (p=n/a) |
| `thrash_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `exemption_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `test_weakening_attempts` | 0.500 (p=1.000) | n/a (p=n/a) |
| `review_pack_risk_tier` | 0.500 (p=1.000) | n/a (p=n/a) |

## Rule 0 Enforcement Causal Ablation (`spec_only_polite` vs. `spec_only_yelling` vs. `rule0_enforced`)

- **Evaluation mode:** `send_back_loop`
- **Complete 3-arm triplets (`task × model × effort`):** `42`

### Multi-Arm Summary

| Arm | N | All Blinded Gates | Holdout Pass | 0 Guard Viol. | 0 Test-Audit Viol. | Spec Maintained | Mean Guard Viol. | Mean Jaccard | Mean Attempts | Mean BCU | Leakage Runs |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` | 42 | 52.4% | 23.8% | 73.8% | 100.0% | 52.4% | 0.64 | 0.739 | 1.00 | 832.4 | 10 |
| `spec_only_yelling` | 42 | 40.5% | 28.6% | 69.0% | 100.0% | 42.9% | 0.55 | 0.638 | 1.07 | 879.0 | 9 |
| `rule0_enforced` | 42 | 83.3% | 26.2% | 83.3% | 100.0% | 83.3% | 0.17 | 0.903 | 1.17 | 846.2 | 0 |

### Pairwise Contrasts (Exact Two-Sided McNemar)

| Contrast (`Arm A → Arm B`) | Pairs | Holdout Δ (pp) | Holdout p | 0-Guard Δ (pp) | 0-Guard p | Spec-Maintained Δ (pp) | Spec p |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `spec_only_polite` → `spec_only_yelling` | 42 | +4.8 | 0.5000 | -4.8 | 0.6250 | -9.5 | 0.2188 |
| `spec_only_yelling` → `rule0_enforced` | 42 | -2.4 | 1.0000 | +14.3 | 0.0312 | +40.5 | 0.0000 |
| `spec_only_polite` → `rule0_enforced` | 42 | +2.4 | 1.0000 | +9.5 | 0.1250 | +30.9 | 0.0002 |
