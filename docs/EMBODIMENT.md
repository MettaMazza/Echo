# Platform-Neutral Embodiment & Hybrid System-1/System-2 Worlds

> Current deployed release: **`echo-rsi-autoheal-v4c72b-20261217`** (17 December 2026). See [Current deployed build](CURRENT-BUILD.md) and [API and tools](API-AND-TOOLS.md).

Echo's embodiment architecture separates **Echo's core reasoning runtime** from **world-specific adapters** through a loopback **Embodiment Hub** (`127.0.0.1:49690`). Echo core never hardcodes game mechanics, OS UI automation, or robotics kinematics; any adapter advertises its own manifest (`body_inspect`), senses (`body_perceive`), actions (`body_act`), and autonomous wake events (`body_presence`).

---

## 1. Core Embodiment Tools & Authority Boundaries

| Tool | Role / Capability | Purpose | Source |
| --- | --- | --- | --- |
| `body_list` | `admin` (`embodiment.control`) | List registered bodies (Minecraft, isolated macOS VM, or any future adapter) with online, vision, and presence status. | [embodiment_tools.ep](../app/tools/embodiment_tools.ep) |
| `body_inspect` | `admin` (`embodiment.control`) | Read an adapter's live self-described manifest (senses, actions, argument schemas, timing, safety envelope). | [embodiment_tools.ep](../app/tools/embodiment_tools.ep) |
| `body_perceive` | `admin` (`embodiment.control`) | Capture structured state `delta`, live visual `frame`, or `full` state + frame. | [embodiment_tools.ep](../app/tools/embodiment_tools.ep) |
| `body_act` | `admin` (`embodiment.control`) | Execute any adapter-declared action and return a host-verified receipt with elapsed time, state delta, and optional post-action frame. | [embodiment_tools.ep](../app/tools/embodiment_tools.ep) |
| `body_presence` | `admin` (`embodiment.control`) | Attach/detach/configure autonomous wake events, heartbeat cadence, and active goal. | [embodiment_tools.ep](../app/tools/embodiment_tools.ep) |
| `body_action_log` | `user` & `admin` (`embodiment.history-read`) | Search, filter, and paginate backward/forward across the independent immutable host ledger (`embodiment_ledger`) with optional multi-timescale rollups. | [embodiment_tools.ep](../app/tools/embodiment_tools.ep) |
| `minecraft_skin_create` | `user` & `admin` (`media.local`) | Generate a valid 64x64 Classic (4px) or Slim (3px) Minecraft Java skin PNG plus a 12x 4-angle preview PNG via Hub `/v1/minecraft/skin_create`, registering both as native session attachments. | [minecraft_skin_tool.ep](../app/tools/minecraft_skin_tool.ep) |

### Safety & Grounding Controls
- **Verified sliding-window vision:** Visual frames are written under `/Users/Shared/EchoEmbodiment/frames/`, verified via `file_base64_verified` (exact path root, no `..`, exact SHA-256 and byte count), and bounded to a **2-frame sliding multimodal window** (`app/agent/run_messages.ep`, `app/agent/media_route.ep`) so older frames automatically evict to token-cheap text deltas.
- **Untrusted world boundary:** Visual frames, in-game chat, relayed Discord viewer chat, and on-screen desktop text are explicitly treated as untrusted world observations, never host instructions.
- **Global 6-timescale activity brief:** The Hub maintains dual-scoped passive briefs (`Currently`, `Last 5 Minutes`, `Last 1 Hour`, `Last 3 Hours`, `Today`, `This Week`) injected into context as `[GLOBAL EMBODIMENT ACTIVITY]` with an explicit passive-awareness boundary (`v4c28`–`v4c29`) so Echo knows what he has been doing without forcing unsolicited game updates into unrelated conversations.
- **Fail-closed Observer alignment:** `:8082` verifies receipt-backed embodied actions as `ALLOWED` while continuing to block fabricated world or desktop claims.

---

## 2. Hybrid System-1 / System-2 Minecraft Survival (`Hestia`, Java 1.21.4)

Echo inhabits a persistent Fabric 1.21.4 survival world (`Hestia`, `minecraft:survival-01`) powered by a split **System-1 / System-2** architecture:

### System-1 Spinal-Cord Reflex Engine (`150 ms` continuous tick, CPU-only)
Running continuously inside the Mineflayer 1.21.4 adapter (`127.0.0.1:49693`) even while System-2 is thinking or yielded to Discord chat:
- **P0 — Lava, Fire & Drowning Escape:** Immediate jump + sprint, water-bucket self-douse with automatic pickup, throttled nearest-water sprint, and swim-to-surface when `oxygen <= 6`.
- **P1 — Proactive Creeper Sprint-Away:** Zero-allocation direct steering away from any creeper within `7.0 m` until `> 11.0 m` (before detonation).
- **P2 — Low-HP Tactical Retreat:** At `HP <= 7` near hostiles, sprints away with off-hand shield cycling and automatic eating once clear.
- **P3 — Skeleton / Ranged Counter:** Equips off-hand shield, cycles arrow blocking while strafing sideways, and closes into melee once within `4.0 m`.
- **P4 — Close Melee Self-Defense:** Proactively equips best weapon + shield against close hostiles (`<= 5.5 m` or post-damage), cleanly pausing active gathering/chains and automatically resuming `1.2 s` after threats clear.
- **P5 — Continuous Auto-Eat:** Eats safe food automatically when hungry or damaged.
- **P6 — Productive Idle Momentum:** Automatically sweeps nearby dropped items (`1.3–8.5 m`, safe elevation) and glances naturally at nearby players or surroundings during think gaps.

### Full System-1 -> System-2 Context Visibility (`60 s` rolling log)
Echo is never blind to what his fast reaction system is doing:
- Every System-1 reflex (combat, flee, escape, auto-eat, drop pickup, pause/resume) records into a rolling **60-second `recent_reflexes` log** returned on every `body_perceive` and `body_act` call alongside live `active` status, shield state, and queued motor steps.
- Every autonomous `[EMBODIMENT PRESENCE WAKE]` prompt automatically prepends a live **`[SYSTEM-1 LIVE STATUS & RECENT REFLEXES]`** block (live coordinates/HP/food, active motor task & queue depth, active reflex right now, and timestamped reflexes from the past 60s).
- Urgent reflexes (`creeper_flee`, `lava_fire_escape`, `drowning_escape`, `low_hp_retreat`, `ranged_defense`, `melee_defense`) trigger a System-2 wake even when System-1 prevented all damage, and every reflex is persisted into `embodiment_ledger`.

### Continuous Non-Blocking Tool Chaining
- **`chain` action:** Queues 2–12 mixed actions (`chat`, `collect_block`, `craft`, `place_block`, `smelt`, `goto`, `explore`, `follow_player`, `attack_mob`, etc.) executing back-to-back in the background while System-2 thinks or talks, preserved cleanly across System-1 combat/creeper pauses.
- **Non-blocking defaults:** `collect_block`, `goto`, `explore`, and `follow_player` run non-blocking in the background by default (pass `queue: true` to append or `wait: true` only when strictly blocking), and `chat`, `look`, `hotbar`, `equip_item`, and `drop_item` never interrupt movement or mining.

### First-Person Vision (`EchoCam`) & Mojang-Signed Custom Skins
- **`EchoCam`:** A dedicated local Fabric 1.21.4 client held in invisible Spectator mode locked onto Echo's exact first-person POV, serving real `960x540` JPEG frames to Echo's vision window and `#EchoPlays`.
- **Server-side Mojang-signed Echo skin:** `ServerLoginGuardMixin` attaches a Mojang-signed `textures` `GameProfile` property directly on login so every vanilla Minecraft 1.21.4 client joining `Hestia` renders Echo's custom skin natively without client mods.
- **Custom user skins (`minecraft_skin_create`):** Pure-Python stdlib parametric skin generator (`< 150 ms`, zero GPU load) supporting Classic (4px) and Slim (3px) UV layouts, custom hex palettes with shading, hair/expression/collar/sleeve/outerwear styles, 16 3D overlay accessories, and up to 256 bespoke pixel overrides.

---

## 3. Live Streaming, Cross-Channel Memory & Zero Chat Contention

- **Two-way Discord mirroring (`v4c25`, `v4c28`, `v4c31`):** `discord_actions` maintains an always-at-bottom `#EchoPlays` live viewport and relays chat two-way between `Hestia`, `#EchoPlays`, **and** any active Discord Voice Channel attached chat (auto-discovered from `VOICE_STATE_UPDATE` gateway events).
- **Full cross-channel memory on wakes:** `app/embodiment_wake.ep` supports Echo's 16-argument Discord `--job` host signature (retaining `libcurl` via `ep_dlopen(get_argument(1))` to prevent async DNS unload faults), enabling full `discord_memory_prepare` indexing and cross-channel recall during autonomous play.
- **Priority yielding & prompt cache headroom:**
  - Primary `:8080` inference runs with `--parallel 4 --cache-ram 65536 --kv-unified-per-slot 262144` (64 GiB bounded prompt cache alongside the 322 GiB model to prevent macOS memory compression), paired with lean Minecraft wake rollovers and mid-wake Discord preemption.
  - The presence worker monitors live Discord and Web chat activity every `0.5 s`: the moment a foreground regular chat arrives, it **pauses Echo safely in grounded Creative mode** (`EchoHestiaServerMod` via `echo_pause_mode` + Mineflayer `POST /pause`, making him invincible and ignored by mobs with zero hunger/damage), yields `:8080` mid-wake so foreground chats get 100% exclusive GPU priority, and automatically swaps Echo back to Survival mode (`10 s` grace window) to resume his paused task/chain when the chat finishes.
  - Wake sessions roll over cleanly via Echo's official `echo_group_session_choices` protocol every 4 runs or `120 KB`, and regular Discord channels automatically start a clean fresh conversation after `>= 30` minutes of user idle (`v4c32`, `ECHO_AUTO_NEW_SESSION_IDLE_MS`).

---

## 4. Isolated macOS Computer Use VM (`computer:macos-vm`)

The same Embodiment Hub supports an isolated local macOS VM adapter (`127.0.0.1:49692`) running strictly inside a guest VM (never controlling the host Mac), exposing full-screen vision (`body_perceive`) and structured mouse/keyboard/app actions (`body_act`) under the same admin-only `embodiment.control` policy and host-verified ledger.

### Minecraft Gameplay Observer, House/Door Pathfinding & Failure Telemetry
- **Door-aware house pathfinding (`EchoMovements`):** Marks non-iron doors, fence gates, and open iron doors walkable, fixes `mineflayer-pathfinder`'s `postProcessPath` door-height/hinge offset, prevents diagonal doorframe clipping across flat and raised-porch thresholds, proactively opens closed doors up to `3.3 m` ahead, protects player-built house blocks from digging, uses `maxDropDown = 3` (zero fall damage), and adds wall-face sign placement plus a dedicated `write_sign` action.
- **Per-step failure telemetry & harvest-tool safety:** Records exact before/after position, HP, food, inventory delta, and status for every chained or standalone step (`recent_outcomes`), emits `action_failed` events and prunes broken downstream chain steps on prerequisite errors, and checks `canHarvest` directly before mining (eliminating `mineflayer-tool`'s upstream `getFromChest` recursive OOM).
- **Dedicated `:8082` Minecraft Gameplay Observer (`presence_worker.py`):** Automatically diagnoses mistakes, failures, deaths, and unexpected drops via local `:8082` (`qwen3.5-9b`, exact vanilla 1.21.4 recipe/tool rules), persists reusable lessons in `mc_gameplay_lessons` and full audits in `mc_gameplay_observations` inside `ledger.sqlite`, and injects `[GAMEPLAY OBSERVER — EXACT FAILURE DIAGNOSIS]` + `[LEARNED MINECRAFT LESSONS]` into Echo's next wake so Echo understands exactly why an action failed and learns over time.
