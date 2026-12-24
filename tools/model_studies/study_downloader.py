#!/usr/bin/env python3
"""Bounded Multi-Shard HuggingFace GGUF Downloader for Echo's AI Model Studies Lab.

Downloads GGUF model files referenced by a study's `study_manifest.json` with:
  - Strict external disk floor protection (>= 25.0 GiB free before each shard)
  - Resumable HTTP Range downloads (`curl -C -`) with stall detection & auto-retry
  - Exact LFS SHA-256 verification after every file
  - Multi-shard support (`shards` array)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
from typing import Any

MIN_FREE_GIB = 25.0
STALL_TIMEOUT_S = 90.0


def utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def free_gib_for(path: pathlib.Path) -> float:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free / (1024**3)


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _normalize_arms(pair: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if isinstance(pair.get("arms"), dict) and pair["arms"]:
        return pair["arms"]
    out: dict[str, dict[str, Any]] = {}
    for k in ("normal", "abliterated", "baseline", "treatment"):
        if isinstance(pair.get(k), dict):
            out[k] = pair[k]
    return out


def collect_download_items(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    models_dir = pathlib.Path(
        manifest.get("models_dir") or "/Volumes/One Touch/EchoModels-Abliterated/multimodel_pairs"
    )
    items: list[dict[str, Any]] = []
    for pair in manifest.get("pairs") or []:
        pair_id = pair["pair_id"]
        for arm_name, spec in _normalize_arms(pair).items():
            if spec.get("local_path") and pathlib.Path(spec["local_path"]).is_file():
                continue
            shards = spec.get("shards") or []
            if shards:
                for sh in shards:
                    if sh.get("url") and sh.get("filename"):
                        items.append({
                            "pair_id": pair_id,
                            "arm": arm_name,
                            "filename": sh["filename"],
                            "url": sh["url"],
                            "size": int(sh.get("size") or 0),
                            "sha256": str(sh.get("sha256") or "").lower(),
                            "dest": models_dir / pair_id / arm_name / sh["filename"],
                        })
            elif spec.get("url") and spec.get("filename"):
                items.append({
                    "pair_id": pair_id,
                    "arm": arm_name,
                    "filename": spec["filename"],
                    "url": spec["url"],
                    "size": int(spec.get("size") or 0),
                    "sha256": str(spec.get("sha256") or "").lower(),
                    "dest": models_dir / pair_id / arm_name / spec["filename"],
                })
    return items


def download_one(item: dict[str, Any], state_path: pathlib.Path, state: dict[str, Any]) -> bool:
    dest: pathlib.Path = item["dest"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    expected_size = int(item.get("size") or 0)
    expected_sha = item.get("sha256") or ""

    if dest.is_file() and (expected_size == 0 or dest.stat().st_size == expected_size):
        if not expected_sha or sha256_file(dest) == expected_sha:
            print(f"  [SKIP_OK] {dest.name}", flush=True)
            return True

    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, 6):
        cur_bytes = part.stat().st_size if part.is_file() else 0
        rem_gib = max(0.0, (expected_size - cur_bytes) / (1024**3)) if expected_size else 1.0
        while free_gib_for(dest.parent) - rem_gib < MIN_FREE_GIB:
            state["status"] = "waiting_disk_floor"
            state["current_file"] = dest.name
            state["updated_utc"] = utc_iso()
            _atomic_write_json(state_path, state)
            print(f"  [DISK_WAIT] Waiting for {MIN_FREE_GIB:.1f} GiB floor before {dest.name}", flush=True)
            time.sleep(30.0)

        state["status"] = "downloading"
        state["current_file"] = dest.name
        state["attempt"] = attempt
        state["updated_utc"] = utc_iso()
        _atomic_write_json(state_path, state)

        cmd = ["curl", "-L", "--fail", "--silent", "--show-error", "-C", "-", "-o", str(part), item["url"]]
        proc = subprocess.Popen(cmd)
        last_sz = part.stat().st_size if part.is_file() else 0
        last_t = time.monotonic()
        stalled = False
        while proc.poll() is None:
            time.sleep(5.0)
            sz = part.stat().st_size if part.is_file() else 0
            now = time.monotonic()
            if sz > last_sz:
                dt = max(0.1, now - last_t)
                mib_s = (sz - last_sz) / (1024**2) / dt
                pct = round(100.0 * sz / expected_size, 1) if expected_size else None
                state["current_pct"] = pct
                state["current_mib_s"] = round(mib_s, 2)
                state["updated_utc"] = utc_iso()
                _atomic_write_json(state_path, state)
                last_sz = sz
                last_t = now
            elif now - last_t >= STALL_TIMEOUT_S:
                stalled = True
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                print(f"  [STALL_RESTART] {dest.name} stalled at {sz} bytes (try {attempt})", flush=True)
                break
        if stalled:
            time.sleep(3.0)
            continue
        if proc.returncode != 0:
            time.sleep(5.0)
            continue
        if expected_size and part.stat().st_size != expected_size:
            time.sleep(3.0)
            continue
        if expected_sha:
            got_sha = sha256_file(part)
            if got_sha != expected_sha:
                print(f"  [SHA_MISMATCH] {dest.name}: got {got_sha[:16]} != {expected_sha[:16]}", flush=True)
                part.unlink(missing_ok=True)
                continue
        os.replace(part, dest)
        print(f"  [DONE_OK] {dest.name}", flush=True)
        return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--study-dir", required=True)
    args = ap.parse_args()
    study_dir = pathlib.Path(args.study_dir)
    manifest = json.loads((study_dir / "study_manifest.json").read_text(encoding="utf-8"))
    state_path = study_dir / "downloader_state.json"
    items = collect_download_items(manifest)
    state: dict[str, Any] = {
        "study_id": manifest["study_id"],
        "pid": os.getpid(),
        "status": "running",
        "done_files": 0,
        "total_files": len(items),
        "current_file": None,
        "current_pct": None,
        "current_mib_s": None,
        "failed_files": [],
        "started_utc": utc_iso(),
        "updated_utc": utc_iso(),
    }
    _atomic_write_json(state_path, state)
    for item in items:
        ok = download_one(item, state_path, state)
        if ok:
            state["done_files"] += 1
        else:
            state["failed_files"].append(item["filename"])
        state["updated_utc"] = utc_iso()
        _atomic_write_json(state_path, state)
    state["status"] = "completed" if not state["failed_files"] else "completed_with_errors"
    state["current_file"] = None
    state["updated_utc"] = utc_iso()
    _atomic_write_json(state_path, state)
    return 0 if not state["failed_files"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
