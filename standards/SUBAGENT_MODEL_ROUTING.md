# Subagent Model & Effort Routing Lookup Table

> **Empirical Evidence Base:** Calibrated from `144` live Gemini effort-tier subagent sessions (`3,901` turns, `28.5M` uncached input, `481.4M` cached input, `5.4M` output; anonymized dataset in [`benchmarks/reports/issue_276_runs_anonymized.jsonl`](../benchmarks/reports/issue_276_runs_anonymized.jsonl)), a `64`-run (`32`-pair) 2-arm SDID causal ablation (`no_sdid` vs. `with_sdid_active`), a `54`-run (`18`-triplet) 3-arm SDID causal ablation isolating static prose `DESIGN.md` (`no_sdid` vs. `prose_design_doc_only` vs. `with_sdid_active` across `Carbon High`, `Neon High`, and `Hydrogen Medium`, `0` out-of-sandbox leak reads; [`benchmarks/reports/sdid_ablation_v2_three_arm_report.md`](../benchmarks/reports/sdid_ablation_v2_three_arm_report.md)), and a `1,757`-session (`303.2h` active, `2.51B` BCU) live multi-repo production telemetry cohort captured via `poweruser subagent-sync` / `Stop` hook.
> **Living Document:** Continuously ingest new sessions via `poweruser subagent-sync` (or the optional Antigravity `Stop` hook) into your configured SQLite telemetry DB (`RULE0_POWERUSER_SUBAGENT_DB`) and recompute rankings via `poweruser subagent-report` whenever new models launch or prompt-cache pricing changes.

---

## 1. Quick Decision Matrix (For Coordinators & Agents)

Pick the first matching row based on **Task Complexity**, **Context Certainty**, and **Session Pattern**.

> **Global Policy Defaults (Backed by `1,757`-Session Live Telemetry):**
> - **Default to `Gemini Neon (High)` for long-lived / sleeping swarm implementation workers** (`swarm_impl_worker`, multi-ticket workers) instead of `Gemini Hydrogen` (`9.5%` vs. `31.5%` `>=5m` cache wipe rate; `2.2×` lower mean BCU, less than half the turns, ~half the failed commands, and `4.4×` fewer tool errors than `Hydrogen (High)`).
> - **Generally avoid `Gemini Helium` (`Low`/`Medium`/`High`)** — live production telemetry showed an **`85.4%` `>=3m` / `85.1%` `>=5m` prompt-cache wipe rate** (aggressive ~3-minute cache expiration), and `Gemini Neon` / `Gemini Carbon` provide stronger, cache-durable options across every complexity tier.

| Task Profile | Context Certainty | Session Pattern | Primary Model & Effort | Escalation Target | Trigger to Escalate |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Long-lived / sleeping swarm implementation worker (`swarm_impl_worker`, multi-ticket worker)** | Bounded (`spec/` + issue + tests) | Swarm (`>= 3m` idle / board wakeups) | **`Gemini Neon (High)`** *(primary default; avoid `Hydrogen` and `Helium`)* | **`Gemini Carbon (Low)`** or cross-family review | Attempt-1 `TestSuiteFailure` or silent-bug risk |
| **Persistent sleeping train / triage roles (`merge-train`, `decision`)** | Bounded | Swarm (`>= 5m` idle gaps) | **`Gemini Carbon (Low/Medium)`** or **`Gemini Neon (Medium/High)`** *(avoid `Hydrogen` — `4×` more failed cmds on `merge-train`)* | **`Gemini Neon (High)`** | Merge conflict or repeated gate failure |
| **`XS/S` scoped fix / chore / boilerplate** | Bounded (`spec/` + issue + tests) | Autonomous burst (`<5m` gaps) | **`Gemini Neon (Medium)`** *(or **`Gemini Neon (Low)`** if quota-sensitive; avoid `Helium`)* | **`Gemini Neon (High)`** | Attempt-1 `TestSuiteFailure` or `[Rule0ThrashAdvisory]` |
| **`XS/S` read-only search / exploration** | Bounded | Autonomous burst | **`Gemini Neon (Low)`** *(or **`Gemini Carbon (Low)`**; avoid `Helium`)* | **`Gemini Neon (Medium)`** | Truncated / incomplete synthesis |
| **`M` feature / refactor / bugfix** | Bounded (`spec/` + issue + tests) | Autonomous burst | **`Gemini Neon (Medium)`** *(balanced)* or **`Gemini Neon (High)`** *(swarm / multi-turn)* | **`Gemini Neon (High)`** | Attempt-1 `TestSuiteFailure` or `[Rule0ThrashAdvisory]` |
| **`M` governance-heavy / high-first-pass-cleanliness PR** | Bounded, many files to read | Autonomous burst or swarm | **`Gemini Carbon (Low)`** *(never `Medium`/`High` on bounded impl)* | **`Gemini Neon (High)`** | Attempt-1 `TestSuiteFailure` |
| **`L/XL` multi-module / polyglot / historical-rework hot-spot** | Bounded or semi-bounded | Autonomous burst or swarm | **`Gemini Neon (High)`** *(highest holdout)* or **`Gemini Carbon (Low)`** *(highest 1st-pass)* | Cross-family adversarial review (`Neon High` ↔ `Carbon Low`) | Silent-bug / edge-case risk |
| **Unknown context / root-cause forensics / production incident** | **Unknown** (no test/spec oracle yet) | Interactive or autonomous | **`Gemini Neon (High)`** or **`Gemini Carbon (High)`** | Cross-family second opinion | Inconclusive root cause |
| **Upstream architecture / `DEC-*` & `CAP-*` spec authoring / security & concurrency proofs** | **High ambiguity** (low mechanical feedback) | Interactive or autonomous | **`Gemini Neon (High)`** or **`Gemini Carbon (High)`** | Human gate / cold audit | Any unverified invariant |
| **Adversarial review / holdout-test generation ("Looking for Trouble")** | Adversarial (breaking a "passing" PR) | Autonomous burst | **`Gemini Neon (High)`** *(different family from author)* | **`Gemini Carbon (High)`** | Tier-2 / critical blast radius |
| **Interactive human-in-the-loop chat with `>= 5m` pauses** | Any | Interactive (`>= 5m` idle gaps) | **`Gemini Neon (Medium/High)`** or **`Gemini Carbon (Low)`** *(avoid `Hydrogen` and `Helium`)* | **Advisory** fresh-tab rollover with evidence (never forced) | Context `> 200k` or ops→SDLC burndown pivot |

> **Warm-Worker Cold-Audit Fix Loop & Parallel CI:** When a PR receives `FIX_NOW` findings from a Cold-Context Diff Audit, keep the implementing subagent idle while PR CI and Cold Audit run **in parallel**, then route `FIX_NOW` blockers (and any CI failures) back to that **same warm `conversationId`** via `send_message` instead of spawning a cold-start Fix Worker. In long coordinator tabs (`> 200k` tokens or pivoting from ops triage into multi-PR SDLC burndown), **advise the user with concrete evidence** (current token count, cold-wipe risk, observed orchestration BCU) rather than forcing a rollover.

---

## 2. Hard Escalation & Stop-Loss Rules

1. **DO NOT escalate on Attempt-1 `rule0 guard` or `sdid` lint/index errors alone.**
   - Escalating on standalone `first_pass_violations >= 1` rescued `0/7` (`0%`) `low → high` failures and added `+216k BCU/task`. Let the active model self-fix 1-turn hygiene errors while its prompt cache is warm (`94%+` hit rate).
2. **DO escalate immediately on Attempt-1 `TestSuiteFailure` (from `low` / `medium`).**
   - `LOW → HIGH` on Attempt-1 `TestSuiteFailure` triggers on `29%` of runs, captures `71.4%` (`5/7`) of rescuable failures, cuts blended token cost by `-35%` (`-47%` output tokens) vs `Always HIGH`, and outperforms `Always MEDIUM` on holdout, underpowered rate, and completeness.
3. **Hard Stop on `[Rule0ThrashAdvisory]` (`thrash_attempts >= 1`) or `max_same_rule_send_backs >= 2`.**
   - `[Rule0ThrashAdvisory]` fired `14×` at `low`, `6×` at `medium`, and `1×` at `high`, predicting gate exhaustion with `ROC-AUC = 0.930–0.971` (`p = 0.001`) and underpowered runs with `82%–87%` precision. Escalate immediately instead of burning Attempt 3 at the same effort tier.
4. **Never pay for `Gemini Carbon (Medium)` or `Gemini Carbon (High)` on bounded implementation tasks.**
   - `carbon-low` already averages `39.1` turns and `234k` peak context (`83%` 1st-pass green, `0` exhaustions). Upgrading to `carbon-medium`/`high` increased output tokens `2.2×–2.6×` and wall time `2×` for zero accuracy lift on bounded implementation (`83%` 1st-pass, `50%` holdout, `0.791` completeness across all three). Reserve `carbon-high` for unknown-context forensics, architecture, concurrency, and security proofs.
5. **Prefer `Gemini Neon (High)` over `Gemini Hydrogen` for long-lived / sleeping swarm workers (`swarm_impl_worker`, multi-ticket workers) — and avoid `Hydrogen` for `>= 5m` interactive or sleeping roles.**
   - In the `1,757`-session live telemetry cohort, `Gemini Hydrogen` suffered **`31.5%`** `>=5m` (`24.9%` `>=3m`) prompt-cache wipes — **`3.3×` worse** than `Gemini Neon` (`9.5%`) and `Gemini Carbon` (`9.3%`), matching the `48%` `>=5m` cliff observed in the controlled study (`5/8` / `62.5%` of all gate exhaustions on `Hydrogen Low/Medium`).
   - Within `swarm_impl_worker` (`n=592`), `Gemini Neon (High)` (`n=246`) beat `Gemini Hydrogen (High)` (`n=177`) across every operational metric: **`2.2×` lower mean BCU** (`2,177k` vs. `4,882k`), less than half the turns (`59.8` vs. `125.9`, `20.5` vs. `42.6` exploration turns), nearly half the failed commands (`6.16` vs. `11.30`), `4.4×` fewer tool errors (`0.35` vs. `1.55`), and `2.5×` fewer coordinator follow-ups (`0.8` vs. `2.0`).
   - For persistent `merge-train` roles, `Gemini Carbon` (`Low`/`Medium`) similarly outperformed `Gemini Hydrogen (Medium)` (`2.5` vs. `10.0` failed commands/session, `0.00` vs. `0.31` tool errors, `4,741k` vs. `5,481k` mean BCU).
6. **Always pre-surface surgical SDID context (`sdid spec --context-for <path>`) — static prose `DESIGN.md` alone is not enough.**
   - In the `64`-run (`32`-pair) 2-arm study (`0` leak reads), active SDID context significantly improved file-targeting precision (`solution_file_jaccard`: `0.668 → 0.765`, **`+14.5%`**, sign test `p = 0.0023`) and recall (`0.722 → 0.813`, **`+12.6%`**, `p = 0.0129`), doubled `polyglot_arch` holdout pass rate (`12.5% → 25.0%`), tripled holdout pass rate on schema-contracted API work (`25% → 75%`, `-31.6%` to `-35.1%` BCU, `-37.5%` wall time), and produced **`0` holdout regressions**.
   - In the `54`-run (`18`-triplet) 3-arm study (`0` leak reads), adding a fresh monolithic `DESIGN.md` (`prose_design_doc_only`) produced **`+0.0%` file recall lift** (`0W/0L/18T`) while inflating cache reads (`+17.0%`) and BCU (`+7.9%` to `+13.4%`), hitting `Gemini Hydrogen (Medium)` hardest (`+23.4%` pre-edit exploration turns, `+13.9%` BCU `5x/50%`, `+11.8%` wall time). Switching to `with_sdid_active` significantly beat `prose_design_doc_only` on File Jaccard (`0.746 → 0.868`, **`+16.3%`**, `p = 0.0156`) and Recall (`0.787 → 0.904`, **`+14.9%`**, `p = 0.0156`), delivered `+62.0%` Jaccard (`p = 0.0313`) and `100%` (`3/3` vs `0/3`) runtime boundary-schema parity on schema-contracted tasks, and made **`Gemini Neon (High) + SDID`** the overall targeting leader (`0.897` Jaccard at `1.73×` lower BCU and `1.96×` faster wall time than `Carbon High`). Only run `Hydrogen (Medium)` on short `< 3m` bounded bursts **with surgical `--context-for`** — never with monolithic prose docs or sleeping swarms.
7. **Never run `Gemini Carbon (High)` "cold" without SDID context — and guard against unsolicited spec churn.**
   - `Gemini Carbon (High)` received the largest alignment rescue of any model from SDID (`+30.2%` file Jaccard `0.656 → 0.854`, `+23.6%` recall `0.763 → 0.944`, `+12.5 pp` holdout, `-15.2%` pre-edit exploration turns — e.g. `48 → 19` turns on schema-contracted API work, `-10.7%` wall time). Without SDID, `Carbon (High)` tends to over-explore and invent divergent internal structures.
   - Conversely, when dispatching high-reasoning models (`Carbon High`) with SDID on implementation tasks, explicitly instruct them **not to create unsolicited new `DEC-*` / `CAP-*` spec files** unless the issue requests a spec change (or, if a spec update is required, to complete `verification_tests` and `--compile-index` so `sdid spec --check` stays green).
8. **Generally avoid `Gemini Helium` (`Low`/`Medium`/`High`) — prefer `Gemini Neon` or `Gemini Carbon` instead.**
   - While `Helium` appeared inexpensive in short single-shot autonomous benchmarks (`< 3m` continuous turns), live production telemetry (`1,757` sessions, `n=170` `Helium` sessions) revealed an **`85.4%` `>=3m` / `85.1%` `>=5m` prompt-cache wipe rate** (`117/137` and `103/121` idle gaps), meaning prompt cache expires aggressively past ~3 minutes whenever a worker waits on CI, tests, board mentions, or user input.
   - In addition, `Gemini Helium (Low)` scored `0/8` holdout in both SDID ablation arms and dropped from `75% → 50%` on mechanical gates (`+28.8%` wall time) when absorbing dense spec context on `M`/`L` tasks.
   - Because `Gemini Neon` (`Low`/`Medium`/`High`) and `Gemini Carbon` (`Low`/`Medium`/`High`) provide strong, cache-durable alternatives across every complexity tier (`9.5%` and `9.3%` `>=5m` wipe rates), avoid `Gemini Helium` as a default routing choice unless explicitly forced by a hard quota constraint on a sub-2-minute throwaway burst.

---

## 3. Empirical 12-Config Reference Table (Controlled `144`-Run Burst Study)

> **Historical Benchmark Note:** The table below records the controlled `144`-run continuous-burst benchmark (`< 5m` single-shot runs). Live production telemetry (`1,757` sessions) subsequently surfaced `Gemini Helium`'s `85.4%` `>=3m` cache-wipe cliff and `Gemini Hydrogen`'s `31.5%` `>=5m` wipe rate + `2.2×` higher `swarm_impl_worker` BCU — which is why Section 1 and `poweruser route` now default to **`Gemini Neon`** / **`Gemini Carbon`** and avoid `Gemini Helium`.
>
> **Blended Cost Units (`kIE` = thousands of input-equivalent tokens):**
> - `BCU (10% cache)`: `uncached_in + 0.10*cache + 5*out` (90% cache discount)
> - `BCU (25% cache)`: `uncached_in + 0.25*cache + 5*out` (75% cache discount stress test)
> - `BCU (0% cache)`: `all_in + 5*out` (expired-cache worst case)

| Config | Pareto Status | BCU (10% cache) | BCU (25% cache) | BCU (0% cache) | Output | Peak Ctx (Max) | Cache Hit | `>=5m` Wipes | 1st-Pass Green | Holdout (5-Task Disc.) | Completeness | Exhausted |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `helium : low` | **Pareto (Budget)** | **142k** | **202k** | 503k | 8.8k | 41k (67k) | 87.4% | 0/8 | 41.7% | 33.3% (40%) | 0.700 | 1 |
| `hydrogen : low` | Dominated | 181k | 257k | 636k | 10.8k | 34k (57k) | 86.9% | **3/8** | 33.3% | 33.3% (40%) | 0.616 | **3** |
| `neon : low` | Near-Pareto | 213k | 302k | 748k | 14.5k | 59k (114k) | 88.0% | 1/5 | 58.3% | 33.3% (40%) | 0.700 | 1 |
| `helium : medium` | **Pareto (Value)** | **293k** | **437k** | 1,158k | 17.3k | 74k (119k) | 89.7% | 0/6 | 50.0% | 41.7% (60%) | 0.749 | **0** |
| `hydrogen : medium` | Dominated | 429k | 672k | 1,888k | 24.6k | 77k (144k) | 91.8% | **3/8** | 33.3% | 41.7% (60%) | 0.666 | 2 |
| `neon : medium` | Quota-safe Alt | 454k | 714k | 2,010k | 29.0k | 118k (243k) | 92.7% | 0/4 | 50.0% | 41.7% (60%) | 0.749 | **0** |
| `helium : high` | Speed Alt (`158s`) | 534k | 840k | 2,370k | 34.8k | 138k (286k) | 92.9% | 0/4 | 66.7% | 41.7% (60%) | 0.749 | **0** |
| `neon : high` | **Pareto (Accuracy)** | **951k** | **1,585k** | 4,755k | 54.8k | 215k (359k) | 94.3% | 0/4 | 66.7% | **58.3% (100%)** | 0.750 | 1 |
| `hydrogen : high` | Burst Alt | 1,131k | 1,923k | 5,883k | 58.5k | 203k (422k) | 94.4% | **3/3** | 75.0% | 50.0% (80%) | **0.791** | **0** |
| `carbon : low` | **Pareto (1st-Pass)** | **1,150k** | **2,138k** | 7,081k | 34.0k | 234k (504k) | 95.4% | 0/3 | **83.3%** | 50.0% (80%) | **0.791** | **0** |
| `carbon : medium` | Dominated (`impl`) | 1,462k | 2,598k | 8,280k | 75.0k | 275k (511k) | 95.8% | 0/3 | 83.3% | 50.0% (80%) | 0.791 | **0** |
| `carbon : high` | Forensics/Arch Only | 1,694k | 2,983k | 9,426k | 87.8k | 325k (514k) | 95.6% | 0/3 | 83.3% | 50.0% (80%) | 0.791 | **0** |

---

## 4. Programmatic Lookup & Pricing Recalibration

Agents and orchestrators can query the live SQLite telemetry database directly:

```bash
# Calculate model recommendation for a task or escalation event
poweruser route --complexity M --certainty bounded --session-mode swarm --json
poweruser route --complexity M --certainty bounded --session-mode burst --json
poweruser route --complexity M --attempt1-test-failed --json
poweruser route --complexity L/XL --certainty unknown --json

# Stress-test rankings under reduced prompt-cache discounts (e.g., 25% cache cost)
poweruser subagent-report --pricing-profile 2027_jan_cache_25pct
poweruser subagent-report --cache-weight 0.35 --output-weight 6.0
```
