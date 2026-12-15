#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app.py — backend for the QR-xerox shop automation project.

Flow (v2 — the operator PIN is the LAST step; nothing is uploaded/printed before it)
-------------------------------------------------------------------------
1. Customer scans the shop QR -> opens template/index.html (GitHub Pages
   and/or served by this server) -> uploads the PDF(s), CONFIRMS the detected
   page count, chooses payment type (CASH at counter or UPI), pays + enters
   the UTR if UPI.
2. The order arrives at THIS backend and the file(s) are kept ONLY in the
   local folder data/incoming/ with status "received" — nothing is uploaded
   to GitHub and nothing prints yet.
   (Offline case: if this server is unreachable, the browser queues the
   order and sends it directly to the repo input/ folder as
   *unreleased* — it still cannot print until the operator releases it.)
3. Operator opens template/operator.html, clicks "Release & print" on the
   order and enters the 4-digit operator PIN. This is the LAST step and it
   is NOT tied to the payment (cash/UPI/UTR are customer-side details the
   panel only displays). The PIN is changeable from the panel itself.
4. Only after the PIN is accepted does the backend UPLOAD the file(s) to the
   input/ folder of the GitHub repo, mark the order approved; the poller then
   downloads them back, prints on the xerox machine and DELETES them from
   GitHub. Failed prints go to ./failed_print/. A file already released but
   whose repo upload failed prints from its local copy.
5. Every successful print is written to today's history
   (history/history-YYYY-MM-DD.json). At end of day (config `purge`, default
   00:05) the day's history is archived once and then deleted.

Run
---
    python app.py
Env overrides: XEROX_CONFIG, XEROX_PORT,
               XEROX_MOCK_GITHUB, XEROX_MOCK_PRINTER, XEROX_MOCK_PRINTER_FAIL
"""

import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from flask import Flask, abort, jsonify, request, send_file, send_from_directory

# ---------------------------------------------------------------------------
# paths / constants
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "template"
DATA_DIR = BASE_DIR / "data"
INCOMING_DIR = DATA_DIR / "incoming"      # files waiting for the operator PIN
DOWNLOADS = BASE_DIR / "downloads"
FAILED_DIR = BASE_DIR / "failed_print"
HISTORY_DIR = BASE_DIR / "history"
SPOOL_DIR = BASE_DIR / "print_spool"

ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_FILES_PER_ORDER = 5
MAX_LOG_NOTES = 12
PIN_FAIL_WINDOW = 600          # seconds
PIN_FAIL_MAX = 5               # wrong attempts allowed per window
DEFAULT_PIN_SHA256 = hashlib.sha256(b"1234").hexdigest()

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/manifest+json", ".json")
mimetypes.add_type("image/svg+xml", ".svg")


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def now_s():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def coerce_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def coerce_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def safe_filename(name, fallback="document.pdf"):
    name = os.path.basename(str(name or ""))
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    if not name:
        return fallback
    if Path(name).suffix.lower() not in ALLOWED_EXT:
        name += ".pdf"
    return name[:90]


def gh_quote(path):
    """URL-encode a repo path segment-wise, keeping '/' separators."""
    return quote(str(path), safe="/")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def load_config():
    cfg_path = os.environ.get("XEROX_CONFIG") or str(BASE_DIR / "config.json")
    if not Path(cfg_path).exists():
        cfg_path = str(BASE_DIR / "config.example.json")
        log(f"config.json not found - falling back to {cfg_path} "
            "(copy it to config.json and fill in your values)")
    with open(cfg_path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    mock = cfg.setdefault("mock", {})
    if os.environ.get("XEROX_MOCK_GITHUB"):
        mock["github"] = True
    if os.environ.get("XEROX_MOCK_PRINTER"):
        mock["printer"] = True
    if os.environ.get("XEROX_MOCK_PRINTER_FAIL"):
        mock["printer_fail"] = True
    if os.environ.get("XEROX_PORT"):
        cfg["port"] = int(os.environ["XEROX_PORT"])
    cfg["_config_file"] = cfg_path
    return cfg


CFG = load_config()


def compute_amount(doc_type_id, pages, copies):
    """Look up the rate for doc_type_id and return (amount, label) or (None, id)."""
    for r in CFG.get("rates", []):
        if r.get("id") == doc_type_id:
            amount = round(coerce_float(r.get("price_per_page")) * pages * copies, 2)
            return amount, r.get("label", doc_type_id)
    return None, doc_type_id


# ---------------------------------------------------------------------------
# GitHub client (real API or a local mock repo folder)
# ---------------------------------------------------------------------------
class GitHubError(Exception):
    pass


class GitHubClient:
    def __init__(self, cfg):
        g = cfg.get("github", {})
        self.owner = str(g.get("owner", "")).strip()
        self.repo = str(g.get("repo", "xerox")).strip()
        self.branch = str(g.get("branch", "main")).strip()
        self.input_folder = str(g.get("input_folder", "input")).strip("/")
        self.files_folder = f"{self.input_folder}/files"
        token = os.environ.get(g.get("token_env") or "GITHUB_TOKEN") or g.get("token") or ""
        self.mock = bool(cfg.get("mock", {}).get("github"))
        self.mock_dir = BASE_DIR / "mock_repo"
        self.api = "https://api.github.com"
        self.session = requests.Session()
        self.session.headers["Accept"] = "application/vnd.github+json"
        if token and not self.mock:
            self.session.headers["Authorization"] = f"Bearer {token}"
        if "YOUR_GITHUB_USERNAME" in self.owner:
            self.owner = ""

    def _url(self, path):
        return f"{self.api}/repos/{self.owner}/{self.repo}/contents/{gh_quote(path)}"

    # -- read ---------------------------------------------------------------
    def list_dir(self, path):
        """List files directly inside `path` -> [{name, path, sha, size}]."""
        if self.mock:
            d = self.mock_dir / path
            if not d.is_dir():
                return []
            out = []
            for p in sorted(d.iterdir()):
                if p.is_file():
                    out.append({
                        "name": p.name,
                        "path": f"{path}/{p.name}",
                        "sha": hashlib.sha1(p.read_bytes()).hexdigest(),
                        "size": p.stat().st_size,
                    })
            return out
        if not self.owner:
            return []
        r = self.session.get(self._url(path), params={"ref": self.branch}, timeout=30)
        if r.status_code == 404:
            return []
        if r.status_code != 200:
            raise GitHubError(f"list {path}: HTTP {r.status_code} {r.text[:200]}")
        return [
            {"name": x["name"], "path": x["path"], "sha": x["sha"],
             "size": x.get("size", 0)}
            for x in r.json() if x.get("type") == "file"
        ]

    def get_file_meta(self, path):
        """Return {sha, size, name} or None if the file does not exist."""
        if self.mock:
            p = self.mock_dir / path
            if not p.is_file():
                return None
            return {"sha": hashlib.sha1(p.read_bytes()).hexdigest(),
                    "size": p.stat().st_size, "name": p.name}
        if not self.owner:
            return None
        r = self.session.get(self._url(path), params={"ref": self.branch}, timeout=30)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise GitHubError(f"get meta {path}: HTTP {r.status_code}")
        j = r.json()
        return {"sha": j["sha"], "size": j.get("size", 0), "name": j["name"]}

    def download_file(self, path):
        """Return the raw bytes of a file in the repo."""
        if self.mock:
            p = self.mock_dir / path
            if not p.is_file():
                raise GitHubError(f"missing in mock repo: {path}")
            return p.read_bytes()
        if not self.owner:
            raise GitHubError("github.owner not configured")
        r = self.session.get(self._url(path), params={"ref": self.branch},
                             headers={"Accept": "application/vnd.github.raw"},
                             timeout=60)
        if r.status_code != 200:
            raise GitHubError(f"download {path}: HTTP {r.status_code}")
        return r.content

    # -- write --------------------------------------------------------------
    def upload_file(self, path, data, message="xerox upload"):
        """Create/overwrite a file. Fails loudly so callers can fall back."""
        if self.mock:
            p = self.mock_dir / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            return {"ok": True}
        if not self.owner:
            raise GitHubError("github.owner not configured - cannot upload")
        body = {"message": message, "branch": self.branch,
                "content": base64.b64encode(data).decode("ascii")}
        existing = self.get_file_meta(path)
        if existing:
            body["sha"] = existing["sha"]
        r = self.session.put(self._url(path), json=body, timeout=120)
        if r.status_code not in (200, 201):
            raise GitHubError(f"upload {path}: HTTP {r.status_code} {r.text[:300]}")
        return r.json()

    def delete_file(self, path, message="xerox: remove after processing"):
        if self.mock:
            p = self.mock_dir / path
            if p.is_file():
                p.unlink()
            return True
        if not self.owner:
            return False
        info = self.get_file_meta(path)
        if info is None:
            return True
        r = self.session.delete(self._url(path),
                                json={"message": message, "branch": self.branch,
                                      "sha": info["sha"]},
                                timeout=60)
        if r.status_code not in (200, 404):
            raise GitHubError(f"delete {path}: HTTP {r.status_code} {r.text[:200]}")
        return True

    def health(self):
        if self.mock:
            return {"ok": True, "mode": "mock",
                    "message": "mock repo (local folder mock_repo/)"}
        if not self.owner:
            return {"ok": False, "mode": "github",
                    "message": "github.owner not set in config.json"}
        try:
            r = self.session.get(f"{self.api}/repos/{self.owner}/{self.repo}",
                                 timeout=10)
            if r.status_code == 200:
                return {"ok": True, "mode": "github",
                        "repo": f"{self.owner}/{self.repo}",
                        "private": r.json().get("private")}
            if r.status_code == 401:
                return {"ok": False, "mode": "github", "message": "bad token (401)"}
            if r.status_code == 404:
                return {"ok": False, "mode": "github", "message": "repo not found (404)"}
            return {"ok": False, "mode": "github", "message": f"HTTP {r.status_code}"}
        except Exception as exc:
            return {"ok": False, "mode": "github", "message": str(exc)}


# ---------------------------------------------------------------------------
# Printer - auto-detects the OS, falls back to a spool folder
# ---------------------------------------------------------------------------
class Printer:
    def __init__(self, cfg):
        self.configured_name = str(cfg.get("printer_name") or "").strip()
        self.copies = max(1, coerce_int(cfg.get("print_copies"), 1))
        self.options = [str(o) for o in (cfg.get("print_options") or [])]
        self.mock = bool(cfg.get("mock", {}).get("printer"))
        self.fail_mock = bool(cfg.get("mock", {}).get("printer_fail"))
        self.mock_out = BASE_DIR / "mock_print_out"
        self.spool = SPOOL_DIR
        self.system = platform.system()

    def backend_name(self):
        if self.mock:
            return "mock"
        if self.system == "Windows":
            return "Windows (ShellExecute printto / default app)"
        if self.system in ("Linux", "Darwin"):
            return "CUPS (lp)"
        return f"unknown ({self.system})"

    def info(self):
        return {
            "backend": self.backend_name(),
            "printer_name": self.configured_name or "(default printer)",
            "system": self.system,
            "copies": self.copies,
            "mock": self.mock,
            "fail_mock": self.fail_mock,
        }

    def print_file(self, path, copies=None):
        """Send `path` to the printer. Returns (ok: bool, message: str).

        Never raises: on a hard failure the file is copied to print_spool/ so
        the operator can still print it manually and nothing is lost."""
        copies = max(1, coerce_int(copies, 1) or 1)
        try:
            if self.mock:
                time.sleep(0.5)
                if self.fail_mock:
                    return False, "mock printer failure (XEROX_MOCK_PRINTER_FAIL test mode)"
                self.mock_out.mkdir(parents=True, exist_ok=True)
                dest = self.mock_out / f"{datetime.now():%H%M%S}_{path.name}"
                shutil.copy2(path, dest)
                return True, f"mock-printed to {dest}"
            if self.system == "Windows":
                return self._print_windows(path, copies)
            return self._print_cups(path, copies)
        except Exception as exc:
            self.spool.mkdir(parents=True, exist_ok=True)
            dest = self.spool / f"{datetime.now():%Y%m%d_%H%M%S}_{path.name}"
            shutil.copy2(path, dest)
            return False, (f"printer error: {exc}; file saved to "
                           f"print_spool/{dest.name} - print it manually")

    def _print_windows(self, path, copies):
        try:
            import win32api  # noqa: F401
            import win32print
        except ImportError:
            os.startfile(str(path), "print")  # default app prints to default printer
            time.sleep(2.0)
            return True, ("sent via default app (install pywin32 + set printer_name "
                          "in config.json for direct printer control)")
        printer = self.configured_name or win32print.GetDefaultPrinter()
        for _ in range(copies):
            rc = win32api.ShellExecute(0, "printto", str(path), f'"{printer}"', ".", 0)
            if rc <= 32:
                raise RuntimeError(
                    f"ShellExecute printto returned {rc} - is a PDF/ image app "
                    "installed and set as default for this file type?")
            time.sleep(1.5)
        return True, f"sent {copies} copy(ies) to '{printer}'"

    def _print_cups(self, path, copies):
        cmd = ["lp", "-c"]
        if self.configured_name:
            cmd += ["-d", self.configured_name]
        cmd += ["-n", str(copies)]
        for opt in self.options:
            cmd += ["-o", opt]
        cmd.append(str(path))
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if p.returncode != 0 and self.options:
            # retry without the custom -o options (some drivers reject them)
            cmd2 = ["lp", "-c", "-n", str(copies), str(path)]
            p = subprocess.run(cmd2, capture_output=True, text=True, timeout=180)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip() or "lp command failed")
        return True, p.stdout.strip() or "accepted by CUPS"


# ---------------------------------------------------------------------------
# Store - local order state (data/state.json)
# ---------------------------------------------------------------------------
class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.orders = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                self.orders = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception as exc:
                log(f"state.json unreadable ({exc}) - starting with empty state")
                self.orders = {}

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.orders, indent=2, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self.path)

    def get(self, oid):
        with self.lock:
            return self.orders.get(oid)

    def upsert(self, order):
        with self.lock:
            self.orders[order["order_id"]] = order
            self.save()

    def update(self, oid, **fields):
        with self.lock:
            o = self.orders.get(oid)
            if o is None:
                return None
            o.update(fields)
            self.save()
            return o

    def all(self):
        with self.lock:
            return list(self.orders.values())

    def reset_printing(self):
        """Recover orders stuck in 'printing' after a crash/restart."""
        n = 0
        with self.lock:
            for o in self.orders.values():
                if o.get("status") == "printing":
                    o["status"] = "approved"
                    n += 1
            if n:
                self.save()
        if n:
            log(f"recovered {n} order(s) stuck in 'printing' -> back to 'approved'")


# ---------------------------------------------------------------------------
# orders / metadata helpers
# ---------------------------------------------------------------------------
def append_note(order, msg):
    notes = list(order.get("notes") or [])
    notes.append(f"{now_s()} {msg}")
    return notes[-MAX_LOG_NOTES:]


def parse_files_meta(meta, oid):
    """Build the per-file list for an order from its metadata dict."""
    out = []
    for f in (meta.get("files") or []):
        if isinstance(f, dict) and f.get("name"):
            out.append({
                "name": safe_filename(f.get("name")),
                "incoming_path": f.get("incoming_path") or None,
                "repo_path": f.get("repo_path") or f.get("path") or None,
                "printed": bool(f.get("printed")),
            })
    if not out and (meta.get("file_name") or meta.get("file_path")):
        name = safe_filename(meta.get("file_name"))
        path = meta.get("file_path") or f"{GH.files_folder}/{oid}__{name}"
        out.append({"name": name, "incoming_path": None,
                    "repo_path": path, "printed": False})
    return out


def order_from_meta(meta, meta_path, source):
    """Local state entry for an order discovered/created from metadata."""
    oid = str(meta.get("order_id") or "UNKNOWN")
    pm = str(meta.get("pay_method") or meta.get("paid_via") or "").lower()
    if pm not in ("cash", "upi"):
        pm = ""
    return {
        "order_id": oid,
        "created_at": meta.get("created_at") or now_s(),
        "customer_name": str(meta.get("customer_name") or ""),
        "phone": str(meta.get("phone") or ""),
        "doc_type": str(meta.get("doc_type") or ""),
        "doc_type_label": str(meta.get("doc_type_label") or "Unknown"),
        "pages": coerce_int(meta.get("pages"), 0),
        "copies": max(1, coerce_int(meta.get("copies"), 1)),
        "amount": coerce_float(meta.get("amount"), 0.0),
        "pay_method": pm,
        "utr": str(meta.get("utr") or ""),
        "files": parse_files_meta(meta, oid),
        "repo_meta_path": meta_path,
        "status": "received",
        "released": False,
        "printed_at": None,
        "failed_file": None,
        "print_attempts": 0,
        "notes": [f"{now_s()} order discovered in repo ({source})"],
        "source": source,
    }


def repo_meta_dict(order):
    """Metadata written to the repo AFTER the operator releases it with the PIN."""
    oid = order["order_id"]
    return {
        "order_id": oid,
        "created_at": order.get("created_at"),
        "customer_name": order.get("customer_name", ""),
        "phone": order.get("phone", ""),
        "doc_type": order.get("doc_type", ""),
        "doc_type_label": order.get("doc_type_label", ""),
        "pages": order.get("pages", 0),
        "copies": order.get("copies", 1),
        "amount": order.get("amount", 0.0),
        "pay_method": order.get("pay_method", ""),
        "utr": order.get("utr", ""),
        "released": True,
        "released_at": now_s(),
        "files": [
            {"name": f["name"],
             "repo_path": f.get("repo_path") or
                          f"{GH.files_folder}/{oid}__{i:02d}__{f['name']}"}
            for i, f in enumerate(order.get("files") or [])
        ],
        "source": "backend",
    }


# ---------------------------------------------------------------------------
# History - today's completed prints, purged at end of day
# ---------------------------------------------------------------------------
class History:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()

    def today_path(self):
        return self.folder / f"history-{datetime.now():%Y-%m-%d}.json"

    def _read(self, path):
        if not path.exists():
            return []
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []

    def add(self, entry):
        p = self.today_path()
        with self.lock:
            rows = self._read(p)
            rows.append(entry)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows, indent=2, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, p)

    def today(self):
        with self.lock:
            return self._read(self.today_path())

    def totals(self):
        rows = self.today()
        return {
            "orders": len(rows),
            "pages": sum(coerce_int(r.get("pages")) for r in rows),
            "amount": round(sum(coerce_float(r.get("amount")) for r in rows), 2),
        }

    def purge(self, archive=True):
        """Delete today's history (optionally archive it first).

        Returns the archive file name, or None if there was nothing to purge."""
        p = self.today_path()
        with self.lock:
            if not p.exists():
                return None
            if archive:
                arc = self.folder / "archive"
                arc.mkdir(parents=True, exist_ok=True)
                dest = arc / p.name
                os.replace(p, dest)
                return dest.name
            p.unlink()
            return None


# ---------------------------------------------------------------------------
# Operator PIN - sha256-checked, brute-force limited, CHANGEABLE from the panel
# ---------------------------------------------------------------------------
class Auth:
    """The PIN is not fixed: config.json only bootstraps the FIRST PIN; once
    the operator changes it from the panel, data/operator_pin.json wins."""

    def __init__(self, bootstrap_hash, override_path):
        self.override_path = Path(override_path)
        self.pin_hash = (bootstrap_hash or DEFAULT_PIN_SHA256).lower()
        if self.override_path.exists():
            try:
                saved = json.loads(self.override_path.read_text(encoding="utf-8"))
                h = str(saved.get("pin_sha256") or "").lower()
                if re.fullmatch(r"[0-9a-f]{64}", h):
                    self.pin_hash = h
            except Exception as exc:
                log(f"operator_pin.json unreadable ({exc}) - using config PIN")
        self.is_default = self.pin_hash == DEFAULT_PIN_SHA256
        if self.is_default:
            log("WARNING: operator PIN is the default 1234 - change it in the "
                "operator panel (Change PIN button)")
        self.fails = []           # timestamps of recent wrong attempts
        self.lock = threading.Lock()

    def check(self, pin):
        """Return (True,) | (False, 'wrong PIN', left) | (False, 'locked', wait)."""
        now = time.time()
        with self.lock:
            self.fails = [t for t in self.fails if now - t < PIN_FAIL_WINDOW]
            if len(self.fails) >= PIN_FAIL_MAX:
                wait = int(PIN_FAIL_WINDOW - (now - self.fails[0])) + 1
                return (False, "locked", wait)
        digest = hashlib.sha256((pin or "").strip().encode("utf-8")).hexdigest()
        if hmac.compare_digest(digest, self.pin_hash):
            with self.lock:
                self.fails = []
            return (True,)
        with self.lock:
            self.fails.append(now)
        remaining = PIN_FAIL_MAX - len(self.fails)
        return (False, "wrong PIN", max(1, remaining))

    def set_pin(self, current, new):
        """Change the operator PIN (the current PIN gates the change)."""
        new = str(new or "").strip()
        if not re.fullmatch(r"\d{4,6}", new):
            return (False, "new PIN must be 4-6 digits", 400)
        res = self.check(str(current or ""))
        if not res[0]:
            if res[1] == "locked":
                return (False, f"too many wrong attempts - wait {res[2]}s", 429)
            return (False, f"{res[1]} ({res[2]} attempt(s) left)", 401)
        digest = hashlib.sha256(new.encode("utf-8")).hexdigest()
        tmp = self.override_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pin_sha256": digest, "changed_at": now_s()},
                                  indent=2), encoding="utf-8")
        os.replace(tmp, self.override_path)
        with self.lock:
            self.pin_hash = digest
            self.fails = []
            self.is_default = False
        log("operator PIN changed from the panel")
        return (True, "operator PIN changed", 200)


AUTH = Auth(CFG.get("operator", {}).get("pin_sha256"), DATA_DIR / "operator_pin.json")
GH = GitHubClient(CFG)
PRINTER = Printer(CFG)
STORE = Store(DATA_DIR / "state.json")
HIST = History(HISTORY_DIR)


def build_test_pdf():
    """Minimal valid one-page PDF used by the 'print test page' button."""
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}

    def add(obj_id, body):
        offsets[obj_id] = len(out)
        out.extend(f"{obj_id} 0 obj\n{body}\nendobj\n".encode("latin-1"))

    stream = (b"BT /F1 22 Tf 72 720 Td (XEROX TEST PAGE) Tj "
              b"0 -34 Td (If you can read this, printing works.) Tj ET")
    add(1, "<< /Type /Catalog /Pages 2 0 R >>")
    add(2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    add(3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
           "/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>")
    add(4, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    add(5, f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1") + stream +
           b"\nendstream")
    xref_pos = len(out)
    out.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for i in range(1, 6):
        out.extend(f"{offsets[i]:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF"
               .encode("latin-1"))
    return bytes(out)


# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 96 * 1024 * 1024  # hard cap (5 files x 25 MB)

_LAST_REPO_SYNC = 0.0
_LAST_SYNC_LOCK = threading.Lock()


@app.after_request
def add_cors(resp):
    resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    resp.headers.setdefault("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    resp.headers.setdefault("Access-Control-Allow-Headers", "Content-Type")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def pin_from(body):
    res = AUTH.check(str(body.get("pin") or ""))
    if res[0]:
        return None
    if res[1] == "locked":
        return (jsonify({"ok": False,
                         "error": f"too many wrong attempts - wait {res[2]}s"}), 429)
    return (jsonify({"ok": False,
                     "error": f"{res[1]} ({res[2]} attempt(s) left before lockout)"}), 401)


# -- pages ------------------------------------------------------------------
@app.route("/")
def page_index():
    return send_from_directory(TEMPLATE_DIR, "index.html")


@app.route("/operator")
def page_operator():
    return send_from_directory(TEMPLATE_DIR, "operator.html")


@app.route("/<path:filename>")
def page_static(filename):
    return send_from_directory(TEMPLATE_DIR, filename)


# -- public API -------------------------------------------------------------
@app.get("/api/health")
def api_health():
    return jsonify({
        "ok": True,
        "service": "xerox-backend",
        "time": now_s(),
        "github": GH.health(),
        "printer": PRINTER.info(),
        "poll_seconds": coerce_int(CFG.get("poll_seconds"), 20),
        "purge": CFG.get("purge", {}),
    })


@app.get("/api/config/public")
def api_config_public():
    g = CFG.get("github", {})
    shop = CFG.get("shop", {})
    browser = None
    if g.get("browser_uploads"):
        tok = g.get("browser_token") or g.get("token") or ""
        if tok and GH.owner:
            browser = {"owner": GH.owner, "repo": GH.repo,
                       "branch": GH.branch, "token": tok}
    return jsonify({
        "ok": True,
        "shop": {
            "name": shop.get("name", "Xerox Shop"),
            "payee_name": shop.get("payee_name") or shop.get("name", "Xerox Shop"),
            "upi_id": shop.get("upi_id", ""),
            "phone": shop.get("phone", ""),
        },
        "rates": CFG.get("rates", []),
        "github_browser": browser,
        "frontend_url": CFG.get("frontend", {}).get("public_url", ""),
        "max_upload_mb": coerce_int(CFG.get("max_upload_mb"), 25),
        "max_files": MAX_FILES_PER_ORDER,
        "input_folder": GH.input_folder,
    })


@app.get("/api/qr")
def api_qr():
    """UPI payment QR (PNG) for the given amount - used by the payment step."""
    shop = CFG.get("shop", {})
    upi_id = shop.get("upi_id") or ""
    if not upi_id:
        abort(404)
    try:
        import qrcode
    except ImportError:
        abort(404)
    amount = request.args.get("amount", "").strip()
    name = quote(shop.get("payee_name") or shop.get("name") or "Xerox")
    url = f"upi://pay?pa={quote(upi_id)}&pn={name}&cu=INR&tn={quote('Xerox order')}"
    if re.fullmatch(r"\d+(\.\d{1,2})?", amount):
        url += f"&am={amount}"
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png", download_name="upi_qr.png")


@app.post("/api/order")
def api_order():
    """Intake: files are kept LOCALLY, unreleased. No repo upload, no printing
    until the operator enters the PIN (/api/operator/release)."""
    uploads = [f for f in request.files.getlist("file") if f and f.filename]
    if not uploads:
        return jsonify({"ok": False, "error": "no file uploaded"}), 400
    if len(uploads) > MAX_FILES_PER_ORDER:
        return jsonify({"ok": False,
                        "error": f"max {MAX_FILES_PER_ORDER} files per order"}), 400
    max_mb = coerce_int(CFG.get("max_upload_mb"), 25)
    payload = {}
    try:
        payload = json.loads(request.form.get("payload") or "{}")
    except ValueError:
        return jsonify({"ok": False, "error": "payload is not valid JSON"}), 400

    doc_type = str(payload.get("doc_type") or "")
    pages = coerce_int(payload.get("pages"), 0)
    copies = max(1, coerce_int(payload.get("copies"), 1))
    amount, label = compute_amount(doc_type, pages, copies)
    if pages <= 0 or pages > 5000:
        return jsonify({"ok": False, "error": "invalid page count"}), 400
    if amount is None:
        return jsonify({"ok": False, "error": f"unknown document type {doc_type!r}"}), 400

    pay_method = str(payload.get("pay_method") or "").strip().lower()
    if pay_method not in ("cash", "upi"):
        return jsonify({"ok": False, "error": "pay_method must be 'cash' or 'upi'"}), 400
    utr = str(payload.get("utr") or "").strip()
    if pay_method == "upi" and not re.fullmatch(r"\d{12}", utr):
        return jsonify({"ok": False,
                        "error": "UPI orders need the 12-digit UPI reference (UTR)"}), 400
    if pay_method == "cash":
        utr = ""

    # order id (client-supplied so customer & counter match; idempotent retries)
    oid = str(payload.get("order_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{6,64}", oid or ""):
        oid = ""
    if oid:
        try:
            already = STORE.get(oid) is not None or \
                GH.get_file_meta(f"{GH.input_folder}/{oid}.json") is not None
        except Exception:
            already = False
        if already:
            return jsonify({"ok": True, "order_id": oid, "duplicate": True,
                            "amount": amount})
    else:
        oid = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"

    INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    # validate everything first so a bad file never leaves partial state
    checked = []
    for i, f in enumerate(uploads):
        fname = safe_filename(f.filename, fallback=f"document{i + 1}.pdf")
        # check the ORIGINAL extension - 'virus.exe' must not become 'virus.exe.pdf'
        if Path(f.filename).suffix.lower() not in ALLOWED_EXT:
            return jsonify({"ok": False,
                            "error": "only PDF / JPG / PNG files are accepted"}), 400
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(0)
        if size > max_mb * 1024 * 1024:
            return jsonify({"ok": False,
                            "error": f"{fname} is larger than {max_mb} MB"}), 400
        checked.append((i, f, fname, size))
    saved = []
    for i, f, fname, size in checked:
        dest = INCOMING_DIR / f"{oid}__{i:02d}__{fname}"
        f.save(dest)
        saved.append({"name": fname, "incoming_path": str(dest),
                      "repo_path": None, "printed": False})

    meta = {
        "order_id": oid,
        "created_at": payload.get("created_at") or now_s(),
        "customer_name": str(payload.get("customer_name") or "")[:80],
        "phone": str(payload.get("phone") or "")[:20],
        "doc_type": doc_type,
        "doc_type_label": label,
        "pages": pages,
        "copies": copies,
        "amount": amount,
        "pay_method": pay_method,
        "utr": utr,
        "files": [{"name": x["name"] for x in saved}],
        "released": False,
        "source": "backend",
    }
    order = order_from_meta(meta, None, "backend")
    order["files"] = saved                      # keep local incoming paths
    order["notes"] = [f"{now_s()} order received - payment {pay_method}, "
                      f"{len(saved)} file(s), waiting for the operator PIN"]
    STORE.upsert(order)
    log(f"order {oid} received ({len(saved)} file(s), {pages}p x{copies}, "
        f"Rs.{amount}, {pay_method}) - waiting for operator PIN")
    return jsonify({"ok": True, "order_id": oid, "amount": amount,
                    "status": "received"})


# -- operator API (no session login: the PIN gates every sensitive action) ---
@app.get("/api/operator/queue")
def api_queue():
    poll_sync_meta(force=False)
    orders = sorted(STORE.all(),
                    key=lambda o: str(o.get("created_at") or ""), reverse=True)
    failed_files = sorted(p.name for p in FAILED_DIR.glob("*")) if FAILED_DIR.is_dir() else []
    return jsonify({
        "ok": True,
        "orders": orders,
        "failed_print_files": failed_files,
        "repo": GH.health(),
        "printer": PRINTER.info(),
        "history_totals": HIST.totals(),
        "pin_is_default": AUTH.is_default,
    })


@app.post("/api/operator/release")
def api_release():
    """THE gate (last step): the operator enters the PIN - nothing here
    checks or asks about the payment. Only a correct PIN uploads the file(s)
    to the repo and starts printing."""
    body = request.get_json(silent=True) or {}
    guard = pin_from(body)
    if guard:
        return guard[0], guard[1]
    oid = str(body.get("order_id") or "")
    o = STORE.get(oid)
    if o is None:
        return jsonify({"ok": False, "error": "unknown order"}), 404
    if o.get("status") not in ("received", "incomplete"):
        return jsonify({"ok": False,
                        "error": f"cannot release from status '{o.get('status')}'"}), 400

    files = list(o.get("files") or [])
    upload_errs = []
    uploaded = 0
    for i, f in enumerate(files):
        if f.get("repo_path"):
            continue                      # already in the repo (offline upload)
        src = f.get("incoming_path")
        if not src or not Path(src).exists():
            upload_errs.append(f"{f['name']}: local file missing")
            continue
        repo_path = f"{GH.files_folder}/{oid}__{i:02d}__{f['name']}"
        try:
            GH.upload_file(repo_path, Path(src).read_bytes(),
                           f"xerox order {oid}: file {i + 1} (operator released)")
            f["repo_path"] = repo_path
            uploaded += 1
        except Exception as exc:
            upload_errs.append(f"{f['name']}: {exc}")

    meta_path = o.get("repo_meta_path") or f"{GH.input_folder}/{oid}.json"
    try:
        GH.upload_file(meta_path,
                       json.dumps(repo_meta_dict({**o, "files": files}),
                                  indent=2, ensure_ascii=False).encode("utf-8"),
                       f"xerox order {oid}: metadata (operator released)")
        o["repo_meta_path"] = meta_path
    except Exception as exc:
        upload_errs.append(f"metadata: {exc}")

    note = (f"operator PIN accepted - released; {uploaded} file(s) uploaded "
            f"to repo, printing approved")
    if upload_errs:
        note += f" - repo upload problems: {upload_errs}"
    STORE.update(oid, released=True, status="approved", files=files,
                 repo_meta_path=o.get("repo_meta_path"),
                 notes=append_note(o, note))
    log(f"order {oid} RELEASED by operator PIN - {uploaded} file(s) uploaded to repo")
    return jsonify({"ok": True, "status": "approved", "uploaded": uploaded,
                    "upload_errors": upload_errs})


@app.post("/api/operator/pin")
def api_pin_change():
    """Change the operator PIN (current PIN required). Stored in
    data/operator_pin.json - config.json is only the bootstrap default."""
    body = request.get_json(silent=True) or {}
    ok, msg, code = AUTH.set_pin(body.get("current_pin"), body.get("new_pin"))
    if not ok:
        return jsonify({"ok": False, "error": msg}), code
    return jsonify({"ok": True, "message": msg})


@app.post("/api/operator/action")
def api_action():
    body = request.get_json(silent=True) or {}
    oid = str(body.get("order_id") or "")
    action = str(body.get("action") or "")
    o = STORE.get(oid)
    if o is None:
        return jsonify({"ok": False, "error": "unknown order"}), 404

    status = o.get("status")

    if action == "reject":
        if status not in ("received", "incomplete", "failed"):
            return jsonify({"ok": False, "error": f"cannot reject from '{status}'"}), 400
        errs = []
        # repo copies (offline direct uploads) - never released, so remove them
        for f in (o.get("files") or []):
            if f.get("repo_path"):
                try:
                    GH.delete_file(f["repo_path"], f"xerox order {oid}: rejected")
                except Exception as exc:
                    errs.append(str(exc))
        if o.get("repo_meta_path"):
            try:
                GH.delete_file(o["repo_meta_path"], f"xerox order {oid}: rejected")
            except Exception as exc:
                errs.append(str(exc))
        for f in (o.get("files") or []):
            p = f.get("incoming_path")
            if p:
                Path(p).unlink(missing_ok=True)
        STORE.update(oid, status="rejected", notes=append_note(
            o, "rejected by operator" + (f" (cleanup: {errs})" if errs else "")))
        return jsonify({"ok": True, "status": "rejected"})

    if action == "retry":
        if status != "failed":
            return jsonify({"ok": False, "error": f"cannot retry from '{status}'"}), 400
        STORE.update(oid, status="approved",
                     notes=append_note(o, "retried by operator "
                                          "(already-printed files are skipped)"))
        return jsonify({"ok": True, "status": "approved"})

    return jsonify({"ok": False, "error": f"unknown action {action!r}"}), 400


@app.get("/api/operator/history")
def api_history():
    return jsonify({"ok": True, "date": f"{datetime.now():%Y-%m-%d}",
                    "entries": HIST.today(), "totals": HIST.totals(),
                    "purge": CFG.get("purge", {})})


@app.post("/api/operator/purge")
def api_purge():
    body = request.get_json(silent=True) or {}
    guard = pin_from(body)
    if guard:
        return guard[0], guard[1]
    archive = bool((CFG.get("purge") or {}).get("archive_before_purge", True))
    archived = HIST.purge(archive)
    marker = DATA_DIR / "last_purge.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{datetime.now():%Y-%m-%d}", encoding="utf-8")
    log(f"manual EOD purge done (archived={archived})")
    return jsonify({"ok": True, "archived": archived})


@app.get("/api/operator/file/<oid>")
def api_order_file(oid):
    """Serve the customer's document (in repo, incoming, failed or downloaded)."""
    o = STORE.get(oid)
    if o is None:
        abort(404)
    files = o.get("files") or []
    if files:
        f = files[0]
        candidates = []
        if o.get("failed_file") and Path(o["failed_file"]).exists():
            candidates.append(Path(o["failed_file"]))
        prefix = f"{oid}__"
        candidates += sorted(DOWNLOADS.glob(f"{prefix}*{f['name']}"))
        if f.get("incoming_path"):
            candidates.append(Path(f["incoming_path"]))
        for c in candidates:
            if c.exists():
                return send_file(c, download_name=f["name"])
        if f.get("repo_path"):
            try:
                data = GH.download_file(f["repo_path"])
                name = f["name"]
            except Exception:
                abort(404)
        else:
            abort(404)
    else:
        abort(404)
    mt = {".pdf": "application/pdf", ".png": "image/png",
          ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(
              Path(name).suffix.lower(), "application/octet-stream")
    return send_file(io.BytesIO(data), mimetype=mt, download_name=name)


@app.get("/api/operator/printer")
def api_printer():
    return jsonify({"ok": True, **PRINTER.info()})


@app.post("/api/operator/printer/test")
def api_printer_test():
    pdf = build_test_pdf()
    tmp = DATA_DIR / "test_page.pdf"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(pdf)
    ok, msg = PRINTER.print_file(tmp, copies=1)
    return jsonify({"ok": ok, "message": msg})


# ---------------------------------------------------------------------------
# Poller - prints PIN-verified orders, cleans the repo
# ---------------------------------------------------------------------------
def poll_sync_meta(force=True):
    """Pull order metadata from the repo into local state (cheap, throttled)."""
    global _LAST_REPO_SYNC
    with _LAST_SYNC_LOCK:
        if not force and time.time() - _LAST_REPO_SYNC < 10:
            return
        _LAST_REPO_SYNC = time.time()
    try:
        for m in GH.list_dir(GH.input_folder):
            if not m["name"].lower().endswith(".json"):
                continue
            try:
                meta = json.loads(GH.download_file(m["path"]).decode("utf-8"))
            except Exception as exc:
                log(f"cannot read metadata {m['path']}: {exc}")
                continue
            oid = str(meta.get("order_id") or "")
            if not oid:
                continue
            o = STORE.get(oid)
            if o is None:
                STORE.upsert(order_from_meta(meta, m["path"], "repo"))
                log(f"discovered order {oid} in repo (offline upload, unreleased)")
            elif o.get("status") in ("received", "incomplete"):
                # refresh repo paths for files uploaded by the browser meanwhile
                # (never touch approved/printing orders - it would reset the
                # per-file 'printed' flags and cause double printing)
                fl = parse_files_meta(meta, oid)
                if fl:
                    STORE.update(oid, repo_meta_path=m["path"], files=fl)
        # orphan documents (file present, metadata missing/failed to upload)
        known = {f.get("repo_path") for o in STORE.all()
                 for f in (o.get("files") or []) if f.get("repo_path")}
        known |= {o.get("repo_meta_path") for o in STORE.all()}
        for f in GH.list_dir(GH.files_folder):
            if f["path"] in known:
                continue
            oid = "INC-" + hashlib.sha1(f["path"].encode()).hexdigest()[:10]
            if STORE.get(oid) is None:
                STORE.upsert({
                    "order_id": oid,
                    "created_at": now_s(),
                    "customer_name": "", "phone": "",
                    "doc_type": "", "doc_type_label": "Unknown (metadata missing)",
                    "pages": 0, "copies": 1, "amount": 0.0,
                    "pay_method": "", "utr": "",
                    "files": [{"name": safe_filename(f["name"]),
                               "incoming_path": None,
                               "repo_path": f["path"], "printed": False}],
                    "repo_meta_path": None,
                    "status": "incomplete",
                    "released": False,
                    "printed_at": None, "failed_file": None,
                    "print_attempts": 0,
                    "notes": [f"{now_s()} orphan file in repo - metadata "
                              f"{f['name']} never arrived"],
                    "source": "repo-orphan",
                })
                log(f"registered orphan file {f['path']} as {oid}")
    except GitHubError as exc:
        log(f"repo sync failed: {exc}")
    except Exception as exc:
        log(f"repo sync error: {exc}")


def _order_local_copy(order, idx, f):
    """Collect every plausible local copy of file #idx into DOWNLOADS.
    Returns the local Path or None."""
    oid = order["order_id"]
    local = DOWNLOADS / f"{oid}__{idx:02d}__{f['name']}"
    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    if local.exists():
        return local
    for cand in (f.get("incoming_path"),
                 str(FAILED_DIR / f"{oid}__{idx:02d}__{f['name']}"),
                 str(FAILED_DIR / f"{oid}__{f['name']}")):
        if cand and Path(cand).exists():
            shutil.copy2(cand, local)
            return local
    return None


def process_print(order):
    """Print a PIN-released (approved) order, file by file, then clean up."""
    oid = order["order_id"]
    files = list(order.get("files") or [])
    if not files:
        STORE.update(oid, status="failed",
                     notes=append_note(order, "no files attached to order"))
        return
    attempts = coerce_int(order.get("print_attempts"), 0) + 1
    STORE.update(oid, status="printing", print_attempts=attempts)

    for idx, f in enumerate(files):
        if f.get("printed"):
            continue
        local = _order_local_copy(order, idx, f)
        if local is None and f.get("repo_path"):
            try:
                local = DOWNLOADS / f"{oid}__{idx:02d}__{f['name']}"
                local.write_bytes(GH.download_file(f["repo_path"]))
            except Exception as exc:
                if attempts >= 5:
                    STORE.update(oid, status="failed",
                                 notes=append_note(order,
                                                   f"download failed {attempts}x "
                                                   f"({f['name']}): {exc}"))
                else:
                    STORE.update(oid, status="approved",
                                 notes=append_note(order,
                                                   f"download retry ({exc})"))
                return
        if local is None:
            STORE.update(oid, status="failed" if attempts >= 5 else "approved",
                         notes=append_note(order, f"file {f['name']} not found "
                                                  f"in repo, incoming or failed_print"))
            return

        ok, msg = PRINTER.print_file(local, copies=order.get("copies") or 1)
        if ok:
            f["printed"] = True
            note = f"file {idx + 1}/{len(files)} '{f['name']}' printed OK ({msg})"
            local.unlink(missing_ok=True)
            # a successful print also clears any stale failed_print copy
            for stale in (FAILED_DIR / f"{oid}__{idx:02d}__{f['name']}",
                          FAILED_DIR / f"{oid}__{f['name']}"):
                stale.unlink(missing_ok=True)
            if f.get("repo_path"):
                try:
                    GH.delete_file(f["repo_path"], f"xerox order {oid}: printed")
                except Exception as exc:
                    note += f" - repo delete pending: {exc}"
                    f["repo_delete_pending"] = True
            STORE.update(oid, files=files, notes=append_note(order, note))
            log(f"order {oid}: {note}")
        else:
            FAILED_DIR.mkdir(parents=True, exist_ok=True)
            dest = FAILED_DIR / local.name
            shutil.move(str(local), str(dest))
            if f.get("repo_path"):
                try:
                    GH.delete_file(f["repo_path"],
                                   f"xerox order {oid}: print failed")
                except Exception:
                    pass
            STORE.update(oid, status="failed", failed_file=str(dest),
                         notes=append_note(order, f"print FAILED at file "
                                                  f"{idx + 1}/{len(files)} "
                                                  f"({f['name']}): {msg}"))
            log(f"order {oid} FAILED at file {idx + 1}: {msg} (saved to failed_print/)")
            return

    # all files printed - final cleanup + history
    cleanup_errs = []
    for f in files:
        p = f.get("incoming_path")
        if p:
            Path(p).unlink(missing_ok=True)
        if f.get("repo_path"):
            try:
                GH.delete_file(f["repo_path"], f"xerox order {oid}: printed")
            except Exception as exc:
                cleanup_errs.append(str(exc))
    if order.get("repo_meta_path"):
        try:
            GH.delete_file(order["repo_meta_path"], f"xerox order {oid}: printed")
        except Exception as exc:
            cleanup_errs.append(str(exc))
    entry = {
        "order_id": oid,
        "printed_at": now_s(),
        "customer_name": order.get("customer_name", ""),
        "phone": order.get("phone", ""),
        "doc_type_label": order.get("doc_type_label", ""),
        "pay_method": order.get("pay_method", ""),
        "pages": order.get("pages", 0),
        "copies": order.get("copies", 1),
        "amount": order.get("amount", 0.0),
        "utr": order.get("utr", ""),
    }
    HIST.add(entry)
    note = f"ALL {len(files)} file(s) printed ({entry['pages']}p x{entry['copies']} " \
           f"Rs.{entry['amount']})"
    if cleanup_errs:
        note += f" - repo cleanup pending: {cleanup_errs}"
    STORE.update(oid, status="completed", printed_at=entry["printed_at"],
                 files=files, notes=append_note(order, note))
    log(f"order {oid} COMPLETED ({entry['pages']}p x{entry['copies']} "
        f"Rs.{entry['amount']})")


def cleanup_repo_leftovers():
    """Completed/rejected/failed orders may still have repo files (e.g. a
    delete failed earlier) - keep trying to remove them."""
    for o in STORE.all():
        if o.get("status") not in ("completed", "rejected", "failed"):
            continue
        paths = [f.get("repo_path") for f in (o.get("files") or [])
                 if f.get("repo_path")]
        paths.append(o.get("repo_meta_path"))
        for pth in paths:
            if not pth:
                continue
            try:
                if GH.get_file_meta(pth) is not None:
                    GH.delete_file(pth, f"xerox order {o['order_id']}: cleanup")
            except Exception:
                pass


def poll_once():
    poll_sync_meta(force=True)
    for o in STORE.all():
        if o.get("status") == "approved":
            process_print(o)
    cleanup_repo_leftovers()


def poller_loop():
    seconds = max(5, coerce_int(CFG.get("poll_seconds"), 20))
    while True:
        try:
            poll_once()
        except Exception as exc:
            log(f"poller error: {exc}")
        time.sleep(seconds)


def purge_loop():
    p = CFG.get("purge") or {}
    if not p.get("enabled", True):
        return
    archive = bool(p.get("archive_before_purge", True))
    hh = coerce_int(p.get("hour"), 0)
    mm = coerce_int(p.get("minute"), 5)
    marker = DATA_DIR / "last_purge.txt"
    while True:
        now = datetime.now()
        if (now.hour, now.minute) >= (hh, mm):
            today = f"{now:%Y-%m-%d}"
            last = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
            if last != today:
                archived = HIST.purge(archive)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(today, encoding="utf-8")
                log(f"end-of-day purge done (archived={archived})")
        time.sleep(30)


def clear_stale_orders(max_age_hours=48):
    """Auto-reject orders never released with the PIN within 48h; their
    locally stored files are deleted."""
    cutoff = time.time() - max_age_hours * 3600
    for o in STORE.all():
        if o.get("status") != "received":
            continue
        ts = None
        try:
            ts = datetime.fromisoformat(
                str(o.get("created_at")).replace("Z", "+00:00")).timestamp()
        except Exception:
            ts = None
        if ts is None or ts > cutoff:
            continue
        for f in (o.get("files") or []):
            p = f.get("incoming_path")
            if p:
                Path(p).unlink(missing_ok=True)
        STORE.update(o["order_id"], status="rejected",
                     notes=append_note(o, "auto-rejected: never released with "
                                          "the PIN within 48h - files deleted"))
        log(f"order {o['order_id']} auto-rejected (not released in {max_age_hours}h)")


def clear_stale_downloads(max_age_hours=24):
    for d in (DOWNLOADS, SPOOL_DIR):
        if not d.is_dir():
            continue
        cutoff = time.time() - max_age_hours * 3600
        for p in d.iterdir():
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    STORE.reset_printing()
    clear_stale_orders()
    clear_stale_downloads()
    port = coerce_int(CFG.get("port"), 5000)
    ip = lan_ip()
    log("=" * 64)
    log("Xerox automation backend")
    log(f"  config    : {CFG['_config_file']}")
    log(f"  github    : {GH.health().get('message') or GH.health().get('repo')}"
        f"  (mock={GH.mock})")
    log(f"  printer   : {PRINTER.backend_name()}  name={PRINTER.info()['printer_name']}")
    log(f"  local     : http://127.0.0.1:{port}/")
    log(f"  shop LAN  : http://{ip}:{port}/          <- best QR target")
    log(f"  operator  : http://{ip}:{port}/operator")
    log(f"  flow      : order -> data/incoming/ -> operator PIN (last step)")
    log(f"              -> upload to {GH.input_folder}/ -> print -> delete")
    log(f"  input dir : {GH.input_folder}/ in repo {GH.repo or '(unset)'}")
    log("=" * 64)
    threading.Thread(target=poller_loop, daemon=True).start()
    threading.Thread(target=purge_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False,
            threaded=True)


if __name__ == "__main__":
    main()
