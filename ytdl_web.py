"""yt-dlp downloader with a local web UI, aria2c accelerated downloads and auto-installed tools.

Stdlib-only server: run it, and it opens http://127.0.0.1:<port> in your browser.
"""
import hashlib
import importlib
import importlib.util
import json
import logging
import logging.handlers
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

APP_HOME = Path.home() / ".ytdl_menu"
TOOLS = APP_HOME / "tools"
VENDOR_DIR = APP_HOME / "vendor"
DEFAULT_DIR = Path.home() / "Downloads" / "yt-dlp"
EXE = ".exe" if os.name == "nt" else ""
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
ARIA2_WIN_URL = (
    "https://github.com/aria2/aria2/releases/download/release-1.37.0/"
    "aria2-1.37.0-win-64bit-build1.zip"
)
# Optional pin. Get it with:  (Get-FileHash .\aria2-1.37.0-win-64bit-build1.zip).Hash
# If empty, the digest GitHub publishes for the release asset is used instead.
ARIA2_WIN_SHA256 = ""

# Frontend libraries are downloaded once into VENDOR_DIR and served locally, so the page
# never loads third-party scripts (which could read the session token).
VENDOR = {
    "tailwind.js": "https://cdn.tailwindcss.com/3.4.17",
    "lucide.js": "https://unpkg.com/lucide@0.460.0/dist/umd/lucide.min.js",
}
# Optional pins: {"tailwind.js": "<sha256 hex>", ...}. Verified on download and on every start.
VENDOR_SHA256: dict[str, str] = {}

MAX_BODY = 1_000_000      # max HTTP request body (bytes)
MAX_TEXT = 200_000        # max pasted text for "add"
MAX_QUEUE = 500           # max items in the queue
TOKEN = secrets.token_urlsafe(24)

DEFAULT_CFG = {"dir": str(DEFAULT_DIR), "container": "mkv", "aria": True, "conn": 16}
CONFIG_FILE = APP_HOME / "config.json"
LOG_FILE = APP_HOME / "logs" / "batchy.log"
log = logging.getLogger("batchy")


def setup_logging() -> None:
    """File log (DEBUG, rotated) plus a quiet console (warnings and errors only)."""
    if log.handlers:
        return
    log.setLevel(logging.DEBUG)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(fh)
    except OSError:
        pass
    ch = logging.StreamHandler()
    ch.setLevel(logging.WARNING)
    ch.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    log.addHandler(ch)


def clean_cfg(data: dict) -> dict:
    """Keep only valid settings from untrusted input (UI requests or the config file)."""
    out: dict = {}
    d = data.get("dir")
    if isinstance(d, str) and 0 < len(d.strip()) <= 1024:
        out["dir"] = d.strip()
    if data.get("container") in ("mkv", "mp4"):
        out["container"] = data["container"]
    if isinstance(data.get("aria"), bool):
        out["aria"] = data["aria"]
    c = data.get("conn")
    if isinstance(c, int) and not isinstance(c, bool):
        out["conn"] = max(1, min(16, c))
    return out


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return clean_cfg(data)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log.warning("Ignoring unreadable config %s: %s", CONFIG_FILE, e)
    return {}


def save_config(cfg: dict) -> None:
    """Atomic write: an interrupted save can't leave a half-written config."""
    try:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)
    except OSError as e:
        log.warning("Could not save settings: %s", e)


# ---- error classification --------------------------------------------------- #
# (category, substrings to look for in the lower-cased message, friendly text)
_ERROR_RULES: list[tuple[str, tuple[str, ...], str]] = [
    ("unsupported", ("unsupported url",), "This link or website isn't supported."),
    ("age", ("age-restricted", "age restricted", "confirm your age"),
     "Age-restricted: a signed-in account is required."),
    ("bot", ("sign in to confirm",), "The site wants proof you're not a bot. Try again later or update yt-dlp."),
    ("private", ("private video", "login required", "log in", "sign in", "members-only", "members only",
                 "registered users", "requires authentication"),
     "This video needs a login (private or members-only)."),
    ("geo", ("not available in your country", "geo restrict", "geo-restrict", "in your country"),
     "This video isn't available in your region."),
    ("unavailable", ("video unavailable", "video is not available", "has been removed", "no longer available",
                     "copyright", "does not exist", "http error 404"),
     "The video is unavailable or was removed."),
    ("js", ("javascript runtime", "js runtime", "n challenge", "nsig", "jsinterp"),
     "A JavaScript runtime (Deno or Node.js) is needed and wasn't found or didn't work."),
    ("ffmpeg", ("ffmpeg",), "FFmpeg is missing or failed while merging/converting."),
    ("disk", ("no space left", "errno 28", "permission denied", "errno 13", "access is denied"),
     "Can't write to the download folder (disk full or no permission)."),
    ("http", ("http error",), ""),
    ("aria2", ("aria2c", "aria2"), "The aria2c downloader failed."),
    ("network", ("timed out", "timeout", "connection", "getaddrinfo", "network is unreachable",
                 "temporary failure", "name resolution", "ssl:", "sslerror", "unable to download"),
     "Network problem. Check your connection and retry."),
]
# Errors about the video/site itself: retrying with another downloader won't help.
DEFINITIVE_ERRORS = {"unsupported", "age", "bot", "private", "geo", "unavailable", "js", "ffmpeg", "disk"}


def classify_error(raw: str) -> tuple[str, str]:
    t = raw.lower()
    for cat, needles, msg in _ERROR_RULES:
        if any(n in t for n in needles):
            if cat == "http":
                m = re.search(r"http error (\d{3})", t)
                code = m.group(1) if m else "?"
                if code == "429":
                    return cat, "Too many requests (HTTP 429). Wait a while and retry."
                if code == "403":
                    return cat, "Access denied (HTTP 403). Try updating yt-dlp or retry later."
                return cat, f"The site returned an error (HTTP {code})."
            return cat, msg
    first = (raw.splitlines() or ["Failed"])[0].strip()
    return "unknown", (first or "Failed")[:200]


class YtdlLogger:
    """Routes yt-dlp's own messages to the log file instead of the console."""

    def _w(self, level: str, m) -> None:
        log.debug("yt-dlp %s: %s", level, ANSI_RE.sub("", str(m)))

    def debug(self, m): self._w("debug", m)
    def info(self, m): self._w("info", m)
    def warning(self, m): self._w("warning", m)
    def error(self, m): self._w("error", m)


# --------------------------------------------------------------------------- #
# Tool installers
# --------------------------------------------------------------------------- #
def run_quiet(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, creationflags=NOWIN, **kw)


def pip_install(*packages: str) -> bool:
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "-q", *packages]
    if run_quiet(cmd).returncode == 0:
        return True
    return run_quiet(cmd + ["--user", "--break-system-packages"]).returncode == 0


def ensure_psutil() -> None:
    """Best-effort: used only so Stop/Quit can kill aria2c/ffmpeg child processes."""
    if importlib.util.find_spec("psutil") is None:
        pip_install("psutil")
        importlib.invalidate_caches()


def kill_child_processes() -> None:
    try:
        import psutil

        kids = psutil.Process().children(recursive=True)
        for p in kids:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(kids, timeout=3)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
    except Exception:  # noqa: BLE001
        pass


def ensure_ytdlp(say) -> bool:
    missing = [m for m in ("yt_dlp", "curl_cffi") if importlib.util.find_spec(m) is None]
    if not missing:
        return True
    say("Installing yt-dlp...")
    ok = pip_install("yt-dlp[default,curl-cffi]") or pip_install("yt-dlp[default]")
    importlib.invalidate_caches()
    return ok


def download_file(url: str, dest: Path, say, label: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while chunk := resp.read(256 * 1024):
            f.write(chunk)
            done += len(chunk)
            if total:
                say(f"{label} {done * 100 // total}%")


# ---- integrity helpers ------------------------------------------------------ #
def file_digest(path: Path, algo: str = "sha256") -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def fetch_text(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(2_000_000).decode("utf-8", "replace")


def parse_digest(text: str, algo: str) -> str:
    n = hashlib.new(algo).digest_size * 2
    m = re.search(rf"\b[0-9a-fA-F]{{{n}}}\b", text)
    if not m:
        raise ValueError(f"no {algo} digest found")
    return m.group(0).lower()


def github_asset_digest(repo: str, tag: str, asset: str) -> tuple[str, str]:
    """SHA-256 that GitHub itself publishes for a release asset (via the releases API)."""
    data = json.loads(fetch_text(f"https://api.github.com/repos/{repo}/releases/tags/{tag}"))
    for a in data.get("assets", []):
        d = a.get("digest") or ""
        if a.get("name") == asset and d.startswith("sha256:"):
            return "sha256", d[7:].lower()
    raise RuntimeError(f"GitHub publishes no digest for {asset}")


def download_verified(url: str, dest: Path, say, label: str, algo: str, expected: str) -> None:
    """Download to a .part file, verify, then move into place. Never leaves an unverified file."""
    part = dest.with_name(dest.name + ".part")
    try:
        download_file(url, part, say, label)
        say("Verifying download...")
        if file_digest(part, algo) != expected.lower():
            raise RuntimeError(f"{algo} mismatch for {url}")
        part.replace(dest)
    finally:
        part.unlink(missing_ok=True)


def ensure_vendor(say=lambda m: None) -> bool:
    """Make sure the frontend libraries exist locally. Returns False if any is missing."""
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    ok = True
    for name, url in VENDOR.items():
        dest = VENDOR_DIR / name
        pin = VENDOR_SHA256.get(name, "").lower()
        if dest.is_file() and dest.stat().st_size > 1024:
            if not pin or file_digest(dest) == pin:
                continue
            dest.unlink(missing_ok=True)  # local copy doesn't match the pin: re-download
        part = dest.with_name(name + ".part")
        try:
            download_file(url, part, say, f"Downloading {name}")
            if part.stat().st_size < 1024:
                raise RuntimeError("download too small")
            if pin and file_digest(part) != pin:
                raise RuntimeError("sha256 does not match the pinned value")
            part.replace(dest)
        except Exception as e:  # noqa: BLE001
            part.unlink(missing_ok=True)
            log.warning("Could not fetch UI asset %s: %s", name, e)
            ok = False
    return ok


# ---- archives --------------------------------------------------------------- #
def _safe_members(t: tarfile.TarFile, target: Path):
    """Yield only regular files/dirs whose resolved path stays inside target."""
    base = target.resolve()
    for m in t.getmembers():
        dest = (base / m.name).resolve()
        if dest != base and base not in dest.parents:
            raise RuntimeError(f"Unsafe path in archive: {m.name}")
        if m.isfile() or m.isdir():  # skip symlinks, hardlinks, devices
            yield m


def extract(archive: Path, target: Path) -> None:
    try:
        if archive.suffix == ".zip":
            with zipfile.ZipFile(archive) as z:  # zipfile already sanitises paths
                z.extractall(target)
        else:
            with tarfile.open(archive) as t:
                members = list(_safe_members(t, target))
                try:
                    t.extractall(target, members=members, filter="data")
                except TypeError:  # older Python: members were already validated above
                    t.extractall(target, members=members)
    finally:
        archive.unlink(missing_ok=True)


def find_tool_dir(root: Path, name: str) -> Path | None:
    if root.exists():
        for p in root.rglob(name + EXE):
            if p.is_file():
                if os.name != "nt":
                    p.chmod(p.stat().st_mode | 0o111)
                return p.parent
    return None


def tool_works(directory: Path, name: str) -> bool:
    try:
        flag = "-version" if name == "ffmpeg" else "--version"
        return run_quiet([str(directory / (name + EXE)), flag], timeout=20).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def ensure_ffmpeg(say) -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return str(Path(found).parent)
    root = TOOLS / "ffmpeg"
    local = find_tool_dir(root, "ffmpeg")
    if local and tool_works(local, "ffmpeg"):
        return str(local)

    system, machine = platform.system(), platform.machine().lower()
    root.mkdir(parents=True, exist_ok=True)
    # Each source: (url, function returning (algo, expected_hex)). A source whose checksum
    # can't be obtained or doesn't match is skipped, never installed unverified.
    if system == "Windows":
        gyan = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
        btbn = "ffmpeg-master-latest-win64-gpl.zip"
        sources = [
            (gyan, lambda: ("sha256", parse_digest(fetch_text(gyan + ".sha256"), "sha256"))),
            (f"https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/{btbn}",
             lambda: github_asset_digest("BtbN/FFmpeg-Builds", "latest", btbn)),
        ]
        archive = root / "ffmpeg.zip"
    elif system == "Linux":
        arch = "arm64" if machine in ("aarch64", "arm64") else "amd64"
        jvs = f"https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-{arch}-static.tar.xz"
        sources = [(jvs, lambda: ("md5", parse_digest(fetch_text(jvs + ".md5"), "md5")))]
        archive = root / "ffmpeg.tar.xz"
    elif system == "Darwin" and shutil.which("brew"):
        say("Running: brew install ffmpeg ...")
        run_quiet(["brew", "install", "ffmpeg"])
        found = shutil.which("ffmpeg")
        return str(Path(found).parent) if found else None
    else:
        return None

    for url, get_digest in sources:
        try:
            algo, expected = get_digest()
            download_verified(url, archive, say, "Downloading ffmpeg", algo, expected)
            break
        except Exception as e:  # noqa: BLE001
            archive.unlink(missing_ok=True)
            log.warning("ffmpeg source skipped (%s): %s", url, e)
            continue
    else:
        return None
    say("Extracting ffmpeg...")
    try:
        extract(archive, root)
    except Exception as e:  # noqa: BLE001
        log.warning("ffmpeg extraction failed: %s", e)
        return None
    directory = find_tool_dir(root, "ffmpeg")
    return str(directory) if directory and tool_works(directory, "ffmpeg") else None


def aria2_digest() -> tuple[str, str]:
    if ARIA2_WIN_SHA256:
        return "sha256", ARIA2_WIN_SHA256
    return github_asset_digest("aria2/aria2", "release-1.37.0", "aria2-1.37.0-win-64bit-build1.zip")


def ensure_aria2(say) -> str | None:
    found = shutil.which("aria2c")
    if found:
        return str(Path(found).parent)
    root = TOOLS / "aria2"
    local = find_tool_dir(root, "aria2c")
    if local and tool_works(local, "aria2c"):
        return str(local)
    if platform.system() != "Windows":
        return None  # Linux: apt install aria2 / macOS: brew install aria2
    root.mkdir(parents=True, exist_ok=True)
    archive = root / "aria2.zip"
    try:
        algo, expected = aria2_digest()
        download_verified(ARIA2_WIN_URL, archive, say, "Downloading aria2c", algo, expected)
        say("Extracting aria2c...")
        extract(archive, root)
    except Exception as e:  # noqa: BLE001
        archive.unlink(missing_ok=True)
        log.warning("aria2c not installed: %s", e)
        return None
    directory = find_tool_dir(root, "aria2c")
    return str(directory) if directory and tool_works(directory, "aria2c") else None


def fmt_bytes(n: float | None) -> str:
    if not n:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "?"


def extract_urls(text: str) -> list[str]:
    out = []
    for m in URL_RE.findall(text or ""):
        u = m.rstrip(".,;)")
        out.append("https://" + u if u.lower().startswith("www.") else u)
    return out


# --------------------------------------------------------------------------- #
# Core state + download worker
# --------------------------------------------------------------------------- #
class Core:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.items: list[dict] = []
        self.next_id = 1
        self.cfg = {**DEFAULT_CFG, **load_config()}
        self.ready = False
        self.setup_msg = "Setting up..."
        self.fatal: str | None = None
        self.tools = {"ytdlp": None, "ffmpeg": False, "aria2": False, "js": None}
        self.ffmpeg_dir: str | None = None
        self.aria2_dir: str | None = None
        self.cancel = threading.Event()
        self.running = False
        self.done = 0
        self.total = 0
        self.message = ""
        self.shutdown_cb = None
        self.worker: threading.Thread | None = None

    # ---- setup ---------------------------------------------------------- #
    def say(self, text: str) -> None:
        with self.lock:
            self.setup_msg = text

    def setup(self) -> None:
        try:
            if not ensure_ytdlp(self.say):
                log.error("Could not install yt-dlp")
                with self.lock:
                    self.fatal = "Could not install yt-dlp. Check your internet connection."
                return
            ensure_psutil()
            self.ffmpeg_dir = ensure_ffmpeg(self.say)
            self.aria2_dir = ensure_aria2(self.say)
            for d in (self.ffmpeg_dir, self.aria2_dir):
                if d:
                    os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            import yt_dlp.version

            runtime = next((r for r in ("deno", "node", "bun", "qjs") if shutil.which(r)), None)
            with self.lock:
                self.tools = {
                    "ytdlp": yt_dlp.version.__version__,
                    "ffmpeg": bool(self.ffmpeg_dir),
                    "aria2": bool(self.aria2_dir),
                    "js": runtime,
                }
                if not self.aria2_dir:
                    self.cfg["aria"] = False
                self.ready = True
                self.setup_msg = "Ready"
                log.info("Setup complete: %s", self.tools)
        except Exception as e:  # noqa: BLE001
            log.exception("Setup failed")
            with self.lock:
                self.fatal = f"Setup failed: {e}"

    # ---- state ---------------------------------------------------------- #
    def snapshot(self) -> dict:
        with self.lock:
            return {
                "ready": self.ready,
                "setup_msg": self.setup_msg,
                "fatal": self.fatal,
                "tools": dict(self.tools),
                "cfg": dict(self.cfg),
                "running": self.running,
                "done": self.done,
                "total": self.total,
                "message": self.message,
                "items": [dict(i) for i in self.items],
            }

    def _set(self, item: dict, **fields) -> None:
        with self.lock:
            item.update(fields)

    # ---- actions -------------------------------------------------------- #
    def add(self, text: str) -> dict:
        urls = [u for u in extract_urls(text) if len(u) <= 2048]
        added, full = 0, False
        with self.lock:
            known = {i["url"] for i in self.items}
            for u in urls:
                if u in known:
                    continue
                if len(self.items) >= MAX_QUEUE:
                    full = True
                    break
                known.add(u)
                self.items.append({"id": self.next_id, "url": u, "title": "", "state": "queued",
                                   "text": "Queued", "pct": None, "detail": ""})
                self.next_id += 1
                added += 1
        return {"added": added, "found": len(urls), "full": full}

    def remove(self, ids: list[int]) -> dict:
        # Waiting items may be removed: the worker skips items that are no longer in the queue.
        with self.lock:
            self.items = [i for i in self.items if not (i["id"] in ids and i["state"] != "running")]
        return {}

    def clear_done(self) -> dict:
        with self.lock:
            self.items = [i for i in self.items if i["state"] != "done"]
        return {}

    def set_config(self, data: dict) -> dict:
        clean = clean_cfg(data)
        with self.lock:
            if "aria" in clean and self.ready:
                clean["aria"] = clean["aria"] and bool(self.aria2_dir)
            self.cfg.update(clean)
            snapshot = dict(self.cfg)
        save_config(snapshot)
        return {}

    def open_folder(self) -> dict:
        path = Path(self.cfg["dir"]).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(path)  # type: ignore[attr-defined]
        elif platform.system() == "Darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return {}

    def browse(self) -> dict:
        code = (
            "import tkinter as tk\nfrom tkinter import filedialog\n"
            "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True)\n"
            f"print(filedialog.askdirectory(initialdir={self.cfg['dir']!r}) or '')"
        )
        try:
            out = run_quiet([sys.executable, "-c", code], timeout=300).stdout.strip()
        except Exception:  # noqa: BLE001
            return {"error": "Folder picker unavailable - type the path instead."}
        if out:
            with self.lock:
                self.cfg["dir"] = os.path.normpath(out)
                snapshot = dict(self.cfg)
            save_config(snapshot)
        return {}

    def start(self) -> dict:
        with self.lock:
            if self.running:
                return {"error": "Already downloading."}
            if not self.ready:
                return {"error": "Still setting up..."}
            pending = [i for i in self.items if i["state"] in ("queued", "failed")]
            if not pending:
                return {"error": "Nothing to download - add some links first."}
            cfg = dict(self.cfg)
            cfg["aria"] = bool(cfg["aria"] and self.aria2_dir)
            for i in pending:
                i.update(state="waiting", text="Waiting", pct=None, detail="")
            self.running = True
            self.done, self.total, self.message = 0, len(pending), ""
            self.cancel.clear()
        t = threading.Thread(target=self._work, args=(pending, cfg), daemon=True)
        self.worker = t
        t.start()
        return {}

    def stop(self) -> dict:
        self.cancel.set()
        with self.lock:
            running = self.running
            if running:
                self.message = "Stopping..."
        if running:
            def killer() -> None:
                for _ in range(6):  # repeat in case a child process spawns mid-stop
                    kill_child_processes()
                    time.sleep(0.5)
                    if not self.running:
                        break

            threading.Thread(target=killer, daemon=True).start()
        return {}

    def _ydl_opts(self, item: dict, out_dir: Path, cfg: dict, use_aria: bool) -> dict:
        from yt_dlp.utils import DownloadCancelled

        def hook(d: dict) -> None:
            if self.cancel.is_set():
                raise DownloadCancelled()
            title = (d.get("info_dict") or {}).get("title")
            fields: dict = {}
            if title:
                fields["title"] = title
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                if total:
                    pct = (d.get("downloaded_bytes") or 0) * 100 / total
                    spd = d.get("speed")
                    fields.update(pct=round(pct, 1),
                                  text=f"{pct:.0f}%" + (f" · {fmt_bytes(spd)}/s" if spd else ""))
                else:
                    fields.update(pct=None, text="Downloading...")
            elif d.get("status") == "finished":
                fields.update(pct=100, text="Processing...")
            self._set(item, **fields)

        opts = {
            "outtmpl": str(out_dir / "%(title)s [%(id)s].%(ext)s"),
            "noplaylist": True,  # video+playlist links: only the video; pure playlist links still expand
            "retries": 10,
            "fragment_retries": 10,
            "concurrent_fragment_downloads": 4,
            "windowsfilenames": os.name == "nt",
            "logger": YtdlLogger(),
            "noprogress": True,
            "progress_hooks": [hook],
        }
        if self.ffmpeg_dir:
            opts["format"] = "bestvideo*+bestaudio/best"
            opts["merge_output_format"] = cfg["container"]
            opts["ffmpeg_location"] = self.ffmpeg_dir
        else:
            opts["format"] = "best"  # single pre-merged file, no ffmpeg needed
        if use_aria:
            n = cfg["conn"]
            opts["external_downloader"] = {"default": "aria2c"}
            opts["external_downloader_args"] = {
                "aria2c": [f"-x{n}", f"-s{n}", "-k1M", "--file-allocation=none",
                           "--summary-interval=0", "--console-log-level=error"]
            }
        return opts

    def _work(self, pending: list[dict], cfg: dict) -> None:
        aria_ok = bool(cfg["aria"])  # switched off for the rest of the batch if aria2c misbehaves
        aria_dropped = False
        try:
            import yt_dlp
            from yt_dlp.utils import DownloadCancelled

            out_dir = Path(cfg["dir"]).expanduser()
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                log.error("Cannot create %s: %s", out_dir, e)
                with self.lock:
                    for i in pending:
                        i.update(state="failed", text=f"Cannot create folder: {e}"[:200], detail=str(e))
                return

            for item in pending:
                if self.cancel.is_set():
                    break
                with self.lock:
                    if not any(i is item for i in self.items):  # removed while waiting
                        self.done += 1
                        continue
                self._set(item, state="running", text="Starting...", pct=None, detail="")
                log.info("Downloading %s", item["url"])
                outcome = "failed"
                attempts = [True, False] if aria_ok else [False]
                for use_aria in attempts:
                    opts = self._ydl_opts(item, out_dir, cfg, use_aria)
                    if not use_aria and len(attempts) == 2:
                        opts["continuedl"] = False  # don't resume a file aria2c left half-written
                    try:
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(item["url"], download=True)
                        self._set(item, state="done", text="Done", pct=100, detail="",
                                  title=(info or {}).get("title") or item["title"])
                        log.info("Finished %s", item["url"])
                        outcome = "done"
                        break
                    except DownloadCancelled:
                        outcome = "cancelled"
                        break
                    except Exception as e:  # noqa: BLE001
                        if self.cancel.is_set():  # Stop killed aria2c/ffmpeg: not a real failure
                            outcome = "cancelled"
                            break
                        raw = ANSI_RE.sub("", str(e)).replace("ERROR: ", "").strip()
                        category, friendly = classify_error(raw)
                        log.error("Download failed [%s, aria2c=%s] %s: %s", category, use_aria, item["url"], raw)
                        log.debug("Traceback", exc_info=True)
                        if use_aria and category not in DEFINITIVE_ERRORS:
                            aria_ok, aria_dropped = False, True
                            log.warning("aria2c failed; retrying %s with the standard downloader", item["url"])
                            self._set(item, text="aria2c failed - retrying...", pct=None)
                            continue
                        self._set(item, state="failed", text=friendly, detail=raw[:500], pct=None)
                        outcome = "failed"
                        break
                if outcome == "cancelled":
                    self._set(item, state="queued", text="Cancelled", pct=None)
                    break
                with self.lock:
                    self.done += 1
        except Exception as e:  # noqa: BLE001  (e.g. import failure)
            log.exception("Worker crashed")
            with self.lock:
                for i in pending:
                    if i["state"] in ("waiting", "running"):
                        i.update(state="failed", text=f"Worker error: {e}"[:200], detail=str(e)[:500], pct=None)
        finally:
            with self.lock:
                for i in pending:
                    if i["state"] in ("waiting", "running"):
                        i.update(state="queued", text="Queued", pct=None)
                failed = sum(1 for i in pending if i["state"] == "failed")
                self.message = ("Stopped." if self.cancel.is_set() else "Finished.") + (
                    f" {failed} failed - kept in the queue for retry." if failed else "") + (
                    " aria2c had errors, so the standard downloader was used." if aria_dropped else "")
                self.running = False
            log.info("Batch ended: %s", self.message)

CORE = Core()


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "ytdl-web"
    timeout = 30  # seconds a client may stall while sending a request

    def log_message(self, *args) -> None:  # silence request logging
        pass

    def _host_ok(self) -> bool:
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def _token_ok(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-Token") or "", TOKEN)

    def _send(self, code: int, body: bytes, ctype: str, nonce: str | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if nonce:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; "
                f"script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: dict, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        path = urlparse(self.path).path
        if path == "/":
            nonce = secrets.token_urlsafe(16)
            page = PAGE.replace("__TOKEN__", TOKEN).replace("__NONCE__", nonce)
            return self._send(200, page.encode(), "text/html; charset=utf-8", nonce=nonce)
        if path.startswith("/vendor/"):
            name = path[len("/vendor/"):]
            f = VENDOR_DIR / name
            if name in VENDOR and f.is_file():
                return self._send(200, f.read_bytes(), "application/javascript; charset=utf-8")
            return self._send(404, b"not found", "text/plain")
        if path == "/api/state":
            if not self._token_ok():
                return self._json({"error": "bad token"}, 403)
            return self._json(CORE.snapshot())
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_ok() or not self._token_ok():
            return self._json({"error": "forbidden"}, 403)
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host", ""):
            return self._json({"error": "forbidden"}, 403)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._json({"error": "unsupported content type"}, 415)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json({"error": "bad request"}, 400)
        if length < 0 or length > MAX_BODY:
            return self._json({"error": "request too large"}, 413)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError):  # includes JSONDecodeError / UnicodeDecodeError / timeouts
            return self._json({"error": "bad request"}, 400)
        if not isinstance(data, dict):
            return self._json({"error": "bad request"}, 400)

        action = urlparse(self.path).path.removeprefix("/api/")
        try:
            if action == "add":
                text = data.get("text", "")
                if not isinstance(text, str) or len(text) > MAX_TEXT:
                    return self._json({"error": "bad request"}, 400)
                res = CORE.add(text)
            elif action == "remove":
                ids = data.get("ids")
                if not (isinstance(ids, list) and len(ids) <= 1000 and all(type(i) is int for i in ids)):
                    return self._json({"error": "bad request"}, 400)
                res = CORE.remove(ids)
            elif action == "clear_done":
                res = CORE.clear_done()
            elif action == "config":
                res = CORE.set_config(data)
            elif action == "open_folder":
                res = CORE.open_folder()
            elif action == "browse":
                res = CORE.browse()
            elif action == "start":
                res = CORE.start()
            elif action == "stop":
                res = CORE.stop()
            elif action == "quit":
                CORE.cancel.set()
                self._json({})
                threading.Thread(target=CORE.shutdown_cb, daemon=True).start()
                return
            else:
                return self._json({"error": "unknown action"}, 404)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, 500)
        self._json(res)


PAGE = r"""<!doctype html>
<html lang="en" class="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Batchy</title>
<script src="/vendor/tailwind.js"></script>
<script nonce="__NONCE__">
  if (window.tailwind) tailwind.config = {
    theme: { extend: { fontFamily: {
      sans: ['Inter', 'ui-sans-serif', 'system-ui', 'Segoe UI', 'sans-serif'],
      mono: ['JetBrains Mono', 'ui-monospace', 'Consolas', 'monospace']
    } } }
  };
</script>
<script src="/vendor/lucide.js"></script>
<style>
  html { color-scheme: dark; -webkit-text-size-adjust: 100%; }
  body { overflow: hidden; }
  @keyframes slide { 0% { margin-left: -35%; } 100% { margin-left: 100%; } }
  .indet { width: 35% !important; animation: slide 1.1s ease-in-out infinite; }
  textarea { field-sizing: content; }
  ::selection { background: #6366f155; }
  .thin { scrollbar-width: thin; scrollbar-color: #3f3f46 transparent; }
  .thin::-webkit-scrollbar { width: 6px; }
  .thin::-webkit-scrollbar-thumb { background: #3f3f46; border-radius: 99px; }
</style>
</head>
<body class="bg-zinc-950 font-sans text-zinc-200 antialiased"
      style="background-image: radial-gradient(900px 420px at 50% -10%, #1b2140 0%, transparent 65%)">

<div class="grid h-[100dvh] w-screen place-items-center">
  <!-- app shell: full screen on phones, ~70% of the viewport on larger screens -->
  <div id="shell" class="relative flex h-full w-full flex-col overflow-hidden bg-zinc-900/40 sm:h-[70vh] sm:min-h-[420px] sm:w-[70vw] sm:min-w-[520px] sm:max-w-[1000px] sm:rounded-3xl sm:ring-1 sm:ring-zinc-800 sm:shadow-2xl sm:shadow-black/40">

    <div class="absolute inset-x-0 top-0 z-20 h-0.5">
      <div id="overall" class="h-full w-0 bg-indigo-400 transition-all duration-500"></div>
    </div>

    <!-- header -->
    <header class="flex shrink-0 items-center gap-3 px-4 pb-2 pt-4 sm:px-6 sm:pt-5">
      <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-zinc-900 ring-1 ring-zinc-800">
        <i data-lucide="arrow-down-to-line" class="h-4 w-4 text-indigo-400"></i>
      </div>
      <h1 class="flex-1 text-lg font-semibold tracking-tight text-zinc-100">Batchy</h1>
      <div id="setup" class="hidden items-center gap-2 text-xs text-amber-300/90">
        <span id="setupIcon"></span><span id="setupText" class="max-w-[40vw] truncate sm:max-w-xs"></span>
      </div>
      <button id="settingsBtn" title="Settings" class="rounded-lg p-2 text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200">
        <i data-lucide="sliders-horizontal" class="h-4 w-4"></i>
      </button>
      <button id="quit" title="Quit" class="rounded-lg p-2 text-zinc-500 transition hover:bg-zinc-800 hover:text-red-400">
        <i data-lucide="power" class="h-4 w-4"></i>
      </button>
    </header>

    <div id="fatal" class="mx-4 mb-2 hidden shrink-0 rounded-xl border border-red-900/60 bg-red-950/40 px-3 py-2 text-xs text-red-300 sm:mx-6"></div>

    <!-- input -->
    <section class="shrink-0 px-4 sm:px-6">
      <div class="flex flex-col gap-2 rounded-2xl bg-zinc-900 p-2 ring-1 ring-zinc-800 transition focus-within:ring-zinc-600 sm:flex-row sm:items-end">
        <textarea id="links" rows="1" spellcheck="false"
          placeholder="Paste one or more links…"
          class="max-h-24 min-h-[40px] w-full flex-1 resize-none bg-transparent px-3 py-2 font-mono text-sm text-zinc-100 placeholder:text-zinc-600 focus:outline-none"></textarea>
        <div class="flex gap-2">
          <button id="paste" class="flex flex-1 items-center justify-center gap-1.5 rounded-xl px-3.5 py-2 text-sm font-medium text-zinc-400 transition hover:bg-zinc-800 hover:text-zinc-100 sm:flex-none">
            <i data-lucide="clipboard-paste" class="h-4 w-4"></i>Paste
          </button>
          <button id="add" class="flex flex-1 items-center justify-center gap-1.5 rounded-xl bg-zinc-100 px-4 py-2 text-sm font-semibold text-zinc-900 transition hover:bg-white sm:flex-none">
            <i data-lucide="plus" class="h-4 w-4"></i>Add
          </button>
        </div>
      </div>
    </section>

    <!-- queue (the only part that scrolls, and only when it has to) -->
    <section class="flex min-h-0 flex-1 flex-col px-4 pt-4 sm:px-6">
      <div class="mb-2 flex shrink-0 items-center px-1">
        <h2 class="text-xs font-medium uppercase tracking-wider text-zinc-500">Queue</h2>
        <span id="count" class="ml-2 font-mono text-xs text-zinc-600"></span>
        <button id="clear" class="ml-auto flex items-center gap-1.5 rounded-md px-2 py-1 text-xs text-zinc-500 transition hover:bg-zinc-800 hover:text-zinc-200">
          <i data-lucide="trash-2" class="h-3.5 w-3.5"></i>Clear finished
        </button>
      </div>
      <div class="thin min-h-0 flex-1 overflow-y-auto rounded-2xl">
        <div id="list" class="divide-y divide-zinc-800/70 overflow-hidden rounded-2xl bg-zinc-900/50 ring-1 ring-zinc-800 empty:hidden"></div>
        <div id="empty" class="flex h-full min-h-[120px] flex-col items-center justify-center gap-2 rounded-2xl border border-dashed border-zinc-800 text-zinc-600">
          <i data-lucide="link" class="h-5 w-5"></i>
          <span class="text-sm">Nothing queued</span>
        </div>
      </div>
    </section>

    <!-- actions -->
    <footer class="flex shrink-0 flex-wrap items-center gap-3 px-4 pb-4 pt-4 sm:px-6 sm:pb-5">
      <button id="start" disabled class="flex flex-1 items-center justify-center gap-2 rounded-xl bg-indigo-500 px-5 py-2.5 text-sm font-semibold text-white shadow-lg shadow-indigo-500/10 transition hover:bg-indigo-400 disabled:cursor-not-allowed disabled:bg-zinc-800 disabled:text-zinc-500 disabled:shadow-none sm:flex-none">
        <i data-lucide="download" class="h-4 w-4"></i>Download queue
      </button>
      <button id="stop" disabled class="flex items-center justify-center gap-2 rounded-xl px-4 py-2.5 text-sm font-medium text-zinc-300 ring-1 ring-zinc-800 transition hover:bg-zinc-800 disabled:cursor-not-allowed disabled:text-zinc-600">
        <i data-lucide="square" class="h-3.5 w-3.5"></i>Stop
      </button>
      <span id="msg" class="min-w-0 flex-1 truncate text-xs text-zinc-500"></span>
    </footer>

    <!-- settings popover (overlay, so it never changes the layout) -->
    <div id="settings" class="absolute right-3 top-14 z-30 hidden w-[min(26rem,calc(100%-1.5rem))] rounded-2xl bg-zinc-900 p-4 shadow-2xl shadow-black/50 ring-1 ring-zinc-700 sm:right-5">
      <div class="space-y-4">
        <div>
          <label class="mb-1.5 block text-[11px] font-medium uppercase tracking-wider text-zinc-500">Save to</label>
          <div class="flex gap-1.5">
            <input id="dir" type="text" spellcheck="false"
              class="min-w-0 flex-1 rounded-lg bg-zinc-950 px-3 py-2 font-mono text-xs text-zinc-200 ring-1 ring-zinc-800 focus:outline-none focus:ring-zinc-600">
            <button id="browse" title="Browse" class="rounded-lg bg-zinc-800 px-2.5 text-zinc-300 transition hover:bg-zinc-700"><i data-lucide="folder" class="h-4 w-4"></i></button>
            <button id="open" title="Open folder" class="rounded-lg bg-zinc-800 px-2.5 text-zinc-300 transition hover:bg-zinc-700"><i data-lucide="folder-open" class="h-4 w-4"></i></button>
          </div>
        </div>
        <div>
          <label class="mb-1.5 block text-[11px] font-medium uppercase tracking-wider text-zinc-500">Container</label>
          <div class="flex rounded-lg bg-zinc-950 p-0.5 ring-1 ring-zinc-800" id="seg">
            <button data-v="mkv" class="flex-1 rounded-md px-3 py-1.5 font-mono text-xs transition">mkv</button>
            <button data-v="mp4" class="flex-1 rounded-md px-3 py-1.5 font-mono text-xs transition">mp4</button>
          </div>
        </div>
        <div>
          <div class="mb-1.5 flex items-center justify-between">
            <label class="text-[11px] font-medium uppercase tracking-wider text-zinc-500">aria2c fast mode</label>
            <label class="relative inline-flex cursor-pointer items-center">
              <input id="aria" type="checkbox" class="peer sr-only">
              <div class="h-5 w-9 rounded-full bg-zinc-700 transition after:absolute after:left-0.5 after:top-0.5 after:h-4 after:w-4 after:rounded-full after:bg-white after:transition peer-checked:bg-indigo-500 peer-checked:after:translate-x-4 peer-disabled:opacity-40"></div>
            </label>
          </div>
          <div class="flex items-center gap-3">
            <input id="conn" type="range" min="1" max="16" class="h-1 flex-1 cursor-pointer accent-indigo-500 disabled:opacity-40">
            <span id="connv" class="w-10 text-right font-mono text-xs text-zinc-400">16×</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<div id="toast" class="pointer-events-none fixed bottom-6 left-1/2 z-40 w-max max-w-[90vw] -translate-x-1/2 translate-y-3 rounded-xl bg-zinc-800 px-4 py-2 text-xs text-zinc-100 opacity-0 shadow-xl ring-1 ring-zinc-700 transition duration-200"></div>

<script nonce="__NONCE__">
const TOKEN = "__TOKEN__";
const $ = s => document.querySelector(s);
const ICON = {queued:"clock", waiting:"clock", running:"loader-circle", done:"check", failed:"circle-alert"};
const TONE = {queued:"text-zinc-500", waiting:"text-zinc-500", running:"text-indigo-400", done:"text-emerald-400", failed:"text-red-400"};

function icons(){ if(window.lucide) window.lucide.createIcons(); }
function icon(el, name, cls, size){ el.innerHTML = '<i data-lucide="'+name+'" class="'+(size||"h-4 w-4")+' '+(cls||"")+'"></i>'; icons(); }
function h(tag, cls, text){ const e=document.createElement(tag); if(cls) e.className=cls; if(text!==undefined) e.textContent=text; return e; }

let toastTimer;
function toast(t){
  const e=$("#toast"); e.textContent=t;
  e.classList.remove("opacity-0","translate-y-3"); clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>e.classList.add("opacity-0","translate-y-3"),2600);
}
async function api(path, body){
  try{
    const r = await fetch(path,{method:body===undefined?"GET":"POST",
      headers:{"X-Token":TOKEN,"Content-Type":"application/json"},
      body:body===undefined?undefined:JSON.stringify(body)});
    return await r.json();
  }catch(e){ return {error:"Server not reachable (was it closed?)"}; }
}
async function act(path, body){ const r=await api("/api/"+path, body||{}); if(r.error) toast(r.error); return r; }

const els = new Map();
let cfg = null, last = null;

function makeItem(it){
  const root = h("div","group relative px-4 py-3");
  const row = h("div","flex items-center gap-3");
  const ic = h("span","shrink-0");
  const mid = h("div","min-w-0 flex-1");
  const title = h("div","truncate text-sm font-medium text-zinc-100");
  const meta = h("div","mt-0.5 flex min-w-0 items-center gap-2 text-xs");
  const status = h("span","max-w-[60%] shrink-0 truncate font-mono");
  const url = h("span","min-w-0 truncate font-mono text-zinc-600");
  meta.append(status, url);
  mid.append(title, meta);
  const x = h("button","shrink-0 rounded-md p-1.5 text-zinc-600 transition hover:text-red-400 disabled:hidden sm:opacity-0 sm:group-hover:opacity-100");
  x.title = "Remove"; icon(x,"x");
  x.onclick = () => act("remove",{ids:[it.id]});
  row.append(ic, mid, x);
  const bar = h("div","mt-2.5 hidden h-1 overflow-hidden rounded-full bg-zinc-800");
  const fill = h("div","h-full w-0 rounded-full bg-indigo-400 transition-all duration-500");
  bar.append(fill);
  root.append(row, bar);
  return {root, ic, title, status, url, x, bar, fill, state:null};
}

function render(s){
  last = s;
  const fatal=$("#fatal"); fatal.classList.toggle("hidden",!s.fatal); fatal.textContent=s.fatal||"";
  const setup=$("#setup"); const settingUp=!s.ready&&!s.fatal;
  setup.classList.toggle("hidden",!settingUp); setup.classList.toggle("flex",settingUp);
  if(settingUp){ if(!$("#setupIcon").firstChild) icon($("#setupIcon"),"loader-circle","animate-spin"); $("#setupText").textContent=s.setup_msg; }

  if(!cfg){
    cfg={...s.cfg};
    $("#dir").value=cfg.dir; $("#aria").checked=cfg.aria; $("#conn").value=cfg.conn;
  }
  $("#aria").disabled = s.ready && !s.tools.aria2;
  if(s.ready && !s.tools.aria2){ $("#aria").checked=false; }
  $("#conn").disabled = !$("#aria").checked;
  $("#connv").textContent = $("#conn").value+"×";
  document.querySelectorAll("#seg button").forEach(b=>{
    const on=b.dataset.v===cfg.container;
    b.className="flex-1 rounded-md px-3 py-1.5 font-mono text-xs transition "+(on?"bg-zinc-800 text-zinc-100":"text-zinc-500 hover:text-zinc-300");
  });

  const list=$("#list"), ids=new Set(s.items.map(i=>i.id));
  for(const [id,e] of els){ if(!ids.has(id)){ e.root.remove(); els.delete(id); } }
  s.items.forEach((it,idx)=>{
    let e=els.get(it.id);
    if(!e){ e=makeItem(it); els.set(it.id,e); }
    if(list.children[idx]!==e.root) list.insertBefore(e.root,list.children[idx]||null);
    const st=it.state;
    if(e.state!==st){
      e.state=st;
      icon(e.ic, ICON[st], st==="running"?"animate-spin":"");
      e.ic.className="shrink-0 "+TONE[st];
    }
    e.title.textContent = it.title || it.url;
    e.status.className = "max-w-[60%] shrink-0 truncate font-mono "+TONE[st];
    e.status.textContent = st==="queued" ? "Queued" : it.text;
    e.status.title = it.detail || it.text;
    e.url.textContent = it.title ? "· "+it.url : "";
    e.x.disabled = st==="running";
    const showBar = st==="running";
    e.bar.classList.toggle("hidden", !showBar);
    const indet = showBar && it.pct===null;
    e.fill.classList.toggle("indet", indet);
    if(!indet) e.fill.style.width = (it.pct||0)+"%";
  });
  $("#empty").classList.toggle("hidden", s.items.length>0);
  const pending=s.items.filter(i=>i.state!=="done").length;
  $("#count").textContent = s.items.length ? s.items.length+" · "+pending+" pending" : "";

  $("#start").disabled = !s.ready || s.running || !!s.fatal;
  $("#stop").disabled = !s.running;
  $("#overall").style.width = (s.total ? Math.round(s.done*100/s.total) : 0)+"%";
  const warn = [];
  if(s.ready && !s.tools.ffmpeg) warn.push("FFmpeg missing: using single-file formats (may be lower quality).");
  if(s.ready && !s.tools.aria2) warn.push("aria2c not installed: using the standard downloader.");
  if(s.ready && !s.tools.js) warn.push("No JavaScript runtime (Deno/Node): some YouTube videos may fail.");
  $("#msg").textContent = s.running ? "Downloading "+Math.min(s.done+1,s.total)+" of "+s.total+"…" : (s.message || warn.join(" "));
}

async function poll(){
  const s=await api("/api/state");
  if(!s.error) render(s);
  else if(s.error.startsWith("Server not")) $("#msg").textContent=s.error;
  setTimeout(poll,500);
}

async function addLinks(){
  const r=await act("add",{text:$("#links").value});
  if(r.error) return;
  if(r.found===0) toast("No links found in that text");
  else if(r.full) toast("Queue limit reached (500) - "+r.added+" added");
  else { toast(r.added ? "Added "+r.added+" link"+(r.added>1?"s":"") : "Already in the queue"); $("#links").value=""; }
}
$("#add").onclick=addLinks;
$("#links").addEventListener("keydown",e=>{ if(e.key==="Enter"&&!e.shiftKey){ e.preventDefault(); addLinks(); } });
$("#paste").onclick=async()=>{
  try{ $("#links").value=await navigator.clipboard.readText(); addLinks(); }
  catch(e){ toast("Clipboard blocked - paste with Ctrl+V"); $("#links").focus(); }
};
$("#clear").onclick=()=>act("clear_done");
$("#start").onclick=()=>act("start");
$("#stop").onclick=()=>act("stop");
$("#open").onclick=()=>act("open_folder");

const pop=$("#settings");
$("#settingsBtn").onclick=e=>{ e.stopPropagation(); pop.classList.toggle("hidden"); };
document.addEventListener("click",e=>{ if(!pop.contains(e.target)) pop.classList.add("hidden"); });
document.addEventListener("keydown",e=>{ if(e.key==="Escape") pop.classList.add("hidden"); });

$("#browse").onclick=async()=>{
  const r=await act("browse");
  if(!r.error){ const s=await api("/api/state"); if(cfg&&!s.error){ cfg.dir=s.cfg.dir; $("#dir").value=cfg.dir; } }
};
function pushCfg(){ if(cfg) act("config",cfg); }
$("#dir").addEventListener("change",()=>{ cfg.dir=$("#dir").value; pushCfg(); });
$("#aria").addEventListener("change",()=>{ cfg.aria=$("#aria").checked; pushCfg(); if(last) render(last); });
$("#conn").addEventListener("input",()=>{ $("#connv").textContent=$("#conn").value+"×"; });
$("#conn").addEventListener("change",()=>{ cfg.conn=+$("#conn").value; pushCfg(); });
document.querySelectorAll("#seg button").forEach(b=>b.onclick=()=>{ cfg.container=b.dataset.v; pushCfg(); if(last) render(last); });
$("#quit").onclick=async()=>{
  if(!confirm(last && last.running ? "A download is running. Quit and cancel it?" : "Stop the downloader server?")) return;
  await api("/api/quit",{});
  document.body.innerHTML='<div class="grid h-screen place-items-center text-sm text-zinc-500">Server stopped. You can close this tab.</div>';
};

icons();
poll();
</script>
</body>
</html>
"""


def main() -> None:
    setup_logging()
    log.info("Batchy starting (log: %s)", LOG_FILE)
    server = None
    for port in list(range(8765, 8785)) + [0]:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit("Could not open a local port.")
    CORE.shutdown_cb = server.shutdown
    url = f"http://127.0.0.1:{server.server_address[1]}/"

    # UI libraries must exist locally before the browser opens (first run downloads them).
    print("Preparing UI assets...")
    if not ensure_vendor():
        log.warning("Some UI assets are missing (offline?). The page will be unstyled until they download.")

    threading.Thread(target=CORE.setup, daemon=True).start()
    print(f"Batchy running at {url}")
    print("Close this window or press Ctrl+C to stop.")
    print(f"Log file: {LOG_FILE}")
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    def _graceful(signum, frame):  # SIGTERM / Windows SIGBREAK -> same path as Ctrl+C
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _graceful)
            except (ValueError, OSError):
                pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Shutting down")
        CORE.cancel.set()
        worker = CORE.worker
        if worker and worker.is_alive():
            print("Stopping the active download...")
            for _ in range(8):  # give the worker a few seconds to wind down cleanly
                kill_child_processes()
                worker.join(timeout=1)
                if not worker.is_alive():
                    break
        kill_child_processes()
        server.server_close()
        logging.shutdown()
        print("Bye!")


if __name__ == "__main__":
    main()
