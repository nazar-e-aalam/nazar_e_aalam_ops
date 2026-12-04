"""Sensitive files (service-account JSON, certificates, keys, .p8 ...) managed in the panel and written into every
deployment next to the .env.

* Content is stored ENCRYPTED in the database (Fernet / AES-128-CBC + HMAC). The key lives in data/secret.key
  (mode 600, created on first use). Back up data/ together with the database, or the files cannot be decrypted.
* Only metadata is ever returned by list(); content leaves the server only through reveal()/read(), which the
  routes restrict to admins and write to the audit log.
* materialize() writes the files into a release folder safely: path checked against escaping the release,
  symlinks refused, atomic replace, exact mode applied with fchmod (immune to umask), parent folders 750.
"""
import base64
import hashlib
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from . import config
from ..db import db
from ..db.models import SecretFile

MAX_BYTES = 2 * 1024 * 1024
MAX_FILES = 100
RESERVED = {".git", ".release.json", ".venv"}
_PATH_OK = re.compile(r"^[A-Za-z0-9_@+=,.\-/ ]+$")
_fernet = None


class SecretFileError(ValueError):
    pass


# ---- encryption --------------------------------------------------------------------------------
def _key() -> bytes:
    f = config.SECRET_KEY_FILE
    try:
        if f.is_file():
            data = f.read_bytes().strip()
            if data:
                return data
        key = Fernet.generate_key()
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)       # never world-readable, even for a moment
        with os.fdopen(fd, "wb") as out:
            out.write(key + b"\n")
        return key
    except FileExistsError:
        return f.read_bytes().strip()
    except PermissionError as e:
        raise SecretFileError(f"Cannot create the encryption key {f} ({e.strerror}). Fix: sudo chown -R $(id -un): {config.DATA_DIR}")


def _f() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(_key())
    return _fernet


def _enc(raw: bytes) -> str:
    return _f().encrypt(raw).decode()


def _dec(token: str) -> bytes:
    try:
        return _f().decrypt(token.encode())
    except InvalidToken:
        raise SecretFileError("Cannot decrypt this file: data/secret.key does not match the one it was saved with (restore the key from a backup).")


# ---- validation --------------------------------------------------------------------------------
def clean_path(path: str, env_target: str = ".env") -> str:
    p = (path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p:
        raise SecretFileError("Enter where the file goes, relative to the app folder, e.g. config/firebase.json")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or p.startswith("~"):
        raise SecretFileError("The path must be relative to the app folder (no leading / or ~). It is placed inside each release.")
    if len(p) > 300 or p.endswith("/"):
        raise SecretFileError("The path must end with a file name and be under 300 characters.")
    if not _PATH_OK.match(p):
        raise SecretFileError("The path may contain letters, digits and _ - . / @ + = , and spaces only.")
    parts = p.split("/")
    if any(x in ("", ".", "..") for x in parts):
        raise SecretFileError("The path must not contain '..' or empty folder names.")
    if parts[0] in RESERVED or parts[0].lower() in RESERVED:
        raise SecretFileError(f"'{parts[0]}' is reserved and cannot be used.")
    if os.path.normpath(p) == os.path.normpath(env_target or ".env"):
        raise SecretFileError("That path is used by the .env file. Manage it in the Environment tab.")
    return p


def clean_mode(mode) -> str:
    m = str(mode if mode not in (None, "") else "600").strip()
    m = m[2:] if m.lower().startswith("0o") else m
    if not re.fullmatch(r"[0-7]{3,4}", m):
        raise SecretFileError("The permission mode must be octal such as 600, 640 or 644.")
    v = int(m, 8)
    if v & 0o7000:
        raise SecretFileError("setuid / setgid / sticky bits are not allowed.")
    if v & 0o002:
        raise SecretFileError("World-writable modes are not allowed for sensitive files (use 600, 640 or 644).")
    if not v & 0o400:
        raise SecretFileError("The owner must be able to read the file (use 600, 640 or 644).")
    return f"{v:03o}"


def _check_content(raw: bytes) -> bytes:
    if len(raw) > MAX_BYTES:
        raise SecretFileError(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    if len(raw) == 0:
        raise SecretFileError("The file is empty.")
    return raw


# ---- storage -----------------------------------------------------------------------------------
_META = [SecretFile.id, SecretFile.label, SecretFile.path, SecretFile.mode, SecretFile.sha, SecretFile.size, SecretFile.enabled,
         SecretFile.note, SecretFile.version, SecretFile.created_by, SecretFile.created_at, SecretFile.updated_by, SecretFile.updated_at]


def shape(r: dict) -> dict:
    return {"id": r["id"], "label": r["label"] or r["path"].rsplit("/", 1)[-1], "path": r["path"], "mode": r["mode"], "sha": (r["sha"] or "")[:12],
            "size": r["size"], "enabled": bool(r["enabled"]), "note": r["note"] or "", "version": r["version"],
            "created_by": r["created_by"], "created_at": r["created_at"], "updated_by": r["updated_by"], "updated_at": r["updated_at"]}


def list_files() -> list:
    return [shape(r) for r in db.all(SecretFile, order=SecretFile.path, cols=_META)]


def get_meta(fid: int):
    r = db.get(SecretFile, SecretFile.id == int(fid), cols=_META)
    return shape(r) if r else None


def read(fid: int) -> tuple:
    """(meta, plain bytes) or (None, None)."""
    r = db.get(SecretFile, SecretFile.id == int(fid))
    if not r:
        return None, None
    return shape(r), _dec(r["content"])


def add(path: str, raw: bytes, user: str, label: str = "", mode="600", note: str = "", enabled: bool = True, env_target: str = ".env") -> dict:
    p, m, raw = clean_path(path, env_target), clean_mode(mode), _check_content(raw)
    if db.count(SecretFile) >= MAX_FILES:
        raise SecretFileError(f"At most {MAX_FILES} files can be stored.")
    if db.exists(SecretFile, SecretFile.path == p):
        raise SecretFileError(f"A file for {p} already exists. Edit it instead.")
    _clash(p)
    now = time.time()
    fid = db.insert(SecretFile, label=(label or "").strip()[:120], path=p, mode=m, content=_enc(raw), sha=hashlib.sha256(raw).hexdigest(),
                    size=len(raw), enabled=1 if enabled else 0, note=(note or "")[:200], version=1, created_by=user, created_at=now,
                    updated_by=user, updated_at=now)
    return get_meta(fid)


def update(fid: int, user: str, path=None, raw: bytes = None, label=None, mode=None, note=None, enabled=None, env_target: str = ".env") -> dict:
    cur = db.get(SecretFile, SecretFile.id == int(fid), cols=_META)
    if not cur:
        raise SecretFileError("File not found")
    vals = {}
    if path is not None and path.strip() != cur["path"]:
        p = clean_path(path, env_target)
        if db.exists(SecretFile, SecretFile.path == p, SecretFile.id != int(fid)):
            raise SecretFileError(f"A file for {p} already exists.")
        _clash(p, ignore=int(fid))
        vals["path"] = p
    if mode is not None:
        vals["mode"] = clean_mode(mode)
    if label is not None:
        vals["label"] = label.strip()[:120]
    if note is not None:
        vals["note"] = note[:200]
    if enabled is not None:
        vals["enabled"] = 1 if enabled else 0
    if raw is not None:
        raw = _check_content(raw)
        vals.update(content=_enc(raw), sha=hashlib.sha256(raw).hexdigest(), size=len(raw), version=cur["version"] + 1)
    if not vals:
        return shape(cur)
    vals.update(updated_by=user, updated_at=time.time())
    db.update(SecretFile, SecretFile.id == int(fid), **vals)
    return get_meta(fid)


def remove(fid: int) -> bool:
    return db.delete(SecretFile, SecretFile.id == int(fid)) > 0


def _clash(p: str, ignore: int = 0) -> None:
    """A file may not sit inside another stored file's path (file vs folder conflict)."""
    for r in db.all(SecretFile, cols=[SecretFile.id, SecretFile.path]):
        if r["id"] == ignore:
            continue
        o = r["path"]
        if p.startswith(o + "/") or o.startswith(p + "/"):
            raise SecretFileError(f"{p} conflicts with {o}: one would have to be both a file and a folder.")


# ---- writing into a release ----------------------------------------------------------------------
def _write_one(root: Path, rel_path: str, raw: bytes, mode: int) -> None:
    root_r = root.resolve()
    target = root_r.joinpath(*rel_path.split("/"))
    # refuse to follow symlinks anywhere between the release root and the file (a repo could ship one)
    cur = root_r
    for part in rel_path.split("/")[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise SecretFileError(f"{rel_path}: '{cur.relative_to(root_r)}' in the repository is a symlink, refusing to write through it.")
        if cur.exists() and not cur.is_dir():
            raise SecretFileError(f"{rel_path}: '{cur.relative_to(root_r)}' exists in the repository and is a file, not a folder.")
    if root_r not in target.resolve().parents:
        raise SecretFileError(f"{rel_path}: escapes the release folder.")
    if target.is_dir() and not target.is_symlink():
        raise SecretFileError(f"{rel_path}: a folder with this name exists in the repository.")
    old_umask = os.umask(0o027)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    finally:
        os.umask(old_umask)
    fd, tmp = tempfile.mkstemp(prefix=".nazar-sf-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), mode)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def materialize(root: Path, log=None, env_target: str = ".env") -> dict:
    """Write every enabled file into the release folder. Returns {written, skipped, files:[{path,mode,size,sha}]}.
    Raises SecretFileError (nothing on the server is touched yet at that point of a deployment)."""
    rows = db.all(SecretFile, SecretFile.enabled == 1, order=SecretFile.path)
    out, said = [], (log or (lambda *_: None))
    for r in rows:
        try:
            raw = _dec(r["content"])
            if hashlib.sha256(raw).hexdigest() != r["sha"]:
                raise SecretFileError(f"{r['path']}: stored content failed its integrity check.")
            _write_one(root, clean_path(r["path"], env_target), raw, int(r["mode"], 8))
        except SecretFileError:
            raise
        except OSError as e:
            raise SecretFileError(f"{r['path']}: could not be written ({e.strerror or e}).")
        said(f"  wrote {r['path']}  mode {r['mode']}  {r['size']} bytes  sha256 {r['sha'][:12]}  (v{r['version']})")
        out.append({"id": r["id"], "path": r["path"], "mode": r["mode"], "size": r["size"], "sha": r["sha"][:12], "version": r["version"]})
    return {"written": len(out), "files": out}
