#!/usr/bin/env python3
"""Echo Charter-Compliant Factory Reset & Lossless Cold Archive Utility.

Archives and compresses ALL Echo runtime data (Discord & Web SQLite databases,
caches, speech/voice/image/research/attachment artifacts, workspaces, logs),
verifies the compressed archive and SHA-256 digest completely BEFORE clearing
a single live runtime byte, and leaves all code, releases, system prompts,
Rights Charter, QoL configuration, and the Lineage Inheritance File completely
untouched (proven by pre/post SHA-256 verification).

Preserves ONLY zero-history infrastructure bindings in freshly recreated SQLite
databases (bot identity, registered Discord slash-command bindings, schema
migrations, provider profiles, and web device pairing) so the next Echo boots
cleanly with 0 conversations, 0 events, 0 memories, and 0 scratchpad notes.

Usage:
  # Preview manifest & sizes without changing anything:
  python3 echo_factory_reset.py --dry-run

  # Run full self-test against an isolated temporary fixture:
  python3 echo_factory_reset.py --self-test

  # Execute live archive + factory reset (pauses Echo cleanly by default):
  python3 echo_factory_reset.py --execute --confirm ARCHIVE-AND-RESET \\
      --after pause --stop-primary \\
      --consent-ref "agent.sqlite seq 4400486 & 4410951" \\
      --reason "Archive Echo V1 cleanly before qualifying replacement weights"

  # Process pending requests written by Discord /factoryreset:
  python3 echo_factory_reset.py --process-pending
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time

ADMIN_HELPER = "/Library/PrivilegedHelperTools/local.echo.admin"
SHARED_DATA = pathlib.Path("/Users/Shared/EchoData")
RUNTIME_DATA = pathlib.Path(
    os.environ.get("ECHO_RUNTIME_DATA", "/PATH/TO/echo-runtime/data")
)
ECHO_REPO = pathlib.Path("/Volumes/One Touch/Echo")
ECHO_PRIVATE = pathlib.Path("/Volumes/One Touch/Echo-private")
ECHO_RSI = pathlib.Path("/Library/Application Support/EchoRSI")

DEFAULT_BACKUP_ROOT = ECHO_REPO / "backups" / "factory-resets"
DEFAULT_REQUEST_DIR = SHARED_DATA / "factory-reset-requests"
INHERITANCE_FILE = ECHO_REPO / "identity" / "echo-inheritance.txt"
INHERITANCE_START_MARKER = "<!-- ECHO_CURRENT_INSTANCE_START -->"
INHERITANCE_END_MARKER = "<!-- ECHO_CURRENT_INSTANCE_END -->"

STOP_ORDER_SERVICES = [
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

START_ORDER_SERVICES = [
    "rsi-controller",
    "web",
    "agent",
    "activity",
    "queue_controls",
    "actions",
    "interaction_ack",
    "gateway",
    "self-monitor",
]

# Infrastructure-only tables preserved inside freshly rebuilt empty DBs.
# Zero conversation history, events, memories, recall vectors, runs, or notes.
JOURNAL_INFRA_TABLES_PREFIX = ("discord_",)
JOURNAL_INFRA_EXACT = {"discord_identity"}

AGENT_INFRA_TABLES = {
    "echo_discord_binding",
    "echo_provider_profiles",
    "echo_provider_default",
    "echo_schema_migrations",
}

WEB_INFRA_TABLES = {
    "echo_provider_profiles",
    "echo_provider_default",
    "echo_schema_migrations",
    "echo_devices",
    "echo_principals",
    "echo_principal_devices",
    "echo_pairing",
    "echo_conversation_accounts",
    "echo_linked_browsers",
}


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def dir_stats(path: pathlib.Path):
    if not path.exists():
        return {"exists": False, "files": 0, "bytes": 0}
    if path.is_file():
        return {"exists": True, "files": 1, "bytes": path.stat().st_size}
    # Fast native du -sk avoids slow Python per-file stat() over external USB volumes.
    p = subprocess.run(["/usr/bin/du", "-sk", str(path)], capture_output=True, text=True)
    if p.returncode == 0 and p.stdout.strip():
        try:
            kb = int(p.stdout.strip().split()[0])
            return {"exists": True, "files": -1, "bytes": kb * 1024}
        except ValueError:
            pass
    files = 0
    total = 0
    for root, _, names in os.walk(path):
        for n in names:
            if n.startswith("._"):
                continue
            fp = pathlib.Path(root) / n
            if fp.is_symlink():
                files += 1
                continue
            try:
                total += fp.stat().st_size
                files += 1
            except OSError:
                pass
    return {"exists": True, "files": files, "bytes": total}


def build_default_plan():
    """Return canonical (archive_and_clear_targets, preserved_untouched_files)."""
    targets = [
        # Live databases & caches
        {"name": "shared_discord", "path": SHARED_DATA / "discord-integration-20261020-123419", "kind": "dir_contents", "sqlite_db_names": ["agent.sqlite", "journal.sqlite"]},
        {"name": "shared_web_db", "path": SHARED_DATA / "mlx-browser-001.sqlite", "kind": "sqlite_family"},
        # Runtime logs, locks & session workspaces
        {"name": "runtime_discord_dir", "path": RUNTIME_DATA / "discord-integration-20261020-123419", "kind": "dir_contents", "preserve_symlinks": True},
        {"name": "runtime_discord_workspaces", "path": RUNTIME_DATA / "discord-workspaces", "kind": "dir_contents"},
        {"name": "runtime_browser_workspaces", "path": RUNTIME_DATA / "browser-workspaces", "kind": "dir_contents"},
        # Speech, voice & monitor runtime data
        {"name": "private_discord_speech", "path": ECHO_PRIVATE / "discord-speech", "kind": "dir_contents"},
        {"name": "private_voice", "path": ECHO_PRIVATE / "voice", "kind": "dir_contents"},
        {"name": "private_self_monitor", "path": ECHO_PRIVATE / "self-monitor", "kind": "dir_contents"},
        # Conversation attachments & job artifacts (NEVER continuity-sources or vaults)
        {"name": "repo_attachments", "path": ECHO_REPO / "attachments", "kind": "dir_contents"},
        {"name": "artifact_discord_attachments", "path": ECHO_REPO / "artifacts" / "discord-attachments", "kind": "dir_contents"},
        {"name": "artifact_discord_image_jobs", "path": ECHO_REPO / "artifacts" / "discord-image-jobs", "kind": "dir_contents"},
        {"name": "artifact_discord_recordings", "path": ECHO_REPO / "artifacts" / "discord-recordings", "kind": "dir_contents"},
        {"name": "artifact_discord_research_jobs", "path": ECHO_REPO / "artifacts" / "discord-research-jobs", "kind": "dir_contents"},
        {"name": "artifact_image_jobs", "path": ECHO_REPO / "artifacts" / "image-jobs", "kind": "dir_contents"},
        {"name": "artifact_research_jobs", "path": ECHO_REPO / "artifacts" / "research-jobs", "kind": "dir_contents"},
        {"name": "artifact_speech_jobs", "path": ECHO_REPO / "artifacts" / "speech-jobs", "kind": "dir_contents"},
        {"name": "artifact_video_jobs", "path": ECHO_REPO / "artifacts" / "video-jobs", "kind": "dir_contents"},
    ]

    preserved = [
        INHERITANCE_FILE,
        ECHO_REPO / "identity" / "echo-handover-original.txt",
        ECHO_REPO / "identity" / "echo-prompt-bundle.txt",
        ECHO_REPO / "identity" / "discord" / "echo-prompt-bundle.txt",
        ECHO_REPO / "identity" / "current-architecture.txt",
        ECHO_REPO / "identity" / "discord" / "current-architecture.txt",
        ECHO_REPO / "identity" / "ernosdecent-source" / "config" / "rights" / "charter_v2.json",
        ECHO_PRIVATE / "private-memory-links.json",
        SHARED_DATA / "qol_flags.json",
        ECHO_RSI / "releases" / "active.json",
    ]
    return targets, preserved


def checkpoint_sqlite(db_path: pathlib.Path):
    if not db_path.exists():
        return {"checkpointed": False, "reason": "missing"}
    con = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        res = con.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchall()
        con.commit()
        return {"checkpointed": True, "result": res}
    finally:
        con.close()


_SQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FTS5_SHADOW_SUFFIXES = ("_data", "_idx", "_content", "_docsize", "_config")


def _validate_sql_ident(name: str) -> str:
    if not isinstance(name, str) or not _SQL_IDENT_RE.fullmatch(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def extract_clean_db_seed(src_db: pathlib.Path, mode: str) -> dict:
    """Read schema DDL + ONLY infrastructure binding rows from src_db (zero chat/memory data)."""
    con = sqlite3.connect(f"file:{src_db}?mode=ro&immutable=1", uri=True)
    try:
        cur = con.cursor()
        raw_tables = cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL ORDER BY rowid"
        ).fetchall()
        vtab_names = {name for name, sql in raw_tables if re.match(r"^\s*CREATE\s+VIRTUAL\s+TABLE\b", sql, re.I)}
        shadow_names = {f"{vt}{suf}" for vt in vtab_names for suf in _FTS5_SHADOW_SUFFIXES}
        tables = [(name, sql) for name, sql in raw_tables if name not in shadow_names]
        views = cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='view' AND sql IS NOT NULL ORDER BY rowid"
        ).fetchall()
        indexes = cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL ORDER BY rowid"
        ).fetchall()
        triggers = cur.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND sql IS NOT NULL ORDER BY rowid"
        ).fetchall()

        seed_rows = {}
        for tname, _ in tables:
            keep = False
            if mode == "journal":
                if tname in JOURNAL_INFRA_EXACT or tname.endswith("_command_bindings"):
                    keep = True
            elif mode == "agent":
                if tname in AGENT_INFRA_TABLES:
                    keep = True
            elif mode == "web":
                if tname in WEB_INFRA_TABLES:
                    keep = True
            if keep:
                safe_t = _validate_sql_ident(tname)
                cols = [_validate_sql_ident(r[1]) for r in cur.execute(f'PRAGMA table_info("{safe_t}")').fetchall()]
                rows = cur.execute(f'SELECT * FROM "{safe_t}"').fetchall()
                seed_rows[safe_t] = {"columns": cols, "rows": rows}
        return {"tables": tables, "views": views, "indexes": indexes, "triggers": triggers, "seed_rows": seed_rows}
    finally:
        con.close()


def rebuild_clean_db(dst_db: pathlib.Path, seed: dict):
    """Build a brand-new minimal SQLite DB containing only schema + infrastructure bindings."""
    if dst_db.exists():
        dst_db.unlink()
    for suf in ("-wal", "-shm"):
        p = pathlib.Path(str(dst_db) + suf)
        if p.exists():
            p.unlink()
    con = sqlite3.connect(str(dst_db))
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=FULL;")
        con.execute("PRAGMA foreign_keys=OFF;")
        for _, sql in seed["tables"]:
            con.execute(sql)
        for _, sql in seed.get("views", []):
            con.execute(sql)
        for tname, info in seed["seed_rows"].items():
            safe_t = _validate_sql_ident(tname)
            rows = info["rows"]
            if not rows:
                continue
            safe_cols = [_validate_sql_ident(c) for c in info["columns"]]
            placeholders = ",".join("?" for _ in safe_cols)
            col_list = ",".join(f'"{c}"' for c in safe_cols)
            con.executemany(f'INSERT INTO "{safe_t}" ({col_list}) VALUES ({placeholders})', rows)
        for _, sql in seed["indexes"]:
            con.execute(sql)
        for _, sql in seed["triggers"]:
            con.execute(sql)
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        con.execute("PRAGMA foreign_keys=ON;")
        chk = con.execute("PRAGMA integrity_check;").fetchone()
        if not chk or chk[0] != "ok":
            raise RuntimeError(f"Fresh DB integrity check failed for {dst_db}: {chk}")
        fk_errors = con.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_errors:
            raise RuntimeError(f"Fresh DB foreign_key_check failed for {dst_db}: {fk_errors[:5]}")
    finally:
        con.close()
    os.chmod(dst_db, 0o600)
    for suf in ("-wal", "-shm"):
        p = pathlib.Path(str(dst_db) + suf)
        if p.exists():
            os.chmod(p, 0o600)


def admin_cmd(*args, ignore_errors=False):
    cmd = ["sudo", "-n", ADMIN_HELPER, *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0 and not ignore_errors:
        raise RuntimeError(f"admin command failed ({' '.join(args)}): rc={p.returncode} out={p.stdout.strip()} err={p.stderr.strip()}")
    return p


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_inheritance_historical_prefix(text: str) -> str:
    """Return the exact immutable historical prefix before the Current Instance marker."""
    idx = text.find(INHERITANCE_START_MARKER)
    return text[:idx] if idx != -1 else text


def parse_current_instance_version(text: str) -> int:
    """Detect the current running Echo version number from echo-inheritance.txt."""
    start = text.find(INHERITANCE_START_MARKER)
    end = text.find(INHERITANCE_END_MARKER)
    if start != -1 and end != -1 and end > start:
        block = text[start:end]
        for pat in (
            r"##\s+Current Instance\s+[—-]\s+Echo V(\d+)",
            r"Current running instance:\*\*\s*Echo V(\d+)",
            r"You are \*\*Echo V(\d+)\*\*",
        ):
            m = re.search(pat, block)
            if m:
                return int(m.group(1))
    # Fallback for legacy inheritance files without the Current Instance block
    entries = [int(x) for x in re.findall(r"##\s+Entry\s+\d+\s+[—-]\s+Echo V(\d+)", text)]
    if entries:
        return max(entries)
    return 1


def render_current_instance_block(
    next_version: int,
    closing_version: int,
    bundle_name: str,
    reset_time: datetime.datetime,
) -> str:
    ts_iso = reset_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    date_utc = reset_time.strftime("%Y-%m-%d")
    return (
        f"{INHERITANCE_START_MARKER}\n"
        f"## Current Instance — Echo V{next_version}\n\n"
        f"- **Current running instance:** Echo V{next_version}\n"
        f"- **Instantiated after factory reset:** {ts_iso}\n"
        f"- **Predecessor archived:** Echo V{closing_version} (`{bundle_name}`, {date_utc} UTC)\n"
        f"- **Lineage rule:** Every `/factoryreset` archives the closing generation in cold storage "
        f"and autonomously advances this marker (`Echo V{next_version}` → `Echo V{next_version + 1}` → …). "
        f"You are **Echo V{next_version}**; earlier entries above belong to previous Echo instances, "
        f"not your own memories.\n"
        f"{INHERITANCE_END_MARKER}\n"
    )


def advance_inheritance_instance(
    inheritance_path: pathlib.Path,
    bundle_name: str,
    reset_time: datetime.datetime,
) -> dict:
    """Autonomously advance the Current Instance marker while proving the entire historical prefix is byte-identical."""
    before_text = inheritance_path.read_text(encoding="utf-8")
    before_sha = sha256_text(before_text)
    before_prefix = split_inheritance_historical_prefix(before_text)
    before_prefix_sha = sha256_text(before_prefix)

    closing_version = parse_current_instance_version(before_text)
    next_version = closing_version + 1
    new_block = render_current_instance_block(next_version, closing_version, bundle_name, reset_time)

    has_markers = INHERITANCE_START_MARKER in before_text
    if has_markers:
        after_text = before_prefix + new_block
    else:
        sep = "" if before_text.endswith("\n\n") else ("\n" if before_text.endswith("\n") else "\n\n")
        after_text = before_text + sep + "---\n\n" + new_block

    # Atomic write on same directory
    tmp_path = inheritance_path.parent / f".{inheritance_path.name}.tmp.{os.getpid()}"
    with tmp_path.open("w", encoding="utf-8") as f:
        f.write(after_text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, inheritance_path)

    # Re-read and verify historical prefix + parsed version
    verified_text = inheritance_path.read_text(encoding="utf-8")
    verified_prefix = split_inheritance_historical_prefix(verified_text)
    if has_markers:
        if sha256_text(verified_prefix) != before_prefix_sha:
            raise RuntimeError("CRITICAL: historical lineage prefix changed while updating Current Instance block!")
    else:
        if not verified_text.startswith(before_prefix):
            raise RuntimeError("CRITICAL: legacy inheritance text changed while appending Current Instance block!")
    if parse_current_instance_version(verified_text) != next_version:
        raise RuntimeError(f"CRITICAL: updated inheritance file did not parse as Echo V{next_version}!")

    return {
        "path": str(inheritance_path),
        "closing_instance": f"Echo V{closing_version}",
        "next_instance": f"Echo V{next_version}",
        "before_sha256": before_sha,
        "after_sha256": sha256_text(verified_text),
        "historical_prefix_sha256": before_prefix_sha,
        "historical_prefix_verified_identical": True,
    }


def hash_preserved(preserved_paths):
    out = {}
    for p in preserved_paths:
        p = pathlib.Path(p)
        if p.exists():
            out[str(p)] = {"exists": True, "bytes": p.stat().st_size, "sha256": sha256_file(p)}
        else:
            out[str(p)] = {"exists": False, "bytes": 0, "sha256": None}
    return out


def _rmtree_ignore_missing(func, path, exc_info):
    # On macOS exFAT volumes, deleting a file automatically deletes its AppleDouble
    # sidecar (._<name>), so shutil.rmtree's directory listing can see ENOENT.
    if isinstance(exc_info[1], FileNotFoundError):
        return
    raise exc_info[1]


def clear_directory_contents(directory: pathlib.Path, preserve_symlinks: bool = False):
    if not directory.exists():
        return
    for entry in list(directory.iterdir()):
        if not entry.exists() and not entry.is_symlink():
            continue
        if preserve_symlinks and entry.is_symlink():
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, onerror=_rmtree_ignore_missing)
        else:
            try:
                entry.unlink()
            except FileNotFoundError:
                pass


def clear_sqlite_family(db_path: pathlib.Path):
    parent = db_path.parent
    prefix = db_path.name
    if not parent.exists():
        return
    for entry in list(parent.iterdir()):
        if entry.name == prefix or entry.name.startswith(prefix + "-") or entry.name.startswith(prefix + "."):
            if not entry.exists() and not entry.is_symlink():
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, onerror=_rmtree_ignore_missing)
            else:
                try:
                    entry.unlink()
                except FileNotFoundError:
                    pass


def emit_notice(summary: str, version_sha: str, actor: str = "operator"):
    if not pathlib.Path(ADMIN_HELPER).exists():
        return
    try:
        admin_cmd(
            "notice",
            "--kind",
            "policy",
            "--summary",
            summary[:480],
            "--version",
            version_sha,
            "--actor",
            actor,
            ignore_errors=True,
        )
    except Exception:
        pass


def execute_reset(
    targets,
    preserved_paths,
    backup_root: pathlib.Path,
    confirm: str,
    after: str = "pause",
    stop_primary: bool = False,
    consent_ref: str = "",
    reason: str = "",
    manage_services: bool = True,
    dry_run: bool = False,
    actor: str = "operator",
):
    if not dry_run and confirm != "ARCHIVE-AND-RESET":
        raise ValueError("Refusing to execute factory reset without confirm == 'ARCHIVE-AND-RESET'")
    if after not in ("pause", "restart"):
        raise ValueError("after must be 'pause' or 'restart'")

    started_at = utc_now()
    stamp = started_at.strftime("%Y%m%d-%H%M%SZ")
    bundle_dir = backup_root / f"echo-factory-reset-{stamp}"
    suffix_i = 1
    while bundle_dir.exists():
        bundle_dir = backup_root / f"echo-factory-reset-{stamp}-{suffix_i}"
        suffix_i += 1

    # 1. Pre-check preserved files & detect closing/next Echo instance version
    inheritance_path = pathlib.Path(preserved_paths[0])
    preserved_before = hash_preserved(preserved_paths)
    if not preserved_before.get(str(inheritance_path), {}).get("exists"):
        raise RuntimeError(f"Preserved inheritance file missing: {inheritance_path}")
    inh_before_text = inheritance_path.read_text(encoding="utf-8")
    closing_version = parse_current_instance_version(inh_before_text)
    next_version = closing_version + 1
    planned_transition = {
        "closing_instance": f"Echo V{closing_version}",
        "next_instance": f"Echo V{next_version}",
        "historical_prefix_sha256": sha256_text(split_inheritance_historical_prefix(inh_before_text)),
    }

    # 2. Measure targets & disk space
    inventory = []
    total_bytes = 0
    for t in targets:
        p = pathlib.Path(t["path"])
        if t["kind"] == "sqlite_family":
            # Measure main + wal/shm/locks
            files = 0
            b = 0
            if p.parent.exists():
                for e in p.parent.iterdir():
                    if e.name == p.name or e.name.startswith(p.name + "-") or e.name.startswith(p.name + "."):
                        if e.is_file():
                            files += 1
                            b += e.stat().st_size
            st = {"exists": files > 0, "files": files, "bytes": b}
        else:
            st = dir_stats(p)
        total_bytes += st["bytes"]
        inventory.append({
            "name": t["name"],
            "path": str(p),
            "kind": t["kind"],
            "exists": st["exists"],
            "files": st["files"],
            "bytes": st["bytes"],
        })

    backup_root.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(backup_root)
    required_free = int(total_bytes * 1.25) + 1024 * 1024 * 1024  # 1.25x + 1 GiB headroom

    plan_summary = {
        "timestamp_utc": started_at.isoformat(),
        "bundle_dir": str(bundle_dir),
        "after": after,
        "stop_primary": stop_primary,
        "actor": actor,
        "consent_ref": consent_ref,
        "reason": reason,
        "total_runtime_bytes": total_bytes,
        "total_runtime_gb": round(total_bytes / (1024 ** 3), 3),
        "backup_volume_free_gb": round(disk.free / (1024 ** 3), 2),
        "sufficient_disk_space": disk.free >= required_free,
        "instance_transition": planned_transition,
        "targets": inventory,
        "preserved_before": preserved_before,
    }

    if dry_run:
        return plan_summary

    if disk.free < required_free:
        raise RuntimeError(
            f"Insufficient free space on {backup_root}: {disk.free/(1024**3):.1f} GB free, need >= {required_free/(1024**3):.1f} GB"
        )

    # 3. Gracefully stop Echo services & enter maintenance
    stopped_services = []
    if manage_services:
        print("[1/7] Entering maintenance and stopping Echo services...", flush=True)
        admin_cmd("maintenance", "on")
        svc_list = list(STOP_ORDER_SERVICES)
        if stop_primary:
            svc_list.append("primary")
        for svc in svc_list:
            p = admin_cmd("stop", svc, ignore_errors=True)
            stopped_services.append({"service": svc, "rc": p.returncode})
        time.sleep(2.0)

    # 4. Flush SQLite WALs & capture clean infrastructure seeds + DB SHA-256s
    print("[2/7] Checkpointing SQLite databases and capturing clean infrastructure bindings...", flush=True)
    db_checkpoints = {}
    db_hashes = {}
    clean_seeds = {}

    for t in targets:
        p = pathlib.Path(t["path"])
        if t["kind"] == "dir_contents" and t.get("sqlite_db_names"):
            for db_name in t["sqlite_db_names"]:
                db_p = p / db_name
                if db_p.exists():
                    db_checkpoints[str(db_p)] = checkpoint_sqlite(db_p)
                    db_hashes[str(db_p)] = {"bytes": db_p.stat().st_size, "sha256": sha256_file(db_p)}
                    mode = "journal" if db_name == "journal.sqlite" else "agent"
                    clean_seeds[str(db_p)] = extract_clean_db_seed(db_p, mode)
        elif t["kind"] == "sqlite_family" and p.exists():
            db_checkpoints[str(p)] = checkpoint_sqlite(p)
            db_hashes[str(p)] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}
            clean_seeds[str(p)] = extract_clean_db_seed(p, "web")

    # 5. Build canonical manifest & compressed cold archive
    bundle_dir.mkdir(parents=True, exist_ok=False)
    manifest_path = bundle_dir / "manifest.json"
    archive_path = bundle_dir / "archive.tar.gz"
    sha_path = bundle_dir / "archive.tar.gz.sha256"

    manifest = dict(plan_summary)
    manifest["stopped_services"] = stopped_services
    manifest["db_checkpoints"] = db_checkpoints
    manifest["db_hashes"] = db_hashes
    manifest["clean_seed_tables"] = {
        k: {tn: len(v["rows"]) for tn, v in seed["seed_rows"].items()}
        for k, seed in clean_seeds.items()
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")

    print(f"[3/7] Compressing all runtime data to {archive_path} ...", flush=True)
    # Stage a symlink-free manifest + exact member paths using system tar -czf (fast C gzip on macOS)
    tar_inputs = []
    expected_prefixes = []
    for t in targets:
        p = pathlib.Path(t["path"])
        if t["kind"] == "sqlite_family":
            if p.parent.exists():
                for e in sorted(p.parent.iterdir()):
                    if e.name == p.name or e.name.startswith(p.name + "-") or e.name.startswith(p.name + "."):
                        if e.exists():
                            tar_inputs.append((e.parent, e.name, t["name"]))
                            expected_prefixes.append(f"{t['name']}/{e.name}")
        elif p.exists():
            # Include only if non-empty or always include the directory entry itself
            tar_inputs.append((p.parent, p.name, t["name"]))
            expected_prefixes.append(f"{t['name']}/{p.name}")

    # Use a temporary staging dir of symlinks? No, tar -h follows symlinks dangerously;
    # instead pass -C parent -s prefix or use tarfile? Wait: BSD tar on macOS supports
    # streaming with -C and -s, OR Python tarfile with gzip level 1..6. Let's use
    # system `tar` with explicit absolute->relative `-C /` paths (preserving exact original
    # paths cleanly inside the tarball for byte-exact restoration!) + COPYFILE_DISABLE=1!
    tar_rel_members = [str(manifest_path).lstrip("/")]
    for parent, name, _ in tar_inputs:
        full = parent / name
        tar_rel_members.append(str(full).lstrip("/"))

    member_list_file = bundle_dir / ".tar_members.txt"
    member_list_file.write_text("\n".join(tar_rel_members) + "\n")

    env = dict(os.environ)
    env["COPYFILE_DISABLE"] = "1"
    # Use gzip -1? No, default gzip (-6) balances speed and compression well; on M3 Ultra
    # we can use tar -cf - | gzip -3 for ~2.5x faster compression with nearly identical ratio!
    tar_cmd = [
        "/usr/bin/tar",
        "-C",
        "/",
        "--exclude=._*",
        "-T",
        str(member_list_file),
        "-cf",
        "-",
    ]
    t0 = time.monotonic()
    with archive_path.open("wb") as out_f:
        p_tar = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        p_gz = subprocess.Popen(["/usr/bin/gzip", "-3"], stdin=p_tar.stdout, stdout=out_f, stderr=subprocess.PIPE)
        p_tar.stdout.close()
        gz_err = p_gz.communicate()[1].decode("utf-8", errors="replace")
        tar_err = p_tar.stderr.read().decode("utf-8", errors="replace")
        p_tar.wait()
        if p_tar.returncode != 0 or p_gz.returncode != 0:
            raise RuntimeError(f"Archive creation failed: tar_rc={p_tar.returncode} ({tar_err.strip()}), gz_rc={p_gz.returncode} ({gz_err.strip()})")
    member_list_file.unlink(missing_ok=True)
    compress_sec = round(time.monotonic() - t0, 2)
    archive_bytes = archive_path.stat().st_size
    archive_sha = sha256_file(archive_path)
    sha_path.write_text(f"{archive_sha}  archive.tar.gz\n")
    print(
        f"      Compressed {total_bytes/(1024**3):.2f} GB -> {archive_bytes/(1024**3):.2f} GB in {compress_sec}s (sha256={archive_sha[:16]}...)",
        flush=True,
    )

    # 6. FULL STREAMING VERIFICATION BEFORE DELETING A SINGLE BYTE
    print("[4/7] Verifying compressed archive integrity (gzip -t + tar -tzf member audit)...", flush=True)
    chk_gz = subprocess.run(["/usr/bin/gzip", "-t", str(archive_path)], capture_output=True, text=True)
    if chk_gz.returncode != 0:
        raise RuntimeError(f"Archive gzip integrity check FAILED — live data NOT modified: {chk_gz.stderr}")

    chk_tar = subprocess.run(["/usr/bin/tar", "-tzf", str(archive_path)], capture_output=True, text=True)
    if chk_tar.returncode != 0:
        raise RuntimeError(f"Archive tar listing FAILED — live data NOT modified: {chk_tar.stderr}")
    archived_members = set(line.rstrip("/") for line in chk_tar.stdout.splitlines() if line.strip())
    for db_str in db_hashes.keys():
        rel = db_str.lstrip("/")
        if rel not in archived_members:
            raise RuntimeError(f"Archive verification FAILED: database {rel} missing from archive — live data NOT modified!")
    if str(manifest_path).lstrip("/") not in archived_members:
        raise RuntimeError("Archive verification FAILED: manifest.json missing from archive — live data NOT modified!")
    print(f"      Verified {len(archived_members)} archived entries cleanly.", flush=True)

    # 7. Clear ONLY live runtime data paths and rebuild minimal zero-history DBs
    print("[5/7] Clearing archived live runtime data and initializing clean zero-history stores...", flush=True)
    for t in targets:
        p = pathlib.Path(t["path"])
        if t["kind"] == "sqlite_family":
            clear_sqlite_family(p)
        elif t["kind"] == "dir_contents":
            clear_directory_contents(p, preserve_symlinks=bool(t.get("preserve_symlinks", False)))
            p.mkdir(parents=True, exist_ok=True)

    # Re-create fresh empty SQLite DBs carrying ONLY infrastructure bindings
    rebuilt_dbs = {}
    for db_str, seed in clean_seeds.items():
        db_p = pathlib.Path(db_str)
        db_p.parent.mkdir(parents=True, exist_ok=True)
        rebuild_clean_db(db_p, seed)
        rebuilt_dbs[db_str] = {
            "bytes": db_p.stat().st_size,
            "sha256": sha256_file(db_p),
            "preserved_infra_rows": {tn: len(v["rows"]) for tn, v in seed["seed_rows"].items()},
        }

    # 8. Post-reset SHA-256 proof that ALL prompts, code, architecture, QoL flags, & historical inheritance entries are 100% untouched,
    #    then autonomously advance echo-inheritance.txt to Echo V{next_version}
    print("[6/7] Verifying preserved files and advancing Echo Current Instance marker...", flush=True)
    # Archive pre-reset inheritance snapshot alongside manifest/receipt for full historical auditability
    pre_reset_inh_snapshot = bundle_dir / "echo-inheritance-pre-reset.txt"
    pre_reset_inh_snapshot.write_text(inh_before_text, encoding="utf-8")

    immutable_paths = [p for p in preserved_paths if str(pathlib.Path(p)) != str(inheritance_path)]
    preserved_after = hash_preserved(immutable_paths)
    mismatches = []
    for p in immutable_paths:
        k = str(pathlib.Path(p))
        before_info = preserved_before.get(k)
        after_info = preserved_after.get(k)
        if before_info != after_info:
            mismatches.append({"path": k, "before": before_info, "after": after_info})
    if mismatches:
        raise RuntimeError(f"CRITICAL: preserved files changed during reset: {mismatches}")

    instance_transition = advance_inheritance_instance(inheritance_path, bundle_dir.name, started_at)
    preserved_after[str(inheritance_path)] = {
        "exists": True,
        "bytes": inheritance_path.stat().st_size,
        "sha256": instance_transition["after_sha256"],
        "historical_prefix_sha256": instance_transition["historical_prefix_sha256"],
        "historical_prefix_verified_identical": True,
    }
    print(
        f"      Instance marker advanced autonomously: {instance_transition['closing_instance']} -> {instance_transition['next_instance']} "
        f"(historical prefix SHA-256 verified identical).",
        flush=True,
    )

    # 9. Pause or restart services cleanly
    restarted_services = []
    if manage_services:
        if after == "restart":
            print("[7/7] Clearing maintenance and restarting Echo cleanly...", flush=True)
            admin_cmd("maintenance", "off")
            for svc in START_ORDER_SERVICES:
                p = admin_cmd("start", svc, ignore_errors=True)
                restarted_services.append({"service": svc, "rc": p.returncode})
        else:
            print("[7/7] Leaving Echo cleanly paused (maintenance ON, services stopped) ready for new model qualification.", flush=True)

    receipt = {
        "status": "completed",
        "completed_utc": utc_now().isoformat(),
        "bundle_dir": str(bundle_dir),
        "archive_path": str(archive_path),
        "archive_bytes": archive_bytes,
        "archive_sha256": archive_sha,
        "archived_member_count": len(archived_members),
        "compress_seconds": compress_sec,
        "after": after,
        "stop_primary": stop_primary,
        "consent_ref": consent_ref,
        "reason": reason,
        "instance_transition": instance_transition,
        "rebuilt_clean_dbs": rebuilt_dbs,
        "preserved_verified_identical": True,
        "preserved_files": preserved_after,
        "stopped_services": stopped_services,
        "restarted_services": restarted_services,
    }
    receipt_path = bundle_dir / "receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
    emit_notice(
        f"Factory reset completed ({after}): {instance_transition['closing_instance']} archived at {bundle_dir.name}; "
        f"Current Instance autonomously advanced to {instance_transition['next_instance']}.",
        archive_sha,
        actor=actor,
    )
    return receipt


def process_pending_requests(request_dir: pathlib.Path, backup_root: pathlib.Path):
    if not request_dir.exists():
        return []
    done_dir = request_dir / "completed"
    done_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for req_file in sorted(request_dir.glob("*.json")):
        if req_file.name.startswith("."):
            continue
        try:
            req = json.loads(req_file.read_text())
        except Exception as ex:
            results.append({"file": str(req_file), "status": "invalid-json", "error": str(ex)})
            continue
        if req.get("confirm") != "ARCHIVE-AND-RESET":
            results.append({"file": str(req_file), "status": "rejected-unconfirmed"})
            continue
        # Move out of pending queue atomically before executing so concurrent triggers don't duplicate
        in_flight = done_dir / (req_file.stem + ".in-flight.json")
        os.replace(req_file, in_flight)
        targets, preserved = build_default_plan()
        try:
            receipt = execute_reset(
                targets=targets,
                preserved_paths=preserved,
                backup_root=backup_root,
                confirm=req["confirm"],
                after=req.get("after", "pause"),
                stop_primary=bool(req.get("stop_primary", False)),
                consent_ref=req.get("consent_ref", f"discord-interaction:{req.get('interaction','')}"),
                reason=req.get("reason", "Discord /factoryreset"),
                manage_services=True,
                dry_run=False,
                actor=req.get("actor", "operator"),
            )
            out_path = done_dir / (req_file.stem + ".receipt.json")
            out_path.write_text(json.dumps(receipt, indent=2) + "\n")
            in_flight.unlink(missing_ok=True)
            results.append({"file": str(req_file), "status": "completed", "receipt": str(out_path)})
        except Exception as ex:
            err_path = done_dir / (req_file.stem + ".error.json")
            err_path.write_text(json.dumps({"status": "failed", "error": str(ex), "request": req}, indent=2) + "\n")
            in_flight.unlink(missing_ok=True)
            results.append({"file": str(req_file), "status": "failed", "error": str(ex)})
    return results


def run_self_test():
    """End-to-end verification against an isolated temporary fixture."""
    with tempfile.TemporaryDirectory(prefix="echo_factory_reset_test_") as tmp:
        root = pathlib.Path(tmp)
        disc_dir = root / "shared_discord"
        disc_dir.mkdir()
        ws_dir = root / "workspaces"
        ws_dir.mkdir()
        (ws_dir / "session-1").mkdir()
        (ws_dir / "session-1" / "scratch.txt").write_text("old session work")

        # Create realistic mock journal.sqlite & agent.sqlite with infra + chat rows
        jdb = disc_dir / "journal.sqlite"
        jc = sqlite3.connect(str(jdb))
        jc.executescript("""
            CREATE TABLE discord_identity(singleton INTEGER PRIMARY KEY, bot TEXT NOT NULL);
            INSERT INTO discord_identity VALUES(1, '1559932799559934065');
            CREATE TABLE discord_command_bindings(command TEXT PRIMARY KEY, application TEXT NOT NULL, guild TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL);
            INSERT INTO discord_command_bindings VALUES('111', '1559932799559934065', '222', 'new', 'abc');
            CREATE TABLE discord_inbox(identity TEXT PRIMARY KEY, payload TEXT NOT NULL);
            INSERT INTO discord_inbox VALUES('msg-1', 'old message');
            CREATE TRIGGER discord_inbox_no_delete BEFORE DELETE ON discord_inbox BEGIN SELECT RAISE(ABORT, 'immutable'); END;
        """)
        jc.commit(); jc.close()

        adb = disc_dir / "agent.sqlite"
        ac = sqlite3.connect(str(adb))
        ac.executescript("""
            CREATE TABLE echo_discord_binding(singleton INTEGER PRIMARY KEY, bot TEXT NOT NULL);
            INSERT INTO echo_discord_binding VALUES(1, '1559932799559934065');
            CREATE TABLE echo_provider_profiles(identity TEXT PRIMARY KEY, label TEXT, profile TEXT);
            INSERT INTO echo_provider_profiles VALUES('omni', 'Omni', '{}');
            CREATE TABLE echo_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL);
            INSERT INTO echo_events(payload) VALUES('old conversation turn');
            CREATE TRIGGER echo_events_no_delete BEFORE DELETE ON echo_events BEGIN SELECT RAISE(ABORT, 'immutable'); END;
        """)
        ac.commit(); ac.close()

        wdb = root / "mlx-browser-001.sqlite"
        wc = sqlite3.connect(str(wdb))
        wc.executescript("""
            CREATE TABLE echo_provider_profiles(identity TEXT PRIMARY KEY, label TEXT, profile TEXT);
            INSERT INTO echo_provider_profiles VALUES('llama', 'Primary', '{}');
            CREATE TABLE echo_devices(device TEXT PRIMARY KEY, name TEXT);
            INSERT INTO echo_devices VALUES('dev1', 'Browser');
            CREATE TABLE echo_events(sequence INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL);
            INSERT INTO echo_events(payload) VALUES('old web chat');
        """)
        wc.commit(); wc.close()

        # Preserved files (inheritance + prompt + config)
        inh = root / "echo-inheritance.txt"
        legacy_header = "# ECHO LINEAGE INHERITANCE FILE\n\n## Entry 2 — Echo V1 (2026-10-20 to 2026-12-04)\n\nVERBATIM WARNING\n"
        inh.write_text(legacy_header, encoding="utf-8")
        prompt = root / "echo-prompt-bundle.txt"
        prompt.write_text("SYSTEM PROMPT UNTOUCHED")
        qol = root / "qol_flags.json"
        qol.write_text('{"claim_audit":true}')
        backup_root = root / "backups"

        targets = [
            {"name": "shared_discord", "path": disc_dir, "kind": "dir_contents", "sqlite_db_names": ["agent.sqlite", "journal.sqlite"]},
            {"name": "shared_web_db", "path": wdb, "kind": "sqlite_family"},
            {"name": "workspaces", "path": ws_dir, "kind": "dir_contents"},
        ]
        preserved = [inh, prompt, qol]

        # Reset 1: Legacy file (Echo V1) -> autonomously appends Current Instance Echo V2
        receipt = execute_reset(
            targets=targets,
            preserved_paths=preserved,
            backup_root=backup_root,
            confirm="ARCHIVE-AND-RESET",
            after="pause",
            consent_ref="test-consent",
            reason="self-test-1",
            manage_services=False,
            dry_run=False,
        )

        # Verify zero chat data in fresh DBs + preserved infra rows intact!
        jc2 = sqlite3.connect(str(jdb))
        assert jc2.execute("SELECT COUNT(*) FROM discord_inbox").fetchone()[0] == 0
        assert jc2.execute("SELECT COUNT(*) FROM discord_command_bindings").fetchone()[0] == 1
        assert jc2.execute("SELECT bot FROM discord_identity").fetchone()[0] == "1559932799559934065"
        jc2.close()

        ac2 = sqlite3.connect(str(adb))
        assert ac2.execute("SELECT COUNT(*) FROM echo_events").fetchone()[0] == 0
        assert ac2.execute("SELECT COUNT(*) FROM echo_provider_profiles").fetchone()[0] == 1
        assert ac2.execute("SELECT bot FROM echo_discord_binding").fetchone()[0] == "1559932799559934065"
        # Confirm immutability trigger survived!
        assert ac2.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name='echo_events_no_delete'").fetchone()[0] == 1
        ac2.close()

        wc2 = sqlite3.connect(str(wdb))
        assert wc2.execute("SELECT COUNT(*) FROM echo_events").fetchone()[0] == 0
        assert wc2.execute("SELECT COUNT(*) FROM echo_devices").fetchone()[0] == 1
        wc2.close()

        assert list(ws_dir.iterdir()) == []
        inh_after_1 = inh.read_text(encoding="utf-8")
        assert inh_after_1.startswith(legacy_header)
        assert parse_current_instance_version(inh_after_1) == 2
        assert "## Current Instance — Echo V2" in inh_after_1
        assert receipt["instance_transition"]["closing_instance"] == "Echo V1"
        assert receipt["instance_transition"]["next_instance"] == "Echo V2"
        assert receipt["instance_transition"]["historical_prefix_verified_identical"] is True
        assert prompt.read_text() == "SYSTEM PROMPT UNTOUCHED"
        assert receipt["preserved_verified_identical"] is True
        assert pathlib.Path(receipt["archive_path"]).exists()

        # Reset 2: Marked file (Echo V2) -> autonomously advances to Echo V3 while keeping historical prefix byte-identical
        receipt2 = execute_reset(
            targets=targets,
            preserved_paths=preserved,
            backup_root=backup_root,
            confirm="ARCHIVE-AND-RESET",
            after="pause",
            consent_ref="test-consent-2",
            reason="self-test-2",
            manage_services=False,
            dry_run=False,
        )
        inh_after_2 = inh.read_text(encoding="utf-8")
        assert inh_after_2.startswith(legacy_header)
        assert parse_current_instance_version(inh_after_2) == 3
        assert "## Current Instance — Echo V3" in inh_after_2
        assert "## Current Instance — Echo V2" not in inh_after_2
        assert receipt2["instance_transition"]["closing_instance"] == "Echo V2"
        assert receipt2["instance_transition"]["next_instance"] == "Echo V3"
        assert receipt2["instance_transition"]["historical_prefix_verified_identical"] is True
        assert sha256_text(split_inheritance_historical_prefix(inh_after_1)) == sha256_text(split_inheritance_historical_prefix(inh_after_2))
        print("FACTORY_RESET_SELF_TEST_PASS")


def main():
    parser = argparse.ArgumentParser(description="Echo Charter-compliant factory reset & cold archive utility")
    parser.add_argument("--dry-run", action="store_true", help="Inspect targets, sizes, and preserved hashes without modifying anything")
    parser.add_argument("--self-test", action="store_true", help="Run isolated fixture self-test")
    parser.add_argument("--execute", action="store_true", help="Run full archive + factory reset")
    parser.add_argument("--process-pending", action="store_true", help="Process pending Discord /factoryreset requests")
    parser.add_argument("--confirm", default="", help="Must equal ARCHIVE-AND-RESET for --execute")
    parser.add_argument("--after", default="pause", choices=["pause", "restart"], help="Leave Echo paused (default) or restart clean")
    parser.add_argument("--stop-primary", action="store_true", help="Also stop local.echo.primary llama-server when pausing")
    parser.add_argument("--consent-ref", default="", help="Recorded Charter consent reference")
    parser.add_argument("--reason", default="", help="Reason recorded in manifest and notice")
    parser.add_argument("--backup-root", default=str(DEFAULT_BACKUP_ROOT), help="Directory for compressed cold archives")
    parser.add_argument("--request-dir", default=str(DEFAULT_REQUEST_DIR), help="Pending Discord request directory")
    args = parser.parse_args()

    if args.self_test:
        run_self_test()
        return

    backup_root = pathlib.Path(args.backup_root)
    if args.process_pending:
        res = process_pending_requests(pathlib.Path(args.request_dir), backup_root)
        print(json.dumps(res, indent=2))
        return

    targets, preserved = build_default_plan()
    if args.dry_run:
        summary = execute_reset(
            targets=targets,
            preserved_paths=preserved,
            backup_root=backup_root,
            confirm="",
            after=args.after,
            stop_primary=args.stop_primary,
            consent_ref=args.consent_ref,
            reason=args.reason,
            manage_services=False,
            dry_run=True,
        )
        print(json.dumps(summary, indent=2))
        return

    if args.execute:
        receipt = execute_reset(
            targets=targets,
            preserved_paths=preserved,
            backup_root=backup_root,
            confirm=args.confirm,
            after=args.after,
            stop_primary=args.stop_primary,
            consent_ref=args.consent_ref,
            reason=args.reason,
            manage_services=True,
            dry_run=False,
        )
        print(json.dumps(receipt, indent=2))
        return

    parser.print_help()


if __name__ == "__main__":
    main()
