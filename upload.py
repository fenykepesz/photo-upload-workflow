#!/usr/bin/env python3
"""
Playwright-based photo upload automation for DeviantArt, 500px, 35photo, VK, and X.
Reads upload_queue.csv, uploads to platforms listed in each row's 'platforms' field.

Upload order: 500PX → 35P → YOUPIC → VK → X → DA (DA consumes the Sta.sh item on publish, so always last).

Usage:
    python upload.py                          # all Approved rows with supported platforms
    python upload.py --row PH-2026-001        # specific row only
    python upload.py --row PH-2026-001 --platform DA   # re-upload one platform only
    python upload.py --dry-run                # preview what would happen
    python upload.py --no-submit              # fill form but don't submit
    python upload.py --csv path/to/queue.csv  # custom CSV path
    python upload.py --clear-image-cache      # delete all cached images in image_cache/
    python upload.py --import-x-cookies cookies.json  # import X.com cookies from Cookie-Editor export
    python upload.py --fix-fb-location               # open Facebook profile to fix Current City
"""

import argparse
import base64
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
try:
    from playwright_stealth import stealth_sync as _stealth_sync
    def apply_stealth(page): _stealth_sync(page)
except ImportError:
    def apply_stealth(page): pass  # graceful fallback if not installed

import platform as _platform

def get_chromium_pid():
    try:
        r = subprocess.run(["pgrep", "-o", "-f", "chrome-linux64/chrome"],
                           capture_output=True, text=True)
        pid = r.stdout.strip()
        return int(pid) if pid.isdigit() else None
    except Exception:
        return None


_run_log_fh = None  # module-level handle set at run start
_current_row_id    = None
_current_platforms: set = set()
_current_row_start = 0.0
_current_csv_path  = None



def close_context_gracefully(context):
    """Send Browser.close via CDP so Chrome can write exited_cleanly before Playwright SIGKILLs it."""
    try:
        pages = context.pages
        if pages:
            cdp = context.new_cdp_session(pages[0])
            cdp.send("Browser.close")
    except Exception:
        pass
    try:
        context.close()
    except Exception:
        pass


def write_run_log(event, detail, pid=None, fh=None):
    target = fh or _run_log_fh
    if target is None:
        return
    from datetime import datetime as _dt
    pid_str = f"PID={pid}" if pid else "PID=?"
    ts = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    target.write(f"{ts}  {event:<14}  {pid_str}  {detail}" + chr(10))
    target.flush()
    _update_live_summary(event, detail)



def _telegram_creds():
    """Shared credential loader for every direct-to-Telegram post in this
    script (separate from Hermes's own agent-mediated delivery)."""
    env_file = Path("/root/.hermes/.env")
    if not env_file.exists():
        return None, None
    creds = {}
    for _line in env_file.read_text().splitlines():
        if "=" in _line and not _line.startswith("#"):
            _k, _v = _line.split("=", 1)
            creds[_k.strip()] = _v.strip()
    token   = creds.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = creds.get("TELEGRAM_UPLOADS_CHANNEL") or creds.get("TELEGRAM_HOME_CHANNEL", "")
    if not token or not chat_id:
        return None, None
    return token, chat_id


def _send_telegram_message(text, parse_mode="HTML", chat_id=None):
    """Send a new message. Returns its message_id (for later editing), or
    None if sending failed or credentials aren't configured. `chat_id`
    overrides the default uploads channel."""
    import json as _json
    import urllib.parse as _uparse
    import urllib.request as _ureq

    token, default_chat = _telegram_creds()
    if not token:
        return None
    payload = {"chat_id": chat_id or default_chat, "text": text, "disable_web_page_preview": "true"}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        resp = _ureq.urlopen(_ureq.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", _uparse.urlencode(payload).encode()
        ), timeout=10)
        print("  Telegram message sent.")
        return _json.loads(resp.read()).get("result", {}).get("message_id")
    except Exception as _e:
        print(f"  WARNING: Telegram notification failed: {_e}")
        return None


def _edit_telegram_message(message_id, text, parse_mode="HTML"):
    """Edit an existing message in place — used for live per-row progress so
    watchers get one notification (the initial send) and then see the same
    message update as platforms complete, instead of one push per platform."""
    import urllib.parse as _uparse
    import urllib.request as _ureq

    token, chat_id = _telegram_creds()
    if not token or not message_id:
        return False
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text,
               "disable_web_page_preview": "true"}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    try:
        _ureq.urlopen(_ureq.Request(
            f"https://api.telegram.org/bot{token}/editMessageText", _uparse.urlencode(payload).encode()
        ), timeout=10)
        return True
    except Exception as _e:
        print(f"  WARNING: Telegram live-edit failed: {_e}")
        return False


# Live per-row progress message state. Set by start_live_summary() when a
# row begins; write_run_log() edits this same message as events land;
# send_run_summary() performs the final edit and clears it. A row that
# crashes before start_live_summary() ran (or whose edit ultimately fails)
# just falls back to a single message at the end, same as before this
# feature existed — never worse than the old behavior, just not live.
_live_message_id = None

# Display names for run messages / error_log entries.
PLATFORM_NAMES = {"500PX": "500px", "35P": "35photo", "YOUPIC": "YouPic", "VK": "VK", "X": "X",
                  "BSKY": "Bluesky", "FB": "Facebook", "IG": "Instagram", "DA": "DeviantArt"}

# Platforms found logged out at pre-flight (after re-checks). An unattended
# run skips them instead of stopping (2026-11-04, Erik); login_catchup.py
# retries each skipped row+platform later.
_logged_out = set()
_live_row = None


def start_live_summary(row, platforms):
    """Post the initial live-updating progress message for a row."""
    global _live_message_id, _live_row
    _live_row = row
    title = row.get("title", row["upload_id"])
    row_id = row["upload_id"]
    model = (row.get("model_name") or "").strip()
    meta = []
    if model:
        meta.append(f"👤 {model}")
    meta.append(f"🆔 {row_id}")
    msg = (
        f"🔄 Uploading — {len(platforms)} platform(s)\n"
        f"\n📸 <b>{title}</b>\n"
        + "  ".join(meta)
        + "\n\n<pre>(starting...)</pre>"
    )
    _live_message_id = _send_telegram_message(msg)


def _update_live_summary(event, detail):
    """Refresh the live progress message after an event that changes what
    the table looks like. Individual VK group attempts and the LAUNCH event
    never produce a visible table line, so they're skipped to avoid
    edits that would just re-send identical content."""
    if _live_message_id is None or _live_row is None or _run_log_fh is None:
        return
    if event == 'LAUNCH' or event.startswith('VK/'):
        return
    title = _live_row.get("title", _live_row.get("upload_id", "?"))
    row_id = _live_row.get("upload_id", "?")
    model = (_live_row.get("model_name") or "").strip()
    meta = []
    if model:
        meta.append(f"👤 {model}")
    meta.append(f"🆔 {row_id}")
    table_rows = _build_table_rows(Path(_run_log_fh.name), n_ok=0)
    msg = (
        f"🔄 Uploading…\n"
        f"\n📸 <b>{title}</b>\n"
        + "  ".join(meta)
        + f"\n\n<pre>"
        + "\n".join(table_rows)
        + "</pre>"
    )
    _edit_telegram_message(_live_message_id, msg)


def send_preflight_notification(needed_platforms, failed_logins, unreachable=(), skipping=False):
    """Always post the pre-flight login-check result, pass or fail.

    Previously a failed check just printed to the terminal and called
    sys.exit(1) before any row processing (and before send_run_summary()
    could ever run) — a login failure was 100% silent on Telegram. Posting
    unconditionally here means both outcomes are visible, not just success.
    """
    platform_order = ["500PX", "35P", "YOUPIC", "VK", "X", "BSKY", "FB", "DA"]
    ordered = [p for p in platform_order if p in needed_platforms]
    if not ordered:
        return
    n_ok = len(ordered) - len(failed_logins) - len(unreachable)
    if failed_logins and skipping:
        header = (f"🔑 Pre-flight: {n_ok}/{len(ordered)} logged in — "
                  f"{', '.join(PLATFORM_NAMES.get(p, p) for p in failed_logins)} logged out. "
                  f"Uploading the rest; the logged-out site will be retried by the login catch-up.")
    elif failed_logins:
        header = f"❌ Pre-flight FAILED — {n_ok}/{len(ordered)} platforms logged in"
    elif unreachable:
        header = (f"✅ Pre-flight OK — {n_ok}/{len(ordered)} logged in, "
                  f"{len(unreachable)} unreachable (continuing, will retry during upload)")
    else:
        header = f"✅ Pre-flight OK — {n_ok}/{len(ordered)} platforms logged in"
    lines = [f"{('🔑' if skipping else '❌') if p in failed_logins else '⚠️' if p in unreachable else '✅'} {p}"
             + (" — didn't load" if p in unreachable else " — logged out, skipped" if p in failed_logins and skipping
                else "") for p in ordered]
    msg = header + "\n\n" + "\n".join(lines)
    if failed_logins:
        msg += ("\n\nLog in (VNC: http://hermes:6080/vnc.html, run_login.sh) — the catch-up retries every 3h for 24h."
                if skipping else "\n\nRun: python upload.py --login")
    _send_telegram_message(msg, parse_mode=None)


def _build_table_rows(log_path, n_ok):
    """Parse a run log into the timestamped table lines used in Telegram
    messages. `n_ok` only affects the DONE line's count, which never appears
    until a row has actually finished — safe to pass 0 for in-progress calls."""
    table_rows = []
    if not (log_path and log_path.exists()):
        return table_rows

    vk_first_t     = None
    vk_group_count = 0
    vk_group_ok    = 0
    login_first_t  = None
    login_last_t   = None
    login_ok       = 0
    login_total    = 0
    _line_re = re.compile(
        r'\d{4}-\d{2}-\d{2} (\d{2}:\d{2}:\d{2})\s+(\S+)\s+PID=\S+(.*)'
    )
    for _ln in log_path.read_text().splitlines():
        _m = _line_re.match(_ln)
        if not _m:
            continue
        t, ev, rest = _m.group(1), _m.group(2), _m.group(3).strip()

        if ev == 'START':
            table_rows.append(f"{t}  START")
        elif ev == 'LOGIN_CHECK':
            # rest is "<PLATFORM> checking" or "<PLATFORM> PASS/FAIL" —
            # only the result lines carry a status to aggregate.
            _parts = rest.split()
            if len(_parts) == 2 and _parts[1] in ('PASS', 'FAIL', 'UNREACHABLE'):
                if login_first_t is None:
                    login_first_t = t
                login_last_t = t
                login_total += 1
                if _parts[1] == 'PASS':
                    login_ok += 1
        elif ev == 'RESTART':
            label = ('pre-VK' if 'VK' in rest else
                     'pre-DA' if 'DA' in rest else
                     rest.replace('intentional ', ''))
            table_rows.append(f"{t}  RESTART   {label}")
        elif ev.startswith('VK/'):
            if vk_first_t is None:
                vk_first_t = t
            vk_group_count += 1
            if rest == 'OK':
                vk_group_ok += 1
        elif ev == 'VK':
            if rest == 'skipped':
                table_rows.append(f"{t}  VK        done in first run")
            elif vk_group_count:
                ok_str = (f"  ({vk_group_ok}/{vk_group_count} groups OK)"
                          if vk_group_ok < vk_group_count else
                          f"  ({vk_group_count} groups)")
                status = 'SUCCESS' if rest == 'SUCCESS' else 'FAILED'
                table_rows.append(
                    f"{vk_first_t}–{t}  VK {status}{ok_str}"
                )
                vk_first_t = None; vk_group_count = 0; vk_group_ok = 0
            else:
                table_rows.append(f"{t}  VK        {rest}")
        elif ev in ('500PX', '35PHOTO', 'YOUPIC', 'X', 'BSKY', 'IG', 'FB', 'DA'):
            status = 'done in first run' if rest == 'skipped' else rest
            table_rows.append(f"{t}  {ev:<9} {status}")
        elif ev == 'DONE':
            table_rows.append(f"{t}  DONE      all {n_ok} platforms ✓")

    if login_total:
        ok_str = (f"{login_ok}/{login_total} OK" if login_ok < login_total
                  else f"{login_total} OK")
        preflight_line = f"{login_first_t}–{login_last_t}  PREFLIGHT {ok_str}"
        insert_at = 1 if table_rows and table_rows[0].endswith('START') else 0
        table_rows.insert(insert_at, preflight_line)

    return table_rows


def send_run_summary(row, platforms, ok_map, vk_groups_result, log_path, run_start):
    """Send (or finalize the row's live-updating message, if one is active)
    the upload summary to Telegram as a timestamped log table."""
    global _live_message_id
    token, _chat_id = _telegram_creds()
    if not token:
        return

    elapsed  = int(time.time() - run_start)
    mins     = elapsed // 60
    duration = f"~{mins} minute{'s' if mins != 1 else ''}" if mins >= 1 else f"{elapsed}s"
    title    = row.get("title", row["upload_id"])
    row_id   = row["upload_id"]
    model    = row.get("model_name", "").strip()

    any_failed = any(v is False for v in ok_map.values())
    deferred   = [k for k, v in ok_map.items() if v == "deferred"]
    n_ok       = sum(1 for v in ok_map.values() if v and v != "deferred")
    n_total    = len(ok_map)

    table_rows = _build_table_rows(log_path, n_ok)

    # ── Compose message ───────────────────────────────────────────────────────
    if not any_failed and deferred:
        why = {"YOUPIC": "catch-up"}
        header = (f"✅ Done. {n_ok}/{n_total} platforms in {duration} — deferred: "
                  + ", ".join(f"{PLATFORM_NAMES.get(k, k)} ({'logged out' if k in _logged_out else why.get(k, 'later')})"
                              for k in deferred) + ".")
    elif not any_failed:
        header = f"✅ Complete success. All {n_total} platforms done in {duration}."
    elif n_ok:
        header = f"⚠️ Partial. {n_ok}/{n_total} platforms done in {duration}."
    else:
        header = f"❌ Failed after {duration}."

    meta = []
    if model:
        meta.append(f"👤 {model}")
    meta.append(f"🆔 {row_id}")
    da_url = row.get("da_deviation_url", "").strip()
    if da_url:
        meta.append(f"🔗 {da_url}")
    paused = sorted({p.strip().upper() for p in row.get("platforms", "").split(",")} & paused_platforms())
    if paused:
        meta.append("\n⏸ Paused: " + ", ".join(PLATFORM_NAMES.get(p, p) for p in paused))
    muse = sorted(ticked_muse_platforms(row))
    if muse:
        meta.append("\n📱 Muse: " + ", ".join(
            f"{PLATFORM_NAMES.get(p, p)} {'posted' if row.get('url_' + p.lower(), '').strip() else 'to come'}" for p in muse))

    msg = (
        f"{header}\n"
        f"\n📸 <b>{title}</b>\n"
        + "  ".join(meta)
        + f"\n\n<pre>"
        + "\n".join(table_rows)
        + "</pre>"
    )

    if _live_message_id is not None:
        if not _edit_telegram_message(_live_message_id, msg):
            _send_telegram_message(msg)  # edit failed — fall back to a new send
        _live_message_id = None
    else:
        _send_telegram_message(msg)

def find_chrome():
    """Return path to real Chrome binary, or None to use Playwright's bundled Chromium."""
    system = _platform.system()
    candidates = []
    if system == "Windows":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
    elif system == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ]
    elif system == "Linux":
        candidates = ["/usr/bin/google-chrome", "/usr/bin/chromium-browser"]
    for path in candidates:
        if Path(path).exists():
            print(f"  Using real Chrome: {path}")
            return path
    print("  Real Chrome not found — using Playwright's bundled Chromium")
    return None


def find_default_chrome_profile():
    """Return the path to the user's default Chrome User Data directory."""
    system = _platform.system()
    if system == "Windows":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data"
    elif system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    else:
        return Path.home() / ".config" / "google-chrome"


def copy_chrome_profile(src_user_data: Path, dest: Path):
    """Copy the essential files from the real Chrome profile into dest (project chrome-profile).
    Chrome must be closed before calling this — the Cookies file is locked while Chrome runs.
    """
    # Files to copy from the User Data root (encryption key lives here)
    root_files = ["Local State"]
    # Files/dirs to copy from the Default profile subfolder
    default_items = [
        "Cookies", "Login Data", "Web Data", "Preferences",
        "Extension Cookies", "Local Storage", "Session Storage",
    ]

    dest_default = dest / "Default"
    dest_default.mkdir(parents=True, exist_ok=True)

    copied, skipped = [], []
    for name in root_files:
        src = src_user_data / name
        if src.exists():
            shutil.copy2(src, dest / name)
            copied.append(name)
        else:
            skipped.append(name)

    for name in default_items:
        src = src_user_data / "Default" / name
        dst = dest_default / name
        if not src.exists():
            skipped.append(f"Default/{name}")
            continue
        if src.is_dir():
            if dst.exists():
                def _force_remove(func, path, _):
                    os.chmod(path, 0o777)
                    func(path)
                shutil.rmtree(dst, onexc=_force_remove)
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        copied.append(f"Default/{name}")

    print(f"  Copied:  {', '.join(copied)}")
    if skipped:
        print(f"  Missing: {', '.join(skipped)} (not critical)")
    print(f"Profile copied to {dest}")

# ── Constants ─────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).parent.resolve()
LOGS_DIR = SCRIPT_DIR / "logs"
ERROR_SHOTS_DIR = LOGS_DIR / "errors"


def error_shot_path(upload_id, platform_slug):
    """Path for a failure screenshot, under logs/errors/ (not the repo root)."""
    ERROR_SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%H%M%S")
    return ERROR_SHOTS_DIR / f"error_{upload_id}_{platform_slug}_{ts}.png"
DEFAULT_CSV = SCRIPT_DIR / "upload_queue.csv"
DEFAULT_CONFIG = SCRIPT_DIR / "config.json"
BROWSER_PROFILE = SCRIPT_DIR / "chrome-profile"

TAG_LIMIT = 30
TAG_LIMIT_500PX = 15
SUPPORTED_PLATFORMS = {"DA", "500PX", "35P", "VK", "X", "FB", "BSKY", "IG", "YOUPIC"}
TEMP_DIR = SCRIPT_DIR / "temp"
IMAGE_CACHE_DIR = SCRIPT_DIR / "image_cache"  # persistent — survives re-runs, never auto-deleted
CACHE_STATS_FILE = SCRIPT_DIR / "image_cache_stats.json"


IMAGE_CACHE_MAX_AGE_DAYS = 60


def prune_image_cache():
    """Delete cached images older than IMAGE_CACHE_MAX_AGE_DAYS.

    Uploaded rows never need their image again; the cache exists only for
    re-upload resilience within a queue cycle. 60 days comfortably covers that.
    """
    if not IMAGE_CACHE_DIR.exists():
        return
    cutoff = time.time() - IMAGE_CACHE_MAX_AGE_DAYS * 86400
    removed = 0
    for f in IMAGE_CACHE_DIR.iterdir():
        if f.is_file() and f.stat().st_mtime < cutoff:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        print(f"  Pruned {removed} cached image(s) older than {IMAGE_CACHE_MAX_AGE_DAYS} days")


def write_cache_stats():
    """Write image_cache_stats.json with current file count and total size in bytes."""
    count, total_bytes = 0, 0
    if IMAGE_CACHE_DIR.exists():
        for f in IMAGE_CACHE_DIR.iterdir():
            if f.is_file():
                count += 1
                total_bytes += f.stat().st_size
    with open(CACHE_STATS_FILE, "w", encoding="utf-8") as fh:
        json.dump({"count": count, "bytes": total_bytes}, fh)


# Photo-processing wait times (ms) — overridden at runtime from config.json wait_times
WAIT_TIMES = {
    "500px":    30000,
    "35photo":  30000,
    "vk":       20000,
    "vk_group": 20000,
    "x":         5000,
    "bluesky":  10000,
    "facebook": 15000,
    "youpic":   10000,
}

COLS = [
    "upload_id", "scheduled_date", "scheduled_time",
    "stash_url_nsfw", "stash_url_safe", "title", "caption", "keywords",
    "da_nsfw_flag", "category_500px", "category_35p",
    "platforms", "status", "upload_timestamp",
    "da_deviation_url", "url_500px", "url_35p", "url_vk", "url_x", "url_bsky", "url_fb",
    "notes", "error_log", "model_name", "mua_name", "studio_name", "da_gallery", "da_groups", "location_500px",
    "fb_feeling", "fb_tag_people",
    "vk_tag_people", "vk_groups", "vk_group_caption", "vk_groups_result",
    "x_tag_people", "bsky_tag_people", "ig_tag_people",
    "url_ig",
    "film_used", "film_camera", "film_lens", "film_stock", "film_developed_by", "film_dev_contact",
    "serial_title",
    "url_youpic",
]

SOCIAL_LINK_LABELS = {
    "web": "Web",
    "instagram": "IG",
    "500px": "500px",
    "deviantart": "DA",
}


# ── CLI ───────────────────────────────────────────────────────
def parse_args():
    p = argparse.ArgumentParser(
        description="Upload approved photos to 500px, 35photo, and DeviantArt via Playwright"
    )
    p.add_argument("--row", help="Upload only this upload_id (e.g. PH-2026-001)")
    p.add_argument("--platform", metavar="PLATFORM",
                   help="Restrict to one platform only, e.g. --platform DA (must be used with --row)")
    p.add_argument("--dry-run", action="store_true", help="Preview without launching browser")
    p.add_argument("--no-submit", action="store_true", help="Fill form but don't click Submit")
    p.add_argument("--csv", type=Path, default=DEFAULT_CSV, help="Path to upload_queue.csv")
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to config.json")
    p.add_argument("--profile", type=Path, default=BROWSER_PROFILE, help="Browser profile directory")
    p.add_argument("--default-profile", action="store_true",
                   help="Use your real Chrome profile (all logins already there). Chrome must be fully closed first.")
    p.add_argument("--copy-profile", action="store_true",
                   help="Copy logins from your real Chrome into the project chrome-profile, then exit. Chrome must be closed.")
    p.add_argument("--login", action="store_true", help="Open browser to log into DeviantArt (first-time setup)")
    p.add_argument("--skip-login-check", action="store_true", help="Skip pre-flight login verification")
    p.add_argument("--clear-vk-drafts", action="store_true", help="Open browser and clear stuck VK group drafts")
    p.add_argument("--clear-image-cache", action="store_true", help="Delete all cached images in image_cache/ and exit")
    p.add_argument("--import-x-cookies", metavar="FILE",
                   help="Import X.com cookies from a Cookie-Editor JSON export into the browser profile")
    p.add_argument("--import-fb-cookies", metavar="FILE",
                   help="Import Facebook cookies from a Cookie-Editor JSON export into the browser profile")
    p.add_argument("--fix-fb-location", action="store_true",
                   help="Open browser to Facebook profile settings so you can set the Current City")
    p.add_argument("--refresh-ig-token", action="store_true",
                   help="Refresh the Instagram long-lived access token and update config.json")
    p.add_argument("--setup-ig", action="store_true",
                   help="Find your Instagram Business Account ID and print it for config.json")
    return p.parse_args()


# ── Config & CSV ──────────────────────────────────────────────
def load_config(path):
    if not path.exists():
        print(f"WARNING: Config file not found: {path}")
        return {"accounts": {}, "social_links": {}}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_queue(path):
    if not path.exists():
        print(f"ERROR: CSV file not found: {path}")
        sys.exit(1)
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return list(reader)


def save_row_update(csv_path, upload_id, updates):
    """Read CSV, update one row, write back. Crash-safe per-row updates.

    Holds an exclusive flock on a sidecar .lock file for the whole
    read-modify-write so a concurrent writer (queue_server.py, if it takes
    the same lock) cannot interleave and lose updates.
    """
    lock_fh = None
    try:
        import fcntl
        lock_fh = open(Path(csv_path).with_suffix(".csv.lock"), "w")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
    except (ImportError, OSError):
        lock_fh = None  # Windows or lock failure — proceed unlocked

    try:
        rows = []
        with open(csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames
            rows = list(reader)

        for row in rows:
            if row["upload_id"] == upload_id:
                row.update(updates)
                break

        # Add any new columns from updates that aren't in the CSV yet
        for key in updates:
            if key not in fieldnames:
                fieldnames.append(key)

        tmp_path = Path(csv_path).with_suffix(".csv.tmp")
        with open(tmp_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_MINIMAL)
            writer.writeheader()
            writer.writerows(rows)
        for attempt in range(5):
            try:
                os.replace(tmp_path, csv_path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(1)
    finally:
        if lock_fh is not None:
            try:
                import fcntl
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except Exception:
                pass
            lock_fh.close()


# ── Platforms posted by Muse ──────────────────────────────────
# 2026-12-27 (Erik): Meta's Muse agent posts Instagram and Facebook itself and
# writes the links back to the queue. config.json holds the switch:
#   "muse": {"platforms": ["IG", "FB"], "fb_groups_from": "PH-2026-292"}
# Platforms listed there stay ticked in the queue but are ignored by every
# script here. Remove the "muse" block to take them back.
_muse_cfg = None


def muse_config(path=None):
    """The "muse" block of config.json ({} if there is none). A config that
    exists but can't be read raises: carrying on without the switch would
    post Instagram/Facebook a second time."""
    global _muse_cfg
    if _muse_cfg is None or path is not None:
        path = Path(path or DEFAULT_CONFIG)
        if not path.exists():
            _muse_cfg = {}
            return _muse_cfg
        for attempt in range(5):
            try:
                _muse_cfg = json.loads(path.read_text(encoding="utf-8")).get("muse") or {}
                break
            except ValueError:            # caught mid-save by the queue page
                if attempt == 4:
                    raise
                time.sleep(1)
    return _muse_cfg


def muse_platforms():
    return {str(p).strip().upper() for p in muse_config().get("platforms", [])}


def paused_platforms():
    """Platforms Erik paused in config.json ("paused_platforms": ["500PX"]).
    2027-01-02: 500px restricted the account; nothing posts there until the
    appeal is settled. Like Muse's platforms they stay ticked in the queue but
    every script here ignores them. Remove the entry to resume."""
    muse_config()                      # loads config.json (with its retries)
    try:
        cfg = json.loads(Path(DEFAULT_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    return {str(p).strip().upper() for p in cfg.get("paused_platforms", [])}


def ignored_platforms():
    """Platforms no script here posts to: Muse's plus paused ones."""
    return muse_platforms() | paused_platforms()


def ticked_muse_platforms(row):
    """Muse's platforms that are ticked for this row."""
    return {p.strip().upper() for p in row.get("platforms", "").split(",")} & muse_platforms()


# ── Row filtering ─────────────────────────────────────────────
def get_row_platforms(row):
    """Return set of supported platforms for this row, without Muse's."""
    raw = [p.strip().upper() for p in row.get("platforms", "").split(",")]
    return (SUPPORTED_PLATFORMS & set(raw)) - ignored_platforms()


def _parse_scheduled(sched_date, sched_time=""):
    """Parse scheduled date in YYYY-MM-DD or DD/MM/YYYY format with optional HH:MM time."""
    if sched_time:
        for fmt in ["%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M"]:
            try:
                return datetime.strptime(f"{sched_date} {sched_time}", fmt)
            except ValueError:
                continue
    for fmt in ["%Y-%m-%d", "%d/%m/%Y"]:
        try:
            return datetime.strptime(sched_date, fmt)
        except ValueError:
            continue
    return None


def filter_rows(rows, target_id=None):
    now = datetime.now()
    today = now.date()
    targets = []
    for row in rows:
        # Specific row requested
        if target_id:
            if row["upload_id"].strip().upper() != target_id.strip().upper():
                continue
            # Allow any status when explicitly targeting a row
        else:
            if row.get("status", "").strip() != "Approved":
                continue

        # Check scheduled date/time
        sched_date = row.get("scheduled_date", "").strip()
        sched_time = row.get("scheduled_time", "").strip()
        if sched_date:
            scheduled = _parse_scheduled(sched_date, sched_time)
            if scheduled is None:
                if target_id:
                    print(f"WARNING: {row['upload_id']} has unparseable date '{sched_date}' — skipping")
                continue
            if target_id:
                # --row flag: only skip if explicitly in the future
                if scheduled > now:
                    print(f"NOTE: {row['upload_id']} is scheduled for {sched_date} {sched_time} — not yet due")
                    continue
            else:
                # Batch run: rows scheduled today, plus catch-up for rows
                # missed on previous days (server down, run skipped) up to
                # 7 days back. Future rows are never picked up early.
                days_late = (today - scheduled.date()).days
                if days_late < 0 or days_late > 7:
                    continue
                if days_late > 0:
                    print(f"NOTE: {row['upload_id']} was scheduled {days_late} day(s) ago — catching up")

        # Must have at least one supported platform
        platforms = get_row_platforms(row)
        if not platforms:
            if target_id:
                print(f"WARNING: {row['upload_id']} has no supported platforms — skipping")
            continue

        targets.append(row)

    return targets


# ── Login Preflight ───────────────────────────────────────────
def collect_required_platforms(rows):
    """Return union of all platforms needed across the given rows."""
    needed = set()
    for row in rows:
        needed |= get_row_platforms(row)
    return needed


def verify_login(page, platform):
    """
    Navigate to platform home and check whether the user is logged in.
    Returns True if logged in, False if logged out, None if the site could
    not be loaded/checked at all (dropped connection, timeout) — a page that
    doesn't load is NOT evidence of a logout (2026-10-20: 35P failed
    pre-flight on a timeout and the whole run stopped).
    """
    checks = {
        "500PX": "https://500px.com/",
        "35P":   "https://35photo.pro/",
        "YOUPIC": "https://youpic.com/organizer",
        "VK":    "https://vk.com/",
        "X":     "https://x.com/",
        "BSKY":  "https://bsky.app/",
        "FB":    "https://www.facebook.com/",
        "DA":    "https://www.deviantart.com/",
    }
    if platform not in checks:
        return True
    # Slow sites (VK/DA, 2026-08-31) and dropped connections (35photo,
    # 2026-10-17/20) — several load attempts before giving up.
    if not goto_with_retries(page, checks[platform], tries=4, timeout=30000, pause_ms=3000):
        return None
    try:
        page.wait_for_timeout(2000)
        url = page.url.lower()

        if platform == "500PX":
            if "login" in url or "sign" in url:
                return False
            has_login_link = page.locator('a:has-text("Log in"), button:has-text("Log in")').count() > 0
            has_avatar = page.locator('[class*="userAvatar"], [class*="user-avatar"], [data-testid*="avatar"]').count() > 0
            return not (has_login_link and not has_avatar)
        elif platform == "35P":
            return "login" not in url
        elif platform == "YOUPIC":
            if "/organizer" not in url:
                return False
            # Logged in = the organizer shows either the upload area or the
            # free-tier "Next Upload" countdown.
            for _ in range(10):
                try:
                    body = page.inner_text("body", timeout=3000)
                except Exception:
                    body = ""
                if "Upload Media" in body or "Next Upload" in body or YOUPIC_PLAN_CAP in body:
                    return True
                page.wait_for_timeout(1000)
            return False
        elif platform == "VK":
            return "login" not in url and "authorize" not in url
        elif platform == "X":
            if "login" in url or "i/flow/login" in url:
                return False
            return page.locator('[data-testid="loginButton"]').count() == 0
        elif platform == "BSKY":
            if "login" in url:
                return False
            return page.locator('button:has-text("Sign in")').count() == 0
        elif platform == "FB":
            return "/login" not in url
        elif platform == "DA":
            return "users/login" not in url
    except Exception:
        return None
    return True


def recheck_logged_out(page, failed, tries=2, wait_ms=120000):
    """Re-check platforms that looked logged out — a slow or half-loaded page
    can look logged out. Returns those still logged out after `tries` more
    checks `wait_ms` apart."""
    still = list(failed)
    for n in range(tries):
        if not still:
            break
        print(f"  Re-checking {', '.join(still)} in {wait_ms // 1000}s ({n + 1}/{tries})...")
        page.wait_for_timeout(wait_ms)
        still = [p for p in still if verify_login(page, p) is not True]
    return still


def run_login_checks(page, platforms):
    """
    Check login state for each required platform.
    Prints a status table and returns (logged_out, unreachable) lists.
    Unreachable platforms get one more check after a pause; if still
    unreachable the run continues (each upload step retries on its own).
    """
    platform_order = ["500PX", "35P", "YOUPIC", "VK", "X", "BSKY", "FB", "DA"]
    ordered = [p for p in platform_order if p in platforms]

    print("\n── Pre-flight login check ──────────────────────────────")
    failed, unreachable = [], []
    for plat in ordered:
        write_run_log("LOGIN_CHECK", f"{plat} checking", pid=get_chromium_pid())
        ok = verify_login(page, plat)
        if ok is None:
            print(f"  {plat:<8} … didn't load — checking again in 20s")
            page.wait_for_timeout(20000)
            ok = verify_login(page, plat)
        if ok is None:
            status, word = "⚠ UNREACHABLE (continuing)", "UNREACHABLE"
            unreachable.append(plat)
        elif ok:
            status, word = "✓ PASS", "PASS"
        else:
            status, word = "✗ FAIL", "FAIL"
            failed.append(plat)
        print(f"  {plat:<8} {status}")
        write_run_log("LOGIN_CHECK", f"{plat} {word}", pid=get_chromium_pid())
    print()
    return failed, unreachable


# ── Post-publish URL capture (best effort) ────────────────────
def capture_post_url(page, platform, handle=""):
    """Best-effort harvest of the real post URL right after publishing.

    Returns "" when nothing could be found — callers fall back to the
    legacy "UPLOADED" sentinel, so this never changes success/failure
    semantics, it only enriches the CSV when a URL is detectable.
    Never raises.
    """
    try:
        if platform == "X":
            # X shows a "Your post was sent" toast with a View link
            link = page.locator('[data-testid="toast"] a[href*="/status/"]').first
            if link.count() > 0:
                href = link.get_attribute("href") or ""
                if href.startswith("/"):
                    href = "https://x.com" + href
                return href
        elif platform == "500PX":
            # After publish the success screen links to the new photo
            link = page.locator('a[href*="/photo/"]').first
            if link.count() > 0:
                href = link.get_attribute("href") or ""
                if href.startswith("/"):
                    href = "https://500px.com" + href
                return href
        elif platform == "VK":
            # Visit own wall and grab the newest post link. Best effort —
            # a pinned post may be matched instead of the new one.
            h = (handle or "").strip().lstrip("@")
            if h:
                page.goto(f"https://vk.com/{h}", wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(2000)
                href = page.evaluate("""() => {
                    const a = document.querySelector('a[href*="wall"][href*="_"]');
                    return a ? a.href : '';
                }""")
                return href or ""
    except Exception:
        pass
    return ""


# ── Description & Tags ────────────────────────────────────────
def get_effective_title(row):
    """Return title + serial_title (space-separated) if serial_title is set."""
    title = row.get("title", "").strip()
    serial = row.get("serial_title", "").strip()
    return f"{title} ({serial})".strip() if serial else title


# A model credited as "Anonymous" gets no "Model:" line anywhere (Erik,
# 2026-11-19). "Please respect the model." stays — there is still a model.
ANONYMOUS_MODEL_NAMES = {"anonymous"}


def credited_model(name):
    """Model name to print in a credit line, or "" when it should be omitted."""
    n = (name or "").strip()
    return "" if n.lower() in ANONYMOUS_MODEL_NAMES else n


def build_description(row, config):
    """Assemble desc_full: model credit + caption + social links."""
    parts = []

    # Model / MUA / Studio credit (before caption, on their own lines)
    model = row.get("model_name", "").strip()
    mua = row.get("mua_name", "").strip()
    studio = row.get("studio_name", "").strip()
    if model or mua or studio:
        credit = ""
        if credited_model(model):
            credit += f"Model: {credited_model(model)}\n"
        if mua:
            credit += f"MUA: {mua}\n"
        if studio:
            credit += f"Studio: {studio}\n"
        if model:
            credit += ("\n" if credit else "") + "Please respect the model.\n"
        parts.append(credit + "\n")

    parts.append(row.get("caption", "").strip())

    # Film info
    if row.get("film_used", "").strip().upper() == "TRUE":
        camera = row.get("film_camera", "").strip()
        lens = row.get("film_lens", "").strip()
        film = row.get("film_stock", "").strip()
        developed_by = row.get("film_developed_by", "").strip()
        film_parts = []
        if camera:
            film_parts.append(f"Camera: {camera}")
        if lens:
            film_parts.append(f"Lens: {lens}")
        if film:
            film_parts.append(f"Film: {film}")
        if developed_by:
            film_parts.append(f"Developed by: {developed_by}")
        if film_parts:
            parts.append("\n\n" + "\n".join(film_parts))

    # Social links (DA, 500px, 35photo — not Facebook)
    social = config.get("social_links", {})
    if social:
        links = []
        for key, label in SOCIAL_LINK_LABELS.items():
            url = social.get(key, "").strip()
            if url:
                links.append(f"{label}: {url}")
        if links:
            parts.append("\n\n---\n" + "\n".join(links))

    return "".join(parts)


def build_description_fb(row):
    """Assemble FB caption: model credit + caption + film info (no social links)."""
    parts = []

    model = row.get("model_name", "").strip()
    mua = row.get("mua_name", "").strip()
    studio = row.get("studio_name", "").strip()
    if model or mua or studio:
        credit = ""
        if credited_model(model):
            credit += f"Model: {credited_model(model)}\n"
        if mua:
            credit += f"MUA: {mua}\n"
        if studio:
            credit += f"Studio: {studio}\n"
        if model:
            credit += ("\n" if credit else "") + "Please respect the model.\n"
        parts.append(credit + "\n")

    parts.append(row.get("caption", "").strip())

    # Film info
    if row.get("film_used", "").strip().upper() == "TRUE":
        camera = row.get("film_camera", "").strip()
        lens = row.get("film_lens", "").strip()
        film = row.get("film_stock", "").strip()
        developed_by = row.get("film_developed_by", "").strip()
        film_parts = []
        if camera:
            film_parts.append(f"Camera: {camera}")
        if lens:
            film_parts.append(f"Lens: {lens}")
        if film:
            film_parts.append(f"Film: {film}")
        if developed_by:
            film_parts.append(f"Developed by: {developed_by}")
        if film_parts:
            parts.append("\n\n" + "\n".join(film_parts))

    return "".join(parts)


def build_vk_caption(desc_full, vk_tag_people=""):
    """Append VK @mentions at the end of the caption text."""
    text = desc_full
    if vk_tag_people:
        mentions = []
        for handle in vk_tag_people.split(","):
            h = handle.strip()
            if h:
                if not h.startswith("@"):
                    h = f"@{h}"
                mentions.append(h)
        if mentions:
            text = text + "\n\n" + " ".join(mentions)
    return text


def prepare_tags(keywords_str):
    """Parse keywords CSV string, enforce 30-tag limit."""
    tags = [t.strip() for t in keywords_str.split(",") if t.strip()]
    if len(tags) > TAG_LIMIT:
        print(f"  WARNING: {len(tags)} tags found, trimming to {TAG_LIMIT}")
        tags = tags[:TAG_LIMIT]
    return tags


def parse_groups(groups_str):
    """Parse 'Group:Folder,Group2:Folder2' into list of dicts."""
    if not groups_str or not groups_str.strip():
        return []
    result = []
    for pair in groups_str.split(","):
        pair = pair.strip()
        if ":" in pair:
            group, folder = pair.split(":", 1)
            result.append({"group": group.strip(), "folder": folder.strip()})
    return result


# ── Image download from Sta.sh ────────────────────────────────
def download_stash_image(page, stash_url, upload_id):
    """Navigate to Sta.sh URL, click Download in '...' menu to get the original
    file with EXIF intact.  Uses Playwright's native download handling.
    Saves to IMAGE_CACHE_DIR (persistent across runs) — if cached copy exists, uses it.
    Returns the local file Path, or None on failure."""
    IMAGE_CACHE_DIR.mkdir(exist_ok=True)
    dest = IMAGE_CACHE_DIR / f"{upload_id}.jpg"

    # Use cached copy if available (e.g. re-run after DA consumed Sta.sh item)
    if dest.exists():
        print(f"  Using cached image: {dest.name} ({dest.stat().st_size / 1024:.0f} KB)")
        return dest

    print(f"  Downloading image from Sta.sh: {stash_url}")
    try:
        page.goto(stash_url, wait_until="networkidle", timeout=30000)
    except PlaywrightTimeout:
        page.goto(stash_url, wait_until="domcontentloaded", timeout=15000)

    page.wait_for_timeout(2000)

    # Click "..." menu → "Download" using Playwright's native download capture
    try:
        # Click the "..." button near "Edit or Submit" (position-based matching)
        clicked = page.evaluate("""
            (() => {
                const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
                const editBtn = btns.find(b => b.textContent.trim() === 'Edit or Submit');
                if (!editBtn) return 'edit_btn_not_found';
                const editRect = editBtn.getBoundingClientRect();
                let closest = null, closestDist = Infinity;
                for (const btn of btns) {
                    const text = btn.textContent.trim();
                    if (text === 'Edit or Submit' || text === 'Sell Deviation' || text.length > 5) continue;
                    const rect = btn.getBoundingClientRect();
                    const dist = Math.abs(rect.top - editRect.top) + Math.abs(rect.right - editRect.right);
                    if (dist < closestDist && rect.width > 0) {
                        closestDist = dist;
                        closest = btn;
                    }
                }
                if (closest) { closest.click(); return 'ok'; }
                return 'no_candidate_found';
            })()
        """)
        if clicked != 'ok':
            print(f"    WARNING: Could not find '...' button: {clicked}")
            return None
        page.wait_for_timeout(1500)

        # Click "Download" in the menu. Not just the first "Download" on the
        # page: since 2026-11-09 another one sits elsewhere, and scrolling to it
        # puts it under DA's sticky header, which swallows the click. Prefer one
        # that is on screen and not covered; otherwise click via the DOM.
        dl_all = page.locator('text="Download"')
        if dl_all.count() == 0:
            print("    WARNING: 'Download' not found in menu")
            page.keyboard.press("Escape")
            return None
        dl_el = None
        for i in range(dl_all.count()):
            cand = dl_all.nth(i)
            try:
                if cand.is_visible() and cand.evaluate("""e => {
                        const r = e.getBoundingClientRect();
                        if (!r.width || r.top < 0 || r.bottom > innerHeight) return false;
                        const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                        return !!t && (e.contains(t) || t.contains(e));
                    }"""):
                    dl_el = cand
                    break
            except Exception:
                continue

        with page.expect_download(timeout=30000) as download_info:
            if dl_el is not None:
                dl_el.click()
            else:
                dl_all.last.evaluate("e => e.click()")
        download = download_info.value
        download.save_as(str(dest))
        print(f"    Downloaded: {dest.name} ({dest.stat().st_size / 1024:.0f} KB)")
        return dest

    except Exception as e:
        print(f"    WARNING: Download failed: {e}")
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

    return None


# ── Dry run ───────────────────────────────────────────────────
def print_dry_run(rows, config):
    print("\nDRY RUN — no browser will be launched")
    print("=" * 60)
    for i, row in enumerate(rows):
        platforms = get_row_platforms(row)
        desc = build_description(row, config)
        tags = prepare_tags(row.get("keywords", ""))
        groups = parse_groups(row.get("da_groups", ""))
        galleries = row.get("da_gallery", "Featured")

        print(f"\nRow {i + 1}: {row['upload_id']}")
        print(f"  Platforms:   {', '.join(sorted(platforms))}")
        print(f"  Sta.sh:      {row.get('stash_url_nsfw', '(missing)')}")
        print(f"  Title:       {row.get('title', '(missing)')}")
        print(f"  Tags ({len(tags)}):   {', '.join(tags[:5])}{'...' if len(tags) > 5 else ''}")
        print(f"  NSFW:        {row.get('da_nsfw_flag', 'FALSE')}")
        if "DA" in platforms:
            print(f"  Gallery:     {galleries}")
            if groups:
                print(f"  Groups:      {', '.join(f'{g['group']}:{g['folder']}' for g in groups)}")
        if "500PX" in platforms:
            print(f"  500px cat:   {row.get('category_500px', '(none)')}")
            already = row.get("url_500px", "").strip()
            if already:
                print(f"  500px URL:   {already} (already uploaded — will skip)")
        if "35P" in platforms:
            print(f"  35photo cat: {row.get('category_35p', '(none)')}")
            already = row.get("url_35p", "").strip()
            if already:
                print(f"  35photo URL: {already} (already uploaded — will skip)")
        if "YOUPIC" in platforms:
            already = row.get("url_youpic", "").strip()
            if already:
                print(f"  YouPic URL:  {already} (already uploaded — will skip)")
        if "VK" in platforms:
            already = row.get("url_vk", "").strip()
            if already:
                print(f"  VK URL:      {already} (already uploaded — will skip)")
        if "X" in platforms:
            already = row.get("url_x", "").strip()
            if already:
                print(f"  X URL:       {already} (already uploaded — will skip)")
        if "BSKY" in platforms:
            already = row.get("url_bsky", "").strip()
            if already:
                print(f"  BSKY URL:    {already} (already uploaded — will skip)")
        if "FB" in platforms:
            already = row.get("url_fb", "").strip()
            if already:
                print(f"  FB URL:      {already} (already uploaded — will skip)")
        if "DA" in platforms:
            already = row.get("da_deviation_url", "").strip()
            if already:
                print(f"  DA URL:      {already} (already uploaded — will skip)")
        print(f"  Description: {desc[:100]}{'...' if len(desc) > 100 else ''}")

    print("\n" + "=" * 60)
    print(f"Would upload {len(rows)} row(s). Run without --dry-run to proceed.")


# ── 500px Upload ──────────────────────────────────────────────
# 500px category picker (two levels: main → sub, then "Done"), mapped from
# category_35p — mapped live 2026-10-19 when 500px brought categories back.
P500_CATEGORY_MAP = {
    "female portrait":   ("People", "Professional Portraits"),
    "portrait":          ("People", "Professional Portraits"),
    "fine nudes":        ("People", "Nude"),
    "city/architecture": ("City", "Architecture"),
}
P500_DESC_LIMIT = 500


def fit_500px_description(desc_full, limit=P500_DESC_LIMIT):
    """500px's description box takes at most 500 characters (2026-10-19).
    Drop the trailing social-links block first; if still too long, cut the
    text at the last sentence/word boundary before the limit."""
    if len(desc_full) <= limit:
        return desc_full
    text = desc_full.split("\n\n---\n")[0].rstrip()
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    for sep in (". ", "\n", " "):
        i = cut.rfind(sep)
        if i > limit * 0.6:
            if sep == ". ":
                return cut[:i + 1].rstrip()          # clean sentence end
            cut = cut[:i]
            break
    return cut.rstrip() + "…"


# 500px sometimes shows a full-screen advert (2026-11-04: "vivo X500 Pro Max",
# round × top-right) on top of the upload dialog, covering "Submit N photo(s)"
# so the click timed out (PH-2026-238). It's a separate overlay, not part of
# the dialog, so: look at what is actually on top at the button's centre; if
# that isn't the button, find that overlay's top-level node and click its
# close control (aria-label close / small button or icon in its top-right
# corner). If it has none, hide the overlay. Never touches the upload dialog.
_P500_UNBLOCK_JS = r"""([x, y]) => {
  const target = document.elementFromPoint(x, y);
  if (!target) return {status: 'none'};
  const dialog = [...document.querySelectorAll('[role=dialog]')].find(d => d.contains(target));
  if (dialog) return {status: 'clear'};
  let root = target;
  while (root.parentElement && root.parentElement !== document.body) root = root.parentElement;
  if ([...document.querySelectorAll('[role=dialog]')].some(d => root.contains(d)) && root.contains(target)) {
    // dialog and overlay share a root; climb only to the child holding target but not the dialog
    root = target;
    while (root.parentElement && ![...document.querySelectorAll('[role=dialog]')].some(d => root.parentElement.contains(d))) root = root.parentElement;
  }
  const rb = root.getBoundingClientRect();
  const cands = [...root.querySelectorAll('button,[role=button],[aria-label],svg,[class*=close i]')].filter(c => {
    const b = c.getBoundingClientRect();
    if (!b.width || b.width > 64 || b.height > 64) return false;
    const label = ((c.getAttribute('aria-label') || '') + ' ' + String(c.className?.baseVal ?? c.className)).toLowerCase();
    const corner = b.left > rb.left + rb.width * 0.6 && b.top < rb.top + rb.height * 0.4;
    return label.includes('close') || corner;
  });
  const desc = (root.innerText || '').slice(0, 60).replace(/\s+/g, ' ') || root.className;
  if (cands.length) {
    const b = cands[0].getBoundingClientRect();
    return {status: 'close', x: b.left + b.width / 2, y: b.top + b.height / 2, desc};
  }
  root.style.display = 'none';
  return {status: 'hidden', desc};
}"""


# The upload dialog's "Submit N photo(s)" / "Upload N photo(s)" buttons.
# 2026-12-02 (PH-2026-266): 500px dropped the "(s)" — the button now reads
# "Submit 1 photo", so the old has_text="photo(" filter matched nothing.
P500_N_PHOTOS_RE = re.compile(r"\d+\s+photo", re.I)


def p500_unblock(page, locator):
    """If something covers `locator` (e.g. a 500px advert), close it. Never raises."""
    try:
        for _ in range(3):
            box = locator.bounding_box(timeout=3000)
            if not box:
                return
            res = page.evaluate(_P500_UNBLOCK_JS, [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])
            if res.get("status") == "close":
                page.mouse.click(res["x"], res["y"])
                print(f"    Closed 500px overlay covering the dialog ({str(res.get('desc'))[:50]!r})")
                page.wait_for_timeout(1200)
            elif res.get("status") == "hidden":
                print(f"    Hid 500px overlay covering the dialog ({str(res.get('desc'))[:50]!r})")
                page.wait_for_timeout(500)
            else:
                return
    except Exception as e:
        print(f"    (overlay check skipped: {str(e).splitlines()[0][:80]})")


def upload_to_500px(page, row, desc_full, tags, image_path, no_submit=False):
    """
    Automate 500px photo upload.
    Returns {"success": bool, "url_500px": str, "error": str}
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_500px": "", "error": "No image file available"}

    category = row.get("category_500px", "").strip()

    # ── Navigate to 500px and open upload modal ────────────────
    print("  Opening 500px upload modal...")
    try:
        page.goto("https://500px.com", wait_until="networkidle", timeout=30000)
    except PlaywrightTimeout:
        page.goto("https://500px.com", wait_until="domcontentloaded", timeout=15000)

    page.wait_for_timeout(3000)

    if "login" in page.url.lower() or "sign" in page.url.lower():
        return {"success": False, "url_500px": "",
                "error": "Not logged into 500px — run: python upload.py --login"}

    # Dismiss the GDPR consent overlay if 500px shows it. Its backdrop
    # intercepts pointer events across the whole page, so the Upload button
    # hover below resolves the locator fine but times out on actionability —
    # confirmed via error screenshot on 2026-08-03 (PH-2026-151).
    try:
        agree_btn = page.locator('button:has-text("AGREE"), button:has-text("Agree")')
        if agree_btn.count() > 0 and agree_btn.first.is_visible():
            agree_btn.first.click(timeout=3000)
            print("    Dismissed privacy consent banner")
            page.wait_for_timeout(1000)
    except Exception:
        pass

    # Dismiss the "Your photo made the leaderboard!" achievement modal if
    # 500px shows it. Same class of problem as the GDPR banner above --
    # its backdrop covers the whole page and blocks the Upload button
    # entirely. Confirmed via error screenshot 2026-10-10 (PH-2026-214):
    # "No file input: ... waiting for locator(\"button:has-text('Add photos')\")"
    # was really this modal sitting on top, unrelated to any site
    # redesign. "Maybe Later" dismisses without navigating away from the
    # page we need to stay on.
    try:
        maybe_later_btn = page.locator('button:has-text("Maybe Later")')
        if maybe_later_btn.count() > 0 and maybe_later_btn.first.is_visible():
            maybe_later_btn.first.click(timeout=3000)
            print("    Dismissed leaderboard achievement popup")
            page.wait_for_timeout(1000)
    except Exception:
        pass

    # Click Upload icon button → click "Upload Photo" menu item → modal opens.
    # 500px rebuilt its header in Material-UI (confirmed live 2026-09-10,
    # PH-2026-189): the old text-labeled "Upload" button/Ant-Design dropdown
    # is gone. It's now an icon-only IconButton with aria-label="Upload"
    # (no visible text, so :has-text('Upload') matches nothing and the old
    # hover-based dropdown never appears — the hover call above wasn't even
    # the wrong action, it was hovering an empty locator). Clicking it opens
    # a MUI Menu with items "Upload Photo" / "Create a Story" / "Submit for
    # Licensing" / "Upload Video" (role="menuitem"). Old Ant-Design fallback
    # kept second in case 500px reverts or A/B tests the header.
    try:
        page.get_by_role("button", name="Upload", exact=True).click(timeout=5000)
        page.wait_for_timeout(800)
        page.get_by_role("menuitem", name="Upload Photo", exact=True).click(timeout=5000)
    except Exception:
        try:
            upload_btn = page.locator("button:has-text('Upload'), a:has-text('Upload')").first
            upload_btn.hover()
            page.wait_for_timeout(1500)
            dropdown_item = page.locator('.ant-dropdown a, .ant-dropdown-menu-item').filter(has_text="Upload").first
            dropdown_item.click(timeout=5000)
        except Exception:
            # Fallback: JS click on dropdown item
            page.evaluate("""
                (() => {
                    const items = document.querySelectorAll('.ant-dropdown a, .ant-dropdown-menu-item');
                    for (const item of items) {
                        if (item.textContent.trim() === 'Upload') { item.click(); return; }
                    }
                })()
            """)

    # Wait for the upload modal to appear
    try:
        page.locator('text=Drag files to upload').wait_for(state="visible", timeout=10000)
    except PlaywrightTimeout:
        print("    WARNING: Upload modal not detected — continuing anyway")

    page.wait_for_timeout(1000)

    # ── Upload file ──────────────────────────────────────────
    print(f"  Uploading file...")
    file_input = page.locator('input[type="file"]')
    if file_input.count() > 0:
        file_input.first.set_input_files(str(image_path))
    else:
        try:
            page.locator('button:has-text("Add photos")').click(timeout=5000)
            page.wait_for_timeout(1000)
            file_input = page.locator('input[type="file"]')
            if file_input.count() > 0:
                file_input.first.set_input_files(str(image_path))
            else:
                return {"success": False, "url_500px": "", "error": "No file input found on 500px upload page"}
        except Exception as e:
            return {"success": False, "url_500px": "", "error": f"No file input: {e}"}

    # Wait for upload to process (500px extracts EXIF server-side)
    page.wait_for_timeout(WAIT_TIMES["500px"])

    # 500px rebuilt its uploader in Material-UI (confirmed live 2026-09-10):
    # the file lands on an interstitial "Approved (1) — Ready to upload to
    # the community" screen with just the thumbnail and a "Submit N
    # photo(s)" button; the Information/metadata panel only appears after
    # that click. The old flow went straight from file-select to inline
    # metadata fields in the same modal — this extra step didn't exist.
    print("  Confirming upload...")
    submit_btn = page.locator('button').filter(has_text=P500_N_PHOTOS_RE).first
    p500_unblock(page, submit_btn)
    try:
        submit_btn.click(timeout=10000)
    except PlaywrightTimeout:
        p500_unblock(page, submit_btn)       # advert may have appeared mid-wait
        submit_btn.click(timeout=10000)
    page.wait_for_timeout(1500)

    # ── Fill metadata fields ────────────────────────────────
    title = get_effective_title(row)

    # Title / Description are now plain MUI text fields, found by
    # placeholder (their `id` is a React useId() value that changes every
    # render, so it can't be hardcoded). Description's placeholder frames
    # it as an AI-prompt box ("Enter a prompt to generate a description
    # with AI.") but typing the real description directly into it still
    # works as a literal value — confirmed via a real live publish
    # (PH test "Noemi", 2026-09-10): no AI text was generated, the typed
    # description went through verbatim.
    #
    # 2026-10-19: 500px changed the description placeholder again ("Enter
    # keywords such as shooting location, time and story, and AI will expand
    # your photo description.") and capped it at 500 chars, which broke the
    # placeholder lookup (30s timeout, PH-2026-222). Locate it structurally
    # instead: the upload dialog's only <textarea>.
    print("  Setting metadata: title, description...")
    p500_unblock(page, page.get_by_placeholder("Untitled"))
    page.get_by_placeholder("Untitled").fill(title)
    page.wait_for_timeout(300)
    desc_500 = fit_500px_description(desc_full)
    if len(desc_500) < len(desc_full):
        print(f"    Description shortened for 500px: {len(desc_full)} → {len(desc_500)} chars")
    page.locator('[role="dialog"] textarea').first.fill(desc_500, timeout=15000)
    page.wait_for_timeout(300)

    # Category is back (2026-10-19): two-level picker opened from the
    # "Category" combobox — click main, then sub, then "Done". Mapped from
    # category_35p. Best effort: a failure here never blocks the upload.
    cat_pair = P500_CATEGORY_MAP.get(row.get("category_35p", "").strip().lower())
    if cat_pair:
        try:
            page.get_by_role("combobox", name="Category").click(timeout=5000)
            page.wait_for_timeout(1000)
            page.get_by_text(cat_pair[0], exact=True).first.click(timeout=5000)
            page.wait_for_timeout(600)
            page.get_by_text(cat_pair[1], exact=True).first.click(timeout=5000)
            page.wait_for_timeout(400)
            page.get_by_role("button", name="Done", exact=True).click(timeout=5000)
            page.wait_for_timeout(600)
            shown = page.get_by_role("combobox", name="Category").input_value()
            print(f"    Category: {cat_pair[0]} › {cat_pair[1]} (field shows: {shown!r})")
        except Exception as e:
            print(f"    WARNING: could not set 500px category {cat_pair}: {str(e).splitlines()[0][:100]}")
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass

    # Category and Keywords/Tags no longer exist anywhere in the upload
    # flow -- confirmed via a full-page DOM text search (2026-09-10) and
    # by Erik's own live test publish showing no such fields at all. Not
    # relocated, genuinely removed from 500px's side. Commented out
    # rather than deleted in case they reappear; category/tags params are
    # still accepted by this function so callers don't need to change.
    #
    # if category:
    #     page.click('#category-input')
    #     ... (see git history / backups prior to 2026-09-10 for the full
    #     dropdown-scroll-select implementation)
    #
    # keywords_input = page.locator('#editpanel-keywords')
    # for tag in tags:
    #     ...

    # NSFW: 500px now auto-detects and flags NSFW content itself on
    # publish (confirmed live 2026-09-10 -- the test photo was tagged
    # "NSFW" automatically with no manual toggle touched). The former
    # NSFW toggle doesn't exist in this UI. "Photo Permissions"
    # (Public/Restrict) is a separate, unrelated setting -- Erik's call:
    # leave it at its default (Public) rather than guessing what
    # "Restrict" does.
    # if nsfw:
    #     ... (removed 2026-09-10, see above)

    # Keywords are back too (2026-10-19), on their own "Keywords" tab:
    # textbox "Keywords" (max 50 chars each) + Enter adds a chip. Then
    # return to the Information tab for location. Best effort.
    if tags:
        try:
            page.get_by_role("tab", name="Keywords").click(timeout=5000)
            page.wait_for_timeout(800)
            kw_box = page.get_by_role("textbox", name="Keywords")
            added = 0
            for t in tags:
                t = t.strip()[:50]
                if not t:
                    continue
                kw_box.fill(t)
                kw_box.press("Enter")
                page.wait_for_timeout(250)
                added += 1
            print(f"    Keywords: {added} added")
            page.get_by_role("tab", name="Information").click(timeout=5000)
            page.wait_for_timeout(800)
        except Exception as e:
            print(f"    WARNING: could not add 500px keywords: {str(e).splitlines()[0][:100]}")
            try:
                page.get_by_role("tab", name="Information").click(timeout=3000)
            except Exception:
                pass

    # Location — skip if EXIF already populated or no location in CSV
    location = row.get("location_500px", "").strip()
    if location:
        try:
            has_location = page.evaluate("""() => {
                const el = document.querySelector('input[placeholder*="Location"]');
                return el ? el.value.trim() : '';
            }""")
            if not has_location:
                print(f"  Setting location: {location}")
                loc_input = page.locator('input[placeholder*="Location"]')
                loc_input.scroll_into_view_if_needed()
                loc_input.click()
                page.wait_for_timeout(300)
                page.keyboard.type(location, delay=50)
                page.wait_for_timeout(2000)  # wait for autocomplete suggestions

                # Click by ARIA role, not screen position -- the old
                # position-based matcher only accepted elements below the
                # input's bounding box, which broke when 500px's MUI
                # Autocomplete flips the popper upward (confirmed live
                # 2026-09-10).
                #
                # Blindly taking `.first` (the fix that replaced that) is
                # ALSO wrong in general: confirmed live 2026-10-11
                # (PH-2026-214) that for "San Francisco" the real "San
                # Francisco, CA, USA" is 5th, behind four Mexican compound
                # names ("San Francisco Coacalco", "San Francisco De
                # Campeche", etc.) that happen to rank higher. It only
                # looked right for "Santa Clara" by coincidence (California
                # happened to be first there too). Real fix: prefer the
                # first option whose primary line is an EXACT match to the
                # typed query (not a longer compound name with extra words
                # glued onto it) -- "San Francisco, CA, USA" qualifies,
                # "San Francisco Coacalco, ..." doesn't. Verified against
                # both the Santa Clara and San Francisco candidate lists
                # before deploying. Falls back to `.first` if nothing
                # matches exactly, rather than failing outright.
                try:
                    query_lower = location.strip().lower()
                    opts = page.get_by_role("option")
                    opt_count = opts.count()
                    chosen = opts.first
                    for i in range(opt_count):
                        candidate = opts.nth(i)
                        primary_line = candidate.inner_text().split("\n")[0]
                        name_part = primary_line.split(",")[0].strip().lower()
                        if name_part == query_lower:
                            chosen = candidate
                            break
                    chosen.click(timeout=5000)
                    selected_text = page.evaluate("""() => {
                        const el = document.querySelector('input[placeholder*="Location"]');
                        return el ? el.value.trim() : '';
                    }""")
                    print(f"    Selected: {selected_text}")
                    page.wait_for_timeout(1000)
                except Exception as e:
                    print(f"    WARNING: Could not select location — clearing field and continuing without location: {e}")
                    loc_input.triple_click()
                    page.keyboard.press("Delete")
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(500)
            else:
                print(f"  Location already set (EXIF): {has_location}")
        except Exception as e:
            print(f"    WARNING: Could not set location: {e}")

    page.wait_for_timeout(1000)

    if no_submit:
        print("  --no-submit: skipping publish")
        return {"success": True, "url_500px": "NO_SUBMIT", "error": ""}

    # Publish. The old multi-step wizard (Details → Additional info →
    # Upload, hunting through Publish/Submit/Save/Post/Done labels) is
    # gone -- the new Information panel has exactly one final action,
    # "Upload N photo(s)" (confirmed live 2026-09-10, and via Erik's own
    # real test publish). Fall back to the old label hunt only if that
    # exact button isn't found, in case 500px reverts or A/B tests this.
    print("  Publishing...")
    publish_clicked = False
    try:
        p500_unblock(page, page.locator('button').filter(has_text=P500_N_PHOTOS_RE).first)
        page.locator('button').filter(has_text=P500_N_PHOTOS_RE).first.click(timeout=5000)
        publish_clicked = True
    except Exception:
        for label in ("Publish", "Submit", "Save", "Post", "Done"):
            btn = page.locator(f'button:has-text("{label}")').first
            if btn.count() > 0:
                btn.click()
                publish_clicked = True
                break
        if not publish_clicked:
            upload_btns = page.locator('button:has-text("Upload")')
            if upload_btns.count() > 1:
                upload_btns.last.click()
                publish_clicked = True
            elif upload_btns.count() == 1:
                upload_btns.first.click()
                publish_clicked = True

    if not publish_clicked:
        return {"success": False, "url_500px": "", "error": "No Publish button found"}

    page.wait_for_timeout(5000)
    print("  Upload complete")
    real_url = capture_post_url(page, "500PX")
    if real_url:
        print(f"  Post URL: {real_url}")
    return {"success": True, "url_500px": real_url or "UPLOADED", "error": ""}


# ── 35photo Upload ────────────────────────────────────────────
# 2026-11-08: 35photo merged its uploaders into one "UPLOAD PHOTOS" page
# (add_photo/?ver=1; the old add_photo/?new=true "Upload photo (now)" form
# now redirects there). After choosing a file a card appears with Genre,
# Title, Tags and "More options" (Description, Camera, "Adult content 18+"),
# plus a per-photo "Publish now" button (publish immediately, out of the
# queue) and a page-level "Add to queue" (interval publishing). We always use
# "Publish now" — queued photos never appeared in Oct (PH-2026-218..220).
P35_UPLOAD_URL = "https://35photo.pro/profile/photo/add_photo/?ver=1"
P35_MAX_ATTEMPTS = 3


def _35p_goto(page, url, tries=6):
    """page.goto with retries. From the VPS roughly every second NEW connection
    to 35photo (Moscow) is silently dropped (confirmed 2026-10-17); a retry
    usually gets through. Returns True once the page loaded."""
    for i in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            return True
        except Exception as e:
            print(f"    (35photo load attempt {i + 1}/{tries} failed: {str(e).splitlines()[0][:80]})")
            page.wait_for_timeout(2000)
    return False


def _35p_profile_ids(page, handle):
    """Photo ids listed on the profile, or None if it couldn't be loaded."""
    if not _35p_goto(page, f"https://35photo.pro/{handle}/"):
        return None
    page.wait_for_timeout(3000)
    try:
        hrefs = page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => a.href)")
    except Exception:
        return None
    ids = set(re.findall(rf"/{re.escape(handle)}/photo_(\d+)", " ".join(hrefs)))
    return ids or None   # no photo links at all = the page didn't render


def _35p_find_new(page, handle, before, title):
    """Look for a photo on the profile that wasn't there before the upload.
    Returns (post_url or "", profile_loaded)."""
    after = _35p_profile_ids(page, handle)
    if after is None:
        return "", False
    new = sorted(after - before, key=int, reverse=True)
    for pid in new:
        url = f"https://35photo.pro/{handle}/photo_{pid}/"
        if not _35p_goto(page, url, tries=3):
            return url, True        # a new photo exists — never re-upload over it
        page.wait_for_timeout(2000)
        try:
            text = (page.title() + " " + page.inner_text("body")[:4000]).lower()
        except Exception:
            text = ""
        if title.lower() in text:
            return url, True
        print(f"    WARNING: new photo {pid} doesn't show the title '{title}'")
    if new:
        return f"https://35photo.pro/{handle}/photo_{new[0]}/", True
    return "", True


def _35p_attempt(page, row, desc_full, tags, image_path, no_submit):
    """One pass through the "UPLOAD PHOTOS" page (2026-11-08 layout).
    Returns "published" (clicked "Publish now" and 35photo answered),
    "no_submit", "limit", or an error message."""
    category = row.get("category_35p", "").strip()
    title = get_effective_title(row)
    nsfw = row.get("da_nsfw_flag", "FALSE").strip().upper() == "TRUE"

    print("  Opening 35photo upload page...")
    if not _35p_goto(page, P35_UPLOAD_URL):
        return "35photo upload page did not load (connection dropped)"
    page.wait_for_timeout(2000)
    if "login" in page.url.lower():
        return "Not logged into 35photo — run: python upload.py --login"
    try:
        body = page.inner_text("body", timeout=10000)
    except Exception:
        body = ""
    m = re.search(r"(?:Publication slots available now|Can publish now today:|Today you can:)\s*(\d+)", body, re.I)
    if m and int(m.group(1)) == 0:
        return "limit"

    file_input = page.locator('input[type="file"]#fileupload, input[type="file"][name="Filedata"]').first
    try:
        file_input.wait_for(state="attached", timeout=20000)
    except Exception:
        return "No file input found on 35photo upload page"
    print("  Choosing file...")
    file_input.set_input_files(str(image_path))

    # The photo's card (Genre/Title/Tags) appears once 35photo has the file
    title_box = page.locator('input.photoData[placeholder="Title"], input[placeholder="Title"]').first
    try:
        title_box.wait_for(state="visible", timeout=90000)
    except Exception:
        return "photo card did not appear after choosing the file (upload not accepted?)"
    page.wait_for_timeout(1500)

    print("  Setting metadata: genre, title, tags, description, adult flag...")
    if category:
        try:
            page.locator("select.photoData").first.select_option(label=category, timeout=8000)
            print(f"    Genre: {category}")
        except Exception as e:
            print(f"    WARNING: genre '{category}' not set: {str(e).splitlines()[0][:80]}")
    try:
        title_box.fill(title, timeout=8000)
    except Exception as e:
        return f"Could not fill title: {str(e).splitlines()[0][:100]}"

    try:
        tag_input = page.locator('input.upload-tags-input, input[placeholder="Add a tag..."]').first
        tag_input.click(timeout=5000)
        for tag in tags:
            page.keyboard.type(tag, delay=30)
            page.keyboard.press("Enter")
            page.wait_for_timeout(200)
    except Exception as e:
        print(f"    WARNING: could not type tags: {str(e).splitlines()[0][:80]}")

    # Description and the 18+ checkbox are behind "More options"
    try:
        page.get_by_role("button", name="More options").first.click(timeout=5000)
        page.wait_for_timeout(1000)
    except Exception:
        pass
    try:
        page.locator('textarea.photoData[placeholder="Description"], textarea[placeholder="Description"]').first.fill(desc_full, timeout=8000)
    except Exception as e:
        print(f"    WARNING: could not fill description: {str(e).splitlines()[0][:80]}")
    if nsfw:
        try:
            adult = page.locator("input.checkboxOne").first
            if not adult.is_checked():
                adult.check(timeout=5000)
            print(f"    Adult content 18+: {'on' if adult.is_checked() else 'NOT SET'}")
            if not adult.is_checked():
                return "Could not tick 'Adult content 18+' — not publishing"
        except Exception as e:
            return f"Could not tick 'Adult content 18+' — not publishing ({str(e).splitlines()[0][:80]})"
    page.wait_for_timeout(1000)

    if no_submit:
        print("  --no-submit: skipping publish")
        return "no_submit"

    # ── Publish immediately (never queue) ──
    # 2026-11-12: the button is now "Publish photo" (next to "Queue photo");
    # it sends POST ...type2=ajaxUploaderVer1_dataSave. Only THAT request's
    # answer counts — the page's tracking pings (ga_beacon/growth_beacon)
    # answer too and made PH-2026-245 look published when the save request
    # had actually been dropped on the flaky route to 35photo (2026-11-11).
    print("  Publishing (Publish photo)...")
    save = {}

    def _resp(r):
        if "ajaxUploaderVer1_dataSave" in r.url:
            save.setdefault("status", r.status)

    def _fail(r):
        if "ajaxUploaderVer1_dataSave" in r.url:
            save.setdefault("fail", r.failure or "request failed")

    page.on("response", _resp)
    page.on("requestfailed", _fail)
    page.once("dialog", lambda d: d.accept())
    try:
        btn = page.locator('button:text-is("Publish photo"), button.up-publish-now, button:text-is("Publish now")').first
        btn.click(timeout=8000)
        deadline = time.time() + 90
        while not save and time.time() < deadline:
            page.wait_for_timeout(500)
    except Exception as e:
        return f"could not click 'Publish photo' ({str(e).splitlines()[0][:100]})"
    finally:
        for ev, fn in (("response", _resp), ("requestfailed", _fail)):
            try:
                page.remove_listener(ev, fn)
            except Exception:
                pass
    if "status" not in save:
        return f"publish request got no answer from 35photo ({save.get('fail', 'no response in 90s')} — connection dropped)"
    if save["status"] >= 400:
        return f"35photo rejected the publish (HTTP {save['status']})"
    page.wait_for_timeout(5000)
    return "published"


def upload_to_35photo(page, row, desc_full, tags, image_path, no_submit=False, handle="rozmanerik"):
    """
    Automate 35photo.pro photo upload via the "UPLOAD PHOTOS" page's "Publish now".
    Returns {"success": bool, "url_35p": str, "error": str, "attempt": int}

    Rebuilt 2026-10-17: the old flow went through the delayed-publication
    page, which silently queued PH-2026-218..220 (they never appeared) while
    this function reported SUCCESS. Now: snapshot the profile, publish via the
    immediate form, then confirm the new photo on the profile (real URL, not
    "UPLOADED"). Not confirmed → fresh attempt, up to P35_MAX_ATTEMPTS; the
    profile is checked before every retry so a photo that did land is never
    uploaded twice (from the VPS ~1 in 2 new connections to 35photo are
    silently dropped). If the profile itself can't be loaded, a single attempt
    is made and reported unconfirmed (verify_upload.py settles it later).
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_35p": "", "error": "No image file available"}

    check_title = row.get("title", "").strip() or get_effective_title(row)
    before = None
    if not no_submit:
        print("  Checking 35photo profile (pre-upload snapshot)...")
        before = _35p_profile_ids(page, handle)
        if before is None:
            print("    WARNING: 35photo profile didn't load — the publish can't be confirmed, single attempt only")

    last_err = ""
    for attempt in range(1, P35_MAX_ATTEMPTS + 1):
        if attempt > 1:
            print(f"  ── 35photo attempt {attempt}/{P35_MAX_ATTEMPTS} ──")
        outcome = _35p_attempt(page, row, desc_full, tags, image_path, no_submit)
        if outcome == "no_submit":
            return {"success": True, "url_35p": "NO_SUBMIT", "error": ""}
        if outcome == "limit":
            return {"success": False, "url_35p": "", "error": "35photo daily upload limit reached (no publication slots left today)"}
        if outcome.startswith("Not logged"):
            return {"success": False, "url_35p": "", "error": outcome}

        if before is None:
            if outcome == "published":
                print("  Upload complete (not confirmed on the profile)")
                return {"success": True, "url_35p": "UPLOADED", "error": "", "attempt": attempt}
            return {"success": False, "url_35p": "", "error": f"{outcome}; profile unreachable, not retrying"}

        # Confirm on the profile — even when the POST failed, it may still have
        # landed, and then retrying would create a duplicate.
        print("  Confirming on the 35photo profile...")
        url, loaded = _35p_find_new(page, handle, before, check_title)
        if not url and loaded:
            page.wait_for_timeout(30000)
            url, loaded = _35p_find_new(page, handle, before, check_title)
        if url:
            note = f" (attempt {attempt}/{P35_MAX_ATTEMPTS})" if attempt > 1 else ""
            print(f"  35photo post confirmed{note}: {url}")
            return {"success": True, "url_35p": url, "error": "", "attempt": attempt}
        if not loaded:
            if outcome == "published":
                print("  Upload complete (profile unreachable — not confirmed)")
                return {"success": True, "url_35p": "UPLOADED", "error": "", "attempt": attempt}
            return {"success": False, "url_35p": "",
                    "error": f"{outcome}; profile unreachable, not retrying (could duplicate)"}
        last_err = outcome if outcome != "published" else "35photo accepted the upload, but the photo never appeared on the profile"
        print(f"    35photo attempt {attempt} not published: {last_err}")

    return {"success": False, "url_35p": "",
            "error": f"publish not confirmed after {P35_MAX_ATTEMPTS} attempts — last: {last_err}"}


# ── YouPic Upload ─────────────────────────────────────────────
# Flow mapped live 2026-10-15 (test post uploaded, then deleted):
#   /organizer → "Upload Media" (native file chooser) → /organizer/draft form →
#   a.send-button publishes → redirect back to /organizer/.
# Free account: ONE upload per 24h. While the cap is active the organizer
# shows a "Next Upload HH:MM" countdown instead of the upload area — that is
# reported as deferred (not FAILED) and never retried in the same run.
# "Congrats! <badge>" popups appear at random and block clicks; they are
# closed via their footer button before every important step.
YOUPIC_CATEGORY_MAP = {
    # category_35p → YouPic category label
    "female portrait":   "Portrait",
    "portrait":          "Portrait",
    "fine nudes":        "Nude",
    "city/architecture": "Architecture",
}
YOUPIC_CATEGORY_MAP_500PX = {
    # fallback when category_35p is empty
    "people": "Portrait", "nude": "Nude", "city and architecture": "Architecture",
    "city & street": "Street", "street": "Street", "travel": "Travel", "fashion": "Fashion",
}
YOUPIC_TAG_LIMIT = 15
YOUPIC_PLAN_CAP = "Unlock more uploads"   # organizer text when the plan's uploads are used up


def youpic_dismiss_popups(page):
    """Close any 'Congrats! <badge>' popups. Never raises."""
    for _ in range(5):
        try:
            btn = page.locator("footer a.btn.icon")
            if btn.count() == 0 or not btn.first.is_visible():
                return
            btn.first.click(timeout=3000)
            page.wait_for_timeout(800)
        except Exception:
            return


def youpic_photo_ids(page, handle):
    """Set of (portfolio_id, photo_id) links on the profile page. Never raises."""
    try:
        page.goto(f"https://youpic.com/{handle}", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(4000)
        hrefs = page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => a.getAttribute('href'))")
    except Exception:
        return set()
    pat = re.compile(rf"/{re.escape(handle)}/(\d+)/(\d+)/?$", re.I)
    found = set()
    for h in hrefs or []:
        m = pat.search(h or "")
        if m:
            found.add((m.group(1), m.group(2)))
    return found


YOUPIC_LOG = SCRIPT_DIR / "logs" / "youpic.log"


def youpic_history(row_id, result, detail="", source=None):
    """Append one line to logs/youpic.log — the single YouPic history shared
    by upload.py and youpic_catchup.py. Never raises."""
    try:
        if source is None:
            source = "catch-up" if os.environ.get("YOUPIC_CATCHUP") else "upload"
        YOUPIC_LOG.parent.mkdir(exist_ok=True)
        with open(YOUPIC_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {source:<8}  {row_id:<12}  {result:<16}  {detail}\n")
    except Exception:
        pass


def youpic_countdown_secs(body):
    """Seconds left on the organizer's "Next Upload HH:MM" countdown (3600 if unreadable)."""
    m = re.search(r"Next Upload\s*(\d{1,2})\s*:\s*(\d{2})", body or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 if m else 3600


def youpic_schedule_catchup(wait_secs, row_id="", handoff=False):
    """Ask youpic_catchup.py for one one-off Hermes run when the slot frees.
    Skipped when this process IS a catch-up run (it schedules its own
    follow-up). Never raises — the daily safety-net run covers a miss."""
    if os.environ.get("YOUPIC_CATCHUP"):
        return
    try:
        subprocess.run([sys.executable, str(SCRIPT_DIR / "youpic_catchup.py"),
                        "--schedule-in", str(int(wait_secs) + 120)] + (["--row", row_id] if row_id else [])
                       + (["--handoff"] if handoff else []),
                       cwd=SCRIPT_DIR, timeout=90, capture_output=True)
        print("  YouPic catch-up scheduled")
    except Exception as e:
        print(f"  WARNING: could not schedule YouPic catch-up: {e}")


def login_catchup_add(row_id, platform):
    """Hand a row+platform skipped for a logout to login_catchup.py, which
    retries it every few hours. Never raises."""
    try:
        subprocess.run([sys.executable, str(SCRIPT_DIR / "login_catchup.py"), "--add", row_id, platform],
                       cwd=SCRIPT_DIR, timeout=90, capture_output=True)
        print(f"  {PLATFORM_NAMES.get(platform, platform)}: handed to the login catch-up")
    except Exception as e:
        print(f"  WARNING: could not schedule login catch-up for {platform}: {e}")


def _youpic_norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def upload_to_youpic(page, row, desc_full, tags, image_path, no_submit=False, handle="erozman"):
    """
    Automate a YouPic photo upload.
    Returns {"success": bool, "url_youpic": str, "error": str, "deferred": bool}
    deferred=True means the free-tier 24h cap is active — not a failure.
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_youpic": "", "error": "No image file available", "deferred": False}

    title = get_effective_title(row)[:100]
    nsfw = row.get("da_nsfw_flag", "FALSE").strip().upper() == "TRUE"
    cat35 = row.get("category_35p", "").strip().lower()
    cat500 = row.get("category_500px", "").strip().lower()
    category = YOUPIC_CATEGORY_MAP.get(cat35) or YOUPIC_CATEGORY_MAP_500PX.get(cat500) or ""
    location = row.get("location_500px", "").strip()

    # Existing photo ids, so the new post can be identified after publishing
    before = set()
    if not no_submit:
        before = youpic_photo_ids(page, handle)

    print("  Opening YouPic organizer...")
    try:
        page.goto("https://youpic.com/organizer", wait_until="networkidle", timeout=45000)
    except PlaywrightTimeout:
        page.goto("https://youpic.com/organizer", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(3000)

    if "login" in page.url.lower() or "signin" in page.url.lower():
        return {"success": False, "url_youpic": "", "deferred": False,
                "error": "Not logged into YouPic — run: python upload.py --login"}
    youpic_dismiss_popups(page)

    # ── Free-tier cap check ──────────────────────────────────
    try:
        body = page.inner_text("body", timeout=5000)
    except Exception:
        body = ""
    if "Next Upload" in body:
        secs = youpic_countdown_secs(body)
        return {"success": False, "url_youpic": "", "deferred": True, "wait_secs": secs,
                "error": f"Free-tier 24h upload cap active (next slot in {secs // 3600}h{secs % 3600 // 60:02d})"}

    if YOUPIC_PLAN_CAP in body and "Upload Media" not in body:
        return {"success": False, "url_youpic": "", "deferred": True, "wait_secs": 6 * 3600,
                "error": "YouPic's upload limit for this plan is reached"}

    # An earlier try can time out here and still have gone through — never
    # post the same title twice (the organizer lists the newest posts).
    if not no_submit and title and title.lower() in {ln.strip().lower() for ln in body.splitlines()}:
        print("  YouPic: a post with this title is already there — not posting it again")
        return {"success": True, "url_youpic": "UPLOADED", "error": "", "deferred": False}

    # ── Choose file ──────────────────────────────────────────
    print("  Uploading file...")
    try:
        with page.expect_file_chooser(timeout=10000) as fc:
            page.get_by_text("Upload Media", exact=True).first.click(timeout=8000)
        fc.value.set_files(str(image_path))
    except Exception as e:
        return {"success": False, "url_youpic": "", "deferred": False,
                "error": f"Could not open file chooser: {e}"}
    try:
        page.wait_for_url("**/organizer/draft**", timeout=30000)
    except PlaywrightTimeout:
        return {"success": False, "url_youpic": "", "deferred": False,
                "error": "Draft form did not open after choosing the file"}
    page.wait_for_timeout(WAIT_TIMES.get("youpic", 10000))
    youpic_dismiss_popups(page)

    # ── Metadata ─────────────────────────────────────────────
    print("  Setting metadata: title, description, category, location...")
    try:
        page.locator('input[maxlength="100"]').first.fill(title, timeout=8000)
    except Exception as e:
        print(f"    WARNING: Could not fill title: {e}")

    # Description is a contenteditable; '#word' becomes a tag. Typed line by
    # line with Shift+Enter (a bare "\n" collapsed in the 2026-10-15 test and
    # glued the first hashtag onto the last word). Each line keeps a trailing
    # space so words never fuse even if the editor drops the line break.
    hashtags = []
    for t in tags[:YOUPIC_TAG_LIMIT]:
        h = re.sub(r"[^\w]", "", t, flags=re.UNICODE)
        if h and h.lower() not in [x.lower() for x in hashtags]:
            hashtags.append(h)
    lines = desc_full.split("\n")
    if hashtags:
        lines += ["", " ".join(f"#{h}" for h in hashtags)]
    try:
        youpic_dismiss_popups(page)
        ed = page.locator(".editor").nth(0)
        ed.click(timeout=8000)
        for i, line in enumerate(lines):
            if line:
                page.keyboard.type(line + " ", delay=15)
            if i < len(lines) - 1:
                page.keyboard.press("Shift+Enter")
        page.keyboard.press("Escape")  # close any tag-autocomplete popup
    except Exception as e:
        print(f"    WARNING: Could not fill description: {e}")

    if category:
        try:
            youpic_dismiss_popups(page)
            page.locator("select").first.select_option(label=category, timeout=8000)
        except Exception as e:
            print(f"    WARNING: Could not select category '{category}': {e}")

    # Location: typed into the second editor, then picked from the
    # autocomplete — exact match first (same lesson as 500px, 2026-10-11:
    # "San Francisco" must not pick "San Francisco Coacalco"), then a
    # prefix match ("Tel-Aviv" → "Tel Aviv-Yafo, Israel"), then the first.
    if location:
        try:
            youpic_dismiss_popups(page)
            page.locator(".editor").nth(1).click(timeout=8000)
            page.keyboard.type(location, delay=50)
            page.wait_for_timeout(2500)
            opts = page.locator(".CompleterView .entry.place-formatted")
            n = opts.count()
            if n:
                q = _youpic_norm(location)
                names = [opts.nth(i).inner_text() for i in range(n)]
                cities = [_youpic_norm(t.split("\n")[0].split(",")[0]) for t in names]
                idx = next((i for i, c in enumerate(cities) if c == q), None)
                if idx is None:
                    idx = next((i for i, c in enumerate(cities) if c.startswith(q)), 0)
                print(f"    Location: {names[idx].strip()}")
                opts.nth(idx).click(timeout=5000)
            else:
                print(f"    WARNING: no location suggestions for '{location}'")
        except Exception as e:
            print(f"    WARNING: Could not set location: {e}")

    if nsfw:
        try:
            youpic_dismiss_popups(page)
            tog = page.locator('label:has(p:text-is("Adult Content (NSFW)")) .Toggle').first
            if " on" not in f" {tog.get_attribute('class') or ''} ":
                tog.click(timeout=5000)
                page.wait_for_timeout(500)
            state = "on" if " on" in f" {tog.get_attribute('class') or ''} " else "OFF"
            print(f"    Adult content: {state}")
            if state != "on":
                return {"success": False, "url_youpic": "", "deferred": False,
                        "error": "Could not set Adult Content (NSFW) toggle — not publishing"}
        except Exception as e:
            return {"success": False, "url_youpic": "", "deferred": False,
                    "error": f"Could not set Adult Content (NSFW) toggle — not publishing: {e}"}

    page.wait_for_timeout(1000)
    if no_submit:
        print("  --no-submit: skipping publish (draft is discarded when the browser closes)")
        return {"success": True, "url_youpic": "NO_SUBMIT", "error": "", "deferred": False}

    # ── Publish ──────────────────────────────────────────────
    # Clicking publish returns to /organizer/ immediately and uploads the
    # photo in the background as POST /api/media ("Uploading 1 remaining").
    # Success = that request answers 2xx. Navigating away before then aborts
    # it (confirmed 2026-10-15: the post silently never appeared), and a
    # refused connection (YouPic's IPv6 endpoint was flaky that day) leaves
    # the spinner going forever — both must be FAILED, not SUCCESS.
    print("  Publishing...")
    media = {}

    def _yp_req(r):
        if "/api/media" in r.url and r.method == "POST":
            media["started"] = True

    def _yp_resp(r):
        if "/api/media" in r.url and r.request.method == "POST":
            media["status"] = r.status

    def _yp_fail(r):
        if "/api/media" in r.url and r.method == "POST":
            media["fail"] = r.failure or "request failed"

    page.on("request", _yp_req)
    page.on("response", _yp_resp)
    page.on("requestfailed", _yp_fail)
    try:
        for _ in range(3):
            youpic_dismiss_popups(page)
            try:
                page.locator("a.send-button").first.click(timeout=8000)
            except Exception:
                continue
            for _ in range(20):  # up to ~10s for the upload request to start
                if media:
                    break
                page.wait_for_timeout(500)
            if media:
                break
        if not media:
            return {"success": False, "url_youpic": "", "deferred": False,
                    "error": "Clicked publish but YouPic never started the upload — not published"}
        deadline = time.time() + WAIT_TIMES.get("youpic_publish", 300000) / 1000
        while "status" not in media and "fail" not in media and time.time() < deadline:
            page.wait_for_timeout(1000)
    finally:
        for ev, fn in (("request", _yp_req), ("response", _yp_resp), ("requestfailed", _yp_fail)):
            try:
                page.remove_listener(ev, fn)
            except Exception:
                pass
    if "fail" in media:
        return {"success": False, "url_youpic": "", "deferred": False,
                "error": f"YouPic upload request failed ({media['fail']}) — not published"}
    if "status" not in media:
        return {"success": False, "url_youpic": "", "deferred": False,
                "error": "YouPic upload did not finish within 5 min — not published"}
    if not 200 <= media["status"] < 300:
        return {"success": False, "url_youpic": "", "deferred": False,
                "error": f"YouPic rejected the upload (HTTP {media['status']}) — not published"}
    print(f"    Upload accepted (HTTP {media['status']})")
    page.wait_for_timeout(5000)

    after = youpic_photo_ids(page, handle)
    new = sorted(after - before, key=lambda x: int(x[1]), reverse=True)
    if new:
        url = f"https://youpic.com/{handle}/{new[0][0]}/{new[0][1]}"
        print(f"  YouPic post published: {url}")
        return {"success": True, "url_youpic": url, "error": "", "deferred": False}
    print("    WARNING: published, but the new post's URL could not be found on the profile")
    return {"success": True, "url_youpic": "UPLOADED", "error": "", "deferred": False}


# ── VK Upload (Playwright) ────────────────────────────────────
def goto_with_retries(page, url, tries=4, timeout=45000, pause_ms=5000):
    """page.goto that survives both a slow page (PlaywrightTimeout) and a
    network-level failure (playwright Error such as net::ERR_TIMED_OUT, which
    is NOT a PlaywrightTimeout). Confirmed 2026-10-18: VK's feed failed with
    net::ERR_TIMED_OUT twice in one run (main + retry pass) and the old
    timeout-only reload never fired. Returns True once loaded."""
    for i in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return True
        except Exception as e:
            first = str(e).splitlines()[0][:90] if str(e) else type(e).__name__
            print(f"    (load attempt {i + 1}/{tries} for {url} failed: {first})")
            if i < tries - 1:
                page.wait_for_timeout(pause_ms)
    return False


def vk_wall_post_ids(page, handle):
    """(owner_id, {post ids}) listed on the VK profile wall, or (None, None)
    if it couldn't be loaded."""
    h = (handle or "").strip().lstrip("@")
    if not h or not goto_with_retries(page, f"https://vk.com/{h}", tries=3, timeout=40000):
        return None, None
    page.wait_for_timeout(4000)
    try:
        hrefs = page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => a.href)")
    except Exception:
        return None, None
    found = [m for m in (re.search(r"/wall(\d+)_(\d+)", x) for x in hrefs) if m]
    if not found:
        return None, None
    owner = found[0].group(1)
    return owner, {int(m.group(2)) for m in found if m.group(1) == owner}


def vk_post_has_photo(page, url):
    """True if the post page shows a photo-sized image (False on a missing post)."""
    if not goto_with_retries(page, url, tries=3, timeout=40000):
        return None
    page.wait_for_timeout(4000)
    try:
        return page.evaluate(
            "() => [...document.querySelectorAll('img')].filter(i => i.getBoundingClientRect().width > 250).length") > 0
    except Exception:
        return None


def upload_to_vk(page, desc_full, image_path, vk_tag_people="", vk_groups="", vk_group_caption="", film_info="", photographer="", model_name="", mua_name="", studio_name="", no_submit=False):
    """
    Post a photo to the VK wall via browser automation, then suggest to VK groups.
    Flow: feed → Create post → write caption → upload photo → Next → Publish → groups.
    Returns {"success": bool, "url_vk": str, "error": str, "vk_groups_result": str}
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_vk": "", "error": "No image file available"}

    # Snapshot the wall first so the publish can be confirmed afterwards —
    # 2026-10-19 (PH-2026-222) the Publish click silently didn't take and the
    # old code still reported "Wall post created".
    wall_before = None
    if not no_submit and photographer:
        print("  Checking VK wall (pre-post snapshot)...")
        _owner, wall_before = vk_wall_post_ids(page, photographer)
        if wall_before is None:
            print("    WARNING: VK wall didn't load — the post can't be confirmed")

    # Navigate to VK feed
    print("  Opening VK feed...")
    # Slow/contended sessions (observed 2026-09-17, PH-2026-195) and dropped
    # connections on the route to VK (2026-10-18, net::ERR_TIMED_OUT) — retry.
    if not goto_with_retries(page, "https://vk.com/feed", tries=4, timeout=45000):
        return {"success": False, "url_vk": "", "error": "Could not load VK feed after 4 attempts (timeout / connection dropped)"}
    page.wait_for_timeout(3000)

    # Check if logged in (VK redirects to login page if not)
    if "/login" in page.url or "/authorize" in page.url:
        return {"success": False, "url_vk": "", "error": "Not logged into VK — run --login first"}

    # VK's feed can finish "domcontentloaded" while the actual feed content
    # (and the "Create" trigger) is still hydrating -- observed live
    # 2026-09-10 as the page appearing stuck before the Create dropdown
    # ever showed up. Wait explicitly for something feed-shaped to appear,
    # and reload once if it doesn't, instead of relying on a single fixed
    # sleep and hoping the click below happens to land on time.
    # NOTE: `text=` shorthand cannot be mixed into a comma-joined CSS
    # selector string (confirmed live 2026-09-06: "Unexpected token '='")
    # -- each selector engine needs its own locator call.
    def _create_trigger_visible(timeout_ms):
        for selector in ('text="Create post"', 'button:has-text("Create")', '[role="button"]:has-text("Create")'):
            try:
                page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
                return True
            except PlaywrightTimeout:
                continue
        return False

    if not _create_trigger_visible(10000):
        print("    Feed still not ready after 10s — reloading...")
        try:
            page.reload(wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
        except Exception:
            pass
        _create_trigger_visible(15000)  # fall through regardless — the Create-click block below has its own diagnostics/fallbacks

    # Click "Create" button, then select "Post" from the dropdown.
    # VK's UI changed from a single "Create post" button to a "Create"
    # dropdown with Post/Clips/Videos/Story options (confirmed live via
    # screenshot, 2026-09-01). The old fallback selector here matched the
    # "Create" button, opened the dropdown, and stopped -- it never
    # selected "Post", leaving the page on an unclosed menu instead of the
    # actual compose form. That's the real cause of the intermittent
    # wall-post failures (caption box not found, photo never attaching),
    # not a timing issue.
    print("  Creating new post...")
    try:
        create_btn = page.locator('text="Create post"').first
        create_btn.click(timeout=3000)
    except Exception:
        # Tag-agnostic: confirmed live 2026-09-06 the "+ Create" trigger is
        # very likely not a real <button> element (a styled div/component
        # is common in VK's UI), which is exactly why the old
        # `button:has-text("Create")` selector never matched anything.
        # Try each selector engine separately -- mixing Playwright's
        # `text=` shorthand into a comma-joined CSS selector string is
        # invalid (confirmed live 2026-09-06: "Unexpected token '='"),
        # each style has to be its own locator call, not one combined string.
        clicked = False
        for selector in ('button:has-text("Create")', '[role="button"]:has-text("Create")'):
            try:
                page.locator(selector).first.click(timeout=2000)
                clicked = True
                break
            except Exception:
                continue
        if not clicked:
            try:
                page.get_by_text("Create", exact=False).first.click(timeout=5000)
                clicked = True
            except Exception as e:
                diag = page.evaluate("""() => {
                    return Array.from(document.querySelectorAll('button, [role="button"], a, div'))
                        .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && r.top < 400 && el.children.length <= 2; })
                        .map(el => el.textContent.trim())
                        .filter(t => t.length > 0 && t.length < 25)
                        .slice(0, 20);
                }""")
                print(f"    Visible short-text elements near top of page: {diag}")
                return {"success": False, "url_vk": "", "error": f"Could not find 'Create' trigger: {e}"}
        page.wait_for_timeout(800)
        # "Post" is the first item in the dropdown (icon + label). VK is
        # mid-migration between component libraries (old "vkui" prefixed
        # classes vs a new "vkit" prefixed one) and intermittently renders
        # a second, visually-hidden accessibility span with the same exact
        # text ("vkuiVisuallyHidden__host") ahead of the real, visible menu
        # item in DOM order. `.first` on a plain text match grabs that
        # hidden span and the click times out waiting for it to become
        # enabled -- confirmed live 2026-09-10 (PH-2026-189): the resolved
        # element was literally `<span class="vkuiVisuallyHidden__host ...">`.
        # Iterate matches and click the first one that's actually visible
        # with real dimensions, instead of trusting DOM order.
        try:
            post_items = page.get_by_text("Post", exact=True)
            clicked = False
            for i in range(post_items.count()):
                candidate = post_items.nth(i)
                if not candidate.is_visible():
                    continue
                box = candidate.bounding_box()
                if not box or box["width"] < 5 or box["height"] < 5:
                    continue
                candidate.click(timeout=5000)
                clicked = True
                break
            if not clicked:
                raise Exception("No visible 'Post' menu item found among matches")
        except Exception as e:
            diag = page.evaluate("""() => {
                return Array.from(document.querySelectorAll('*'))
                    .filter(el => { const r = el.getBoundingClientRect(); return el.children.length === 0 && r.width > 0 && r.height > 0; })
                    .map(el => el.textContent.trim())
                    .filter(t => t.length > 0 && t.length < 25)
                    .slice(0, 20);
            }""")
            print(f"    Visible leaf-element text after clicking Create: {diag}")
            return {"success": False, "url_vk": "", "error": f"Found 'Create' but could not click 'Post' in dropdown: {e}"}
    page.wait_for_timeout(2000)

    # Handle "saved draft" dialog — click "Start over" if it appears
    try:
        start_over = page.locator('text="Start over"')
        if start_over.count() > 0 and start_over.first.is_visible():
            print("    Draft dialog found — clicking 'Start over'")
            start_over.first.click()
            page.wait_for_timeout(2000)
    except Exception:
        pass

    # Split desc_full at the signature separator so @mentions land between
    # the caption body and the social links block.
    _SIG_SEP = "\n\n---\n"
    if _SIG_SEP in desc_full:
        _cap_body, _signature = desc_full.split(_SIG_SEP, 1)
        _signature = _SIG_SEP + _signature
    else:
        _cap_body, _signature = desc_full, ""

    # Wait for the post dialog contenteditable to appear before trying to fill it
    try:
        page.wait_for_selector('[contenteditable="true"]', timeout=10000)
    except Exception:
        pass

    # Fill caption body FIRST (before photo upload)
    print("  Writing caption...")
    try:
        caption_ok = page.evaluate("""(text) => {
            const vh = window.innerHeight;
            // Find contenteditable elements within the visible viewport
            const candidates = document.querySelectorAll(
                '[contenteditable="true"], [role="textbox"]'
            );
            let best = null;
            let bestArea = 0;
            for (const el of candidates) {
                const r = el.getBoundingClientRect();
                // Must be visible, reasonably sized, and within the viewport
                if (r.width > 100 && r.height > 15 && r.top > 50 && r.top < vh) {
                    const area = r.width * r.height;
                    if (area > bestArea) {
                        best = el;
                        bestArea = area;
                    }
                }
            }
            if (best) {
                best.focus();
                best.click();
                // Use execCommand to insert text (works with contenteditable)
                document.execCommand('insertText', false, text);
                return {found: true, tag: best.tagName, class: best.className?.substring(0, 80),
                        rect: {top: best.getBoundingClientRect().top,
                               width: best.getBoundingClientRect().width}};
            }
            return {found: false};
        }""", _cap_body)
        print(f"    Caption area: {caption_ok}")
        if not caption_ok.get("found"):
            # Fallback: click placeholder text directly, then type
            placeholder = page.locator('text="Write something here..."').first
            placeholder.click(timeout=3000)
            page.wait_for_timeout(300)
            page.keyboard.type(_cap_body, delay=10)
    except Exception as e:
        print(f"    WARNING: Could not fill caption: {e}")

    page.wait_for_timeout(1000)

    # @mention tagging — typed here so they appear between caption and signature
    if vk_tag_people:
        mentions = [h.strip() for h in vk_tag_people.split(",") if h.strip()]
        if mentions:
            print(f"  Tagging {len(mentions)} people via @mentions...")
            for i, mention in enumerate(mentions):
                handle = mention if mention.startswith("@") else f"@{mention}"
                print(f"    Typing: {handle}")
                if i == 0:
                    page.keyboard.press("Enter")
                    page.keyboard.press("Enter")
                    page.keyboard.type("With: ", delay=50)
                else:
                    page.keyboard.type(" ", delay=50)
                page.keyboard.type(handle, delay=50)
                page.wait_for_timeout(3000)

                bare = mention.lstrip("@")
                picked = page.evaluate(r"""(q) => {
                    const els = document.querySelectorAll('*');
                    const matches = [];
                    for (const el of els) {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        if (r.height < 25 || r.height > 80) continue;
                        if (r.width < 100) continue;
                        const text = el.textContent.trim();
                        if (!text.toLowerCase().includes('@' + q.toLowerCase())) continue;
                        if (text.length > 120) continue;
                        if (el.isContentEditable) continue;
                        matches.push({
                            text: text.substring(0, 80),
                            top: Math.round(r.top),
                            x: r.left + r.width / 2,
                            y: r.top + r.height / 2
                        });
                    }
                    if (matches.length === 0) return {ok: false, reason: 'no suggestion outside caption'};
                    matches.sort((a, b) => a.top - b.top);
                    return {ok: true, x: matches[0].x, y: matches[0].y, text: matches[0].text};
                }""", bare)

                if picked.get("ok"):
                    page.mouse.click(picked["x"], picked["y"])
                    print(f"    Selected: {picked.get('text')}")
                else:
                    print(f"    WARNING: No suggestion for @{bare} — {picked.get('reason')}")
                page.wait_for_timeout(1000)

    # Type the signature block (---\nsocial links) after the mentions
    if _signature:
        page.keyboard.type(_signature, delay=5)

    # Upload file — use expect_file_chooser to intercept native file picker
    print("  Uploading photo...")
    try:
        with page.expect_file_chooser(timeout=5000) as fc_info:
            # Click "Upload from device" to trigger the native file picker
            upload_btn = page.locator('text="Upload from device"').first
            upload_btn.click(timeout=3000)
        file_chooser = fc_info.value
        file_chooser.set_files(image_path)
        print(f"    Photo file set via file chooser")
    except Exception as e:
        print(f"    File chooser approach failed: {e}")
        # Fallback: try setting file input directly
        file_input = page.locator('input[type="file"]')
        if file_input.count() > 0:
            file_input.last.set_input_files(image_path)
            print(f"    Fallback: file set on input directly")
        else:
            return {"success": False, "url_vk": "", "error": "Could not upload file"}

    # Wait for photo to process. A flat sleep here raced VK's actual upload
    # time live 2026-09-17 (PH-2026-195): "Next" got clicked before the
    # photo attached, and the post-Next attachment check below then failed
    # with nothing to attach. Poll for the same <img>-in-compose evidence
    # that check already uses, so we click "Next" as soon as it's actually
    # ready instead of on a fixed clock -- faster on a normal run, and
    # tolerant of a slow one up to WAIT_TIMES["vk"].
    print("  Waiting for photo to process...")

    def _photo_attached():
        return page.evaluate("""() => {
            const compose = document.querySelector('[class*="PostForm"],[class*="wall_post"],[class*="compose"]');
            return !!(compose && compose.querySelectorAll('img').length > 0);
        }""")

    _elapsed = 0
    _poll_ms = 1000
    while _elapsed < WAIT_TIMES["vk"]:
        if _photo_attached():
            break
        page.wait_for_timeout(_poll_ms)
        _elapsed += _poll_ms

    # Click "Next" button
    print("  Clicking Next...")
    try:
        next_btn = page.locator('button:has-text("Next")').first
        next_btn.click(timeout=5000)
    except Exception:
        return {"success": False, "url_vk": "", "error": "Could not find Next button"}
    page.wait_for_timeout(2000)

    if no_submit:
        print("  --no-submit: skipping publish")
        wall_url = "NO_SUBMIT"
    else:
        # Verify a photo is actually attached before publishing -- this
        # function previously had no verification at all (just a flat 5s
        # wait and an unconditional "success"). Same <img>-detection
        # pattern already proven in suggest_post_to_vk_group().
        photo_check = page.evaluate("""() => {
            const compose = document.querySelector('[class*="PostForm"],[class*="wall_post"],[class*="compose"]');
            if (compose) {
                const imgs = compose.querySelectorAll('img');
                if (imgs.length > 0) return {found: true, count: imgs.length, scope: 'compose'};
            }
            const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
            const visible = dialogs.filter(d => {
                const r = d.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });
            if (visible.length > 0) {
                const imgs = visible[visible.length - 1].querySelectorAll('img');
                if (imgs.length > 0) return {found: true, count: imgs.length, scope: 'dialog'};
            }
            return {found: false, count: 0, scope: 'none'};
        }""")
        print(f"    Photo attachment check: {photo_check}")
        if not photo_check.get("found"):
            return {"success": False, "url_vk": "", "error": "No photo attachment detected before publish"}

        # Click "Publish" button
        print("  Publishing...")
        try:
            pub_btn = page.locator('button:has-text("Publish"), [class*="publish"]').first
            pub_btn.click(timeout=5000)
        except Exception:
            return {"success": False, "url_vk": "", "error": "Could not find Publish button"}
        page.wait_for_timeout(5000)
        # Confirm on the wall: a post id that wasn't there before, with a
        # photo. Safe to navigate away here — the group-suggestion loop below
        # does its own goto per group.
        wall_url = ""
        if wall_before is not None:
            after = None
            for extra_wait in (0, 15000):          # VK can take a moment to list it
                page.wait_for_timeout(extra_wait)
                owner, after = vk_wall_post_ids(page, photographer)
                if after is None:
                    break
                new_ids = sorted(after - wall_before, reverse=True)
                if new_ids:
                    wall_url = f"https://vk.com/wall{owner}_{new_ids[0]}"
                    break
            if wall_url:
                if vk_post_has_photo(page, wall_url) is False:
                    # url_vk stays empty: the caller saves any url_vk it gets, which
                    # would mark this broken post as done and skip the retry.
                    return {"success": False, "url_vk": "", "vk_groups_result": "",
                            "error": f"VK wall post {wall_url} was published WITHOUT the photo — delete it before re-uploading"}
                print(f"  Wall post confirmed: {wall_url}")
            elif after is not None:
                return {"success": False, "url_vk": "", "vk_groups_result": "",
                        "error": "Clicked Publish but no new post appeared on the VK wall — not published"}
        if not wall_url:
            print("  Wall post created (not confirmed — VK wall unreachable)")
            wall_url = capture_post_url(page, "VK", handle=photographer) or "UPLOADED"
            if wall_url != "UPLOADED":
                print(f"  Post URL: {wall_url}")

    wall_result = {"success": True, "url_vk": wall_url, "error": "", "vk_groups_result": ""}

    # ── VK Group Posting ──
    if not vk_groups or not vk_groups.strip():
        return wall_result

    group_slugs = [g.strip() for g in vk_groups.split(",") if g.strip()]
    if not group_slugs:
        return wall_result

    # Build group caption — always assembled from parts, never falls back to full wall post
    _grp_parts = []
    if photographer:
        handle = photographer.strip().lstrip("@")
        _grp_parts.append(f"Photographer: @{handle}")
    if credited_model(model_name):
        _grp_parts.append(f"Model: {credited_model(model_name)}")
    if mua_name:
        _grp_parts.append(f"MUA: {mua_name.strip()}")
    if studio_name:
        _grp_parts.append(f"Studio: {studio_name.strip()}")
    if vk_group_caption.strip():
        _grp_parts.append(vk_group_caption.strip())
    if film_info:
        _grp_parts.append(film_info)
    group_caption_text = "\n\n".join(_grp_parts)

    group_results = []
    for slug in group_slugs:
        print(f"\n  ── VK Group: {slug} ──")
        try:
            gr = suggest_post_to_vk_group(page, slug, group_caption_text, image_path, vk_tag_people, no_submit)
        except Exception as e:
            gr = {"success": False, "error": f"Unexpected: {e}"}

        status = "NO_SUBMIT" if gr.get("no_submit") else ("OK" if gr["success"] else "FAILED")
        group_results.append(f"{slug}:{status}")
        write_run_log(f"VK/{slug}", status, pid=get_chromium_pid())

        if gr["success"]:
            print(f"    Group {slug}: OK")
        else:
            print(f"    Group {slug}: FAILED — {gr.get('error', 'unknown')}")

    wall_result["vk_groups_result"] = ",".join(group_results)

    failed_groups = [r for r in group_results if "FAILED" in r]
    if failed_groups:
        wall_result["error"] = f"Wall OK but {len(failed_groups)} group(s) failed"

    ok_count = len(group_results) - len(failed_groups)
    print(f"\n  VK Groups: {ok_count}/{len(group_results)} succeeded")
    return wall_result


def suggest_post_to_vk_group(page, group_slug, caption, image_path, vk_tag_people="", no_submit=False):
    """
    Suggest a post to a VK group (community).
    Flow: group page → Suggest post → write caption → @mentions → upload photo → Next → Submit.
    Returns {"success": bool, "error": str}
    """
    group_url = f"https://vk.com/{group_slug}"
    print(f"    Opening group: {group_url}")
    if not goto_with_retries(page, group_url, tries=3, timeout=30000):
        return {"success": False, "error": f"Could not load {group_url} after 3 attempts (timeout / connection dropped)"}
    page.wait_for_timeout(3000)

    # Dismiss "Leave without saving?" dialog if VK shows it after navigating away
    # from a previous group's unsaved compose session
    try:
        leave_btn = page.locator('button:has-text("Leave without saving")')
        if leave_btn.count() > 0:
            leave_btn.first.click(timeout=3000)
            print(f"    Dismissed 'Leave without saving?' dialog")
            page.wait_for_timeout(1000)
    except Exception:
        pass

    # Check the page loaded (not a 404 or redirect)
    if "/404" in page.url:
        return {"success": False, "error": f"Group not found: {group_slug}"}

    # Click "Suggest post" button — same pattern as "Create post" on the feed page.
    # Groups where Erik has admin/contributor rights (e.g. club101580879,
    # confirmed live 2026-09-01) show a direct "Create" button instead of a
    # suggestion flow -- try that as a last fallback. The submit-button
    # detection further down already has generic fallbacks (dialog position,
    # whole-page text) that don't depend on "Suggest post" specifically, so
    # the rest of the flow should still work even though the entry point
    # differs here.
    print(f"    Clicking 'Suggest post'...")
    try:
        suggest_btn = page.locator('text="Suggest post"').first
        suggest_btn.click(timeout=5000)
    except Exception:
        try:
            suggest_btn = page.locator('text="Suggest a Post"').first
            suggest_btn.click(timeout=5000)
        except Exception:
            try:
                suggest_btn = page.locator('text="Suggest a post"').first
                suggest_btn.click(timeout=5000)
            except Exception:
                try:
                    suggest_btn = page.locator('button:has-text("Create"), [role="button"]:has-text("Create")').first
                    suggest_btn.click(timeout=5000)
                    print(f"      Used 'Create' button (admin/contributor group)")
                except Exception:
                    return {"success": False, "error": f"Could not find 'Suggest post' or 'Create' button in {group_slug}"}
    page.wait_for_timeout(2000)

    # Handle stuck draft — click "Start over" if VK shows a saved draft dialog
    try:
        start_over = page.locator('text="Start over"')
        if start_over.count() > 0 and start_over.first.is_visible():
            print(f"    Draft dialog found — clicking 'Start over'")
            start_over.first.click()
            page.wait_for_timeout(2000)
    except Exception:
        pass

    # Clear any silently-restored draft (VK restores drafts without prompting).
    # If the caption area already has text, or photo attachments exist, clear them
    # before adding new content — otherwise we get duplicate text and a carousel.
    try:
        draft_state = page.evaluate("""() => {
            let hasText = false, hasPhotos = false;
            // Find largest visible contenteditable (caption area)
            for (const el of document.querySelectorAll('[contenteditable="true"],[role="textbox"]')) {
                const r = el.getBoundingClientRect();
                if (r.width > 100 && r.height > 10 && r.top > 50 && r.top < window.innerHeight) {
                    if (el.textContent.trim().length > 0) { hasText = true; break; }
                }
            }
            // Any img tags inside the compose area indicate an attached photo
            const compose = document.querySelector('[class*="PostForm"],[class*="wall_post"],[class*="compose"]');
            if (compose && compose.querySelectorAll('img').length > 0) hasPhotos = true;
            return { hasText, hasPhotos };
        }""")
        if draft_state.get("hasText") or draft_state.get("hasPhotos"):
            print(f"    Silent draft detected (text={draft_state['hasText']}, photos={draft_state['hasPhotos']}) — clearing...")
            if draft_state.get("hasText"):
                # Focus and select-all-delete the caption area
                page.evaluate("""() => {
                    for (const el of document.querySelectorAll('[contenteditable="true"],[role="textbox"]')) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 100 && r.height > 10 && r.top > 50 && r.top < window.innerHeight) {
                            el.focus(); el.click();
                            document.execCommand('selectAll');
                            document.execCommand('delete');
                            break;
                        }
                    }
                }""")
                page.wait_for_timeout(300)
            if draft_state.get("hasPhotos"):
                # Click every visible remove/close/delete button in the compose area
                removed = page.evaluate("""() => {
                    let count = 0;
                    for (const el of document.querySelectorAll('button,[role="button"]')) {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0) continue;
                        const lbl = (el.getAttribute('aria-label') || '').toLowerCase();
                        const cls = (el.className || '').toLowerCase();
                        const txt = (el.textContent || '').trim().toLowerCase();
                        if (lbl.includes('remove') || lbl.includes('delete') || lbl.includes('close') ||
                            cls.includes('remove') || cls.includes('delete') ||
                            txt === '×' || txt === '✕' || txt === 'x') {
                            el.click(); count++;
                        }
                    }
                    return count;
                }""")
                print(f"      Clicked {removed} remove button(s) on existing attachments")
                page.wait_for_timeout(1000)
    except Exception as e:
        print(f"    Could not clear silent draft: {e}")

    # Split at signature separator so @mentions land between caption and signature
    _SIG_SEP = "\n\n---\n"
    if _SIG_SEP in caption:
        _cap_body, _signature = caption.split(_SIG_SEP, 1)
        _signature = _SIG_SEP + _signature
    else:
        _cap_body, _signature = caption, ""

    # Write caption body
    print(f"    Writing group caption...")
    try:
        caption_ok = page.evaluate("""(text) => {
            const vh = window.innerHeight;
            const candidates = document.querySelectorAll(
                '[contenteditable="true"], [role="textbox"]'
            );
            let best = null;
            let bestArea = 0;
            for (const el of candidates) {
                const r = el.getBoundingClientRect();
                if (r.width > 100 && r.height > 15 && r.top > 50 && r.top < vh) {
                    const area = r.width * r.height;
                    if (area > bestArea) {
                        best = el;
                        bestArea = area;
                    }
                }
            }
            if (best) {
                best.focus();
                best.click();
                document.execCommand('insertText', false, text);
                return {found: true, tag: best.tagName, class: best.className?.substring(0, 80),
                        rect: {top: best.getBoundingClientRect().top,
                               width: best.getBoundingClientRect().width}};
            }
            return {found: false};
        }""", _cap_body)
        print(f"      Caption area: {caption_ok}")
        if not caption_ok.get("found"):
            placeholder = page.locator('text="Write something here..."').first
            placeholder.click(timeout=3000)
            page.wait_for_timeout(300)
            page.keyboard.type(_cap_body, delay=10)
    except Exception as e:
        print(f"      WARNING: Could not fill caption: {e}")

    page.wait_for_timeout(1000)

    # @mention tagging — inserted between caption body and signature
    if vk_tag_people:
        mentions = [h.strip() for h in vk_tag_people.split(",") if h.strip()]
        for i, mention in enumerate(mentions):
            handle = mention if mention.startswith("@") else f"@{mention}"
            print(f"      Typing mention: {handle}")
            if i == 0:
                page.keyboard.press("Enter")
                page.keyboard.press("Enter")
                page.keyboard.type("With: ", delay=50)
            else:
                page.keyboard.type(" ", delay=50)
            page.keyboard.type(handle, delay=50)
            page.wait_for_timeout(3000)

            bare = mention.lstrip("@")
            picked = page.evaluate(r"""(q) => {
                const els = document.querySelectorAll('*');
                const matches = [];
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    if (r.height < 25 || r.height > 80) continue;
                    if (r.width < 100) continue;
                    const text = el.textContent.trim();
                    if (!text.toLowerCase().includes('@' + q.toLowerCase())) continue;
                    if (text.length > 120) continue;
                    if (el.isContentEditable) continue;
                    matches.push({
                        text: text.substring(0, 80),
                        top: Math.round(r.top),
                        x: r.left + r.width / 2,
                        y: r.top + r.height / 2
                    });
                }
                if (matches.length === 0) return {ok: false, reason: 'no suggestion outside caption'};
                matches.sort((a, b) => a.top - b.top);
                return {ok: true, x: matches[0].x, y: matches[0].y, text: matches[0].text};
            }""", bare)

            if picked.get("ok"):
                page.mouse.click(picked["x"], picked["y"])
                print(f"      Selected: {picked.get('text')}")
            else:
                print(f"      WARNING: No suggestion for @{bare} — {picked.get('reason')}")
            page.wait_for_timeout(1000)

    # Type the signature block after the mentions
    if _signature:
        page.keyboard.type(_signature, delay=5)

    page.wait_for_timeout(1000)

    # Upload photo (same file chooser pattern)
    print(f"    Uploading photo to group...")
    try:
        with page.expect_file_chooser(timeout=5000) as fc_info:
            upload_btn = page.locator('text="Upload from device"').first
            upload_btn.click(timeout=3000)
        file_chooser = fc_info.value
        file_chooser.set_files(image_path)
        print(f"      Photo file set via file chooser")
    except Exception as e:
        print(f"      File chooser approach failed: {e}")
        file_input = page.locator('input[type="file"]')
        if file_input.count() > 0:
            file_input.last.set_input_files(image_path)
            print(f"      Fallback: file set on input directly")
        else:
            return {"success": False, "error": f"Could not upload file to {group_slug}"}

    # Wait for processing — same as wall post
    print(f"    Waiting for photo processing...")
    page.wait_for_timeout(WAIT_TIMES["vk_group"])

    # Click Next — same pattern as wall post
    print(f"    Clicking Next...")
    try:
        next_btn = page.locator('button:has-text("Next")').first
        next_btn.click(timeout=5000)
    except Exception:
        return {"success": False, "error": f"Could not find Next button in {group_slug}"}
    page.wait_for_timeout(5000)

    if no_submit:
        print(f"    --no-submit: skipping suggest")
        return {"success": True, "error": "", "no_submit": True}

    # Enable "Author's name" toggle in the Settings dialog via real mouse click.
    # VK's toggle is a LABEL.vkuiSwitch__host — JS .click() doesn't work, needs page.mouse.click().
    author_info = page.evaluate("""() => {
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
        const visible = dialogs.filter(d => {
            const r = d.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
        if (visible.length === 0) return {status: 'no-dialog'};
        const dialog = visible[visible.length - 1];

        // Primary: VK toggle is LABEL.vkuiSwitch__host — find it directly
        let toggle = dialog.querySelector('label[class*="vkuiSwitch"]');

        // Fallback: label text search → walk up → find any Switch/Toggle class
        if (!toggle) {
            const labelRe = /author.{0,5}name|имя автора|подпись автора/i;
            const all = Array.from(dialog.querySelectorAll('*'));
            for (const el of all) {
                const t = el.textContent.trim();
                if (t.length > 60 || !labelRe.test(t)) continue;
                let parent = el.parentElement;
                for (let i = 0; i < 10; i++) {
                    if (!parent || parent === dialog) break;
                    toggle = parent.querySelector(
                        'label[class*="Switch"], input[type="checkbox"], [role="switch"]'
                    );
                    if (toggle) break;
                    parent = parent.parentElement;
                }
                if (toggle) break;
            }
        }

        if (!toggle) {
            const all = Array.from(dialog.querySelectorAll('*'));
            const clues = [...new Set(all.map(e => e.className).filter(c => typeof c === 'string' && (c.includes('witch') || c.includes('oggle'))))];
            return {status: 'not-found', clues: clues.slice(0, 10)};
        }

        toggle.scrollIntoView({block: 'center', behavior: 'instant'});
        const r = toggle.getBoundingClientRect();
        return {status: 'found', x: r.left + r.width/2, y: r.top + r.height/2,
                cls: toggle.className, tag: toggle.tagName};
    }""")
    print(f"    Author's name toggle: {author_info.get('status')} "
          + (f"({author_info.get('tag')} {author_info.get('cls','')})" if author_info.get('x') else str(author_info.get('clues', ''))))
    if author_info.get('x'):
        page.wait_for_timeout(300)
        page.mouse.click(author_info['x'], author_info['y'])
        print(f"      Clicked toggle at ({author_info['x']:.0f}, {author_info['y']:.0f})")
        page.wait_for_timeout(500)

    # Click the submit button inside the Settings dialog.
    # Strategy: scope search to the topmost visible [role="dialog"] — this avoids matching
    # the group wall's "Suggest post" trigger button which is still in the DOM behind the dialog.
    # Within the dialog: try action-text match first, fall back to bottom-right button.
    print(f"    Submitting suggestion...")
    coords = page.evaluate("""() => {
        // Find topmost visible dialog (Settings dialog opened by Next)
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
        const visible = dialogs.filter(d => {
            const r = d.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });

        if (visible.length > 0) {
            const dialog = visible[visible.length - 1];

            // Try 1: leaf element with action text inside dialog
            const actionRe = /suggest|submit|publish|send|предложить|отправить/i;
            const all = Array.from(dialog.querySelectorAll('*'));
            const textMatches = [];
            for (const el of all) {
                if (el.children.length !== 0) continue;
                const t = el.textContent.trim();
                if (!actionRe.test(t)) continue;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                textMatches.push({el, docY: r.top + window.scrollY, x: r.left + r.width/2, y: r.top + r.height/2, text: t});
            }
            if (textMatches.length > 0) {
                textMatches.sort((a, b) => b.docY - a.docY || b.x - a.x);
                const t = textMatches[0];
                t.el.scrollIntoView({block: 'center', behavior: 'instant'});
                const r2 = t.el.getBoundingClientRect();
                return {x: r2.left + r2.width/2, y: r2.top + r2.height/2, text: t.text, method: 'dialog-text'};
            }

            // Try 2: bottom-right button in dialog (primary action position)
            const btns = Array.from(dialog.querySelectorAll('button, [role="button"]'))
                .filter(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
            if (btns.length > 0) {
                btns.sort((a, b) => {
                    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                    return (rb.top + window.scrollY) - (ra.top + window.scrollY) || rb.right - ra.right;
                });
                const btn = btns[0];
                btn.scrollIntoView({block: 'center', behavior: 'instant'});
                const r2 = btn.getBoundingClientRect();
                return {x: r2.left + r2.width/2, y: r2.top + r2.height/2, text: btn.textContent.trim(), method: 'dialog-button'};
            }
        }

        // Fallback: whole-page text match, highest document-Y (deepest = inside dialog)
        const all = Array.from(document.querySelectorAll('*'));
        const matches = [];
        for (const el of all) {
            const t = el.textContent.trim();
            if ((t === 'Suggest post' || t === 'Suggest a post' || t === 'Suggest a Post')
                && el.children.length === 0) {
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) {
                    matches.push({el, docY: r.top + window.scrollY, x: r.left + r.width/2, y: r.top + r.height/2, text: t});
                }
            }
        }
        if (matches.length === 0) return null;
        matches.sort((a, b) => b.docY - a.docY);
        const target = matches[0];
        target.el.scrollIntoView({block: 'center', behavior: 'instant'});
        const r2 = target.el.getBoundingClientRect();
        return {x: r2.left + r2.width/2, y: r2.top + r2.height/2, text: target.text, method: 'fallback'};
    }""")
    if not coords:
        return {"success": False, "error": f"Could not find submit button in {group_slug}"}
    print(f"      Found '{coords['text']}' via {coords.get('method','?')} at ({coords['x']:.0f}, {coords['y']:.0f}) — clicking via mouse")
    page.wait_for_timeout(2000)  # pause before clicking — lets toggle settle and allows visual check

    # Verify a photo is actually attached before submitting -- confirmed
    # live 2026-09-01: the dialog-close check below can report "success"
    # even when the photo silently never attached (paprika_mag posted
    # caption-only twice despite passing that check both times). This
    # doesn't replace the dialog-close check, it's an earlier, more
    # specific gate on top of it -- same <img>-detection pattern already
    # used for the silent-draft check earlier in this function.
    photo_check = page.evaluate("""() => {
        const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
        const visible = dialogs.filter(d => {
            const r = d.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        });
        if (visible.length > 0) {
            const dialog = visible[visible.length - 1];
            const imgs = dialog.querySelectorAll('img');
            if (imgs.length > 0) return {found: true, count: imgs.length, scope: 'dialog'};
        }
        const compose = document.querySelector('[class*="PostForm"],[class*="wall_post"],[class*="compose"]');
        if (compose) {
            const imgs = compose.querySelectorAll('img');
            if (imgs.length > 0) return {found: true, count: imgs.length, scope: 'compose'};
        }
        return {found: false, count: 0, scope: 'none'};
    }""")
    print(f"      Photo attachment check: {photo_check}")
    if not photo_check.get("found"):
        return {"success": False, "error": f"No photo attachment detected before submit in {group_slug} (checked dialog + compose area)"}

    page.mouse.click(coords["x"], coords["y"])

    # Verify success: the Settings dialog should close within 8s
    try:
        page.wait_for_function("""() => {
            const dialogs = Array.from(document.querySelectorAll('[role="dialog"]'));
            return !dialogs.some(d => {
                const r = d.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            });
        }""", timeout=8000)
        print(f"    Suggested to {group_slug}")
        # Extra settle time before moving on to the next group -- the dialog
        # closing client-side isn't necessarily synced with VK finishing the
        # photo attachment server-side (confirmed live 2026-09-01: posts
        # showed up caption-only, no photo, despite this check passing).
        # Simple interim fix while a real attachment-presence check is
        # evaluated -- see suggest_post_to_vk_group's docstring/history.
        page.wait_for_timeout(4000)
        return {"success": True, "error": ""}
    except Exception:
        return {"success": False, "error": f"Dialog did not close after submit click in {group_slug} — wrong button may have been clicked"}


# ── X.com Upload (Playwright) ─────────────────────────────────
X_CHAR_LIMIT = 280
BSKY_CHAR_LIMIT = 300


def build_x_post_text(title, keywords_str, model_name="", x_handle="", film_info="", dev_handle="", mua_name="", studio_name="", max_tags=5):
    """Build a tweet from title + hashtags, fitting within 280 characters.
    Title and hashtags are separated by a blank line. Hyphens are stripped from tags.
    Limited to max_tags hashtags."""
    model_name = credited_model(model_name)
    if model_name and model_name.strip():
        handle_suffix = f" @{x_handle.strip().lstrip('@')}" if x_handle and x_handle.strip() else ""
        credit = f"Model: {model_name.strip()}{handle_suffix}\n"
        if mua_name and mua_name.strip():
            credit += f"MUA: {mua_name.strip()}\n"
        if studio_name and studio_name.strip():
            credit += f"Studio: {studio_name.strip()}\n"
        text = credit + "\n" + title.strip()
    elif mua_name and mua_name.strip():
        credit = f"MUA: {mua_name.strip()}\n"
        if studio_name and studio_name.strip():
            credit += f"Studio: {studio_name.strip()}\n"
        text = credit + "\n" + title.strip()
    elif studio_name and studio_name.strip():
        text = f"Studio: {studio_name.strip()}\n\n" + title.strip()
    else:
        text = title.strip()
    if film_info:
        film_section = "\n\n" + film_info
        if len(text) + len(film_section) <= X_CHAR_LIMIT:
            text = text + film_section
    if dev_handle and dev_handle.strip():
        dev_section = f"\nDev: @{dev_handle.strip().lstrip('@')}"
        if len(text) + len(dev_section) <= X_CHAR_LIMIT:
            text = text + dev_section
    text = text[:X_CHAR_LIMIT]
    if not keywords_str:
        return text
    tags = [k.strip() for k in keywords_str.split(",") if k.strip()]
    hashtags = ""
    tag_count = 0
    for tag in tags:
        if tag_count >= max_tags:
            break
        hashtag = "#" + tag.replace(" ", "").replace("-", "")
        sep = " " if hashtags else ""
        candidate_tags = hashtags + sep + hashtag
        full = text + "\n\n" + candidate_tags
        if len(full) <= X_CHAR_LIMIT:
            hashtags = candidate_tags
            tag_count += 1
        else:
            break
    if hashtags:
        text = text + "\n\n" + hashtags
    return text[:X_CHAR_LIMIT]


def build_bsky_post_text(title, keywords_str, model_name="", film_info="", caption="", mua_name="", studio_name="", max_tags=5, bsky_handle="", dev_bsky_handle=""):
    """Build a Bluesky post from title + caption + hashtags, fitting within 300 characters."""
    model_name = credited_model(model_name)
    # Reserve space for handles typed separately by the uploader
    handle_reserve = 0
    for h in [bsky_handle, dev_bsky_handle]:
        if h and h.strip():
            # \n + @ + handle + the trailing space Bluesky's autocomplete inserts
            # after a selected mention (without it a full-length post lands on 301
            # chars and the Post button stays disabled — PH-2026-212, 2026-10-05)
            handle_reserve += 1 + 1 + len(h.strip().lstrip("@")) + 1
    effective_limit = BSKY_CHAR_LIMIT - handle_reserve
    if model_name and model_name.strip():
        credit = f"Model: {model_name.strip()}\n"
        if mua_name and mua_name.strip():
            credit += f"MUA: {mua_name.strip()}\n"
        if studio_name and studio_name.strip():
            credit += f"Studio: {studio_name.strip()}\n"
        text = credit + "\n" + title.strip()
    elif mua_name and mua_name.strip():
        credit = f"MUA: {mua_name.strip()}\n"
        if studio_name and studio_name.strip():
            credit += f"Studio: {studio_name.strip()}\n"
        text = credit + "\n" + title.strip()
    elif studio_name and studio_name.strip():
        text = f"Studio: {studio_name.strip()}\n\n" + title.strip()
    else:
        text = title.strip()
    if caption and caption.strip():
        cap = caption.strip()
        separator = "\n\n"
        # Fit as much caption as possible, leaving room for film_info and at least one hashtag
        reserve = (len("\n\n" + film_info) if film_info else 0) + 30
        available = effective_limit - len(text) - len(separator) - reserve
        if available >= 20:
            text = text + separator + (cap if len(cap) <= available else cap[:available - 1] + "…")
    if film_info:
        film_section = "\n\n" + film_info
        if len(text) + len(film_section) <= effective_limit:
            text = text + film_section
    text = text[:effective_limit]
    if not keywords_str:
        return text
    tags = [k.strip() for k in keywords_str.split(",") if k.strip()]
    hashtags = ""
    tag_count = 0
    for tag in tags:
        if tag_count >= max_tags:
            break
        hashtag = "#" + tag.replace(" ", "").replace("-", "")
        sep = " " if hashtags else ""
        candidate_tags = hashtags + sep + hashtag
        full = text + "\n\n" + candidate_tags
        if len(full) <= effective_limit:
            hashtags = candidate_tags
            tag_count += 1
        else:
            break
    if hashtags:
        text = text + "\n\n" + hashtags
    return text[:effective_limit]


IG_CHAR_LIMIT = 2200
IG_TAG_LIMIT  = 5


def build_ig_caption(title, keywords_str, model_name="", ig_handle="", film_info="", caption="", mua_name="", studio_name="", max_tags=IG_TAG_LIMIT):
    """Build an Instagram caption: model @handle, title, caption, film info, hashtags (2200 char limit)."""
    model_name = credited_model(model_name)
    if model_name and model_name.strip():
        handle_suffix = f" @{ig_handle.strip().lstrip('@')}" if ig_handle and ig_handle.strip() else ""
        credit = f"Model: {model_name.strip()}{handle_suffix}\n"
        if mua_name and mua_name.strip():
            credit += f"MUA: {mua_name.strip()}\n"
        if studio_name and studio_name.strip():
            credit += f"Studio: {studio_name.strip()}\n"
        text = credit + "\n" + title.strip()
    elif mua_name and mua_name.strip():
        credit = f"MUA: {mua_name.strip()}\n"
        if studio_name and studio_name.strip():
            credit += f"Studio: {studio_name.strip()}\n"
        text = credit + "\n" + title.strip()
    elif studio_name and studio_name.strip():
        text = f"Studio: {studio_name.strip()}\n\n" + title.strip()
    else:
        text = title.strip()
    if caption and caption.strip():
        cap_section = "\n\n" + caption.strip()
        if len(text) + len(cap_section) <= IG_CHAR_LIMIT:
            text = text + cap_section
        else:
            available = IG_CHAR_LIMIT - len(text) - 2
            if available > 20:
                text = text + "\n\n" + caption.strip()[:available - 1] + "…"
    if film_info:
        film_section = "\n\n" + film_info
        if len(text) + len(film_section) <= IG_CHAR_LIMIT:
            text = text + film_section
    text = text[:IG_CHAR_LIMIT]
    if not keywords_str:
        return text
    tags = [k.strip() for k in keywords_str.split(",") if k.strip()]
    hashtags = ""
    tag_count = 0
    for tag in tags:
        if tag_count >= max_tags:
            break
        hashtag = "#" + tag.replace(" ", "").replace("-", "")
        candidate = (hashtags + " " + hashtag).strip()
        if len(text + "\n\n" + candidate) <= IG_CHAR_LIMIT:
            hashtags = candidate
            tag_count += 1
        else:
            break
    if hashtags:
        text = text + "\n\n" + hashtags
    return text[:IG_CHAR_LIMIT]


def get_lab_handles(contact_name, lab_lookup):
    """Look up a developer/lab contact by name, return their platform handles dict."""
    if not contact_name or not lab_lookup:
        return {}
    contact_lower = contact_name.strip().lower()
    for entry in lab_lookup:
        if entry.get("name", "").strip().lower() == contact_lower:
            return entry
    return {}


def upload_image_to_cloudinary(image_path, cloud_name, api_key, api_secret):
    """Upload a local image to Cloudinary and return a public HTTPS URL."""
    timestamp = int(time.time())
    signature = hashlib.sha1(f"timestamp={timestamp}{api_secret}".encode()).hexdigest()
    with open(image_path, "rb") as f:
        resp = requests.post(
            f"https://api.cloudinary.com/v1_1/{cloud_name}/image/upload",
            data={"api_key": api_key, "timestamp": timestamp, "signature": signature},
            files={"file": f},
            timeout=60,
        )
    if not resp.ok:
        raise Exception(f"{resp.status_code}: {resp.text}")
    return resp.json()["secure_url"]


def upload_image_to_imgbb(image_path, api_key):
    """Upload a local image to imgbb and return a public URL."""
    with open(image_path, "rb") as f:
        img_b64 = base64.b64encode(f.read()).decode("utf-8")
    resp = requests.post(
        "https://api.imgbb.com/1/upload",
        data={"key": api_key, "image": img_b64},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()["data"]["url"]


_IG_MAX_BYTES = 8 * 1024 * 1024          # Instagram hard limit
_IG_VALID_EXTS = {".jpg", ".jpeg", ".png"}
_IG_MIN_DIM = 320                        # shortest side minimum


def validate_ig_image(image_path):
    """Return (True, '') or (False, reason) before spending Cloudinary credits."""
    if not image_path:
        return False, "No image file available"
    p = Path(image_path)
    if not p.exists():
        return False, "image file not found"
    size = p.stat().st_size
    if size > _IG_MAX_BYTES:
        return False, f"file too large ({size / (1024*1024):.1f} MB) — Instagram max is 8 MB"
    if p.suffix.lower() not in _IG_VALID_EXTS:
        return False, f"unsupported format '{p.suffix}' — Instagram requires JPG or PNG"
    try:
        from PIL import Image
        with Image.open(p) as img:
            w, h = img.size
            if min(w, h) < _IG_MIN_DIM:
                return False, f"image too small ({w}×{h}) — Instagram minimum is 320px on shortest side"
    except ImportError:
        pass  # Pillow not installed — skip dimension check
    except Exception as exc:
        return False, f"could not read image dimensions: {exc}"
    return True, ""


def upload_to_instagram(caption, image_path, ig_config, no_submit=False, collaborators=None):
    """
    Post a photo to Instagram via the Graph API.
    Requires: ig_config with access_token, user_id, and either cloudinary or imgbb_api_key.
    Returns {"success": bool, "url_ig": str, "error": str}
    """
    access_token = ig_config.get("access_token", "").strip()
    user_id      = ig_config.get("user_id", "").strip()
    cld          = ig_config.get("cloudinary", {})
    cld_cloud    = cld.get("cloud_name", "").strip()
    cld_key      = cld.get("api_key", "").strip()
    cld_secret   = cld.get("api_secret", "").strip()
    imgbb_key    = ig_config.get("imgbb_api_key", "").strip()

    if not access_token or not user_id:
        return {"success": False, "url_ig": "", "error": "Instagram not configured — add access_token and user_id to config.json accounts.instagram"}
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_ig": "", "error": "No image file available"}

    # Step 1: host image publicly — prefer Cloudinary, fall back to imgbb
    use_cloudinary = bool(cld_cloud and cld_key and cld_secret)
    if not use_cloudinary and not imgbb_key:
        return {"success": False, "url_ig": "", "error": "No image hosting configured — add Cloudinary credentials (or imgbb_api_key) to config.json accounts.instagram"}

    if use_cloudinary:
        print("  Uploading image to Cloudinary...")
        try:
            image_url = upload_image_to_cloudinary(image_path, cld_cloud, cld_key, cld_secret)
            print(f"    Hosted at: {image_url}")
        except Exception as e:
            return {"success": False, "url_ig": "", "error": f"Cloudinary upload failed: {e}"}
        # Give Cloudinary's CDN a moment to propagate before Facebook's
        # fetcher tries to pull it -- observed live 2026-09-17 (PH-2026-195):
        # container creation failed with "media could not be fetched" ~2s
        # after upload, on an image_url that returned a clean 200 moments
        # later (checked manually, including with facebookexternalhit's UA).
        # 4s wasn't enough -- same-day retest still failed first-attempt at
        # 4s and only succeeded on the existing 10s retry pass.
        time.sleep(10)
    else:
        print("  Uploading image to imgbb (fallback)...")
        try:
            image_url = upload_image_to_imgbb(image_path, imgbb_key)
            print(f"    Hosted at: {image_url}")
        except Exception as e:
            return {"success": False, "url_ig": "", "error": f"imgbb upload failed: {e}"}

    if no_submit:
        print("  --no-submit: skipping Instagram post")
        return {"success": True, "url_ig": "NO_SUBMIT", "error": ""}

    # Step 2: create media container (Facebook Login flow uses graph.facebook.com)
    def _make_container(cap, with_collab):
        payload = {"image_url": image_url, "caption": cap}
        if with_collab:
            payload["collaborators"] = [h.lstrip("@") for h in with_collab]
            return requests.post(
                f"https://graph.facebook.com/v21.0/{user_id}/media",
                params={"access_token": access_token},
                json=payload, timeout=30,
            )
        payload["access_token"] = access_token
        return requests.post(
            f"https://graph.facebook.com/v21.0/{user_id}/media",
            data=payload, timeout=30,
        )

    if collaborators:
        print(f"  Creating Instagram media container (collab: {', '.join(collaborators)})...")
    else:
        print("  Creating Instagram media container...")
    try:
        collab_sent = False
        resp = _make_container(caption, collaborators)
        if not resp.ok and collaborators:
            err_detail = ""
            try:
                err_json = resp.json()
                err_detail = err_json.get("error", {}).get("message", "")
            except Exception:
                err_detail = f"HTTP {resp.status_code}"
            print(f"    WARNING: Collab invite failed ({err_detail}) — posting without collab tag")
            print(f"    HINT: Add collab manually in the Instagram app after posting")
            resp = _make_container(caption, None)
        else:
            collab_sent = bool(collaborators)
        resp.raise_for_status()
        creation_id = resp.json()["id"]
        print(f"    Container: {creation_id}")
        if collab_sent:
            print(f"    NOTE: Collab invite sent to {', '.join(collaborators)} — they must accept in the Instagram app")
    except Exception as e:
        detail = ""
        try: detail = e.response.json()
        except Exception: pass
        return {"success": False, "url_ig": "", "error": f"Container creation failed: {e} {detail}"}

    # Step 3: poll until Instagram has processed the image (up to 60s)
    print("  Waiting for media to be ready...")
    for _attempt in range(12):
        time.sleep(5)
        try:
            _sr = requests.get(
                f"https://graph.facebook.com/v21.0/{creation_id}",
                params={"fields": "status_code", "access_token": access_token},
                timeout=15,
            )
            _sr.raise_for_status()
            _sc = _sr.json().get("status_code", "")
            if _sc == "FINISHED":
                break
            if _sc == "ERROR":
                return {"success": False, "url_ig": "", "error": "Instagram media processing failed (status=ERROR)"}
        except Exception:
            pass  # network blip — keep polling
    else:
        return {"success": False, "url_ig": "", "error": "Instagram media processing timed out after 60s"}

    # Step 4: publish
    print("  Publishing...")
    try:
        resp = requests.post(
            f"https://graph.facebook.com/v21.0/{user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": access_token},
            timeout=30,
        )
        resp.raise_for_status()
        media_id = resp.json()["id"]
        print(f"    Published: {media_id}")
    except Exception as e:
        detail = ""
        try: detail = e.response.json()
        except Exception: pass
        return {"success": False, "url_ig": "", "error": f"Publish failed: {e} {detail}"}

    # Step 5: get permalink
    try:
        resp = requests.get(
            f"https://graph.facebook.com/v21.0/{media_id}",
            params={"fields": "permalink", "access_token": access_token},
            timeout=15,
        )
        resp.raise_for_status()
        permalink = resp.json().get("permalink", "https://www.instagram.com/")
    except Exception:
        permalink = "https://www.instagram.com/"

    return {"success": True, "url_ig": permalink, "error": ""}


def upload_to_x(page, post_text, image_path, no_submit=False):
    """
    Post a photo with text to X.com via browser automation.
    Flow: home → compose → write text → attach photo → Post.
    Returns {"success": bool, "url_x": str, "error": str}
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_x": "", "error": "No image file available"}

    # Navigate to X compose page
    print("  Opening X.com compose...")
    try:
        page.goto("https://x.com/compose/post", wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeout:
        return {"success": False, "url_x": "", "error": "Timeout loading X.com"}
    page.wait_for_timeout(3000)

    # Check if logged in
    if "/login" in page.url or "/i/flow/login" in page.url:
        return {"success": False, "url_x": "", "error": "Not logged into X — run --login first"}

    # Write post text — find the tweet composer contenteditable
    # Use simulated paste (ClipboardEvent) instead of execCommand('insertText')
    # because DraftJS duplicates text when insertText contains newlines.
    print("  Writing post text...")
    # 2026-11-24..30: X's compose box wasn't found on 7 runs in a row (the page
    # was slow / different) and the photo went out with NO text, reported as
    # success. Now: up to 3 tries to find the box, and a hard check before Post.
    try:
      for _x_try in range(3):
        if _x_try:
            print(f"    Compose box not found — waiting and retrying ({_x_try + 1}/3)")
            page.wait_for_timeout(4000 * _x_try)
        # 2026-12-11: X replaced the DraftJS editor with a plain <textarea>
        # (no contenteditable, no data-testid). Fill the one in the compose dialog.
        _x_ta = page.locator('[role="dialog"] textarea')
        if _x_ta.count() == 0:
            _x_ta = page.locator('textarea[aria-label="What\'s happening?"]')
        if _x_ta.count() > 0:
            _x_ta.first.fill(post_text, timeout=5000)
            caption_ok = {"found": True, "tag": "TEXTAREA"}
            print(f"    Compose area: {caption_ok}")
            break
        caption_ok = page.evaluate("""(text) => {
            const vh = window.innerHeight;
            const candidates = document.querySelectorAll(
                '[contenteditable="true"], [role="textbox"]'
            );
            let best = null;
            let bestArea = 0;
            for (const el of candidates) {
                const r = el.getBoundingClientRect();
                if (r.width > 100 && r.height > 15 && r.top > 50 && r.top < vh) {
                    const area = r.width * r.height;
                    if (area > bestArea) {
                        best = el;
                        bestArea = area;
                    }
                }
            }
            if (best) {
                best.focus();
                best.click();
                // Simulate paste event — DraftJS handles paste correctly
                const dt = new DataTransfer();
                dt.setData('text/plain', text);
                const evt = new ClipboardEvent('paste', {
                    clipboardData: dt, bubbles: true, cancelable: true
                });
                best.dispatchEvent(evt);
                return {found: true, tag: best.tagName, class: best.className?.substring(0, 80),
                        rect: {top: best.getBoundingClientRect().top,
                               width: best.getBoundingClientRect().width}};
            }
            return {found: false};
        }""", post_text)
        print(f"    Compose area: {caption_ok}")
        if caption_ok.get("found"):
            break
      if not caption_ok.get("found"):
            # Fallback: click placeholder text
            placeholder = page.locator('text="What\'s happening?"').first
            placeholder.click(timeout=3000)
            page.wait_for_timeout(300)
            page.keyboard.type(post_text, delay=10)
    except Exception as e:
        print(f"    WARNING: Could not write text: {e}")

    page.wait_for_timeout(1000)

    # Upload photo — click the media button to trigger file picker
    print("  Uploading photo...")
    try:
        with page.expect_file_chooser(timeout=5000) as fc_info:
            # The media button is an input[type=file] or a button with media icon
            # Prefer the compose dialog's input — the home timeline composer
            # behind it has its own file input, which comes first in the DOM.
            media_input = page.locator('[role="dialog"] input[type="file"][accept*="image"]')
            if media_input.count() == 0:
                media_input = page.locator('input[type="file"][accept*="image"]')
            if media_input.count() > 0:
                media_input.first.set_input_files(image_path)
                # Cancel the expect_file_chooser since we used set_input_files
                raise Exception("used set_input_files directly")
            else:
                # Click the media/photo button (camera/image icon)
                media_btn = page.locator('[aria-label="Add photos or video"], [data-testid="fileInput"]').first
                media_btn.click(timeout=3000)
        file_chooser = fc_info.value
        file_chooser.set_files(image_path)
        print(f"    Photo attached via file chooser")
    except Exception as e:
        if "used set_input_files" in str(e):
            print(f"    Photo attached via input element")
        else:
            # Last fallback: try any file input
            file_input = page.locator('input[type="file"]')
            if file_input.count() > 0:
                file_input.first.set_input_files(image_path)
                print(f"    Fallback: photo set on input directly")
            else:
                return {"success": False, "url_x": "", "error": f"Could not attach photo: {e}"}

    # Wait for photo to process
    print("  Waiting for photo to process...")
    page.wait_for_timeout(WAIT_TIMES["x"])

    # Dismiss any hashtag autocomplete dropdown before clicking Post
    # (done before the text check, so a closed/cleared box is caught)
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)

    # Never post the photo without its text (see the 2026-11 note above)
    _x_first = next((l.strip() for l in post_text.splitlines() if l.strip()), "")[:25]
    try:
        _x_box = page.evaluate("""() => Array.from(document.querySelectorAll(
            '[data-testid^="tweetTextarea"], [contenteditable="true"], textarea'))
            .map(e => e.value || e.innerText || '').join(' ')""")
    except Exception:
        _x_box = ""
    if _x_first and _x_first not in (_x_box or ""):
        try:
            _d = Path(__file__).parent / "logs"
            _d.mkdir(exist_ok=True)
            page.screenshot(path=str(_d / f"x_notext_{datetime.now():%Y%m%d_%H%M%S}.png"))
        except Exception:
            pass
        return {"success": False, "url_x": "",
                "error": f"Post text not in X's compose box (box shows {(_x_box or '')[:40]!r}) — not posting the photo without text"}
    print("    Post text confirmed in compose box")

    if no_submit:
        print("  --no-submit: skipping post")
        return {"success": True, "url_x": "NO_SUBMIT", "error": ""}

    # Click "Post" button
    print("  Posting...")
    try:
        post_btn = page.locator('[data-testid="tweetButton"]')
        _x_dlg_btn = page.locator('[role="dialog"] button:text-is("Post")')
        if post_btn.count() > 0:
            post_btn.first.click(timeout=5000)
        elif _x_dlg_btn.count() > 0:
            _x_dlg_btn.last.click(timeout=5000)
        else:
            # Fallback: find button with "Post" text
            post_btn = page.locator('button:has-text("Post")').last
            post_btn.click(timeout=5000)
    except Exception:
        return {"success": False, "url_x": "", "error": "Could not find Post button"}

    page.wait_for_timeout(5000)
    print("  Tweet posted")
    real_url = capture_post_url(page, "X")
    if real_url:
        print(f"  Post URL: {real_url}")
    return {"success": True, "url_x": real_url or "UPLOADED", "error": ""}


# ── Bluesky Upload ──────────────────────────────────────────────
def bsky_recent_posts(account_handle):
    """Newest own posts on the account, via Bluesky's public (no-auth) API.

    Returns {at_uri: post_url}, or None when the API could not be reached —
    callers must treat None as "unknown", never as "no posts".
    """
    h = (account_handle or "").strip().lstrip("@")
    if not h:
        return None
    try:
        r = requests.get(
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed",
            params={"actor": h, "limit": 10, "filter": "posts_no_replies"},
            timeout=15,
        )
        r.raise_for_status()
        posts = {}
        for item in r.json().get("feed", []):
            if item.get("reason"):  # repost of someone else's post
                continue
            uri = item.get("post", {}).get("uri", "")
            if uri:
                posts[uri] = f"https://bsky.app/profile/{h}/post/{uri.rsplit('/', 1)[-1]}"
        return posts
    except Exception:
        return None


def bsky_screenshot(page, tag):
    """Save logs/bsky_<tag>_<timestamp>.png — never raises."""
    try:
        _d = Path(__file__).parent / "logs"
        _d.mkdir(exist_ok=True)
        page.screenshot(path=str(_d / f"bsky_{tag}_{datetime.now():%Y%m%d_%H%M%S}.png"))
    except Exception:
        pass


def upload_to_bsky(page, post_text, image_path, is_nsfw=False, no_submit=False, bsky_handle="", dev_bsky_handle="", account_handle=""):
    """
    Post a photo with text to Bluesky via browser automation.
    Flow: home → New Post → write text → attach photo → (NSFW label) → Post.
    Returns {"success": bool, "url_bsky": str, "error": str}
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_bsky": "", "error": "No image file available"}

    # Navigate to Bluesky
    print("  Opening Bluesky...")
    try:
        page.goto("https://bsky.app/", wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeout:
        return {"success": False, "url_bsky": "", "error": "Timeout loading Bluesky"}
    page.wait_for_timeout(3000)

    # Check if logged in — Bluesky redirects to login or shows sign-in buttons
    if "/login" in page.url or page.locator('button:has-text("Sign in")').count() > 0:
        return {"success": False, "url_bsky": "", "error": "Not logged into Bluesky — run --login first"}

    # Open composer — click "New Post" button
    print("  Opening composer...")
    try:
        new_post_btn = page.locator(
            '[aria-label="Compose new post"], '
            '[aria-label="New Post"], '
            '[aria-label="New post"], '
            '[aria-label="Compose post"], '
            '[data-testid="composePostButton"], '
            'button:has-text("New Post"), '
            'a:has-text("New Post")'
        ).first
        new_post_btn.click(timeout=5000)
        page.wait_for_timeout(2000)
    except Exception as e:
        # Diagnostic: list all buttons/links with text or aria-labels
        btns = page.evaluate("""() => {
            const els = document.querySelectorAll('button, a, [role="button"], [role="link"]');
            return Array.from(els)
                .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                .map(el => ({
                    tag: el.tagName,
                    label: el.getAttribute('aria-label') || '',
                    text: el.textContent?.trim().substring(0, 40) || '',
                    testid: el.getAttribute('data-testid') || '',
                }))
                .filter(el => el.label || el.text || el.testid)
                .slice(0, 25);
        }""")
        print(f"    Available elements: {btns}")
        return {"success": False, "url_bsky": "", "error": f"Could not open composer: {e}"}

    # Write post text
    print("  Writing post text...")
    try:
        # Bluesky's compose area — try contenteditable with placeholder
        caption_ok = page.evaluate("""(text) => {
            const vh = window.innerHeight;
            const candidates = document.querySelectorAll(
                '[contenteditable="true"], [role="textbox"]'
            );
            let best = null;
            let bestArea = 0;
            for (const el of candidates) {
                const r = el.getBoundingClientRect();
                if (r.width > 100 && r.height > 15 && r.top > 30 && r.top < vh) {
                    const area = r.width * r.height;
                    if (area > bestArea) {
                        best = el;
                        bestArea = area;
                    }
                }
            }
            if (best) {
                best.focus();
                best.click();
                document.execCommand('insertText', false, text);
                return {found: true};
            }
            return {found: false};
        }""", post_text)
        if not caption_ok.get("found"):
            # Fallback: click placeholder and type
            placeholder = page.locator('text="What\'s up?"').first
            placeholder.click(timeout=3000)
            page.wait_for_timeout(300)
            page.keyboard.type(post_text, delay=10)
    except Exception as e:
        print(f"    WARNING: Could not write text: {e}")

    # Type @handle via keyboard so Bluesky's autocomplete creates a proper mention facet
    for _bsky_tag, _label in [(bsky_handle, "model"), (dev_bsky_handle, "dev")]:
        if _bsky_tag and _bsky_tag.strip():
            handle = _bsky_tag.strip().lstrip("@")
            print(f"  Tagging @{handle} ({_label}) via autocomplete...")
            try:
                page.keyboard.press("End")
                page.wait_for_timeout(200)
                page.keyboard.type(f"\n@{handle}", delay=50)
                page.wait_for_timeout(3000)
                page.keyboard.press("ArrowDown")
                page.wait_for_timeout(300)
                page.keyboard.press("Enter")
                page.wait_for_timeout(500)
                print(f"    @{handle} mention selected")
            except Exception as e:
                print(f"    WARNING: @mention typing failed: {e}")

    page.wait_for_timeout(1000)

    # Upload photo — the correct compose toolbar button is "Add media to post",
    # NOT "Add image" (which is a sidebar button). No input[type="file"] exists
    # until the button is clicked, so we use expect_file_chooser.
    print("  Uploading photo...")
    try:
        media_btn = page.locator('[aria-label="Add media to post"]').first
        with page.expect_file_chooser(timeout=5000) as fc_info:
            media_btn.click(timeout=3000)
        file_chooser = fc_info.value
        file_chooser.set_files(image_path)
        print(f"    Photo attached via file chooser")
    except Exception as e:
        # Fallback: check if a file input appeared in the DOM
        file_input = page.locator('input[type="file"]')
        if file_input.count() > 0:
            file_input.first.set_input_files(image_path)
            print(f"    Fallback: photo set on input directly")
        else:
            return {"success": False, "url_bsky": "", "error": f"Could not attach photo: {e}"}

    # Wait for image upload to finish — Bluesky shows "Uploading images…" while
    # processing.  The indicator may use a Unicode ellipsis (…) not three dots (...),
    # so we use a regex locator.  Poll every 2s so we don't miss a brief appearance.
    print("  Waiting for photo to upload...")
    page.wait_for_timeout(1000)  # let the UI register the file
    uploading = page.locator("text=/Uploading images/i")
    indicator_seen = False
    for _ in range(5):  # poll up to 10s (5 × 2s)
        if uploading.count() > 0 and uploading.first.is_visible():
            indicator_seen = True
            break
        page.wait_for_timeout(2000)
    if indicator_seen:
        print("    Upload in progress, waiting for completion...")
        try:
            uploading.first.wait_for(state="hidden", timeout=60000)
        except Exception:
            pass
        print("    Photo upload complete")
    else:
        print("    Upload indicator not detected, waiting fallback...")
        page.wait_for_timeout(5000)
        print("    Photo upload complete (fallback)")

    # NSFW: only handle content warning dialog if it appears automatically.
    # Do NOT proactively open the Labels dialog — just post directly.
    if is_nsfw:
        try:
            warning_dialog = page.locator('text="Add a content warning"')
            if warning_dialog.is_visible(timeout=2000):
                print("  Content warning dialog detected, selecting Nudity...")
                page.locator('text="Nudity"').click(timeout=3000)
                page.locator('button:has-text("Done")').click(timeout=3000)
                page.wait_for_timeout(500)
                print("    Nudity label applied")
        except Exception:
            print("    Content warning dialog not found, posting without label")

    if no_submit:
        print("  --no-submit: skipping post")
        return {"success": True, "url_bsky": "NO_SUBMIT", "error": ""}

    # Click "Post", then VERIFY it actually went out. Until 2026-10-05 this just
    # clicked, slept 10s and reported success — PH-2026-212 was logged as
    # SUCCESS while nothing was ever posted. Now: wait for the Post button to be
    # enabled, click, require the composer to close, then confirm the new post
    # shows up on the account via the public API.
    print("  Posting...")
    page.wait_for_timeout(1000)
    before = bsky_recent_posts(account_handle)

    def _publish_btn():
        return page.evaluate("""() => {
            const btn = document.querySelector('[aria-label="Publish post"]');
            if (!btn) return null;
            const r = btn.getBoundingClientRect();
            return {x: r.left + r.width / 2, y: r.top + r.height / 2,
                    disabled: btn.disabled === true || btn.getAttribute('aria-disabled') === 'true'};
        }""")

    coords = _publish_btn()
    if not coords:
        bsky_screenshot(page, "fail")
        return {"success": False, "url_bsky": "", "error": "Post button not found — composer not open"}
    for _ in range(30):  # up to 60s for the image to finish processing
        if not coords.get("disabled"):
            break
        page.wait_for_timeout(2000)
        coords = _publish_btn() or coords
    if coords.get("disabled"):
        bsky_screenshot(page, "fail")
        return {"success": False, "url_bsky": "", "error": "Post button still disabled after 60s"}
    bsky_screenshot(page, "prepost")
    print(f"    Clicking Post at ({coords['x']:.0f}, {coords['y']:.0f})")
    page.mouse.click(coords["x"], coords["y"])

    # The image is sent to the server at this point, so a large file can take a while.
    print("  Waiting for post to submit...")
    closed = False
    for _ in range(45):  # up to 90s
        page.wait_for_timeout(2000)
        if not _publish_btn():
            closed = True
            break
    if not closed:
        bsky_screenshot(page, "fail")
        return {"success": False, "url_bsky": "", "error": "Composer still open 90s after clicking Post — not published"}
    print("    Composer closed")

    if before is None:
        print("    WARNING: could not reach Bluesky public API — post NOT verified")
        return {"success": True, "url_bsky": "UPLOADED", "error": ""}
    api_ok = False
    for _ in range(12):  # up to 60s for the post to be indexed
        page.wait_for_timeout(5000)
        after = bsky_recent_posts(account_handle)
        if after is None:
            continue
        api_ok = True
        new = [url for uri, url in after.items() if uri not in before]
        if new:
            print(f"  Bluesky post published and verified: {new[0]}")
            return {"success": True, "url_bsky": new[0], "error": ""}
    if not api_ok:
        print("    WARNING: Bluesky public API unreachable after posting — post NOT verified")
        return {"success": True, "url_bsky": "UPLOADED", "error": ""}
    bsky_screenshot(page, "fail")
    return {"success": False, "url_bsky": "", "error": "Composer closed but no new post appeared on the account within 60s"}


# ── Facebook Upload ──────────────────────────────────────────────
def upload_to_fb(page, caption, image_path, location="", feeling="", tag_people="", no_submit=False):
    """
    Post a photo with caption to Facebook personal timeline via browser automation.
    Flow: home → open composer → attach photo → set location → set feeling → tag people → write caption → Next → Post.
    Returns {"success": bool, "url_fb": str, "error": str}
    """
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url_fb": "", "error": "No image file available"}

    # Navigate to Facebook
    print("  Opening Facebook...")
    try:
        page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeout:
        return {"success": False, "url_fb": "", "error": "Timeout loading Facebook"}
    page.wait_for_timeout(3000)

    # Check if logged in
    if "/login" in page.url:
        return {"success": False, "url_fb": "", "error": "Not logged into Facebook — run --login first"}

    # Open the Create Post composer
    print("  Opening composer...")
    try:
        # Click the "What's on your mind" trigger bar
        composer_trigger = page.locator(
            '[role="button"]:has-text("What\'s on your mind"), '
            '[aria-label*="Create a post"], '
            '[aria-label*="What\'s on your mind"]'
        ).first
        composer_trigger.click(timeout=5000)
        page.wait_for_timeout(2000)
    except Exception as e:
        return {"success": False, "url_fb": "", "error": f"Could not open composer: {e}"}

    # Attach photo FIRST — Facebook resets the text area when a photo is added.
    # All lookups are scoped to the composer dialog: the home page has other hidden
    # image file inputs, and set_input_files() on one of those attaches nothing.
    def fb_composer():
        """Dialog that contains the post textbox (the Create post composer)."""
        return page.locator('[role="dialog"]:has([contenteditable="true"][role="textbox"])').last

    def fb_photo_attached():
        """True if the composer dialog shows an attached-photo preview."""
        try:
            return bool(fb_composer().evaluate("""(dlg) => {
                const rm = dlg.querySelector('[aria-label="Remove photo"], [aria-label="Remove photo or video"], [aria-label="Remove"]');
                if (rm) { const r = rm.getBoundingClientRect(); if (r.width > 0 && r.height > 0) return true; }
                for (const img of dlg.querySelectorAll('img')) {
                    const r = img.getBoundingClientRect();
                    if (r.width >= 80 && r.height >= 80 &&
                        (img.src.startsWith('blob:') || img.src.startsWith('data:'))) return true;
                }
                return false;
            }"""))
        except Exception:
            return False

    print("  Uploading photo...")
    attach_err = None
    try:
        # 2026-11-08: the composer's file input can render a moment after the
        # dialog opens (a fixed 2s wait missed it), and the old "Photo/video"
        # aria-label button is gone — it's now an "Add photos or videos" area.
        dlg_input = fb_composer().locator('input[type="file"][accept*="image"]')
        try:
            dlg_input.first.wait_for(state="attached", timeout=15000)
        except Exception:
            pass
        if dlg_input.count() > 0:
            dlg_input.first.set_input_files(image_path)
            print("    Photo attached via composer file input")
        else:
            with page.expect_file_chooser(timeout=8000) as fc_info:
                fb_composer().locator(
                    '[role="button"]:has-text("Add photos or videos"), '
                    '[aria-label="Photo/video"], [aria-label="Photo/Video"], '
                    '[aria-label*="photo" i]'
                ).first.click(timeout=5000)
            fc_info.value.set_files(image_path)
            print("    Photo attached via file chooser")
    except Exception as e:
        attach_err = e
        print(f"    WARNING: scoped attach failed: {str(e).splitlines()[0][:120]}")

    # Wait for photo to upload/process
    print("  Waiting for photo to process...")
    page.wait_for_timeout(WAIT_TIMES["facebook"])

    if not fb_photo_attached():
        # Last resort: an image file input INSIDE the composer dialog (the
        # page's first input is the feed's hidden one — setting a file there
        # attaches nothing, which is what failed on 2026-11-08), then re-check
        try:
            any_input = page.locator('[role="dialog"] input[type="file"][accept*="image"]')
            if any_input.count() > 0:
                any_input.last.set_input_files(image_path)
                print("    Fallback: photo set on the dialog's file input")
                page.wait_for_timeout(WAIT_TIMES["facebook"])
        except Exception as e:
            print(f"    WARNING: fallback attach failed: {e}")
    if not fb_photo_attached():
        return {"success": False, "url_fb": "",
                "error": f"Photo not attached in composer (would post text-only); attach error: {attach_err}"}
    print("    Photo preview confirmed in composer")

    def fb_chip_pos(texts):
        """Find a top-of-composer chip (People / Feeling/activity / Location) by visible text.
        Facebook's 2026-09 composer redesign replaced the aria-label icons in the
        'Add to your post' bar with these text chips."""
        return page.evaluate(r"""(texts) => {
            const want = texts.map(t => t.toLowerCase());
            const boxes = document.querySelectorAll('[contenteditable="true"][role="textbox"]');
            let root = document;
            for (const b of boxes) { const d = b.closest('[role="dialog"]'); if (d) root = d; }
            for (const el of root.querySelectorAll('[role="button"], button, [aria-label]')) {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                const label = (el.textContent || '').trim().toLowerCase();
                const aria = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                if (!want.includes(label) && !want.includes(aria)) continue;
                const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                for (const ov of document.elementsFromPoint(cx, cy)) {
                    if (ov === el || el.contains(ov) || ov.contains(el)) break;
                    ov.style.pointerEvents = 'none';
                }
                return {ok: true, x: cx, y: cy, btnY: Math.round(cy)};
            }
            return {ok: false, reason: 'no chip found for ' + texts.join('/')};
        }""", texts)

    def fb_shot(tag):
        """Debug screenshot of the composer state, saved under logs/."""
        try:
            _d = Path(__file__).parent / "logs"
            _d.mkdir(exist_ok=True)
            page.screenshot(path=str(_d / f"fb_{tag}_{datetime.now():%Y%m%d_%H%M%S}.png"))
        except Exception:
            pass

    # Location — click the red pin icon ("Check in") in the composer's "Add to your post" bar.
    # IMPORTANT: Multiple [aria-label="Check in"] exist on page. We must find the one INSIDE
    # the composer dialog (near "Add to your post" label), NOT the standalone check-in button.
    if location:
        try:
            print(f"  Setting location: {location}")

            # Step 1: Pick the [aria-label="Check in"] button with the HIGHEST Y value.
            # Multiple Check-in buttons exist; the toolbar one is always at the bottom of the
            # composer (highest Y). The standalone check-in is higher up on the page.
            btn_pos = page.evaluate("""() => {
                const btns = document.querySelectorAll('[aria-label="Check in"]');
                if (btns.length === 0) return {ok: false, reason: 'no [aria-label="Check in"] found'};

                let best = null;
                let bestY = -1;
                for (const btn of btns) {
                    const r = btn.getBoundingClientRect();
                    const cy = r.top + r.height / 2;
                    if (r.width > 0 && r.height > 0 && cy > bestY) {
                        bestY = cy;
                        best = btn;
                    }
                }

                if (!best) return {ok: false, reason: 'no visible Check-in button'};

                const r = best.getBoundingClientRect();
                const cx = r.left + r.width / 2;
                const cy = r.top + r.height / 2;

                // Clear all overlays above the button
                const stack = document.elementsFromPoint(cx, cy);
                let cleared = 0;
                for (const el of stack) {
                    if (el === best || best.contains(el) || el.contains(best)) break;
                    el.style.pointerEvents = 'none';
                    cleared++;
                }
                return {ok: true, x: cx, y: cy, cleared: cleared,
                        btnY: Math.round(cy)};
            }""")
            if not btn_pos.get("ok"):
                btn_pos = fb_chip_pos(["Location", "Check in"])
            if not btn_pos.get("ok"):
                raise Exception(btn_pos.get("reason"))
            print(f"    Clicked Check-in pin at y={btn_pos['btnY']}")
            page.mouse.click(btn_pos["x"], btn_pos["y"])

            # Wait for the location search panel to appear
            page.wait_for_timeout(3000)
            fb_shot("location_panel")

            # Step 2: Type location in the search field
            page.keyboard.type(location, delay=50)
            print(f"    Typed: {location}")
            page.wait_for_timeout(3000)

            # Step 3: Click first matching result
            picked = page.evaluate("""(query) => {
                const norm = s => s.toLowerCase().replace(/-/g, ' ');
                const q = norm(query);
                // Find the "Results" heading to only match items below it
                let resultsTop = 0;
                const spans = document.querySelectorAll('span');
                for (const s of spans) {
                    if (s.textContent.trim() === 'Results') {
                        resultsTop = s.getBoundingClientRect().bottom;
                        break;
                    }
                }
                // Check <li>, <div role="option">, <div role="button"> as possible result containers
                const candidates = document.querySelectorAll('li, [role="option"], [role="listbox"] [role="button"]');
                const matches = [];
                for (const el of candidates) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.height < 20) continue;
                    if (resultsTop > 0 && r.top < resultsTop) continue;
                    const text = el.textContent.trim();
                    if (norm(text).includes(q)) {
                        matches.push({text: text.substring(0, 80), top: Math.round(r.top),
                                      x: r.left + r.width / 2, y: r.top + r.height / 2});
                    }
                }
                // If no text match, just grab the first result item below resultsTop
                if (matches.length === 0 && resultsTop > 0) {
                    for (const el of candidates) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 20 && r.top > resultsTop) {
                            matches.push({text: el.textContent.trim().substring(0, 80),
                                          top: Math.round(r.top),
                                          x: r.left + r.width / 2, y: r.top + r.height / 2});
                            break;
                        }
                    }
                }
                if (matches.length === 0) return {ok: false, reason: 'no matching results', resultsTop: resultsTop};
                return {ok: true, x: matches[0].x, y: matches[0].y,
                        text: matches[0].text,
                        all: matches.map(m => m.text)};
            }""", location)
            if picked.get("ok"):
                print(f"    Results: {picked['all']}")
                page.mouse.click(picked["x"], picked["y"])
                print(f"    Selected: {picked.get('text')}")
            else:
                print(f"    WARNING: {picked.get('reason')} (resultsTop={picked.get('resultsTop')})")
                try:
                    page.locator('[aria-label="Back"]').first.click(timeout=3000)
                except Exception:
                    pass
            page.wait_for_timeout(2000)
        except Exception as e:
            print(f"    WARNING: Could not set location: {e}")

    # Feeling — click the smiley icon ("Feeling/activity") in the "Add to your post" bar.
    # Same pattern as location: multiple buttons may exist; pick the one with highest Y.
    if feeling:
        try:
            print(f"  Setting feeling: {feeling}")

            btn_pos = page.evaluate(r"""() => {
                const labels = ['Feeling/activity', 'Feeling/Activity', 'Feeling / activity'];
                let allBtns = [];
                for (const label of labels) {
                    const found = document.querySelectorAll('[aria-label="' + label + '"]');
                    for (const b of found) allBtns.push(b);
                }
                if (allBtns.length === 0) return {ok: false, reason: 'no Feeling/activity button found'};

                let best = null;
                let bestY = -1;
                for (const btn of allBtns) {
                    const r = btn.getBoundingClientRect();
                    const cy = r.top + r.height / 2;
                    if (r.width > 0 && r.height > 0 && cy > bestY) {
                        bestY = cy;
                        best = btn;
                    }
                }
                if (!best) return {ok: false, reason: 'no visible Feeling/activity button'};

                const r = best.getBoundingClientRect();
                const cx = r.left + r.width / 2;
                const cy = r.top + r.height / 2;

                const stack = document.elementsFromPoint(cx, cy);
                let cleared = 0;
                for (const el of stack) {
                    if (el === best || best.contains(el) || el.contains(best)) break;
                    el.style.pointerEvents = 'none';
                    cleared++;
                }
                return {ok: true, x: cx, y: cy, cleared: cleared, btnY: Math.round(cy)};
            }""")

            if not btn_pos.get("ok"):
                btn_pos = fb_chip_pos(["Feeling/activity", "Feeling/Activity"])
            if not btn_pos.get("ok"):
                raise Exception(btn_pos.get("reason"))
            print(f"    Clicked Feeling/activity at y={btn_pos['btnY']}")
            page.mouse.click(btn_pos["x"], btn_pos["y"])
            page.wait_for_timeout(3000)
            fb_shot("feeling_panel")

            picked = page.evaluate(r"""(target) => {
                const q = target.toLowerCase().trim();
                const candidates = document.querySelectorAll(
                    '[role="button"], [role="option"], [role="listitem"], li, div[tabindex]');
                const matches = [];
                for (const el of candidates) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.height < 15) continue;
                    const text = el.textContent.trim().toLowerCase();
                    if (text === q || text.startsWith(q)) {
                        matches.push({
                            text: el.textContent.trim().substring(0, 40),
                            top: Math.round(r.top),
                            x: r.left + r.width / 2,
                            y: r.top + r.height / 2
                        });
                    }
                }
                if (matches.length === 0) return {ok: false, reason: 'no matching feeling: ' + target};
                matches.sort((a, b) => a.top - b.top);
                return {ok: true, x: matches[0].x, y: matches[0].y, text: matches[0].text};
            }""", feeling)

            if picked.get("ok"):
                page.mouse.click(picked["x"], picked["y"])
                print(f"    Selected feeling: {picked.get('text')}")
            else:
                print(f"    WARNING: {picked.get('reason')}")
                try:
                    page.locator('[aria-label="Back"]').first.click(timeout=3000)
                except Exception:
                    pass
            page.wait_for_timeout(2000)
        except Exception as e:
            print(f"    WARNING: Could not set feeling: {e}")

    # Tag people — click the "Tag people" icon in the "Add to your post" bar.
    # Same pattern as location: highest Y button + overlay clearing.
    if tag_people:
        handles = [h.strip() for h in tag_people.split(",") if h.strip()]
        if handles:
            try:
                print(f"  Tagging {len(handles)} people: {', '.join(handles)}")

                btn_pos = page.evaluate(r"""() => {
                    const labels = ['Tag people', 'Tag People', 'Tag friends'];
                    let allBtns = [];
                    for (const label of labels) {
                        const found = document.querySelectorAll('[aria-label="' + label + '"]');
                        for (const b of found) allBtns.push(b);
                    }
                    if (allBtns.length === 0) return {ok: false, reason: 'no Tag people button found'};

                    let best = null;
                    let bestY = -1;
                    for (const btn of allBtns) {
                        const r = btn.getBoundingClientRect();
                        const cy = r.top + r.height / 2;
                        if (r.width > 0 && r.height > 0 && cy > bestY) {
                            bestY = cy;
                            best = btn;
                        }
                    }
                    if (!best) return {ok: false, reason: 'no visible Tag people button'};

                    const r = best.getBoundingClientRect();
                    const cx = r.left + r.width / 2;
                    const cy = r.top + r.height / 2;

                    const stack = document.elementsFromPoint(cx, cy);
                    let cleared = 0;
                    for (const el of stack) {
                        if (el === best || best.contains(el) || el.contains(best)) break;
                        el.style.pointerEvents = 'none';
                        cleared++;
                    }
                    return {ok: true, x: cx, y: cy, cleared: cleared, btnY: Math.round(cy)};
                }""")

                if not btn_pos.get("ok"):
                    btn_pos = fb_chip_pos(["People", "Tag people"])
                if not btn_pos.get("ok"):
                    raise Exception(btn_pos.get("reason"))
                print(f"    Clicked Tag people at y={btn_pos['btnY']}")
                page.mouse.click(btn_pos["x"], btn_pos["y"])
                page.wait_for_timeout(3000)
                fb_shot("people_panel")

                for i, handle in enumerate(handles):
                    print(f"    Searching for: {handle}")

                    # Step 1: Find and click the tag people search input.
                    # Must be in the CENTER of the page (left > 300) to avoid sidebar inputs.
                    # The tag people panel is a modal in the center, its search input is at ~left=425.
                    search_pos = page.evaluate("""() => {
                        const inputs = document.querySelectorAll('input');
                        let best = null;
                        let bestY = -1;
                        const found = [];
                        for (const inp of inputs) {
                            const r = inp.getBoundingClientRect();
                            if (r.width === 0 || r.height === 0) continue;
                            found.push({ph: inp.placeholder, type: inp.type, left: Math.round(r.left),
                                        top: Math.round(r.top), w: Math.round(r.width)});
                            // Must be in center area (tag people panel), not sidebar
                            if (r.left < 300) continue;
                            const ph = (inp.placeholder || '').trim().toLowerCase();
                            if (ph.includes('search')) {
                                const cy = r.top + r.height / 2;
                                if (cy > bestY) {
                                    bestY = cy;
                                    best = inp;
                                }
                            }
                        }
                        if (!best) return {ok: false, reason: 'no center Search input found', inputs: found};
                        const r = best.getBoundingClientRect();
                        const cx = r.left + r.width / 2;
                        const cy = r.top + r.height / 2;
                        // Clear overlays
                        const stack = document.elementsFromPoint(cx, cy);
                        for (const el of stack) {
                            if (el === best || best.contains(el) || el.contains(best)) break;
                            el.style.pointerEvents = 'none';
                        }
                        return {ok: true, x: cx, y: cy, left: Math.round(r.left),
                                top: Math.round(r.top), bottom: Math.round(r.bottom),
                                placeholder: best.placeholder, inputs: found};
                    }""")
                    if not search_pos.get("ok"):
                        print(f"    WARNING: {search_pos.get('reason')}")
                        print(f"    All inputs: {search_pos.get('inputs')}")
                        continue
                    print(f"    Search input: placeholder='{search_pos.get('placeholder')}' at left={search_pos['left']}, y={search_pos['top']}")
                    page.mouse.click(search_pos["x"], search_pos["y"])
                    page.wait_for_timeout(500)

                    # Step 2: Type the handle
                    page.keyboard.type(handle, delay=50)
                    print(f"    Typed: {handle}")
                    page.wait_for_timeout(3000)

                    # Step 3: Click first search result — scope to panel container
                    # by walking up the DOM from the search input. This avoids
                    # matching sidebar elements that overlap in screen coordinates.
                    picked = page.evaluate("""() => {
                        // Find the search input in center area (tag people panel)
                        const inputs = document.querySelectorAll('input');
                        let searchInput = null;
                        let bestY = -1;
                        for (const inp of inputs) {
                            const r = inp.getBoundingClientRect();
                            if (r.width === 0 || r.height === 0 || r.left < 300) continue;
                            const ph = (inp.placeholder || '').trim().toLowerCase();
                            if (ph.includes('search')) {
                                const cy = r.top + r.height / 2;
                                if (cy > bestY) { bestY = cy; searchInput = inp; }
                            }
                        }
                        if (!searchInput) return {ok: false, reason: 'search input not found'};

                        // Walk up from search input to find the panel container
                        // (a reasonably-sized element, ~300-600px wide, >150px tall)
                        let panel = searchInput;
                        for (let i = 0; i < 20; i++) {
                            if (!panel.parentElement) break;
                            panel = panel.parentElement;
                            const r = panel.getBoundingClientRect();
                            if (r.width >= 280 && r.width <= 600 && r.height > 150) break;
                        }
                        const panelRect = panel.getBoundingClientRect();

                        // Find the SEARCH or SUGGESTIONS heading within the panel
                        // to anchor results BELOW it (skips the TAGGED chips section).
                        let resultsTop = 0;
                        const panelSpans = panel.querySelectorAll('span');
                        for (const s of panelSpans) {
                            const t = s.textContent.trim();
                            if (t === 'SEARCH' || t === 'SUGGESTIONS') {
                                const sr = s.getBoundingClientRect();
                                if (sr.width > 0 && sr.height > 0) {
                                    resultsTop = sr.bottom;
                                    break;
                                }
                            }
                        }
                        // Fallback to search input bottom if no heading found
                        if (!resultsTop) resultsTop = searchInput.getBoundingClientRect().bottom;

                        const skip = new Set(['SEARCH','Search','Done','Next','Back','Cancel',
                                              'Tag people','Tag People','SUGGESTIONS','TAGGED']);
                        const els = panel.querySelectorAll('*');
                        for (const el of els) {
                            const r = el.getBoundingClientRect();
                            if (r.top < resultsTop) continue;
                            if (r.top > resultsTop + 200) continue;
                            if (r.height < 30 || r.height > 80) continue;
                            if (r.width < 100) continue;
                            const text = el.textContent.trim();
                            if (text.length < 3 || text.length > 100) continue;
                            if (skip.has(text)) continue;
                            if (text.startsWith('SEARCH') || text.startsWith('SUGGESTIONS')
                                || text.startsWith('TAGGED')) continue;
                            const cx = r.left + r.width / 2;
                            const cy = r.top + r.height / 2;
                            // Clear overlays
                            const stack = document.elementsFromPoint(cx, cy);
                            for (const ov of stack) {
                                if (ov === el || el.contains(ov) || ov.contains(el)) break;
                                ov.style.pointerEvents = 'none';
                            }
                            return {ok: true, text: text.substring(0, 80),
                                    x: cx, y: cy, tag: el.tagName,
                                    panelW: Math.round(panelRect.width),
                                    panelH: Math.round(panelRect.height)};
                        }
                        return {ok: false, reason: 'no result found in panel',
                                panelW: Math.round(panelRect.width),
                                panelH: Math.round(panelRect.height),
                                panelTag: panel.tagName};
                    }""")

                    if picked.get("ok"):
                        page.mouse.click(picked["x"], picked["y"])
                        print(f"    Tagged: {picked.get('text')}")
                    else:
                        print(f"    WARNING: Could not find '{handle}': {picked.get('reason')}")

                    page.wait_for_timeout(1500)

                    # Clear search for next handle — select all and delete
                    if i < len(handles) - 1:
                        page.keyboard.press("Control+a")
                        page.keyboard.press("Backspace")
                        page.wait_for_timeout(500)

                # Click Done — find it within the tag people panel (scoped via search input)
                done = page.evaluate(r"""() => {
                    // Find the search input in center area to locate the panel
                    const inputs = document.querySelectorAll('input');
                    let searchInput = null;
                    let bestY = -1;
                    for (const inp of inputs) {
                        const r = inp.getBoundingClientRect();
                        if (r.width === 0 || r.height === 0 || r.left < 300) continue;
                        const ph = (inp.placeholder || '').trim().toLowerCase();
                        if (ph.includes('search')) {
                            const cy = r.top + r.height / 2;
                            if (cy > bestY) { bestY = cy; searchInput = inp; }
                        }
                    }
                    if (!searchInput) return {ok: false, reason: 'no search input'};

                    // Walk up to find the panel container
                    let panel = searchInput;
                    for (let i = 0; i < 20; i++) {
                        if (!panel.parentElement) break;
                        panel = panel.parentElement;
                        const r = panel.getBoundingClientRect();
                        if (r.width >= 280 && r.width <= 600 && r.height > 150) break;
                    }

                    // Find "Done" span/div within the panel
                    const els = panel.querySelectorAll('span, div, a');
                    for (const el of els) {
                        if (el.textContent.trim() === 'Done' && el.children.length === 0) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) {
                                const cx = r.left + r.width / 2;
                                const cy = r.top + r.height / 2;
                                // Clear overlays
                                const stack = document.elementsFromPoint(cx, cy);
                                for (const ov of stack) {
                                    if (ov === el || el.contains(ov) || ov.contains(el)) break;
                                    ov.style.pointerEvents = 'none';
                                }
                                return {ok: true, x: cx, y: cy};
                            }
                        }
                    }
                    return {ok: false, reason: 'Done not found in panel'};
                }""")
                if done.get("ok"):
                    page.mouse.click(done["x"], done["y"])
                    print(f"    Closed tag panel")
                else:
                    print(f"    WARNING: Could not find Done button")
                page.wait_for_timeout(2000)
            except Exception as e:
                print(f"    WARNING: Could not tag people: {e}")

    # Write caption AFTER photo — Facebook resets text when a photo is attached
    # Facebook has multiple textboxes; the caption is the topmost one (smallest top value)
    print("  Writing caption...")
    try:
        # Mark the topmost visible textbox with a data attribute so we can target it
        marked = page.evaluate("""() => {
            const boxes = document.querySelectorAll('[contenteditable="true"][role="textbox"]');
            let topmost = null;
            let minTop = Infinity;
            for (const el of boxes) {
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 && r.top < minTop) {
                    minTop = r.top;
                    topmost = el;
                }
            }
            if (topmost) {
                topmost.setAttribute('data-fb-caption', 'true');
                return {found: true, top: minTop};
            }
            return {found: false};
        }""")
        if marked.get("found"):
            textbox = page.locator('[data-fb-caption="true"]')
            # Trailing spaces prevent Facebook's page-autocomplete dropdown from
            # appearing when the caption ends with a known page name (e.g. "Panda Labs").
            textbox.fill(caption + "   ", timeout=5000)
            print(f"    Caption: '{caption[:60]}'")
        else:
            print(f"    WARNING: No visible textbox found")
    except Exception as e:
        print(f"    WARNING: Could not write caption: {e}")

    page.wait_for_timeout(1000)

    if no_submit:
        print("  --no-submit: skipping post")
        return {"success": True, "url_fb": "NO_SUBMIT", "error": ""}

    # Submit — Facebook has overlay divs that intercept pointer events.
    # Use elementsFromPoint() to find and disable ALL overlays above the button.
    print("  Posting...")
    try:
        _d = Path(__file__).parent / "logs"
        _d.mkdir(exist_ok=True)
        page.screenshot(path=str(_d / f"fb_prepost_{datetime.now():%Y%m%d_%H%M%S}.png"))
    except Exception:
        pass

    def fb_find_and_click_submit(label):
        """
        Find an enabled submit button SCOPED TO THE CREATE POST DIALOG,
        clear overlays above it, then click via page.mouse.click(cx, cy).

        Scoping is critical: [aria-label="Next"] also matches photo-carousel
        navigation arrows in the timeline background. Clicking those lands
        outside the dialog and dismisses it.

        Anchor: the caption element was marked with data-fb-caption="true",
        so we can walk up to the enclosing [role="dialog"] reliably.
        """
        info = page.evaluate("""(label) => {
            // Anchor to the Create Post dialog via the marked caption element
            const captionEl = document.querySelector('[data-fb-caption="true"]');
            let root = captionEl ? captionEl.closest('[role="dialog"]') : null;
            if (!root) {
                // Fallback: first visible dialog that contains a file input
                for (const d of document.querySelectorAll('[role="dialog"]')) {
                    const r = d.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0 && d.querySelector('input[type="file"]')) {
                        root = d;
                        break;
                    }
                }
            }
            if (!root) return {found: false, reason: 'no dialog found'};

            // Search within the dialog only
            let candidates = Array.from(root.querySelectorAll('[aria-label="' + label + '"]'));
            if (candidates.length === 0) {
                candidates = Array.from(root.querySelectorAll('button,[role="button"]'))
                    .filter(el => el.textContent?.trim() === label);
            }
            if (candidates.length === 0) return {found: false, reason: 'no elements in dialog'};

            let target = null;
            for (const btn of candidates) {
                const r = btn.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 &&
                    btn.getAttribute('aria-disabled') !== 'true') {
                    target = btn;
                    break;
                }
            }
            if (!target) return {found: false, reason: 'none enabled in dialog'};

            const rect = target.getBoundingClientRect();
            const cx = rect.left + rect.width / 2;
            const cy = rect.top + rect.height / 2;
            // Clear every overlay element above the button
            const stack = document.elementsFromPoint(cx, cy);
            let cleared = 0;
            for (const el of stack) {
                if (el === target || target.contains(el) || el.contains(target)) break;
                el.style.pointerEvents = 'none';
                cleared++;
            }
            return {found: true, x: cx, y: cy, cleared: cleared,
                    label: target.getAttribute('aria-label') || target.textContent?.trim()};
        }""", label)
        if not info.get("found"):
            return False
        page.wait_for_timeout(400)
        page.mouse.click(info["x"], info["y"])
        return True

    def fb_dump_buttons():
        return page.evaluate("""() => {
            return Array.from(document.querySelectorAll('button,[role="button"]'))
                .filter(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                .map(b => {
                    const label = b.getAttribute('aria-label') || b.textContent?.trim().substring(0, 30);
                    const disabled = b.getAttribute('aria-disabled') === 'true' ? ' (disabled)' : '';
                    return label ? label + disabled : null;
                })
                .filter(Boolean).slice(0, 20);
        }""")

    def fb_dismiss_typeahead():
        """Dismiss Facebook's page/profile autocomplete dropdown if visible.
        FB shows suggestions when caption text matches a page name (e.g. 'Panda Labs').
        The dropdown overlays the Next/Post button and must be closed first.
        FB provides an 'Exit typeahead' button for exactly this purpose."""
        info = page.evaluate("""() => {
            const captionEl = document.querySelector('[data-fb-caption="true"]');
            const root = captionEl ? captionEl.closest('[role="dialog"]') : document;
            const btn = Array.from(root.querySelectorAll('button,[role="button"]'))
                .find(el => {
                    const label = el.getAttribute('aria-label') || el.textContent?.trim();
                    const r = el.getBoundingClientRect();
                    return label === 'Exit typeahead' && r.width > 0 && r.height > 0;
                });
            if (!btn) return null;
            const r = btn.getBoundingClientRect();
            return {x: r.left + r.width / 2, y: r.top + r.height / 2};
        }""")
        if info:
            print("    Dismissing autocomplete dropdown (Exit typeahead)")
            page.mouse.click(info["x"], info["y"])
            page.wait_for_timeout(800)

    try:
        # Dismiss any page/profile suggestion dropdown before touching submit buttons
        fb_dismiss_typeahead()

        # Step 1 — Try direct submit first (no Next needed for simple posts).
        # Fall back to Next when FB requires a multi-step flow (photo + extras).
        first_clicked = None
        for label in ["Post", "Share", "Share now", "Publish", "Next"]:
            try:
                if fb_find_and_click_submit(label):
                    print(f"    Clicked '{label}'")
                    first_clicked = label
                    page.wait_for_timeout(4000)
                    break
            except Exception:
                continue

        if first_clicked is None:
            return {"success": False, "url_fb": "",
                    "error": f"Could not find submit button. Buttons: {fb_dump_buttons()}"}

        # Step 2 — If we landed on Next, the dialog advances to the final publish screen.
        # Must click the actual Post/Share button now; failure here means the post was NOT sent.
        if first_clicked == "Next":
            fb_dismiss_typeahead()  # dropdown may reappear in the new dialog state
            final_clicked = False
            for label in ["Post", "Share", "Share now", "Publish"]:
                try:
                    if fb_find_and_click_submit(label):
                        print(f"    Clicked '{label}'")
                        final_clicked = True
                        page.wait_for_timeout(4000)
                        break
                except Exception:
                    continue
            if not final_clicked:
                buttons = fb_dump_buttons()
                return {"success": False, "url_fb": "",
                        "error": f"Clicked Next but could not find final Post/Share button. Buttons: {buttons}"}

    except Exception as e:
        return {"success": False, "url_fb": "", "error": f"Could not submit post: {e}"}

    page.wait_for_timeout(3000)
    print("  Facebook post published")
    return {"success": True, "url_fb": "UPLOADED", "error": ""}


# ── DA Upload ─────────────────────────────────────────────────
def upload_to_da(page, row, desc_full, tags, groups, no_submit=False):
    """
    Automate the DA Sta.sh submission form.
    Returns {"success": bool, "deviation_url": str, "error": str}
    """
    stash_url = row.get("stash_url_nsfw", "").strip()
    if not stash_url:
        return {"success": False, "deviation_url": "", "error": "No stash_url_nsfw"}

    # ── Navigate to Sta.sh ────────────────────────────────────
    print(f"  Navigating to {stash_url}")
    try:
        page.goto(stash_url, wait_until="networkidle", timeout=30000)
    except PlaywrightTimeout:
        page.goto(stash_url, wait_until="domcontentloaded", timeout=15000)

    page.wait_for_timeout(2000)

    # Check page loaded
    if "not found" in page.title().lower() or page.locator(".error-404").count() > 0:
        return {"success": False, "deviation_url": "",
                "error": "Sta.sh page not found — URL invalid or item already published"}

    # ── Click "Edit or Submit" (below the photo, NOT the top nav "+Submit") ──
    print("  Looking for Edit/Submit button...")
    try:
        submit_link = page.get_by_text("Edit or Submit", exact=True)
        submit_link.scroll_into_view_if_needed()
        submit_link.click()
        page.wait_for_load_state("networkidle", timeout=30000)
    except PlaywrightTimeout:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception as e:
        # Fallback: JS to find the exact button
        clicked = page.evaluate("""
            const els = Array.from(document.querySelectorAll('a, button'));
            const target = els.find(el => el.textContent.trim() === 'Edit or Submit');
            if (target) { target.scrollIntoView({block: 'center'}); target.click(); return true; }
            return false;
        """)
        if not clicked:
            return {"success": False, "deviation_url": "",
                    "error": f"Could not find 'Edit or Submit' button: {e}"}
        page.wait_for_timeout(3000)

    page.wait_for_timeout(2000)

    # ── Diagnose form structure ──────────────────────────────
    print("  Analyzing form structure...")
    form_info = page.evaluate("""
        () => {
            const info = {};

            // Find all contenteditable elements
            const editables = document.querySelectorAll('[contenteditable="true"]');
            info.contenteditables = Array.from(editables).map((el, i) => ({
                index: i,
                tag: el.tagName,
                className: el.className.substring(0, 80),
                placeholder: el.getAttribute('data-placeholder') || el.getAttribute('placeholder') || '',
                text: el.textContent.substring(0, 50),
                parent: el.parentElement?.className?.substring(0, 80) || '',
            }));

            // Find all input elements
            const inputs = document.querySelectorAll('input, textarea');
            info.inputs = Array.from(inputs).slice(0, 20).map(el => ({
                tag: el.tagName,
                type: el.type,
                name: el.name || '',
                placeholder: el.placeholder || '',
                className: el.className.substring(0, 80),
                value: el.value?.substring(0, 30) || '',
            }));

            // Find tag-related elements
            info.tagElements = document.querySelectorAll('[class*="tag" i]').length;

            // Find text that looks like form labels
            const labels = Array.from(document.querySelectorAll('h2, h3, h4, label, [class*="label"]'))
                .map(el => el.textContent.trim()).filter(t => t.length > 0 && t.length < 50);
            info.labels = labels.slice(0, 20);

            // Find buttons
            const buttons = Array.from(document.querySelectorAll('button')).map(b => b.textContent.trim())
                .filter(t => t.length > 0 && t.length < 50);
            info.buttons = buttons.slice(0, 20);

            return info;
        }
    """)

    print(f"  Contenteditables ({len(form_info.get('contenteditables', []))}):")
    for ce in form_info.get("contenteditables", []):
        print(f"    [{ce['index']}] <{ce['tag']}> placeholder='{ce['placeholder']}' class='{ce['className'][:50]}'")
    print(f"  Inputs ({len(form_info.get('inputs', []))}):")
    for inp in form_info.get("inputs", []):
        print(f"    <{inp['tag']}> type={inp['type']} name='{inp['name']}' placeholder='{inp['placeholder']}'")
    print(f"  Labels: {form_info.get('labels', [])}")
    print(f"  Buttons: {form_info.get('buttons', [])}")
    print(f"  Tag-related elements: {form_info.get('tagElements', 0)}")

    # ── Fill form fields ─────────────────────────────────────
    print("\n  Filling form...")
    title = get_effective_title(row)
    # DA's title input has a hard maxlength=50 (confirmed directly from its
    # DOM, 2026-08-31). The submission form now blocks new rows from
    # exceeding this, but older rows already in the queue can still carry
    # an over-length title -- drop the "(Serial)" suffix rather than
    # truncate mid-word, matching the queue_manager.html form's own
    # over-limit handling. If the bare title (no suffix) is STILL over 50,
    # leave it as-is; the validation further down will catch and fail the
    # row safely rather than publish something silently cut short.
    DA_TITLE_LIMIT = 50
    if len(title) > DA_TITLE_LIMIT:
        bare_title = row.get("title", "").strip()
        print(f"  Title is {len(title)} chars (DA limit {DA_TITLE_LIMIT}) -- dropping serial suffix, using bare title ({len(bare_title)} chars)")
        title = bare_title
    nsfw_flag = row.get("da_nsfw_flag", "FALSE").strip().upper()

    # 1. TITLE — input[name="title"] (React controlled). Text passed as an
    # evaluate argument, never interpolated into the JS source.
    print("  Setting title...")
    page.evaluate("""(text) => {
        const el = document.querySelector('input[name="title"]');
        if (!el) return 'not_found';
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        setter.call(el, text);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
        return el.value;
    }""", title)

    # 2. MATURE CHECKBOX — input[name="matureContent"]
    if nsfw_flag == "TRUE":
        print("  Setting mature flag...")
        page.evaluate("""
            (() => {
                const cb = document.querySelector('input[name="matureContent"]');
                if (cb && !cb.checked) cb.click();
            })()
        """)

    # 3. TAGS — the unnamed text input (name="", placeholder="")
    #    This input has zero dimensions until focused, so we use JS to
    #    find/scroll/focus it (bypasses visibility), then Playwright keyboard.
    #    DA may auto-suggest/pre-populate tags — count existing before adding.
    existing_tag_count = page.evaluate("""
        (() => {
            // DA tag chips are SPAN elements with class "reset-button" and "ds-card"
            return document.querySelectorAll('span[class*="reset-button"][class*="ds-card"]').length;
        })()
    """)
    if existing_tag_count > 0:
        print(f"  DA has {existing_tag_count} pre-existing tags")
    print(f"  Adding tags (limit {TAG_LIMIT}, have {len(tags)})...")
    tag_activated = page.evaluate("""
        (() => {
            const inputs = Array.from(document.querySelectorAll('input'));
            const tagInput = inputs.find(el =>
                el.type === 'text' && el.name !== 'title' && el.placeholder !== 'Search'
            );
            if (!tagInput) return false;
            tagInput.scrollIntoView({block: 'center'});
            tagInput.focus();
            tagInput.click();
            return true;
        })()
    """)
    if tag_activated:
        page.wait_for_timeout(500)
        entered = 0
        for tag in tags:
            # Check chip count before each tag — stop at limit
            chip_count = page.evaluate(
                "(() => document.querySelectorAll('span[class*=\"reset-button\"][class*=\"ds-card\"]').length)()"
            )
            if chip_count >= TAG_LIMIT:
                print(f"    Reached {TAG_LIMIT} tag chips, stopping ({entered} tags entered)")
                break
            page.keyboard.type(tag, delay=50)
            page.keyboard.press("Enter")
            page.wait_for_timeout(400)
            entered += 1
        final_count = page.evaluate(
            "(() => document.querySelectorAll('span[class*=\"reset-button\"][class*=\"ds-card\"]').length)()"
        )
        print(f"    Tags: {entered} entered, {final_count} chips total")
    else:
        print("    WARNING: Could not find tag input")

    # 4. DESCRIPTION — TipTap ProseMirror contenteditable
    print("  Setting description...")
    page.evaluate("""(text) => {
        const el = document.querySelector('.tiptap.ProseMirror, [contenteditable="true"]');
        if (!el) return 'not_found';
        el.focus();
        document.execCommand('selectAll');
        document.execCommand('insertText', false, text);
        return 'set';
    }""", desc_full)

    # ── Gallery selection (dropdown, not a modal) ───────────────
    galleries = [g.strip() for g in row.get("da_gallery", "Featured").split(",") if g.strip()]
    if galleries and not (len(galleries) == 1 and galleries[0] == "Featured"):
        print(f"  Setting galleries: {', '.join(galleries)}")
        try:
            # Click the Gallery dropdown (shows "Featured" with a chevron arrow)
            gal_opened = page.evaluate("""
                (() => {
                    const labels = Array.from(document.querySelectorAll('h2, h3, h4, label, [class*="label"]'));
                    const galLabel = labels.find(el => el.textContent.trim() === 'Gallery');
                    if (!galLabel) return 'label_not_found';
                    galLabel.scrollIntoView({block: 'center'});

                    // Walk up from the Gallery label to find the dropdown showing "Featured"
                    let container = galLabel.parentElement;
                    for (let i = 0; i < 4 && container; i++) {
                        for (const child of container.children) {
                            if (child !== galLabel && !child.contains(galLabel)
                                && child.textContent.trim().startsWith('Featured')) {
                                child.click();
                                return 'clicked_dropdown';
                            }
                        }
                        container = container.parentElement;
                    }
                    return 'dropdown_not_found';
                })()
            """)
            print(f"    Gallery trigger: {gal_opened}")
            page.wait_for_timeout(2000)

            # Gallery list opens inline (replaces form view, not a new modal)
            for gal_name in galleries:
                if gal_name == "Featured":
                    continue
                # TreeWalker on full page to find gallery name in the list
                clicked = page.evaluate("""
                    (galName) => {
                        const walker = document.createTreeWalker(
                            document.body, NodeFilter.SHOW_TEXT
                        );
                        while (walker.nextNode()) {
                            if (walker.currentNode.textContent.trim() === galName) {
                                const el = walker.currentNode.parentElement;
                                el.scrollIntoView({block: 'center'});
                                el.click();
                                return true;
                            }
                        }
                        return false;
                    }
                """, gal_name)
                if clicked:
                    page.wait_for_timeout(500)
                    print(f"    Selected gallery: {gal_name}")
                else:
                    print(f"    WARNING: Gallery '{gal_name}' not found")
        except Exception as e:
            print(f"  WARNING: Gallery selection failed: {e}")
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)

    # ── Groups — checkbox list in a ReactModal, confirm with Save ───
    if groups:
        print(f"  Submitting to {len(groups)} group(s)...")
        try:
            # Count modals before opening group dialog
            modals_before = page.locator('.ReactModal__Content--after-open').count()

            # Click the "Add" button next to "Submit to Group"
            opened = page.evaluate("""
                (() => {
                    const labels = Array.from(document.querySelectorAll('h2, h3, h4, label, [class*="label"]'));
                    const stgLabel = labels.find(el => el.textContent.trim() === 'Submit to Group');
                    if (!stgLabel) return 'label_not_found';

                    const stgRect = stgLabel.getBoundingClientRect();
                    const addBtns = Array.from(document.querySelectorAll('button'))
                        .filter(b => b.textContent.trim() === 'Add');

                    let closest = null, closestDist = Infinity;
                    for (const btn of addBtns) {
                        const dist = Math.abs(btn.getBoundingClientRect().top - stgRect.top);
                        if (dist < closestDist) { closestDist = dist; closest = btn; }
                    }
                    if (closest) {
                        closest.scrollIntoView({block: 'center'});
                        closest.click();
                        return 'clicked_add (dist: ' + Math.round(closestDist) + 'px)';
                    }
                    stgLabel.click();
                    return 'clicked_label';
                })()
            """)
            print(f"    Dialog trigger: {opened}")
            page.wait_for_timeout(2000)

            # Check if a NEW modal appeared
            modals_after = page.locator('.ReactModal__Content--after-open').count()
            if modals_after <= modals_before:
                print(f"    WARNING: No group dialog opened")
            else:
                dialog = page.locator('.ReactModal__Content--after-open').nth(modals_before)

                # The dialog is a checkbox list of groups — check each one
                for gp in groups:
                    print(f"    Group: {gp['group']}")
                    checked = dialog.evaluate("""
                        (el, groupName) => {
                            const lower = groupName.toLowerCase();
                            const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                            while (walker.nextNode()) {
                                if (walker.currentNode.textContent.trim().toLowerCase() === lower) {
                                    walker.currentNode.parentElement.click();
                                    return 'checked';
                                }
                            }
                            return 'not_found';
                        }
                    """, gp["group"])
                    print(f"      {checked}")
                    page.wait_for_timeout(1000)

                    # After checking a group, a folder dropdown appears (shows "Featured")
                    # Select the desired folder via <select> (React-compatible) or custom dropdown
                    if checked == 'checked' and gp.get("folder"):
                        folder_result = dialog.evaluate("""
                            (el, folderName) => {
                                const selects = el.querySelectorAll('select');
                                if (selects.length > 0) {
                                    const sel = selects[selects.length - 1];
                                    const opts = Array.from(sel.options);
                                    const match = opts.find(o =>
                                        o.text.trim().toLowerCase() === folderName.toLowerCase()
                                    );
                                    if (match) {
                                        // Use React-compatible native setter
                                        const nativeSetter = Object.getOwnPropertyDescriptor(
                                            HTMLSelectElement.prototype, 'value'
                                        ).set;
                                        nativeSetter.call(sel, match.value);
                                        sel.dispatchEvent(new Event('input', {bubbles: true}));
                                        sel.dispatchEvent(new Event('change', {bubbles: true}));
                                        return 'selected_via_select: ' + match.text;
                                    }
                                    return 'folder_not_in_select: ' + opts.map(o => o.text).join(', ');
                                }
                                // No <select> found — look for custom dropdown showing "Featured"
                                const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                                while (walker.nextNode()) {
                                    if (walker.currentNode.textContent.trim() === 'Featured') {
                                        const dropEl = walker.currentNode.parentElement;
                                        dropEl.click();
                                        return 'clicked_featured_dropdown';
                                    }
                                }
                                return 'no_folder_dropdown';
                            }
                        """, gp["folder"])
                        print(f"      Folder: {folder_result}")
                        page.wait_for_timeout(500)

                        # If we clicked a custom dropdown, wait and select the folder
                        if folder_result == 'clicked_featured_dropdown':
                            page.wait_for_timeout(1000)
                            folder_picked = dialog.evaluate("""
                                (el, folderName) => {
                                    const lower = folderName.toLowerCase();
                                    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                                    while (walker.nextNode()) {
                                        if (walker.currentNode.textContent.trim().toLowerCase() === lower) {
                                            walker.currentNode.parentElement.click();
                                            return 'selected';
                                        }
                                    }
                                    return 'not_found';
                                }
                            """, gp["folder"])
                            print(f"      Folder pick: {folder_picked}")
                            page.wait_for_timeout(500)

                # Click Save to confirm — use JS inside the dialog modal
                page.wait_for_timeout(500)
                save_result = dialog.evaluate("""
                    (el) => {
                        const btns = el.querySelectorAll('button');
                        for (const btn of btns) {
                            if (btn.textContent.trim() === 'Save') {
                                btn.scrollIntoView({block: 'center'});
                                btn.click();
                                return 'clicked_save';
                            }
                        }
                        // List all buttons for debug
                        return 'save_not_found: ' + Array.from(btns).map(b => b.textContent.trim()).join(', ');
                    }
                """)
                print(f"    Save: {save_result}")
                page.wait_for_timeout(2000)

        except Exception as e:
            print(f"    Groups FAILED: {e}")
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)

    # Dismiss any accidental "Discard deviation?" dialog
    try:
        discard_cancel = page.locator("button:has-text('Cancel')").first
        if discard_cancel.is_visible(timeout=500):
            discard_cancel.click()
            page.wait_for_timeout(500)
    except Exception:
        pass

    # ── Premium Download: ensure OFF ──────────────────────────
    print("  Checking Premium Download toggle...")
    try:
        pd_result = page.evaluate("""
            (() => {
                // DA toggle: <label for="id">text</label><button id="id" aria-pressed="true/false">
                const labels = document.querySelectorAll('label');
                for (const label of labels) {
                    if (label.textContent.toLowerCase().includes('premium download')) {
                        const btnId = label.getAttribute('for');
                        const btn = btnId ? document.getElementById(btnId)
                            : label.nextElementSibling;
                        if (!btn) return 'toggle_btn_not_found';
                        const isOn = btn.getAttribute('aria-pressed') === 'true';
                        if (isOn) {
                            btn.click();
                            return 'disabled';
                        }
                        return 'already_off';
                    }
                }
                return 'label_not_found';
            })()
        """)
        print(f"    Premium Download: {pd_result}")
    except Exception as e:
        print(f"    WARNING: Premium Download toggle: {e}")

    # ── Advanced settings ─────────────────────────────────────
    print("  Checking Advanced settings...")
    try:
        adv_btn = page.get_by_text("Advanced settings", exact=True).first
        adv_btn.scroll_into_view_if_needed()
        adv_btn.click()
        page.wait_for_timeout(1000)
        # Turn OFF the "Allow free download of source file" toggle
        dl_result = page.evaluate("""
            (() => {
                // DA toggle: <label for="id">text</label><button id="id" aria-pressed="true/false">
                // Find the label, then its linked button
                const labels = document.querySelectorAll('label');
                for (const label of labels) {
                    if (label.textContent.toLowerCase().includes('free download')) {
                        // Toggle is a sibling <button> with aria-pressed
                        const btnId = label.getAttribute('for');
                        const btn = btnId ? document.getElementById(btnId)
                            : label.nextElementSibling;
                        if (!btn) return 'toggle_btn_not_found';
                        const isOn = btn.getAttribute('aria-pressed') === 'true';
                        if (isOn) {
                            btn.click();
                            return 'disabled';
                        }
                        return 'already_off';
                    }
                }
                // Fallback: TreeWalker to find text, then look for closest label ancestor
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                while (walker.nextNode()) {
                    if (walker.currentNode.textContent.toLowerCase().includes('free download of source')) {
                        let el = walker.currentNode.parentElement;
                        for (let i = 0; i < 6; i++) {
                            if (!el) break;
                            if (el.tagName === 'LABEL') {
                                el.click();
                                return 'toggled_via_ancestor_label';
                            }
                            el = el.parentElement;
                        }
                        return 'no_label_ancestor';
                    }
                }
                return 'label_not_found';
            })()
        """)
        print(f"    Free download: {dl_result}")
    except Exception as e:
        print(f"    WARNING: Advanced settings: {e}")

    # ── Verify the title stuck; fall back to real keystrokes if not ────
    # DA's own React app appears to sometimes reassert its default title
    # (the original uploaded file's name) over our JS-level set -- confirmed
    # in production at least 4 times (PH-2026-150, 151, 164, 179). But this
    # is the exception, not the rule -- the JS-level set (native setter +
    # dispatchEvent) works correctly on the vast majority of uploads, so it
    # stays the primary method. Only if a post-set check shows it didn't
    # stick do we fall back to Playwright's own locator.fill(), which
    # injects input via CDP (a real, trusted browser-level interaction,
    # unlike a JS-dispatched synthetic event) -- mechanistically different
    # from what's already been tried, rather than just repeating the same
    # method that we know can lose deterministically (confirmed 2026-08-31:
    # 8 straight retries of the JS method all reverted identically).
    current = page.evaluate("""
        (() => {
            const el = document.querySelector('input[name="title"]');
            return el ? el.value.trim() : '';
        })()
    """)
    if current.strip() != title.strip():
        print(f"  Title shows '{current[:40]}', not what we set -- falling back to real keystrokes...")
        title_input = page.locator('input[name="title"]')
        title_input.click()
        title_input.fill(title)
        page.wait_for_timeout(500)

    # ── Validate before submit ────────────────────────────────
    validation = page.evaluate("""
        (() => {
            const titleEl = document.querySelector('input[name="title"]');
            const title = titleEl ? titleEl.value.trim() : '';
            // DA tag chips are SPAN elements with class "reset-button" and "ds-card"
            const tagCount = document.querySelectorAll('span[class*="reset-button"][class*="ds-card"]').length;
            return { tagCount, title, valid: title.length > 0 };
        })()
    """)

    print(f"  Validation: title='{validation['title'][:40]}', tags~{validation['tagCount']}, valid={validation['valid']}")

    if not validation["title"]:
        return {"success": False, "deviation_url": "", "error": "NO_TITLE — title field is empty"}

    # Confirm the field actually matches what we intended -- catches the
    # case where DA's own default silently overwrote our value despite
    # the field being non-empty (exactly what happened in the 3 known
    # cases above -- all published successfully with no error).
    if validation["title"].strip() != title.strip():
        return {"success": False, "deviation_url": "",
                "error": f"TITLE_MISMATCH — expected '{title[:60]}', field shows '{validation['title'][:60]}'"}

    # ── Submit ────────────────────────────────────────────────
    if no_submit:
        print("  --no-submit flag set, skipping submission")
        return {"success": True, "deviation_url": "NO_SUBMIT", "error": ""}

    print("  Submitting...")
    # Find Submit button inside a ReactModal, get its coords, then real mouse click
    submit_rect = page.evaluate("""
        (() => {
            const modals = document.querySelectorAll('.ReactModal__Content--after-open');
            for (const modal of modals) {
                const btns = modal.querySelectorAll('button');
                for (const btn of btns) {
                    if (btn.textContent.trim() === 'Submit' && btn.getAttribute('role') !== 'menuitem') {
                        btn.scrollIntoView({block: 'center'});
                        const r = btn.getBoundingClientRect();
                        return {x: r.left + r.width / 2, y: r.top + r.height / 2};
                    }
                }
            }
            return null;
        })()
    """)

    if not submit_rect:
        return {"success": False, "deviation_url": "", "error": "Submit button not found inside form modal"}
    page.wait_for_timeout(300)
    page.mouse.click(submit_rect["x"], submit_rect["y"])

    # ── Wait for redirect to deviation page ───────────────────
    print("  Waiting for redirect to deviation page...")
    try:
        page.wait_for_url("**/art/**", timeout=30000)
    except PlaywrightTimeout:
        # Check for "Boost" dialog
        try:
            boost = page.locator("button:has-text('Maybe Later'), a:has-text('Maybe Later')").first
            if boost.is_visible():
                boost.click()
                page.wait_for_url("**/art/**", timeout=15000)
        except Exception:
            pass

    deviation_url = page.url
    if "/art/" in deviation_url:
        print(f"  Published: {deviation_url}")
        return {"success": True, "deviation_url": deviation_url, "error": ""}
    else:
        return {"success": False, "deviation_url": "",
                "error": f"Redirect failed — ended up at {deviation_url}"}


# ── Main ──────────────────────────────────────────────────────
def main():
    args = parse_args()
    import signal as _signal

    _sig_state = {"fired": False}

    def _signal_handler(signum, frame):
        # Re-entrancy guard — a second signal during cleanup exits immediately.
        if _sig_state["fired"]:
            os._exit(128 + signum)
        _sig_state["fired"] = True
        # Watchdog — if cleanup itself wedges (network stall in the Telegram
        # call, stuck Playwright event loop), SIGALRM force-exits after 30s.
        try:
            _signal.signal(_signal.SIGALRM, lambda *_a: os._exit(128 + signum))
            _signal.alarm(30)
        except (AttributeError, ValueError, OSError):
            pass  # SIGALRM unavailable (Windows) or not in main thread
        # Gracefully shut down Chrome first so it cannot complete an in-flight upload
        # on an already-dead Python process (which causes duplicate posts on retry).
        # SIGTERM lets Chrome write exited_cleanly; safe to call from a signal handler.
        _chrome_pid = get_chromium_pid()
        if _chrome_pid:
            try:
                import os as _os
                _os.kill(_chrome_pid, _signal.SIGTERM)
            except Exception:
                pass
        write_run_log("SIGNAL", "sig=" + str(signum) + " -- firing summary before exit",
                      pid=_chrome_pid)
        if _current_row_id and _current_csv_path:
            try:
                fresh_rows = load_queue(_current_csv_path)
                fresh_row = next(
                    (r for r in fresh_rows if r["upload_id"] == _current_row_id), None
                )
                if fresh_row:
                    ok_map = {
                        "500PX": bool(fresh_row.get("url_500px", "").strip()),
                        "35P":   bool(fresh_row.get("url_35p",   "").strip()),
                        "YOUPIC": bool(fresh_row.get("url_youpic", "").strip()),
                        "VK":    bool(fresh_row.get("url_vk",    "").strip()),
                        "X":     bool(fresh_row.get("url_x",     "").strip()),
                        "BSKY":  bool(fresh_row.get("url_bsky",  "").strip()),
                        "IG":    bool(fresh_row.get("url_ig",    "").strip()),
                        "FB":    bool(fresh_row.get("url_fb",    "").strip()),
                        "DA":    bool(fresh_row.get("da_deviation_url", "").strip()),
                    }
                    ok_map = {k: v for k, v in ok_map.items() if k in _current_platforms}
                    vk_gr = fresh_row.get("vk_groups_result", "")
                    send_run_summary(fresh_row, _current_platforms, ok_map,
                                     vk_gr, _run_log_path, _current_row_start)
                    any_ok = any(ok_map.values())
                    save_row_update(_current_csv_path, _current_row_id, {
                        "status":    "Partial" if any_ok else "Failed",
                        "error_log": "SIGNAL " + str(signum) + ": process killed mid-run",
                    })
            except Exception:
                pass
        sys.exit(128 + signum)

    _signal.signal(_signal.SIGTERM, _signal_handler)
    _signal.signal(_signal.SIGINT,  _signal_handler)

    # Kill any Chrome left over from a previously interrupted run.
    # Prevents an orphaned browser from completing an upload that the new run
    # would then repeat, causing duplicate posts.
    _stale_pid = get_chromium_pid()
    if _stale_pid:
        try:
            import os as _os
            _os.kill(_stale_pid, _signal.SIGTERM)
            time.sleep(1)
        except Exception:
            pass

    prune_image_cache()
    write_cache_stats()

    _proxy_url = os.environ.get('SOCKS5_PROXY', '').strip()
    _proxy_kwarg = {'proxy': {'server': _proxy_url}} if _proxy_url else {}
    if _proxy_url:
        print(f'[proxy] Routing browser traffic through {_proxy_url}')

    if args.copy_profile:
        src = find_default_chrome_profile()
        if not src.exists():
            print(f"ERROR: Chrome User Data not found at {src}")
            sys.exit(1)
        print(f"Copying Chrome profile from {src}")
        print("Chrome must be fully closed. Press ENTER when ready...")
        input()
        copy_chrome_profile(src, args.profile)
        print("Done. Run upload.py normally (no extra flags needed).")
        sys.exit(0)

    if args.default_profile:
        default_path = find_default_chrome_profile()
        if not default_path.exists():
            print(f"ERROR: Default Chrome profile not found at {default_path}")
            sys.exit(1)
        args.profile = default_path
        print(f"Using default Chrome profile: {default_path}")
        if not args.dry_run:
            print("WARNING: Chrome must be fully closed before continuing.")
            input("Press ENTER when Chrome is closed...")

    # Login mode: open browser for platform logins, then exit
    if args.login:
        print(f"Opening browser for login (profile: {args.profile})")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(args.profile),
                headless=False,
                executable_path=find_chrome(),
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jerusalem",
                locale="en-IL",
                **_proxy_kwarg,
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            apply_stealth(page)
            def login_step(url, msg, next_msg):
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=30000)
                except PlaywrightTimeout:
                    # VK and DeviantArt in particular can be slow to respond
                    # (confirmed 2026-08-30) -- a single slow load used to
                    # crash the whole 8-step login flow and force starting
                    # over from 500px. Give it one longer retry before
                    # actually giving up.
                    print(f"  ({url} slow to load, retrying with a longer timeout...)")
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                print(msg)
                print(f"Press ENTER when done ({next_msg})...")
                input()
                # Wait for any in-progress redirects (e.g. Facebook 2FA) to settle
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                page.wait_for_timeout(1000)

            login_step("https://500px.com/login",         "Log into 500px in the browser window.",    "will open 35photo next")
            login_step("https://35photo.pro/login/",      "Log into 35photo in the browser window.",  "will open YouPic next")
            login_step("https://youpic.com/signin",       "Log into YouPic in the browser window.",   "will open VK next")
            login_step("https://vk.com/login",            "Log into VK in the browser window.",       "will open X next")
            try:
                page.goto("https://x.com", wait_until="domcontentloaded", timeout=30000)
            except PlaywrightTimeout:
                print("  (x.com slow to load, retrying with a longer timeout...)")
                page.goto("https://x.com", wait_until="domcontentloaded", timeout=60000)
            print("Log into X.com in the browser window.")
            print("  → Click 'Sign in' on the page yourself")
            print("Press ENTER when done (will open Bluesky next)...")
            input()
            try:
                page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(1000)
            login_step("https://bsky.app/",                      "Log into Bluesky in the browser window.",     "will open Facebook next")
            login_step("https://www.facebook.com/login",         "Log into Facebook in the browser window.",    "will open DeviantArt next")
            login_step("https://www.deviantart.com/users/login", "Log into DeviantArt in the browser window.",  "will open 500px again to confirm")
            login_step("https://500px.com/",                     "Confirm 500px is still logged in (or log in again if needed).", "press ENTER to finish")
            close_context_gracefully(ctx)
        print("Logins saved. You can now run: python upload.py --no-submit")
        sys.exit(0)

    # Clear image cache mode
    if args.clear_image_cache:
        if IMAGE_CACHE_DIR.exists():
            files = list(IMAGE_CACHE_DIR.glob("*.jpg")) + list(IMAGE_CACHE_DIR.glob("*.png"))
            for f in files:
                f.unlink()
            print(f"Deleted {len(files)} cached image(s) from {IMAGE_CACHE_DIR}")
        else:
            print("Image cache directory does not exist — nothing to clear.")
        write_cache_stats()
        sys.exit(0)

    # Import X.com cookies mode
    if args.import_x_cookies:
        cookie_file = Path(args.import_x_cookies)
        if not cookie_file.exists():
            print(f"ERROR: Cookie file not found: {cookie_file}")
            sys.exit(1)
        with open(cookie_file, encoding="utf-8") as f:
            raw_cookies = json.load(f)

        # Normalise Cookie-Editor export format → Playwright format
        pw_cookies = []
        for c in raw_cookies:
            cookie = {
                "name":   c["name"],
                "value":  c["value"],
                "domain": c.get("domain", ".x.com"),
                "path":   c.get("path", "/"),
                "secure": c.get("secure", False),
                "httpOnly": c.get("httpOnly", False),
                "sameSite": {"no_restriction": "None", "lax": "Lax", "strict": "Strict"}.get((c.get("sameSite") or "").lower(), "None"),
            }
            if c.get("expirationDate"):
                cookie["expires"] = int(c["expirationDate"])
            pw_cookies.append(cookie)

        print(f"Importing {len(pw_cookies)} cookies into profile...")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(args.profile),
                headless=False,
                executable_path=find_chrome(),
                args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jerusalem",
                locale="en-IL",
                **_proxy_kwarg,
            )
            ctx.add_cookies(pw_cookies)
            page = ctx.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            apply_stealth(page)
            page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            if "home" in page.url:
                print("SUCCESS: Logged into X.com.")
            else:
                print(f"WARNING: Expected x.com/home but ended up at {page.url}")
                print("You may not be fully logged in — check the browser window.")
            print("Press ENTER to close...")
            input()
            close_context_gracefully(ctx)
        sys.exit(0)

    if args.import_fb_cookies:
        cookie_file = Path(args.import_fb_cookies)
        if not cookie_file.exists():
            print(f"ERROR: Cookie file not found: {cookie_file}")
            sys.exit(1)
        with open(cookie_file, encoding="utf-8") as f:
            raw_cookies = json.load(f)
        pw_cookies = []
        for c in raw_cookies:
            cookie = {
                "name":     c["name"],
                "value":    c["value"],
                "domain":   c.get("domain", ".facebook.com"),
                "path":     c.get("path", "/"),
                "secure":   c.get("secure", False),
                "httpOnly": c.get("httpOnly", False),
                "sameSite": {"no_restriction": "None", "lax": "Lax", "strict": "Strict"}.get((c.get("sameSite") or "").lower(), "None"),
            }
            if c.get("expirationDate"):
                cookie["expires"] = int(c["expirationDate"])
            pw_cookies.append(cookie)
        print(f"Importing {len(pw_cookies)} Facebook cookies into profile...")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(args.profile),
                headless=False,
                executable_path=find_chrome(),
                args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jerusalem",
                locale="en-IL",
                **_proxy_kwarg,
            )
            ctx.add_cookies(pw_cookies)
            page = ctx.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            apply_stealth(page)
            page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            if "facebook.com" in page.url and "login" not in page.url:
                print("SUCCESS: Logged into Facebook.")
            else:
                print(f"WARNING: Ended up at {page.url} — may not be logged in.")
            print("Press ENTER to close...")
            input()
            close_context_gracefully(ctx)
        sys.exit(0)

    # Fix Facebook location (Current City in profile)
    if args.fix_fb_location:
        print(f"Opening Facebook profile settings (profile: {args.profile})")
        print("Navigate to About → Living → Current city and set it to your city.")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(args.profile),
                headless=False,
                executable_path=find_chrome(),
                args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jerusalem",
                locale="en-IL",
                **_proxy_kwarg,
            )
            page = ctx.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            page.goto("https://www.facebook.com/profile.php?sk=about_living", wait_until="domcontentloaded", timeout=30000)
            print("Press ENTER when done...")
            input()
            close_context_gracefully(ctx)
        sys.exit(0)

    # Find Instagram Business Account ID
    if args.setup_ig:
        config = load_config(args.config)
        token = config.get("accounts", {}).get("instagram", {}).get("access_token", "").strip()
        if not token:
            print("ERROR: No access_token in config.json accounts.instagram")
            sys.exit(1)
        print("Looking up Facebook Pages and linked Instagram Business Accounts...")
        try:
            resp = requests.get(
                "https://graph.facebook.com/v21.0/me/accounts",
                params={"access_token": token},
                timeout=15,
            )
            resp.raise_for_status()
            pages = resp.json().get("data", [])
            if not pages:
                print("No Facebook Pages found for this token.")
                sys.exit(1)
            for page in pages:
                page_id   = page["id"]
                page_name = page["name"]
                page_token = page.get("access_token", token)
                ig_resp = requests.get(
                    f"https://graph.facebook.com/v21.0/{page_id}",
                    params={"fields": "instagram_business_account", "access_token": page_token},
                    timeout=15,
                )
                ig_data = ig_resp.json().get("instagram_business_account", {})
                ig_id = ig_data.get("id", "none")
                print(f"  Page: {page_name} (ID: {page_id})")
                print(f"    → Instagram Business Account ID: {ig_id}")
                if ig_id != "none":
                    print(f"    → Put this in config.json accounts.instagram.user_id: {ig_id}")
        except Exception as e:
            print(f"ERROR: {e}")
            sys.exit(1)
        sys.exit(0)

    # Refresh Instagram long-lived token
    if args.refresh_ig_token:
        config = load_config(args.config)
        ig_cfg = config.get("accounts", {}).get("instagram", {})
        token = ig_cfg.get("access_token", "").strip()
        if not token:
            print("ERROR: No access_token in config.json accounts.instagram")
            sys.exit(1)
        try:
            app_id     = ig_cfg.get("app_id", "").strip()
            app_secret = ig_cfg.get("app_secret", "").strip()
            if not app_id or not app_secret:
                print("ERROR: app_id and app_secret required in config.json accounts.instagram for token refresh")
                sys.exit(1)
            resp = requests.get(
                "https://graph.facebook.com/v21.0/oauth/access_token",
                params={"grant_type": "fb_exchange_token", "client_id": app_id,
                        "client_secret": app_secret, "fb_exchange_token": token},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            new_token = data["access_token"]
            expires_in = data.get("expires_in", 0)
            print(f"Token refreshed! Valid for {expires_in // 86400} more days.")
            ig_cfg["access_token"] = new_token
            config.setdefault("accounts", {})["instagram"] = ig_cfg
            with open(args.config, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2, ensure_ascii=False)
            print(f"config.json updated.")
        except Exception as e:
            print(f"ERROR: Token refresh failed: {e}")
            sys.exit(1)
        sys.exit(0)

    # Clear VK drafts mode
    if args.clear_vk_drafts:
        print(f"Opening browser to clear VK drafts (profile: {args.profile})")
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(args.profile),
                headless=False,
                executable_path=find_chrome(),
                args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
                viewport={"width": 1280, "height": 900},
                timezone_id="Asia/Jerusalem",
                locale="en-IL",
                **_proxy_kwarg,
            )
            page = ctx.new_page()
            page.goto("https://vk.com", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)

            # Attempt programmatic clear of VK's localStorage and IndexedDB
            result = page.evaluate("""async () => {
                const cleared = [];
                // Clear localStorage
                const lsCount = localStorage.length;
                localStorage.clear();
                cleared.push('localStorage (' + lsCount + ' keys)');
                // Clear sessionStorage
                sessionStorage.clear();
                cleared.push('sessionStorage');
                // Clear all IndexedDB databases
                try {
                    const dbs = await indexedDB.databases();
                    for (const db of dbs) {
                        indexedDB.deleteDatabase(db.name);
                    }
                    cleared.push('IndexedDB (' + dbs.length + ' databases)');
                } catch(e) {
                    cleared.push('IndexedDB (error: ' + e.message + ')');
                }
                return cleared;
            }""")
            print("Cleared: " + ", ".join(result))
            print("\nIf drafts are still visible, clear them manually:")
            print("  DevTools (F12) → Application → Storage → Clear site data")
            print("\nPress ENTER when done...")
            input()
            close_context_gracefully(ctx)
        print("VK drafts cleared. You can now run the upload.")
        sys.exit(0)

    # Load config
    config = load_config(args.config)
    muse_config(args.config)
    _wt = config.get("wait_times", {})
    if _wt:
        WAIT_TIMES["500px"]    = int(_wt.get("500px",    WAIT_TIMES["500px"]    // 1000)) * 1000
        WAIT_TIMES["35photo"]  = int(_wt.get("35photo",  WAIT_TIMES["35photo"]  // 1000)) * 1000
        WAIT_TIMES["vk"]       = int(_wt.get("vk",       WAIT_TIMES["vk"]       // 1000)) * 1000
        WAIT_TIMES["vk_group"] = int(_wt.get("vk_group", WAIT_TIMES["vk_group"] // 1000)) * 1000
        WAIT_TIMES["x"]        = int(_wt.get("x",        WAIT_TIMES["x"]        // 1000)) * 1000
        WAIT_TIMES["bluesky"]  = int(_wt.get("bluesky",  WAIT_TIMES["bluesky"]  // 1000)) * 1000
        WAIT_TIMES["facebook"] = int(_wt.get("facebook", WAIT_TIMES["facebook"] // 1000)) * 1000
        WAIT_TIMES["youpic"]   = int(_wt.get("youpic",   WAIT_TIMES["youpic"]   // 1000)) * 1000

    # Auto-refresh Instagram token every 30 days
    _ig_cfg = config.get("accounts", {}).get("instagram", {})
    if _ig_cfg.get("access_token") and _ig_cfg.get("app_id") and _ig_cfg.get("app_secret"):
        from datetime import date as _date
        _last = _ig_cfg.get("token_last_refreshed", "")
        _needs_refresh = True
        if _last:
            try:
                _delta = (_date.today() - _date.fromisoformat(_last)).days
                _needs_refresh = _delta >= 30
            except ValueError:
                pass
        if _needs_refresh:
            print("Auto-refreshing Instagram token (30-day interval)...")

            def _ig_save_cfg():
                config["accounts"]["instagram"] = _ig_cfg
                with open(args.config, "w", encoding="utf-8") as _f:
                    json.dump(config, _f, indent=2, ensure_ascii=False)

            def _ig_redact(_s):
                # Request URLs carry the app secret and the token — never print them.
                _s = str(_s)
                for _secret in (_ig_cfg.get("app_secret"), _ig_cfg.get("access_token")):
                    if _secret:
                        _s = _s.replace(_secret, "***")
                return _s

            try:
                # A token that never expires can't be exchanged (Graph answers 400),
                # so check it first and only exchange tokens that do expire.
                _tok = _ig_cfg["access_token"]
                _dbg = requests.get("https://graph.facebook.com/debug_token",
                                    params={"input_token": _tok, "access_token": _tok},
                                    timeout=15)
                _dd = _dbg.json().get("data", {}) if _dbg.ok else {}
                if _dd.get("is_valid") and _dd.get("expires_at") == 0:
                    _ig_cfg["token_last_refreshed"] = _date.today().isoformat()
                    _ig_save_cfg()
                    print("  Instagram token never expires — no refresh needed (next check in 30 days).")
                else:
                    _resp = requests.get(
                        "https://graph.facebook.com/v21.0/oauth/access_token",
                        params={"grant_type": "fb_exchange_token",
                                "client_id": _ig_cfg["app_id"],
                                "client_secret": _ig_cfg["app_secret"],
                                "fb_exchange_token": _tok},
                        timeout=15,
                    )
                    if not _resp.ok:
                        try:
                            _fb_msg = _resp.json().get("error", {}).get("message", "")
                        except ValueError:
                            _fb_msg = ""
                        raise RuntimeError(f"HTTP {_resp.status_code} from Graph API: {_fb_msg}")
                    _ig_cfg["access_token"] = _resp.json()["access_token"]
                    _ig_cfg["token_last_refreshed"] = _date.today().isoformat()
                    _ig_save_cfg()
                    print("  Instagram token refreshed and saved.")
            except Exception as _e:
                print(f"  WARNING: Instagram token auto-refresh failed: {_ig_redact(_e)}")
                print(f"  Token unchanged — will retry on next run.")

    # Load and filter CSV
    all_rows = load_queue(args.csv)
    target_rows = filter_rows(all_rows, args.row)

    if not target_rows:
        print("No rows to upload.")
        print("Check that: status=Approved and platforms contains a supported platform.")
        sys.exit(0)

    print(f"Found {len(target_rows)} row(s) to upload.")

    # Dry run
    if args.dry_run:
        print_dry_run(target_rows, config)
        sys.exit(0)

    # Check profile exists
    if not args.profile.exists():
        print("ERROR: No browser profile found. Run first:  python upload.py --login")
        sys.exit(1)

    # -- Run log --
    LOGS_DIR.mkdir(exist_ok=True)
    from datetime import datetime as _dt2
    _run_log_path = LOGS_DIR / f"run_{_dt2.now().strftime('%Y%m%d_%H%M%S')}.log"
    _run_log = open(_run_log_path, "w")
    global _run_log_fh
    _run_log_fh = _run_log
    write_run_log("START", "rows=" + ",".join(r["upload_id"] for r in target_rows))
    print(f"  Run log: {_run_log_path}")

    # Launch browser
    print(f"\nLaunching browser (profile: {args.profile})")
    with sync_playwright() as pw:
        context = pw.chromium.launch_persistent_context(
            user_data_dir=str(args.profile),
            headless=False,
            executable_path=find_chrome(),
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
            viewport={"width": 1280, "height": 900},
            slow_mo=100,
            timezone_id="Asia/Jerusalem",
            locale="en-IL",
            geolocation={"latitude": 32.08, "longitude": 34.78},
            permissions=["geolocation"],
            **_proxy_kwarg,
        )
        page = context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        apply_stealth(page)
        _current_pid = get_chromium_pid()
        write_run_log("LAUNCH", "initial browser", pid=_current_pid)

        # ── Pre-flight login verification ─────────────────────
        if not args.skip_login_check:
            needed_platforms = collect_required_platforms(target_rows)
            if args.platform:
                needed_platforms &= {args.platform.strip().upper()}
            failed_logins, unreachable_logins = run_login_checks(page, needed_platforms)
            # A run aimed at one platform (manual, or a catch-up) still stops
            # on a logout; a normal run re-checks, then skips the platform.
            skipping = bool(failed_logins) and not args.platform
            if skipping:
                failed_logins = recheck_logged_out(page, failed_logins)
                skipping = bool(failed_logins)
            if not os.environ.get("LOGIN_CATCHUP"):   # the catch-up reports its own outcome
                send_preflight_notification(needed_platforms, failed_logins, unreachable_logins, skipping=skipping)
            if skipping:
                _logged_out.update(failed_logins)
                print("WARNING: logged out of " + ", ".join(failed_logins)
                      + " — skipping them this run; login_catchup.py will retry")
                failed_logins = []
            if unreachable_logins:
                print("WARNING: couldn't reach " + ", ".join(unreachable_logins)
                      + " during pre-flight — continuing; their upload steps will retry")
            if failed_logins:
                print("ERROR: Not logged in to: " + ", ".join(failed_logins))
                print("Run:   python upload.py --login")
                close_context_gracefully(context)
                sys.exit(1)
            print("Login checks done. Starting uploads...")

        results_summary = []
        _youpic_attempted = False

        try:
            for i, row in enumerate(target_rows):
                print(f"\n{'=' * 60}")
                print(f"[{i + 1}/{len(target_rows)}] {row['upload_id']} — {row.get('title', '?')}")
                print(f"{'=' * 60}")

                _row_start = time.time()
                global _current_row_id, _current_platforms, _current_row_start, _current_csv_path
                _current_row_id    = row["upload_id"]
                _current_row_start = _row_start
                _current_csv_path  = str(args.csv)
                platforms = get_row_platforms(row)
                _current_platforms = platforms
                all_row_platforms = platforms  # full set — used for final status check
                if args.platform:
                    requested = args.platform.strip().upper()
                    if requested not in platforms:
                        print(f"  WARNING: --platform {requested} not in row's platforms ({', '.join(sorted(platforms))}) — skipping")
                        continue
                    platforms = {requested}
                print(f"  Platforms: {', '.join(sorted(platforms))}")
                # YouPic catch-up runs report their outcome themselves (one
                # clear message from youpic_catchup.py), so skip the generic
                # live/final summary for them.
                _quiet_summary = bool(os.environ.get("YOUPIC_CATCHUP") or os.environ.get("LOGIN_CATCHUP"))
                if not args.dry_run and not args.no_submit and not _quiet_summary:
                    start_live_summary(row, platforms)

                desc_full = build_description(row, config)
                tags = prepare_tags(row.get("keywords", ""))
                errors = []
                image_path = None
                ok_500px = False
                ok_35p = False
                ok_youpic = False
                youpic_deferred = False
                ok_vk = False
                ok_x = False
                ok_bsky = False
                ok_ig = False
                ok_fb = False
                ok_da = False

                # Logged out at pre-flight: skip here, retry via login_catchup.py
                platforms_skipped = platforms & _logged_out
                platforms = platforms - platforms_skipped
                for _p in sorted(platforms_skipped):
                    _name = PLATFORM_NAMES.get(_p, _p)
                    print(f"\n  {_name}: skipped — logged out")
                    write_run_log(_p, "deferred (logged out)", pid=get_chromium_pid())
                    errors.append(f"{_name}: deferred — logged out")
                    if not args.no_submit:
                        login_catchup_add(row["upload_id"], _p)

                # ── 500PX (must run before DA) ────────────────────
                if "500PX" in platforms:
                    already = row.get("url_500px", "").strip()
                    if already:
                        print(f"\n  500px: already uploaded ({already}) — skipping")
                        write_run_log("500PX", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── 500px Upload ──")
                        t0_500px = time.time()
                        # Download image from Sta.sh if not already downloaded
                        if not image_path:
                            stash_url = row.get("stash_url_nsfw", "").strip()
                            if stash_url:
                                image_path = download_stash_image(page, stash_url, row["upload_id"])
                            else:
                                print("  WARNING: No stash_url_nsfw — cannot download image")

                        tags_500px = tags[:TAG_LIMIT_500PX]
                        try:
                            result_500px = upload_to_500px(
                                page, row, desc_full, tags_500px, image_path, args.no_submit
                            )
                        except PlaywrightTimeout as e:
                            result_500px = {"success": False, "url_500px": "", "error": f"Timeout: {e}"}
                        except Exception as e:
                            result_500px = {"success": False, "url_500px": "", "error": f"Unexpected: {e}"}

                        if result_500px["success"]:
                            ok_500px = True
                            print(f"  500px: SUCCESS ({time.time()-t0_500px:.0f}s) — {result_500px.get('url_500px', '')}")
                            write_run_log("500PX", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_500px.get("error", "unknown")
                            print(f"  500px: FAILED ({time.time()-t0_500px:.0f}s) — {err}")
                            write_run_log("500PX", "FAILED", pid=get_chromium_pid())
                            errors.append(f"500px: {err}")
                            # Screenshot on failure
                            shot_path = error_shot_path(row['upload_id'], "500px")
                            try:
                                page.screenshot(path=str(shot_path))
                                print(f"  Error screenshot: {shot_path}")
                            except Exception:
                                pass

                        # Update CSV with 500px result
                        url_500px = result_500px.get("url_500px", "")
                        if url_500px and url_500px not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_500px": url_500px})

                # ── 35photo (between 500px and DA) ────────────────
                if "35P" in platforms:
                    already = row.get("url_35p", "").strip()
                    if already:
                        print(f"\n  35photo: already uploaded ({already}) — skipping")
                        write_run_log("35PHOTO", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── 35photo Upload ──")
                        t0_35p = time.time()
                        # Download image from Sta.sh if not already downloaded
                        if not image_path:
                            stash_url = row.get("stash_url_nsfw", "").strip()
                            if stash_url:
                                image_path = download_stash_image(page, stash_url, row["upload_id"])
                            else:
                                print("  WARNING: No stash_url_nsfw — cannot download image")

                        tags_35p = tags[:TAG_LIMIT_500PX]
                        try:
                            result_35p = upload_to_35photo(
                                page, row, desc_full, tags_35p, image_path, args.no_submit,
                                handle=config.get("accounts", {}).get("35photo", "") or "rozmanerik"
                            )
                        except PlaywrightTimeout as e:
                            result_35p = {"success": False, "url_35p": "", "error": f"Timeout: {e}"}
                        except Exception as e:
                            result_35p = {"success": False, "url_35p": "", "error": f"Unexpected: {e}"}

                        if result_35p["success"]:
                            ok_35p = True
                            print(f"  35photo: SUCCESS ({time.time()-t0_35p:.0f}s) — {result_35p.get('url_35p', '')}")
                            _a35 = result_35p.get("attempt", 1)
                            write_run_log("35PHOTO", "SUCCESS" if _a35 == 1 else f"SUCCESS (attempt {_a35}/{P35_MAX_ATTEMPTS})",
                                          pid=get_chromium_pid())
                        else:
                            err = result_35p.get("error", "unknown")
                            print(f"  35photo: FAILED ({time.time()-t0_35p:.0f}s) — {err}")
                            write_run_log("35PHOTO", "FAILED", pid=get_chromium_pid())
                            errors.append(f"35photo: {err}")
                            # Screenshot on failure
                            shot_path = error_shot_path(row['upload_id'], "35p")
                            try:
                                page.screenshot(path=str(shot_path))
                                print(f"  Error screenshot: {shot_path}")
                            except Exception:
                                pass

                        # Update CSV with 35photo result
                        url_35p = result_35p.get("url_35p", "")
                        if url_35p and url_35p not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_35p": url_35p})

                # ── YouPic (after 35photo, before the pre-VK restart) ──
                if "YOUPIC" in platforms:
                    already = row.get("url_youpic", "").strip()
                    if already:
                        print(f"\n  YouPic: already uploaded ({already}) — skipping")
                        write_run_log("YOUPIC", "skipped", pid=get_chromium_pid())
                    elif _youpic_attempted:
                        # Since 2027-01-02 (Erik, Access plan) normal runs post
                        # YouPic themselves again. One YouPic upload per run;
                        # a second row in the same run goes to the catch-up,
                        # which keeps the daily pacing (youpic_catchup.py).
                        youpic_deferred = True
                        print("\n  YouPic: handed to the catch-up job (one YouPic upload per run)")
                        write_run_log("YOUPIC", "deferred (catch-up)", pid=get_chromium_pid())
                        errors.append("YouPic: deferred — posted by the catch-up job")
                        youpic_history(row["upload_id"], "handed to catch-up", "one YouPic upload per run — slot already used this run")
                        if not args.no_submit:
                            youpic_schedule_catchup(0, row["upload_id"], handoff=True)
                    else:
                        print(f"\n  ── YouPic Upload ──")
                        t0_youpic = time.time()
                        if not image_path:
                            stash_url = row.get("stash_url_nsfw", "").strip()
                            if stash_url:
                                image_path = download_stash_image(page, stash_url, row["upload_id"])
                            else:
                                print("  WARNING: No stash_url_nsfw — cannot download image")
                        _yp_handle = config.get("accounts", {}).get("youpic", "") or "erozman"
                        try:
                            result_youpic = upload_to_youpic(
                                page, row, desc_full, tags, image_path, args.no_submit, handle=_yp_handle
                            )
                        except PlaywrightTimeout as e:
                            result_youpic = {"success": False, "url_youpic": "", "error": f"Timeout: {e}", "deferred": False}
                        except Exception as e:
                            result_youpic = {"success": False, "url_youpic": "", "error": f"Unexpected: {e}", "deferred": False}
                        if not args.no_submit:
                            _youpic_attempted = True

                        if result_youpic["success"]:
                            ok_youpic = True
                            print(f"  YouPic: SUCCESS ({time.time()-t0_youpic:.0f}s) — {result_youpic.get('url_youpic', '')}")
                            write_run_log("YOUPIC", "SUCCESS", pid=get_chromium_pid())
                            youpic_history(row["upload_id"], "no-submit test" if args.no_submit else "SUCCESS",
                                           f"{result_youpic.get('url_youpic', '')} ({time.time()-t0_youpic:.0f}s)")
                        elif result_youpic.get("deferred"):
                            youpic_deferred = True
                            err = result_youpic.get("error", "")
                            print(f"  YouPic: DEFERRED — {err}")
                            write_run_log("YOUPIC", "deferred (24h cap)", pid=get_chromium_pid())
                            errors.append(f"YouPic: deferred — {err}")
                            youpic_history(row["upload_id"], "deferred", err)
                            if not args.no_submit:
                                youpic_schedule_catchup(result_youpic.get("wait_secs", 3600), row["upload_id"])
                        else:
                            err = result_youpic.get("error", "unknown")
                            print(f"  YouPic: FAILED ({time.time()-t0_youpic:.0f}s) — {err}")
                            write_run_log("YOUPIC", "FAILED", pid=get_chromium_pid())
                            errors.append(f"YouPic: {err}")
                            youpic_history(row["upload_id"], "FAILED", f"{err[:300]} ({time.time()-t0_youpic:.0f}s)")
                            shot_path = error_shot_path(row['upload_id'], "youpic")
                            try:
                                page.screenshot(path=str(shot_path))
                                print(f"  Error screenshot: {shot_path}")
                            except Exception:
                                pass

                        url_youpic = result_youpic.get("url_youpic", "")
                        if url_youpic and url_youpic not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_youpic": url_youpic})


                # -- Browser restart (pre-VK memory cleanup) --
                print("\n  -- Restarting browser (pre-VK memory cleanup) --")
                try:
                    close_context_gracefully(context)
                except Exception:
                    pass
                context = pw.chromium.launch_persistent_context(
                    user_data_dir=str(args.profile),
                    headless=False,
                    executable_path=find_chrome(),
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--no-first-run",
                        "--no-default-browser-check",
                    ],
                    viewport={"width": 1280, "height": 900},
                    slow_mo=100,
                    timezone_id="Asia/Jerusalem",
                    locale="en-IL",
                    geolocation={"latitude": 32.08, "longitude": 34.78},
                    permissions=["geolocation"],
                    **_proxy_kwarg,
                )
                page = context.new_page()
                page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                apply_stealth(page)
                _current_pid = get_chromium_pid()
                write_run_log("RESTART", "intentional pre-VK", pid=_current_pid)
                print("  Browser restarted.\n")

                # ── VK (API-based, between 35P and DA) ───────────
                if "VK" in platforms:
                    already = row.get("url_vk", "").strip()
                    if already:
                        print(f"\n  VK: already uploaded ({already}) — skipping")
                        write_run_log("VK", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── VK Upload ──")
                        t0_vk = time.time()
                        # Download image from Sta.sh if not already downloaded
                        if not image_path:
                            stash_url = row.get("stash_url_nsfw", "").strip()
                            if stash_url:
                                image_path = download_stash_image(page, stash_url, row["upload_id"])
                            else:
                                print("  WARNING: No stash_url_nsfw — cannot download image")

                        vk_tag_people = row.get("vk_tag_people", "").strip()
                        vk_groups = row.get("vk_groups", "").strip()
                        vk_group_caption = row.get("vk_group_caption", "").strip()
                        _vk_film_parts = []
                        if row.get("film_used", "").strip().upper() == "TRUE":
                            if row.get("film_camera", "").strip(): _vk_film_parts.append(f"Camera: {row['film_camera'].strip()}")
                            if row.get("film_lens", "").strip(): _vk_film_parts.append(f"Lens: {row['film_lens'].strip()}")
                            if row.get("film_stock", "").strip(): _vk_film_parts.append(f"Film: {row['film_stock'].strip()}")
                            if row.get("film_developed_by", "").strip(): _vk_film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")

                        try:
                            result_vk = upload_to_vk(
                                page, desc_full, image_path,
                                vk_tag_people=vk_tag_people,
                                vk_groups=vk_groups,
                                vk_group_caption=vk_group_caption,
                                film_info="\n".join(_vk_film_parts),
                                photographer=config.get("accounts", {}).get("vk", ""),
                                model_name=row.get("model_name", "").strip(),
                                mua_name=row.get("mua_name", "").strip(),
                                studio_name=row.get("studio_name", "").strip(),
                                no_submit=args.no_submit,
                            )
                        except Exception as e:
                            result_vk = {"success": False, "url_vk": "", "error": f"Unexpected: {e}"}

                        if result_vk["success"]:
                            ok_vk = True
                            print(f"  VK: SUCCESS ({time.time()-t0_vk:.0f}s) — {result_vk.get('url_vk', '')}")
                            write_run_log("VK", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_vk.get("error", "unknown")
                            print(f"  VK: FAILED ({time.time()-t0_vk:.0f}s) — {err}")
                            write_run_log("VK", "FAILED", pid=get_chromium_pid())
                            errors.append(f"VK: {err}")

                        # Update CSV with VK result
                        url_vk = result_vk.get("url_vk", "")
                        vk_updates = {}
                        if url_vk and url_vk not in ("NO_SUBMIT",):
                            vk_updates["url_vk"] = url_vk
                        vk_gr = result_vk.get("vk_groups_result", "")
                        if vk_gr:
                            vk_updates["vk_groups_result"] = vk_gr
                        if vk_updates:
                            save_row_update(args.csv, row["upload_id"], vk_updates)
                # ── X (between VK and DA) ────────────────────────
                if "X" in platforms:
                    already = row.get("url_x", "").strip()
                    if already:
                        print(f"\n  X: already uploaded ({already}) — skipping")
                        write_run_log("X", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── X.com Upload ──")
                        t0_x = time.time()
                        # Download image from Sta.sh if not already downloaded
                        if not image_path:
                            stash_url = row.get("stash_url_nsfw", "").strip()
                            if stash_url:
                                image_path = download_stash_image(page, stash_url, row["upload_id"])
                            else:
                                print("  WARNING: No stash_url_nsfw — cannot download image")

                        _film_parts = []
                        if row.get("film_used", "").strip().upper() == "TRUE":
                            if row.get("film_camera", "").strip(): _film_parts.append(f"Camera: {row['film_camera'].strip()}")
                            if row.get("film_lens", "").strip(): _film_parts.append(f"Lens: {row['film_lens'].strip()}")
                            if row.get("film_stock", "").strip(): _film_parts.append(f"Film: {row['film_stock'].strip()}")
                            if row.get("film_developed_by", "").strip(): _film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")
                        post_text = build_x_post_text(get_effective_title(row), row.get("keywords", ""), model_name=row.get("model_name", "").strip(), x_handle=row.get("x_tag_people", "").strip(), film_info="\n".join(_film_parts), mua_name=row.get("mua_name", "").strip(), studio_name=row.get("studio_name", "").strip())
                        print(f"    Post text ({len(post_text)} chars): {post_text}")

                        try:
                            result_x = upload_to_x(page, post_text, image_path, args.no_submit)
                        except Exception as e:
                            result_x = {"success": False, "url_x": "", "error": f"Unexpected: {e}"}

                        if result_x["success"]:
                            ok_x = True
                            print(f"  X: SUCCESS ({time.time()-t0_x:.0f}s) — {result_x.get('url_x', '')}")
                            write_run_log("X", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_x.get("error", "unknown")
                            print(f"  X: FAILED ({time.time()-t0_x:.0f}s) — {err}")
                            write_run_log("X", "FAILED", pid=get_chromium_pid())
                            errors.append(f"X: {err}")

                        # Update CSV with X result
                        url_x = result_x.get("url_x", "")
                        if url_x and url_x not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_x": url_x})

                # ── BSKY (between X and FB) ─────────────────────
                if "BSKY" in platforms:
                    already = row.get("url_bsky", "").strip()
                    if already:
                        print(f"\n  BSKY: already uploaded ({already}) — skipping")
                        write_run_log("BSKY", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── Bluesky Upload ──")
                        t0_bsky = time.time()
                        # Download image from Sta.sh if not already downloaded
                        if not image_path:
                            stash_url = row.get("stash_url_nsfw", "").strip()
                            if stash_url:
                                image_path = download_stash_image(page, stash_url, row["upload_id"])
                            else:
                                print("  WARNING: No stash_url_nsfw — cannot download image")

                        is_nsfw = row.get("da_nsfw_flag", "").strip().upper() == "TRUE"
                        _film_parts = []
                        if row.get("film_used", "").strip().upper() == "TRUE":
                            if row.get("film_camera", "").strip(): _film_parts.append(f"Camera: {row['film_camera'].strip()}")
                            if row.get("film_lens", "").strip(): _film_parts.append(f"Lens: {row['film_lens'].strip()}")
                            if row.get("film_stock", "").strip(): _film_parts.append(f"Film: {row['film_stock'].strip()}")
                            if row.get("film_developed_by", "").strip(): _film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")
                        _bsky_handle = row.get("bsky_tag_people", "").strip()
                        post_text = build_bsky_post_text(get_effective_title(row), row.get("keywords", ""), model_name=row.get("model_name", "").strip(), film_info="\n".join(_film_parts), caption=row.get("caption", "").strip(), mua_name=row.get("mua_name", "").strip(), studio_name=row.get("studio_name", "").strip(), bsky_handle=_bsky_handle)
                        print(f"    Post text ({len(post_text)} chars): {post_text}")

                        try:
                            result_bsky = upload_to_bsky(page, post_text, image_path, is_nsfw, args.no_submit, bsky_handle=_bsky_handle, account_handle=config.get("accounts", {}).get("bluesky", ""))
                        except Exception as e:
                            result_bsky = {"success": False, "url_bsky": "", "error": f"Unexpected: {e}"}

                        if result_bsky["success"]:
                            ok_bsky = True
                            print(f"  BSKY: SUCCESS ({time.time()-t0_bsky:.0f}s) — {result_bsky.get('url_bsky', '')}")
                            write_run_log("BSKY", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_bsky.get("error", "unknown")
                            print(f"  BSKY: FAILED ({time.time()-t0_bsky:.0f}s) — {err}")
                            write_run_log("BSKY", "FAILED", pid=get_chromium_pid())
                            errors.append(f"BSKY: {err}")

                        # Update CSV with BSKY result
                        url_bsky = result_bsky.get("url_bsky", "")
                        if url_bsky and url_bsky not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_bsky": url_bsky})

                # ── Safe copy for Muse and the FB group poster ────
                # The IG/FB steps used to download it as a side effect.
                if ticked_muse_platforms(row) and not args.platform \
                        and row.get("da_nsfw_flag", "").strip().upper() == "TRUE":
                    _safe = row.get("stash_url_safe", "").strip()
                    if _safe and _safe != row.get("stash_url_nsfw", "").strip():
                        try:
                            if not download_stash_image(page, _safe, row["upload_id"] + "_safe"):
                                print("  WARNING: could not save the safe copy for Muse")
                        except Exception as e:
                            print(f"  WARNING: could not save the safe copy for Muse: {e}")

                # ── IG (between BSKY and FB) ──────────────────────
                if "IG" in platforms:
                    already = row.get("url_ig", "").strip()
                    if already:
                        print(f"\n  IG: already uploaded ({already}) — skipping")
                        write_run_log("IG", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── Instagram Upload ──")
                        t0_ig = time.time()
                        result_ig = None
                        is_nsfw_ig = row.get("da_nsfw_flag", "").strip().upper() == "TRUE"

                        # NSFW safety: Instagram is very strict — never upload NSFW image
                        # If NSFW flag set, require stash_url_safe; if missing, fail hard
                        # NSFW guard: always fetch the safe image for IG when NSFW flag is set,
                        # even if image_path was already downloaded (NSFW) for earlier platforms.
                        ig_image_path = None
                        if is_nsfw_ig:
                            safe_url = row.get("stash_url_safe", "").strip()
                            nsfw_url = row.get("stash_url_nsfw", "").strip()
                            if not safe_url:
                                result_ig = {"success": False, "url_ig": "",
                                             "error": "NSFW photo has no stash_url_safe — refusing to upload to Instagram"}
                            elif safe_url == nsfw_url:
                                result_ig = {"success": False, "url_ig": "",
                                             "error": "stash_url_safe is identical to stash_url_nsfw — refusing to upload NSFW image to Instagram"}
                            else:
                                ig_image_path = download_stash_image(page, safe_url, row["upload_id"] + "_safe")
                                print(f"    Using safe image (NSFW flag set)")
                        else:
                            # Not NSFW — reuse already-downloaded image or fetch now
                            ig_image_path = image_path
                            if not ig_image_path:
                                stash_url = row.get("stash_url_nsfw", "").strip() or row.get("stash_url", "").strip()
                                if stash_url:
                                    ig_image_path = download_stash_image(page, stash_url, row["upload_id"])
                                else:
                                    result_ig = {"success": False, "url_ig": "", "error": "No Sta.sh URL — cannot download image"}

                        if result_ig is None:
                            _ig_ok, _ig_err = validate_ig_image(ig_image_path)
                            if not _ig_ok:
                                result_ig = {"success": False, "url_ig": "", "error": f"Image validation failed: {_ig_err}"}
                        if result_ig is None:
                            _film_parts = []
                            if row.get("film_used", "").strip().upper() == "TRUE":
                                if row.get("film_camera", "").strip(): _film_parts.append(f"Camera: {row['film_camera'].strip()}")
                                if row.get("film_lens", "").strip(): _film_parts.append(f"Lens: {row['film_lens'].strip()}")
                                if row.get("film_stock", "").strip(): _film_parts.append(f"Film: {row['film_stock'].strip()}")
                                if row.get("film_developed_by", "").strip(): _film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")

                            # Resolve IG handles: CSV field is authoritative; fall back to
                            # model lookup so old entries work without needing a re-save
                            _ig_handles = [h.strip() for h in row.get("ig_tag_people", "").split(",") if h.strip()]
                            if not _ig_handles and row.get("model_name", "").strip():
                                _ml = next((m for m in config.get("model_lookup", [])
                                            if m.get("name", "").lower() == row["model_name"].strip().lower()), None)
                                if _ml and _ml.get("ig_handle", "").strip():
                                    _ig_handles = [_ml["ig_handle"].strip()]
                                    print(f"    IG handle from model lookup: {_ig_handles[0]}")

                            ig_caption = build_ig_caption(
                                get_effective_title(row),
                                row.get("keywords", ""),
                                model_name=row.get("model_name", "").strip(),
                                ig_handle=_ig_handles[0] if _ig_handles else "",
                                film_info="\n".join(_film_parts),
                                caption=row.get("caption", "").strip(),
                                mua_name=row.get("mua_name", "").strip(),
                                studio_name=row.get("studio_name", "").strip(),
                            )
                            print(f"    Caption ({len(ig_caption)} chars): {ig_caption[:80]}...")

                            ig_config = config.get("accounts", {}).get("instagram", {})
                            try:
                                result_ig = upload_to_instagram(ig_caption, ig_image_path, ig_config, args.no_submit, collaborators=_ig_handles or None)
                            except Exception as e:
                                result_ig = {"success": False, "url_ig": "", "error": f"Unexpected: {e}"}

                        if result_ig["success"]:
                            ok_ig = True
                            print(f"  IG: SUCCESS ({time.time()-t0_ig:.0f}s) — {result_ig.get('url_ig', '')}")
                            write_run_log("IG", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_ig.get("error", "unknown")
                            print(f"  IG: FAILED ({time.time()-t0_ig:.0f}s) — {err}")
                            write_run_log("IG", "FAILED", pid=get_chromium_pid())
                            errors.append(f"IG: {err}")

                        url_ig = result_ig.get("url_ig", "")
                        if url_ig and url_ig not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_ig": url_ig})

                # ── FB (between BSKY and DA) ───────────────────────
                if "FB" in platforms:
                    already = row.get("url_fb", "").strip()
                    if already:
                        print(f"\n  FB: already uploaded ({already}) — skipping")
                        write_run_log("FB", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── Facebook Upload ──")
                        t0_fb = time.time()
                        location_fb = row.get("location_500px", "").strip()
                        feeling_fb = row.get("fb_feeling", "").strip()
                        tag_people_fb = row.get("fb_tag_people", "").strip()
                        is_nsfw = row.get("da_nsfw_flag", "").strip().upper() == "TRUE"

                        # NSFW safety: never upload NSFW image to Facebook
                        # If NSFW, require stash_url_safe; if missing, fail hard
                        if is_nsfw:
                            safe_url = row.get("stash_url_safe", "").strip()
                            nsfw_url = row.get("stash_url_nsfw", "").strip()
                            if not safe_url:
                                result_fb = {"success": False, "url_fb": "",
                                             "error": "NSFW photo has no stash_url_safe — refusing to upload to Facebook"}
                            elif safe_url == nsfw_url:
                                result_fb = {"success": False, "url_fb": "",
                                             "error": "stash_url_safe is identical to stash_url_nsfw — refusing to upload NSFW image to Facebook"}
                            else:
                                # Download the safe version specifically for FB
                                fb_image_path = download_stash_image(page, safe_url, row["upload_id"] + "_safe")
                                fb_caption = build_description_fb(row)
                                print(f"    Caption: {fb_caption[:80]}...")
                                print(f"    Using safe image (NSFW flag set)")
                                try:
                                    result_fb = upload_to_fb(page, fb_caption, fb_image_path, location_fb, feeling_fb, tag_people_fb, args.no_submit)
                                except Exception as e:
                                    result_fb = {"success": False, "url_fb": "", "error": f"Unexpected: {e}"}
                        else:
                            # Non-NSFW: use the regular image (already downloaded or download now)
                            if not image_path:
                                stash_url = row.get("stash_url_nsfw", "").strip()
                                if stash_url:
                                    image_path = download_stash_image(page, stash_url, row["upload_id"])
                                else:
                                    print("  WARNING: No Sta.sh URL — cannot download image")

                            fb_caption = build_description_fb(row)
                            print(f"    Caption: {fb_caption[:80]}...")

                            try:
                                result_fb = upload_to_fb(page, fb_caption, image_path, location_fb, feeling_fb, tag_people_fb, args.no_submit)
                            except Exception as e:
                                result_fb = {"success": False, "url_fb": "", "error": f"Unexpected: {e}"}

                        if result_fb["success"]:
                            ok_fb = True
                            print(f"  FB: SUCCESS ({time.time()-t0_fb:.0f}s) — {result_fb.get('url_fb', '')}")
                            write_run_log("FB", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_fb.get("error", "unknown")
                            print(f"  FB: FAILED ({time.time()-t0_fb:.0f}s) — {err}")
                            write_run_log("FB", "FAILED", pid=get_chromium_pid())
                            errors.append(f"FB: {err}")

                        # Update CSV with FB result
                        url_fb = result_fb.get("url_fb", "")
                        if url_fb and url_fb not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"url_fb": url_fb})

                # -- Browser restart (pre-DA: give DA the cleanest browser) --
                if "DA" in platforms and not row.get("da_deviation_url", "").strip():
                    print("  -- Restarting browser (pre-DA cleanup) --")
                    try:
                        close_context_gracefully(context)
                    except Exception:
                        pass
                    context = pw.chromium.launch_persistent_context(
                        user_data_dir=str(args.profile),
                        headless=False,
                        executable_path=find_chrome(),
                        args=["--disable-blink-features=AutomationControlled","--no-first-run","--no-default-browser-check"],
                        viewport={"width": 1280, "height": 900},
                        slow_mo=100,
                        timezone_id="Asia/Jerusalem",
                        locale="en-IL",
                        geolocation={"latitude": 32.08, "longitude": 34.78},
                        permissions=["geolocation"],
                        **_proxy_kwarg,
                    )
                    page = context.new_page()
                    page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                    apply_stealth(page)
                    write_run_log("RESTART", "intentional pre-DA", pid=get_chromium_pid())
                    print("  Browser restarted.")

                # ── DA (must run last — consumes Sta.sh) ──────────
                if "DA" in platforms:
                    already = row.get("da_deviation_url", "").strip()
                    if already:
                        print(f"\n  DA: already uploaded ({already}) — skipping")
                        write_run_log("DA", "skipped", pid=get_chromium_pid())
                    else:
                        print(f"\n  ── DeviantArt Upload ──")
                        t0_da = time.time()
                        groups = parse_groups(row.get("da_groups", ""))
                        try:
                            result_da = upload_to_da(page, row, desc_full, tags, groups, args.no_submit)
                        except PlaywrightTimeout as e:
                            result_da = {"success": False, "deviation_url": "", "error": f"Timeout: {e}"}
                        except Exception as e:
                            result_da = {"success": False, "deviation_url": "", "error": f"Unexpected: {e}"}

                        if result_da["success"]:
                            ok_da = True
                            print(f"  DA: SUCCESS ({time.time()-t0_da:.0f}s) — {result_da.get('deviation_url', '')}")
                            write_run_log("DA", "SUCCESS", pid=get_chromium_pid())
                        else:
                            err = result_da.get("error", "unknown")
                            print(f"  DA: FAILED ({time.time()-t0_da:.0f}s) — {err}")
                            write_run_log("DA", "FAILED", pid=get_chromium_pid())
                            errors.append(f"DA: {err}")
                            # Screenshot on failure
                            shot_path = error_shot_path(row['upload_id'], "da")
                            try:
                                page.screenshot(path=str(shot_path))
                                print(f"  Error screenshot: {shot_path}")
                            except Exception:
                                pass

                        # Update CSV with DA result
                        da_url = result_da.get("deviation_url", "")
                        if da_url and da_url not in ("NO_SUBMIT",):
                            save_row_update(args.csv, row["upload_id"], {"da_deviation_url": da_url})

                # Image stays in image_cache/ for re-upload resilience — not auto-deleted.

                # ── Retry pass (1 retry for any failed platform) ──────────
                to_retry = set()
                if "500PX" in platforms and not ok_500px and not row.get("url_500px", "").strip():          to_retry.add("500PX")
                if "35P"   in platforms and not ok_35p   and not row.get("url_35p", "").strip():            to_retry.add("35P")
                if "VK"    in platforms and not ok_vk    and not row.get("url_vk", "").strip():             to_retry.add("VK")
                if "X"     in platforms and not ok_x     and not row.get("url_x", "").strip():              to_retry.add("X")
                if "BSKY"  in platforms and not ok_bsky  and not row.get("url_bsky", "").strip():           to_retry.add("BSKY")
                if "IG"    in platforms and not ok_ig    and not row.get("url_ig", "").strip():             to_retry.add("IG")
                if "FB"    in platforms and not ok_fb    and not row.get("url_fb", "").strip():             to_retry.add("FB")
                if "DA"    in platforms and not ok_da    and not row.get("da_deviation_url", "").strip():   to_retry.add("DA")

                if to_retry:
                    retry_order = [p for p in ["500PX", "35P", "VK", "X", "BSKY", "IG", "FB", "DA"] if p in to_retry]
                    print(f"\n  ── Retry pass ({', '.join(retry_order)}) — waiting 10s ──")
                    time.sleep(10)
                    # Reset page state — the failed attempt may have left a
                    # stuck modal or half-filled form behind.
                    try:
                        page.goto("about:blank", timeout=10000)
                        page.wait_for_timeout(500)
                    except Exception:
                        pass

                    if "500PX" in to_retry:
                        errors = [e for e in errors if not e.startswith("500px:")]
                        print(f"\n  ── 500px Retry ──")
                        t0_500px = time.time()
                        tags_500px = tags[:TAG_LIMIT_500PX]
                        try:
                            result_500px = upload_to_500px(page, row, desc_full, tags_500px, image_path, args.no_submit)
                        except PlaywrightTimeout as e:
                            result_500px = {"success": False, "url_500px": "", "error": f"Timeout: {e}"}
                        except Exception as e:
                            result_500px = {"success": False, "url_500px": "", "error": f"Unexpected: {e}"}
                        if result_500px["success"]:
                            ok_500px = True
                            print(f"  500px: SUCCESS (retry, {time.time()-t0_500px:.0f}s) — {result_500px.get('url_500px', '')}")
                            write_run_log("500PX", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_500px.get("url_500px", "")
                            if _u and _u not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"url_500px": _u})
                        else:
                            err = result_500px.get("error", "unknown")
                            print(f"  500px: FAILED (retry, {time.time()-t0_500px:.0f}s) — {err}")
                            write_run_log("500PX", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"500px: {err}")

                    if "35P" in to_retry:
                        errors = [e for e in errors if not e.startswith("35photo:")]
                        print(f"\n  ── 35photo Retry ──")
                        t0_35p = time.time()
                        tags_35p = tags[:TAG_LIMIT_500PX]
                        try:
                            result_35p = upload_to_35photo(page, row, desc_full, tags_35p, image_path, args.no_submit,
                                                           handle=config.get("accounts", {}).get("35photo", "") or "rozmanerik")
                        except PlaywrightTimeout as e:
                            result_35p = {"success": False, "url_35p": "", "error": f"Timeout: {e}"}
                        except Exception as e:
                            result_35p = {"success": False, "url_35p": "", "error": f"Unexpected: {e}"}
                        if result_35p["success"]:
                            ok_35p = True
                            print(f"  35photo: SUCCESS (retry, {time.time()-t0_35p:.0f}s) — {result_35p.get('url_35p', '')}")
                            write_run_log("35PHOTO", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_35p.get("url_35p", "")
                            if _u and _u not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"url_35p": _u})
                        else:
                            err = result_35p.get("error", "unknown")
                            print(f"  35photo: FAILED (retry, {time.time()-t0_35p:.0f}s) — {err}")
                            write_run_log("35PHOTO", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"35photo: {err}")

                    if "VK" in to_retry:
                        errors = [e for e in errors if not e.startswith("VK:")]
                        print(f"\n  ── VK Retry ──")
                        t0_vk = time.time()
                        vk_tag_people = row.get("vk_tag_people", "").strip()
                        vk_groups = row.get("vk_groups", "").strip()
                        vk_group_caption = row.get("vk_group_caption", "").strip()
                        _vk_film_parts = []
                        if row.get("film_used", "").strip().upper() == "TRUE":
                            if row.get("film_camera", "").strip(): _vk_film_parts.append(f"Camera: {row['film_camera'].strip()}")
                            if row.get("film_lens", "").strip():   _vk_film_parts.append(f"Lens: {row['film_lens'].strip()}")
                            if row.get("film_stock", "").strip():  _vk_film_parts.append(f"Film: {row['film_stock'].strip()}")
                            if row.get("film_developed_by", "").strip(): _vk_film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")
                        try:
                            result_vk = upload_to_vk(
                                page, desc_full, image_path,
                                vk_tag_people=vk_tag_people,
                                vk_groups=vk_groups,
                                vk_group_caption=vk_group_caption,
                                film_info="\n".join(_vk_film_parts),
                                photographer=config.get("accounts", {}).get("vk", ""),
                                model_name=row.get("model_name", "").strip(),
                                mua_name=row.get("mua_name", "").strip(),
                                studio_name=row.get("studio_name", "").strip(),
                                no_submit=args.no_submit,
                            )
                        except Exception as e:
                            result_vk = {"success": False, "url_vk": "", "error": f"Unexpected: {e}"}
                        if result_vk["success"]:
                            ok_vk = True
                            print(f"  VK: SUCCESS (retry, {time.time()-t0_vk:.0f}s) — {result_vk.get('url_vk', '')}")
                            write_run_log("VK", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_vk.get("url_vk", "")
                            vk_updates = {}
                            if _u and _u not in ("NO_SUBMIT",):
                                vk_updates["url_vk"] = _u
                            _vg = result_vk.get("vk_groups_result", "")
                            if _vg:
                                vk_updates["vk_groups_result"] = _vg
                            if vk_updates:
                                save_row_update(args.csv, row["upload_id"], vk_updates)
                        else:
                            err = result_vk.get("error", "unknown")
                            print(f"  VK: FAILED (retry, {time.time()-t0_vk:.0f}s) — {err}")
                            write_run_log("VK", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"VK: {err}")

                    if "X" in to_retry:
                        errors = [e for e in errors if not e.startswith("X:")]
                        print(f"\n  ── X.com Retry ──")
                        t0_x = time.time()
                        _film_parts = []
                        if row.get("film_used", "").strip().upper() == "TRUE":
                            if row.get("film_camera", "").strip(): _film_parts.append(f"Camera: {row['film_camera'].strip()}")
                            if row.get("film_lens", "").strip():   _film_parts.append(f"Lens: {row['film_lens'].strip()}")
                            if row.get("film_stock", "").strip():  _film_parts.append(f"Film: {row['film_stock'].strip()}")
                            if row.get("film_developed_by", "").strip(): _film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")
                        post_text = build_x_post_text(
                            get_effective_title(row), row.get("keywords", ""),
                            model_name=row.get("model_name", "").strip(),
                            x_handle=row.get("x_tag_people", "").strip(),
                            film_info="\n".join(_film_parts),
                            mua_name=row.get("mua_name", "").strip(),
                            studio_name=row.get("studio_name", "").strip(),
                        )
                        try:
                            result_x = upload_to_x(page, post_text, image_path, args.no_submit)
                        except Exception as e:
                            result_x = {"success": False, "url_x": "", "error": f"Unexpected: {e}"}
                        if result_x["success"]:
                            ok_x = True
                            print(f"  X: SUCCESS (retry, {time.time()-t0_x:.0f}s) — {result_x.get('url_x', '')}")
                            write_run_log("X", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_x.get("url_x", "")
                            if _u and _u not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"url_x": _u})
                        else:
                            err = result_x.get("error", "unknown")
                            print(f"  X: FAILED (retry, {time.time()-t0_x:.0f}s) — {err}")
                            write_run_log("X", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"X: {err}")

                    if "BSKY" in to_retry:
                        errors = [e for e in errors if not e.startswith("BSKY:")]
                        print(f"\n  ── Bluesky Retry ──")
                        t0_bsky = time.time()
                        is_nsfw = row.get("da_nsfw_flag", "").strip().upper() == "TRUE"
                        _film_parts = []
                        if row.get("film_used", "").strip().upper() == "TRUE":
                            if row.get("film_camera", "").strip(): _film_parts.append(f"Camera: {row['film_camera'].strip()}")
                            if row.get("film_lens", "").strip():   _film_parts.append(f"Lens: {row['film_lens'].strip()}")
                            if row.get("film_stock", "").strip():  _film_parts.append(f"Film: {row['film_stock'].strip()}")
                            if row.get("film_developed_by", "").strip(): _film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")
                        _bsky_handle = row.get("bsky_tag_people", "").strip()
                        post_text = build_bsky_post_text(
                            get_effective_title(row), row.get("keywords", ""),
                            model_name=row.get("model_name", "").strip(),
                            film_info="\n".join(_film_parts),
                            caption=row.get("caption", "").strip(),
                            mua_name=row.get("mua_name", "").strip(),
                            studio_name=row.get("studio_name", "").strip(),
                            bsky_handle=_bsky_handle,
                        )
                        try:
                            result_bsky = upload_to_bsky(page, post_text, image_path, is_nsfw, args.no_submit, bsky_handle=_bsky_handle, account_handle=config.get("accounts", {}).get("bluesky", ""))
                        except Exception as e:
                            result_bsky = {"success": False, "url_bsky": "", "error": f"Unexpected: {e}"}
                        if result_bsky["success"]:
                            ok_bsky = True
                            print(f"  BSKY: SUCCESS (retry, {time.time()-t0_bsky:.0f}s) — {result_bsky.get('url_bsky', '')}")
                            write_run_log("BSKY", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_bsky.get("url_bsky", "")
                            if _u and _u not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"url_bsky": _u})
                        else:
                            err = result_bsky.get("error", "unknown")
                            print(f"  BSKY: FAILED (retry, {time.time()-t0_bsky:.0f}s) — {err}")
                            write_run_log("BSKY", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"BSKY: {err}")

                    if "IG" in to_retry:
                        errors = [e for e in errors if not e.startswith("IG:")]
                        print(f"\n  ── Instagram Retry ──")
                        t0_ig = time.time()
                        result_ig = None
                        is_nsfw_ig = row.get("da_nsfw_flag", "").strip().upper() == "TRUE"
                        ig_image_path = None
                        if is_nsfw_ig:
                            safe_url = row.get("stash_url_safe", "").strip()
                            nsfw_url = row.get("stash_url_nsfw", "").strip()
                            if not safe_url:
                                result_ig = {"success": False, "url_ig": "",
                                             "error": "NSFW photo has no stash_url_safe — refusing to upload to Instagram"}
                            elif safe_url == nsfw_url:
                                result_ig = {"success": False, "url_ig": "",
                                             "error": "stash_url_safe is identical to stash_url_nsfw — refusing to upload NSFW image to Instagram"}
                            else:
                                ig_image_path = download_stash_image(page, safe_url, row["upload_id"] + "_safe")
                                print(f"    Using safe image (NSFW flag set)")
                        else:
                            ig_image_path = image_path
                            if not ig_image_path:
                                stash_url = row.get("stash_url_nsfw", "").strip() or row.get("stash_url", "").strip()
                                if stash_url:
                                    ig_image_path = download_stash_image(page, stash_url, row["upload_id"])
                                else:
                                    result_ig = {"success": False, "url_ig": "", "error": "No Sta.sh URL — cannot download image"}
                        if result_ig is None:
                            _ig_ok, _ig_err = validate_ig_image(ig_image_path)
                            if not _ig_ok:
                                result_ig = {"success": False, "url_ig": "", "error": f"Image validation failed: {_ig_err}"}
                        if result_ig is None:
                            _film_parts = []
                            if row.get("film_used", "").strip().upper() == "TRUE":
                                if row.get("film_camera", "").strip(): _film_parts.append(f"Camera: {row['film_camera'].strip()}")
                                if row.get("film_lens", "").strip():   _film_parts.append(f"Lens: {row['film_lens'].strip()}")
                                if row.get("film_stock", "").strip():  _film_parts.append(f"Film: {row['film_stock'].strip()}")
                                if row.get("film_developed_by", "").strip(): _film_parts.append(f"Developed by: {row['film_developed_by'].strip()}")
                            _ig_handles = [h.strip() for h in row.get("ig_tag_people", "").split(",") if h.strip()]
                            if not _ig_handles and row.get("model_name", "").strip():
                                _ml = next((m for m in config.get("model_lookup", [])
                                            if m.get("name", "").lower() == row["model_name"].strip().lower()), None)
                                if _ml and _ml.get("ig_handle", "").strip():
                                    _ig_handles = [_ml["ig_handle"].strip()]
                                    print(f"    IG handle from model lookup: {_ig_handles[0]}")
                            ig_caption = build_ig_caption(
                                get_effective_title(row), row.get("keywords", ""),
                                model_name=row.get("model_name", "").strip(),
                                ig_handle=_ig_handles[0] if _ig_handles else "",
                                film_info="\n".join(_film_parts),
                                caption=row.get("caption", "").strip(),
                                mua_name=row.get("mua_name", "").strip(),
                                studio_name=row.get("studio_name", "").strip(),
                            )
                            ig_config = config.get("accounts", {}).get("instagram", {})
                            try:
                                result_ig = upload_to_instagram(ig_caption, ig_image_path, ig_config, args.no_submit, collaborators=_ig_handles or None)
                            except Exception as e:
                                result_ig = {"success": False, "url_ig": "", "error": f"Unexpected: {e}"}
                        if result_ig["success"]:
                            ok_ig = True
                            print(f"  IG: SUCCESS (retry, {time.time()-t0_ig:.0f}s) — {result_ig.get('url_ig', '')}")
                            write_run_log("IG", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_ig.get("url_ig", "")
                            if _u and _u not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"url_ig": _u})
                        else:
                            err = result_ig.get("error", "unknown")
                            print(f"  IG: FAILED (retry, {time.time()-t0_ig:.0f}s) — {err}")
                            write_run_log("IG", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"IG: {err}")

                    if "FB" in to_retry:
                        errors = [e for e in errors if not e.startswith("FB:")]
                        print(f"\n  ── Facebook Retry ──")
                        t0_fb = time.time()
                        location_fb = row.get("location_500px", "").strip()
                        feeling_fb = row.get("fb_feeling", "").strip()
                        tag_people_fb = row.get("fb_tag_people", "").strip()
                        is_nsfw = row.get("da_nsfw_flag", "").strip().upper() == "TRUE"
                        if is_nsfw:
                            safe_url = row.get("stash_url_safe", "").strip()
                            nsfw_url = row.get("stash_url_nsfw", "").strip()
                            if not safe_url:
                                result_fb = {"success": False, "url_fb": "",
                                             "error": "NSFW photo has no stash_url_safe — refusing to upload to Facebook"}
                            elif safe_url == nsfw_url:
                                result_fb = {"success": False, "url_fb": "",
                                             "error": "stash_url_safe is identical to stash_url_nsfw — refusing to upload NSFW image to Facebook"}
                            else:
                                fb_image_path = download_stash_image(page, safe_url, row["upload_id"] + "_safe")
                                fb_caption = build_description_fb(row)
                                print(f"    Using safe image (NSFW flag set)")
                                try:
                                    result_fb = upload_to_fb(page, fb_caption, fb_image_path, location_fb, feeling_fb, tag_people_fb, args.no_submit)
                                except Exception as e:
                                    result_fb = {"success": False, "url_fb": "", "error": f"Unexpected: {e}"}
                        else:
                            fb_caption = build_description_fb(row)
                            try:
                                result_fb = upload_to_fb(page, fb_caption, image_path, location_fb, feeling_fb, tag_people_fb, args.no_submit)
                            except Exception as e:
                                result_fb = {"success": False, "url_fb": "", "error": f"Unexpected: {e}"}
                        if result_fb["success"]:
                            ok_fb = True
                            print(f"  FB: SUCCESS (retry, {time.time()-t0_fb:.0f}s) — {result_fb.get('url_fb', '')}")
                            write_run_log("FB", "SUCCESS (retry)", pid=get_chromium_pid())
                            _u = result_fb.get("url_fb", "")
                            if _u and _u not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"url_fb": _u})
                        else:
                            err = result_fb.get("error", "unknown")
                            print(f"  FB: FAILED (retry, {time.time()-t0_fb:.0f}s) — {err}")
                            write_run_log("FB", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"FB: {err}")

                    if "DA" in to_retry:
                        errors = [e for e in errors if not e.startswith("DA:")]
                        print(f"\n  ── DeviantArt Retry ──")
                        t0_da = time.time()
                        groups = parse_groups(row.get("da_groups", ""))
                        try:
                            result_da = upload_to_da(page, row, desc_full, tags, groups, args.no_submit)
                        except PlaywrightTimeout as e:
                            result_da = {"success": False, "deviation_url": "", "error": f"Timeout: {e}"}
                        except Exception as e:
                            result_da = {"success": False, "deviation_url": "", "error": f"Unexpected: {e}"}
                        if result_da["success"]:
                            ok_da = True
                            print(f"  DA: SUCCESS (retry, {time.time()-t0_da:.0f}s) — {result_da.get('deviation_url', '')}")
                            write_run_log("DA", "SUCCESS (retry)", pid=get_chromium_pid())
                            da_url = result_da.get("deviation_url", "")
                            if da_url and da_url not in ("NO_SUBMIT",):
                                save_row_update(args.csv, row["upload_id"], {"da_deviation_url": da_url})
                        else:
                            err = result_da.get("error", "unknown")
                            print(f"  DA: FAILED (retry, {time.time()-t0_da:.0f}s) — {err}")
                            write_run_log("DA", "FAILED (retry)", pid=get_chromium_pid())
                            errors.append(f"DA: {err}")
                            shot_path = error_shot_path(row['upload_id'], "da_retry")
                            try:
                                page.screenshot(path=str(shot_path))
                                print(f"  Error screenshot: {shot_path}")
                            except Exception:
                                pass

                # ── Update row status ─────────────────────────────
                # Check which platforms are now done (either this run or previously)
                # Re-read row to get latest URLs
                if not args.no_submit:
                    fresh_rows = load_queue(args.csv)
                    fresh_row = next((r for r in fresh_rows if r["upload_id"] == row["upload_id"]), row)

                    done_platforms = set()
                    if "500PX" in all_row_platforms and (ok_500px or fresh_row.get("url_500px", "").strip()):
                        done_platforms.add("500PX")
                    if "35P" in all_row_platforms and (ok_35p or fresh_row.get("url_35p", "").strip()):
                        done_platforms.add("35P")
                    if "YOUPIC" in all_row_platforms and (ok_youpic or fresh_row.get("url_youpic", "").strip()):
                        done_platforms.add("YOUPIC")
                    if "VK" in all_row_platforms and (ok_vk or fresh_row.get("url_vk", "").strip()):
                        done_platforms.add("VK")
                    if "X" in all_row_platforms and (ok_x or fresh_row.get("url_x", "").strip()):
                        done_platforms.add("X")
                    if "BSKY" in all_row_platforms and (ok_bsky or fresh_row.get("url_bsky", "").strip()):
                        done_platforms.add("BSKY")
                    if "IG" in all_row_platforms and (ok_ig or fresh_row.get("url_ig", "").strip()):
                        done_platforms.add("IG")
                    if "FB" in all_row_platforms and (ok_fb or fresh_row.get("url_fb", "").strip()):
                        done_platforms.add("FB")
                    if "DA" in all_row_platforms and (ok_da or fresh_row.get("da_deviation_url", "").strip()):
                        done_platforms.add("DA")

                    if done_platforms == all_row_platforms:
                        status = "Uploaded"
                    elif done_platforms:
                        status = "Partial"
                    else:
                        status = "Failed"

                    updates = {
                        "status": status,
                        "upload_timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    if errors:
                        # Strip newlines from Playwright error logs to prevent CSV corruption
                        clean_errors = "; ".join(e.replace("\n", " ").replace("\r", "") for e in errors)
                        updates["error_log"] = clean_errors[:200]
                    save_row_update(args.csv, row["upload_id"], updates)

                # Summary line
                summary_detail = []
                if "500PX" in platforms:
                    s = "done" if ok_500px or row.get("url_500px", "").strip() else "failed"
                    summary_detail.append(f"500px:{s}")
                if "35P" in platforms:
                    s = "done" if ok_35p or row.get("url_35p", "").strip() else "failed"
                    summary_detail.append(f"35photo:{s}")
                if "YOUPIC" in platforms:
                    s = ("done" if ok_youpic or row.get("url_youpic", "").strip()
                         else "deferred" if youpic_deferred else "failed")
                    summary_detail.append(f"YouPic:{s}")
                if "VK" in platforms:
                    s = "done" if ok_vk or row.get("url_vk", "").strip() else "failed"
                    summary_detail.append(f"VK:{s}")
                if "X" in platforms:
                    s = "done" if ok_x or row.get("url_x", "").strip() else "failed"
                    summary_detail.append(f"X:{s}")
                if "BSKY" in platforms:
                    s = "done" if ok_bsky or row.get("url_bsky", "").strip() else "failed"
                    summary_detail.append(f"BSKY:{s}")
                if "IG" in platforms:
                    s = "done" if ok_ig or row.get("url_ig", "").strip() else "failed"
                    summary_detail.append(f"IG:{s}")
                if "FB" in platforms:
                    s = "done" if ok_fb or row.get("url_fb", "").strip() else "failed"
                    summary_detail.append(f"FB:{s}")
                if "DA" in platforms:
                    s = "done" if ok_da or row.get("da_deviation_url", "").strip() else "failed"
                    summary_detail.append(f"DA:{s}")
                summary_detail += [f"{PLATFORM_NAMES.get(_p, _p)}:deferred (logged out)" for _p in sorted(platforms_skipped)]
                results_summary.append((row["upload_id"], ", ".join(summary_detail)))
                _ok_map = {
                    "500PX": True if ok_500px else ("skip" if row.get("url_500px","").strip() else False),
                    "35P":   True if ok_35p  else ("skip" if row.get("url_35p","").strip()   else False),
                    "YOUPIC": True if ok_youpic else ("skip" if row.get("url_youpic","").strip() else ("deferred" if youpic_deferred else False)),
                    "VK":    True if ok_vk   else ("skip" if row.get("url_vk","").strip()    else False),
                    "X":     True if ok_x    else ("skip" if row.get("url_x","").strip()     else False),
                    "BSKY":  True if ok_bsky else ("skip" if row.get("url_bsky","").strip()  else False),
                    "IG":    True if ok_ig   else ("skip" if row.get("url_ig","").strip()    else False),
                    "FB":    True if ok_fb   else ("skip" if row.get("url_fb","").strip()    else False),
                    "DA":    True if ok_da   else ("skip" if row.get("da_deviation_url","").strip() else False),
                }
                if "YOUPIC" not in platforms:
                    _ok_map.pop("YOUPIC", None)
                for _p in ignored_platforms():
                    _ok_map.pop(_p, None)
                for _p in platforms_skipped:
                    _ok_map[_p] = "deferred"
                _vk_gr = result_vk.get("vk_groups_result","") if "result_vk" in locals() and result_vk else ""
                print("  [DEBUG] Sending Telegram summary...")
                try:
                    if not _quiet_summary:
                        send_run_summary(row, platforms, _ok_map, _vk_gr, _run_log_path, _row_start)
                except Exception as _tg_err:
                    import traceback
                    print(f"  ERROR in send_run_summary: {_tg_err}")
                    traceback.print_exc()
                write_run_log("ROW_DONE", row["upload_id"] + ": " + ", ".join(summary_detail), pid=get_chromium_pid())

        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as _loop_exc:
            import traceback as _tb
            print(f"  FATAL: row crashed mid-run: {_loop_exc}")
            _tb.print_exc()
            write_run_log("CRASH", str(_loop_exc)[:120], pid=get_chromium_pid())
            try:
                _ok_map_c = {
                    "500PX": True if ok_500px else ("skip" if row.get("url_500px","").strip() else False),
                    "35P":   True if ok_35p  else ("skip" if row.get("url_35p","").strip()   else False),
                    "YOUPIC": True if ok_youpic else ("skip" if row.get("url_youpic","").strip() else ("deferred" if youpic_deferred else False)),
                    "VK":    True if ok_vk   else ("skip" if row.get("url_vk","").strip()    else False),
                    "X":     True if ok_x    else ("skip" if row.get("url_x","").strip()     else False),
                    "BSKY":  True if ok_bsky else ("skip" if row.get("url_bsky","").strip()  else False),
                    "IG":    True if ok_ig   else ("skip" if row.get("url_ig","").strip()    else False),
                    "FB":    True if ok_fb   else ("skip" if row.get("url_fb","").strip()    else False),
                    "DA":    True if ok_da   else ("skip" if row.get("da_deviation_url","").strip() else False),
                }
                if "YOUPIC" not in platforms:
                    _ok_map_c.pop("YOUPIC", None)
                for _p in ignored_platforms():
                    _ok_map_c.pop(_p, None)
                for _p in locals().get("platforms_skipped", ()):
                    _ok_map_c[_p] = "deferred"
                _vk_gr_c = result_vk.get("vk_groups_result","") if "result_vk" in locals() and result_vk else ""
                send_run_summary(row, platforms, _ok_map_c, _vk_gr_c, _run_log_path, _row_start)
            except Exception:
                pass
            try:
                _any_ok = any([ok_500px, ok_35p, ok_youpic, ok_vk, ok_x, ok_bsky, ok_ig, ok_fb, ok_da])
                save_row_update(args.csv, row["upload_id"], {
                    "status": "Partial" if _any_ok else "Failed",
                    "error_log": f"CRASH: {str(_loop_exc)[:150]}",
                })
            except Exception:
                pass
        finally:
            close_context_gracefully(context)

    # Summary
    print(f"\n{'=' * 60}")
    print("SUMMARY")
    print(f"{'=' * 60}")
    for uid, detail in results_summary:
        print(f"  {uid} — {detail}")
    print(f"\n{len(results_summary)} row(s) processed.")
    write_run_log("DONE", f"{len(results_summary)} row(s) processed")
    _run_log.close()


if __name__ == "__main__":
    main()
