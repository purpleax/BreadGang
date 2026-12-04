#!/usr/bin/env python3
"""Bread Gang Plus -> NAS sync.

1. Opens the members-only page in headless Chromium, logging in to the Wix
   members area with email/password (a saved session is reused when possible).
2. Collects every Dropbox and YouTube link on that page and on the blog posts
   it links to. On this site an episode is a post that links to a Dropbox
   folder, a Dropbox file, a YouTube video or a YouTube playlist.
3. Opens each new Dropbox folder (public, no Dropbox login) to list the video
   files inside it (zips included), and lists each YouTube playlist with
   yt-dlp. Keeps a catalog of every episode found, and downloads new ones
   (straight from Dropbox, or from YouTube with yt-dlp) into one flat folder,
   remembering what it has done in /state/state.json.

Used two ways: by app.py (the web UI, which runs scans and downloads as jobs)
and from the command line for one-off runs (RUN_ONCE=1, DRY_RUN=1).
"""
from __future__ import annotations

import base64
import copy
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import requests
from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

LOG = logging.getLogger("bgsync")


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_bool(name: str, default: bool = False) -> bool:
    v = env(name, "1" if default else "0").lower()
    return v in ("1", "true", "yes", "on")


class SyncError(RuntimeError):
    """A problem the user has to fix (login, plan, settings); shown in the UI."""


class Cancelled(Exception):
    """The user pressed Stop."""


MEDIA_DIR = Path(env("MEDIA_DIR", "/media"))    # the download folder, mounted from DOWNLOAD_PATH
STATE_DIR = Path(env("STATE_DIR", "/state"))
DRY_RUN = env_bool("DRY_RUN")                   # command-line runs only
PAGE_ORDER = env("PAGE_ORDER", "newest_first").lower()

# Every option the web UI can change. A value comes from, in rising order of
# priority: the default here, the environment (.env), then settings.json in
# the state folder, which the UI writes.
SETTINGS_SCHEMA: list[dict] = [
    dict(key="SITE_EMAIL", type="str", default="", group="Login", label="Bread Gang Plus email"),
    dict(key="SITE_PASSWORD", type="str", default="", group="Login", label="Bread Gang Plus password", secret=True,
         help="Leave blank to keep the saved password."),
    dict(key="START_URL", type="str", default="https://www.breadgangplus.com.au/uncut", group="Login",
         label="Episodes page"),
    dict(key="SCHEDULE_MODE", type="choice", default="interval", group="Schedule", label="Check for new episodes",
         choices=[["interval", "Every few hours"], ["daily", "At set times each day"], ["off", "Only when I press Check now"]]),
    dict(key="INTERVAL_HOURS", type="float", default=6, group="Schedule", label="Hours between checks", min=0.25, max=168),
    dict(key="DAILY_TIMES", type="str", default="06:00", group="Schedule", label="Times of day",
         help="24-hour times, comma separated, e.g. 06:00, 18:30"),
    dict(key="TZ", type="str", default="UTC", group="Schedule", label="Time zone",
         help="For the times above and for turning Dropbox times into dates, e.g. Australia/Brisbane"),
    dict(key="AUTO_DOWNLOAD", type="bool", default=True, group="Schedule", label="Download new episodes automatically",
         help="Off: checks only list new episodes here for you to pick."),
    dict(key="MAX_DOWNLOADS_PER_RUN", type="int", default=0, group="Schedule", label="Most downloads per check",
         min=0, help="0 = no limit. Useful to spread out the first big backfill."),
    dict(key="DOWNLOAD_SUBFOLDER", type="str", default="", group="Files", label="Subfolder",
         help="Optional folder inside the download folder. Blank saves straight into it."),
    dict(key="FILENAME_TEMPLATE", type="str", default="{year}-{month}-{day}-{show} - {title}", group="Files",
         label="File name", help="Fields: {year} {month} {day} {date} {show} {title}. The date is the post's publish date."),
    dict(key="DATE_SOURCE", type="choice", default="dropbox", group="Files", label="Episode date",
         choices=[["dropbox", "When the video was added to Dropbox or YouTube"],
                  ["post", "When the post was published"]],
         help="The Archives post (and reposts) went up long after their videos, so the Dropbox date "
              "is the real one. Falls back to the post date if Dropbox or YouTube shows none."),
    dict(key="SHOW_NAME", type="str", default="Bread Gang Uncut", group="Files", label="Show name",
         help="Used for {show} in the file name."),
    dict(key="VIDEO_EXTS", type="str", default=".mp4,.mov,.mkv,.m4v,.avi", group="Files", label="Video file types"),
    dict(key="PUID", type="int", default=0, group="Files", label="File owner user ID", min=0,
         help="0 = leave as root. Match your NAS media user (id -u)."),
    dict(key="PGID", type="int", default=0, group="Files", label="File owner group ID", min=0),
    dict(key="DOWNLOAD_CONNECTIONS", type="int", default=8, group="Downloads", label="Connections per download",
         min=1, max=32, help="Dropbox caps each connection at about 10 MB/s; more connections go faster."),
    dict(key="CHUNK_MB", type="int", default=32, group="Downloads", label="Piece size (MB)", min=1, max=1024),
    dict(key="FOLLOW_LINKS", type="bool", default=True, group="Advanced", label="Open each post to find its link"),
    dict(key="RECHECK_FOLDERS", type="bool", default=False, group="Advanced",
         label="Re-open finished Dropbox folders on every check",
         help="YouTube playlists are always listed again."),
    dict(key="RESCAN_POSTS", type="bool", default=False, group="Advanced",
         label="Re-read every post on every check",
         help="Normally a post is read on each check for its first two weeks, then left alone."),
    dict(key="DEBUG_DUMP", type="bool", default=False, group="Advanced",
         label="Save page dumps for troubleshooting", help="Written to state/debug."),
]
SETTINGS_FILE = STATE_DIR / "settings.json"
_SCHEMA = {f["key"]: f for f in SETTINGS_SCHEMA}


def _coerce(field: dict, value):
    t = field["type"]
    if t == "bool":
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    if t == "int":
        return int(float(value))
    if t == "float":
        return float(value)
    return str(value).strip()


def load_settings() -> dict:
    values = {f["key"]: f["default"] for f in SETTINGS_SCHEMA}
    for f in SETTINGS_SCHEMA:
        if os.environ.get(f["key"], "").strip():
            try:
                values[f["key"]] = _coerce(f, os.environ[f["key"]])
            except ValueError:
                pass
    if not os.environ.get("INTERVAL_HOURS") and env("INTERVAL_SECONDS"):  # older .env files
        try:
            values["INTERVAL_HOURS"] = int(env("INTERVAL_SECONDS")) / 3600
        except ValueError:
            pass
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text())
            for k, v in saved.items():
                if k in _SCHEMA:
                    values[k] = _coerce(_SCHEMA[k], v)
        except Exception as e:
            LOG.error("Could not read %s (%s); using defaults and .env", SETTINGS_FILE, e)
    return values


def parse_daily_times(text: str) -> list[tuple[int, int]]:
    out = []
    for part in re.split(r"[,\s]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", part)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ValueError(f"'{part}' is not a time like 06:00")
        out.append((int(m.group(1)), int(m.group(2))))
    return sorted(set(out))


def validate_settings(values: dict) -> dict[str, str]:
    """Field -> problem, for values about to be saved."""
    errors: dict[str, str] = {}
    for f in SETTINGS_SCHEMA:
        k = f["key"]
        try:
            v = _coerce(f, values.get(k, f["default"]))
        except (TypeError, ValueError):
            errors[k] = "Not a valid number"
            continue
        if f["type"] in ("int", "float"):
            if "min" in f and v < f["min"]:
                errors[k] = f"Must be at least {f['min']}"
            elif "max" in f and v > f["max"]:
                errors[k] = f"Must be at most {f['max']}"
        if f["type"] == "choice" and v not in [c[0] for c in f["choices"]]:
            errors[k] = "Pick one of the options"
    tpl = str(values.get("FILENAME_TEMPLATE", ""))
    try:
        sample = tpl.format(year="2026", month="04", day="29", date="2026-04-29", show="Show", title="Title")
        if "{title}" not in tpl:
            errors["FILENAME_TEMPLATE"] = "Must include {title}, or every episode gets the same name"
        elif "/" in sample or "\\" in sample:
            errors["FILENAME_TEMPLATE"] = "Can't contain / or \\ (use Subfolder for folders)"
    except (KeyError, IndexError, ValueError) as e:
        errors["FILENAME_TEMPLATE"] = f"Unknown field or bad braces: {e}"
    sub = str(values.get("DOWNLOAD_SUBFOLDER", "")).strip()
    if sub and (sub.startswith("/") or ".." in Path(sub).parts):
        errors["DOWNLOAD_SUBFOLDER"] = "Must be a folder name inside the download folder, without .."
    try:
        parse_daily_times(str(values.get("DAILY_TIMES", "")))
        if values.get("SCHEDULE_MODE") == "daily" and not parse_daily_times(str(values.get("DAILY_TIMES", ""))):
            errors["DAILY_TIMES"] = "Add at least one time"
    except ValueError as e:
        errors["DAILY_TIMES"] = str(e)
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(str(values.get("TZ", "UTC")).strip() or "UTC")
    except Exception:
        errors["TZ"] = "Unknown time zone; use a name like Australia/Brisbane"
    exts = [x.strip() for x in str(values.get("VIDEO_EXTS", "")).split(",") if x.strip()]
    if not exts or any(not x.startswith(".") for x in exts):
        errors["VIDEO_EXTS"] = "A comma-separated list like .mp4,.mkv"
    return errors


def save_settings(values: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    clean = {f["key"]: _coerce(f, values.get(f["key"], f["default"])) for f in SETTINGS_SCHEMA}
    tmp = SETTINGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean, indent=2))
    os.chmod(tmp, 0o600)  # holds the site password
    tmp.replace(SETTINGS_FILE)


def apply_settings(values: dict) -> None:
    """Make `values` the settings the engine uses. Call between jobs, not during one."""
    global START_URL, SITE_EMAIL, SITE_PASSWORD, SHOW_NAME, FOLLOW_LINKS, MAX_DOWNLOADS, DEBUG_DUMP
    global RECHECK_FOLDERS, RESCAN_POSTS, DOWNLOAD_CONNECTIONS, CHUNK_BYTES, PUID, PGID, VIDEO_EXTS
    global FILENAME_TEMPLATE, DOWNLOAD_SUBFOLDER, SETTINGS, DATE_SOURCE, TIMEZONE
    SETTINGS = dict(values)
    START_URL = values["START_URL"]
    SITE_EMAIL = values["SITE_EMAIL"]
    SITE_PASSWORD = values["SITE_PASSWORD"]
    SHOW_NAME = values["SHOW_NAME"]
    FOLLOW_LINKS = values["FOLLOW_LINKS"]
    MAX_DOWNLOADS = max(0, values["MAX_DOWNLOADS_PER_RUN"])
    DEBUG_DUMP = values["DEBUG_DUMP"]
    RECHECK_FOLDERS = values["RECHECK_FOLDERS"]
    RESCAN_POSTS = values["RESCAN_POSTS"]
    DOWNLOAD_CONNECTIONS = max(1, values["DOWNLOAD_CONNECTIONS"])
    CHUNK_BYTES = max(1, values["CHUNK_MB"]) * 1024 * 1024
    PUID = values["PUID"]
    PGID = values["PGID"]
    VIDEO_EXTS = tuple(x.strip().lower() for x in values["VIDEO_EXTS"].split(",") if x.strip())
    FILENAME_TEMPLATE = values["FILENAME_TEMPLATE"]
    DOWNLOAD_SUBFOLDER = values["DOWNLOAD_SUBFOLDER"].strip().strip("/")
    DATE_SOURCE = values["DATE_SOURCE"]
    from zoneinfo import ZoneInfo
    try:
        TIMEZONE = ZoneInfo(values["TZ"] or "UTC")
    except Exception:
        TIMEZONE = timezone.utc


apply_settings(load_settings())

STATE_FILE = STATE_DIR / "state.json"
STORAGE_FILE = STATE_DIR / "storage.json"   # Playwright storage_state (cookies)
COOKIES_TXT = STATE_DIR / "cookies.txt"     # optional Netscape cookie export
DEBUG_DIR = STATE_DIR / "debug"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

DROPBOX_RE = re.compile(r"https?://(?:www\.)?(?:dl\.)?dropbox(?:usercontent)?\.com/[^\s\"'<>\\)]+", re.I)
# A YouTube video or playlist link. Channel links (the site's footer has one)
# don't match; youtube_ref() works out which of the two a match is.
YOUTUBE_RE = re.compile(
    r"https?://(?:(?:www\.|m\.|music\.)?youtube(?:-nocookie)?\.com/"
    r"(?:watch\?|playlist\?|embed/|shorts/|live/|v/)|youtu\.be/)[^\s\"'<>\\)]+", re.I)
GENERIC_LINK_TEXT = re.compile(
    r"^(download|watch|click|here|link|dropbox|play|video|open|view|get|episode|full|uncut)?[\s!.:>-]*$"
    r"|^(download|watch|click|open|view) (now|here|video|episode|link)$"
    r"|^https?://",
    re.I,
)
FOLLOW_PATH_RE = re.compile(r"^/(post|posts|blog|uncut|episodes?|videos?)(/|$)", re.I)
OTHER_FILE_EXTS = (".zip", ".srt", ".vtt", ".jpg", ".jpeg", ".png", ".gif", ".pdf", ".mp3", ".txt", ".doc", ".docx")
EMOJI_RE = re.compile("[\U0001F000-\U0001FFFF☀-➿⬀-⯿️‍©®™〰〽]")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
# state.json holds:
#   catalog  every episode ever found: key -> {title, date, url, remote_name, ...}
#   items    the downloaded ones: key -> {file, files?, downloaded_at, ...}
#   ignored  keys the user chose to skip
#   errors   key -> {message, at} for the last failed download
#   posts / folders  scan caches, so later checks only open what's new
STATE_LOCK = threading.RLock()
STATE_VERSION = 0  # bumped on every save, so the UI knows when to refresh


def load_state() -> dict:
    state = {"items": {}, "folders": {}, "posts": {}, "catalog": {}, "ignored": [], "errors": {}}
    if STATE_FILE.exists():
        with STATE_FILE.open() as f:
            state.update(json.load(f))
    for old in ("episodes", "next_episode"):  # numbering from older versions
        state.pop(old, None)
    # Downloads recorded before the catalog existed.
    for key, rec in state["items"].items():
        state["catalog"].setdefault(key, {
            "key": key, "url": rec.get("url"), "title": rec.get("title"), "date": rec.get("date"),
            "source": rec.get("source"), "found_at": rec.get("downloaded_at")})
    return state


def save_state(state: dict) -> None:
    global STATE_VERSION
    with STATE_LOCK:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        with tmp.open("w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        tmp.replace(STATE_FILE)
        STATE_VERSION += 1


# --------------------------------------------------------------------------
# Live status, for the web UI
# --------------------------------------------------------------------------
STATUS_LOCK = threading.Lock()
STATUS: dict = {"phase": "idle", "message": "", "current": None}
CANCEL = threading.Event()


def set_status(**kw) -> None:
    with STATUS_LOCK:
        STATUS.update(kw)


def get_status() -> dict:
    with STATUS_LOCK:
        return copy.deepcopy(STATUS)


def check_cancel() -> None:
    if CANCEL.is_set():
        raise Cancelled()


def normalize_dropbox(url: str) -> str:
    """Stable key for a Dropbox link regardless of dl=/raw= style params."""
    p = urlparse(url.replace("&amp;", "&"))
    q = {k: v for k, v in parse_qsl(p.query)
         if k not in ("dl", "raw", "e", "st", "ref", "utm_source", "subfolder_nav_tracking")}
    host = p.netloc.lower().removeprefix("www.")
    return urlunparse(("https", host, p.path.rstrip("/"), "", urlencode(sorted(q.items())), ""))


def direct_dropbox_url(url: str) -> str:
    """Turn a share link into a direct-download link (dl=1)."""
    p = urlparse(url.replace("&amp;", "&"))
    q = {k: v for k, v in parse_qsl(p.query) if k not in ("raw", "dl", "subfolder_nav_tracking")}
    q["dl"] = "1"
    return urlunparse((p.scheme or "https", p.netloc, p.path, p.params, urlencode(q), ""))


def dropbox_kind(url: str) -> str:
    """'file' or 'folder'. Folder shares look like /scl/fo/<id>/<hash>[/Sub%20Folder];
    a file inside one looks like /scl/fo/<id>/<hash>/Name.mp4."""
    path = unquote(urlparse(url).path)
    if path.startswith("/scl/fi/") or path.startswith("/s/"):
        return "file"
    last = path.rstrip("/").rsplit("/", 1)[-1]
    return "file" if Path(last).suffix.lower() in VIDEO_EXTS + OTHER_FILE_EXTS else "folder"


def valid_dropbox_link(url: str) -> bool:
    """Reject truncated or malformed links (the raw-HTML fallback can catch
    partial URLs). New-style /scl/ links need <id>/<hash> and an rlkey."""
    p = urlparse(url)
    segs = [s for s in p.path.split("/") if s]
    if len(segs) >= 2 and segs[0] == "scl":
        return len(segs) >= 4 and "rlkey=" in p.query
    return len(segs) >= 2


_YT_ID = r"[A-Za-z0-9_-]{11}"


def youtube_ref(url: str) -> tuple[str, str] | None:
    """('video', id) or ('playlist', id) for a YouTube link, else None. A link
    to one video that also names the playlist it sits in counts as the video."""
    p = urlparse((url or "").replace("&amp;", "&"))
    host = p.netloc.lower().removeprefix("www.").removeprefix("m.").removeprefix("music.")
    q = dict(parse_qsl(p.query))
    segs = [x for x in p.path.split("/") if x]
    vid = ""
    if host == "youtu.be":
        vid = segs[0] if segs else ""
    elif host in ("youtube.com", "youtube-nocookie.com"):
        if segs[:1] == ["watch"]:
            vid = q.get("v", "")
        elif len(segs) >= 2 and segs[0] in ("embed", "shorts", "live", "v") and segs[1] != "videoseries":
            vid = segs[1]
    else:
        return None
    if re.fullmatch(_YT_ID, vid):
        return "video", vid
    plist = q.get("list", "")
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", plist) and (segs[:1] == ["playlist"] or segs[:2] == ["embed", "videoseries"]):
        return "playlist", plist
    return None


def youtube_url(kind: str, ident: str) -> str:
    return (f"https://www.youtube.com/watch?v={ident}" if kind == "video"
            else f"https://www.youtube.com/playlist?list={ident}")


def link_key(url: str) -> str:
    """Stable key for a Dropbox or YouTube link, however it was written."""
    yt = youtube_ref(url)
    return youtube_url(*yt) if yt else normalize_dropbox(url)


def link_kind(url: str) -> str:
    """'file' (one video) or 'folder' (a Dropbox folder or YouTube playlist to list)."""
    yt = youtube_ref(url)
    if yt:
        return "file" if yt[0] == "video" else "folder"
    return dropbox_kind(url)


def valid_link(url: str) -> bool:
    if DROPBOX_RE.match(url):
        return valid_dropbox_link(url)
    return youtube_ref(url) is not None


def is_video_name(name: str) -> bool:
    return Path(name).suffix.lower() in VIDEO_EXTS


def sanitize(name: str, limit: int = 120) -> str:
    name = EMOJI_RE.sub("", name)
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .-")
    return name[:limit].rstrip(" .") or "Untitled"


def parse_content_disposition(value: str) -> str:
    m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", value)
    if m:
        return unquote(m.group(1)).strip()
    m = re.search(r'filename\s*=\s*"([^"]+)"', value) or re.search(r"filename\s*=\s*([^;]+)", value)
    return m.group(1).strip() if m else ""


def parse_date(text: str) -> str | None:
    """Best-effort YYYY-MM-DD from an ISO timestamp or a human date."""
    if not text:
        return None
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def chown(path: Path) -> None:
    if PUID or PGID:
        try:
            os.chown(path, PUID or -1, PGID or -1)
        except OSError as e:
            LOG.warning("chown %s failed: %s", path, e)


def load_netscape_cookies(path: Path) -> list[dict]:
    cookies = []
    for line in path.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, cpath, secure, expires, name, value = parts[:7]
        c = {"name": name, "value": value, "domain": domain, "path": cpath,
             "secure": secure.upper() == "TRUE", "httpOnly": False}
        try:
            exp = int(expires)
            if exp > 0:
                c["expires"] = exp
        except ValueError:
            pass
        cookies.append(c)
    return cookies


def settle(page: Page, idle_ms: int = 25000, extra_ms: int = 2000) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=idle_ms)
    except PWTimeout:
        pass
    page.wait_for_timeout(extra_ms)


# --------------------------------------------------------------------------
# Wix members login
# --------------------------------------------------------------------------
# Wix members dialog, as rendered on this site (Oct 2026):
#   <div role="dialog" data-testid="siteMembersDialogLayout">
#     <h2 data-testid="signUp.headline">Sign Up</h2>
#     <button data-testid="signUp.switchToSignUp" aria-label="Already a member? Log In">Log In</button>
#     <div data-testid="switchToEmailLink"><button aria-label="Sign up with email">…</button></div>
#   after switching to Log In the email button reads "Log in with Email" and
#   clicking it reveals <form data-testid="emailAuth"> with email + password inputs.
DIALOG_SEL = '[data-testid="siteMembersDialogLayout"]'
FORM_SEL = 'form[data-testid="emailAuth"]'


def _visible(page: Page, selector: str) -> bool:
    try:
        return page.locator(selector).first.is_visible()
    except Exception:
        return False


def login_dialog_visible(page: Page, wait_ms: int = 6000) -> bool:
    """The dialog pops up a few seconds after load, so give it a moment."""
    try:
        page.locator(f"{DIALOG_SEL}, {FORM_SEL}").first.wait_for(state="visible", timeout=wait_ms)
        return True
    except PWTimeout:
        return _visible(page, DIALOG_SEL) or _visible(page, FORM_SEL)


def open_email_login_form(page: Page) -> None:
    """From whatever view the members dialog opened on, get to the email/password form."""
    form = page.locator(FORM_SEL)
    if form.first.is_visible():
        return
    dialog = page.locator(DIALOG_SEL).first
    switch = dialog.get_by_role("button", name=re.compile(r"already a member|^\s*log\s*in\s*$", re.I))
    if switch.count() and switch.first.is_visible():
        switch.first.click()
        page.wait_for_timeout(1000)
    with_email = dialog.locator('[data-testid="switchToEmailLink"] button')
    if not with_email.count():
        with_email = dialog.get_by_role("button", name=re.compile(r"log ?in with email", re.I))
    if with_email.count() and with_email.first.is_visible():
        with_email.first.click()
    form.first.wait_for(state="visible", timeout=15000)


def do_login(page: Page) -> None:
    if not SITE_EMAIL or not SITE_PASSWORD:
        raise SyncError("The site asked for a login but no email/password is set. Add them under "
                        "Settings (or drop a cookies.txt into the state folder; see README).")
    LOG.info("Login dialog shown, logging in as %s", SITE_EMAIL)
    open_email_login_form(page)
    form = page.locator(FORM_SEL)
    form.locator('input[type="email"]').fill(SITE_EMAIL)
    form.locator('input[type="password"]').fill(SITE_PASSWORD)
    submit = form.get_by_role("button", name=re.compile(r"^\s*log\s*in\s*$", re.I))
    if submit.count():
        submit.first.click()
    else:
        form.locator('input[type="password"]').press("Enter")
    try:
        form.first.wait_for(state="hidden", timeout=30000)
    except PWTimeout:
        err = ""
        try:
            err = page.locator('[role="alert"], [class*="error"]').first.inner_text(timeout=1000)
        except Exception:
            pass
        raise SyncError(f"Login did not complete. Site said: {err or '(no message)'}. "
                         "Check the email and password in Settings, or use cookie login (README).")
    settle(page)
    LOG.info("Logged in; saving session to %s", STORAGE_FILE)
    page.context.storage_state(path=str(STORAGE_FILE))


# --------------------------------------------------------------------------
# Site scraping
# --------------------------------------------------------------------------
JS_EXTRACT = r"""
() => {
  const isDb = u => /(^|\/\/)((www\.|dl\.)?dropbox(usercontent)?\.com|(www\.|m\.|music\.)?youtube(-nocookie)?\.com|youtu\.be)\//i.test(u || '');
  const txt = el => (el && (el.innerText || el.textContent) || '').trim();
  const headingOf = el => {
    let node = el;
    while (node && node !== document.body) {
      let sib = node.previousElementSibling;
      while (sib) {
        const h = sib.matches('h1,h2,h3,h4,h5,h6') ? sib : sib.querySelector('h1,h2,h3,h4,h5,h6');
        const t = txt(h);
        if (t) return t;
        sib = sib.previousElementSibling;
      }
      node = node.parentElement;
    }
    return '';
  };
  const dateNear = el => {
    let node = el;
    for (let i = 0; i < 6 && node; i++, node = node.parentElement) {
      const t = node.querySelector('time[datetime]');
      if (t) return t.getAttribute('datetime');
    }
    return '';
  };
  const out = [];
  for (const a of document.querySelectorAll('a[href]')) {
    if (isDb(a.href)) out.push({url: a.href, text: txt(a) || (a.getAttribute('aria-label') || '').trim(), heading: headingOf(a), date: dateNear(a)});
  }
  for (const f of document.querySelectorAll('iframe[src]')) {
    if (isDb(f.src)) out.push({url: f.src, text: '', heading: headingOf(f), date: dateNear(f)});
  }
  for (const v of document.querySelectorAll('video[src], video source[src]')) {
    if (isDb(v.src)) out.push({url: v.src, text: '', heading: headingOf(v), date: dateNear(v)});
  }
  const meta = n => { const m = document.querySelector(`meta[property="${n}"], meta[name="${n}"]`); return m ? m.content : ''; };
  return {
    links: out,
    pageTitle: meta('og:title') || txt(document.querySelector('h1')) || document.title,
    pageDate: meta('article:published_time') || (document.querySelector('time[datetime]') || {}).getAttribute?.('datetime') || '',
    sameSite: [...document.querySelectorAll('a[href]')].map(a => a.href).filter(h => { try { return new URL(h).host === location.host; } catch { return false; } }),
  };
}
"""


def expand_page(page: Page, rounds: int) -> None:
    """Scroll to the bottom and click any 'load more' buttons so lazy content renders."""
    last_height = -1
    stable = 0
    for _ in range(rounds):
        page.mouse.wheel(0, 4000)
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(800)
        btn = page.get_by_role("button", name=re.compile(r"load more|show more|see more|more posts", re.I))
        try:
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                page.wait_for_timeout(1500)
        except Exception:
            pass
        height = page.evaluate("document.body.scrollHeight")
        # Wix loads more posts as you scroll; wait for the height to hold for a
        # few rounds, since one slow batch would otherwise end the scroll early.
        stable = stable + 1 if height == last_height else 0
        if stable >= 3:
            break
        last_height = height
    page.evaluate("window.scrollTo(0, 0)")


def extract_from_all_frames(page: Page) -> dict:
    result = {"links": [], "pageTitle": "", "pageDate": "", "sameSite": []}
    for frame in page.frames:
        try:
            data = frame.evaluate(JS_EXTRACT)
        except Exception as e:  # cross-origin frames that refuse evaluation, detached frames...
            LOG.debug("frame %s skipped: %s", frame.url, e)
            continue
        if frame == page.main_frame:
            result["pageTitle"] = data["pageTitle"]
            result["pageDate"] = data["pageDate"]
            result["sameSite"] = data["sameSite"]
        result["links"].extend(data["links"])
    # Regex fallback over raw HTML catches links inside scripts/JSON.
    for frame in page.frames:
        try:
            html = frame.content()
        except Exception:
            continue
        for m in list(DROPBOX_RE.finditer(html)) + list(YOUTUBE_RE.finditer(html)):
            result["links"].append({"url": m.group(0).replace("&amp;", "&"), "text": "", "heading": "", "date": ""})
    return result


def dump_debug(page: Page, tag: str, found: dict) -> None:
    if not DEBUG_DUMP:
        return
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    slug = sanitize(tag, 60).replace(" ", "_")
    (DEBUG_DIR / f"{slug}.html").write_text(page.content())
    try:
        page.screenshot(path=str(DEBUG_DIR / f"{slug}.png"), full_page=True)
    except Exception as e:
        LOG.warning("screenshot failed: %s", e)
    (DEBUG_DIR / f"{slug}.found.json").write_text(json.dumps(found, indent=2))
    LOG.info("Debug dump written to %s/%s.*", DEBUG_DIR, slug)


# A post's video link. The YouTube patterns leave out channel links, because
# the site's footer has one on every page.
VIDEO_LINK_SEL = ('a[href*="dropbox.com"], a[href*="youtube.com/watch"], a[href*="youtube.com/playlist"], '
                  'a[href*="youtube.com/live"], a[href*="youtube.com/shorts"], a[href*="youtu.be/"], '
                  'iframe[src*="youtube.com/embed"], iframe[src*="youtube-nocookie.com/embed"]')
POST_CARD_SEL = 'a[href*="/post/"]'
EMPTY_POST_RECHECK_SECONDS = 24 * 3600
# A post is read again on every check while it is this new: some are edited
# after they go up (the daily "Around the World" post gets each day's link
# added to it, and a link can arrive after "LINK COMING SOON").
RECENT_POST_DAYS = 14


def open_site_page(page: Page, url: str, is_start: bool) -> None:
    """Load a site page and wait only as long as needed, logging in if the
    members dialog appears."""
    LOG.info("Opening %s", url)
    page.goto(url, wait_until="domcontentloaded", timeout=90000)
    if is_start:
        # Logged in: post cards render. Logged out: the members dialog pops up
        # instead (the feed shows no posts behind it).
        try:
            page.locator(f"{DIALOG_SEL}, {POST_CARD_SEL}").first.wait_for(state="visible", timeout=30000)
        except PWTimeout:
            pass
        page.wait_for_timeout(1500)
    else:
        # A post's title, date and video link are all present once the link
        # is attached; posts without a link (e.g. merch news) just time out.
        try:
            page.locator(VIDEO_LINK_SEL).first.wait_for(state="attached", timeout=20000)
        except PWTimeout:
            pass

    if _visible(page, DIALOG_SEL) or _visible(page, FORM_SEL):
        do_login(page)
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        settle(page, idle_ms=10000)
        if login_dialog_visible(page, wait_ms=3000):
            raise SyncError("Still seeing the login dialog after logging in.")

    if re.search(r"/(paywall|plans-pricing)", page.url):
        raise SyncError(f"Redirected to {page.url}: the account does not seem to have an active plan.")


def link_records(data: dict, is_start: bool) -> list[dict]:
    """Turn raw extracted links into {url, title, quality, date} records."""
    page_title = (data["pageTitle"] or "").strip()
    page_date = parse_date(data["pageDate"])
    records = []
    for link in data["links"]:
        if not valid_link(link["url"]):
            LOG.debug("Ignoring malformed or unsupported link %s", link["url"])
            continue
        text = (link.get("text") or "").strip()
        heading = (link.get("heading") or "").strip()
        # Title quality: link text beats the post's title, which beats a nearby
        # heading, which beats the URL's last path segment. The feed page's raw
        # HTML contains the links too, so a link is often seen there first
        # with only the fallback.
        if text and not GENERIC_LINK_TEXT.match(text) and len(text) > 3:
            title, quality = text, 3
        elif not is_start and page_title:
            title, quality = page_title, 2
        elif heading:
            title, quality = heading, 1
        else:
            title, quality = unquote(Path(urlparse(link["url"]).path).name).replace("_", " "), 0
        records.append({
            "url": link["url"].replace("&amp;", "&"),
            "title": sanitize(title),
            "quality": quality,
            "date": parse_date(link.get("date") or "") or page_date,
        })
    return records


def merge_record(found: dict[str, dict], rec: dict, source: str) -> None:
    key = link_key(rec["url"])
    cur = found.get(key)
    if cur is None:
        found[key] = {"key": key, "url": rec["url"], "kind": link_kind(rec["url"]),
                      "title": rec["title"], "quality": rec["quality"], "date": rec["date"], "source": source}
        return
    better = rec["quality"] > cur["quality"]
    if rec["date"] and (better or not cur["date"]):
        cur["date"] = rec["date"]
    if better:
        cur.update(title=rec["title"], quality=rec["quality"], source=source)


def scrape_site(page: Page, state: dict) -> list[dict]:
    """Return Dropbox and YouTube links found on the site: {key, url, kind, title, date, source}, in discovery order.

    The feed page is read every run. Posts are cached in state["posts"]; a
    cached post is only re-read when RESCAN_POSTS=1, when it was published in
    the last RECENT_POST_DAYS days (new posts get edited), or when it had no
    video link and was last read more than a day ago.
    """
    posts_cache: dict = state.setdefault("posts", {})
    found: dict[str, dict] = {}
    start = urlparse(START_URL)
    started = time.time()

    open_site_page(page, START_URL, is_start=True)
    expand_page(page, rounds=30)
    data = extract_from_all_frames(page)
    dump_debug(page, start.path or "root", data)
    for rec in link_records(data, is_start=True):
        merge_record(found, rec, START_URL)

    post_urls: list[str] = []
    if FOLLOW_LINKS:
        for href in data["sameSite"]:
            p = urlparse(href)
            clean = urlunparse((p.scheme, p.netloc, p.path, "", "", ""))
            if (p.netloc == start.netloc and FOLLOW_PATH_RE.match(p.path)
                    and clean not in post_urls and clean.rstrip("/") != START_URL.rstrip("/")):
                post_urls.append(clean)

    # The feed loads lazily and doesn't always show its oldest posts (e.g. "The
    # Archives"), so keep every post seen on an earlier run in the scan too.
    in_feed = len(post_urls)
    for url in posts_cache:
        if url not in post_urls:
            post_urls.append(url)

    now = datetime.now(timezone.utc)

    def needs_read(url: str) -> bool:
        cached = posts_cache.get(url)
        if RESCAN_POSTS or cached is None:
            return True
        if "date" not in cached:  # read by a version that only looked for Dropbox links
            return True
        date = cached.get("date") or next((l["date"] for l in cached.get("links", []) if l.get("date")), None)
        if date and (now.date() - datetime.strptime(date, "%Y-%m-%d").date()).days <= RECENT_POST_DAYS:
            return True
        if not cached.get("links"):
            age = (now - datetime.fromisoformat(cached["scanned_at"])).total_seconds()
            return age > EMPTY_POST_RECHECK_SECONDS
        return False

    to_read = [u for u in post_urls if needs_read(u)]
    LOG.info("Feed lists %d post(s), %d known in all: reading %d, %d from cache",
             in_feed, len(post_urls), len(to_read), len(post_urls) - len(to_read))

    def read_post(url: str) -> None:
        check_cancel()
        set_status(message=f"Reading post {urlparse(url).path}")
        open_site_page(page, url, is_start=False)
        pdata = extract_from_all_frames(page)
        dump_debug(page, urlparse(url).path, pdata)
        records = link_records(pdata, is_start=False)
        ptitle = sanitize(pdata["pageTitle"] or "")
        if not records and (not pdata["pageTitle"] or "bread gang plus" in ptitle.lower()):
            # Looks like the page hadn't rendered (generic site title, no
            # link): don't remember it, so the next run reads it again.
            LOG.warning("Post did not finish loading, will retry next run: %s", url)
            if not posts_cache.get(url, {}).get("links"):  # keep what an earlier read found
                posts_cache.pop(url, None)
            return
        posts_cache[url] = {"title": ptitle, "links": records, "date": parse_date(pdata["pageDate"]),
                            "scanned_at": now.isoformat(timespec="seconds")}

    for url in post_urls:
        if url in to_read:
            read_post(url)
        for rec in posts_cache.get(url, {}).get("links", []):
            merge_record(found, rec, url)

    # A link seen only on the feed has no title. Its post was probably read
    # before its link had rendered (and so remembered as having none), so read
    # the posts without a link once more.
    if any(f["quality"] == 0 for f in found.values()):
        retry = [u for u in post_urls if not posts_cache.get(u, {}).get("links")]
        LOG.info("%d link(s) on the feed have no post yet: re-reading %d post(s) without a link",
                 sum(f["quality"] == 0 for f in found.values()), len(retry))
        for url in retry:
            read_post(url)
            for rec in posts_cache.get(url, {}).get("links", []):
                merge_record(found, rec, url)

    files = sum(1 for f in found.values() if f["kind"] == "file")
    LOG.info("Found %d video link(s) in %.0fs: %d single video(s), %d folder(s) or playlist(s)",
             len(found), time.time() - started, files, len(found) - files)
    return list(found.values())


# --------------------------------------------------------------------------
# Dropbox folder listing (public share pages, no Dropbox login)
# --------------------------------------------------------------------------
JS_DBX_LIST = r"""
() => {
  const rows = [];
  for (const a of document.querySelectorAll('a[href*="/scl/fo/"]')) {
    const t = (a.innerText || a.textContent || '').trim();
    if (t) rows.push({href: a.href, text: t});
  }
  return {rows, empty: /this folder is empty/i.test(document.body.innerText || '')};
}
"""

# Dropbox only renders the rows that are on screen (a long folder such as
# "The Archives" shows ~16 of its 45 entries), so scroll its list to load the rest.
JS_DBX_SCROLL = r"""
() => {
  let moved = false;
  for (const el of document.querySelectorAll('*')) {
    const oy = getComputedStyle(el).overflowY;
    if ((oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight + 20) {
      const before = el.scrollTop;
      el.scrollTop = before + el.clientHeight * 0.8;
      if (el.scrollTop !== before) moved = true;
    }
  }
  const y = window.scrollY;
  window.scrollBy(0, window.innerHeight * 0.8);
  return moved || window.scrollY !== y;
}
"""

# Folder names that say nothing about the episode ("UNCUT", "EXTENDED"); a file
# inside one is titled after the folder above it instead.
GENERIC_FOLDER_RE = re.compile(
    r"^(uncut|extended|uncensored|patreon|bread gang plus|bgp|videos?|episode|full)"
    r"([\s&+/:,-]+(and\s+)?(uncut|extended|uncensored|patreon|version|episode|scenes))*$", re.I)
MAX_FOLDER_DEPTH = 4


# The folder page embeds its listing as base64-encoded protobuf. Each entry
# is a message with the size in bytes in field 2, the file name in field 3
# and the time it was added or last modified, in Unix seconds, in field 8
# (what Dropbox shows as "Modified"). There is no schema to go by, so this
# only accepts entries that have a text name and a plausible timestamp, and
# the caller falls back to the post date when a file has none.
_B64_BLOB_RE = re.compile(r"[A-Za-z0-9+/_-]{200,}={0,2}")


def _pb_varint(b: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        c = b[i]
        i += 1
        result |= (c & 0x7F) << shift
        shift += 7
        if not c & 0x80:
            return result, i


def _pb_message(b: bytes) -> dict[int, list]:
    out: dict[int, list] = {}
    i = 0
    while i < len(b):
        key, i = _pb_varint(b, i)
        field, wire = key >> 3, key & 7
        if field == 0:
            raise ValueError("not protobuf")
        if wire == 0:
            v, i = _pb_varint(b, i)
        elif wire == 1:
            v, i = b[i:i + 8], i + 8
        elif wire == 5:
            v, i = b[i:i + 4], i + 4
        elif wire == 2:
            n, i = _pb_varint(b, i)
            v, i = b[i:i + n], i + n
            if i > len(b):
                raise ValueError("truncated")
        else:
            raise ValueError("bad wire type")
        out.setdefault(field, []).append(v)
    return out


def _pb_entries(b: bytes, found: dict[str, dict], depth: int = 0) -> None:
    try:
        m = _pb_message(b)
    except (ValueError, IndexError):
        return
    name, ts, size = (m.get(3) or [None])[0], (m.get(8) or [None])[0], (m.get(2) or [None])[0]
    if isinstance(name, bytes) and isinstance(ts, int) and 1_200_000_000 < ts < 2_000_000_000:
        try:
            found.setdefault(" ".join(name.decode("utf-8").split()),  # as the page shows it
                             {"ts": ts, "size": size if isinstance(size, int) and size > 0 else None})
        except UnicodeDecodeError:
            pass
    if depth < 8:
        for values in m.values():
            for v in values:
                if isinstance(v, bytes) and len(v) > 4:
                    _pb_entries(v, found, depth + 1)


def dropbox_file_info(html: str) -> dict[str, dict]:
    """File name (whitespace collapsed, as rendered) -> {ts: modified time in
    Unix seconds, size: bytes or None}, from a Dropbox folder page's HTML."""
    found: dict[str, dict] = {}
    for m in _B64_BLOB_RE.finditer(html):
        s = m.group(0).replace("-", "+").replace("_", "/")
        try:
            raw = base64.b64decode(s + "=" * (-len(s) % 4))
        except ValueError:
            continue
        _pb_entries(raw, found)
    return found


def _dbx_folder_path(url: str) -> tuple[str, list[str]]:
    """(share id, folder path inside the share) of a Dropbox folder link.
    Links look like /scl/fo/<share id>/<item hash>[/Sub Folder[/Nested]], and
    every entry in a share gets its own hash, so only the path tells a child
    folder apart from a breadcrumb link back to a parent."""
    segs = [unquote(x) for x in urlparse(url).path.split("/") if x]
    if len(segs) >= 4 and segs[0] == "scl" and segs[1] == "fo":
        return segs[2], segs[4:]
    return "", segs


def _is_child_folder(parent_url: str, url: str) -> bool:
    pid, ppath = _dbx_folder_path(parent_url)
    cid, cpath = _dbx_folder_path(url)
    return bool(pid) and pid == cid and len(cpath) == len(ppath) + 1 and cpath[:len(ppath)] == ppath


def _dbx_rows(page: Page) -> tuple[list[dict], bool]:
    """All rows of the open Dropbox folder page, scrolling until no new ones appear."""
    data = page.evaluate(JS_DBX_LIST)
    rows = {r["href"]: r for r in data["rows"]}
    quiet = 0
    for _ in range(200):
        if not page.evaluate(JS_DBX_SCROLL):
            break
        page.wait_for_timeout(600)
        before = len(rows)
        for r in page.evaluate(JS_DBX_LIST)["rows"]:
            rows.setdefault(r["href"], r)
        quiet = quiet + 1 if len(rows) == before else 0
        if quiet >= 3:
            break
    return list(rows.values()), data["empty"]


def list_dropbox_folder(page: Page, url: str, depth: int = 0, seen: set | None = None,
                        label: str = "") -> list[dict]:
    """Open a public Dropbox folder and return its video and zip files as
    [{url, name, folder}], recursing into subfolders. `folder` is the name of
    the nearest meaningful subfolder the file sits in ("" at the top level)."""
    seen = seen if seen is not None else set()
    key = normalize_dropbox(url)
    if key in seen:
        return []
    seen.add(key)
    response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        info = dropbox_file_info(response.text()) if response else {}
    except Exception as e:
        LOG.debug("Could not read file dates from %s: %s", url, e)
        info = {}
    rows_or_empty = page.locator('a[href*="/scl/fo/"]').or_(page.get_by_text(re.compile(r"this folder is empty", re.I)))
    try:
        rows_or_empty.first.wait_for(state="visible", timeout=25000)
    except PWTimeout:
        LOG.warning("Dropbox folder page did not render a file list: %s", url)
    page.wait_for_timeout(1500)
    rows, empty = _dbx_rows(page)

    files: list[dict] = []
    subfolders: list[tuple[str, str]] = []
    for row in rows:
        href = row["href"]
        rkey = normalize_dropbox(href)
        if rkey in seen:
            continue
        name = row["text"]
        if is_video_name(name) or Path(name).suffix.lower() == ".zip":
            meta = info.get(" ".join(name.split())) or {}
            files.append({"url": href, "name": name, "folder": label,
                          "modified_ts": meta.get("ts"), "size": meta.get("size")})
        elif Path(name).suffix.lower() in OTHER_FILE_EXTS:
            continue
        elif dropbox_kind(href) == "folder" and _is_child_folder(url, href):
            subfolders.append((href, name))
    if empty and not files and not subfolders:
        LOG.info("Dropbox folder is empty (will check again next run): %s", url)
    for sub, sub_name in subfolders:
        sub_label = label if GENERIC_FOLDER_RE.match(sub_name.strip()) else sub_name
        if depth + 1 > MAX_FOLDER_DEPTH:
            # Too deep to open: download the whole folder, which Dropbox serves as a zip.
            LOG.info("  folder nested too deep, will download it as a zip: %s", sub_name)
            files.append({"url": sub, "name": f"{sub_name}.zip", "folder": sub_label, "folder_zip": True})
        else:
            files.extend(list_dropbox_folder(page, sub, depth + 1, seen, sub_label))
    return files


# Bump when listings gain a field, so folders are opened once more to fill it
# in (1: file dates, 2: file sizes for duplicate detection, 3: each post's own
# title, now that a video linked from two posts has an entry for each).
LISTING_VERSION = 3


def folder_file_title(link: dict, name: str, folder: str | None, n_files: int) -> str:
    """Title for one video in a folder linked from a post."""
    if youtube_ref(link.get("url") or ""):  # a playlist: every video has its own title
        return sanitize(Path(name).stem)
    if n_files > 3:                 # an archive dump: one episode per file, titled by its folder
        return sanitize(folder or Path(name).stem)
    if not link.get("quality"):     # no title from the site, only the link's ID
        return sanitize(Path(name).stem)
    if n_files > 1:                 # a multi-part episode
        return sanitize(f"{link['title']} - {Path(name).stem}")
    return link["title"]


def resolve_folders(page: Page, links: list[dict], state: dict) -> list[dict]:
    """Expand folder links into file items. Folders whose files are all already
    downloaded, skipped or duplicates are not re-opened unless RECHECK_FOLDERS=1."""
    # The same file can be reached from several links; entries_per_post()
    # turns the offers for each file into one item per post.
    offers: dict[str, list[tuple[tuple[int, int, int], dict]]] = {}
    # Folders listed before file dates were read are opened once more for them.
    recheck = RECHECK_FOLDERS or state.get("listing_version", 0) < LISTING_VERSION

    def offer(key: str, n_files: int, order: int, item: dict) -> None:
        offers.setdefault(key, []).append(((n_files, -item.get("quality", 0), order), item))

    # A duplicate counts as done: its other copy is the one downloaded, so a
    # folder holding one (The Archives) would otherwise be re-opened forever.
    done = set(state["items"]) | set(state.get("ignored", [])) \
        | {k for k, c in state.get("catalog", {}).items() if c.get("duplicate_of")}
    finished = 0
    for order, link in enumerate(links):
        youtube = youtube_ref(link["url"]) is not None
        if link["kind"] == "file":
            if youtube:
                check_cancel()
                link = {**link, **youtube_video_fields(link["url"], state.get("catalog", {}).get(link["key"]))}
            offer(link["key"], 1, order, link)
            continue
        known = state["folders"].get(link["key"])
        # A playlist grows, and listing one is a single quick request.
        if known and not recheck and not youtube and known.get("file_keys") \
                and all(k in done for k in known["file_keys"]):
            # Nothing new to fetch, but the post may have been read properly
            # since (a better title), so pass its videos on from the catalog.
            finished += 1
            n = len(known["file_keys"])
            for fkey in known["file_keys"]:
                c = state.get("catalog", {}).get(fkey)
                if not c or not c.get("url"):
                    continue
                title = c.get("title") if n > 3 else \
                    folder_file_title(link, c.get("remote_name") or c.get("title", ""), None, n)
                offer(fkey, n, order, {**link, "key": fkey, "url": c["url"], "kind": "file", "title": title,
                                       "folder_key": link["key"], "remote_name": c.get("remote_name"),
                                       "modified_ts": c.get("modified_ts"), "size": c.get("size"),
                                       "folder_count": n, "folder_zip": c.get("folder_zip", False)})
            continue
        check_cancel()
        what = "YouTube playlist" if youtube else "Dropbox folder"
        LOG.info("Listing %s for '%s'", what, link["title"])
        set_status(message=f"Listing {what}: {link['title']}")
        try:
            files = list_youtube_playlist(link["url"], state.get("catalog", {})) if youtube \
                else list_dropbox_folder(page, link["url"])
        except Cancelled:
            raise
        except Exception as e:
            LOG.error("Could not list %s for '%s': %s", what, link["title"], e)
            continue
        file_keys = []
        for f in files:
            fkey = link_key(f["url"])
            file_keys.append(fkey)
            title = folder_file_title(link, f["name"], f.get("folder"), len(files))
            offer(fkey, len(files), order, {**link, "key": fkey, "url": f["url"], "kind": "file", "title": title,
                                            **({"quality": 3} if youtube else {}),
                                            "folder_key": link["key"], "remote_name": f["name"],
                                            "modified_ts": f.get("modified_ts"), "size": f.get("size"),
                                            "folder_count": len(files),
                                            "folder_zip": f.get("folder_zip", False)})
        LOG.info("  %d video file(s): %s", len(files), ", ".join(f["name"] for f in files) or "-")
        state["folders"][link["key"]] = {
            "title": link["title"], "url": link["url"], "file_keys": file_keys,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    if finished:
        LOG.info("Skipped listing %d Dropbox folder(s) whose videos are all downloaded", finished)
    return entries_per_post(offers)


def entries_per_post(offers: dict[str, list[tuple[tuple[int, int, int], dict]]]) -> list[dict]:
    """One item per post for each file, so the episode list shows every post
    in the feed. `offers` maps a file's key to (rank, item) pairs, one for
    each link that led to it; rank is (files in the folder, -title quality,
    discovery order), lower being better.

    Within one post the best-ranked link wins (the most specific folder). When
    several posts lead to the same file (a "Hall of Fame" post linking a video
    that is also in The Archives), the earliest post keeps the file's own key
    and each later post gets an entry of its own, keyed "<file key>#<post>"
    with alias_of = <file key>. mark_duplicates() then shows those as the same
    video instead of downloading it again."""
    out: list[tuple[int, dict]] = []
    feed = START_URL.rstrip("/")
    for key, pairs in offers.items():
        by_post: dict[str, tuple[tuple[int, int, int], dict]] = {}
        for rank, item in pairs:
            src = (item.get("source") or "").rstrip("/")
            if src not in by_post or rank < by_post[src][0]:
                by_post[src] = (rank, item)
        # A link seen only in the feed page's HTML belongs to one of the posts.
        posts = {s: v for s, v in by_post.items() if s != feed} or by_post
        ranked = sorted(posts.items(), key=lambda kv: (kv[1][1].get("date") or "9999", kv[1][0]))
        shared = {f: next((v[1][f] for _, v in ranked if v[1].get(f) is not None), None)
                  for f in ("remote_name", "modified_ts", "size", "folder_zip", "folder_count")}
        for n, (src, (rank, item)) in enumerate(ranked):
            item = {**item, **{f: v for f, v in shared.items() if item.get(f) is None and v is not None}}
            if n:
                slug = urlparse(src).path.rstrip("/").rsplit("/", 1)[-1] or "feed"
                item.update(key=f"{key}#{slug}", alias_of=key)
            out.append((rank[2], item))
    return [item for _, item in sorted(out, key=lambda x: x[0])]


# --------------------------------------------------------------------------
# YouTube (yt-dlp)
# --------------------------------------------------------------------------
# YouTube videos are saved as .mkv: the best quality is usually AV1 or VP9
# video with Opus audio, which .mp4 players handle badly.
YOUTUBE_EXT = ".mkv"


class _YtdlpLog:
    """Send yt-dlp's messages to the Activity log."""

    def debug(self, msg: str) -> None:
        LOG.debug("yt-dlp: %s", msg)

    info = debug

    def warning(self, msg: str) -> None:
        LOG.warning("yt-dlp: %s", msg)

    def error(self, msg: str) -> None:
        LOG.debug("yt-dlp: %s", msg)  # also raised, and logged by whoever catches it


def _ytdlp(**opts):
    import yt_dlp
    base: dict = {"quiet": True, "noprogress": True, "logger": _YtdlpLog(), "socket_timeout": 30,
                  "retries": 5, "fragment_retries": 5}
    # yt-dlp needs a JavaScript runtime for YouTube. Playwright ships a Node
    # binary, so the container needs nothing extra.
    try:
        import playwright
        node = Path(playwright.__file__).parent / "driver" / "node"
        if node.exists():
            base["js_runtimes"] = {"deno": {}, "node": {"path": str(node)}}
    except Exception:
        pass
    return yt_dlp.YoutubeDL({**base, **opts})


def youtube_video_fields(url: str, known: dict | None = None) -> dict:
    """Catalog fields for one YouTube video: its own title, when it went up and
    its size. Looked up once; `known` is its catalog entry, if it has one.
    Returns {} if YouTube won't show the video (private, or not out yet)."""
    if known and known.get("remote_name") and known.get("modified_ts"):
        return {"title": known.get("title") or sanitize(Path(known["remote_name"]).stem), "quality": 3,
                "remote_name": known["remote_name"], "modified_ts": known["modified_ts"],
                "size": known.get("size")}
    try:
        with _ytdlp(skip_download=True, noplaylist=True) as ydl:
            info = ydl.extract_info(youtube_url(*youtube_ref(url)), download=False)
    except Exception as e:
        LOG.warning("Could not read YouTube video %s: %s", url, e)
        return {}
    title = sanitize(info.get("title") or info["id"])
    out = {"title": title, "quality": 3, "remote_name": title + YOUTUBE_EXT}
    ts = info.get("release_timestamp") or info.get("timestamp")
    if ts:
        out["modified_ts"] = int(ts)
    if info.get("filesize_approx"):
        out["size"] = int(info["filesize_approx"])
    return out


def list_youtube_playlist(url: str, catalog: dict) -> list[dict]:
    """The videos of a YouTube playlist as [{url, name, folder, modified_ts, size}]."""
    with _ytdlp(skip_download=True, extract_flat="in_playlist") as ydl:
        info = ydl.extract_info(youtube_url(*youtube_ref(url)), download=False)
    files = []
    for e in info.get("entries") or []:
        if not e or not re.fullmatch(_YT_ID, e.get("id") or "") \
                or (e.get("title") or "") in ("[Private video]", "[Deleted video]"):
            continue
        check_cancel()
        vurl = youtube_url("video", e["id"])
        fields = youtube_video_fields(vurl, catalog.get(vurl))
        name = fields.get("remote_name") or sanitize(e.get("title") or e["id"]) + YOUTUBE_EXT
        files.append({"url": vurl, "name": name, "folder": "",
                      "modified_ts": fields.get("modified_ts"), "size": fields.get("size")})
    return files


def download_youtube(item: dict) -> list[Path]:
    """Download one YouTube video at its best quality. yt-dlp keeps its partial
    files next to the target as ".<video id>.*", so a stopped download resumes."""
    import yt_dlp
    kind, vid = youtube_ref(item["url"])
    dest = _free_name(target_path(item, YOUTUBE_EXT), item.get("taken", set()))
    dest.parent.mkdir(parents=True, exist_ok=True)
    if item.get("size"):
        free = shutil.disk_usage(dest.parent).free
        needed = 2 * item["size"] + 512 * 1024 * 1024  # the two streams, then the merged file
        if free < needed:
            raise RuntimeError(f"not enough disk space: need about {needed/1e9:.1f} GB, {free/1e9:.1f} GB free")

    def hook(d: dict) -> None:
        if CANCEL.is_set():
            raise yt_dlp.utils.DownloadCancelled("stopped")
        if d.get("status") == "downloading":
            set_status(current={"name": dest.name, "done": d.get("downloaded_bytes") or 0,
                                "total": d.get("total_bytes") or d.get("total_bytes_estimate") or 0,
                                "rate": d.get("speed") or 0})

    LOG.info("Downloading from YouTube: %s -> %s", item["title"], dest)
    started = time.time()
    try:
        with _ytdlp(format="bv*+ba/b", merge_output_format=YOUTUBE_EXT[1:], noplaylist=True,
                    paths={"home": str(dest.parent)}, outtmpl={"default": f".{vid}.%(ext)s"},
                    concurrent_fragment_downloads=DOWNLOAD_CONNECTIONS, progress_hooks=[hook],
                    postprocessors=[{"key": "FFmpegVideoRemuxer", "preferedformat": YOUTUBE_EXT[1:]}]) as ydl:
            info = ydl.extract_info(youtube_url(kind, vid), download=True)
    except yt_dlp.utils.DownloadCancelled:
        raise Cancelled()
    except yt_dlp.utils.DownloadError as e:
        if CANCEL.is_set():
            raise Cancelled()
        raise RuntimeError(re.sub(r"^ERROR:\s*", "", str(e)))
    done = [Path(d["filepath"]) for d in info.get("requested_downloads") or [] if d.get("filepath")]
    if not done or not done[0].exists():
        raise RuntimeError("yt-dlp finished without leaving a video file")
    final = dest.with_suffix(done[0].suffix) if done[0].suffix != dest.suffix else dest
    done[0].replace(final)
    for parent in (final.parent, final.parent.parent):
        chown(parent)
    chown(final)
    secs = max(time.time() - started, 0.001)
    LOG.info("Done %s in %.0fs (%.0f MB/s)", final.name, secs, final.stat().st_size / secs / 1e6)
    return [final]


# --------------------------------------------------------------------------
# Download side
# --------------------------------------------------------------------------
def output_dir() -> Path:
    return MEDIA_DIR / DOWNLOAD_SUBFOLDER if DOWNLOAD_SUBFOLDER else MEDIA_DIR


def episode_date(item: dict) -> str:
    """By DATE_SOURCE: the day the video was added to Dropbox, or the post's
    publish date; falling back to the other, then to the day it was found."""
    dropbox = (datetime.fromtimestamp(item["modified_ts"], TIMEZONE).strftime("%Y-%m-%d")
               if item.get("modified_ts") else None)
    post = item.get("date")
    first, second = (dropbox, post) if DATE_SOURCE == "dropbox" else (post, dropbox)
    return first or second or (item.get("found_at") or "")[:10] or datetime.now().strftime("%Y-%m-%d")


def file_stem(item: dict, part: int = 0, template: str | None = None, show: str | None = None) -> str:
    """File name without extension, from FILENAME_TEMPLATE. `part` > 0 adds
    " - ptN", for a zip that holds more than one video."""
    date = episode_date(item)
    y, m, d = (date.split("-") + ["", "", ""])[:3]
    title = item["title"] + (f" - pt{part}" if part else "")
    name = (template or FILENAME_TEMPLATE).format(year=y, month=m, day=d, date=date,
                                                  show=SHOW_NAME if show is None else show, title=title)
    return sanitize(name, limit=200)


def target_path(item: dict, ext: str, part: int = 0) -> Path:
    return output_dir() / f"{file_stem(item, part)}{ext}"


def _free_name(path: Path, taken: set[str]) -> Path:
    """`path`, or "name (2).ext" etc. if another episode's file has that name.
    A file there that no episode owns (e.g. one kept after a Reset) is replaced
    when the new download finishes."""
    n = 2
    candidate = path
    while str(candidate) in taken:
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


def item_files(rec: dict) -> list[str]:
    return rec.get("files") or ([rec["file"]] if rec.get("file") else [])


JUNK_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def _remove_if_empty(folder: Path) -> bool:
    """Delete a folder under MEDIA_DIR that holds nothing, or only Finder/Windows junk files."""
    if folder == MEDIA_DIR or MEDIA_DIR not in folder.parents or not folder.is_dir():
        return False
    entries = list(folder.iterdir())
    if any(e.name not in JUNK_FILES or e.is_dir() for e in entries):
        return False
    for e in entries:
        e.unlink()
    folder.rmdir()
    return True


def relocate_downloads(state: dict) -> int:
    """Rename downloaded files to match the current file name settings (also
    moves files from older versions' "Show/Season 01" folders). Returns how
    many files moved."""
    moved = 0
    with STATE_LOCK:
        records = list(state["items"].items())
    for key, rec in records:
        info = {**rec, **state["catalog"].get(key, {})}
        if not info.get("title"):
            continue
        files = item_files(rec)
        new_files = []
        for i, f in enumerate(files, 1):
            src = Path(f)
            want = target_path(info, src.suffix, part=i if len(files) > 1 else 0)
            if MEDIA_DIR not in src.parents:
                new_files.append(f)  # not in the download folder: never touch it
                continue
            if src != want and src.exists() and not want.exists():
                want.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(src, want)
                except OSError as e:
                    LOG.warning("Could not rename %s: %s", src.name, e)
                    new_files.append(f)
                    continue
                chown(want)
                LOG.info("Renamed %s -> %s", src.name, want.relative_to(MEDIA_DIR))
                moved += 1
                for parent in (src.parent, src.parent.parent):  # tidy emptied old folders
                    if not _remove_if_empty(parent):
                        break
                new_files.append(str(want))
            elif src != want and not src.exists() and want.exists():
                new_files.append(str(want))  # renamed earlier, but the state wasn't saved
            else:
                new_files.append(f)
        if new_files != files:
            with STATE_LOCK:
                rec["file"] = new_files[0]
                if len(new_files) > 1:
                    rec["files"] = new_files
    if moved:
        save_state(state)
    return moved


class _Progress:
    """Thread-safe byte counter with periodic log lines."""

    def __init__(self, name: str, total: int, already: int):
        self.name, self.total, self.done = name, total, already
        self.lock = threading.Lock()
        self.started = time.time()
        self.base = already
        self.last_log = self.started

    def add(self, n: int) -> None:
        with self.lock:
            self.done += n
            elapsed = max(time.time() - self.started, 0.001)
            set_status(current={"name": self.name, "done": self.done, "total": self.total,
                                "rate": (self.done - self.base) / elapsed})
        check_cancel()

    def maybe_log(self, every: float = 15.0) -> None:
        now = time.time()
        if now - self.last_log < every:
            return
        self.last_log = now
        rate = (self.done - self.base) / max(now - self.started, 0.001)
        LOG.info("  %s ... %.0f%% (%.0f MB/s)", self.name, self.done * 100 / self.total, rate / 1e6)


_thread_local = threading.local()


def _session() -> requests.Session:
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = UA
        _thread_local.session = s
    return s


def _fetch_chunk(url: str, fd: int, start: int, end: int, progress: _Progress, retries: int = 5) -> None:
    """Download bytes [start, end] into fd at the same offset, retrying on errors."""
    for attempt in range(1, retries + 1):
        written = 0
        try:
            with _session().get(url, headers={"Range": f"bytes={start}-{end}"},
                                stream=True, timeout=(30, 60)) as r:
                if r.status_code != 206:
                    raise RuntimeError(f"expected HTTP 206 for a range request, got {r.status_code}")
                pos = start
                for chunk in r.iter_content(chunk_size=1 << 20):
                    os.pwrite(fd, chunk, pos)
                    pos += len(chunk)
                    written += len(chunk)
                    progress.add(len(chunk))
            if pos != end + 1:
                raise RuntimeError(f"short read: got {pos - start} of {end - start + 1} bytes")
            return
        except Exception as e:
            with progress.lock:  # (not add(): that would re-raise Cancelled)
                progress.done -= written
            if isinstance(e, Cancelled) or CANCEL.is_set() or attempt == retries:
                raise
            LOG.warning("  chunk %d-%d failed (%s); retry %d/%d", start, end, e, attempt, retries - 1)
            time.sleep(2 * attempt)


def _download_single(url: str, part: Path, total: int, name: str) -> None:
    """Fallback when the server won't do range requests: one plain stream."""
    progress = _Progress(name, total or 1, 0)
    with _session().get(url, stream=True, timeout=(30, 120)) as r, part.open("wb") as f:
        r.raise_for_status()
        for chunk in r.iter_content(chunk_size=1 << 20):
            f.write(chunk)
            progress.add(len(chunk))
            if total:
                progress.maybe_log()


def _bytes_already_done(part: Path, total: int) -> int:
    """Bytes of a resumable download already on disk, per its .chunks file.
    (The .part file itself is preallocated at full size, so its size says nothing.)"""
    chunks_file = part.with_name(part.name + ".chunks")
    try:
        meta = json.loads(chunks_file.read_text())
        if meta.get("total") == total and meta.get("chunk") == CHUNK_BYTES:
            return sum(min(CHUNK_BYTES, total - i * CHUNK_BYTES) for i in meta.get("done", []))
    except Exception:
        pass
    return 0


def _download_parallel(url: str, part: Path, total: int, name: str) -> None:
    """Split the file into CHUNK_BYTES pieces fetched over DOWNLOAD_CONNECTIONS
    connections. Finished chunk numbers are kept in <file>.part.chunks so an
    interrupted download resumes where it stopped."""
    chunks_file = part.with_name(part.name + ".chunks")
    n_chunks = (total + CHUNK_BYTES - 1) // CHUNK_BYTES
    done: set[int] = set()
    if part.exists() and chunks_file.exists():
        try:
            meta = json.loads(chunks_file.read_text())
            if meta.get("total") == total and meta.get("chunk") == CHUNK_BYTES and part.stat().st_size == total:
                done = set(meta.get("done", []))
        except Exception:
            done = set()
    if done:
        LOG.info("Resuming %s: %d of %d chunks already done", name, len(done), n_chunks)

    def save_done() -> None:
        tmp = chunks_file.with_name(chunks_file.name + ".tmp")
        tmp.write_text(json.dumps({"total": total, "chunk": CHUNK_BYTES, "done": sorted(done)}))
        tmp.replace(chunks_file)

    already = sum(min(CHUNK_BYTES, total - i * CHUNK_BYTES) for i in done)
    progress = _Progress(name, total, already)
    fd = os.open(part, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if os.fstat(fd).st_size != total:
            os.ftruncate(fd, total)
        save_done()
        pending = [i for i in range(n_chunks) if i not in done]
        with ThreadPoolExecutor(max_workers=DOWNLOAD_CONNECTIONS) as pool:
            futures = {}
            queue = list(pending)
            error: Exception | None = None
            while queue or futures:
                while queue and len(futures) < DOWNLOAD_CONNECTIONS and error is None:
                    i = queue.pop(0)
                    s, e = i * CHUNK_BYTES, min((i + 1) * CHUNK_BYTES, total) - 1
                    futures[pool.submit(_fetch_chunk, url, fd, s, e, progress)] = i
                if not futures:
                    break
                finished, _ = wait(futures, timeout=5, return_when=FIRST_COMPLETED)
                for fut in finished:
                    i = futures.pop(fut)
                    try:
                        fut.result()
                        done.add(i)
                    except (Exception, Cancelled) as ex:
                        error = error or ex
                        queue.clear()  # stop scheduling; let in-flight chunks finish
                if finished:
                    save_done()
                progress.maybe_log()
            if isinstance(error, Cancelled) or CANCEL.is_set():
                save_done()
                raise Cancelled()
            if error:
                raise RuntimeError(f"{error} ({len(done)}/{n_chunks} chunks saved; will resume next time)")
        os.fsync(fd)
    finally:
        os.close(fd)
    chunks_file.unlink(missing_ok=True)


ZIP_MAGIC = b"PK\x03\x04"


def _looks_like_zip(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(4) == ZIP_MAGIC
    except OSError:
        return False


def unzip_episode(zpath: Path, item: dict) -> list[Path]:
    """Extract the video(s) from a downloaded zip into the season folder under
    the episode's name, then delete the zip. On failure the zip is kept, so the
    next run retries the unzip without downloading again."""
    try:
        zf = zipfile.ZipFile(zpath)
    except zipfile.BadZipFile as e:
        zpath.unlink(missing_ok=True)
        raise RuntimeError(f"{zpath.name} is not a readable zip ({e}); it will be downloaded again next run")
    out: list[Path] = []
    with zf:
        videos = sorted((m for m in zf.infolist()
                         if not m.is_dir() and is_video_name(m.filename)
                         and not m.filename.startswith("__MACOSX/")
                         and not Path(m.filename).name.startswith("._")),
                        key=lambda m: m.filename.lower())
        if not videos:
            names = ", ".join(m.filename for m in zf.infolist()[:10]) or "nothing"
            raise RuntimeError(f"{zpath.name} has no video files in it (it holds: {names}); "
                               "the zip is left in place for you to look at")
        need = sum(m.file_size for m in videos) + 512 * 1024 * 1024
        free = shutil.disk_usage(zpath.parent).free
        if free < need:
            raise RuntimeError(f"not enough disk space to unzip {zpath.name}: need {need/1e9:.1f} GB, "
                               f"{free/1e9:.1f} GB free; the zip is kept and the unzip is retried next run")
        for n, m in enumerate(videos, 1):
            dest = _free_name(target_path(item, Path(m.filename).suffix.lower(), part=n if len(videos) > 1 else 0),
                              item.get("taken", set()))
            tmp = dest.with_name(dest.name + ".part")
            LOG.info("Unzipping %s -> %s", m.filename, dest.name)
            progress = _Progress(dest.name, m.file_size or 1, 0)
            with zf.open(m) as src, tmp.open("wb") as dst:  # zipfile checks the CRC at the end
                while True:
                    buf = src.read(8 << 20)
                    if not buf:
                        break
                    dst.write(buf)
                    try:
                        progress.add(len(buf))
                    except Cancelled:
                        dst.close()
                        tmp.unlink(missing_ok=True)
                        raise
                    progress.maybe_log()
            tmp.replace(dest)
            chown(dest)
            out.append(dest)
    zpath.unlink()
    LOG.info("Unzipped %d video(s) from %s and deleted the zip", len(out), zpath.name)
    return out


def download(item: dict) -> list[Path]:
    """Download one item. Returns the video file(s) it produced: one, or
    several when it was a zip holding more than one video."""
    if youtube_ref(item["url"]):
        return download_youtube(item)
    url = direct_dropbox_url(item["url"])

    # Probe: learn the real filename, size, type and whether ranges work.
    with _session().get(url, stream=True, timeout=(30, 120), allow_redirects=True) as r:
        r.raise_for_status()
        ctype = r.headers.get("content-type", "")
        remote_name = parse_content_disposition(r.headers.get("content-disposition", "")) \
            or item.get("remote_name") or unquote(Path(urlparse(item["url"]).path).name)
        total = int(r.headers.get("content-length") or 0)
        ranges = r.headers.get("accept-ranges", "").lower() == "bytes"
    # Note: always request the share link (dl=1), never the URL it redirects
    # to. The redirect target is single-use and answers range requests with 403.
    if "text/html" in ctype:
        raise RuntimeError("Dropbox returned a web page instead of a file; the link may be dead or password-protected")

    # A .zip file, or a folder (Dropbox zips a folder on the fly; those zips
    # can't be fetched in pieces, so they come down over one connection).
    is_zip = remote_name.lower().endswith(".zip") or "zip" in ctype.lower() or bool(item.get("folder_zip"))
    ext = ".zip" if is_zip else (Path(remote_name).suffix.lower() or ".mp4")
    dest = target_path(item, ext)
    resumable = dest.with_name(dest.name + ".part").exists() or (is_zip and dest.exists())
    if not resumable:
        dest = _free_name(dest, item.get("taken", set()))  # another episode already has this name
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")

    if is_zip and dest.exists() and (not total or dest.stat().st_size == total):
        LOG.info("%s is already downloaded from an earlier run; unzipping it", dest.name)
    else:
        if total:
            have = _bytes_already_done(part, total)
            free = shutil.disk_usage(dest.parent).free
            # A zip needs room for itself and for what comes out of it.
            needed = (total - have) + (total if is_zip else 0) + 512 * 1024 * 1024
            if free < needed:
                raise RuntimeError(f"not enough disk space: need {needed/1e9:.1f} GB, {free/1e9:.1f} GB free")

        parallel = ranges and total and DOWNLOAD_CONNECTIONS > 1
        mode = f"{DOWNLOAD_CONNECTIONS} connections" if parallel else "1 connection"
        LOG.info("Downloading %s (%s, %s%s) -> %s", remote_name,
                 f"{total/1e9:.2f} GB" if total else "size unknown", mode,
                 ", will unzip" if is_zip else "", dest)
        started = time.time()
        if parallel:
            _download_parallel(url, part, total, dest.name)
        else:
            _download_single(url, part, total, dest.name)

        size = part.stat().st_size
        if total and size != total:
            raise RuntimeError(f"Incomplete download: got {size} of {total} bytes")
        part.replace(dest)
        secs = max(time.time() - started, 0.001)
        LOG.info("Done %s in %.0fs (%.0f MB/s)", dest.name, secs, size / secs / 1e6)

    for parent in (dest.parent, dest.parent.parent):
        chown(parent)
    if not is_zip and _looks_like_zip(dest):
        LOG.info("%s is actually a zip; unzipping it", dest.name)
        zpath = dest.with_suffix(".zip")
        dest.replace(zpath)
        dest, is_zip = zpath, True
    if is_zip:
        return unzip_episode(dest, item)
    chown(dest)
    return [dest]


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def _new_browser_context(p):
    browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx_kwargs = dict(user_agent=UA, viewport={"width": 1280, "height": 900}, locale="en-AU")
    if STORAGE_FILE.exists():
        ctx_kwargs["storage_state"] = str(STORAGE_FILE)
    context = browser.new_context(**ctx_kwargs)
    if COOKIES_TXT.exists() and not STORAGE_FILE.exists():
        cookies = load_netscape_cookies(COOKIES_TXT)
        LOG.info("Importing %d cookie(s) from %s", len(cookies), COOKIES_TXT)
        context.add_cookies(cookies)
    return browser, context


def reset_episodes(state: dict, keys: list[str], delete_files: bool) -> int:
    """Make episodes look never downloaded: forget the download, any failure
    and any skip. With delete_files, also delete their files (only ones inside
    the download folder) and any partial download. Returns how many were reset."""
    n = 0
    with STATE_LOCK:
        for key in keys:
            if key not in state["catalog"]:
                continue
            rec = state["items"].pop(key, None)
            state.get("errors", {}).pop(key, None)
            state["ignored"] = [k for k in state.get("ignored", []) if k != key]
            n += 1
            if not delete_files:
                continue
            paths = [Path(f) for f in item_files(rec)] if rec else []
            item = state["catalog"][key]
            for ext in {Path(item.get("remote_name") or "x.mp4").suffix.lower() or ".mp4", ".mp4", ".zip"}:
                base = target_path(item, ext)
                paths += [base.with_name(base.name + ".part"), base.with_name(base.name + ".part.chunks")]
                if ext == ".zip":
                    paths.append(base)
            yt = youtube_ref(item.get("url") or "")
            if yt and output_dir().is_dir():
                paths += list(output_dir().glob(f".{yt[1]}.*"))  # yt-dlp's partial files
            for f in paths:
                if MEDIA_DIR in f.parents and f.is_file():
                    f.unlink()
                    LOG.info("Deleted %s", f.relative_to(MEDIA_DIR))
    save_state(state)
    LOG.info("Reset %d episode(s)%s", n, " and deleted their files" if delete_files else "")
    return n


def mark_duplicates(state: dict) -> None:
    """Flag episodes that are the same Dropbox file reached through another
    post (same name, modified time and size; e.g. a "Hall of Fame" repost of
    an Archives episode). One copy of each is kept: the downloaded one if
    any, else the one from the post with the fewest videos (the dedicated
    post rather than The Archives), else the first found. The others get
    duplicate_of = <kept key> and are left out of automatic downloads."""
    with STATE_LOCK:
        groups: dict[tuple, list[dict]] = {}
        catalog = state["catalog"]
        for c in catalog.values():
            if c.get("alias_of") in catalog:
                # Another post's link to the very same file: a duplicate of
                # it, unless this is the copy that was downloaded.
                if c["key"] in state["items"] and c["alias_of"] not in state["items"]:
                    c.pop("duplicate_of", None)
                else:
                    c["duplicate_of"] = c["alias_of"]
            elif c.get("remote_name") and c.get("modified_ts") and c.get("size"):
                sig = (" ".join(c["remote_name"].lower().split()), c["modified_ts"], c["size"])
                groups.setdefault(sig, []).append(c)
            else:
                c.pop("duplicate_of", None)
        for group in groups.values():
            group.sort(key=lambda c: (c["key"] not in state["items"], c.get("folder_count") or 999,
                                      c.get("found_at") or "", c["key"]))
            keep = group[0]
            keep.pop("duplicate_of", None)
            for c in group[1:]:
                if c.get("duplicate_of") != keep["key"]:
                    LOG.info("'%s' is the same video as '%s'; only one will be downloaded",
                             c.get("title"), keep.get("title"))
                c["duplicate_of"] = keep["key"]


def pending_keys(state: dict) -> list[str]:
    """Episodes not downloaded, not skipped and not duplicates, oldest first."""
    with STATE_LOCK:
        ignored = set(state.get("ignored", []))
        cat = [c for k, c in state["catalog"].items()
               if k not in state["items"] and k not in ignored and not c.get("duplicate_of")]
    cat.sort(key=lambda c: (episode_date(c), c.get("order", 0), c.get("title", "")))
    return [c["key"] for c in cat]


def run_scan(state: dict) -> list[str]:
    """Check the site and update the catalog. Returns the new episodes' keys."""
    set_status(phase="scanning", message="Opening the site", current=None)
    with STATE_LOCK:
        work = copy.deepcopy(state)  # the scan updates its caches on a copy
    with sync_playwright() as p:
        browser, context = _new_browser_context(p)
        page = context.new_page()
        try:
            links = scrape_site(page, work)
            context.storage_state(path=str(STORAGE_FILE))  # keep refreshed cookies
            set_status(message="Listing Dropbox folders")
            items = resolve_folders(page, links, work)
        finally:
            browser.close()

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Number undated episodes in page order (oldest first) so they sort sensibly.
    undated = [i for i in items if not i.get("date")]
    if PAGE_ORDER == "newest_first":
        undated.reverse()
    order = {i["key"]: n for n, i in enumerate(undated)}
    added = 0
    with STATE_LOCK:
        state["posts"], state["folders"] = work["posts"], work["folders"]
        for it in items:
            entry = state["catalog"].get(it["key"])
            if entry is None:
                entry = state["catalog"][it["key"]] = {"key": it["key"], "found_at": now}
                added += 1
            # Keep a title read from the site over a fallback (the Dropbox
            # file name) from a check where the post couldn't be read.
            quality = it.get("quality", 0)
            if quality >= entry.get("title_quality", 0) and it.get("title"):
                entry["title"], entry["title_quality"] = it["title"], quality
            for k in ("url", "date", "remote_name", "folder_zip", "source", "modified_ts",
                      "size", "folder_count", "alias_of"):
                if it.get(k) is not None:
                    entry[k] = it[k]
            if it["key"] in order:
                entry["order"] = order[it["key"]]
        state["last_scan_at"] = now
        state.pop("file_dates_read", None)
        state["listing_version"] = LISTING_VERSION
        mark_duplicates(state)
    if not DRY_RUN:
        save_state(state)
        relocate_downloads(state)  # dates or titles may have changed
    new = pending_keys(state)
    LOG.info("Check finished: %d episode(s) in the list, %d not seen before, %d waiting to download",
             len(state["catalog"]), added, len(new))
    return new


def download_one(state: dict, key: str) -> bool:
    with STATE_LOCK:
        item = dict(state["catalog"][key])
        item["taken"] = {f for k, rec in state["items"].items() if k != key for f in item_files(rec)}
    set_status(phase="downloading", message=item["title"], current=None, current_key=key)
    try:
        files = download(item)
    except Cancelled:
        LOG.info("Stopped %s", item["title"])
        raise
    except Exception as e:
        LOG.error("Failed %s: %s", item["title"], e)
        with STATE_LOCK:
            state.setdefault("errors", {})[key] = {
                "message": str(e), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        save_state(state)
        return False
    finally:
        set_status(current=None, current_key=None)
    with STATE_LOCK:
        state["items"][key] = {
            "title": item["title"], "url": item["url"], "date": item.get("date"),
            "file": str(files[0]), "source": item.get("source"),
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **({"files": [str(f) for f in files]} if len(files) > 1 else {}),
        }
        state.get("errors", {}).pop(key, None)
    save_state(state)
    return True


def download_keys(state: dict, keys: list[str], limit: int = 0) -> tuple[int, int]:
    """Download these episodes in order. Returns (downloaded, failed)."""
    ok = failed = 0
    for n, key in enumerate(keys):
        if limit and n >= limit:
            LOG.info("Reached the per-check download limit (%d); the rest wait for the next check", limit)
            break
        check_cancel()
        if download_one(state, key):
            ok += 1
        else:
            failed += 1
    return ok, failed


def main() -> int:
    """Command-line run: one check, then download what's new (or list it with DRY_RUN=1)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    if not DRY_RUN:
        relocate_downloads(state)
    try:
        new = run_scan(state)
    except SyncError as e:
        LOG.error("%s", e)
        return 2
    if DRY_RUN:
        for key in new:
            item = state["catalog"][key]
            ext = Path(item.get("remote_name") or "").suffix.lower() or ".mp4"
            zipped = ext == ".zip" or item.get("folder_zip")
            LOG.info("[dry-run] would download%s: %s", " and unzip" if zipped else "",
                     target_path(item, ".mp4" if zipped else ext).relative_to(MEDIA_DIR))
        LOG.info("Dry run complete; nothing downloaded and no state saved")
        return 0
    ok, failed = download_keys(state, new, limit=MAX_DOWNLOADS)
    LOG.info("Run complete: %d downloaded, %d failed", ok, failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
