"""NOVA key vault: AES-256-GCM encrypted store for upstream provider keys.

Layout (both OUTSIDE the project dir, never in git / static/ / project backups):
    ~/.nova/vault.enc   JSON; one record per key; value encrypted, metadata
                        in the clear but authenticated (used as GCM AAD)
    ~/.nova/master.key  32 random bytes, urlsafe-base64, mode 0600

Rules this module enforces:
  * keys are decrypted into memory only; nothing here ever returns plaintext to
    a caller that did not ask for it by id (get()), and list_masked() is the
    only listing (last-4 only)
  * scrub(text) removes every known key value (and common key shapes) from
    text; it is used on upstream error bodies and installed as a logging
    filter so a key can never reach a log line
  * any failure (no cryptography lib, missing/corrupt vault) degrades to
    "no vault": get() returns None and the caller falls back to env vars

CLI (run on the host that owns the vault):
    python -m vault status
    python -m vault list
    python -m vault import-json   < payload.json   (keys via stdin, never argv)
    python -m vault migrate-env --env .env          (moves upstream keys out of .env)
    python -m vault set <id> --provider P [--paid]  (value on stdin)
    python -m vault delete <id>
    python -m vault backup <dest.enc>               (ciphertext only; NOT the master key)
    python -m vault backup-master <dest>            (master key to a path you choose)
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # pragma: no cover - import guard
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _CRYPTO_OK = True
except Exception:  # noqa: BLE001
    AESGCM = None  # type: ignore
    _CRYPTO_OK = False

logger = logging.getLogger("nova_poc.vault")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
# Shapes of keys we never want in a log line even if they are not in the vault.
_KEY_SHAPES = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|nvapi-[A-Za-z0-9_-]{16,}|thk_live_[A-Za-z0-9_-]{16,}|"
    r"IFM-v1_[A-Za-z0-9_-]{16,}|akml-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{30,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,})"
)


def vault_dir() -> Path:
    return Path(os.getenv("NOVA_VAULT_DIR", str(Path.home() / ".nova"))).expanduser()


def _paths() -> tuple:
    d = vault_dir()
    return d, d / "vault.enc", d / "master.key"


def mask(value: str) -> str:
    """Last-4 only; short values reveal nothing."""
    return ("…" + value[-4:]) if len(value) >= 12 else "…****"


class Vault:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._mtime = -1.0
        self._records: Dict[str, Dict[str, Any]] = {}
        self._plain: Dict[str, str] = {}      # id -> decrypted value (memory only)
        self._master: Optional[bytes] = None
        self.error: Optional[str] = None

    # -- master key ---------------------------------------------------------
    def _load_master(self, create: bool = False) -> Optional[bytes]:
        if self._master:
            return self._master
        env = os.getenv("NOVA_MASTER_KEY", "").strip()
        if env:
            try:
                k = base64.urlsafe_b64decode(env + "=" * (-len(env) % 4))
                if len(k) == 32:
                    self._master = k
                    return k
            except Exception:  # noqa: BLE001
                pass
            self.error = "NOVA_MASTER_KEY is not 32 bytes of urlsafe base64"
            return None
        d, _, mk = _paths()
        if mk.exists():
            try:
                raw = mk.read_text().strip()
                k = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
                if len(k) != 32:
                    raise ValueError("bad length")
                self._master = k
                return k
            except Exception:  # noqa: BLE001
                self.error = "master.key unreadable or wrong length"
                return None
        if create and _CRYPTO_OK:
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
            k = os.urandom(32)
            fd = os.open(mk, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(base64.urlsafe_b64encode(k).decode())
            self._master = k
            return k
        self.error = "no master key"
        return None

    # -- file I/O -----------------------------------------------------------
    @staticmethod
    def _aad(rid: str, meta: Dict[str, Any]) -> bytes:
        return (rid + "|" + json.dumps(meta, sort_keys=True, separators=(",", ":"))).encode()

    def _reload_if_changed(self) -> None:
        _, vf, _ = _paths()
        try:
            mt = vf.stat().st_mtime
        except OSError:
            if self._records:
                self._records, self._plain = {}, {}
            self._mtime = -1.0
            return
        if mt == self._mtime:
            return
        self._records, self._plain = {}, {}
        if not _CRYPTO_OK:
            self.error = "cryptography library not installed"
            self._mtime = mt
            return
        master = self._load_master()
        try:
            doc = json.loads(vf.read_text())
            recs = doc.get("records", {})
            if master:
                aes = AESGCM(master)
                for rid, r in recs.items():
                    try:
                        pt = aes.decrypt(base64.b64decode(r["n"]), base64.b64decode(r["ct"]),
                                         self._aad(rid, r["meta"]))
                        self._plain[rid] = pt.decode()
                    except Exception:  # noqa: BLE001 - wrong key / tampered record
                        logger.error("vault: record %s failed authentication", rid)
            self._records = recs
            self.error = None if master else self.error
        except Exception as e:  # noqa: BLE001
            self.error = f"vault unreadable ({type(e).__name__})"
        self._mtime = mt

    def _write(self) -> None:
        d, vf, _ = _paths()
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        tmp = vf.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"v": 1, "alg": "AES-256-GCM", "records": self._records}, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, vf)
        os.chmod(vf, 0o600)
        self._mtime = vf.stat().st_mtime

    # -- public API ---------------------------------------------------------
    def available(self) -> bool:
        with self._lock:
            self._reload_if_changed()
            return _CRYPTO_OK and bool(self._records) and self.error is None

    def get(self, rid: str) -> Optional[str]:
        with self._lock:
            self._reload_if_changed()
            return self._plain.get(rid)

    def meta(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._reload_if_changed()
            r = self._records.get(rid)
            return dict(r["meta"]) if r else None

    def put(self, rid: str, value: str, provider: str = "", source: str = "",
            paid: bool = False, kind: str = "inference", note: str = "") -> str:
        """Create or rotate. Returns 'created' or 'rotated'."""
        if not _CRYPTO_OK:
            raise RuntimeError("cryptography library not installed")
        if not _ID_RE.match(rid):
            raise ValueError("bad key id (a-z0-9_.- , max 64)")
        value = (value or "").strip()
        if not value or any(c in value for c in "\r\n"):
            raise ValueError("empty or multi-line key value")
        with self._lock:
            self._reload_if_changed()
            master = self._load_master(create=True)
            if not master:
                raise RuntimeError(self.error or "no master key")
            now = time.time()
            old = self._records.get(rid)
            meta = {"provider": provider or (old or {}).get("meta", {}).get("provider", ""),
                    "source": source or (old or {}).get("meta", {}).get("source", ""),
                    "paid": bool(paid), "kind": kind, "note": note,
                    "added_at": (old or {}).get("meta", {}).get("added_at", now),
                    "rotated_at": now if old else None}
            nonce = os.urandom(12)
            ct = AESGCM(master).encrypt(nonce, value.encode(), self._aad(rid, meta))
            self._records[rid] = {"meta": meta, "n": base64.b64encode(nonce).decode(),
                                  "ct": base64.b64encode(ct).decode()}
            self._plain[rid] = value
            self._write()
            return "rotated" if old else "created"

    def delete(self, rid: str) -> bool:
        with self._lock:
            self._reload_if_changed()
            if rid not in self._records:
                return False
            del self._records[rid]
            self._plain.pop(rid, None)
            self._write()
            return True

    def list_masked(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._reload_if_changed()
            out = []
            for rid, r in sorted(self._records.items()):
                m = r["meta"]
                out.append({"id": rid, "provider": m.get("provider", ""), "source": m.get("source", ""),
                            "paid": bool(m.get("paid")), "kind": m.get("kind", "inference"),
                            "note": m.get("note", ""), "added_at": m.get("added_at"),
                            "rotated_at": m.get("rotated_at"),
                            "masked": mask(self._plain[rid]) if rid in self._plain else "(unreadable)"})
            return out

    def known_values(self) -> List[str]:
        with self._lock:
            self._reload_if_changed()
            return [v for v in self._plain.values() if len(v) >= 8]

    def scrub(self, text: Any) -> str:
        s = text if isinstance(text, str) else str(text)
        for v in sorted(self.known_values(), key=len, reverse=True):
            if v in s:
                s = s.replace(v, "[redacted]")
        return _KEY_SHAPES.sub("[redacted]", s)


VAULT = Vault()


def scrub_extra(values: List[str]) -> None:  # pragma: no cover - small helper
    """Register extra in-memory secrets (env-fallback keys) for scrubbing."""
    _EXTRA.update(v for v in values if v and len(v) >= 8)


_EXTRA: set = set()


def scrub(text: Any) -> str:
    s = VAULT.scrub(text)
    for v in _EXTRA:
        if v in s:
            s = s.replace(v, "[redacted]")
    return s


class ScrubFilter(logging.Filter):
    """Logging filter: redact keys from every record that passes through."""
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            clean = scrub(msg)
            if clean != msg:
                record.msg, record.args = clean, ()
        except Exception:  # noqa: BLE001
            pass
        return True


def install_log_scrubber() -> None:
    f = ScrubFilter()
    for name in ("", "nova_poc", "uvicorn", "uvicorn.error", "uvicorn.access", "httpx"):
        lg = logging.getLogger(name)
        if not any(isinstance(x, ScrubFilter) for x in lg.filters):
            lg.addFilter(f)
        for h in lg.handlers:
            if not any(isinstance(x, ScrubFilter) for x in h.filters):
                h.addFilter(f)


# ---------------------------------------------------------------------------
# .env migration: which env vars are upstream inference keys -> vault ids.
# ---------------------------------------------------------------------------
ENV_KEY_MAP: Dict[str, Dict[str, Any]] = {
    "NOVA_API_KEY": {"id": "nova", "provider": "nova"},
    "COHERE_API_KEY": {"id": "cohere", "provider": "cohere"},
    "OPENROUTER_API_KEY": {"id": "openrouter", "provider": "openrouter"},
    "CLOUDFLARE_API_TOKEN": {"id": "cloudflare", "provider": "cloudflare"},
    "MISTRAL_API_KEY": {"id": "mistral", "provider": "mistral"},
    "UPSTAGE_API_KEY": {"id": "upstage", "provider": "upstage"},
    "INCEPTION_API_KEY": {"id": "inception", "provider": "inception"},
    "REQUESTY_API_KEY": {"id": "requesty", "provider": "requesty"},
    "NVIM_API_KEY": {"id": "nvidia", "provider": "nvidia"},
    "AGNES_API_KEY": {"id": "agnes", "provider": "agnes"},
    "IFM_API_KEY": {"id": "ifm", "provider": "ifm"},
    "INFRON_API_KEY": {"id": "infron", "provider": "infron"},
    "GMI_API_KEY": {"id": "gmi", "provider": "gmi"},
    # not inference keys, but secrets that must not sit in plaintext .env
    "GITHUB_PAT": {"id": "misc-github-pat", "provider": "", "kind": "other"},
    "FLY_API_TOKEN": {"id": "misc-fly-token", "provider": "", "kind": "other"},
}
_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def migrate_env(env_path: Path, rewrite: bool = True) -> Dict[str, Any]:
    """Move upstream keys from a .env into the vault, verify the round trip,
    then rewrite the .env without them (and without bare/non-assignment
    token lines). Prints/returns names only, never values."""
    lines = env_path.read_text().splitlines()
    moved: List[str] = []
    dropped_bare = 0
    keep: List[str] = []
    for ln in lines:
        m = _ENV_LINE.match(ln)
        if not m:
            if ln.strip() and not ln.lstrip().startswith("#"):
                dropped_bare += 1       # bare token echoed whenever .env is sourced
                continue
            keep.append(ln)
            continue
        name, val = m.group(1), m.group(2).strip().strip('"').strip("'")
        spec = ENV_KEY_MAP.get(name)
        if spec and val:
            VAULT.put(spec["id"], val, provider=spec.get("provider", ""),
                      source=f"phone .env {name}", paid=False, kind=spec.get("kind", "inference"))
            if VAULT.get(spec["id"]) != val:
                raise RuntimeError(f"round-trip check failed for {spec['id']}; .env untouched")
            moved.append(spec["id"])
            continue
        keep.append(ln)
    if rewrite:
        tmp = env_path.with_suffix(".new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(keep).rstrip("\n") + "\n")
        os.replace(tmp, env_path)
    return {"moved": moved, "bare_lines_dropped": dropped_bare, "env_rewritten": rewrite}


def _main(argv: List[str]) -> int:  # pragma: no cover - CLI glue
    import argparse
    ap = argparse.ArgumentParser(prog="vault")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("list")
    sub.add_parser("import-json")
    me = sub.add_parser("migrate-env")
    me.add_argument("--env", default=".env")
    se = sub.add_parser("set")
    se.add_argument("id"); se.add_argument("--provider", default=""); se.add_argument("--paid", action="store_true")
    de = sub.add_parser("delete"); de.add_argument("id")
    bk = sub.add_parser("backup"); bk.add_argument("dest")
    bm = sub.add_parser("backup-master"); bm.add_argument("dest")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps({"crypto": _CRYPTO_OK, "dir": str(vault_dir()), "records": len(VAULT.list_masked()),
                          "error": VAULT.error}))
    elif a.cmd == "list":
        for r in VAULT.list_masked():
            print(f"{r['id']:34} {r['provider']:22} paid={int(r['paid'])} {r['masked']}  src={r['source']}")
    elif a.cmd == "import-json":
        payload = json.load(sys.stdin)        # {"keys":[{id,value,provider,source,paid,kind,note}]}
        res = {"created": 0, "rotated": 0}
        for k in payload.get("keys", []):
            res[VAULT.put(k["id"], k["value"], k.get("provider", ""), k.get("source", ""),
                          bool(k.get("paid")), k.get("kind", "inference"), k.get("note", ""))] += 1
        print(json.dumps(res))
    elif a.cmd == "migrate-env":
        print(json.dumps(migrate_env(Path(a.env))))
    elif a.cmd == "set":
        print(VAULT.put(a.id, sys.stdin.readline().strip(), a.provider, "cli", a.paid))
    elif a.cmd == "delete":
        print("deleted" if VAULT.delete(a.id) else "not found")
    elif a.cmd == "backup":
        import shutil
        _, vf, _ = _paths()
        shutil.copyfile(vf, a.dest); os.chmod(a.dest, 0o600); print("ciphertext copied (no master key)")
    elif a.cmd == "backup-master":
        _, vf, mk = _paths()
        if Path(a.dest).resolve().parent == vf.resolve().parent:
            print("refusing: choose a location away from the vault", file=sys.stderr); return 2
        import shutil
        shutil.copyfile(mk, a.dest); os.chmod(a.dest, 0o600); print("master key copied")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(_main(sys.argv[1:]))
