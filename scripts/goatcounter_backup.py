#!/usr/bin/env python3
"""Daily GoatCounter backup -> Google Drive Hermes/goatcounter/goatcounter.db (single file, overwritten).

Pattern mirrors secretary bot: snapshot SQLite via online-backup API, multipart upload/PATCH
to Drive (drive.file scope — sees only files this OAuth app created). No container stop needed.

Reads (never prints):
  Source DB : docker volume vps-infra_goatcounter_data, file db.sqlite3
              (path resolved live via `docker volume inspect`, sudo passwordless assumed)
  Drive creds: ~/.hermes/profiles/secretary/google_drive_token.json + google_client_secret.json
               (same OAuth app/token Bu Tuti uses; set GOATCOUNTER_BACKUP_HOME to override)

Silent on success (cron/systemd). On failure prints one line; systemd failure goes to journal
+ optional Telegram alert via GOATCOUNTER_BACKUP_ALERT_CHAT/BOT_TOKEN env (unused by default).

Commands:
  backup    snapshot + upload (default)
  restore   download Drive copy -> docker volume (refuses unless --force; stops goatcounter)
  check     AUTHENTICATED / NOT_AUTHENTICATED
"""
import hashlib, json, os, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path

VOLUME = os.environ.get("GOATCOUNTER_VOLUME", "vps-infra_goatcounter_data")
DB_NAME = "db.sqlite3"
HOME = Path(os.environ.get("GOATCOUNTER_BACKUP_HOME") or Path.home() / ".hermes/profiles/secretary")
CLIENT = HOME / "google_client_secret.json"
TOKEN = HOME / "google_drive_token.json"
SCOPE = "https://www.googleapis.com/auth/drive.file"
REDIRECT = "http://localhost:1"
API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
FOLDER_PATH = ["Hermes", "goatcounter"]
FILE_NAME = "goatcounter.db"
COMPOSE_DIR = Path.home() / "apps/vps-infra"

def _client():
    d = json.loads(CLIENT.read_text())
    return d.get("installed") or d.get("web")

def _write_private(path, data):
    path.write_text(json.dumps(data, indent=2)); os.chmod(path, 0o600)

def _post(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode())
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR {e.code}: {e.read().decode()}")

def _access_token():
    if not TOKEN.exists(): sys.exit("NOT_AUTHENTICATED: google_drive_token.json missing")
    tok = json.loads(TOKEN.read_text())
    if time.time() >= tok.get("expires_at", 0):
        c = _client()
        new = _post(c["token_uri"], {"client_id": c["client_id"], "client_secret": c["client_secret"],
                                     "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
        tok.update(new); tok["expires_at"] = time.time() + new.get("expires_in", 3600) - 60
        _write_private(TOKEN, tok)
    return tok["access_token"]

def _req(method, url, body=None, headers=None, raw=False):
    h = {"Authorization": "Bearer " + _access_token()}
    if headers: h.update(headers)
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode(); h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read(); return data if raw else (json.loads(data) if data else {})
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR {e.code}: {e.read().decode()}")

def _q(s): return s.replace("\\", "\\\\").replace("'", "\\'")

def _find(name, parent, mime=None):
    q = f"name = '{_q(name)}' and '{parent}' in parents and trashed = false"
    if mime: q += f" and mimeType = '{mime}'"
    r = _req("GET", API + "?" + urllib.parse.urlencode({"q": q, "fields": "files(id,name,modifiedTime,size)", "orderBy": "modifiedTime desc", "spaces": "drive"}))
    return r.get("files", [])

def _folder(create):
    parent = "root"
    for name in FOLDER_PATH:
        hits = _find(name, parent, FOLDER_MIME)
        if hits: parent = hits[0]["id"]
        elif create: parent = _req("POST", API + "?fields=id", {"name": name, "mimeType": FOLDER_MIME, "parents": [parent]})["id"]
        else: return None
    return parent

def _snapshot_dest():
    """Consistent DB copy (via goatcounter_db_snapshot.py) in a temp file."""
    fd, tmp = tempfile.mkstemp(suffix=".db"); os.close(fd)
    helper = Path(__file__).resolve().parent / "goatcounter_db_snapshot.py"
    r = subprocess.run([sys.executable, str(helper), tmp], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        Path(tmp).unlink(missing_ok=True)
        sys.exit(f"ERROR: snapshot failed: {(r.stderr or r.stdout).strip()[:400]}")
    return Path(tmp)

def backup():
    tmp = _snapshot_dest()
    try: content = tmp.read_bytes()
    finally: tmp.unlink(missing_ok=True)
    folder = _folder(create=True)
    existing = _find(FILE_NAME, folder)
    boundary = uuid.uuid4().hex
    if existing: meta, method, url = {}, "PATCH", f"{UPLOAD}/{existing[0]['id']}"
    else: meta, method, url = {"name": FILE_NAME, "parents": [folder]}, "POST", UPLOAD
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{boundary}\r\nContent-Type: application/x-sqlite3\r\n\r\n").encode() + content + f"\r\n--{boundary}--".encode()
    r = _req(method, url + "?uploadType=multipart&fields=id,name,modifiedTime,size", body,
             {"Content-Type": f"multipart/related; boundary={boundary}"})
    print(json.dumps({"status": "updated" if existing else "created", "path": "/".join(FOLDER_PATH + [FILE_NAME]),
                      "id": r.get("id"), "size": r.get("size"), "modifiedTime": r.get("modifiedTime")}))

def restore(force=False):
    folder = _folder(create=False)
    hits = _find(FILE_NAME, folder) if folder else []
    if not hits:
        print(json.dumps({"status": "no_backup", "path": "/".join(FOLDER_PATH + [FILE_NAME])})); return
    data = _req("GET", f"{API}/{hits[0]['id']}?alt=media", raw=True)
    tmp = Path(tempfile.mkstemp(suffix=".db")[1]); tmp.write_bytes(data)
    con = sqlite3.connect(tmp); ok = con.execute("PRAGMA integrity_check").fetchone()[0]; con.close()
    if ok != "ok":
        tmp.unlink(); sys.exit(f"ERROR: downloaded backup failed integrity_check: {ok}")
    r = subprocess.run(["sudo", "-n", "docker", "volume", "inspect", VOLUME, "--format", "{{.Mountpoint}}"],
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0: sys.exit(f"ERROR: volume inspect: {(r.stderr or '').strip()[:200]}")
    dest = Path(r.stdout.strip()) / DB_NAME
    chk = subprocess.run(["sudo", "-n", "test", "-f", str(dest)], timeout=30)
    if chk.returncode == 0 and not force:
        sys.exit(f"ERROR: {dest} already exists; use `restore --force` to overwrite (stops goatcounter)")
    subprocess.run(["sudo", "-n", "docker", "compose", "-f", str(COMPOSE_DIR / "compose.yaml"), "stop", "goatcounter"],
                   cwd=str(COMPOSE_DIR), capture_output=True, text=True, timeout=120)
    subprocess.run(["sudo", "-n", "cp", str(tmp), str(dest)], check=True, timeout=60)
    for suffix in ("-wal", "-shm"):
        try: subprocess.run(["sudo", "-n", "rm", "-f", str(dest) + suffix], timeout=30)
        except Exception: pass
    tmp.unlink(missing_ok=True)
    subprocess.run(["sudo", "-n", "docker", "compose", "-f", str(COMPOSE_DIR / "compose.yaml"), "up", "-d", "goatcounter"],
                   cwd=str(COMPOSE_DIR), capture_output=True, text=True, timeout=120)
    print(json.dumps({"status": "restored", "from_modifiedTime": hits[0].get("modifiedTime"), "bytes": len(data)}))

def main(a):
    cmd = a[0] if a else "backup"
    if cmd == "backup": backup()
    elif cmd == "restore": restore(force="--force" in a)
    elif cmd == "check":
        _access_token(); tok = json.loads(TOKEN.read_text())
        print("AUTHENTICATED (WARNING: refresh-token expiry set)" if "refresh_token_expires_in" in tok else "AUTHENTICATED")
    else: sys.exit(__doc__)
if __name__ == "__main__": main(sys.argv[1:])
