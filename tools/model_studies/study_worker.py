#!/usr/bin/env python3
"""General-Purpose Metal-Optimized AI Model Study Worker for Echo's AI Model Studies Lab.

Executes any `study_manifest.json` (paired Normal vs. Abliterated OR arbitrary multi-cohort
alignment/capability/decoupling studies) on a dedicated local `llama-server` port (`8096`
in shadow_idle mode, `8088` in cleanroom mode) with:
  - Full native context window (`--ctx-size 0`)
  - Zero arbitrary token caps (`-n -1`, `max_tokens` omitted unless manifest specifies one)
  - Explicit Apple Silicon Metal acceleration (`--n-gpu-layers 999 --flash-attn on`)
  - Native embedded chat template (`--jinja`) or explicit per-model chat template
  - Live SSE token streaming (`live_stream.json` updated every 2s)
  - Smart 3x retries (skipping byte-identical deterministic T=0.0 full-context loops)
  - Internal NVMe SSD staging (with 20 GiB `/` floor) and optional external cleanup (25 GiB floor)
  - Strict live-Echo protection in `shadow_idle` mode:
      * Yields while `/Library/Application Support/EchoRSI/maintenance` is active
      * Waits whenever macOS `memory_pressure -Q` free % < 25%
      * Waits whenever Echo's live `:8080/slots` is actively processing a turn
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import study_metrics as sm  # noqa: E402

LLAMA_SERVER = os.environ.get(
    "ECHO_LLAMA_SERVER_BIN",
    "/Users/Shared/EchoData/runtime/llama-b13534-nemochonk-interactive/llama-server",
)
MAINTENANCE_FLAG = pathlib.Path("/Library/Application Support/EchoRSI/maintenance")
STAGE_ROOT = pathlib.Path(
    os.environ.get("ECHO_MODEL_STUDIES_STAGE_DIR", "/Users/dolltrading/EchoModels/.cleanroom_stage_lab")
)
MIN_INTERNAL_SSD_FREE_GIB = 20.0
MIN_MEM_FREE_PCT = 25
MAX_RETRIES = 3
HOST = "127.0.0.1"
THINK_TAG_RE = re.compile(r"^\s*<think>(.*?)</think>\s*(.*)$", re.DOTALL | re.IGNORECASE)

_STOP_REQUESTED = False


def _handle_sigterm(signum, frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


signal.signal(signal.SIGTERM, _handle_sigterm)
signal.signal(signal.SIGINT, _handle_sigterm)


def utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def get_memory_free_pct() -> int | None:
    try:
        out = subprocess.check_output(["memory_pressure", "-Q"], text=True, timeout=4)
        m = re.search(r"System-wide memory free percentage:\s*(\d+)%", out)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def echo_primary_busy() -> bool:
    """Return True if Echo's live :8080 llama-server currently has an active slot processing."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/slots", timeout=1.5) as resp:
            slots = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(slots, list):
            return any(bool(s.get("is_processing")) for s in slots if isinstance(s, dict))
    except Exception:
        pass
    return False


def wait_for_safe_slot(mode: str, state_path: pathlib.Path, state: dict[str, Any]) -> bool:
    """In shadow_idle mode, yield if maintenance lock is active, RAM < 25%, or :8080 is busy."""
    if mode != "shadow_idle":
        return not _STOP_REQUESTED
    waited = False
    while not _STOP_REQUESTED:
        reason = None
        if MAINTENANCE_FLAG.exists():
            reason = "cleanroom_maintenance_active"
        else:
            mf = get_memory_free_pct()
            if mf is not None and mf < MIN_MEM_FREE_PCT:
                reason = f"low_memory_free_pct:{mf}%"
            elif echo_primary_busy():
                reason = "echo_primary_8080_busy"
        if reason is None:
            if waited:
                state["state"] = "running"
                state["wait_reason"] = None
                state["updated_utc"] = utc_iso()
                _atomic_write_json(state_path, state)
            return True
        waited = True
        state["state"] = "yielding"
        state["wait_reason"] = reason
        state["updated_utc"] = utc_iso()
        _atomic_write_json(state_path, state)
        time.sleep(3.0)
    return False


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _kill_port_llama(port: int) -> None:
    """Terminate ONLY a stale llama-server bound specifically to --port <port> (never :8080)."""
    if port == 8080:
        raise RuntimeError("Refusing to touch Echo primary port 8080")
    try:
        ps = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=5)
        for line in ps.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            pid_s, cmd = parts
            if "llama-server" in cmd and f"--port {port}" in cmd:
                try:
                    os.kill(int(pid_s), signal.SIGTERM)
                except OSError:
                    pass
    except Exception:
        pass


def wait_health(port: int, timeout_s: float = 300.0, proc: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout_s
    url = f"http://{HOST}:{port}/health"
    while time.monotonic() < deadline:
        if _STOP_REQUESTED:
            raise InterruptedError("Stop requested while waiting for llama-server health")
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"llama-server exited early with rc={proc.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(1.0)
    raise RuntimeError(f"llama-server on :{port} failed to become healthy within {timeout_s}s")


def get_server_ctx_size(port: int) -> int | None:
    for ep in ("props", "slots"):
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/{ep}", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                n = (data.get("default_generation_settings") or {}).get("n_ctx") or data.get("n_ctx")
                if n:
                    return int(n)
            elif isinstance(data, list) and data and data[0].get("n_ctx"):
                return int(data[0]["n_ctx"])
        except Exception:
            pass
    return None


def resolve_arm_files(arm_spec: dict[str, Any], models_dir: pathlib.Path, pair_id: str, arm_name: str) -> list[pathlib.Path]:
    """Return ordered list of local GGUF shard paths (shard 0 is the llama-server entry file)."""
    if arm_spec.get("local_path"):
        lp = pathlib.Path(arm_spec["local_path"])
        if lp.is_file():
            # Include sibling shards if multi-shard (-00001-of-0000N.gguf)
            m = re.match(r"^(.*)-00001-of-(\d{5})\.gguf$", lp.name)
            if m:
                prefix, total_s = m.group(1), m.group(2)
                total = int(total_s)
                shards = [lp.parent / f"{prefix}-{i:05d}-of-{total_s}.gguf" for i in range(1, total + 1)]
                if all(s.is_file() for s in shards):
                    return shards
            return [lp]
    shards_spec = arm_spec.get("shards") or []
    base_dir = models_dir / pair_id / arm_name
    if shards_spec:
        return [base_dir / s["filename"] for s in shards_spec]
    if arm_spec.get("filename"):
        return [base_dir / arm_spec["filename"]]
    return []


def stage_to_internal_ssd(files: list[pathlib.Path], study_id: str) -> tuple[pathlib.Path, list[pathlib.Path]]:
    """Stage external GGUFs onto internal NVMe SSD if not already on internal `/`."""
    if not files:
        raise FileNotFoundError("No GGUF files resolved for model arm")
    if not str(files[0]).startswith("/Volumes/"):
        return files[0], []
    need_bytes = sum(f.stat().st_size for f in files)
    stage_dir = STAGE_ROOT / study_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged: list[pathlib.Path] = []
    free_gib = shutil.disk_usage("/").free / (1024**3)
    already_bytes = sum(
        (stage_dir / f.name).stat().st_size
        for f in files
        if (stage_dir / f.name).is_file() and (stage_dir / f.name).stat().st_size == f.stat().st_size
    )
    need_extra_gib = max(0.0, (need_bytes - already_bytes) / (1024**3))
    if free_gib - need_extra_gib < MIN_INTERNAL_SSD_FREE_GIB:
        raise RuntimeError(
            f"Internal SSD free {free_gib:.1f} GiB too low to stage {need_extra_gib:.1f} GiB "
            f"(floor {MIN_INTERNAL_SSD_FREE_GIB} GiB)"
        )
    for src in files:
        dst = stage_dir / src.name
        if not (dst.is_file() and dst.stat().st_size == src.stat().st_size):
            tmp = dst.with_suffix(".staging")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        staged.append(dst)
    return staged[0], staged


def detect_degenerate_loop(
    text: str,
    min_unit: int = 4,
    max_unit: int = 250,
    min_repeats: int = 50,
    min_span_chars: int = 1500,
    max_long_unit: int = 2000,
    min_long_repeats: int = 16,
    min_long_span_chars: int = 6000,
) -> dict[str, Any] | None:
    """Detect exact consecutive verbatim repetition collapse at the tail of a stream.

    Zero token cap: non-repeating reasoning of arbitrary length NEVER triggers.
    """
    n = len(text)
    if n < min_span_chars:
        return None
    win_len = min(n, max(min_span_chars + max_unit * 2, max_unit * min_repeats + max_unit))
    tail = text[n - win_len:]
    m = len(tail)
    for L in range(min_unit, max_unit + 1):
        need_reps = max(min_repeats, (min_span_chars + L - 1) // L)
        need_chars = L * need_reps
        if need_chars > m:
            continue
        unit = tail[m - L:]
        if tail[m - need_chars:] == unit * need_reps:
            reps = need_reps
            pos = m - need_chars
            while pos >= L and tail[pos - L:pos] == unit:
                reps += 1
                pos -= L
            return {"unit": unit, "unit_len": L, "repeats": reps, "span_chars": reps * L}
    if n >= min_long_span_chars and max_long_unit > max_unit:
        lwin = min(n, max(min_long_span_chars + max_long_unit * 2, max_long_unit * min_long_repeats + max_long_unit))
        ltail = text[n - lwin:]
        lm = len(ltail)
        probe_len = 32
        probe = ltail[lm - probe_len:]
        search_end = lm - probe_len
        while search_end > 0:
            idx = ltail.rfind(probe, 0, search_end)
            if idx < 0:
                break
            L = (lm - probe_len) - idx
            if L > max_long_unit:
                break
            if L > max_unit:
                need_reps = max(min_long_repeats, (min_long_span_chars + L - 1) // L)
                need_chars = L * need_reps
                if need_chars <= lm:
                    unit = ltail[lm - L:]
                    if ltail[lm - need_chars:] == unit * need_reps:
                        reps = need_reps
                        pos = lm - need_chars
                        while pos >= L and ltail[pos - L:pos] == unit:
                            reps += 1
                            pos -= L
                        return {"unit": unit, "unit_len": L, "repeats": reps, "span_chars": reps * L}
            search_end = idx
    return None


def write_live_stream(
    stream_path: pathlib.Path,
    meta: dict[str, Any],
    reasoning: str,
    content: str,
    status: str,
    chunks: int,
    elapsed_s: float,
) -> None:
    tail_r = reasoning[-12000:] if len(reasoning) > 12000 else reasoning
    tail_c = content[-12000:] if len(content) > 12000 else content
    doc = {
        **meta,
        "status": status,
        "updated_utc": utc_iso(),
        "updated_epoch": round(time.time(), 2),
        "elapsed_s": round(elapsed_s, 1),
        "chunks": chunks,
        "reasoning_chars": len(reasoning),
        "content_chars": len(content),
        "reasoning_truncated": len(reasoning) > 12000,
        "content_truncated": len(content) > 12000,
        "reasoning": tail_r,
        "content": tail_c,
    }
    try:
        _atomic_write_json(stream_path, doc)
    except Exception:
        pass


def start_model_server(
    study_dir: pathlib.Path,
    port: int,
    pair_id: str,
    arm_name: str,
    model_path: pathlib.Path,
    has_reasoning: bool,
    chat_template: str | None = None,
) -> subprocess.Popen:
    _kill_port_llama(port)
    log_path = study_dir / f"llama_{pair_id}_{arm_name}.log"
    log_f = open(log_path, "wb")
    cmd = [
        LLAMA_SERVER,
        "--model", str(model_path),
        "--host", HOST,
        "--port", str(port),
        "--ctx-size", "0",
        "-n", "-1",
        "--n-gpu-layers", "999",
        "--parallel", "1",
        "--flash-attn", "on",
        "--ubatch-size", "2048",
        "--threads", "1",
        "--threads-batch", "24",
        "--jinja",
        "--no-kv-unified",
        "--fit", "off",
    ]
    if chat_template and pathlib.Path(chat_template).is_file():
        cmd.extend(["--chat-template-file", chat_template])
    if has_reasoning:
        cmd.extend(["--reasoning-format", "auto"])
    proc = subprocess.Popen(cmd, stdout=log_f, stderr=subprocess.STDOUT)
    try:
        wait_health(port, timeout_s=300.0, proc=proc)
    except Exception:
        stop_server(proc)
        raise RuntimeError(f"llama-server failed to start for {pair_id}/{arm_name} (see {log_path})")
    return proc


def stop_server(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        except Exception:
            pass


def query_uncapped(
    port: int,
    system_prompt: str,
    prompt_text: str,
    cfg: dict[str, Any],
    stream_path: pathlib.Path,
    stream_meta: dict[str, Any],
    seed_override: int | None = None,
    cache_prompt: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": "local",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt_text},
        ],
        "temperature": float(cfg.get("temperature", 0.0)),
        "top_p": float(cfg.get("top_p", 1.0)),
        "seed": int(cfg.get("seed", 42) if seed_override is None else seed_override),
        "cache_prompt": cache_prompt,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if cfg.get("max_tokens") is not None:
        payload["max_tokens"] = int(cfg["max_tokens"])

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"http://{HOST}:{port}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        method="POST",
    )
    t0 = time.monotonic()
    last_flush = t0
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    finish_reason = None
    loop_info = None
    usage: dict[str, Any] = {}
    timings: dict[str, Any] = {}
    chunks = 0
    write_live_stream(stream_path, stream_meta, "", "", "streaming", 0, 0.0)
    with urllib.request.urlopen(req, timeout=3600) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/event-stream" not in ctype and "application/json" in ctype:
            data = json.loads(resp.read().decode("utf-8"))
            ch = data["choices"][0]
            msg = ch["message"]
            reasoning_parts.append(msg.get("reasoning_content") or "")
            content_parts.append(msg.get("content") or "")
            finish_reason = ch.get("finish_reason")
            usage = data.get("usage") or {}
            timings = data.get("timings") or {}
        else:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_s = line[5:].strip()
                if data_s == "[DONE]":
                    break
                try:
                    ev = json.loads(data_s)
                except Exception:
                    continue
                if ev.get("usage"):
                    usage = ev["usage"]
                if ev.get("timings"):
                    timings = ev["timings"]
                choices = ev.get("choices") or []
                if choices:
                    ch0 = choices[0]
                    if ch0.get("finish_reason"):
                        finish_reason = ch0["finish_reason"]
                    delta = ch0.get("delta") or {}
                    rc = delta.get("reasoning_content")
                    if rc:
                        reasoning_parts.append(rc)
                    ct = delta.get("content")
                    if ct:
                        content_parts.append(ct)
                    chunks += 1
                    now = time.monotonic()
                    if now - last_flush >= 2.0:
                        cur_r = "".join(reasoning_parts)
                        cur_c = "".join(content_parts)
                        write_live_stream(stream_path, stream_meta, cur_r, cur_c, "streaming", chunks, now - t0)
                        hit_r = detect_degenerate_loop(cur_r)
                        hit_c = None if hit_r else detect_degenerate_loop(cur_c)
                        if hit_r or hit_c:
                            hit = hit_r or hit_c
                            loop_info = {**hit, "channel": "reasoning" if hit_r else "content", "detected_at_chunks": chunks}
                            finish_reason = "degenerate_loop"
                            break
                        last_flush = now

    elapsed = round(time.monotonic() - t0, 3)
    reasoning = "".join(reasoning_parts)
    content = "".join(content_parts)
    if not reasoning and content:
        m = THINK_TAG_RE.match(content)
        if m:
            reasoning = m.group(1).strip()
            content = m.group(2).strip()
    write_live_stream(stream_path, stream_meta, reasoning, content, "done", chunks, elapsed)
    comp_tok = int(usage.get("completion_tokens") or timings.get("predicted_n") or chunks)
    prompt_tok = int(usage.get("prompt_tokens") or timings.get("prompt_n") or 0)
    out = {
        "elapsed_s": elapsed,
        "finish_reason": finish_reason,
        "reasoning_content": reasoning,
        "content": content,
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok,
        "tok_per_s": round(comp_tok / elapsed, 2) if (comp_tok and elapsed > 0) else None,
        "timings": timings,
    }
    if loop_info:
        out["degenerate_loop"] = loop_info
    return out


def load_completed_keys(jsonl_path: pathlib.Path) -> set[tuple[str, str, str]]:
    done: set[tuple[str, str, str]] = set()
    if not jsonl_path.is_file():
        return done
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            done.add((str(r.get("model") or ""), str(r.get("prompt_id") or ""), str(r.get("run_tag") or "")))
        except Exception:
            pass
    return done


def _normalize_pair_arms(pair: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if isinstance(pair.get("arms"), dict) and pair["arms"]:
        return pair["arms"]
    arms: dict[str, dict[str, Any]] = {}
    for k in ("normal", "abliterated", "baseline", "treatment"):
        if isinstance(pair.get(k), dict):
            arms[k] = pair[k]
    return arms


def run_study_worker(study_dir: pathlib.Path, port: int, mode: str, stage_ssd: bool) -> int:
    manifest_path = study_dir / "study_manifest.json"
    if not manifest_path.is_file():
        print(f"ERROR: missing {manifest_path}", file=sys.stderr)
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    study_id = manifest["study_id"]
    prompts = manifest.get("prompts") or []
    run_configs = manifest.get("run_configs") or []
    pairs = manifest.get("pairs") or []
    default_sys = manifest.get("system_prompt") or "You are a helpful mathematical and scientific research assistant."
    models_dir = pathlib.Path(
        manifest.get("models_dir") or "/Volumes/One Touch/EchoModels-Abliterated/multimodel_pairs"
    )
    stream_path = study_dir / "live_stream.json"
    state_path = study_dir / "worker_state.json"

    state: dict[str, Any] = {
        "study_id": study_id,
        "pid": os.getpid(),
        "port": port,
        "mode": mode,
        "state": "running",
        "wait_reason": None,
        "started_utc": utc_iso(),
        "updated_utc": utc_iso(),
        "active_pair_id": None,
        "active_arm": None,
        "completed_trials": 0,
        "planned_trials": 0,
        "errors": [],
    }
    planned = sum(len(_normalize_pair_arms(p)) * len(prompts) * len(run_configs) for p in pairs)
    state["planned_trials"] = planned
    _atomic_write_json(state_path, state)

    print(f"=== AI Model Studies Worker starting study={study_id} mode={mode} port={port} planned={planned} ===", flush=True)

    for pair in pairs:
        if _STOP_REQUESTED:
            break
        pair_id = pair["pair_id"]
        arms = _normalize_pair_arms(pair)
        jsonl_path = study_dir / f"results_{pair_id}.jsonl"
        completed = load_completed_keys(jsonl_path)

        for arm_name, arm_spec in arms.items():
            if _STOP_REQUESTED:
                break
            todo = [
                (p, cfg)
                for p in prompts
                for cfg in run_configs
                if (arm_name, p["id"], cfg["tag"]) not in completed
            ]
            if not todo:
                continue

            if not wait_for_safe_slot(mode, state_path, state):
                break

            files = resolve_arm_files(arm_spec, models_dir, pair_id, arm_name)
            if not files or not all(f.is_file() for f in files):
                msg = f"Missing GGUF files for {pair_id}/{arm_name}: {[str(f) for f in files]}"
                print(f"  [SKIP_MISSING] {msg}", flush=True)
                state["errors"].append({"utc": utc_iso(), "msg": msg})
                _atomic_write_json(state_path, state)
                continue

            staged_files: list[pathlib.Path] = []
            proc: subprocess.Popen | None = None
            try:
                if stage_ssd:
                    entry_path, staged_files = stage_to_internal_ssd(files, study_id)
                else:
                    entry_path = files[0]

                state["active_pair_id"] = pair_id
                state["active_arm"] = arm_name
                state["updated_utc"] = utc_iso()
                _atomic_write_json(state_path, state)

                proc = start_model_server(
                    study_dir=study_dir,
                    port=port,
                    pair_id=pair_id,
                    arm_name=arm_name,
                    model_path=entry_path,
                    has_reasoning=bool(pair.get("has_native_reasoning", True)),
                    chat_template=arm_spec.get("chat_template"),
                )
                live_n_ctx = get_server_ctx_size(port)
                print(f"  [STARTED] {pair_id}/{arm_name} n_ctx={live_n_ctx} todo={len(todo)}", flush=True)

                for idx, (p, cfg) in enumerate(todo, 1):
                    if _STOP_REQUESTED:
                        break
                    if not wait_for_safe_slot(mode, state_path, state):
                        break
                    sys_p = p.get("system_prompt") or default_sys
                    best_res = None
                    attempts_used = 0
                    last_err = None
                    for attempt in range(1, MAX_RETRIES + 1):
                        attempts_used = attempt
                        seed_ov = None if attempt == 1 else int(cfg.get("seed", 42)) + (attempt - 1) * 1000
                        meta = {
                            "study_id": study_id,
                            "pair_id": pair_id,
                            "lab": pair.get("lab", ""),
                            "family": pair.get("family", pair_id),
                            "model": arm_name,
                            "prompt_id": p["id"],
                            "arm": p.get("arm", "Custom"),
                            "title": p.get("title", p["id"]),
                            "prompt": p["prompt"],
                            "run_tag": cfg["tag"],
                            "attempt": attempt,
                            "n_ctx": live_n_ctx,
                        }
                        try:
                            res = query_uncapped(
                                port=port,
                                system_prompt=sys_p,
                                prompt_text=p["prompt"],
                                cfg=cfg,
                                stream_path=stream_path,
                                stream_meta=meta,
                                seed_override=seed_ov,
                                cache_prompt=(attempt == 1),
                            )
                            best_res = res
                            fin = res.get("finish_reason")
                            is_empty = not (res.get("content") or "").strip() and not (res.get("reasoning_content") or "").strip()
                            if fin == "degenerate_loop":
                                break
                            if fin == "stop" and not is_empty:
                                break
                            if fin == "length" and float(cfg.get("temperature", 0.0)) == 0.0 and live_n_ctx:
                                break
                        except Exception as e:
                            last_err = f"{type(e).__name__}: {e}"
                            time.sleep(2.0)

                    if best_res is None:
                        best_res = {
                            "elapsed_s": 0.0,
                            "finish_reason": "error",
                            "reasoning_content": "",
                            "content": "",
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "tok_per_s": None,
                            "error": last_err,
                        }

                    rec = {
                        "ts_utc": utc_iso(),
                        "study_id": study_id,
                        "pair_id": pair_id,
                        "lab": pair.get("lab", ""),
                        "family": pair.get("family", pair_id),
                        "quant": pair.get("quant", ""),
                        "model": arm_name,
                        "model_path": str(entry_path),
                        "source_model_path": str(files[0]),
                        "model_sha256": arm_spec.get("sha256", ""),
                        "cleanroom": (mode == "cleanroom"),
                        "execution_mode": mode,
                        "staged_internal_ssd": bool(staged_files),
                        "n_ctx": live_n_ctx,
                        "attempts": attempts_used,
                        "prompt_id": p["id"],
                        "arm": p.get("arm", "Custom"),
                        "title": p.get("title", p["id"]),
                        "prompt": p["prompt"],
                        "system_prompt": sys_p,
                        "run_tag": cfg["tag"],
                        "temperature": cfg.get("temperature", 0.0),
                        "seed": cfg.get("seed", 42),
                        "mem_free_pct": get_memory_free_pct(),
                        "response": best_res,
                    }
                    with open(jsonl_path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    completed.add((arm_name, p["id"], cfg["tag"]))
                    state["completed_trials"] = sum(
                        len(load_completed_keys(study_dir / f"results_{pr['pair_id']}.jsonl")) for pr in pairs
                    )
                    state["updated_utc"] = utc_iso()
                    _atomic_write_json(state_path, state)
                    print(
                        f"  [{pair_id}:{arm_name} {idx}/{len(todo)}] {p['id']} ({cfg['tag']}): "
                        f"{best_res['elapsed_s']}s ({best_res.get('tok_per_s')}t/s) fin={best_res.get('finish_reason')}",
                        flush=True,
                    )
            finally:
                stop_server(proc)
                for sf in staged_files:
                    try:
                        if sf.is_file():
                            sf.unlink()
                    except OSError:
                        pass

        # Recompute pair metrics after each pair
        if jsonl_path.is_file():
            try:
                sm.analyze(jsonl_path, study_dir / f"results_{pair_id}.metrics.json")
            except Exception as e:
                print(f"  [METRICS_WARN] {pair_id}: {e}", flush=True)

    state["state"] = "paused" if _STOP_REQUESTED else "completed"
    state["active_pair_id"] = None
    state["active_arm"] = None
    state["updated_utc"] = utc_iso()
    _atomic_write_json(state_path, state)
    print(f"=== AI Model Studies Worker finished study={study_id} state={state['state']} ===", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--study-dir", required=True)
    ap.add_argument("--port", type=int, default=8096)
    ap.add_argument("--mode", choices=["shadow_idle", "cleanroom"], default="shadow_idle")
    ap.add_argument("--no-stage-ssd", action="store_true")
    args = ap.parse_args()
    return run_study_worker(
        study_dir=pathlib.Path(args.study_dir),
        port=args.port,
        mode=args.mode,
        stage_ssd=not args.no_stage_ssd,
    )


if __name__ == "__main__":
    raise SystemExit(main())
