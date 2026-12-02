# Current deployed build — 2 December 2026

The installed release is **`echo-rsi-autoheal-v3n-20261202`** (paired with the live self-monitor worker `echo-self-monitor-fix-20261130`). This publication reconciles the public repository's `app/` source tree and `tools/monitor/` helpers byte-for-byte with the locally running Echo deployment; it does not include models, private archives, credentials, or personal identity prompts.

## What is deployed

- **Core Echo 1.9 runtime:** Browser and Discord conversations, public community recall, explicitly linked private DM/web continuity, source-linked memory, projects, schedules, delegated tasks, sandboxed workspace/code/Git tools, local media/speech, optional external Anthropic/OpenAI adapters, private Gmail/Contacts workflows, persistent inference caching, QoL context features, private research HUD, and findings-only background self-monitor.
- **Read-only behavioural auditor (`app/audit/behaviour_audit.ep`, `app/context/qol_context.ep`):** Implemented and landed end-to-end through Echo's own RSI pipeline (`activated-and-verified`). Provides read-only `audit_report`, `audit_text`, `audit_prompt_attestation`, and `audit_notice` gated on the operator `claim_audit` QoL flag (inert and byte-identical when unset).
- **Compaction throughput improvements (`app/context/recap_prompt.ep`, `recap_contract.ep`, `recap_batch_review.ep`, `recap_fragment.ep`, `recap_patch.ep`):**
  - Passes `"reasoning_effort": "low"` inside `chat_template_kwargs` so `Qwen3.8` templates honor low-effort compaction reasoning instead of silently inheriting server-level `xhigh` (remaining compatible with `Qwen3.5` templates).
  - Packs oversized `tool_call` and `tool_result` file/diff payloads in `recap_pack_tool_evidence` into UTF-8-boundary-safe head/tail/SHA-256 summaries while keeping original immutable archive records, event IDs, digests, and cross-stage KV prefix byte-identical (`-59%` prompt bytes on a real 373 KB compaction manifest).
- **End-to-end RSI preflight, post-reboot reporting, auto-heal, and workspace-ref submissions (`app/lifecycle/rsi_preflight.ep`, `app/tools/rsi_request.ep`, `app/lifecycle/rsi_admission.ep`, `app/discord/rsi_followup.ep`):**
  - `self_improve` accepts cryptographically pinned workspace file references (`path`, `before_sha256`, `workspace_path`, `after_sha256`) alongside inline source, verified before queueing via live `before_sha256` and whole-app `epc` preflight.
  - Post-reboot `discord_rsi_followup_execute` publishes verified `activated-and-verified` reports to Discord and feeds structured compiler/preimage/Observer failure diagnostics back into single-shot runs (`rsi_failure_feedback`).
- **Bounded cyclical RSI pipeline (`app/tools/rsi_cycle.ep`, `app/discord/rsi_followup.ep`, `app/tools/rsi_request.ep`, `app/agent/run_state.ep`, `app/agent/generation.ep`, `app/agent/run_messages.ep`, `app/context/session_messages.ep`, `app/context/recap_sources.ep`, `app/jobs/dispatch.ep`, `app/discord/job_dispatch.ep`, `app/discord/background_controller.ep`):**
  - Adds admin-only `rsi_cycle` (`open`, `status`, `close`) binding one immutable `rsi_cycle_envelope` per authorized run (`allowed_paths`, `max_steps` `1–8`, `ttl_minutes` `5–720`, `target_end_state`, `on_failure`: `"halt"` default or `"retry_once"`).
  - Enforces a compiled-in hard exclusion list forbidding cycles from modifying gating, admission, security, rights/consent, secret redaction, cycle machinery, core agent loop, or prompt-assembly files (all remain single-approval outside any cycle).
  - On `activated-and-verified`, automatically posts a Discord step notice, records immutable `rsi_cycle_continue`, transitions `completed -> ready`, and wakes Echo on the newly activated release to re-read fresh `before_sha256` hashes and execute the next pending checklist step; halts cleanly on failure or exhaustion.

See [minimum model & memory requirements](MODEL-QUALIFICATION.md), [features](releases/1.9/FEATURES.md), [QoL](echo-qol-20261116.md), [persistent cache](persistent-session-cache-20261116.md), and [self-monitor](self-monitor.md).

## Recorded deployment verification (2 December 2026)

- **Cyclical RSI & frozen acceptance (`v3n`):** All 11 runtime executables compiled cleanly on `epc`; `test_v3n_unit` (exclusion rails, prefix-overlap rejection, envelope enforcement, `completed -> ready` continuation, `halt` & `retry_once` policies, `archive_verify == 0`) and all five frozen acceptance tests (`test_rsi_request`, `test_rsi_admission`, `test_run_state`, `test_tool_ledger`, `test_delivery`) passed (`exit 0`).
- **Live activation:** Deployed via `local.echo.admin deploy-owner` (`fixed_acceptance_passed: true`, `integrity_passed: true`, `/health == {"status":"ready"}`, all 8 persistent services running: `web`, `agent`, `activity`, `queue_controls`, `gateway`, `actions`, `interaction_ack`, `rsi-controller`).
- **Compaction live check (`v3m`, preserved in `v3n`):** Unit-verified on a real 373 KB compaction manifest (`373,290 -> 153,162` bytes, all 137 records/digests preserved, byte-identical KV prefix) and live-verified via `qualify_compaction` (`Compaction: activated`, `Status: completed`, 100% post-compaction fact accuracy).
- **Small-model floor qualification:** Tested `Qwen3.5-4B-Q4_K_M`, `Qwen3.5-4B-Q8_0`, `Qwen3.5-9B-Q4_K_M`, and partial `Qwen3.5-9B-Q8_0` on isolated loopback port `18080` against `v3n`'s compiled qualification binaries; see [MODEL-QUALIFICATION.md](MODEL-QUALIFICATION.md) (noting that token speeds were not measured in a clean dedicated compute environment).

These are dated release-verification observations, not a claim that every historical test file in `tests/` was re-run during publication. V1 remains a separately named production milestone.
