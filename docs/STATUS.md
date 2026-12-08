# Current status — 8 December 2026

Echo is deployed as **`echo-rsi-autoheal-v4c36b-20261208`** (Ernos Fluid Prose v1.1, upstream `c57d9c7`). The latest live deployment check verified **`9/9` persistent services UP** (`web`, `discord_agent`, `discord_activity`, `queue_controls`, `gateway`, `actions`, `interaction_ack`, `rsi_controller`, `self_monitor`), `fixed_acceptance_passed: true`, and `integrity_passed: true`, alongside healthy local inference endpoints (`:8080` `Qwen3.8-Flash-Next-Q8_0` 262K ctx `--parallel 4 --cache-ram 65536`, `:8081` embeddings, `:8082` fail-closed `qwen3.5-9b` Observer, `:49675` Web UI) and the Platform-Neutral Embodiment stack (`127.0.0.1:49690` Hub, `Hestia` Minecraft Java 1.21.4 + Hybrid System-1/System-2 Mineflayer + `EchoCam`, and isolated macOS VM adapter).

Major capabilities shipped since the November baseline include:
- Full conversion of the Echo codebase to Ernos Fluid Prose v1.1 (`v4c12b-prose`) and fail-closed `:8082` Observer with dynamic appealable rules (`v4c13`–`v4c20`).
- Discord `/terms` informed engagement consent, automatic pending-message resume, prompt cleanup, and automatic retraction (`v4c21`–`v4c23`).
- Native Formal SFT verification tools (`sft_search`, `sft_claim`, `sft_trace`, `sft_proof`) and cross-session activity context (`v4c21`).
- Platform-Neutral Embodiment Core (`body_*`), 6-timescale global activity brief, Hybrid System-1/System-2 Minecraft (`Hestia`) with 60s reflex context visibility and continuous `chain` non-blocking actions, Mojang-signed server-side skins, `#EchoPlays` + Voice Channel attached chat two-way mirroring, Discord mid-wake GPU preemption, 30-minute idle automatic fresh conversations (`v4c32`), and built-in `minecraft_skin_create` for all local Discord and Web users (`v4c33`).

[Current build and evidence](CURRENT-BUILD.md) · [Embodiment architecture](EMBODIMENT.md) · [Next-session starting point](phase2/RESUME-HANDOFF.md) · [Feature matrix](releases/1.9/FEATURES.md)

“1.9” identifies this development publication. “V1” remains the separately announced production milestone. Historical release documents retain their original observations and do not supersede this status.
