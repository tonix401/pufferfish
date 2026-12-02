"""Backups: a consistent snapshot of the database plus a mirror of the uploaded files.

    pufferfish backup --to DIR [--keep 14]

Writes DIR/pufferfish-<timestamp>.db (SQLite online backup, so it is consistent while the server runs; checked with
integrity_check and compared with the source), copies every document file that DIR/files does not have yet (files are
named by their SHA-256, so a copy is verified by hashing and never needs updating), prunes old snapshots and writes
DIR/LATEST.json for monitoring. Restoring: stop the server, copy a snapshot over the database file (delete its
-wal and -shm), copy DIR/files back next to it, start the server.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any


class BackupError(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(db_path: Path, dest: Path) -> tuple[Path, dict[str, int]]:
    name = f"pufferfish-{time.strftime('%Y%m%d-%H%M%S')}.db"
    tmp, final = dest / (name + ".part"), dest / name
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    out = sqlite3.connect(tmp)
    try:
        src.backup(out)
        counts = {t: src.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("items", "events", "agents")}
        version = src.execute("PRAGMA user_version").fetchone()[0]
        check = out.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise BackupError(f"the snapshot failed integrity_check: {check}")
        if out.execute("PRAGMA user_version").fetchone()[0] != version:
            raise BackupError("the snapshot has another schema version than the database")
        for t, n in counts.items():
            if out.execute(f"SELECT count(*) FROM {t}").fetchone()[0] != n:
                raise BackupError(f"the snapshot has a different number of rows in {t}")
    except (sqlite3.Error, BackupError):
        out.close()
        tmp.unlink(missing_ok=True)
        raise
    finally:
        src.close()
    out.close()
    tmp.rename(final)
    return final, counts


def _mirror_files(files_dir: Path, dest: Path) -> tuple[int, int, int]:
    """(copied, already there, bytes copied). Blobs are content-addressed, so existing ones are never rewritten."""
    copied = present = size = 0
    if not files_dir.is_dir():
        return 0, 0, 0
    for blob in sorted(p for p in files_dir.rglob("*") if p.is_file() and not p.name.startswith(".tmp-")):
        target = dest / "files" / blob.relative_to(files_dir)
        if target.is_file() and target.stat().st_size == blob.stat().st_size:
            present += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        shutil.copyfile(blob, part)
        if _sha256(part) != blob.name:
            part.unlink(missing_ok=True)
            raise BackupError(f"copy of {blob.name} does not match its hash")
        part.rename(target)
        copied += 1
        size += blob.stat().st_size
    return copied, present, size


def _referenced_files_missing(snapshot: Path, files_dir: Path) -> list[str]:
    conn = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT DISTINCT json_extract(i.body, '$.sha256') FROM items i JOIN spaces s ON s.id = i.space_id"
                            " WHERE s.item_type = 'document'").fetchall()
    finally:
        conn.close()
    return [sha for (sha,) in rows if sha and not (files_dir / sha[:2] / sha).is_file()]


def run(db_path: str | Path, dest: str | Path, *, keep: int = 14) -> dict[str, Any]:
    db_path, dest = Path(db_path), Path(dest)
    if not db_path.is_file():
        raise BackupError(f"no database at {db_path}")
    dest.mkdir(parents=True, exist_ok=True)
    files_dir = db_path.parent / "files"
    snap, counts = _snapshot(db_path, dest)
    copied, present, size = _mirror_files(files_dir, dest)
    missing = _referenced_files_missing(snap, files_dir)
    for old in sorted(dest.glob("pufferfish-*.db"), key=lambda p: p.name)[:-max(keep, 1)]:
        old.unlink(missing_ok=True)
    info = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "snapshot": snap.name, "bytes": snap.stat().st_size, **counts,
            "files_copied": copied, "files_present": present, "files_bytes_copied": size,
            "files_missing": missing, "ok": not missing}
    (dest / "LATEST.json").write_text(json.dumps(info, indent=1))
    return info
