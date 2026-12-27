#!/usr/bin/env python3
"""
Daily check of the posts another tool (Meta's Muse agent) publishes — READ-ONLY.

verify_upload.py skips the platforms listed in config.json "muse", because they
go out hours after our own upload: Instagram in the evening, Facebook the next
morning. This runs once a day after that, takes the photos scheduled for
yesterday and checks that the tool saved its links and that both posts exist:

- Instagram: the link is among the account's recent posts (Graph API, read).
- Facebook: the link opens and shows the photo's title, model or caption.

It never posts, retries, clicks or writes to the queue. Silent when all is
well; otherwise one Telegram message. History: logs/muse_check.log

Usage:
  muse_check.py                    photos scheduled for yesterday (Israel date)
  muse_check.py --row PH-2026-292  one photo, whatever its date
  muse_check.py --no-telegram      print only
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

import upload as u
import verify_upload as v

TZ = ZoneInfo("Asia/Jerusalem")
LOG_FILE = v.SCRIPT_DIR / "logs" / "muse_check.log"
FIELD = {"IG": "url_ig", "FB": "url_fb"}
LABEL = {"IG": "Instagram", "FB": "Facebook"}
# Not approved or dropped on purpose: nothing to expect from these.
NOT_DUE = {"", "Draft", "Pending", "Skipped"}
GONE = ("this content isn t available", "this page isn t available", "content isn t available right now",
        "the link you followed may be broken")
LOCK_WAIT = 20 * 60

OK, NO_LINK, GONE_, UNKNOWN = "live", "NO LINK", "NOT LIVE", "could not check"


def id_key(uid):
    return tuple(int(n) for n in re.findall(r"\d+", uid or ""))


def due_rows(rows, day):
    """Photos scheduled for `day` that the other tool was meant to post."""
    first = id_key(u.muse_config().get("fb_groups_from"))   # its first photo
    out = []
    for r in rows:
        d = u._parse_scheduled(r.get("scheduled_date", "").strip(), "")
        if (d and d.date() == day and r.get("status", "").strip() not in NOT_DUE
                and id_key(r["upload_id"]) >= first):
            out.append(r)
    return out


def platforms(row):
    return [p for p in FIELD if p in u.ticked_muse_platforms(row)]


# ── Instagram ─────────────────────────────────────────────────
def shortcode(url):
    m = re.search(r"instagram\.com/(?:[^/?#]+/)?(?:p|reel|tv)/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def recent_instagram(ig):
    """(shortcodes of the newest posts, error). The key goes in a header and is never printed."""
    err = ""
    for attempt in range(3):
        try:
            r = requests.get(f"https://graph.facebook.com/v21.0/{ig['user_id']}/media",
                             params={"fields": "permalink", "limit": 50},
                             headers={"Authorization": "Bearer " + ig["access_token"]}, timeout=20)
            if r.ok:
                return {shortcode(m.get("permalink")) for m in r.json().get("data", [])} - {None}, ""
            err = f"Instagram answered HTTP {r.status_code}"
        except KeyError:
            return None, "no Instagram key in config.json"
        except (requests.RequestException, ValueError) as e:
            err = f"Instagram didn't answer ({type(e).__name__})"
        if attempt < 2:
            time.sleep(5)
    return None, err


def check_instagram(url, ig):
    code = shortcode(url)
    if not code:
        return UNKNOWN, "the saved link isn't an Instagram post link"
    codes, err = recent_instagram(ig)
    if codes is None:
        return UNKNOWN, err
    if not codes:
        return UNKNOWN, "Instagram returned no posts at all"
    return (OK, url) if code in codes else (GONE_, "not among the account's 50 newest posts")


# ── Facebook ──────────────────────────────────────────────────
def judge_facebook(row, text):
    """What the opened post page says: (status, detail)."""
    body = v.norm(text)
    needles = [v.norm(row.get("title", "")), v.norm(row.get("model_name", "")),
               " ".join(v.norm(row.get("caption", "")).split()[:5])]
    if any(len(n) >= 4 and n in body for n in needles):
        return OK, row["url_fb"].strip()
    if any(g in body for g in GONE):
        return GONE_, "Facebook says the content isn't available"
    return UNKNOWN, "the page opened, but the photo's title, model and caption weren't on it"


def check_facebook(page, row):
    url = row["url_fb"].strip()
    if not re.match(r"https?://([\w-]+\.)*(facebook\.com|fb\.watch)/", url):
        return UNKNOWN, "the saved link isn't a Facebook link"
    result = UNKNOWN, ""
    for attempt in range(3):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(7000)
            if v.logged_out(page):
                return UNKNOWN, "the browser is logged out of Facebook"
            result = judge_facebook(row, page.evaluate(v.TEXT_JS))
            if result[0] == OK:
                return result
        except Exception as e:
            result = UNKNOWN, f"the page didn't load ({type(e).__name__})"
        if attempt < 2:
            time.sleep(5)
    return result


def check_facebook_rows(rows):
    """Open each saved link in the shared browser profile, one browser for all."""
    if not v.acquire_lock(LOCK_WAIT):
        return {r["upload_id"]: (UNKNOWN, "the browser was busy for 20 minutes") for r in rows}
    try:
        from playwright.sync_api import sync_playwright
        import fbgroup_poster
        with sync_playwright() as pw:
            ctx, page = fbgroup_poster.open_browser(pw)
            try:
                return {r["upload_id"]: check_facebook(page, r) for r in rows}
            finally:
                u.close_context_gracefully(ctx)
    except Exception as e:
        return {r["upload_id"]: (UNKNOWN, f"the browser didn't start ({type(e).__name__})") for r in rows}
    finally:
        v.release_lock()


# ── Report ────────────────────────────────────────────────────
def check(rows, ig):
    """{(upload_id, platform): (status, detail)}"""
    out, fb = {}, []
    for r in rows:
        for p in platforms(r):
            url = (r.get(FIELD[p]) or "").strip()
            if not url.startswith("http"):
                out[(r["upload_id"], p)] = (NO_LINK, "no link saved in the queue")
            elif p == "IG":
                out[(r["upload_id"], p)] = check_instagram(url, ig)
            else:
                fb.append(r)
    if fb:
        for uid, res in check_facebook_rows(fb).items():
            out[(uid, "FB")] = res
    return out


def message(rows, results):
    """Telegram text, or None when every post is live."""
    title = {r["upload_id"]: r.get("title", "").strip() for r in rows}
    lines = []
    for uid in title:
        bad = [(p, s, d) for (i, p), (s, d) in results.items() if i == uid and s != OK]
        if bad:
            lines.append(f"\n{uid} “{title[uid]}”")
            lines += [f"• {LABEL[p]}: {'not live' if s == GONE_ else s.lower()} — {d}" if s != NO_LINK
                      else f"• {LABEL[p]}: {d}" for p, s, d in bad]
    if not lines:
        return None
    return ("⚠️ Muse check: something to look at" + "\n".join([""] + lines)
            + "\n\nNothing was posted or changed. If you postponed it, ignore this.")


def log(line):
    LOG_FILE.parent.mkdir(exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now(TZ):%Y-%m-%d %H:%M}  {line}\n")


def main():
    ap = argparse.ArgumentParser(description="Check the posts the other tool (Muse) published")
    ap.add_argument("--row", default="")
    ap.add_argument("--no-telegram", action="store_true")
    a = ap.parse_args()
    if not u.muse_platforms():
        log("no platforms belong to another tool — nothing to check")
        return
    rows = u.load_queue(u.DEFAULT_CSV)
    day = datetime.now(TZ).date() - timedelta(days=1)
    rows = [r for r in rows if r["upload_id"] == a.row] if a.row else due_rows(rows, day)
    if a.row and not rows:
        sys.exit(f"{a.row}: no such row")
    if not rows:
        log(f"nothing for Muse was scheduled for {day}")
        return
    ig = json.loads(u.DEFAULT_CONFIG.read_text(encoding="utf-8")).get("accounts", {}).get("instagram", {})
    results = check(rows, ig)
    for (uid, p), (status, detail) in results.items():
        log(f"{uid}  {p}  {status}  {detail}")
        if a.no_telegram:
            print(f"{uid}  {LABEL[p]}: {status} — {detail}")
    msg = message(rows, results)
    if msg and a.no_telegram:
        print(msg)
    elif msg and u._send_telegram_message(msg, parse_mode=None) is None:
        log("Telegram message could not be sent")
        sys.exit("muse_check: Telegram message could not be sent")


if __name__ == "__main__":
    main()
