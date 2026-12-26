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
   - **Session Mode:** `burst` (autonomous continuous turns) or `interactive` (`>= 5m` human pauses).
2. **Run the deterministic router (or read `standards/SUBAGENT_MODEL_ROUTING.md`):**
   ```bash
   poweruser route --complexity <XS/S|M|L/XL> --certainty <bounded|unknown|adversarial> --session-mode <burst|interactive> --json
   ```
3. **Apply Escalation Stop-Loss Rules:**
   - Attempt-1 lint/index violations only (`rule0 guard` / `sdid --compile-index`) → **keep current model/effort** (`--attempt1-lint-only`) and self-fix on warm cache.
   - Attempt-1 `TestSuiteFailure` → **escalate immediately** (`--attempt1-test-failed` → `gemini-neon (high)`).
   - `[Rule0ThrashAdvisory]` → **hard escalate immediately** (`--thrash`).
4. **Keep Telemetry Current:**
   - Ensure `poweruser subagent-sync` (or the optional Antigravity `Stop` hook) logs completed sessions into `RULE0_POWERUSER_SUBAGENT_DB` so future model releases and cache-cost changes update empirical rankings automatically.
