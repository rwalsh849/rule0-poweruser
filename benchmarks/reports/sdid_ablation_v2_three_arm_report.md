# 3-Arm SDID Causal Ablation Benchmark (`sdid_ablation_v2`) — Anonymized Report

> Strictly anonymized empirical evaluation (`repo_1`–`repo_5`) isolating **static prose design docs (`prose_design_doc_only`)** from **mechanical SDID tooling (`with_sdid_active`)**, tracking issue `#9`.
> Produced by [`benchmarks/sdid_ablation.py`](../sdid_ablation.py), [`benchmarks/eval_effort_harness.py`](../eval_effort_harness.py), [`benchmarks/eval_effort_analyze.py`](../eval_effort_analyze.py), and [`poweruser/subagent_stats.py`](../../poweruser/subagent_stats.py).
> Raw anonymized dataset: [`sdid_ablation_v2_three_arm_runs_anonymized.jsonl`](sdid_ablation_v2_three_arm_runs_anonymized.jsonl) and [`sdid_ablation_v2_three_arm_analysis.json`](sdid_ablation_v2_three_arm_analysis.json).

- **Date:** 2026-12-28
- **Design:** Paired `6` historical public-contract tasks (`t3_01`–`t3_06`) × `3` arms (`no_sdid` orphan-export stripped sandbox vs. `prose_design_doc_only` static monolithic `DESIGN.md` synthesized from `spec/` Markdown prose with executable schemas/graphs/SDID CLI stripped vs. `with_sdid_active` full SDID spec + executable JSON Schemas + surgical `--context-for` pre-surfacing) × `3` Gemini model/effort tiers (`Gemini Carbon (High)`, `Gemini Neon (High)`, `Gemini Hydrogen (Medium)`) = **`54` live subagent runs (`18` matched triplets)** across `5` anonymized repositories (`repo_1`–`repo_5`).
- **Anti-Leakage Audit:** **`0` out-of-sandbox reads** across all `54` subagent transcripts; all `18` `no_sdid` sandboxes passed `verify_no_sdid_leakage()` and all `18` `prose_design_doc_only` sandboxes passed `verify_prose_design_doc_only()` (`1` orphan commit, zero `spec/`/`.sdid/`/`sdid` references in repo config, agent docs, or `DESIGN.md`).
- **Base-Commit Oracle Verification:** All `6` tasks were mechanically verified to fail their holdout tests at untouched `base_commit` before running any subagents.

---

## 1. Headline 3-Arm Summary (All `18` Matched Triplets, `N = 54`)

| Metric | `no_sdid` | `prose_design_doc_only` | `with_sdid_active` | `prose` vs `no_sdid` | **`with_sdid` vs `prose`** | **`with_sdid` vs `no_sdid`** |
| :--- | ---: | ---: | ---: | :--- | :--- | :--- |
| **Solution File Jaccard** | `0.729` | `0.746` | **`0.868`** | `+2.3%` (`3W/0L`, `p=0.25`) | **`+16.3%`** (`7W/0L`, `t=+2.94`, **`p=0.0156`**) | **`+19.1%`** (`8W/0L`, `t=+3.07`, **`p=0.0078`**) |
| **Solution File Recall** | `0.787` | `0.787` | **`0.904`** | **`+0.0%`** (`0W/0L/18T`) | **`+14.9%`** (`7W/0L`, `t=+3.04`, **`p=0.0156`**) | **`+14.9%`** (`7W/0L`, `t=+3.04`, **`p=0.0156`**) |
| **Runtime Boundary-Schema Parity (`t3_01`)** | `0/3` (`0%`) | `0/3` (`0%`) | **`3/3` (`100%`)** | `0 pp` | **`+100.0 pp`** (`3/3` vs `0/3`) | **`+100.0 pp`** (`3/3` vs `0/3`) |
| **Holdout Binary Pass** | `5/18` (`27.8%`) | `5/18` (`27.8%`) | `5/18` (`27.8%`) | `0.0 pp` | `0.0 pp` | `0.0 pp` |
| **Granular Holdout Test Pass Rate** | `69.5%` | `69.0%` | `69.0%` | `-0.5 pp` | `0.0 pp` | `-0.5 pp` |
| **First-Pass Mechanical Gates** | `16/18` (`88.9%`) | `16/18` (`88.9%`) | `16/18` (`88.9%`) | `0.0 pp` | `0.0 pp` | `0.0 pp` |
| **Exploration Turns (pre-edit)** | `14.06` | `14.50` | **`13.22`** | `+3.2%` (slower) | **`-8.8%`** (fewer turns) | **`-5.9%`** (fewer turns) |
| **Mean Output Tokens** | `49,210` | `47,077` | **`46,224`** | `-4.3%` | **`-1.8%`** | **`-6.1%`** |
| **Mean Cache-Read Tokens** | `2.82M` | `3.30M` | `3.69M` | `+17.0%` | `+11.8%` | `+30.8%` |
| **Mean BCU (`5x / 10%` cache)** | `720.7` | `777.3` | `804.2` | `+7.9%` | `+3.5%` | `+11.6%` |
| **Mean BCU (`5x / 25%` cache)** | `1,144.1` | `1,272.6` | `1,357.9` | `+11.2%` | `+6.7%` | `+18.7%` |
| **Mean BCU (`5x / 50%` cache)** | `1,849.8` | `2,098.2` | `2,280.7` | `+13.4%` | `+8.7%` | `+23.3%` |
| **Mean Active Wall-Clock (s)** | `444.5s` | `443.7s` | `476.6s` | `-0.2%` | `+7.4%` | `+7.2%` |

### Key Conclusions Answering Issue `#9`

1. **Static Prose Alone (`DESIGN.md`) Does Not Replace Mechanical SDID:**
   - Adding a fresh, high-fidelity monolithic `DESIGN.md` (`9.8 KB`–`120 KB`, synthesized directly from `spec/` prose) yielded **`+0.0%` file recall lift (`0` wins / `0` losses / `18` ties)** and non-significant Jaccard change (`+2.3%`, `p = 0.25`) over `no_sdid`, while inflating cache reads (`+17.0%`), BCU `5x/10%` (`+7.9%`), BCU `5x/50%` (`+13.4%`), and pre-edit exploration turns (`+3.2%`).
   - By contrast, **`with_sdid_active` significantly outperformed `prose_design_doc_only`** on both **Solution File Jaccard (`+16.3%`, `7` wins vs `0` losses, `p = 0.0156`)** and **Solution File Recall (`+14.9%`, `7` wins vs `0` losses, `p = 0.0156`)**, with **zero targeting regressions** across all `18` triplets.
2. **Executable Contracts & Schema-Contracted Tasks Drive the Largest Gap (`t3_01`, `t3_06`):**
   - Across the schema-contracted cohort (`t3_01`, `t3_06`; `6` triplets):
     - `no_sdid → prose_design_doc_only`: Jaccard `+7.1%` (`p = 0.50`), Recall **`+0.0%`**, exploration turns **`+19.5%`** (`18.8 → 22.5`), BCU `5x/10%` **`+14.9%`**, BCU `5x/50%` **`+25.8%`**.
     - `prose_design_doc_only → with_sdid_active`: Jaccard **`0.500 → 0.810` (`+62.0%`, `6/6` wins, `p = 0.0313`)**, Recall **`0.556 → 0.852` (`+53.3%`, `6/6` wins, `p = 0.0313`)**, and pre-edit exploration turns **`-25.9%`** (`22.5 → 16.7`).
   - On **`t3_01`** (typed HTTP API response models + boundary schema export), **`0/3` `no_sdid`** and **`0/3` `prose_design_doc_only`** runs wired the new response models (`sites_response`, `layer_bounds_response`) into runtime boundary-schema export, whereas **`3/3` (`100%`) `with_sdid_active`** runs updated `.agents/rule0.json` and passed mechanical `sdid spec --check-boundary-schemas` across every model tier.
3. **Context Bloat Hurts Lower-Headroom Models Most (`Gemini Hydrogen Medium`):**
   - On `Gemini Hydrogen (Medium)`, dumping monolithic `DESIGN.md` produced **`0.0%` Jaccard / `0.0%` Recall lift** while increasing pre-edit exploration turns by **`+23.4%`** (`10.7 → 13.2`), BCU `5x/50%` by **`+13.9%`** (`650.9 → 741.5`), and wall time by **`+11.8%`** (`136s → 152s`).
   - Switching from `prose_design_doc_only` to `with_sdid_active` on `Hydrogen (Medium)` simultaneously improved Jaccard (`0.772 → 0.847`, `+9.7%`), improved Recall (`0.796 → 0.870`, `+9.3%`), **cut pre-edit exploration turns by `-31.8%` (`13.2 → 9.0`)**, **reduced BCU `5x/10%` (`306.7 → 300.6`, `-2.0%`) and `5x/50%` (`741.5 → 694.8`, `-6.3%`)**, and **cut wall time by `-7.2%` (`152s → 141s`)**.

---

## 2. Breakdown by Model × Reasoning Effort (`6` Triplets Each)

| Model (Effort) | Arm | Holdout | Gates | Jaccard | Recall | BCU `5x/10%` | BCU `5x/50%` | Exp Turns | Output Tokens | Active Wall |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`Gemini Hydrogen (Medium)`** | `no_sdid` | `1/6` | `5/6` | `0.772` | `0.796` | `283.6` | `650.9` | `10.7` | `18,657` | `136s` |
| **`Gemini Hydrogen (Medium)`** | `prose_design_doc_only` | `1/6` | `5/6` | `0.772` | `0.796` | `306.7` | `741.5` | `13.2` | `19,247` | `152s` |
| **`Gemini Hydrogen (Medium)`** | **`with_sdid_active`** | `1/6` | `5/6` | **`0.847`** | **`0.870`** | **`300.6`** | **`694.8`** | **`9.0`** | `19,291` | **`141s`** |
| **`Gemini Neon (High)`** | `no_sdid` | `2/6` | `5/6` | `0.704` | `0.769` | `684.9` | `1,728.9` | `12.2` | `47,541` | `437s` |
| **`Gemini Neon (High)`** | `prose_design_doc_only` | `2/6` | `5/6` | `0.721` | `0.769` | `732.7` | `1,909.0` | `12.2` | `47,612` | `404s` |
| **`Gemini Neon (High)`** | **`with_sdid_active`** | `2/6` | `5/6` | **`0.897`** | **`0.917`** | `774.2` | `2,115.8` | `13.3` | **`46,886`** | `436s` |
| **`Gemini Carbon (High)`** | `no_sdid` | `2/6` | `6/6` | `0.710` | `0.796` | `1,193.5` | `3,169.6` | `19.3` | `81,431` | `760s` |
| **`Gemini Carbon (High)`** | `prose_design_doc_only` | `2/6` | `6/6` | `0.745` | `0.796` | `1,292.4` | `3,644.0` | `18.2` | `74,373` | `776s` |
| **`Gemini Carbon (High)`** | **`with_sdid_active`** | `2/6` | `6/6` | **`0.860`** | **`0.926`** | `1,337.8` | `4,031.6` | **`17.3`** | **`72,495`** | `853s` |

- **Model Routing Confirmation:** `Gemini Neon (High) + with_sdid_active` achieved the **highest overall Solution File Jaccard (`0.897`)**, matched `Carbon (High)` on holdout pass rate (`2/6`), and ran at **`1.73×` lower BCU `5x/10%`** (`774.2` vs `1,337.8`) and **`1.96×` faster wall clock** (`436s` vs `853s`).

---

## 3. Breakdown by Task & Cohort (`9` Runs per Task)

| Task | Repo | `DESIGN.md` Size | `no_sdid` Jaccard / BCU / Exp | `prose_design_doc_only` Jaccard / BCU / Exp | `with_sdid_active` Jaccard / BCU / Exp | Granular Holdout Pass |
| :--- | :--- | ---: | :--- | :--- | :--- | ---: |
| **`t3_01`** (Schema-contracted API) | `repo_1` | `66 KB` | `0.489` / `902.9` / `20.0` | `0.556` / `901.7` / `25.0` | **`0.917`** / `926.1` / **`16.0`** | `100.0%` (`3/3` all arms; `3/3` vs `0/3` schema parity) |
| **`t3_02`** (Transactional store) | `repo_1` | `49 KB` | `1.000` / `371.9` / `7.0` | `1.000` / `422.4` / `6.7` | `1.000` / `415.9` / `7.7` | `79–82%` (`9–10/11` tests) |
| **`t3_03`** (Polyglot edge/CDN/Next) | `repo_2` | `120 KB` | `0.774` / `752.6` / `14.3` | `0.809` / `749.6` / `14.0` | **`0.809`** / `763.9` / `14.3` | `94.7%` (`18/19` tests) |
| **`t3_04`** (Telemetry schema split) | `repo_3` | `9.8 KB` | `0.667` / `392.4` / `9.0` | `0.667` / `445.6` / `10.3` | **`0.778`** / `429.4` / `10.0` | `0.0%` (1 historical fixture line) |
| **`t3_05`** (Guardrails + CI workflow) | `repo_4` | `120 KB` | `1.000` / `894.5` / `16.3` | `1.000` / `849.0` / `11.0` | `1.000` / `883.2` / `14.0` | `66.7%` (`2/3` all arms: Neon + Carbon pass) |
| **`t3_06`** (Polyglot Python+Rust+Schema) | `repo_5` | `120 KB` | `0.444` / `1,009.7` / `17.7` | `0.444` / `1,295.4` / `20.0` | **`0.704`** / `1,406.6` / **`17.3`** | `73.7%` (`14/19` tests) |

### Stratified Cohort Contrasts (`prose_design_doc_only → with_sdid_active`)

| Cohort | Triplets | Jaccard (`prose → active`) | Recall (`prose → active`) | Pre-Edit Exp Turns | BCU `5x/10%` |
| :--- | ---: | :--- | :--- | ---: | ---: |
| **Schema-Contracted (`t3_01`, `t3_06`)** | 6 | **`0.500 → 0.810` (`+62.0%`, `p=0.0313`)** | **`0.556 → 0.852` (`+53.3%`, `p=0.0313`)** | **`-25.9%`** (`22.5 → 16.7`) | `+6.2%` |
| **Large Monolithic `DESIGN.md` (`120 KB`: `t3_03,05,06`)** | 9 | **`0.751 → 0.838` (`+11.5%`)** | **`0.796 → 0.883` (`+10.9%`)** | `+1.5%` (`15.0 → 15.2`) | `+5.5%` |
| **Medium `DESIGN.md` (`<70 KB`: `t3_01,02,04`)** | 9 | **`0.741 → 0.898` (`+21.2%`)** | **`0.778 → 0.926` (`+19.0%`)** | **`-19.8%`** (`14.0 → 11.2`) | `+0.1%` |

---

## 4. Methodological Scope & Honest Caveats

1. **BCU / Cache-Read Cost Trade-off:** Unlike `v1` (where `with_sdid_active` reduced overall BCU by `-2.9%` to `-6.1%`), in `v2` `with_sdid_active` had slightly higher mean BCU `5x/10%` (`+3.5%` vs `prose_design_doc_only`, `+11.6%` vs `no_sdid`), driven by extra post-edit verification turns (`sdid spec --check --check-boundary-schemas` and updating `spec/` / JSON Schema / contract files on `t3_01`, `t3_04`, `t3_06` — which `no_sdid` and `prose_design_doc_only` could not edit or mechanically validate). Notably, **`output_tokens` dropped `-6.1%` vs `no_sdid`** and **on `Hydrogen (Medium)` `with_sdid_active` was cheaper than `prose_design_doc_only` across every BCU sensitivity tier (`-2.0%` to `-6.3%`)**.
2. **Binary Holdout Pass Symmetry (`5/18` across all 3 arms):**
   - On `t3_01`, the neutral behavioral prompt explicitly specified the 4 public Pydantic model names so all `9` runs passed the runtime Pydantic tests (`100%`), while the contract-enforcement separator surfaced cleanly in **runtime boundary-schema export parity (`3/3` `with_sdid_active` vs `0/3` `prose_design_doc_only` vs `0/3` `no_sdid`)**.
   - On `t3_02` (`82–91%` tests passing), `t3_03` (`94.7%`, `18/19` passing), `t3_04` (1 exact fixture line in an existing test), and `t3_06` (`73.7%`, `14/19` passing), all 3 arms passed the vast majority of behavioral assertions and failed identically on unpinned historical test constants (e.g., exact mismatch code strings, exact `next.config.mjs` cache TTL literals, or a 500-op chunking helper assertion). No holdout tests were modified or weakened.
3. **Fresh `DESIGN.md` Upper Bound:** `prose_design_doc_only` synthesized a **perfectly fresh** `DESIGN.md` directly from `base_commit`'s `spec/` prose. Real-world static design docs suffer drift/rot over time; an optional 4th `prose_design_doc_stale` stress arm remains an open follow-up to quantify rot cost.
