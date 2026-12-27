---
name: subagent-routing
description: Choose the optimal subagent model and reasoning effort tier using empirical telemetry from rule0-poweruser (complexity, context certainty, escalation triggers, and prompt-cache cost sensitivity).
---

# Subagent Model & Effort Routing Skill

Use this skill whenever spawning subagents or deciding whether to escalate a failing worker's effort tier.

## Procedure

1. **Classify the task:**
   - **Complexity:** `XS/S`, `M`, or `L/XL`.
   - **Context Certainty:** `bounded` (clear spec/issue + mechanical tests), `unknown` (root-cause forensics, architecture design, concurrency/security), or `adversarial` (cold audit / holdout test writing).
   - **Session Mode:** `burst` (short autonomous turns `< 3m`), `swarm` (long-lived or sleeping swarm worker / multi-ticket role), or `interactive` (`>= 5m` human pauses).
2. **Attach surgical SDID context & pick the right tier:**
   - Always pre-surface `sdid spec --context-for <target_path>` (or the owning `CAP-*`/`DEC-*`/`schema` slice) into the subagent brief for coding tasks — including smaller issues, prioritizing solution quality over micro-optimizing prompt cost. Treat SDID context as mandatory on multi-module, polyglot, schema-contracted work, and **whenever escalating to `Gemini Carbon (High)`** (which gets the largest alignment rescue from SDID; remind high-reasoning workers not to author unsolicited new `DEC-*`/`CAP-*` files unless asked).
   - **Default to `Gemini Neon (High)` for long-lived / sleeping swarm implementation workers** (`swarm_impl_worker`, multi-ticket workers) rather than `Gemini Hydrogen` (`9.5%` vs. `31.5%` `>=5m` cache wipes, `2.2×` lower mean BCU, ~half the failed commands, and `4.4×` fewer tool errors in live telemetry). Use `Gemini Carbon (Low/Medium)` or `Gemini Neon (Medium/High)` for persistent `merge-train` / `decision` roles.
   - **Generally avoid `Gemini Helium` (`Low`/`Medium`/`High`):** live telemetry shows an `85.4%` `>=3m` / `85.1%` `>=5m` prompt-cache wipe rate (plus `0/8` holdout for `Helium (Low)` under SDID ablation), and `Gemini Neon` / `Gemini Carbon` cover every complexity tier with far stronger cache retention and accuracy.
   - Run the deterministic router (or read `standards/SUBAGENT_MODEL_ROUTING.md`):
     ```bash
     poweruser route --complexity <XS/S|M|L/XL> --certainty <bounded|unknown|adversarial> --session-mode <burst|swarm|interactive> --json
     ```
3. **Apply Escalation Stop-Loss Rules:**
   - Attempt-1 lint/index violations only (`rule0 guard` / `sdid --compile-index`) → **keep current model/effort** (`--attempt1-lint-only`) and self-fix on warm cache.
   - Attempt-1 `TestSuiteFailure` → **escalate immediately** (`--attempt1-test-failed` → `gemini-neon (high)`).
   - `[Rule0ThrashAdvisory]` → **hard escalate immediately** (`--thrash`).
4. **Keep Telemetry Current:**
   - Ensure `poweruser subagent-sync` (or the optional Antigravity `Stop` hook) logs completed sessions into `RULE0_POWERUSER_SUBAGENT_DB` so future model releases and cache-cost changes update empirical rankings automatically.
