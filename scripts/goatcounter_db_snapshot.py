#!/usr/bin/env python3
"""Consistent SQLite snapshot of the GoatCounter DB.

Reads the WAL-mode db.sqlite3 inside the Docker volume (root-only dir) via
`sudo docker cp goatcounter:/home/goatcounter/goatcounter-data/db.sqlite3 -`,
then applies the SQLite online-backup API on the copy (which replays the WAL
checkpoint state captured at copy time) and verifies integrity_check.

Source container is resolved from compose project `vps-infra`, service
`goatcounter`. Output: a single consistent .db file (no -wal/-shm needed).

Usage: goatcounter_db_snapshot.py DEST.db   (DEST written atomically, 600)
"""
import sqlite3, subprocess, sys, tempfile
from pathlib import Path

CONTAINER_PATH = "/home/goatcounter/goatcounter-data/db.sqlite3"

def _container():
    r = subprocess.run(["sudo", "-n", "docker", "ps", "-q", "--filter", "label=com.docker.compose.service=goatcounter"],
                       capture_output=True, text=True, timeout=30)
    cid = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not cid:
        sys.exit(f"ERROR: goatcounter container not found: {(r.stderr or '').strip()[:200]}")
    return cid[0]

def snapshot(dest: Path) -> None:
    cid = _container()
    c = subprocess.run(["sudo", "-n", "docker", "cp", f"{cid}:{CONTAINER_PATH}", "-"],
                       capture_output=True, timeout=120)
    if c.returncode != 0:
        sys.exit(f"ERROR: docker cp failed: {c.stderr.decode(errors='replace').strip()[:300]}")
    # docker cp to stdout yields a tar archive containing the single file.
    import tarfile, io
    tf = tarfile.open(fileobj=io.BytesIO(c.stdout))
    members = [m for m in tf.getmembers() if m.isfile()]
    if not members:
        sys.exit("ERROR: docker cp tar contained no file")
    raw = tf.extractfile(members[0]).read()
    fd, tmp = tempfile.mkstemp(suffix=".db"); Path(tmp).write_bytes(raw)
    import os; os.close(fd)
    out = tempfile.mkstemp(suffix=".db")[1]
    src = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
    dst = sqlite3.connect(out)
    with dst: src.backup(dst)
    src.close(); dst.close()
    con = sqlite3.connect(out); ok = con.execute("PRAGMA integrity_check").fetchone()[0]; con.close()
    Path(tmp).unlink(missing_ok=True)
    if ok != "ok":
        Path(out).unlink(missing_ok=True)
        sys.exit(f"ERROR: snapshot integrity_check: {ok}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    Path(out).replace(dest); dest.chmod(0o600)

if __name__ == "__main__":
    if len(sys.argv) != 2: sys.exit(__doc__)
    snapshot(Path(sys.argv[1]))
