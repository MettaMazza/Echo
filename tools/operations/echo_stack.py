#!/usr/bin/env python3
"""Echo Full-Stack Auto-Discovering Controller (start | stop | restart | status | models | switch-model).

Zero hardcoded model dicts or per-model tuning:
  - Auto-discovers all GGUF models under ~/EchoModels and /Volumes/One Touch/Echo/models
  - Reads GGUF v2/v3 metadata headers directly (architecture, native context_length,
    split shard count, hybrid/SSM checkpoints, chat template reasoning support, vision mmproj)
  - Auto-sizes --cache-ram from host physical RAM and total model size while preserving
    100% of each model's native context window (--kv-unified-per-slot <native_ctx>)
  - Always uses --load-mode none (pinned RAM/Metal, zero USB mmap page-fault stalls) and
    private 0700 NVMe prompt cache directories under ~/EchoPromptCache/
  - Auto-reads Echo's currently configured default model from agent.sqlite on `start`
  - Idle-gates model swaps so active Discord turns are never interrupted
"""
import argparse
import ctypes
import json
import os
import pathlib
import plistlib
import re
import sqlite3
import struct
import tempfile
import subprocess
import sys
import time
import urllib.request

ADMIN = "/Library/PrivilegedHelperTools/local.echo.admin"
ACTIVE_JSON = pathlib.Path("/Library/Application Support/EchoRSI/releases/active.json")
MAINTENANCE_FLAG = pathlib.Path("/Library/Application Support/EchoRSI/maintenance")
INHERITANCE_FILE = pathlib.Path("/Volumes/One Touch/Echo/identity/echo-inheritance.txt")
LLAMA_SERVER = pathlib.Path(
    os.environ.get("ECHO_LLAMA_SERVER", "/PATH/TO/llama-server")
)

HOME = pathlib.Path.home()
LAUNCH_AGENTS_DIR = HOME / "Library" / "LaunchAgents"
PROMPT_CACHE_ROOT = HOME / "EchoPromptCache"
CANONICAL_PRIMARY_LABEL = "local.echo.primary-active"
OBSERVER_LABEL = "local.echo.observer"
OBSERVER_MODEL = HOME / "EchoModels" / "Qwen3.5-9B-Q8_0.gguf"
QOL_FLAGS_FILE = pathlib.Path("/Users/Shared/EchoData/qol_flags.json")
UID = os.getuid()

MODEL_SEARCH_ROOTS = [
    HOME / "EchoModels",
    pathlib.Path("/Volumes/One Touch/Echo/models"),
]

EXCLUDED_DIR_NAMES = {
    "qualification",
    ".cache",
    "__pycache__",
}

NON_CHAT_ARCH_SUBSTRINGS = (
    "bert",
    "nomic",
    "clip",
    "whisper",
    "tts",
    "codec",
    "audio",
    "rerank",
    "dflash",
)

DISCORD_DB = pathlib.Path("/Users/Shared/EchoData/discord-integration-20261020-123419/agent.sqlite")
WEB_DB = pathlib.Path("/Users/Shared/EchoData/mlx-browser-001.sqlite")

STOP_ORDER = [
    "gateway",
    "interaction_ack",
    "actions",
    "queue_controls",
    "activity",
    "agent",
    "web",
    "self-monitor",
    "rsi-controller",
]

START_ORDER = [
    "rsi-controller",
    "agent",
    "activity",
    "queue_controls",
    "actions",
    "interaction_ack",
    "gateway",
    "self-monitor",
]

# GGUF scalar type sizes in bytes (types 8=string, 9=array handled dynamically)
_GGUF_SCALAR_SIZES = {
    0: 1,  # UINT8
    1: 1,  # INT8
    2: 2,  # UINT16
    3: 2,  # INT16
    4: 4,  # UINT32
    5: 4,  # INT32
    6: 4,  # FLOAT32
    7: 1,  # BOOL
    10: 8, # UINT64
    11: 8, # INT64
    12: 8, # FLOAT64
}
_GGUF_UNPACK_FMT = {
    0: "<B", 1: "<b", 2: "<H", 3: "<h",
    4: "<I", 5: "<i", 6: "<f", 7: "<?",
    10: "<Q", 11: "<q", 12: "<d",
}


def read_gguf_metadata(path: pathlib.Path) -> dict:
    """Fast pure-Python GGUF v2/v3 header metadata reader (~2 ms, zero model loading)."""
    wanted_exact = {
        "general.architecture",
        "general.name",
        "general.basename",
        "general.size_label",
        "general.quantization_version",
        "general.file_type",
        "split.count",
        "split.no",
        "tokenizer.chat_template",
    }
    meta = {}
    max_kv = 65536
    max_str = 16 * 1024 * 1024
    max_arr = 10_000_000
    max_depth = 4
    with path.open("rb", buffering=4 * 1024 * 1024) as f:
        file_size = os.fstat(f.fileno()).st_size

        def _read_exact(n: int) -> bytes:
            if n < 0 or f.tell() + n > file_size:
                raise ValueError(f"Truncated GGUF header (need {n}B): {path}")
            data = f.read(n)
            if len(data) != n:
                raise ValueError(f"Unexpected EOF in GGUF header: {path}")
            return data

        magic = _read_exact(4)
        if magic != b"GGUF":
            raise ValueError(f"Not a GGUF file: {path}")
        version, _tensor_count, kv_count = struct.unpack("<IQQ", _read_exact(20))
        if version not in (2, 3):
            raise ValueError(f"Unsupported GGUF version {version}: {path}")
        if kv_count > max_kv:
            raise ValueError(f"Excessive GGUF kv_count {kv_count}: {path}")

        def skip_bytes(n: int):
            if n < 0 or f.tell() + n > file_size:
                raise ValueError(f"GGUF seek past EOF ({n}B): {path}")
            if n == 0:
                return
            if n <= 262144:
                _read_exact(n)
            else:
                f.seek(n, os.SEEK_CUR)

        def read_str(store: bool) -> str:
            (slen,) = struct.unpack("<Q", _read_exact(8))
            if slen > max_str:
                raise ValueError(f"Excessive GGUF string length {slen}: {path}")
            if store and slen <= 262144:
                return _read_exact(slen).decode("utf-8", errors="replace")
            skip_bytes(slen)
            return ""

        def skip_or_read(vtype: int, store: bool, depth: int = 0):
            if depth > max_depth:
                raise ValueError(f"Excessive GGUF array nesting depth: {path}")
            if vtype in _GGUF_SCALAR_SIZES:
                raw = _read_exact(_GGUF_SCALAR_SIZES[vtype])
                return struct.unpack(_GGUF_UNPACK_FMT[vtype], raw)[0] if store else None
            if vtype == 8:
                return read_str(store)
            if vtype == 9:
                elem_type, count = struct.unpack("<IQ", _read_exact(12))
                if count > max_arr:
                    raise ValueError(f"Excessive GGUF array count {count}: {path}")
                if elem_type in _GGUF_SCALAR_SIZES:
                    skip_bytes(_GGUF_SCALAR_SIZES[elem_type] * count)
                elif elem_type == 8:
                    for _ in range(count):
                        (slen,) = struct.unpack("<Q", _read_exact(8))
                        if slen > max_str:
                            raise ValueError(f"Excessive GGUF string length {slen}: {path}")
                        skip_bytes(slen)
                else:
                    for _ in range(count):
                        skip_or_read(elem_type, False, depth + 1)
                return None
            raise ValueError(f"Unknown GGUF value type {vtype}")

        has_hybrid_markers = False
        for _ in range(kv_count):
            (klen,) = struct.unpack("<Q", _read_exact(8))
            if klen > max_str:
                raise ValueError(f"Excessive GGUF key length {klen}: {path}")
            key = _read_exact(klen).decode("utf-8", errors="replace") if klen <= 512 else ""
            if klen > 512:
                skip_bytes(klen)
            (vtype,) = struct.unpack("<I", _read_exact(4))
            if (
                ".ssm." in key
                or "full_attention_interval" in key
                or "time_mix" in key
                or "sliding_window" in key
                or ".recurrent" in key
            ):
                has_hybrid_markers = True
            keep = (
                key in wanted_exact
                or key.endswith(".context_length")
                or key.endswith(".block_count")
                or key.endswith(".expert_count")
            )
            val = skip_or_read(vtype, keep)
            if keep and val is not None:
                meta[key] = val
        meta["_has_hybrid_markers"] = has_hybrid_markers
    return meta


def host_ram_mib() -> int:
    try:
        out = subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.memsize"], text=True).strip()
        return int(out) // (1024 * 1024)
    except Exception:
        return 524288  # fallback 512 GiB


def slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return s[:48] or "model"


def find_sibling_mmproj(model_file: pathlib.Path, search_root: pathlib.Path):
    """Auto-detect matching mmproj*.gguf in the same directory or parent directory (up to model root)."""
    candidates = []
    cur = model_file.parent
    for _ in range(3):
        if cur.exists():
            for p in sorted(cur.iterdir()):
                if (
                    p.is_file()
                    and not p.name.startswith("._")
                    and p.name.lower().endswith(".gguf")
                    and "mmproj" in p.name.lower()
                ):
                    candidates.append(p)
        if candidates or cur == search_root or cur == cur.parent:
            break
        cur = cur.parent
    if not candidates:
        return None
    # Prefer BF16/F16 over quantized mmproj if multiple exist
    candidates.sort(key=lambda p: (0 if ("bf16" in p.name.lower() or "f16" in p.name.lower()) else 1, p.name))
    return candidates[0]


def discover_models() -> list:
    """Auto-discover all chat-capable GGUF models across NVMe and USB roots."""
    discovered = []
    seen_real = set()
    split_re = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)

    for root in MODEL_SEARCH_ROOTS:
        if not root.exists():
            continue
        # Walk up to depth 3 inside each root
        for dirpath, dirnames, filenames in os.walk(root):
            dp = pathlib.Path(dirpath)
            rel_depth = len(dp.relative_to(root).parts)
            dirnames[:] = [
                d for d in sorted(dirnames)
                if not d.startswith(".") and d not in EXCLUDED_DIR_NAMES and rel_depth < 3
            ]
            ggufs = sorted(
                dp / fn for fn in filenames
                if not fn.startswith("._")
                and fn.lower().endswith(".gguf")
                and "mmproj" not in fn.lower()
            )
            if not ggufs:
                continue

            # Group split shards vs standalone GGUFs
            primaries = []
            for gf in ggufs:
                m = split_re.match(gf.name)
                if m:
                    idx = int(m.group(2))
                    if idx == 1:
                        primaries.append((gf, m.group(1), int(m.group(3))))
                else:
                    primaries.append((gf, gf.stem, 1))

            for primary_path, stem, expected_shards in primaries:
                rp = str(primary_path.resolve())
                if rp in seen_real:
                    continue
                if OBSERVER_MODEL.exists() and rp == str(OBSERVER_MODEL.resolve()):
                    continue
                seen_real.add(rp)

                # Check completeness (all shards present & no active HF .incomplete files in folder tree)
                shard_files = [primary_path]
                if expected_shards > 1:
                    shard_files = [
                        primary_path.parent / f"{stem}-{i:05d}-of-{expected_shards:05d}.gguf"
                        for i in range(1, expected_shards + 1)
                    ]
                present_shards = [sf for sf in shard_files if sf.is_file() and sf.stat().st_size > 0]
                top_model_dir = root / primary_path.relative_to(root).parts[0]
                has_active_download = False
                now_ts = time.time()
                dl_cache = top_model_dir / ".cache" / "huggingface" / "download"
                if dl_cache.exists():
                    for p in dl_cache.rglob("*.incomplete"):
                        try:
                            if now_ts - p.stat().st_mtime < 300:
                                has_active_download = True
                                break
                        except OSError:
                            pass
                complete = (len(present_shards) == expected_shards) and (not has_active_download)

                try:
                    meta = read_gguf_metadata(primary_path)
                except Exception:
                    continue

                arch = str(meta.get("general.architecture") or "").lower()
                if any(tok in arch for tok in NON_CHAT_ARCH_SUBSTRINGS) or "embed" in primary_path.name.lower():
                    continue

                native_ctx = int(meta.get(f"{arch}.context_length") or 0)
                if native_ctx <= 0:
                    for k, v in meta.items():
                        if k.endswith(".context_length") and isinstance(v, int) and v > 0:
                            native_ctx = v
                            break
                if native_ctx <= 0:
                    native_ctx = 131072

                mmproj = find_sibling_mmproj(primary_path, root)
                total_bytes = sum(sf.stat().st_size for sf in present_shards)
                if mmproj and mmproj.is_file():
                    total_bytes += mmproj.stat().st_size

                chat_tpl = str(meta.get("tokenizer.chat_template") or "")
                supports_reasoning_effort = "reasoning_effort" in chat_tpl
                has_hybrid = bool(meta.get("_has_hybrid_markers"))

                # Friendly display label & slug
                folder_name = top_model_dir.name
                display_name = str(meta.get("general.name") or folder_name)
                if folder_name.lower() not in display_name.lower():
                    label = f"{folder_name} ({arch})"
                else:
                    label = display_name
                slug = slugify(folder_name)
                is_omni_worker = "omni" in folder_name.lower()

                discovered.append({
                    "slug": slug,
                    "provider_id": f"llama-{slug}",
                    "label": label,
                    "folder": folder_name,
                    "model": str(primary_path),
                    "mmproj": str(mmproj) if mmproj else "",
                    "arch": arch,
                    "ctx": native_ctx,
                    "parallel": 4,
                    "shards_present": len(present_shards),
                    "shards_expected": expected_shards,
                    "complete": complete,
                    "size_gb": round(total_bytes / (1024 ** 3), 2),
                    "size_mib": int(total_bytes // (1024 * 1024)),
                    "storage": "NVMe" if str(primary_path).startswith(str(HOME)) else "USB",
                    "hybrid_checkpoints": has_hybrid,
                    "supports_reasoning_effort": supports_reasoning_effort,
                    "is_omni_worker": is_omni_worker,
                })

    # Prefer complete non-omni chat models first, NVMe before USB, alphabetically
    discovered.sort(key=lambda m: (1 if m["is_omni_worker"] else 0, 0 if m["complete"] else 1, 0 if m["storage"] == "NVMe" else 1, m["folder"].lower()))
    return discovered


def model_from_path(model_path: pathlib.Path) -> dict:
    """Build auto-detected model descriptor directly from an arbitrary GGUF path."""
    for m in discover_models():
        try:
            if pathlib.Path(m["model"]).resolve() == model_path.resolve():
                return m
        except Exception:
            if m["model"] == str(model_path):
                return m
    if not model_path.is_file():
        raise FileNotFoundError(f"Model file not found: {model_path}")
    meta = read_gguf_metadata(model_path)
    arch = str(meta.get("general.architecture") or "unknown").lower()
    native_ctx = int(meta.get(f"{arch}.context_length") or 131072)
    mmproj = find_sibling_mmproj(model_path, model_path.parent)
    split_re = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)
    sm = split_re.match(model_path.name)
    if sm:
        shards = [
            model_path.parent / f"{sm.group(1)}-{i:05d}-of-{int(sm.group(3)):05d}.gguf"
            for i in range(1, int(sm.group(3)) + 1)
            if (model_path.parent / f"{sm.group(1)}-{i:05d}-of-{int(sm.group(3)):05d}.gguf").is_file()
        ]
    else:
        shards = [model_path]
    total_bytes = sum(sf.stat().st_size for sf in shards) + (mmproj.stat().st_size if mmproj else 0)
    chat_tpl = str(meta.get("tokenizer.chat_template") or "")
    folder_name = model_path.parent.name
    slug = slugify(folder_name)
    return {
        "slug": slug,
        "provider_id": f"llama-{slug}",
        "label": str(meta.get("general.name") or folder_name),
        "folder": folder_name,
        "model": str(model_path),
        "mmproj": str(mmproj) if mmproj else "",
        "arch": arch,
        "ctx": native_ctx,
        "parallel": 4,
        "shards_present": len(shards),
        "shards_expected": int(sm.group(3)) if sm else 1,
        "complete": True,
        "size_gb": round(total_bytes / (1024 ** 3), 2),
        "size_mib": int(total_bytes // (1024 * 1024)),
        "storage": "NVMe" if str(model_path).startswith(str(HOME)) else "USB",
        "hybrid_checkpoints": bool(meta.get("_has_hybrid_markers")),
        "supports_reasoning_effort": "reasoning_effort" in chat_tpl,
        "is_omni_worker": False,
    }


def compute_auto_cache_ram_mib(cfg: dict) -> int:
    """Auto-size RAM prompt cache from actual host memory & model size (never starves macOS/Metal)."""
    total_mib = host_ram_mib()
    # Keep weights + KV + cache_ram comfortably inside macOS Metal wired ceiling (~75% RAM)
    headroom_mib = total_mib - cfg["size_mib"] - 81920
    if headroom_mib >= 262144:
        return 131072  # 128 GiB for compact models on 512 GiB host
    if headroom_mib >= 131072:
        return 65536   # 64 GiB standard (e.g. Qwen3.8 ~176 GiB)
    if headroom_mib >= 49152:
        return 32768   # 32 GiB for ultra-large models (e.g. Kimi-K2.6 ~318 GiB)
    return max(8192, headroom_mib // 2)


def http_json(url: str, timeout: float = 4.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception as ex:
        return 0, {"error": str(ex)}


def admin(*args, check: bool = False):
    p = subprocess.run(["sudo", "-n", ADMIN, *args], capture_output=True, text=True, timeout=120)
    if check and p.returncode != 0:
        raise RuntimeError(f"local.echo.admin {' '.join(args)} failed (rc={p.returncode}): {p.stdout.strip()} {p.stderr.strip()}")
    return p


def current_instance_label() -> str:
    try:
        txt = INHERITANCE_FILE.read_text(encoding="utf-8")
        m = re.search(r"##\s+Current Instance\s+[—-]\s+(Echo V\d+)", txt)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "Echo (unknown)"


def read_configured_default_model():
    """Read Echo's currently configured default :8080 model directly from agent.sqlite."""
    for dbp in (DISCORD_DB, WEB_DB):
        if not dbp.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5.0)
            row = con.execute(
                "SELECT p.identity, p.label, p.profile "
                "FROM echo_provider_default d "
                "JOIN echo_provider_profiles p ON p.identity = d.identity "
                "WHERE d.singleton = 1"
            ).fetchone()
            con.close()
            if row:
                prof = json.loads(row[2])
                if prof.get("port") == 8080 and prof.get("model"):
                    m = model_from_path(pathlib.Path(prof["model"]))
                    m["provider_id"] = row[0]
                    return m
        except Exception:
            continue
    # Fallback: first complete non-omni discovered model
    for m in discover_models():
        if m["complete"] and not m["is_omni_worker"]:
            return m
    raise RuntimeError("No configured or complete GGUF model found.")


def list_primary_user_plists() -> list:
    if not LAUNCH_AGENTS_DIR.exists():
        return []
    return sorted(LAUNCH_AGENTS_DIR.glob("local.echo.primary*.plist"))


def loaded_primary_labels() -> list:
    out = []
    for p in list_primary_user_plists():
        label = p.stem
        if subprocess.run(["launchctl", "print", f"gui/{UID}/{label}"], capture_output=True).returncode == 0:
            out.append(label)
    return out


def llama_8080_pids() -> list:
    out = subprocess.check_output(["ps", "-axo", "pid=,rss=,command="], text=True)
    res = []
    for line in out.splitlines():
        if "llama-server" in line and "--port 8080" in line:
            parts = line.strip().split(None, 2)
            res.append((int(parts[0]), int(parts[1]), parts[2]))
    return res


def live_active_runs(con: sqlite3.Connection) -> list:
    """Return genuinely active runs, excluding archived stopped-autonomy recovery boundaries."""
    return con.execute(
        "SELECT r.run, r.state FROM echo_runs r "
        "WHERE r.state IN ('generating','tools') "
        "   OR (r.state = 'ready' "
        "       AND r.run != 'discord-command:interaction:1578556117301067776' "
        "       AND NOT EXISTS ("
        "           SELECT 1 FROM echo_events q "
        "           JOIN echo_events o ON o.event = q.event || ':done' "
        "           WHERE q.kind = 'autonomy_summary_requested' "
        "             AND json_extract(q.payload, '$.run_id') = r.run "
        "             AND o.kind = 'autonomy_summary_outcome' "
        "             AND json_extract(o.payload, '$.status') = 'enqueued' "
        "             AND NOT EXISTS ("
        "                 SELECT 1 FROM echo_events later "
        "                 WHERE later.session = q.session AND later.sequence > q.sequence "
        "                   AND later.kind IN ('autonomy_enabled','user_guidance','guidance_received')"
        "             )"
        "       ))"
    ).fetchall()


def wait_for_idle_turn(timeout_s: int = 600):
    t0 = time.monotonic()
    last = ""
    while time.monotonic() - t0 < timeout_s:
        runs = []
        if DISCORD_DB.exists():
            try:
                con = sqlite3.connect(f"file:{DISCORD_DB}?mode=ro", uri=True, timeout=5.0)
                runs = live_active_runs(con)
                con.close()
            except Exception:
                pass
        busy = []
        code, slots = http_json("http://127.0.0.1:8080/slots", timeout=3.0)
        if code == 200 and isinstance(slots, list):
            busy = [s["id"] for s in slots if s.get("is_processing")]
        if not runs and not busy:
            return
        msg = f"runs={runs} busy_slots={busy}"
        if msg != last:
            print(f"  Waiting for active Echo turn to finish ({msg})...", flush=True)
            last = msg
        time.sleep(3.0)
    raise TimeoutError("Timed out waiting for active Echo turn to finish (pass --force to override).")


def write_primary_plist(cfg: dict) -> pathlib.Path:
    """Write canonical local.echo.primary-active.plist auto-tuned from GGUF metadata."""
    if not pathlib.Path(cfg["model"]).is_file():
        raise FileNotFoundError(f"Model file missing: {cfg['model']}")
    if cfg["mmproj"] and not pathlib.Path(cfg["mmproj"]).is_file():
        raise FileNotFoundError(f"Vision mmproj file missing: {cfg['mmproj']}")

    PROMPT_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(PROMPT_CACHE_ROOT, 0o700)
    # Single canonical cache dir so llama-server's server_prompt_shared automatically
    # shm_unlink()s previous-model POSIX shared memory slots on switch (prevents 64 GiB/model shm leaks).
    cache_dir = PROMPT_CACHE_ROOT / "primary-active"
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cache_dir, 0o700)

    cache_ram_mib = compute_auto_cache_ram_mib(cfg)
    ckpt_min_step = "1024" if cfg["hybrid_checkpoints"] else "8192"
    ctx_ckpts = "128" if cfg["hybrid_checkpoints"] else "32"

    args = [
        str(LLAMA_SERVER),
        "--model", cfg["model"],
    ]
    if cfg["mmproj"]:
        args += ["--mmproj", cfg["mmproj"]]
    args += [
        "--host", "127.0.0.1",
        "--port", "8080",
        "--predict", "-1",
        "--fit", "off",
        "--lazy-mode", "off",
        "--load-mode", "none",
        "--parallel", str(cfg["parallel"]),
        "--flash-attn", "auto",
        "--cache-ram", str(cache_ram_mib),
        "--kv-unified-per-slot", str(cfg["ctx"]),
        "--checkpoint-min-step", ckpt_min_step,
        "--ctx-checkpoints", ctx_ckpts,
        "--alias", cfg["model"],
        "--ubatch-size", "2048",
        "--threads", "1",
        "--threads-batch", "24",
    ]
    if cfg["supports_reasoning_effort"]:
        args += ["--reasoning-effort", "xhigh"]

    plist_path = LAUNCH_AGENTS_DIR / f"{CANONICAL_PRIMARY_LABEL}.plist"
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    plist_obj = {
        "Label": CANONICAL_PRIMARY_LABEL,
        "ProgramArguments": args,
        "EnvironmentVariables": {
            "ECHO_PROMPT_CACHE_DIR": str(cache_dir),
            "ECHO_PROMPT_CACHE_ID": f"{cfg['slug']}-primary-v1",
        },
        "KeepAlive": True,
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "Nice": 0,
        "LowPriorityIO": False,
        "ThrottleInterval": 5,
        "StandardOutPath": str(HOME / "Library" / "Logs" / f"{CANONICAL_PRIMARY_LABEL}.out.log"),
        "StandardErrorPath": str(HOME / "Library" / "Logs" / f"{CANONICAL_PRIMARY_LABEL}.err.log"),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".echo-plist-", suffix=".tmp", dir=str(plist_path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            plistlib.dump(plist_obj, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, plist_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return plist_path


def cleanup_legacy_shm_caches():
    """Unlink any legacy per-dir POSIX shm prompt caches so stopped models never leak RAM."""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.shm_unlink.argtypes = [ctypes.c_char_p]
        libc.shm_unlink.restype = ctypes.c_int
        # Legacy XXH3_64bits hashes of old per-model cache dirs (primary, gemma4, primary-qwen38)
        for prefix_hex in ("30e80eb7", "10460ef5", "112399fb"):
            for i in range(16):
                libc.shm_unlink(f"/echo{prefix_hex}u{UID}s{i}".encode("ascii"))
    except Exception:
        pass


def stop_all_primary_servers():
    """Stop root local.echo.primary and any user local.echo.primary* LaunchAgents cleanly."""
    admin("stop", "primary", check=False)
    for label in loaded_primary_labels():
        subprocess.run(["launchctl", "bootout", f"gui/{UID}/{label}"], capture_output=True)
    # Disable any legacy non-canonical primary plists so they never race on reboot
    for p in list_primary_user_plists():
        if p.stem != CANONICAL_PRIMARY_LABEL:
            disabled = p.with_name(p.name + ".disabled")
            try:
                p.replace(disabled)
            except Exception:
                pass
    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        if not llama_8080_pids():
            cleanup_legacy_shm_caches()
            return
        time.sleep(1.0)
    raise RuntimeError(f"Port 8080 still occupied after stopping primary servers: {llama_8080_pids()}")


def ensure_primary_running(cfg: dict, timeout_s: int = 3600):
    """Ensure :8080 is serving `cfg` without reloading if it is already live with the same model."""
    c, d = http_json("http://127.0.0.1:8080/health", timeout=3.0)
    if c == 200 and d.get("status") == "ok":
        _, props = http_json("http://127.0.0.1:8080/props", timeout=4.0)
        live_alias = props.get("model_alias") or props.get("model_path") or ""
        try:
            same = pathlib.Path(live_alias).resolve() == pathlib.Path(cfg["model"]).resolve()
        except Exception:
            same = live_alias == cfg["model"]
        if same:
            print(f"  [1/5] 127.0.0.1:8080 already serving {cfg['label']} — keeping resident in RAM.", flush=True)
            return

    stop_all_primary_servers()
    plist_path = write_primary_plist(cfg)
    print(
        f"  [1/5] Bootstrapping {CANONICAL_PRIMARY_LABEL} ({cfg['label']}, ctx={cfg['ctx']}, "
        f"cache_ram={compute_auto_cache_ram_mib(cfg)} MiB, load-mode=none, NVMe cache)...",
        flush=True,
    )
    subprocess.run(["launchctl", "bootstrap", f"gui/{UID}", str(plist_path)], check=True)

    deadline = time.monotonic() + timeout_s
    t0 = time.monotonic()
    last_log = 0.0
    while time.monotonic() < deadline:
        code, data = http_json("http://127.0.0.1:8080/health", timeout=3.0)
        if code == 200 and data.get("status") == "ok":
            print(f"        127.0.0.1:8080 healthy in {time.monotonic() - t0:.1f}s.", flush=True)
            return
        procs = llama_8080_pids()
        if time.monotonic() - t0 > 10.0 and not procs:
            raise RuntimeError(
                f"Primary llama-server exited during startup. Check ~/Library/Logs/{CANONICAL_PRIMARY_LABEL}.err.log"
            )
        now = time.monotonic()
        if now - last_log >= 20.0:
            rss_gb = (procs[0][1] / 1024 / 1024) if procs else 0.0
            print(f"        loading weights into RAM... ({int(now - t0)}s elapsed, RSS={rss_gb:.1f} GiB)", flush=True)
            last_log = now
        time.sleep(2.5)
    raise TimeoutError(f"Primary model on 127.0.0.1:8080 did not become healthy within {timeout_s}s")


def write_observer_plist() -> pathlib.Path:
    """Write LaunchAgent plist for Echo's dedicated live Observer on 127.0.0.1:8082."""
    if not OBSERVER_MODEL.is_file():
        raise FileNotFoundError(f"Observer model missing: {OBSERVER_MODEL}")
    args = [
        str(LLAMA_SERVER),
        "--model", str(OBSERVER_MODEL),
        "--host", "127.0.0.1",
        "--port", "8082",
        "--predict", "320",
        "--fit", "off",
        "--lazy-mode", "off",
        "--load-mode", "none",
        "--parallel", "2",
        "--flash-attn", "auto",
        "--cache-ram", "4096",
        "--kv-unified-per-slot", "16384",
        "--alias", "qwen3.5-9b",
        "--ubatch-size", "2048",
        "--threads", "1",
        "--threads-batch", "8",
        "--reasoning-budget", "0",
    ]
    plist_path = LAUNCH_AGENTS_DIR / f"{OBSERVER_LABEL}.plist"
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    plist_obj = {
        "Label": OBSERVER_LABEL,
        "ProgramArguments": args,
        "KeepAlive": True,
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "Nice": 0,
        "LowPriorityIO": False,
        "ThrottleInterval": 5,
        "StandardOutPath": str(HOME / "Library" / "Logs" / f"{OBSERVER_LABEL}.out.log"),
        "StandardErrorPath": str(HOME / "Library" / "Logs" / f"{OBSERVER_LABEL}.err.log"),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".echo-plist-", suffix=".tmp", dir=str(plist_path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            plistlib.dump(plist_obj, f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, plist_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return plist_path


def stop_observer_server():
    """Stop the dedicated live Observer on 127.0.0.1:8082 cleanly."""
    subprocess.run(["launchctl", "bootout", f"gui/{UID}/{OBSERVER_LABEL}"], capture_output=True)


def ensure_observer_running(timeout_s: int = 120):
    """Ensure Echo's dedicated Qwen3.5-9B Observer is healthy on 127.0.0.1:8082."""
    c, d = http_json("http://127.0.0.1:8082/health", timeout=3.0)
    if c == 200 and d.get("status") == "ok":
        print("  [2/6] Observer (127.0.0.1:8082) already healthy — keeping resident in RAM.", flush=True)
        return
    if not OBSERVER_MODEL.is_file():
        print(f"  [2/6] Observer model not found at {OBSERVER_MODEL} — skipping :8082.", flush=True)
        return
    plist_path = write_observer_plist()
    subprocess.run(["launchctl", "bootout", f"gui/{UID}/{OBSERVER_LABEL}"], capture_output=True)
    print(f"  [2/6] Bootstrapping {OBSERVER_LABEL} (Qwen3.5-9B-Q8_0 on 127.0.0.1:8082)...", flush=True)
    subprocess.run(["launchctl", "bootstrap", f"gui/{UID}", str(plist_path)], check=True)
    t0 = time.monotonic()
    if not wait_http_ok("http://127.0.0.1:8082/health", "status", "ok", timeout_s=timeout_s):
        raise RuntimeError(f"Observer server on 127.0.0.1:8082 did not become healthy within {timeout_s}s")
    print(f"        127.0.0.1:8082 healthy in {time.monotonic() - t0:.1f}s.", flush=True)


def wait_http_ok(url: str, key: str, expected: str, timeout_s: int = 60):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        code, data = http_json(url, timeout=3.0)
        if code == 200 and data.get(key) == expected:
            return True
        time.sleep(1.0)
    return False


def register_provider_in_db(db_path: pathlib.Path, cfg: dict) -> str:
    """Register (or reuse exact matching model row) & set default in Echo SQLite DB."""
    if not db_path.exists():
        return cfg["provider_id"]
    profile_json = json.dumps({"adapter": "llama.cpp", "model": cfg["model"], "port": 8080}, separators=(",", ":")) + "\n"
    con = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        con.execute("BEGIN IMMEDIATE;")
        # Reuse existing immutable profile if an exact port-8080 match for this model already exists
        chosen_id = None
        for ident, _lbl, prof_str in con.execute("SELECT identity, label, profile FROM echo_provider_profiles").fetchall():
            try:
                pj = json.loads(prof_str)
                if pj.get("port") == 8080 and pj.get("model") == cfg["model"]:
                    chosen_id = ident
                    break
            except Exception:
                continue
        if chosen_id is None:
            chosen_id = cfg["provider_id"]
            # Avoid colliding with an immutable existing identity pointing to a different model
            suffix = 1
            while con.execute("SELECT 1 FROM echo_provider_profiles WHERE identity=?", (chosen_id,)).fetchone():
                suffix += 1
                chosen_id = f"{cfg['provider_id']}-{suffix}"
            con.execute(
                "INSERT INTO echo_provider_profiles(identity,label,profile) VALUES(?,?,?)",
                (chosen_id, cfg["label"], profile_json),
            )
        con.execute(
            "INSERT INTO echo_provider_default(singleton,identity) VALUES(1,?) "
            "ON CONFLICT(singleton) DO UPDATE SET identity=excluded.identity",
            (chosen_id,),
        )
        con.commit()
        return chosen_id
    finally:
        con.close()


def cmd_models():
    models = discover_models()
    live_model = ""
    c, d = http_json("http://127.0.0.1:8080/health", timeout=2.0)
    if c == 200 and d.get("status") == "ok":
        _, props = http_json("http://127.0.0.1:8080/props", timeout=3.0)
        live_model = props.get("model_alias") or props.get("model_path") or ""

    print("=== Auto-Discovered Echo Models (zero hardcoding) ===")
    if not models:
        print("  (none found in ~/EchoModels or /Volumes/One Touch/Echo/models)")
        return
    for i, m in enumerate(models, 1):
        active = ""
        try:
            if live_model and pathlib.Path(live_model).resolve() == pathlib.Path(m["model"]).resolve():
                active = " [LIVE]"
        except Exception:
            pass
        status = "ready" if m["complete"] else f"downloading {m['shards_present']}/{m['shards_expected']} shards"
        vis = "vision" if m["mmproj"] else "text-only"
        role = " (omni-worker)" if m["is_omni_worker"] else ""
        print(
            f"  {i}. {m['folder']}{active}{role}\n"
            f"     arch={m['arch']} | ctx={m['ctx']:,} | {m['size_gb']:.1f} GB ({m['storage']}) | {vis} | {status}"
        )


def resolve_model_query(query: str) -> dict:
    p = pathlib.Path(query).expanduser()
    if p.is_file():
        return model_from_path(p)
    models = discover_models()
    if query.isdigit():
        idx = int(query) - 1
        if 0 <= idx < len(models):
            return models[idx]
        raise ValueError(f"Model number {query} out of range (1..{len(models)}).")
    q = query.strip().lower()
    exact = [m for m in models if q in (m["slug"].lower(), m["folder"].lower(), m["provider_id"].lower())]
    if len(exact) == 1:
        return exact[0]
    matches = [m for m in models if q in m["folder"].lower() or q in m["label"].lower() or q in m["slug"].lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"No discovered model matches '{query}'. Run `echo_stack.py models` to list available models.")
    names = ", ".join(m["folder"] for m in matches)
    raise ValueError(f"Ambiguous model '{query}'; matches: {names}")


def cmd_start():
    print(f"=== Starting Echo Full Stack ({current_instance_label()}) ===", flush=True)
    cfg = read_configured_default_model()
    if cfg["storage"] == "USB" and not os.path.ismount("/Volumes/One Touch"):
        raise RuntimeError("/Volumes/One Touch is not mounted. Connect the external drive first.")

    ensure_primary_running(cfg)
    ensure_observer_running()

    print("  [3/6] Checking embedding service (127.0.0.1:8081)...", flush=True)
    if not wait_http_ok("http://127.0.0.1:8081/health", "status", "ok", timeout_s=5):
        admin("start", "embedding", check=False)
        if not wait_http_ok("http://127.0.0.1:8081/health", "status", "ok", timeout_s=45):
            raise RuntimeError("Embedding server on 127.0.0.1:8081 is not healthy")
    print("        127.0.0.1:8081 healthy.", flush=True)

    print("  [4/6] Starting Web UI (127.0.0.1:49675)...", flush=True)
    if not wait_http_ok("http://127.0.0.1:49675/health", "status", "ready", timeout_s=3):
        admin("start", "web", check=False)
    if not wait_http_ok("http://127.0.0.1:49675/health", "status", "ready", timeout_s=45):
        raise RuntimeError("Echo Web UI on 127.0.0.1:49675 did not report ready")
    print("        127.0.0.1:49675 ready.", flush=True)

    print("  [5/6] Clearing maintenance mode...", flush=True)
    admin("maintenance", "off", check=True)

    print("  [6/6] Starting Echo services in dependency order...", flush=True)
    for svc in START_ORDER:
        p = admin("start", svc, check=False)
        state = "ok" if p.returncode == 0 else f"rc={p.returncode}"
        print(f"        {svc:18s} -> {state}", flush=True)

    time.sleep(1.5)
    print("", flush=True)
    cmd_status()


def cmd_stop(keep_model: bool = False, force: bool = False):
    print(f"=== Stopping Echo Full Stack ({current_instance_label()}) ===", flush=True)
    if not force:
        wait_for_idle_turn(timeout_s=300)
    print("  [1/3] Entering maintenance mode...", flush=True)
    admin("maintenance", "on", check=False)

    print("  [2/3] Stopping Echo services cleanly in reverse order...", flush=True)
    for svc in STOP_ORDER:
        p = admin("stop", svc, check=False)
        state = "stopped" if p.returncode == 0 else f"rc={p.returncode}"
        print(f"        {svc:18s} -> {state}", flush=True)

    if keep_model:
        print("  [3/3] Keeping primary (:8080) and observer (:8082) loaded in RAM (--keep-model).", flush=True)
    else:
        print("  [3/3] Unloading primary (:8080) and observer (:8082)...", flush=True)
        stop_all_primary_servers()
        stop_observer_server()

    time.sleep(1.0)
    print("", flush=True)
    cmd_status()


def cmd_switch_model(query: str, force: bool = False):
    cfg = resolve_model_query(query)
    if not cfg["complete"]:
        raise RuntimeError(
            f"Refusing to switch to incomplete model '{cfg['folder']}' "
            f"({cfg['shards_present']}/{cfg['shards_expected']} shards present or download still active)."
        )
    print(
        f"=== Switching Echo Primary Model -> {cfg['label']} "
        f"(arch={cfg['arch']}, ctx={cfg['ctx']:,}, {cfg['size_gb']:.1f} GB {cfg['storage']}, "
        f"vision={'yes' if cfg['mmproj'] else 'no'}, cache_ram={compute_auto_cache_ram_mib(cfg)} MiB) ===",
        flush=True,
    )
    if not force:
        wait_for_idle_turn(timeout_s=600)
    print("  Pausing intake and stopping agent during model swap...", flush=True)
    admin("maintenance", "on", check=False)
    admin("stop", "agent", check=False)
    stop_all_primary_servers()
    ensure_primary_running(cfg)
    id_disc = register_provider_in_db(DISCORD_DB, cfg)
    id_web = register_provider_in_db(WEB_DB, cfg)
    print(f"  Updated defaults: Discord={id_disc}, Web={id_web}", flush=True)
    admin("restart", "web", check=False)
    cmd_start()


def cmd_status():
    print(f"=== Echo Stack Status ({current_instance_label()}) ===", flush=True)
    rel = "unknown"
    try:
        rel = pathlib.Path(json.loads(ACTIVE_JSON.read_text())["source_root"]).parent.name
    except Exception:
        pass
    print(f"  Active release : {rel}")
    print(f"  Maintenance    : {'ON (paused)' if MAINTENANCE_FLAG.exists() else 'OFF (live)'}")

    c8080, d8080 = http_json("http://127.0.0.1:8080/health")
    if c8080 == 200 and d8080.get("status") == "ok":
        _, props = http_json("http://127.0.0.1:8080/props")
        _, slots = http_json("http://127.0.0.1:8080/slots")
        model = pathlib.Path(props.get("model_alias") or props.get("model_path") or "?").name
        n_ctx = props.get("default_generation_settings", {}).get("n_ctx", "?")
        vis = props.get("modalities", {}).get("vision", False)
        slot_desc = ", ".join(f"s{s['id']}:{'BUSY' if s['is_processing'] else 'idle'}" for s in (slots if isinstance(slots, list) else []))
        print(f"  Primary (:8080): OK  ({model}, ctx={n_ctx}, vision={vis}, slots=[{slot_desc}])")
    else:
        print(f"  Primary (:8080): DOWN ({d8080.get('error') or d8080})")

    c8081, d8081 = http_json("http://127.0.0.1:8081/health")
    print(f"  Embed   (:8081): {'OK' if (c8081 == 200 and d8081.get('status') == 'ok') else 'DOWN'}")

    c8082, d8082 = http_json("http://127.0.0.1:8082/health")
    obs_flag = "unknown"
    try:
        qf = json.loads(QOL_FLAGS_FILE.read_text(encoding="utf-8"))
        obs_flag = "ON" if qf.get("live_observer") else "OFF"
    except Exception:
        pass
    if c8082 == 200 and d8082.get("status") == "ok":
        _, oprops = http_json("http://127.0.0.1:8082/props")
        omodel = pathlib.Path(oprops.get("model_alias") or oprops.get("model_path") or "qwen3.5-9b").name
        print(f"  Observer(:8082): OK  ({omodel}, live_observer={obs_flag})")
    else:
        print(f"  Observer(:8082): DOWN (live_observer={obs_flag})")

    c49675, d49675 = http_json("http://127.0.0.1:49675/health")
    print(f"  Web UI (:49675): {'READY (http://127.0.0.1:49675)' if (c49675 == 200 and d49675.get('status') == 'ready') else 'DOWN'}")

    ps = subprocess.check_output(["ps", "-axo", "pid,command"], text=True)
    checks = [
        ("web", "/source/server 49675"),
        ("discord_agent", "/source/discord_agent "),
        ("discord_activity", "/source/discord_activity "),
        ("queue_controls", "/source/discord_queue_controls "),
        ("gateway", "/source/discord_gateway "),
        ("actions", "/source/discord_actions "),
        ("interaction_ack", "/source/discord_interaction_ack "),
        ("rsi_controller", "/EchoRSI/bin/rsi_controller "),
        ("self_monitor", "/app/monitor/worker.py "),
    ]
    running, down = [], []
    for name, needle in checks:
        if any(needle in line for line in ps.splitlines()):
            running.append(name)
        else:
            down.append(name)
    print(f"  Services UP ({len(running)}/{len(checks)}): {', '.join(running) if running else 'none'}")
    if down:
        print(f"  Services DOWN  : {', '.join(down)}")

    for label, dbp in (("Discord DB", DISCORD_DB), ("Web DB", WEB_DB)):
        try:
            con = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
            ev = con.execute("SELECT COUNT(*) FROM echo_events").fetchone()[0]
            active = len(live_active_runs(con))
            prov = con.execute("SELECT identity FROM echo_provider_default WHERE singleton=1").fetchone()
            con.close()
            print(f"  {label:14s} : provider={prov[0] if prov else 'none'} | events={ev} | active_runs={active}")
        except Exception as ex:
            print(f"  {label:14s} : unreadable ({ex})")


def cmd_menu():
    """Interactive one-click launcher menu."""
    while True:
        print("\n============================================")
        cmd_status()
        print("============================================")
        print("  [1] Start Echo (auto-uses configured model)")
        print("  [2] Stop Echo (keep model loaded in RAM)")
        print("  [3] Full Stop (unload model too)")
        print("  [4] Restart Echo services (keep model in RAM)")
        print("  [5] Switch Model (auto-discovered list)")
        print("  [6] Refresh Status")
        print("  [q] Quit")
        choice = input("\nChoose action: ").strip().lower()
        try:
            if choice == "1":
                cmd_start()
            elif choice == "2":
                cmd_stop(keep_model=True)
            elif choice == "3":
                cmd_stop(keep_model=False)
            elif choice == "4":
                cmd_stop(keep_model=True)
                cmd_start()
            elif choice == "5":
                print("")
                cmd_models()
                sel = input("\nEnter model number or name (blank to cancel): ").strip()
                if sel:
                    cmd_switch_model(sel)
            elif choice == "6":
                continue
            elif choice in ("q", "quit", "exit"):
                return
            else:
                print("Invalid choice.")
        except Exception as ex:
            print(f"\nERROR: {ex}")


def main():
    ap = argparse.ArgumentParser(description="Auto-discovering one-click controller for Echo")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("start", help="Start the entire Echo stack using the currently configured model")
    p_stop = sub.add_parser("stop", help="Stop Echo cleanly")
    p_stop.add_argument("--keep-model", action="store_true", help="Keep primary model loaded in RAM")
    p_stop.add_argument("--force", action="store_true", help="Do not wait for active turn")
    p_rst = sub.add_parser("restart", help="Restart Echo services (keeps model loaded by default)")
    p_rst.add_argument("--reload-model", action="store_true", help="Also unload and reload primary model")
    p_rst.add_argument("--force", action="store_true", help="Do not wait for active turn")
    sub.add_parser("status", help="Inspect full Echo stack status")
    sub.add_parser("models", help="List all auto-discovered GGUF models on NVMe + USB")
    p_sw = sub.add_parser("switch-model", help="Switch primary model by number, name, or .gguf path")
    p_sw.add_argument("model", help="Model number from `models`, folder/name substring, or path to .gguf")
    p_sw.add_argument("--force", action="store_true", help="Do not wait for active turn")
    sub.add_parser("menu", help="Open interactive one-click launcher menu")

    args = ap.parse_args()
    cmd = args.cmd or "menu"
    if cmd == "start":
        cmd_start()
    elif cmd == "stop":
        cmd_stop(keep_model=args.keep_model, force=args.force)
    elif cmd == "restart":
        cmd_stop(keep_model=not args.reload_model, force=args.force)
        cmd_start()
    elif cmd == "status":
        cmd_status()
    elif cmd == "models":
        cmd_models()
    elif cmd == "switch-model":
        cmd_switch_model(args.model, force=args.force)
    elif cmd == "menu":
        cmd_menu()


if __name__ == "__main__":
    main()
