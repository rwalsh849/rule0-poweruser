# Subagent Model & Effort Routing Lookup Table

> **Empirical Evidence Base:** Calibrated from `144` live Gemini effort-tier subagent sessions (`3,901` turns, `28.5M` uncached input, `481.4M` cached input, `5.4M` output; anonymized dataset in [`benchmarks/reports/issue_276_runs_anonymized.jsonl`](../benchmarks/reports/issue_276_runs_anonymized.jsonl)) plus a `64`-run (`32`-pair) airtight SDID causal ablation (`no_sdid` orphan-export vs. `with_sdid_active` across `8` tasks × `4` models/efforts × `4` anonymized repos, `0` out-of-sandbox leak reads).
> **Living Document:** Continuously ingest new sessions via `poweruser subagent-sync` (or the optional Antigravity `Stop` hook) into your configured SQLite telemetry DB (`RULE0_POWERUSER_SUBAGENT_DB`) and recompute rankings via `poweruser subagent-report` whenever new models launch or prompt-cache pricing changes.

---

## 1. Quick Decision Matrix (For Coordinators & Agents)

Pick the first matching row based on **Task Complexity**, **Context Certainty**, and **Session Pattern**:

| Task Profile | Context Certainty | Session Pattern | Primary Model & Effort | Escalation Target | Trigger to Escalate |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`XS/S` scoped fix / chore / boilerplate** | Bounded (`spec/` + issue + tests) | Autonomous burst (`<5m` gaps) | **`Gemini Helium (Medium)`** *(or `Gemini Neon (Low)` if quota-sensitive)* | **`Gemini Neon (High)`** | Attempt-1 `TestSuiteFailure` or `[Rule0ThrashAdvisory]` |
| **`XS/S` read-only search / exploration** | Bounded | Autonomous burst | **`Gemini Helium (Low)`** | `Gemini Helium (Medium)` | Truncated / incomplete synthesis |
| **`M` feature / refactor / bugfix** | Bounded (`spec/` + issue + tests) | Autonomous burst | **`Gemini Helium (Medium)`** *(balanced)* or **`Gemini Neon (Medium)`** *(quota-safe)* | **`Gemini Neon (High)`** | Attempt-1 `TestSuiteFailure` or `[Rule0ThrashAdvisory]` |
| **`M` governance-heavy / high-first-pass-cleanliness PR** | Bounded, many files to read | Autonomous burst | **`Gemini Carbon (Low)`** *(never `Medium`/`High`)* | **`Gemini Neon (High)`** | Attempt-1 `TestSuiteFailure` |
| **`L/XL` multi-module / polyglot / historical-rework hot-spot** | Bounded or semi-bounded | Autonomous burst | **`Gemini Neon (High)`** *(highest holdout)* or **`Gemini Carbon (Low)`** *(highest 1st-pass)* | Cross-family adversarial review (`Neon High` ↔ `Carbon Low`) | Silent-bug / edge-case risk |
| **Unknown context / root-cause forensics / production incident** | **Unknown** (no test/spec oracle yet) | Interactive or autonomous | **`Gemini Neon (High)`** or **`Gemini Carbon (High)`** | Cross-family second opinion | Inconclusive root cause |
| **Upstream architecture / `DEC-*` & `CAP-*` spec authoring / security & concurrency proofs** | **High ambiguity** (low mechanical feedback) | Interactive or autonomous | **`Gemini Neon (High)`** or **`Gemini Carbon (High)`** | Human gate / cold audit | Any unverified invariant |
| **Adversarial review / holdout-test generation ("Looking for Trouble")** | Adversarial (breaking a "passing" PR) | Autonomous burst | **`Gemini Neon (High)`** *(different family from author)* | **`Gemini Carbon (High)`** | Tier-2 / critical blast radius |
| **Interactive human-in-the-loop chat with `>= 5m` pauses** | Any | Interactive (`>= 5m` idle gaps) | **`Gemini Neon (Medium/High)`** or **`Gemini Carbon (Low)`** *(avoid `Hydrogen` — `48%` cache wipe at `>= 5m`)* | Fresh chat / `/compact` before resuming after `> 25m` | Context `> 150k` after long idle pause |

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
5. **Avoid `Gemini Hydrogen (Low)` / `(Medium)` for multi-file coding & `>= 5m` interactive chats.**
   - Accounted for `5/8` (`62.5%`) of all gate exhaustions (`33%` 1st-pass green) and suffered a `48%` total `0%`-hit cache-eviction cliff starting at `5.0` minutes.
6. **Always pre-surface surgical SDID context (`sdid spec --context-for <path>`) — prioritize solution quality over micro-optimizing prompt cost.**
   - Across `32` matched pairs (`64` runs, `0` leak reads), active SDID context significantly improved file-targeting precision (`solution_file_jaccard`: `0.668 → 0.765`, **`+14.5%`**, sign test `p = 0.0023`) and recall (`0.722 → 0.813`, **`+12.6%`**, `p = 0.0129`), doubled `polyglot_arch` holdout pass rate (`12.5% → 25.0%`), tripled holdout pass rate on schema-contracted API work (`25% → 75%`, `-31.6%` to `-35.1%` BCU, `-37.5%` wall time), and produced **`0` holdout regressions** (`2` SDID-only wins vs. `0` losses). Always attach `sdid spec --context-for` by default (even on smaller issues) to prevent silent contract/file drift, and treat it as mandatory for multi-module, polyglot, and schema-contracted work.
7. **Never run `Gemini Carbon (High)` "cold" without SDID context — and guard against unsolicited spec churn.**
   - `Gemini Carbon (High)` received the largest alignment rescue of any model from SDID (`+30.2%` file Jaccard `0.656 → 0.854`, `+23.6%` recall `0.763 → 0.944`, `+12.5 pp` holdout, `-15.2%` pre-edit exploration turns — e.g. `48 → 19` turns on schema-contracted API work, `-10.7%` wall time). Without SDID, `Carbon (High)` tends to over-explore and invent divergent internal structures.
   - Conversely, when dispatching high-reasoning models (`Carbon High`) with SDID on implementation tasks, explicitly instruct them **not to create unsolicited new `DEC-*` / `CAP-*` spec files** unless the issue requests a spec change (or, if a spec update is required, to complete `verification_tests` and `--compile-index` so `sdid spec --check` stays green).
8. **Keep `Gemini Helium (Low)` strictly off `M`+ implementation — SDID context cannot substitute for reasoning headroom at `Low` effort.**
   - Active SDID unlocked Model-Downgrade Equivalence at `Medium` effort (`Hydrogen (Medium) + SDID` matched `Carbon (High) NO_SDID` overall at `3.7×` lower BCU and beat it on schema-contracted work at `5.9×` lower BCU) and strengthened `Neon (High)` as the top overall performer (`37.5%` holdout, `62.5% → 75.0%` gates, `-6.5%` to `-8.2%` BCU, `-7.5%` wall time).
   - By contrast, `Gemini Helium (Low)` scored `0/8` holdout in both arms and dropped from `75% → 50%` on mechanical gates (`+28.8%` wall time) when absorbing dense spec context on `M`/`L` tasks. Keep `Helium (Low)` strictly on read-only search/exploration and trivial `XS` mechanical edits.

---

## 3. Empirical 12-Config Reference Table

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
poweruser route --complexity M --certainty bounded --session-mode burst --json
poweruser route --complexity M --attempt1-test-failed --json
poweruser route --complexity L/XL --certainty unknown --json

# Stress-test rankings under reduced prompt-cache discounts (e.g., 25% cache cost)
poweruser subagent-report --pricing-profile 2027_jan_cache_25pct
poweruser subagent-report --cache-weight 0.35 --output-weight 6.0
```
