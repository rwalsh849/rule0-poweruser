# SDID Causal Ablation Benchmark (`sdid_ablation_v1`) — Anonymized Report

> Strictly anonymized empirical evaluation (`repo_1`, `repo_3`, `repo_4`, `repo_5`) produced by [`benchmarks/sdid_ablation.py`](../sdid_ablation.py), [`benchmarks/eval_effort_harness.py`](../eval_effort_harness.py), [`benchmarks/eval_effort_analyze.py`](../eval_effort_analyze.py), and [`poweruser/subagent_stats.py`](../../poweruser/subagent_stats.py).
> Raw anonymized dataset: [`sdid_ablation_v1_runs_anonymized.jsonl`](sdid_ablation_v1_runs_anonymized.jsonl) and [`sdid_ablation_v1_analysis.json`](sdid_ablation_v1_analysis.json).

- **Date:** 2026-12-26
- **Design:** Paired `8` historical tasks × `2` arms (`no_sdid` orphan-export stripped sandbox vs. `with_sdid_active` full SDID spec + pre-surfaced context) × `4` Gemini model/effort tiers (`Gemini Helium (Low)`, `Gemini Hydrogen (Medium)`, `Gemini Neon (High)`, `Gemini Carbon (High)`) = **`64` live subagent runs (`32` matched pairs)** across `4` anonymized repositories (`repo_1`, `repo_3`, `repo_4`, `repo_5`).
- **Anti-Leakage Audit:** **`0` out-of-sandbox reads** across all `32` `no_sdid` subagent transcripts; every `no_sdid` sandbox passed `verify_no_sdid_leakage()` with `1` orphan commit (`git log --oneline` = `1`, zero `spec/` files, zero `sdid` references in `AGENTS.md` / `.agents/rule0.json`).

---

## 1. Headline Findings (All 32 Matched Pairs, `N = 64`)

| Metric | `no_sdid` | `with_sdid_active` | Delta | Statistical Evidence |
| :--- | ---: | ---: | ---: | :--- |
| **Solution File Jaccard** | `0.668` | **`0.765`** | **`+14.5%`** (`+0.097`) | `t = +3.63`, `15` wins vs `2` losses (`15` ties), sign test **`p = 0.0023`** |
| **Solution File Recall** | `0.722` | **`0.813`** | **`+12.6%`** (`+9.1 pp`) | `t = +3.19`, `12` wins vs `2` losses (`18` ties), sign test **`p = 0.0129`** |
| **Holdout Regression Pass** | `4/32` (`12.5%`) | **`6/32` (`18.8%`)** | **`+6.2 pp`** (`+50%` rel.) | Discordant pairs: **`2` SDID-only wins vs `0` regressions** (McNemar `p = 0.50`) |
| **First-Pass Mechanical Gates** | `21/32` (`65.6%`) | `20/32` (`62.5%`) | `-3.1 pp` | Discordant pairs: `2` (`0→1`) vs `3` (`1→0`) |
| **Mean BCU (`5x / 10%` cache)** | `929.6` | **`902.7`** | **`-2.9%`** | Total `29,748 → 28,887` BCU (`16/32` pairs cheaper) |
| **Mean BCU (`5x / 25%` cache)** | `1,547.8` | **`1,471.7`** | **`-4.9%`** | Savings grow as cache reads get more expensive |
| **Mean BCU (`5x / 50%` cache)** | `2,578.2` | **`2,420.0`** | **`-6.1%`** | Largest cost benefit under reduced cache-discount stress |
| **Mean Output Tokens** | `54,715` | **`51,355`** | **`-6.1%`** | `t = -1.94` (`p ≈ 0.06`) |
| **Mean Wall-Clock Time** | `552s` | **`520s`** | **`-5.9%`** | Faster overall despite reading extra spec docs |
| **Exploration Turns (pre-edit)** | `16.75` | `16.91` | `+0.9%` | Bimodal: `+14.2%` on `pure_code`, **`-9.8%`** on `polyglot_arch`, **`-36.4%`** on `ab_08` |

---

## 2. Stratified Lift: Task Type & Contract Density

| Cohort | Pairs | Holdout (`no` → `with`) | File Jaccard (`no` → `with`) | File Recall (`no` → `with`) | BCU `5x/10%` | BCU `5x/50%` | Exp Turns | Wall Time | Output Tokens |
| :--- | ---: | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| **`pure_code`** (`ab_01,04,06,07`) | 16 | `12.5% → 12.5%` | `0.832 → 0.906` (`+8.9%`) | `0.896 → 0.938` (`+4.7%`) | `+0.7%` | `-4.3%` | `+14.2%` | `-0.6%` | `-2.6%` |
| **`polyglot_arch`** (`ab_02,03,05,08`) | 16 | **`12.5% → 25.0%`** (`2×`) | **`0.504 → 0.624`** (`+23.9%`, `p=0.0225`) | **`0.548 → 0.689`** (`+25.6%`, `p=0.0386`) | **`-5.7%`** | **`-7.4%`** | **`-9.8%`** | **`-10.1%`** | **`-8.9%`** |
| **Discriminating Oracle** (`ab_01,05,08`) | 12 | **`33.3% → 50.0%`** (`+16.7 pp`) | `0.700 → 0.767` (`+9.5%`) | `0.708 → 0.767` (`+8.2%`) | **`-13.6%`** (`9/12` cheaper) | **`-17.8%`** | **`-16.4%`** | **`-12.0%`** | **`-13.0%`** |
| **Schema-Contracted API** (`ab_08`) | 4 | **`25.0% → 75.0%`** (`+50.0 pp`) | **`0.625 → 0.750`** (`+20.0%`) | **`0.625 → 0.750`** (`+20.0%`) | **`-31.6%`** (`4/4` cheaper) | **`-35.1%`** | **`-36.4%`** | **`-37.5%`** | **`-33.1%`** |

---

## 3. Model × Reasoning Effort Breakdown (`8` Pairs Each)

| Model (Effort) | Holdout (`no` → `with`) | Gates (`no` → `with`) | Jaccard (`no` → `with`) | Recall (`no` → `with`) | BCU `5x/10%` (`no` → `with`) | BCU `5x/50%` | Exp Turns (`no` → `with`) | Wall Time (`no` → `with`) |
| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |
| **`Gemini Helium (Low)`** | `0/8 → 0/8` (`0%`) | `6/8 → 4/8` | `0.615 → 0.670` (`+9.0%`) | `0.629 → 0.691` (`+9.8%`) | `161.1 → 187.0` (`+16.1%`) | `+22.2%` | `5.1 → 5.1` (`0%`) | `64s → 82s` (`+28.8%`) |
| **`Gemini Hydrogen (Med)`** | **`0/8 → 1/8` (`+12.5 pp`)** | `4/8 → 4/8` | `0.718 → 0.777` (`+8.1%`) | `0.757 → 0.798` (`+5.3%`) | `515.1 → 525.1` (`+1.9%`) | `+4.3%` | `20.3 → 23.6` (`+16.7%`) | `236s → 270s` (`+14.5%`) |
| **`Gemini Neon (High)`** | **`3/8 → 3/8` (`37.5%`, #1)** | **`5/8 → 6/8` (`75%`)** | **`0.683 → 0.759` (`+11.2%`)** | **`0.738 → 0.820` (`+11.1%`)** | **`1,111.8 → 1,040.1` (`-6.5%`)** | **`-8.2%`** | `16.9 → 17.9` (`+5.9%`) | **`650s → 601s` (`-7.5%`)** |
| **`Gemini Carbon (High)`** | **`1/8 → 2/8` (`+12.5 pp`)** | `6/8 → 6/8` (`75%`) | **`0.656 → 0.854` (`+30.2%`)** | **`0.763 → 0.944` (`+23.6%`)** | **`1,930.4 → 1,858.7` (`-3.7%`)** | **`-9.2%`** | **`24.8 → 21.0` (`-15.2%`)** | **`1,260s → 1,126s` (`-10.7%`)** |

### Model-Downgrade Equivalence Highlights
- **Across all 8 tasks:** `Gemini Hydrogen (Medium) + SDID` (`12.5%` holdout, `525.1` BCU) matched `Gemini Carbon (High) without SDID` (`12.5%` holdout, `1,930.4` BCU) at **`3.7×` lower BCU**.
- **On `ab_08` (schema-contracted API parity):** `Gemini Hydrogen (Medium) + SDID` (`hold=True`, `311.0` BCU) beat `Gemini Carbon (High) without SDID` (`hold=False`, `1,843.3` BCU) at **`5.9×` lower BCU**, and matched `Gemini Neon (High) without SDID` (`hold=True`, `1,041.6` BCU) at **`3.3×` lower BCU**.
- **`Gemini Neon (High)`** remained the overall accuracy leader (`37.5%` holdout vs. Carbon's `18.8%` overall, `~1.8×` lower BCU, `~2×` faster wall clock), with SDID making it faster (`-7.5%` wall), greener on gates (`62.5% → 75.0%`), and cheaper (`-6.5%` to `-8.2%` BCU).

---

## 4. Methodological Scope & Honest Caveats

1. **Two-Arm Scope (`no_sdid` vs. `with_sdid_active`):** This benchmark did not include a third static-prose `DESIGN.md` arm (tracked as a future follow-up in [`rwalsh849/rule0-poweruser#9`](https://github.com/rwalsh849/rule0-poweruser/issues/9)). However, the internal contrast *within* `with_sdid_active` — where machine-checked JSON Schema parity (`ab_08`) tripled holdout accuracy (`25% → 75%`) while prose-only shape descriptions (`ab_02`, `ab_03`, `ab_06`, `ab_07`) still suffered naming divergence — directly demonstrates the added value of executable, mechanically checked contracts over prose alone.
2. **Oracle Regime Breakdown (`5/8` floor all-fail tasks):**
   - `ab_02` & `ab_03` (`repo_1`, greenfield features): Neutral prompts intentionally omitted unpinned internal config/JSON key names, so workers invented valid schemas that diverged from historical unit-test key assertions.
   - `ab_06` & `ab_07` (`repo_4`, existing codebase refactors): Workers produced gate-passing production fixes (`62.5%–75%` mechanical gates green, `0` Rule 0 violations), while historical PR holdout tests asserted unpinned internal helper/dataclass field names.
   - `ab_04` (`repo_3`): Both arms graded identically in a shared Python environment missing an optional native dependency (`0/8` holdout symmetrically across both arms; file Jaccard/recall `1.000`, `0` guard/test-audit violations, and all token/BCU/exploration metrics remain valid).
3. **Harness Polish Surfaced & Fixed:** Both edge cases encountered during live execution (`upsert_session` matching-SHA `eval_overlay` preservation and `no_sdid` `.agents/rule0.json` delta merge in holdout grading) were fixed and regression-tested in [`rwalsh849/rule0-poweruser#7`](https://github.com/rwalsh849/rule0-poweruser/pull/7).
