#!/usr/bin/env python3
"""Web UI for bread-gang-sync.

Serves a single page (static/index.html) plus a small JSON API, runs scans and
downloads one at a time on a worker thread, and starts scheduled checks.
"""
from __future__ import annotations

import collections
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, request, send_from_directory

import sync

LOG = logging.getLogger("bgsync")
STATIC = Path(__file__).with_name("static")
WEB_USERNAME = os.environ.get("WEB_USERNAME", "admin").strip() or "admin"
WEB_PASSWORD = os.environ.get("WEB_PASSWORD", "").strip()


# --------------------------------------------------------------------------
# Log capture for the Activity tab
# --------------------------------------------------------------------------
class _Buffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: collections.deque = collections.deque(maxlen=2000)
        self.seq = 0
        self.buf_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        with self.buf_lock:
            self.seq += 1
            self.lines.append({"seq": self.seq, "t": record.created, "level": record.levelname,
                               "msg": record.getMessage()})

    def since(self, seq: int) -> list[dict]:
        with self.buf_lock:
            return [line for line in self.lines if line["seq"] > seq]


LOG_BUFFER = _Buffer()


# --------------------------------------------------------------------------
# Jobs and schedule
# --------------------------------------------------------------------------
class Engine:
    """Owns the state and runs one job at a time: a check ("scan"), a list of
    downloads, or a rename pass after the file name settings change."""

    def __init__(self) -> None:
        self.state = sync.load_state()
        self.settings = sync.load_settings()
        self.jobs: collections.deque = collections.deque()
        self.cv = threading.Condition()
        self.current: dict | None = None
        self.started_at = datetime.now(timezone.utc)
        self.last_attempt: datetime | None = None
        self.last_error = ""
        threading.Thread(target=self._worker, name="worker", daemon=True).start()
        threading.Thread(target=self._scheduler, name="scheduler", daemon=True).start()
        self.enqueue("relocate")

    # ---- queue -------------------------------------------------------------
    def queued_keys(self) -> list[str]:
        with self.cv:
            keys = list(self.current.get("keys", [])) if self.current else []
            for j in self.jobs:
                keys.extend(j.get("keys", []))
        return keys

    def enqueue(self, kind: str, keys: list[str] | None = None, auto: bool = False) -> bool:
        with self.cv:
            if kind in ("scan", "relocate"):
                if any(j["kind"] == kind for j in self.jobs):
                    return False
                if kind == "scan" and self.current and self.current["kind"] == "scan":
                    return False
                self.jobs.append({"kind": kind, "auto": auto})
            else:
                busy = set(self.current.get("keys", [])) if self.current else set()
                for j in self.jobs:
                    busy.update(j.get("keys", []))
                keys = [k for k in (keys or []) if k not in busy]
                if not keys:
                    return False
                self.jobs.append({"kind": "download", "keys": keys})
            self.cv.notify()
            return True

    def cancel(self) -> None:
        with self.cv:
            self.jobs = collections.deque(j for j in self.jobs if j["kind"] == "relocate")
            if self.current:
                sync.CANCEL.set()

    def _worker(self) -> None:
        while True:
            with self.cv:
                while not self.jobs:
                    self.cv.wait()
                job = self.jobs.popleft()
                self.current = job
            sync.CANCEL.clear()
            sync.apply_settings(self.settings)  # settings saved mid-job apply from the next job
            try:
                if job["kind"] == "relocate":
                    sync.set_status(phase="renaming", message="Matching file names to the settings")
                    sync.relocate_downloads(self.state)
                elif job["kind"] == "scan":
                    self.last_attempt = datetime.now(timezone.utc)
                    new = sync.run_scan(self.state)
                    if job.get("auto") and new:
                        limit = sync.MAX_DOWNLOADS
                        picked = new[:limit] if limit else new
                        LOG.info("Auto-download: queueing %d episode(s)", len(picked))
                        self.enqueue("download", picked)
                else:
                    keys = job["keys"]
                    for n, key in enumerate(list(keys)):
                        sync.check_cancel()
                        with self.cv:
                            job["keys"] = keys[n:]
                        with sync.STATE_LOCK:
                            skip = key in self.state.get("ignored", []) or key in self.state["items"]
                        if not skip:
                            sync.download_one(self.state, key)
                self.last_error = ""
            except sync.Cancelled:
                LOG.info("Stopped by user")
            except sync.SyncError as e:
                self.last_error = str(e)
                LOG.error("%s", e)
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                LOG.exception("Job failed")
            finally:
                with self.cv:
                    self.current = None
                sync.set_status(phase="idle", message="", current=None, current_key=None)

    # ---- schedule ------------------------------------------------------------
    def next_run(self) -> datetime | None:
        s = self.settings
        mode = s["SCHEDULE_MODE"]
        if mode == "off":
            return None
        last_scan = self.state.get("last_scan_at")
        last = max([d for d in (self.last_attempt,
                                datetime.fromisoformat(last_scan) if last_scan else None) if d],
                   default=None)
        if mode == "interval":
            if last is None:
                return self.started_at
            return last + timedelta(hours=float(s["INTERVAL_HOURS"]))
        try:
            tz = ZoneInfo(s["TZ"] or "UTC")
            times = sync.parse_daily_times(s["DAILY_TIMES"])
        except Exception:
            return None
        if not times:
            return None
        after = max(d for d in (last, self.started_at) if d).astimezone(tz)
        for day in range(0, 3):
            date = (after + timedelta(days=day)).date()
            for h, m in times:
                t = datetime(date.year, date.month, date.day, h, m, tzinfo=tz)
                if t > after:
                    return t.astimezone(timezone.utc)
        return None

    def _scheduler(self) -> None:
        while True:
            time.sleep(15)
            try:
                due = self.next_run()
                if due and datetime.now(timezone.utc) >= due:
                    with self.cv:
                        busy = any(j["kind"] == "scan" for j in self.jobs) or \
                            (self.current is not None and self.current["kind"] == "scan")
                    if not busy:
                        LOG.info("Scheduled check starting")
                        self.last_attempt = datetime.now(timezone.utc)
                        self.enqueue("scan", auto=bool(self.settings["AUTO_DOWNLOAD"]))
            except Exception:
                LOG.exception("Scheduler error")

    # ---- views ---------------------------------------------------------------
    def episodes(self) -> list[dict]:
        status = sync.get_status()
        current_key = status.get("current_key")
        queued = set(self.queued_keys())
        out = []
        with sync.STATE_LOCK:
            ignored = set(self.state.get("ignored", []))
            errors = self.state.get("errors", {})
            for key, c in self.state["catalog"].items():
                rec = self.state["items"].get(key)
                files = sync.item_files(rec) if rec else []
                if key == current_key:
                    st = "downloading"
                elif rec:
                    st = "downloaded" if files and all(Path(f).exists() for f in files) else "missing"
                elif key in queued:
                    st = "queued"
                elif key in ignored:
                    st = "skipped"
                elif c.get("duplicate_of"):
                    st = "duplicate"
                elif key in errors:
                    st = "failed"
                else:
                    st = "new"
                out.append({
                    "key": key, "title": c.get("title") or "?", "date": c.get("date") or sync.episode_date(c),
                    "video_date": sync.episode_date(c),
                    "dated": bool(c.get("date")), "status": st, "source": c.get("source"),
                    "files": [Path(f).name for f in files],
                    "zip": bool(c.get("folder_zip") or (c.get("remote_name") or "").lower().endswith(".zip")),
                    "error": (errors.get(key) or {}).get("message", "") if st == "failed" else "",
                    "duplicate_of": (self.state["catalog"].get(c.get("duplicate_of")) or {}).get("title", "")
                    if st == "duplicate" else "",
                    "duplicate_downloaded": st == "duplicate" and c.get("duplicate_of") in self.state["items"],
                    "found_at": c.get("found_at"), "order": c.get("order", 0),
                })
        # In the order of the site's feed: by post date, then (for a post with
        # many videos) by each video's own date.
        out.sort(key=lambda e: (e["date"], e["video_date"], e["order"], e["title"]), reverse=True)
        return out


ENGINE: Engine | None = None
app = Flask(__name__, static_folder=None)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
@app.before_request
def _guard():
    if WEB_PASSWORD:
        auth = request.authorization
        if not (auth and secrets.compare_digest(auth.username or "", WEB_USERNAME)
                and secrets.compare_digest(auth.password or "", WEB_PASSWORD)):
            return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Bread Gang Sync"'})
    # Changes must come as JSON from the page itself: a plain form on another
    # site can't send that, which blocks cross-site requests.
    if request.method == "POST" and not request.is_json:
        return jsonify(error="Expected JSON"), 415
    return None


@app.get("/")
def index():
    return send_from_directory(STATIC, "index.html")


@app.get("/api/status")
def api_status():
    st = sync.get_status()
    nxt = ENGINE.next_run()
    with ENGINE.cv:
        job = ENGINE.current["kind"] if ENGINE.current else None
        queued = len(ENGINE.queued_keys())
    return jsonify(
        phase=st["phase"], message=st.get("message", ""), current=st.get("current"),
        current_key=st.get("current_key"), job=job, queued=queued,
        next_run=nxt.isoformat() if nxt else None, last_scan_at=ENGINE.state.get("last_scan_at"),
        last_error=ENGINE.last_error, version=sync.STATE_VERSION, log_seq=LOG_BUFFER.seq,
        schedule={k: ENGINE.settings[k] for k in ("SCHEDULE_MODE", "INTERVAL_HOURS", "DAILY_TIMES", "TZ", "AUTO_DOWNLOAD")},
        needs_login=not (ENGINE.settings["SITE_EMAIL"] and ENGINE.settings["SITE_PASSWORD"])
        and not sync.STORAGE_FILE.exists() and not sync.COOKIES_TXT.exists(),
    )


@app.get("/api/episodes")
def api_episodes():
    return jsonify(episodes=ENGINE.episodes())


@app.post("/api/scan")
def api_scan():
    started = ENGINE.enqueue("scan", auto=bool(request.json.get("auto", False)))
    return jsonify(ok=True, started=started)


@app.post("/api/download")
def api_download():
    keys = [k for k in request.json.get("keys", []) if k in ENGINE.state["catalog"]]
    with sync.STATE_LOCK:
        ignored = ENGINE.state.setdefault("ignored", [])
        ENGINE.state["ignored"] = [k for k in ignored if k not in keys]  # downloading un-skips
        for k in keys:  # "missing" files: forget the old download so it runs again
            rec = ENGINE.state["items"].get(k)
            if rec and not all(Path(f).exists() for f in sync.item_files(rec)):
                ENGINE.state["items"].pop(k)
    sync.save_state(ENGINE.state)
    keys = [k for k in keys if k not in ENGINE.state["items"]]
    keys.sort(key=lambda k: sync.episode_date(ENGINE.state["catalog"][k]))
    ENGINE.enqueue("download", keys)
    return jsonify(ok=True, queued=len(keys))


@app.post("/api/skip")
def api_skip():
    keys = set(request.json.get("keys", []))
    skip = bool(request.json.get("skip", True))
    with sync.STATE_LOCK:
        ignored = set(ENGINE.state.setdefault("ignored", []))
        ignored = (ignored | keys) if skip else (ignored - keys)
        ENGINE.state["ignored"] = sorted(k for k in ignored if k in ENGINE.state["catalog"])
    sync.save_state(ENGINE.state)
    if skip:
        with ENGINE.cv:  # drop them from waiting downloads too
            for j in ENGINE.jobs:
                if j["kind"] == "download":
                    j["keys"] = [k for k in j["keys"] if k not in keys]
    return jsonify(ok=True)


@app.post("/api/reset")
def api_reset():
    keys = [k for k in request.json.get("keys", []) if k in ENGINE.state["catalog"]]
    busy = set(ENGINE.queued_keys())
    keys = [k for k in keys if k not in busy]  # leave anything downloading or queued alone
    n = sync.reset_episodes(ENGINE.state, keys, bool(request.json.get("delete_files", False)))
    return jsonify(ok=True, reset=n)


@app.post("/api/cancel")
def api_cancel():
    ENGINE.cancel()
    return jsonify(ok=True)


@app.get("/api/settings")
def api_settings_get():
    values = dict(ENGINE.settings)
    secrets_set = {}
    for f in sync.SETTINGS_SCHEMA:
        if f.get("secret"):
            secrets_set[f["key"]] = bool(values[f["key"]])
            values[f["key"]] = ""
    return jsonify(schema=sync.SETTINGS_SCHEMA, values=values, secrets_set=secrets_set,
                   download_path=os.environ.get("HOST_DOWNLOAD_PATH", "") or str(sync.MEDIA_DIR))


@app.post("/api/settings")
def api_settings_post():
    incoming = request.json.get("values", {})
    values = dict(ENGINE.settings)
    for f in sync.SETTINGS_SCHEMA:
        k = f["key"]
        if k not in incoming:
            continue
        if f.get("secret") and not str(incoming[k]).strip():
            continue  # blank = keep the saved password
        values[k] = incoming[k]
    errors = sync.validate_settings(values)
    if errors:
        return jsonify(ok=False, errors=errors), 400
    values = {f["key"]: sync._coerce(f, values[f["key"]]) for f in sync.SETTINGS_SCHEMA}
    old = ENGINE.settings
    sync.save_settings(values)
    ENGINE.settings = values
    if (old["SITE_EMAIL"], old["SITE_PASSWORD"]) != (values["SITE_EMAIL"], values["SITE_PASSWORD"]):
        sync.STORAGE_FILE.unlink(missing_ok=True)  # log in again with the new account
    naming = ("FILENAME_TEMPLATE", "SHOW_NAME", "DOWNLOAD_SUBFOLDER")
    if any(old[k] != values[k] for k in naming):
        ENGINE.enqueue("relocate")
    LOG.info("Settings saved")
    return jsonify(ok=True)


@app.get("/api/log")
def api_log():
    return jsonify(lines=LOG_BUFFER.since(int(request.args.get("after", 0))))


@app.post("/api/preview-name")
def api_preview_name():
    values = {**ENGINE.settings, **request.json.get("values", {})}
    errors = sync.validate_settings(values)
    if "FILENAME_TEMPLATE" in errors:
        return jsonify(ok=False, error=errors["FILENAME_TEMPLATE"])
    sample = {"title": "Aussie Roadtrip UNCUT", "date": "2026-04-29"}
    name = sync.file_stem(sample, template=values["FILENAME_TEMPLATE"], show=values["SHOW_NAME"]) + ".mp4"
    sub = str(values.get("DOWNLOAD_SUBFOLDER", "")).strip().strip("/")
    return jsonify(ok=True, name=f"{sub}/{name}" if sub else name)


def main() -> None:
    global ENGINE
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    logging.getLogger().addHandler(LOG_BUFFER)
    sync.STATE_DIR.mkdir(parents=True, exist_ok=True)
    ENGINE = Engine()
    port = int(os.environ.get("WEB_PORT_INTERNAL", "8080"))
    LOG.info("Web UI listening on port %d%s", port, "" if WEB_PASSWORD else " (no password set)")
    from waitress import serve
    serve(app, host="0.0.0.0", port=port, threads=8, ident=None)


if __name__ == "__main__":
    main()
