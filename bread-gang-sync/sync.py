#!/usr/bin/env python3
"""Bread Gang Plus -> NAS sync.

1. Opens the members-only page in headless Chromium, logging in to the Wix
   members area with email/password (a saved session is reused when possible).
2. Collects every Dropbox link on that page and on the blog posts it links to.
   On this site each episode is a post that links to a Dropbox *folder*.
3. Opens each new Dropbox folder (public, no Dropbox login) to list the video
   files inside it, then downloads each new file straight from Dropbox into a
   Plex-friendly "TV show" folder layout, remembering what it has done in
   /state/state.json.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import threading
import time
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


START_URL = env("START_URL", "https://www.breadgangplus.com.au/uncut")
SITE_EMAIL = env("SITE_EMAIL")
SITE_PASSWORD = env("SITE_PASSWORD")
SHOW_NAME = env("SHOW_NAME", "Bread Gang Uncut")
MEDIA_DIR = Path(env("MEDIA_DIR", "/media"))
STATE_DIR = Path(env("STATE_DIR", "/state"))
NAMING = env("NAMING", "sequential").lower()
SEASON = int(env("SEASON", "1") or 1)
PAGE_ORDER = env("PAGE_ORDER", "newest_first").lower()
FOLLOW_LINKS = env_bool("FOLLOW_LINKS", True)
MAX_DOWNLOADS = int(env("MAX_DOWNLOADS_PER_RUN", "0") or 0)
DRY_RUN = env_bool("DRY_RUN")
DEBUG_DUMP = env_bool("DEBUG_DUMP")
RECHECK_FOLDERS = env_bool("RECHECK_FOLDERS")
RESCAN_POSTS = env_bool("RESCAN_POSTS")
DOWNLOAD_CONNECTIONS = max(1, int(env("DOWNLOAD_CONNECTIONS", "8") or 8))
CHUNK_BYTES = max(1, int(env("CHUNK_MB", "32") or 32)) * 1024 * 1024
PUID = int(env("PUID", "0") or 0)
PGID = int(env("PGID", "0") or 0)
VIDEO_EXTS = tuple(x.strip().lower() for x in env("VIDEO_EXTS", ".mp4,.mov,.mkv,.m4v,.avi").split(",") if x.strip())

STATE_FILE = STATE_DIR / "state.json"
STORAGE_FILE = STATE_DIR / "storage.json"   # Playwright storage_state (cookies)
COOKIES_TXT = STATE_DIR / "cookies.txt"     # optional Netscape cookie export
DEBUG_DIR = STATE_DIR / "debug"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

DROPBOX_RE = re.compile(r"https?://(?:www\.)?(?:dl\.)?dropbox(?:usercontent)?\.com/[^\s\"'<>\\)]+", re.I)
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
def load_state() -> dict:
    state = {"items": {}, "folders": {}, "posts": {}, "episodes": {}, "next_episode": 1}
    if STATE_FILE.exists():
        with STATE_FILE.open() as f:
            state.update(json.load(f))
    return state


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    with tmp.open("w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    tmp.replace(STATE_FILE)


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
        raise SystemExit("The page asked for a login but SITE_EMAIL / SITE_PASSWORD are not set "
                         "(or drop a cookies.txt into the state folder; see README).")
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
        raise SystemExit(f"Login did not complete. Site said: {err or '(no message)'}. "
                         "Check SITE_EMAIL/SITE_PASSWORD, or use cookie login (README).")
    settle(page)
    LOG.info("Logged in; saving session to %s", STORAGE_FILE)
    page.context.storage_state(path=str(STORAGE_FILE))


# --------------------------------------------------------------------------
# Site scraping
# --------------------------------------------------------------------------
JS_EXTRACT = r"""
() => {
  const isDb = u => /(^|\/\/)(www\.|dl\.)?dropbox(usercontent)?\.com\//i.test(u || '');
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
    for _ in range(rounds):
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(600)
        btn = page.get_by_role("button", name=re.compile(r"load more|show more|see more|more posts", re.I))
        try:
            if btn.count() and btn.first.is_visible():
                btn.first.click()
                page.wait_for_timeout(1500)
        except Exception:
            pass
        height = page.evaluate("document.body.scrollHeight")
        if height == last_height:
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
        for m in DROPBOX_RE.finditer(html):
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


DROPBOX_LINK_SEL = 'a[href*="dropbox.com"]'
POST_CARD_SEL = 'a[href*="/post/"]'
EMPTY_POST_RECHECK_SECONDS = 24 * 3600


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
        # A post's title, date and Dropbox link are all present once the link
        # is attached; posts without a link (e.g. merch news) just time out.
        try:
            page.locator(DROPBOX_LINK_SEL).first.wait_for(state="attached", timeout=20000)
        except PWTimeout:
            pass

    if _visible(page, DIALOG_SEL) or _visible(page, FORM_SEL):
        do_login(page)
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        settle(page, idle_ms=10000)
        if login_dialog_visible(page, wait_ms=3000):
            raise SystemExit("Still seeing the login dialog after logging in.")

    if re.search(r"/(paywall|plans-pricing)", page.url):
        raise SystemExit(f"Redirected to {page.url}: the account does not seem to have an active plan.")


def link_records(data: dict, is_start: bool) -> list[dict]:
    """Turn raw extracted links into {url, title, quality, date} records."""
    page_title = (data["pageTitle"] or "").strip()
    page_date = parse_date(data["pageDate"])
    records = []
    for link in data["links"]:
        if not valid_dropbox_link(link["url"]):
            LOG.debug("Ignoring malformed Dropbox link %s", link["url"])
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
    key = normalize_dropbox(rec["url"])
    cur = found.get(key)
    if cur is None:
        found[key] = {"key": key, "url": rec["url"], "kind": dropbox_kind(rec["url"]),
                      "title": rec["title"], "quality": rec["quality"], "date": rec["date"], "source": source}
        return
    better = rec["quality"] > cur["quality"]
    if rec["date"] and (better or not cur["date"]):
        cur["date"] = rec["date"]
    if better:
        cur.update(title=rec["title"], quality=rec["quality"], source=source)


def scrape_site(page: Page, state: dict) -> list[dict]:
    """Return Dropbox links found on the site: {key, url, kind, title, date, source}, in discovery order.

    The feed page is read every run. Posts are read once and cached in
    state["posts"]; a cached post is only re-read when RESCAN_POSTS=1, or when
    it had no Dropbox link and was last read more than a day ago.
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

    now = datetime.now(timezone.utc)

    def needs_read(url: str) -> bool:
        cached = posts_cache.get(url)
        if RESCAN_POSTS or cached is None:
            return True
        if not cached.get("links"):
            age = (now - datetime.fromisoformat(cached["scanned_at"])).total_seconds()
            return age > EMPTY_POST_RECHECK_SECONDS
        return False

    to_read = [u for u in post_urls if needs_read(u)]
    LOG.info("Feed lists %d post(s): reading %d, %d from cache", len(post_urls), len(to_read), len(post_urls) - len(to_read))

    for url in post_urls:
        if url in to_read:
            open_site_page(page, url, is_start=False)
            pdata = extract_from_all_frames(page)
            dump_debug(page, urlparse(url).path, pdata)
            records = link_records(pdata, is_start=False)
            ptitle = sanitize(pdata["pageTitle"] or "")
            if not records and (not pdata["pageTitle"] or "bread gang plus" in ptitle.lower()):
                # Looks like the page hadn't rendered (generic site title, no
                # link): don't remember it, so the next run reads it again.
                LOG.warning("Post did not finish loading, will retry next run: %s", url)
                posts_cache.pop(url, None)
                continue
            posts_cache[url] = {"title": ptitle, "links": records,
                                "scanned_at": now.isoformat(timespec="seconds")}
        for rec in posts_cache.get(url, {}).get("links", []):
            merge_record(found, rec, url)

    files = sum(1 for f in found.values() if f["kind"] == "file")
    LOG.info("Found %d Dropbox link(s) in %.0fs: %d file(s), %d folder(s)",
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


def list_dropbox_folder(page: Page, url: str, depth: int = 0, seen: set | None = None) -> list[dict]:
    """Open a public Dropbox folder and return its video files: [{url, name}], recursing into subfolders."""
    seen = seen if seen is not None else set()
    key = normalize_dropbox(url)
    if key in seen or depth > 2:
        return []
    seen.add(key)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    rows_or_empty = page.locator('a[href*="/scl/fo/"]').or_(page.get_by_text(re.compile(r"this folder is empty", re.I)))
    try:
        rows_or_empty.first.wait_for(state="visible", timeout=25000)
    except PWTimeout:
        LOG.warning("Dropbox folder page did not render a file list: %s", url)
    page.wait_for_timeout(1500)
    data = page.evaluate(JS_DBX_LIST)

    files: list[dict] = []
    subfolders: list[str] = []
    for row in data["rows"]:
        href = row["href"]
        rkey = normalize_dropbox(href)
        if rkey in seen:
            continue
        name = row["text"]
        if is_video_name(name):
            files.append({"url": href, "name": name})
        elif Path(name).suffix.lower() in OTHER_FILE_EXTS:
            continue
        elif dropbox_kind(href) == "folder" and rkey.startswith(key.split("?")[0].rsplit("/", 1)[0]):
            subfolders.append(href)
    if data["empty"] and not files and not subfolders:
        LOG.info("Dropbox folder is empty (will check again next run): %s", url)
    for sub in subfolders:
        files.extend(list_dropbox_folder(page, sub, depth + 1, seen))
    return files


def resolve_folders(page: Page, links: list[dict], state: dict) -> list[dict]:
    """Expand folder links into file items. Folders whose files are all already
    downloaded are not re-opened unless RECHECK_FOLDERS=1."""
    # The same file can be reached from several links (an "archives" post
    # linking a parent folder that holds every episode's subfolder, or the feed
    # and the post carrying the same folder link with different query strings).
    # Keep one item per file, preferring the folder with the fewest files
    # (the most specific post), then the better title, then the first found.
    candidates: dict[str, tuple[tuple[int, int, int], dict]] = {}

    def offer(key: str, n_files: int, order: int, item: dict) -> None:
        rank = (n_files, -item.get("quality", 0), order)
        cur = candidates.get(key)
        if cur is None or rank < cur[0]:
            candidates[key] = (rank, item)

    for order, link in enumerate(links):
        if link["kind"] == "file":
            offer(link["key"], 1, order, link)
            continue
        known = state["folders"].get(link["key"])
        if known and not RECHECK_FOLDERS and known.get("file_keys") \
                and all(k in state["items"] for k in known["file_keys"]):
            continue  # nothing new to do for this folder
        LOG.info("Listing Dropbox folder for '%s'", link["title"])
        try:
            files = list_dropbox_folder(page, link["url"])
        except Exception as e:
            LOG.error("Could not list Dropbox folder for '%s': %s", link["title"], e)
            continue
        file_keys = []
        for f in files:
            fkey = normalize_dropbox(f["url"])
            file_keys.append(fkey)
            title = link["title"]
            if len(files) > 3:      # an archive dump: the file names are the titles
                title = sanitize(Path(f["name"]).stem)
            elif len(files) > 1:    # a multi-part episode
                title = sanitize(f"{title} - {Path(f['name']).stem}")
            offer(fkey, len(files), order, {**link, "key": fkey, "url": f["url"], "kind": "file", "title": title,
                                            "folder_key": link["key"], "remote_name": f["name"]})
        LOG.info("  %d video file(s): %s", len(files), ", ".join(f["name"] for f in files) or "-")
        state["folders"][link["key"]] = {
            "title": link["title"], "url": link["url"], "file_keys": file_keys,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    return [c[1] for c in sorted(candidates.values(), key=lambda c: c[0][2])]


# --------------------------------------------------------------------------
# Download side
# --------------------------------------------------------------------------
def target_path(item: dict, ext: str) -> Path:
    show = sanitize(SHOW_NAME)
    title = item["title"]
    if NAMING == "date" and item.get("date"):
        season_dir = f"Season {item['date'][:4]}"
        name = f"{show} - {item['date']} - {title}{ext}"
    else:
        ep = item["episode"]
        season_dir = f"Season {SEASON:02d}"
        name = f"{show} - s{SEASON:02d}e{ep:02d} - {title}{ext}"
    return MEDIA_DIR / show / season_dir / name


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
            progress.add(-written)
            if attempt == retries:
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
                    except Exception as ex:
                        error = error or ex
                        queue.clear()  # stop scheduling; let in-flight chunks finish
                if finished:
                    save_done()
                progress.maybe_log()
            if error:
                raise RuntimeError(f"{error} ({len(done)}/{n_chunks} chunks saved; will resume next run)")
        os.fsync(fd)
    finally:
        os.close(fd)
    chunks_file.unlink(missing_ok=True)


def download(item: dict) -> Path:
    url = direct_dropbox_url(item["url"])

    # Probe: learn the real filename, size and the final (redirected) URL.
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
    if remote_name.lower().endswith(".zip") and not item["url"].lower().split("?")[0].endswith(".zip"):
        raise RuntimeError("Link is a folder share, not a file (should have been listed first)")

    ext = Path(remote_name).suffix.lower() or ".mp4"
    dest = target_path(item, ext)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")

    if total:
        have = _bytes_already_done(part, total)
        free = shutil.disk_usage(dest.parent).free
        needed = total - have + 512 * 1024 * 1024  # keep a 512 MB margin
        if free < needed:
            raise RuntimeError(f"not enough disk space: need {needed/1e9:.1f} GB, {free/1e9:.1f} GB free")

    mode = f"{DOWNLOAD_CONNECTIONS} connections" if ranges and total and DOWNLOAD_CONNECTIONS > 1 else "1 connection"
    LOG.info("Downloading %s (%s, %s) -> %s", remote_name,
             f"{total/1e9:.2f} GB" if total else "size unknown", mode, dest)
    started = time.time()
    if ranges and total and DOWNLOAD_CONNECTIONS > 1:
        _download_parallel(url, part, total, dest.name)
    else:
        _download_single(url, part, total, dest.name)

    size = part.stat().st_size
    if total and size != total:
        raise RuntimeError(f"Incomplete download: got {size} of {total} bytes")
    part.replace(dest)
    chown(dest)
    for parent in (dest.parent, dest.parent.parent):
        chown(parent)
    secs = max(time.time() - started, 0.001)
    LOG.info("Done %s in %.0fs (%.0f MB/s)", dest.name, secs, size / secs / 1e6)
    return dest


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx_kwargs = dict(user_agent=UA, viewport={"width": 1280, "height": 900}, locale="en-AU")
        if STORAGE_FILE.exists():
            ctx_kwargs["storage_state"] = str(STORAGE_FILE)
        context = browser.new_context(**ctx_kwargs)
        if COOKIES_TXT.exists() and not STORAGE_FILE.exists():
            cookies = load_netscape_cookies(COOKIES_TXT)
            LOG.info("Importing %d cookie(s) from %s", len(cookies), COOKIES_TXT)
            context.add_cookies(cookies)
        page = context.new_page()
        try:
            links = scrape_site(page, state)
            context.storage_state(path=str(STORAGE_FILE))  # keep refreshed cookies
            items = resolve_folders(page, links, state)
        finally:
            browser.close()

    if not DRY_RUN:
        save_state(state)  # keep the post/folder scan even if a long download is interrupted

    new_items = [i for i in items if i["key"] not in state["items"]]
    # Oldest first, so episode numbers go up over time: by publish date where
    # known, then undated ones in page order (reversed if the page lists newest first).
    dated = sorted((i for i in new_items if i.get("date")), key=lambda i: i["date"])
    undated = [i for i in new_items if not i.get("date")]
    if PAGE_ORDER == "newest_first":
        undated.reverse()
    new_items = dated + undated
    LOG.info("%d new file(s) to download (%d already known)", len(new_items), len(items) - len(new_items))

    # Give each file its episode number once and keep it, so a failed or
    # interrupted download retries under the same name (and resumes its .part).
    episodes: dict = state.setdefault("episodes", {})
    for item in new_items:
        if item["key"] not in episodes:
            episodes[item["key"]] = state["next_episode"]
            state["next_episode"] += 1
        item["episode"] = episodes[item["key"]]
    if not DRY_RUN:
        save_state(state)

    failures = 0
    downloaded = 0
    attempts = 0
    for item in new_items:
        if DRY_RUN:
            ext = Path(item.get("remote_name", "")).suffix.lower() or ".mp4"
            LOG.info("[dry-run] would download: %s", target_path(item, ext).relative_to(MEDIA_DIR))
            continue
        if MAX_DOWNLOADS and attempts >= MAX_DOWNLOADS:
            LOG.info("MAX_DOWNLOADS_PER_RUN reached; the rest will be picked up next run")
            break
        attempts += 1
        try:
            dest = download(item)
        except Exception as e:
            failures += 1
            LOG.error("Failed %s: %s", item["title"], e)
            continue
        state["items"][item["key"]] = {
            "title": item["title"], "url": item["url"], "episode": item["episode"],
            "date": item.get("date"), "file": str(dest), "source": item["source"],
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        downloaded += 1
        save_state(state)

    if DRY_RUN:
        LOG.info("Dry run complete; nothing downloaded and no state saved")
    else:
        save_state(state)  # persists folder listings even when nothing new was downloaded
        LOG.info("Run complete: %d downloaded, %d failed", downloaded, failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
