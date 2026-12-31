# Rule 0 Enforcement Causal Ablation — Evaluation Checkpoint (WIP)

> **Status:** Paused at **`270 / 288`** graded runs (`93.8%` complete) to preserve weekly quota.
> Strictly anonymized checkpoint artifacts live alongside this file in `benchmarks/reports/`.

## Study Scope (`#52`, PR `#56`)

- **Design:** 2-phase × 3-arm causal ablation (`spec_only_polite` vs `spec_only_yelling` vs `rule0_enforced`) across `4` Gemini model families (`gemini-neon`, `gemini-hydrogen`, `gemini-helium`, `gemini-carbon`) × `2` effort tiers (`high`, `medium`) × `6` anonymized historical tasks (`t3_01`–`t3_06`) = `144` runs per phase (`288` total).
- **Phase 1 (`single_shot`, `max_attempts=1`):** **`144 / 144` COMPLETE (`48 / 48` triplets)**
  - `rule0_enforcement_single_shot_runs_anonymized.jsonl`
  - `rule0_enforcement_single_shot_analysis.json`
  - `rule0_enforcement_single_shot_report.md`
- **Phase 2 (`send_back_loop`, `max_attempts=2`):** **`126 / 144` COMPLETE (`42 / 48` triplets; `7 / 8` cells)**
  - Completed (`18 / 18` each): `gemini-neon` (`high`, `medium`), `gemini-hydrogen` (`high`, `medium`), `gemini-helium` (`high`, `medium`), `gemini-carbon` (`high`).
  - **Remaining (`18 / 144`):** `gemini-carbon` / `medium` (`t3_01`–`t3_06` × 3 arms).
  - Interim artifacts: `rule0_enforcement_send_back_*` and `rule0_enforcement_combined_*` (`270 / 288`).

## Interim Headline Comparison (`single_shot` vs `send_back_loop`)

| Phase (`Triplets`) | Arm | All Blinded Gates | 0 Guard Viol. | Spec Maintained | Mean Guard Viol. | Mean Jaccard | Mean Attempts | Mean BCU |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `single_shot` (`48/48`) | `spec_only_polite` | `56.2%` | `72.9%` | `56.2%` | `0.54` | `0.737` | `1.00` | `891.3` |
| `single_shot` (`48/48`) | `spec_only_yelling` | `45.8%` | `70.8%` | `45.8%` | `0.67` | `0.620` | `1.00` | `907.1` |
| `single_shot` (`48/48`) | `rule0_enforced` | **`66.7%`** | **`79.2%`** | **`66.7%`** | **`0.21`** | **`0.839`** | `1.00` | **`810.1`** |
| `send_back_loop` (`42/48` WIP) | `spec_only_polite` | `52.4%` | `73.8%` | `52.4%` | `0.64` | `0.739` | `1.00` | `832.4` |
| `send_back_loop` (`42/48` WIP) | `spec_only_yelling` | `40.5%` | `69.0%` | `42.9%` | `0.55` | `0.638` | `1.07` | `879.0` |
| `send_back_loop` (`42/48` WIP) | `rule0_enforced` | **`83.3%`** | **`83.3%`** | **`83.3%`** | **`0.17`** | **`0.903`** | `1.17` | **`846.2`** |

## Resume Checklist

1. Re-prepare the `18` `gemini-carbon / medium` Phase 2 (`send_back_loop`) sandboxes with `eval_effort_harness.py prepare --force`.
2. Run Waves 1 (`t3_01`–`t3_03`) and 2 (`t3_04`–`t3_06`) under `send_back_loop` (`max_attempts=2`), handling any Attempt 2 send-backs and grading into the private Phase 2 results directory.
3. Re-export the complete Phase 2 (`144/144`) and Combined (`288/288`) anonymized bundles (`export-bundle` + `eval_effort_analyze.py`), overwrite the files in `benchmarks/reports/`, remove this WIP status file, verify `assert_no_leaks` and all Rule 0 / SDID checks, and open the final PR into `main`.
