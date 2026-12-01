"""
PS5 Rich Presence
=================
Shows whatever you're playing on a jailbroken PS5 (running ps5debug-NG) as your
Discord Rich Presence.

It sits in the system tray, finds your console on the local network, sends the
ps5debug-NG payload for you if it isn't running yet, and keeps Discord in sync.

Nothing is written next to the program. All state lives in one folder:

    %LOCALAPPDATA%\\PS5 Rich Presence\\
        config.json   your settings (console address, options)
        games.json    cached game names and cover art
        ps5rpc.log    log file
        payloads\\     optional: drop a newer *.elf here to override the built-in one

Everything is editable from the tray menu, so nobody has to touch the source.

Running from source needs:  pip install ps5dbg pypresence pystray pillow
"""

from __future__ import annotations

import asyncio
import csv
import ftplib
import ipaddress
import io
import json
import logging
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = "PS5 Rich Presence"
APP_ID = "PS5RichPresence"          # registry value name + single-instance mutex
DEFAULT_CLIENT_ID = "1556977782066778202"
DEFAULT_FALLBACK_IMAGE = "ps5"

DEFAULTS = {
    "console_ip": "",               # empty = try to find the console automatically
    "client_id": DEFAULT_CLIENT_ID,
    "fallback_image": DEFAULT_FALLBACK_IMAGE,
    "idle_mode": "clear",           # "home" = show a home-screen activity, "clear" = hide it
    "upload_icons": False,          # uploading console artwork to Catbox is opt-in
    "poll_seconds": 5,
    "elf_path": "",                 # empty = use payloads/ (bundled or user-supplied)
    "autostart": True,
}

LOADER_PORT = 9021                  # where the console's payload loader listens
FTP_PORTS = (1337, 2121)            # where the console's FTP server might be
PARAM_PATHS = (
    "/user/appmeta/{t}/param.json",
    "/user/app/{t}/sce_sys/param.json",
    "/system_data/priv/appmeta/{t}/param.json",
    "/mnt/sandbox/{t}_000/app0/sce_sys/param.json",
)
REGIONS = {"UP": "US/en", "EP": "GB/en", "JP": "JP/ja", "HP": "HK/en"}
UPLOAD_URL = "https://catbox.moe/user/api.php"
UA = "Mozilla/5.0 (ps5rpc)"
UNKNOWN_GAME = "A game"
TITLE_ID_PATTERN = re.compile(
    r"\b(?:PPSA|PPSM|CUSA|PCAS|PCJS|PLAS|NPXS)\d{5,}(?:[_-][A-Z0-9]+)*\b"
    r"|[A-Z]{2}\d{4}-CUSA\d{5}_\d{2}-[A-Z0-9]{16}",
    re.IGNORECASE,
)
LOOKUP_RETRY_SECONDS = 300
TITLE_CATALOG_URL = "https://raw.githubusercontent.com/andshrew/PlayStation-Titles/main/PS5_Titles.tsv"
TITLE_CATALOG_MAX_BYTES = 3 * 1024 * 1024
TITLE_CATALOG_REFRESH_SECONDS = 30 * 24 * 60 * 60
PLAYSTATION_CATALOG_API = "https://m.np.playstation.com/api/catalog/v2"

log = logging.getLogger("ps5rpc")
_MUTEX = None
_dialog_lock = threading.Lock()
_diagnostic_log_times = {}


# ---------------------------------------------------------------- locations

def data_dir() -> Path:
    """The one folder this app ever writes to."""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def resource_dir() -> Path:
    """Where bundled files live (differs when frozen by PyInstaller)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


CONFIG = data_dir() / "config.json"
CACHE = data_dir() / "games.json"
TITLE_CATALOG_CACHE = data_dir() / "ps5-titles.tsv"
LOGFILE = data_dir() / "ps5rpc.log"


def setup_logging():
    log.setLevel(logging.INFO)
    fh = RotatingFileHandler(LOGFILE, maxBytes=200_000, backupCount=1, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    log.addHandler(fh)
    if sys.stdout:                      # no console under pythonw / --noconsole
        log.addHandler(logging.StreamHandler(sys.stdout))


def load_config() -> dict:
    try:
        raw = json.loads(CONFIG.read_text("utf-8"))
    except FileNotFoundError:
        raw = {}
    except Exception as e:
        log.info("config.json is unreadable (%s); using defaults", e)
        raw = {}
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    else:
        log.info("config.json must contain an object; using defaults")

    console_ip = parse_console_ip(cfg.get("console_ip", ""))
    if console_ip is None:
        log.info("Invalid console_ip in config; automatic discovery will be used")
        cfg["console_ip"] = ""
    else:
        cfg["console_ip"] = console_ip

    poll_seconds = cfg.get("poll_seconds")
    if isinstance(poll_seconds, bool) or not (
        isinstance(poll_seconds, int)
        or isinstance(poll_seconds, str) and re.fullmatch(r"\d+", poll_seconds.strip())
    ):
        poll_seconds = None
    else:
        poll_seconds = int(poll_seconds)
    if poll_seconds is None or not 2 <= poll_seconds <= 300:
        log.info("Invalid poll_seconds in config; using the default")
        cfg["poll_seconds"] = DEFAULTS["poll_seconds"]
    else:
        cfg["poll_seconds"] = poll_seconds

    if not isinstance(cfg.get("autostart"), bool):
        log.info("Invalid autostart setting in config; using the default")
        cfg["autostart"] = DEFAULTS["autostart"]
    return cfg


def parse_console_ip(value: object) -> str | None:
    """Return a canonical IPv4 address, an empty auto-discovery value, or None if invalid."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return ""
    try:
        return str(ipaddress.IPv4Address(value))
    except ipaddress.AddressValueError:
        return None


def log_rate_limited(key: str, interval: float, message: str, *args):
    now = time.monotonic()
    last = _diagnostic_log_times.get(key)
    if last is None or now - last >= interval:
        _diagnostic_log_times[key] = now
        log.info(message, *args)


def save_config(cfg: dict):
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), "utf-8")
    os.replace(tmp, CONFIG)


def find_elf(cfg: dict) -> Path | None:
    """User override, then payloads/ in the data folder, then the bundled payload."""
    if cfg.get("elf_path"):
        p = Path(cfg["elf_path"]).expanduser()
        return p if p.is_file() else None
    for base in (data_dir() / "payloads", resource_dir() / "payloads", resource_dir()):
        if not base.is_dir():
            continue
        elfs = sorted(base.glob("*.elf"))
        if not elfs:
            continue
        cands = [e for e in elfs if "debug" in e.name.lower()] or elfs
        return max(cands, key=lambda p: p.stat().st_mtime)
    return None


# ---------------------------------------------------------------- console

def port_open(ip: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout):
            return True
    except OSError:
        return False


def local_ipv4() -> str | None:
    """Our own LAN address, used to work out which subnet to sweep."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


def discover_console(timeout: float = 1.5) -> list[str]:
    """Ask ps5debug-NG directly (only answers once the payload is running)."""
    try:
        from ps5dbg.discover import discover
        return list(discover(timeout=timeout))
    except Exception as e:
        log_rate_limited("discovery", 60, "ps5debug discovery unavailable (%s); retrying", type(e).__name__)
        return []


def scan_lan(timeout: float = 0.35) -> list[str]:
    """Find consoles on the /24 we're on.

    Two passes: ask ps5debug-NG first (fast, but needs the payload running),
    then sweep the subnet for the payload loader port, which is what a freshly
    booted console actually exposes.
    """
    found = discover_console()
    ip = local_ipv4()
    if not ip or ip.count(".") != 3:
        return found
    net = ip.rsplit(".", 1)[0]
    hosts = [f"{net}.{n}" for n in range(1, 255) if f"{net}.{n}" != ip]
    with ThreadPoolExecutor(max_workers=128) as pool:
        futures = {pool.submit(port_open, h, LOADER_PORT, timeout): h for h in hosts}
        for fut in as_completed(futures):
            host = futures[fut]
            try:
                if fut.result() and host not in found:
                    found.append(host)
            except Exception:
                pass
    return found


_elf_state = {"tries": 0, "last": 0.0, "warned": False}


def maybe_send_elf(cfg: dict, ip: str):
    """Console is on (loader answers) but ps5debug-NG isn't running -> send it."""
    if _elf_state["tries"] >= 3 or time.time() - _elf_state["last"] < 45:
        return
    elf = find_elf(cfg)
    if not elf:
        if not _elf_state["warned"]:
            _elf_state["warned"] = True
            log.info("No payload found; set 'elf_path' or drop an .elf in %s", data_dir() / "payloads")
        return
    _elf_state["last"] = time.time()
    try:
        data = elf.read_bytes()
    except Exception as e:
        log.info("Can't read %s: %s", elf, e)
        return
    if not port_open(ip, LOADER_PORT, 2):
        return                          # loader not up yet (console off or booting)
    try:
        with socket.create_connection((ip, LOADER_PORT), 2) as s:
            s.settimeout(10)
            s.sendall(data)
            s.shutdown(socket.SHUT_WR)
        _elf_state["tries"] += 1
        log.info("Sent %s to the console (attempt %d)", elf.name, _elf_state["tries"])
        time.sleep(6)
    except Exception as e:
        log.info("Couldn't send the payload (%s); retrying later", type(e).__name__)


_auto_find = {"last": 0.0}


def resolve_ip(cfg: dict) -> str | None:
    """Configured address, or a rate-limited search for a running debug payload or loader."""
    if cfg.get("console_ip"):
        return cfg["console_ip"]
    if time.time() - _auto_find["last"] > 30:
        _auto_find["last"] = time.time()
        hits = scan_lan(timeout=0.35)
        if hits:
            cfg["console_ip"] = hits[0]
            save_config(cfg)
            log.info("Found the console via auto-discovery")
            return hits[0]
        log_rate_limited("auto_discovery", 60, "Console not found during auto-discovery; retrying")
    return None


def poll(cfg: dict):
    """Returns (state, title_id, content_id); state is 'off', 'idle' or 'game'."""
    ip = resolve_ip(cfg)
    if not ip:
        return "off", None, None
    from ps5dbg import PS5Debug
    try:
        with PS5Debug(ip, timeout=5) as c:
            fg = c.foreground_app()
    except Exception as e:
        log_rate_limited(
            "ps5_connection", 30,
            "PS5 debug connection failed (%s); checking the payload loader and retrying",
            type(e).__name__,
        )
        maybe_send_elf(cfg, ip)
        return "off", None, None
    _elf_state["tries"] = 0
    tid = (fg.titleid or "").strip()
    if fg.pid == 0 or not tid or tid.upper().startswith("NPXS"):    # NPXS = system apps / home
        return "idle", None, None
    return "game", tid, (fg.contentid or "").strip() or None


# ---------------------------------------------------------------- lookup

def get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def from_store(cid: str):
    """Sony's store API: works for some titles only. Returns (name, image)."""
    for region in dict.fromkeys([REGIONS.get(cid[:2].upper()), "US/en"]):
        if not region:
            continue
        try:
            d = get_json(f"https://store.playstation.com/store/api/chihiro/00_09_000/container/{region}/999/{cid}")
            if d.get("name"):
                imgs = d.get("images") or []
                return d["name"], (imgs[0].get("url") if imgs else None)
        except Exception as e:
            log.info("  store API %s: %s", region, e)
    return None, None


def from_playstation_catalog(tid: str):
    """Resolve the game's official PlayStation name and cover art by title ID."""
    title_id = tid.strip().upper()
    if re.fullmatch(r"PPSA\d{5,}", title_id):
        title_id += "_00"
    elif not re.fullmatch(r"PPSA\d{5,}_\d{2}", title_id):
        return None, None

    concepts_url = f"{PLAYSTATION_CATALOG_API}/titles/{title_id}/concepts"
    try:
        concepts = get_json(concepts_url)
    except (OSError, TypeError, ValueError) as e:
        log.info("  PlayStation catalog lookup failed for %s: %s", tid, e)
        return None, None
    if not isinstance(concepts, list):
        return None, None

    resolved_name = None
    for concept in concepts:
        if not isinstance(concept, dict) or concept.get("errorCode"):
            continue
        concept_id = concept.get("id")
        if not isinstance(concept_id, (int, str)) or not str(concept_id).isdigit():
            continue
        try:
            details = get_json(
                f"{PLAYSTATION_CATALOG_API}/concepts/{concept_id}"
                "?country=US&language=en&age=999"
            )
        except (OSError, TypeError, ValueError) as e:
            log.info("  PlayStation concept lookup failed for %s: %s", tid, e)
            continue
        if not isinstance(details, dict):
            continue
        name = safe_game_name(details.get("nameEn") or details.get("name"), tid)
        resolved_name = resolved_name or name
        media = details.get("media")
        images = media.get("images") if isinstance(media, dict) else []
        if not isinstance(images, list):
            continue
        for image_type in ("MASTER", "GAMEHUB_COVER_ART", "FOUR_BY_THREE_BANNER", "PORTRAIT_BANNER"):
            for image in images:
                url = image.get("url") if isinstance(image, dict) and image.get("type") == image_type else None
                if url and url.startswith("https://image.api.playstation.com/"):
                    return name or resolved_name, url
    return resolved_name, None


def title_from_param(raw: bytes):
    d = json.loads(raw.decode("utf-8-sig"))
    lp = d.get("localizedParameters") or {}
    for key in (lp.get("defaultLanguage"), "en-US", "en-GB"):
        t = (lp.get(key) or {}).get("titleName") if key else None
        if t:
            return t
    for v in lp.values():
        if isinstance(v, dict) and v.get("titleName"):
            return v["titleName"]
    return d.get("titleName")


def from_console(ip: str, tid: str):
    """Reads the game's own param.json (name) and icon0.png from the console over FTP."""
    for port in FTP_PORTS:
        ftp = ftplib.FTP()
        try:
            ftp.connect(ip, port, timeout=5)
            ftp.login()
        except Exception as e:
            log.info("  console FTP :%d: %s", port, e)
            continue
        try:
            for p in PARAM_PATHS:
                path = p.format(t=tid)
                buf = io.BytesIO()
                try:
                    ftp.retrbinary("RETR " + path, buf.write)
                    name = title_from_param(buf.getvalue())
                except Exception:
                    continue
                if not name:
                    continue
                log.info("  name read from console: %s", path)
                icon = io.BytesIO()
                icon_path = path.rsplit("/", 1)[0] + "/icon0.png"
                try:
                    ftp.retrbinary("RETR " + icon_path, icon.write)
                except Exception as e:
                    log.info("  no icon0.png at %s (%s)", icon_path, e)
                return name, (icon.getvalue() or None)
            log.info("  console FTP :%d: connected, but no param.json for %s", port, tid)
        finally:
            try:
                ftp.quit()
            except Exception:
                pass
    return None, None


def upload_icon(png: bytes):
    """Hosts the icon so Discord can fetch it (Discord needs a URL, not a file)."""
    try:
        b = uuid.uuid4().hex
        body = b"".join([
            f'--{b}\r\nContent-Disposition: form-data; name="reqtype"\r\n\r\nfileupload\r\n'.encode(),
            (f'--{b}\r\nContent-Disposition: form-data; name="fileToUpload"; filename="icon.png"\r\n'
             f'Content-Type: image/png\r\n\r\n').encode(),
            png,
            f"\r\n--{b}--\r\n".encode(),
        ])
        req = urllib.request.Request(UPLOAD_URL, data=body, headers={
            "Content-Type": f"multipart/form-data; boundary={b}", "User-Agent": UA})
        url = urllib.request.urlopen(req, timeout=30).read().decode().strip()
        if url.startswith("https://"):
            log.info("  icon uploaded: %s", url)
            return url
        log.info("  icon upload refused: %s", url[:100])
    except Exception as e:
        log.info("  icon upload failed: %s", e)


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"[™®©]", "", s).lower())


def from_steam(name: str):
    """Cover by game name (only if Steam has an exact match)."""
    try:
        d = get_json("https://store.steampowered.com/api/storesearch/?" + urllib.parse.urlencode(
            {"term": re.sub(r"[™®©]", "", name), "l": "english", "cc": "US"}))
        for it in d.get("items", []):
            if norm(it.get("name", "")) == norm(name):
                return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{it['id']}/header.jpg"
        log.info("  Steam: no exact match for %s", name)
    except Exception as e:
        log.info("  Steam lookup failed: %s", e)


_tried: dict[str, float] = {}


def safe_game_name(value: str | None, title_id: str | None = None) -> str | None:
    """Reject missing names and title identifiers before they reach Discord."""
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    if not name or TITLE_ID_PATTERN.search(name):
        return None
    if title_id and name.casefold() == title_id.strip().casefold():
        return None
    return name


def load_title_catalog() -> str | None:
    """Load a cached title catalog, refreshing it without sending a console title ID."""
    cached = None
    cached_at = 0.0
    try:
        cached = TITLE_CATALOG_CACHE.read_text("utf-8-sig")
        cached_at = TITLE_CATALOG_CACHE.stat().st_mtime
    except FileNotFoundError:
        pass
    except OSError as e:
        log.info("  title catalog cache unavailable: %s", e)

    valid_header = lambda value: value.splitlines()[:1] == ["titleId\tconceptId\tname\tcontentId\tregion\tpublisherId"]
    if cached and valid_header(cached) and time.time() - cached_at < TITLE_CATALOG_REFRESH_SECONDS:
        return cached

    try:
        req = urllib.request.Request(TITLE_CATALOG_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as response:
            raw = response.read(TITLE_CATALOG_MAX_BYTES + 1)
        if len(raw) > TITLE_CATALOG_MAX_BYTES:
            raise ValueError("title catalog exceeded the size limit")
        updated = raw.decode("utf-8-sig")
        if not valid_header(updated):
            raise ValueError("title catalog has an unexpected format")
        temporary = TITLE_CATALOG_CACHE.with_suffix(".tmp")
        temporary.write_text(updated, "utf-8")
        os.replace(temporary, TITLE_CATALOG_CACHE)
        return updated
    except Exception as e:
        log.info("  title catalog refresh failed: %s", e)
        return cached if cached and valid_header(cached) else None


def from_title_catalog(tid: str):
    """Resolve PS5 title IDs from the cached public title list."""
    text = load_title_catalog()
    if not text:
        return None
    wanted = tid.strip().upper()
    region_order = {"UP": 0, "EP": 1, "HP": 2, "JP": 3}
    matches = []
    try:
        for index, row in enumerate(csv.DictReader(io.StringIO(text), delimiter="\t")):
            title_id = (row.get("titleId") or "").strip().upper()
            if title_id == wanted:
                exact = 0
            elif title_id.startswith(wanted + "_"):
                exact = 1
            else:
                continue
            name = safe_game_name(row.get("name"), tid)
            if name:
                matches.append((exact, region_order.get((row.get("region") or "").upper(), 4), index, name))
    except (csv.Error, UnicodeError) as e:
        log.info("  title catalog could not be parsed: %s", e)
        return None
    if not matches:
        return None
    matches.sort()
    return matches[0][3]


def lookup(cfg: dict, ip: str, tid: str, cid: str | None):
    """Returns (name, image_url). Results are cached in games.json."""
    try:
        cache = json.loads(CACHE.read_text("utf-8")) if CACHE.exists() else {}
    except Exception:
        cache = {}
    entry = cache.get(tid, {})
    if not isinstance(entry, dict):
        entry = {}
    name = safe_game_name(entry.get("name"), tid)
    image = entry.get("image") if name else None
    if name and image:
        return name, image
    last_try = _tried.get(tid)
    if last_try is not None and time.monotonic() - last_try < LOOKUP_RETRY_SECONDS:
        return name or UNKNOWN_GAME, image
    _tried[tid] = time.monotonic()

    if cid:
        s_name, s_img = from_store(cid)
        name, image = name or safe_game_name(s_name, tid), image or s_img
    if not name or not image:
        p_name, p_image = from_playstation_catalog(tid)
        name, image = name or p_name, image or p_image
    if not name or (not image and cfg["upload_icons"]):
        c_name, icon = from_console(ip, tid)
        name = name or safe_game_name(c_name, tid)
        if icon and not image and cfg["upload_icons"]:
            image = upload_icon(icon)
    if not name:
        name = from_title_catalog(tid)
    if name and not image:
        image = from_steam(name)
    if not image:
        log.info("  no cover found for %s", name or tid)
    if name:
        cache[tid] = {"name": name, "image": image}
        try:
            CACHE.write_text(json.dumps(cache, indent=2), "utf-8")
        except Exception as e:
            log.info("  couldn't save the cache: %s", e)
    elif tid in cache and not safe_game_name(entry.get("name"), tid):
        del cache[tid]
        try:
            CACHE.write_text(json.dumps(cache, indent=2), "utf-8")
        except Exception as e:
            log.info("  couldn't remove an invalid cached title: %s", e)
    return name or UNKNOWN_GAME, image


# ---------------------------------------------------------------- discord

class Discord:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.rpc = None
        self.shown = None
        self.status = "Starting"

    def ensure(self) -> bool:
        if self.rpc:
            return True
        from pypresence import Presence
        try:
            rpc = Presence(self.cfg["client_id"], loop=self.loop)
            rpc.connect()
            self.rpc = rpc
            log.info("Connected to Discord")
            return True
        except Exception as e:
            log_rate_limited(
                "discord_connection", 30,
                "Discord is unavailable (%s); make sure the desktop app is running",
                type(e).__name__,
            )
            return False            # Discord not open yet; try again next poll

    def drop(self):
        self.rpc, self.shown = None, None

    def apply(self, ip: str | None, state: str, tid: str | None, cid: str | None) -> str:
        """Updates Discord when the state changes. Returns a short status string."""
        key = (state, tid)
        refresh_game = state == "game" and time.monotonic() - getattr(self, "last_game_lookup", 0) >= LOOKUP_RETRY_SECONDS
        if key == self.shown and not refresh_game:
            return self.status
        if not self.ensure():
            return "Waiting for Discord"
        try:
            fb = self.cfg["fallback_image"]
            if state == "game":
                if key != self.shown:
                    self.game_started_at = int(time.time())
                name, image = lookup(self.cfg, ip, tid, cid)
                name = safe_game_name(name, tid) or UNKNOWN_GAME
                self.last_game_lookup = time.monotonic()
                self.rpc.update(name="PlayStation", details=name,
                                large_image=image or fb, large_text=name,
                                small_image=fb, small_text="PlayStation 5",
                                start=self.game_started_at)
                self.status = f"Playing {name}"
                log.info("Playing: %s | cover: %s", name, "available" if image else "fallback")
            elif state == "idle" and self.cfg["idle_mode"] == "home":
                self.rpc.update(name="PlayStation", details="On the home screen",
                                large_image=fb, large_text="PlayStation 5")
                self.status = "On the home screen"
                log.info("Home screen")
            else:
                self.rpc.clear()
                self.status = "Console off" if state == "off" else "Idle"
                log.info("Console off or unreachable" if state == "off" else "Status cleared")
            self.shown = key
        except Exception as e:
            log.info("Discord update failed (%s); reconnecting on the next poll", type(e).__name__)
            self.drop()
            return "Discord error"
        return self.status

    def close(self):
        try:
            if self.rpc:
                self.rpc.clear()
                self.rpc.close()
        except Exception:
            pass


# ---------------------------------------------------------------- windows

try:
    import winreg
except ImportError:                     # not Windows; autostart is a no-op
    winreg = None

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def startup_command() -> str:
    """The exact command Windows should run at login."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    exe = Path(sys.executable)
    gui = exe.with_name("pythonw.exe")
    if gui.exists():                    # no console window
        exe = gui
    return f'"{exe}" "{Path(__file__).resolve()}"'


def autostart_enabled() -> bool:
    if not winreg:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_ID)
        return True
    except OSError:
        return False


def set_autostart(on: bool) -> bool:
    if not winreg:
        return False
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                winreg.SetValueEx(k, APP_ID, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(k, APP_ID)
                except FileNotFoundError:
                    pass
        return autostart_enabled() == on
    except OSError as e:
        log.info("Couldn't change the autostart setting: %s", e)
        return False


def update_autostart_setting(cfg: dict, enabled: bool) -> bool:
    """Persist the preference and registry entry together so startup sync keeps the choice."""
    previous = cfg["autostart"]
    cfg["autostart"] = enabled
    try:
        save_config(cfg)
    except OSError as e:
        cfg["autostart"] = previous
        log.info("Couldn't save the autostart preference: %s", e)
        return False
    if set_autostart(enabled):
        return True

    cfg["autostart"] = previous
    try:
        save_config(cfg)
    except OSError as e:
        log.info("Couldn't restore the previous autostart preference: %s", e)
    return False


def current_run_value() -> str | None:
    if not winreg:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, APP_ID)[0]
    except OSError:
        return None


def sync_autostart(enabled: bool):
    """Install, remove, or repair the login entry so it matches where we run from."""
    if not winreg:
        return
    if not enabled:
        if autostart_enabled():
            set_autostart(False)
        return
    if current_run_value() != startup_command():
        set_autostart(True)          # first run, or the exe has been moved


def acquire_single_instance() -> bool:
    """True if we're the only copy running."""
    if os.name != "nt":
        return True
    import ctypes
    global _MUTEX
    _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, APP_ID)
    return ctypes.windll.kernel32.GetLastError() != 183      # ERROR_ALREADY_EXISTS


# ---------------------------------------------------------------- setup dialog

def ask_for_console_ip(cfg: dict, first_run: bool = False) -> str | None:
    """Small dialog to set the console address. Returns the new IP, or None if cancelled."""
    import queue
    import tkinter as tk

    reply: "queue.Queue" = queue.Queue()
    root = tk.Tk()
    root.title(f"{APP_NAME} — Setup" if first_run else f"{APP_NAME} — Console address")
    root.resizable(False, False)
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass

    tk.Label(root, text="PlayStation 5 address on your network",
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=14, pady=(12, 4))
    tk.Label(root, text="e.g. 192.168.0.156   ·   PS5 Settings → Network → Connection Status",
             font=("Segoe UI", 8), fg="#555").pack(anchor="w", padx=14)

    entry = tk.Entry(root, width=32, font=("Consolas", 11))
    entry.pack(padx=14, pady=(8, 2))
    entry.insert(0, cfg.get("console_ip", ""))
    entry.focus_set()

    status = tk.StringVar(value="")
    tk.Label(root, textvariable=status, font=("Segoe UI", 8), fg="#0a6",
             wraplength=280, justify="left").pack(anchor="w", padx=14)

    def do_scan():
        status.set("Scanning your network…")
        scan_btn.config(state="disabled")

        def work():
            try:
                hits = scan_lan()
            except Exception as e:
                hits = []
                log.info("Scan failed: %s", e)
            reply.put(hits)

        threading.Thread(target=work, daemon=True).start()

    def poll_scan():
        try:
            hits = reply.get_nowait()
        except queue.Empty:
            root.after(120, poll_scan)
            return
        scan_btn.config(state="normal")
        if hits:
            entry.delete(0, "end")
            entry.insert(0, hits[0])
            extra = f"  (+{len(hits) - 1} more found)" if len(hits) > 1 else ""
            status.set(f"Found {hits[0]}{extra}")
        else:
            status.set("Nothing found. Is the console on, with an ELF loader running?")

    def save():
        ip = entry.get().strip()
        if parse_console_ip(ip) is None:
            status.set("Enter a valid IPv4 address, or leave blank for automatic discovery.")
            return
        root.destroy()
        reply.put(ip)

    def skip():
        root.destroy()
        reply.put(None)

    buttons = tk.Frame(root)
    buttons.pack(fill="x", padx=14, pady=(6, 12))
    scan_btn = tk.Button(buttons, text="Find my PS5", command=do_scan)
    scan_btn.pack(side="left")
    tk.Button(buttons, text="Cancel" if not first_run else "Skip", command=skip).pack(side="right")
    tk.Button(buttons, text="Save", command=save, default="active").pack(side="right", padx=6)
    root.bind("<Return>", lambda _e: save())
    root.bind("<Escape>", lambda _e: skip())
    root.update_idletasks()
    root.geometry(f"+{(root.winfo_screenwidth() - root.winfo_width()) // 2}"
                  f"+{(root.winfo_screenheight() - root.winfo_height()) // 2}")
    root.mainloop()
    try:
        return reply.get_nowait()
    except queue.Empty:
        return None


def configure(cfg: dict, first_run: bool = False) -> bool:
    """Show the dialog (one at a time) and persist the result."""
    if not _dialog_lock.acquire(blocking=False):
        return False
    try:
        ip = ask_for_console_ip(cfg, first_run)
    except Exception as e:              # e.g. no display; never kill the app
        log.info("Setup dialog unavailable: %s", e)
        return False
    finally:
        _dialog_lock.release()
    if ip is None:
        return False
    cfg["console_ip"] = parse_console_ip(ip) or ""
    save_config(cfg)
    log.info("Console address updated (%s)", "manual" if cfg["console_ip"] else "automatic discovery")
    return True


# ---------------------------------------------------------------- app

def selftest(cfg: dict) -> str:
    """Plain-language diagnostics; written to the log and shown in a message box."""
    elf = find_elf(cfg)
    ip = cfg.get("console_ip") or ""
    lines = [
        f"data folder    : {data_dir()}",
        f"config file    : {CONFIG}",
        f"payload        : {elf}  ({elf.stat().st_size:,} bytes)" if elf else "payload        : NOT FOUND",
        f"console IP     : {ip or 'not set'}",
        f"start with Win : {'yes' if autostart_enabled() else 'no'}",
        f"login command  : {current_run_value() or '-'}",
    ]
    if ip:
        lines.append(f"payload loader : {'reachable (console is on)' if port_open(ip, LOADER_PORT, 1.5) else 'no answer'}")
        try:
            from ps5dbg import PS5Debug
            with PS5Debug(ip, timeout=4) as c:
                fg = c.foreground_app()
            lines.append(f"ps5debug-NG    : running (title id {fg.titleid or '-'})")
        except Exception as e:
            lines.append(f"ps5debug-NG    : not reachable ({type(e).__name__})")
    else:
        hits = discover_console(timeout=1.5)
        lines.append(f"auto-discovery : {', '.join(hits) if hits else 'nothing found'}")
    text = f"{APP_NAME} diagnostics\n\n" + "\n".join(lines)
    for line in text.splitlines():
        if (
            line.startswith("console IP")
            or line.startswith("login command")
            or line.startswith("auto-discovery")
            or "title id " in line
        ):
            continue
        log.info("  %s", line)
    return text


def show_selftest(cfg: dict):
    """Diagnostics in a message box (there's no console in the exe)."""
    text = selftest(cfg)
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        messagebox.showinfo(f"{APP_NAME} — Diagnostics", text)
        root.destroy()
    except Exception as e:
        log.info("Couldn't show the diagnostics window: %s", e)


def tray_image():
    from PIL import Image, ImageDraw, ImageFont
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((3, 3, size - 3, size - 3), radius=14, fill=(0, 55, 145, 255))
    text, font = "PS5", None
    for name in ("arialbd.ttf", "segoeuib.ttf", "arial.ttf"):
        try:
            font = ImageFont.truetype(name, 22)
            break
        except OSError:
            continue
    if font:
        box = d.textbbox((0, 0), text, font=font)
        d.text(((size - (box[2] - box[0])) / 2 - box[0], (size - (box[3] - box[1])) / 2 - box[1]),
               text, font=font, fill="white")
    else:
        d.text((19, 26), text, fill="white")
    return img


def worker(cfg: dict, on_status, stop: threading.Event):
    d = Discord(cfg)
    while not stop.is_set():
        try:
            state, tid, cid = poll(cfg)
            ip = cfg.get("console_ip") or None
            on_status(d.apply(ip, state, tid, cid))
        except Exception as e:
            log_rate_limited("polling_error", 30, "Polling failed (%s); retrying", type(e).__name__)
        stop.wait(max(2, int(cfg.get("poll_seconds", 5))))
    d.close()


def run_tray(cfg: dict, stop: threading.Event):
    import pystray
    from pystray import Menu, MenuItem

    icon_status = {"text": "Starting"}

    def open_log(icon, item):
        os.startfile(LOGFILE)

    def open_folder(icon, item):
        os.startfile(data_dir())

    def open_settings(icon, item):
        os.startfile(CONFIG)

    def set_ip(icon, item):
        if configure(cfg):
            icon.notify("Console address saved", APP_NAME)

    def find_now(icon, item):
        icon.notify("Searching your network…", APP_NAME)

        def work():
            hits = scan_lan()
            if hits:
                cfg["console_ip"] = hits[0]
                save_config(cfg)
                log.info("Found the console via manual network scan")
                icon.notify(f"Found {hits[0]}", APP_NAME)
            else:
                icon.notify("No console found", APP_NAME)

        threading.Thread(target=work, daemon=True).start()

    def toggle_autostart(icon, item):
        want = not autostart_enabled()
        if update_autostart_setting(cfg, want):
            log.info("Autostart %s", "enabled" if want else "disabled")
            icon.notify(f"Start with Windows {'on' if want else 'off'}", APP_NAME)
        else:
            icon.notify("Couldn't save the Start with Windows setting; check the log", APP_NAME)

    def quit_app(icon, item):
        stop.set()
        icon.stop()

    def on_status(text):
        icon_status["text"] = text
        try:
            icon.title = f"{APP_NAME}: {text}"[:120]
            icon.update_menu()
        except Exception:
            pass

    status_item = MenuItem(lambda item: f"Status: {icon_status['text']}", None, enabled=False)
    icon = pystray.Icon(APP_ID, tray_image(), APP_NAME, Menu(
        status_item,
        Menu.SEPARATOR,
        MenuItem("Change PS5 address…", set_ip),
        MenuItem("Diagnostics…", lambda icon, item: show_selftest(cfg)),
        MenuItem("Find my PS5 on the network", find_now),
        Menu.SEPARATOR,
        MenuItem("Open log", open_log),
        MenuItem("Open settings file", open_settings),
        MenuItem("Open data folder", open_folder),
        Menu.SEPARATOR,
        MenuItem("Start with Windows", toggle_autostart, checked=lambda item: autostart_enabled()),
        MenuItem("Quit", quit_app),
    ))

    thread = threading.Thread(target=worker, args=(cfg, on_status, stop), daemon=True)
    thread.start()
    icon.run()
    stop.set()
    thread.join(timeout=5)      # lets the worker clear your Discord status before exiting


def run_headless(cfg: dict, stop: threading.Event):
    def emit(text):
        log.info("Status: %s", text)
    try:
        worker(cfg, emit, stop)
    except KeyboardInterrupt:
        pass


def parse_args(argv: list[str]) -> dict:
    """Tiny hand-rolled parser: nothing may write to stdout under --noconsole."""
    opts = {"configure": False, "no_tray": False, "ip": None, "selftest": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-c", "--configure"):
            opts["configure"] = True
        elif a in ("--no-tray", "--headless"):
            opts["no_tray"] = True
        elif a in ("--selftest", "-t"):
            opts["selftest"] = True
        elif a in ("-i", "--ip") and i + 1 < len(argv):
            i += 1
            opts["ip"] = argv[i]
        elif a in ("-h", "--help"):
            if sys.stdout:
                print(__doc__)
            raise SystemExit(0)
        i += 1
    return opts


def main(argv: list[str] | None = None):
    opts = parse_args(list(sys.argv[1:] if argv is None else argv))
    setup_logging()
    cfg = load_config()

    if opts["selftest"]:
        selftest(cfg)                    # log only; the tray has the window version
        return

    if not acquire_single_instance():
        log.info("Already running; exiting")
        return

    if opts["ip"]:
        console_ip = parse_console_ip(opts["ip"])
        if console_ip is None:
            log.info("--ip requires a valid IPv4 address")
            return
        cfg["console_ip"] = console_ip

    if opts["configure"]:
        configure(cfg, first_run=not cfg.get("console_ip"))
        if not opts["no_tray"]:
            return
    elif not cfg.get("console_ip") and opts["no_tray"]:
        configure(cfg, first_run=True)

    log.info("%s starting (console address: %s)", APP_NAME, "configured" if cfg.get("console_ip") else "auto-detect")

    sync_autostart(bool(cfg.get("autostart")))     # install / repair the login entry

    stop = threading.Event()
    if opts["no_tray"]:
        run_headless(cfg, stop)
        return

    try:
        run_tray(cfg, stop)
    except Exception as e:
        log.info("No tray available (%s); running in the background", e)
        run_headless(cfg, stop)


if __name__ == "__main__":
    main()
