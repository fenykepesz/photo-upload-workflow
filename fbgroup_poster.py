#!/usr/bin/env python3
"""
FB group poster: posts ticked photos to Facebook groups, one photo per group
at most once every 48h, at a random evening time.
  film (default)      "חדר חושך", Erik's analog group. Added 2026-11-21 (Erik).
  --group portrait    "Art of Portrait Photography". Added 2026-12-13 (Erik).
Everything below describes the film group; see GROUPS for what differs:
the portrait group takes film and digital, has its own columns
(fb_group_portrait / url_fb_group_portrait), state, log and off switch
(FBG_PORTRAIT_OFF), never posts on an evening the film group uses, and
refuses NSFW / nude rows completely — its rule 1 bans nudes AND censored
versions, so the safe image is no way around it.

Deliberately separate from upload.py — the daily upload run is untouched.
Only upload.py's helpers are borrowed (browser profile, image cache /
Sta.sh download, Telegram, CSV row update).

Opt-in per row (queue_manager.html "FB film group" checkbox → fb_group=TRUE).
A row is posted when ALL of these hold:
  - fb_group TRUE and url_fb_group empty
  - status Uploaded or Partial, and its main upload happened before today
  - film_used TRUE and at least one of camera / lens / film / developer filled
  - NSFW rows only with a separate safe version (stash_url_safe set and
    different from stash_url_nsfw) — the safe image is posted, same rule as FB
Caption = the film lines only (group rule 2: camera, lens, film, developer).
Group rules (2026-11-21): max 2 posts/day; admins may hold posts for approval
→ url_fb_group = "PENDING" in that case (counts as posted).

Scheduling (Hermes, like upload_planner.py):
  - daily job "FB Film Group Planner" runs `plan`: if a row is waiting and
    the last group post is >= 48h old by the evening, it creates ONE one-off
    job at a random time in WINDOW (Israel time) and posts a Telegram note.
  - the one-off runs `run`, which re-checks everything and posts one row.
Since 2026-12-27 Muse posts to both groups; this script only finishes the
rows before config.json "muse" → "fb_groups_from".
Kill switch: create the file FBG_OFF in this folder.
History: logs/fbgroup.log   State: logs/fbgroup_state.json

Usage:
  fbgroup_poster.py plan              daily planner (Hermes cron entry point)
  fbgroup_poster.py run               post one row now if due (one-off job)
  fbgroup_poster.py status            show state + waiting rows; no browser
  fbgroup_poster.py test --row ID     fill the group composer, DON'T post, close it
  fbgroup_poster.py post --row ID     post this row now (manual; ignores the 48h gap)
  add --group portrait to any of these for the portrait group
"""

import argparse
import json
import os
import random
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(SCRIPT_DIR))
import upload as u  # noqa: E402

GROUPS = {
    "film": {
        "url": "https://www.facebook.com/groups/1590311844551126", "name": "חדר חושך",
        "label": "FB film group", "tick": "fb_group", "link": "url_fb_group",
        "files": "fbgroup", "kill": "FBG_OFF", "job_script": "fbgroup_run.sh",
        "job_name": "FB Film Group Post (one-off)", "yields_to": None, "check_pending": False},
    "portrait": {
        "url": "https://www.facebook.com/groups/artofportraitphotography", "name": "Art of Portrait Photography",
        "label": "FB portrait group", "tick": "fb_group_portrait", "link": "url_fb_group_portrait",
        "files": "fbgroup_portrait", "kill": "FBG_PORTRAIT_OFF", "job_script": "fbgroup_portrait_run.sh",
        "job_name": "FB Portrait Group Post (one-off)", "yields_to": "film", "check_pending": True},
}
G = "film"                         # set once by select_group()
CFG = GROUPS[G]
GROUP_URL, GROUP_NAME = CFG["url"], CFG["name"]
WINDOW = ((17, 0), (21, 0))        # Israel time — away from the 12–15 daily upload
MIN_GAP_H = 48                     # Erik: every 2 days at most
MAX_ATTEMPTS = 2                   # per row, then given up (one Telegram note)
TZ = ZoneInfo("Asia/Jerusalem")

LOCK_FILE = SCRIPT_DIR / ".upload.lock"
KILL_FILE = SCRIPT_DIR / CFG["kill"]
STATE_FILE = SCRIPT_DIR / "logs" / f"{CFG['files']}_state.json"
LOG_FILE = SCRIPT_DIR / "logs" / f"{CFG['files']}.log"
HERMES = "/usr/local/bin/hermes"
JOB_SCRIPT = CFG["job_script"]     # under ~/.hermes/scripts/
ONEOFF_NAME = CFG["job_name"]


def select_group(name):
    """Point the module at one group (its URL, columns, state, log, off switch, job)."""
    global G, CFG, GROUP_URL, GROUP_NAME, KILL_FILE, STATE_FILE, LOG_FILE, JOB_SCRIPT, ONEOFF_NAME
    G, CFG = name, GROUPS[name]
    GROUP_URL, GROUP_NAME = CFG["url"], CFG["name"]
    KILL_FILE = SCRIPT_DIR / CFG["kill"]
    STATE_FILE = SCRIPT_DIR / "logs" / f"{CFG['files']}_state.json"
    LOG_FILE = SCRIPT_DIR / "logs" / f"{CFG['files']}.log"
    JOB_SCRIPT, ONEOFF_NAME = CFG["job_script"], CFG["job_name"]


# ── helpers ────────────────────────────────────────────────────
def log(row_id, result, detail=""):
    LOG_FILE.parent.mkdir(exist_ok=True)
    with open(LOG_FILE, "a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} UTC  {row_id:<12} {result:<22} {detail}\n")


def notify(msg):
    """Telegram (Photo Uploads channel, like the upload summaries). Never raises."""
    try:
        u._send_telegram_message(msg, parse_mode=None)
    except Exception:
        pass


def now_utc():
    return datetime.now(timezone.utc)


def fmt_local(dt):
    return dt.astimezone(TZ).strftime("%H:%M (%a %d %b)")


def load_state():
    try:
        st = json.loads(STATE_FILE.read_text())
    except Exception:
        st = {}
    st.setdefault("last_post", None)       # ISO UTC
    st.setdefault("scheduled", None)       # {"job_id", "run_at"} (UTC ISO)
    st.setdefault("attempts", {})
    st.setdefault("gave_up", [])
    st.setdefault("warned", [])            # rows already reported as not eligible
    return st


def save_state(st):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, indent=1))


def parse_ts(value):
    """upload_timestamp is server-local (UTC on the VPS), naive."""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime((value or "").strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def is_true(v):
    return (v or "").strip().upper() == "TRUE"


def film_caption(row):
    """Film lines only — same wording as the other platforms' film info."""
    parts = []
    for label, key in (("Camera", "film_camera"), ("Lens", "film_lens"),
                       ("Film", "film_stock"), ("Developed by", "film_developed_by")):
        val = (row.get(key) or "").strip()
        if val:
            parts.append(f"{label}: {val}")
    return "\n".join(parts)


def portrait_caption(row):
    """Erik's usual style in that group: "Model: Naomi", plus the gear for film photos.
    Anonymous / unnamed models → the photo's title instead."""
    model = (row.get("model_name") or "").strip()
    first = f"Model: {model}" if model and model.lower() != "anonymous" else (row.get("title") or "").strip()
    gear = [l for l in film_caption(row).splitlines() if not l.startswith("Developed by")] \
        if is_true(row.get("film_used")) else []
    return "\n".join([first] + gear).strip()


def group_caption(row):
    return portrait_caption(row) if G == "portrait" else film_caption(row)


def row_label(row):
    t = (row.get("title") or "").strip()
    return f'{row["upload_id"]} "{t}"' if t else row["upload_id"]


def problem(row):
    """Why a ticked row can't be posted (None = OK). Safety rules live here."""
    if G == "portrait":
        return portrait_problem(row)
    if not is_true(row.get("film_used")):
        return "Film used is not ticked"
    if not film_caption(row):
        return "no film data (camera / lens / film / developer all empty)"
    if is_true(row.get("da_nsfw_flag")):
        safe = (row.get("stash_url_safe") or "").strip()
        if not safe:
            return "NSFW photo without a safe version (stash_url_safe empty)"
        if safe == (row.get("stash_url_nsfw") or "").strip():
            return "safe version is the same link as the NSFW one"
    return None


def portrait_problem(row):
    """Group rules 1 and 6: no nudes, no censored versions, no landscapes / pets."""
    if is_true(row.get("da_nsfw_flag")):
        return "it's marked NSFW, and this group allows no nudes, censored versions included"
    if (row.get("stash_url_safe") or "").strip():
        return "it has a Safe URL, so the original looks NSFW — this group allows no nudes or censored versions"
    cats = f"{row.get('category_35p') or ''} {row.get('category_500px') or ''}".strip()
    if re.search(r"nud|erotic|boudoir", cats, re.I):
        return f"its category is {cats} — this group allows no nudes"
    if re.search(r"landscape|nature|animal|wildlife|city|architect", cats, re.I):
        return f"its category is {cats} — this group is for portraits only"
    if not portrait_caption(row):
        return "no model name and no title for the caption"
    return None


def id_key(uid):
    return tuple(int(n) for n in re.findall(r"\d+", uid or ""))


def is_muses(row):
    """Since 2026-12-27 Muse posts to both groups, starting with the row in
    config.json "muse" → "fb_groups_from". Older rows are still ours."""
    first = u.muse_config().get("fb_groups_from")
    return bool(first) and id_key(row["upload_id"]) >= id_key(first)


def ticked(rows):
    return [r for r in rows if is_true(r.get(CFG["tick"])) and not (r.get(CFG["link"]) or "").strip()
            and not is_muses(r)]


def other_group_tonight():
    """True if the group we yield to posted today or has a post scheduled for today."""
    if not CFG["yields_to"]:
        return False
    try:
        st = json.loads((SCRIPT_DIR / "logs" / f"{GROUPS[CFG['yields_to']]['files']}_state.json").read_text())
    except Exception:
        return False
    today = now_utc().astimezone(TZ).date()
    for iso in (st.get("last_post"), (st.get("scheduled") or {}).get("run_at")):
        if iso and datetime.fromisoformat(iso).astimezone(TZ).date() == today:
            return True
    return False


def candidates(rows, st):
    """Ticked rows ready to post, oldest main upload first."""
    today = now_utc().astimezone(TZ).date()
    out = []
    for r in ticked(rows):
        ts = parse_ts(r.get("upload_timestamp"))
        if (r.get("status", "").strip() in ("Uploaded", "Partial") and ts
                and ts.astimezone(TZ).date() < today
                and r["upload_id"] not in st["gave_up"] and problem(r) is None):
            out.append((ts, r))
    return [r for _, r in sorted(out, key=lambda x: x[0])]


def warn_ineligible(rows, st):
    """Tell Erik once about a ticked row that the safety rules block."""
    for r in ticked(rows):
        why = problem(r)
        if why and r["upload_id"] not in st["warned"]:
            st["warned"].append(r["upload_id"])
            log(r["upload_id"], "not eligible", why)
            notify(f"⚠️ {CFG['label']}: {row_label(r)} is ticked but won't be posted — {why}. "
                   f"Fix it in the queue form and it'll be picked up.")


def next_allowed(st):
    if not st["last_post"]:
        return now_utc()
    return datetime.fromisoformat(st["last_post"]) + timedelta(hours=MIN_GAP_H)


# ── Hermes one-off scheduling ─────────────────────────────────
def _hermes(*args):
    return subprocess.run([HERMES, "cron", *args], capture_output=True, text=True, timeout=60)


def _job_pending(job_id):
    try:
        out = _hermes("list").stdout
    except Exception:
        return False
    i = out.find(job_id)
    return i >= 0 and "[active]" in out[i:i + 40]


def pending_job(st):
    cur = st.get("scheduled") or {}
    if cur.get("job_id") and datetime.fromisoformat(cur["run_at"]) > now_utc() and _job_pending(cur["job_id"]):
        return cur
    return None


def schedule_at(st, when):
    """Create ONE one-off `run` at ~when (UTC aware). Returns run time or None."""
    cur = pending_job(st)
    if cur:
        try:
            _hermes("remove", cur["job_id"])
        except Exception:
            pass
    minutes = max(2, int((when - now_utc()).total_seconds() // 60) + 1)
    try:
        res = _hermes("create", f"in {minutes}m", "--name", ONEOFF_NAME, "--script", JOB_SCRIPT,
                      "--no-agent", "--deliver", "local", "--failure-deliver", "telegram:718581332")
        m = re.search(r"\b([0-9a-f]{12})\b", res.stdout + res.stderr)
        if res.returncode != 0 or not m:
            raise RuntimeError((res.stdout + res.stderr).strip()[-200:])
        run_at = now_utc() + timedelta(minutes=minutes)
        st["scheduled"] = {"job_id": m.group(1), "run_at": run_at.isoformat(timespec="seconds")}
        log("-", "scheduled", f"run at {run_at:%Y-%m-%d %H:%M} UTC (job {m.group(1)})")
        return run_at
    except Exception as e:
        st["scheduled"] = None
        log("-", "schedule FAILED", str(e)[:200])
        return None


def window_today():
    d = now_utc().astimezone(TZ).date()
    (h1, m1), (h2, m2) = WINDOW
    start = datetime(d.year, d.month, d.day, h1, m1, tzinfo=TZ)
    end = datetime(d.year, d.month, d.day, h2, m2, tzinfo=TZ)
    return start, end


# ── browser ────────────────────────────────────────────────────
def lock_busy():
    if not LOCK_FILE.exists():
        return False
    try:
        pid = int(LOCK_FILE.read_text().strip())
        os.kill(pid, 0)
        return True
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def open_browser(pw):
    proxy = os.environ.get("SOCKS5_PROXY", "").strip()
    ctx = pw.chromium.launch_persistent_context(
        user_data_dir=str(u.BROWSER_PROFILE), headless=False, executable_path=u.find_chrome(),
        args=["--disable-blink-features=AutomationControlled", "--no-first-run", "--no-default-browser-check"],
        viewport={"width": 1280, "height": 900}, slow_mo=100, timezone_id="Asia/Jerusalem", locale="en-IL",
        **({"proxy": {"server": proxy}} if proxy else {}))
    page = ctx.new_page()
    page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    u.apply_stealth(page)
    return ctx, page


def get_image(page, row):
    """Cached file from the main upload, else download from Sta.sh. Safe version for NSFW rows."""
    if is_true(row.get("da_nsfw_flag")):
        return u.download_stash_image(page, row["stash_url_safe"].strip(), row["upload_id"] + "_safe")
    return u.download_stash_image(page, row["stash_url_nsfw"].strip(), row["upload_id"])


def shot(page, tag):
    try:
        d = SCRIPT_DIR / "logs"
        d.mkdir(exist_ok=True)
        p = d / f"fbg_{tag}_{datetime.now():%Y%m%d_%H%M%S}.png"
        page.screenshot(path=str(p))
        return p
    except Exception:
        return None


DIALOG = '[role="dialog"]:has([contenteditable="true"][role="textbox"])'

PHOTO_ATTACHED_JS = """(dlg) => {
    const rm = dlg.querySelector('[aria-label="Remove photo"], [aria-label="Remove photo or video"], [aria-label="Remove"]');
    if (rm) { const r = rm.getBoundingClientRect(); if (r.width > 0 && r.height > 0) return true; }
    for (const img of dlg.querySelectorAll('img')) {
        const r = img.getBoundingClientRect();
        if (r.width >= 80 && r.height >= 80 && (img.src.startsWith('blob:') || img.src.startsWith('data:'))) return true;
    }
    return false;
}"""

# Click a button inside the composer dialog by aria-label / text, clearing overlays first
CLICK_IN_DIALOG_JS = """(label) => {
    const cap = document.querySelector('[data-fbg-caption="true"]');
    const root = cap ? cap.closest('[role="dialog"]') : null;
    if (!root) return {found: false, reason: 'no composer dialog'};
    let c = Array.from(root.querySelectorAll('[aria-label="' + label + '"]'));
    if (!c.length) c = Array.from(root.querySelectorAll('button,[role="button"]')).filter(e => e.textContent.trim() === label);
    const t = c.find(b => { const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0 && b.getAttribute('aria-disabled') !== 'true'; });
    if (!t) return {found: false, reason: c.length ? label + ' disabled' : 'no ' + label + ' button'};
    const r = t.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    for (const el of document.elementsFromPoint(cx, cy)) { if (el === t || t.contains(el) || el.contains(t)) break; el.style.pointerEvents = 'none'; }
    return {found: true, x: cx, y: cy};
}"""


def dismiss_typeahead(page):
    """FB suggests a page when the caption ends in a page name (e.g. "Panda Labs")."""
    pos = page.evaluate("""() => {
        const cap = document.querySelector('[data-fbg-caption="true"]');
        const root = cap ? cap.closest('[role="dialog"]') : document;
        const b = Array.from(root.querySelectorAll('button,[role="button"]')).find(e => {
            const l = e.getAttribute('aria-label') || e.textContent.trim(); const r = e.getBoundingClientRect();
            return l === 'Exit typeahead' && r.width > 0 && r.height > 0; });
        if (!b) return null; const r = b.getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2};
    }""")
    if pos:
        page.mouse.click(pos["x"], pos["y"])
        page.wait_for_timeout(800)


def close_composer(page):
    """Close without posting: Close button / Escape, then confirm any Discard / Leave prompt."""
    for _ in range(3):
        if page.locator(DIALOG).count() == 0:
            return True
        try:
            btn = page.locator('[aria-label="Close composer dialog"]').last
            if btn.count():
                btn.click(timeout=3000)
            else:
                page.keyboard.press("Escape")
        except Exception:
            page.keyboard.press("Escape")
        page.wait_for_timeout(1500)
        for label in ("Discard", "Leave", "Discard post", "Leave Page"):
            b = page.locator(f'[role="dialog"] [role="button"]:has-text("{label}"), '
                             f'[role="dialog"] button:has-text("{label}")').last
            try:
                if b.count() and b.is_visible():
                    b.click(timeout=3000)
                    page.wait_for_timeout(1500)
                    break
            except Exception:
                pass
    return page.locator(DIALOG).count() == 0


PENDING_WORDS = ("pending", "admin approval", "submitted for review", "awaiting approval",
                 "waiting for approval", "will be reviewed")


def dismiss_popups(page):
    """Close whatever overlays the group page (2026-11-25: a dimmed modal with a
    "Close" button blocked the "Write something" click for 10s → failed run).
    Escape first, then any visible Close button inside a dialog that isn't our composer."""
    for _ in range(3):
        page.keyboard.press("Escape")
        page.wait_for_timeout(800)
        pos = page.evaluate("""() => {
            for (const d of document.querySelectorAll('[role="dialog"]')) {
                if (d.querySelector('[data-fbg-caption="true"]')) continue;
                const r0 = d.getBoundingClientRect();
                if (r0.width === 0 || r0.height === 0) continue;
                for (const b of d.querySelectorAll('[aria-label="Close"], [aria-label="Not now"], [role="button"], button')) {
                    const l = (b.getAttribute('aria-label') || b.textContent || '').trim();
                    if (!['Close', 'Not now', 'Not Now', 'OK', 'Got it'].includes(l)) continue;
                    const r = b.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) return {x: r.left + r.width / 2, y: r.top + r.height / 2, l};
                }
            }
            return null;
        }""")
        if not pos:
            return
        print(f"    Closing popup ({pos['l']})")
        page.mouse.click(pos["x"], pos["y"])
        page.wait_for_timeout(1200)


POST_ID_RE = re.compile(r"/groups/[^/\"\\]+/(?:posts|permalink)/(\d{6,})")


def is_pending(page, caption):
    """Our own "Pending" list in the group. True / False, None if it couldn't be read.
    Safer than looking for the word "pending" anywhere on a busy English group page."""
    try:
        page.goto(GROUP_URL + "/my_pending_content", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(6000)
        body = page.inner_text("body", timeout=5000)
    except Exception:
        return None
    if caption.splitlines()[0] in body:
        return True
    return False if "No posts to show" in body else None


def find_post_url(page, caption, net_hits=()):
    """The new post's link. 1) from Facebook's own reply to the Post click,
    2) the group feed: the newest post with our caption — its timestamp link only
    gets a real href on hover (both 2026-11-26/29 posts came back "POSTED")."""
    for txt in net_hits:
        m = POST_ID_RE.search(txt)
        if m:
            return f"{GROUP_URL}/posts/{m.group(1)}/"
    first = caption.splitlines()[0][:40]
    try:
        page.goto(GROUP_URL + "/?sorting_setting=CHRONOLOGICAL", wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(6000)
        dismiss_popups(page)
        art = page.locator('[role="article"], [aria-posinset]').filter(has_text=first).first
        if not art.count():
            return ""
        for link in art.locator('a[role="link"], a[href]').all()[:25]:
            try:
                t = (link.inner_text(timeout=1000) or "").strip()
            except Exception:
                continue
            if t and len(t) <= 12 and re.fullmatch(r"(Just now|\d+\s?(s|m|min|mins|h|hr)?)", t, re.I):
                link.hover(timeout=3000)
                page.wait_for_timeout(1200)
                m = POST_ID_RE.search(link.get_attribute("href") or "")
                if m:
                    return f"{GROUP_URL}/posts/{m.group(1)}/"
        if CFG["check_pending"]:
            return ""      # the same "Model: X" line may be on an older post — don't guess
        hrefs = art.evaluate("a => Array.from(a.querySelectorAll('a[href]')).map(l => l.href)")
        for h in hrefs:
            m = POST_ID_RE.search(h)
            if m:
                return f"{GROUP_URL}/posts/{m.group(1)}/"
    except Exception:
        pass
    return ""


def post_to_group(page, caption, image_path, no_submit=False):
    """Returns {"success", "url", "error"}; url = post link, "PENDING", "POSTED" or "NO_SUBMIT"."""
    if not image_path or not Path(image_path).exists():
        return {"success": False, "url": "", "error": "No image file available"}
    if not u.goto_with_retries(page, GROUP_URL, tries=3, timeout=45000, pause_ms=3000):
        return {"success": False, "url": "", "error": "Could not load the group page"}
    page.wait_for_timeout(4000)
    if "/login" in page.url:
        return {"success": False, "url": "", "error": "Not logged into Facebook"}

    trigger = page.locator('[role="button"]:has-text("Write something")').first
    try:
        dismiss_popups(page)
        try:
            trigger.click(timeout=10000)
        except Exception:
            dismiss_popups(page)          # a popup may appear late — clear it and try once more
            trigger.click(timeout=10000)
    except Exception as e:
        shot(page, "no_composer")
        return {"success": False, "url": "", "error": f"Could not open the group composer: {str(e)[:120]}"}
    dlg = page.locator(DIALOG).last
    try:
        dlg.wait_for(state="visible", timeout=15000)
    except Exception:
        shot(page, "no_dialog")
        return {"success": False, "url": "", "error": "Composer dialog did not open"}

    # Photo first — FB resets the text when a photo is added
    try:
        inp = dlg.locator('input[type="file"][accept*="image"]')
        inp.first.wait_for(state="attached", timeout=15000)
        inp.first.set_input_files(str(image_path))
    except Exception as e:
        close_composer(page)
        return {"success": False, "url": "", "error": f"Could not attach the photo: {str(e)[:120]}"}
    attached = False
    for _ in range(30):
        page.wait_for_timeout(1000)
        try:
            if page.locator(DIALOG).last.evaluate(PHOTO_ATTACHED_JS):
                attached = True
                break
        except Exception:
            pass
    if not attached:
        shot(page, "no_photo")
        close_composer(page)
        return {"success": False, "url": "", "error": "Photo preview never appeared (would post text-only)"}
    page.wait_for_timeout(5000)       # let the upload finish

    # Caption into the dialog's textbox
    ok = page.locator(DIALOG).last.evaluate("""(dlg) => {
        let best = null, top = Infinity;
        for (const el of dlg.querySelectorAll('[contenteditable="true"][role="textbox"]')) {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && r.top < top) { top = r.top; best = el; }
        }
        if (best) best.setAttribute('data-fbg-caption', 'true');
        return !!best;
    }""")
    if not ok:
        shot(page, "no_textbox")
        close_composer(page)
        return {"success": False, "url": "", "error": "No caption box in the composer"}
    box = page.locator('[data-fbg-caption="true"]')
    box.fill(caption + "   ", timeout=8000)      # trailing spaces: no page autocomplete
    page.wait_for_timeout(1000)
    dismiss_typeahead(page)
    written = (box.inner_text() or "").strip()
    if caption.splitlines()[0] not in written:
        shot(page, "caption_missing")
        close_composer(page)
        return {"success": False, "url": "", "error": f"Caption didn't stick (box shows {written[:60]!r})"}
    pre = shot(page, "prepost")

    if no_submit:
        closed = close_composer(page)
        return {"success": True, "url": "NO_SUBMIT",
                "error": "" if closed else "filled OK but the composer didn't close cleanly",
                "screenshot": str(pre or "")}

    info = page.evaluate(CLICK_IN_DIALOG_JS, "Post")
    if not info.get("found"):
        shot(page, "no_post_button")
        close_composer(page)
        return {"success": False, "url": "", "error": f"Post button: {info.get('reason')}"}
    # Listen to Facebook's replies while posting: the create-post reply names the new post id
    # (only collect here — reading a body inside a sync-API event callback can stall)
    net_resps = []

    def on_response(resp):
        if "graphql" in resp.url:
            net_resps.append(resp)

    page.on("response", on_response)
    page.wait_for_timeout(400)
    page.mouse.click(info["x"], info["y"])

    gone = False
    body = ""
    for _ in range(60):
        page.wait_for_timeout(1000)
        try:
            body = page.inner_text("body", timeout=3000).lower()
        except Exception:
            body = ""
        if page.locator('[data-fbg-caption="true"]').count() == 0:
            gone = True
            break
    if not gone:
        shot(page, "stuck_after_post")
        return {"success": False, "url": "", "error": "Composer still open 60s after clicking Post — check the group"}
    page.wait_for_timeout(3000)
    try:
        body += " " + page.inner_text("body", timeout=3000).lower()
    except Exception:
        pass
    shot(page, "posted")
    try:
        page.remove_listener("response", on_response)
    except Exception:
        pass
    net_hits = []
    for resp in net_resps[:80]:
        try:
            if resp.request.method == "POST":
                txt = resp.text().replace("\\/", "/")
                if POST_ID_RE.search(txt):
                    net_hits.append(txt)
        except Exception:
            pass
    pending = is_pending(page, caption) if CFG["check_pending"] else None
    if pending or (pending is None and any(w in body for w in PENDING_WORDS)):
        return {"success": True, "url": "PENDING", "error": ""}
    return {"success": True, "url": find_post_url(page, caption, net_hits) or "POSTED", "error": ""}


def do_post(row, no_submit=False):
    """Hold the upload lock, open the browser, post one row. Returns the result dict."""
    from playwright.sync_api import sync_playwright
    LOCK_FILE.write_text(str(os.getpid()))
    try:
        with sync_playwright() as pw:
            ctx, page = open_browser(pw)
            try:
                img = get_image(page, row)
                return post_to_group(page, group_caption(row), img, no_submit=no_submit)
            finally:
                u.close_context_gracefully(ctx)
    except Exception as e:
        return {"success": False, "url": "", "error": f"crash: {str(e)[:200]}"}
    finally:
        try:
            if LOCK_FILE.read_text().strip() == str(os.getpid()):
                LOCK_FILE.unlink()
        except Exception:
            pass


def record(st, row, res, manual=False):
    uid = row["upload_id"]
    if res["success"]:
        u.save_row_update(u.DEFAULT_CSV, uid, {CFG["link"]: res["url"]})
        st["last_post"] = now_utc().isoformat(timespec="seconds")
        st["attempts"].pop(uid, None)
        log(uid, "posted", res["url"])
        what = {"PENDING": "posted — waiting for admin approval",
                "POSTED": "posted (couldn't read the post link)"}.get(res["url"], "posted")
        lines = [f"✅ {CFG['label']} ({GROUP_NAME}): {row_label(row)} {what}."]
        if res["url"].startswith("http"):
            lines.append(res["url"])
        waiting = [r for r in candidates(u.load_queue(u.DEFAULT_CSV), st) if r["upload_id"] != uid]
        if waiting:
            lines.append(f"{len(waiting)} more waiting — next one in {MIN_GAP_H}h or later.")
        notify("\n".join(lines))
    else:
        n = st["attempts"].get(uid, 0) + 1
        st["attempts"][uid] = n
        log(uid, "FAILED", f"{n}/{MAX_ATTEMPTS} {res['error']}")
        msg = f"❌ {CFG['label']}: {row_label(row)} failed — {res['error']}"
        if not manual and n >= MAX_ATTEMPTS:
            st["gave_up"].append(uid)
            msg += f"\nGave up after {n} tries; untick/re-tick won't help — ask Claude to look (logs/{LOG_FILE.name})."
        elif not manual:
            msg += "\nWill try again at the next evening slot."
        notify(msg)


# ── commands ───────────────────────────────────────────────────
def cmd_plan(st):
    if KILL_FILE.exists():
        log("-", "off", f"{KILL_FILE.name} present — not planning")
        return
    rows = u.load_queue(u.DEFAULT_CSV)
    warn_ineligible(rows, st)
    todo = candidates(rows, st)
    if not todo or pending_job(st):
        return
    if other_group_tonight():
        log(todo[0]["upload_id"], "waiting", "the film group has this evening")
        return
    start, end = window_today()
    earliest = max(start, next_allowed(st), now_utc() + timedelta(minutes=5))
    if earliest >= end:
        log(todo[0]["upload_id"], "waiting", f"48h gap — next allowed {fmt_local(next_allowed(st))}")
        return
    when = earliest + timedelta(seconds=random.randint(0, int((end - earliest).total_seconds())))
    at = schedule_at(st, when)
    if at:
        notify(f"📅 {CFG['label']}: {row_label(todo[0])} will be posted to {GROUP_NAME} at {fmt_local(at)}."
               + (f" ({len(todo) - 1} more waiting.)" if len(todo) > 1 else ""))


def cmd_run(st):
    st["scheduled"] = None
    if KILL_FILE.exists():
        log("-", "off", f"{KILL_FILE.name} present — not posting")
        return
    todo = candidates(u.load_queue(u.DEFAULT_CSV), st)
    if not todo:
        return
    if next_allowed(st) > now_utc() + timedelta(minutes=10):
        log(todo[0]["upload_id"], "too soon", f"next allowed {fmt_local(next_allowed(st))}")
        return
    if other_group_tonight():
        log(todo[0]["upload_id"], "waiting", "the film group has this evening")
        return
    row = todo[0]
    if lock_busy():
        _, end = window_today()
        retry = now_utc() + timedelta(minutes=15)
        if retry < end + timedelta(minutes=30):
            log(row["upload_id"], "waiting", "browser busy (another upload) — retry in 15 min")
            schedule_at(st, retry)
        else:
            log(row["upload_id"], "waiting", "browser busy past the window — tomorrow's planner retries")
        return
    log(row["upload_id"], "starting", f"{len(todo)} waiting")
    record(st, row, do_post(row))


def cmd_status(st):
    rows = u.load_queue(u.DEFAULT_CSV)
    print(f"Group:      {GROUP_NAME}")
    print(f"Off switch: {f'ON ({KILL_FILE.name})' if KILL_FILE.exists() else 'off'}")
    print(f"Last post:  {fmt_local(datetime.fromisoformat(st['last_post'])) if st['last_post'] else 'never'}")
    print(f"Next allowed: {fmt_local(next_allowed(st))}")
    job = pending_job(st)
    print(f"Scheduled:  {fmt_local(datetime.fromisoformat(job['run_at'])) + ' job ' + job['job_id'] if job else 'none'}")
    for r in ticked(rows):
        why = problem(r)
        state = ("READY" if r in candidates(rows, st) else
                 f"BLOCKED: {why}" if why else
                 "gave up" if r["upload_id"] in st["gave_up"] else "waiting for its main upload")
        print(f"  {r['upload_id']}  {state}  | {group_caption(r).replace(chr(10), ' / ')}")
    if not ticked(rows):
        print("  (no rows ticked for the group)")
    if u.muse_config().get("fb_groups_from"):
        print(f"  Muse posts rows from {u.muse_config()['fb_groups_from']} on")


def find_row(uid):
    r = next((x for x in u.load_queue(u.DEFAULT_CSV) if x["upload_id"] == uid), None)
    if not r:
        sys.exit(f"{uid}: no such row")
    if is_muses(r):
        sys.exit(f"{uid}: refusing — Muse posts this row to the groups")
    why = problem(r)
    if why:
        sys.exit(f"{uid}: refusing — {why}")
    return r


def main():
    ap = argparse.ArgumentParser(description="Post ticked photos to a Facebook group")
    ap.add_argument("--group", choices=list(GROUPS), default="film")
    ap.add_argument("cmd", choices=["plan", "run", "status", "test", "post"])
    ap.add_argument("--row", default="")
    a = ap.parse_args()
    select_group(a.group)
    st = load_state()
    try:
        if a.cmd == "plan":
            cmd_plan(st)
        elif a.cmd == "run":
            cmd_run(st)
        elif a.cmd == "status":
            cmd_status(st)
        elif a.cmd in ("test", "post"):
            if not a.row:
                sys.exit("--row is required")
            row = find_row(a.row)
            if lock_busy():
                sys.exit("browser busy (another upload running) — try later")
            res = do_post(row, no_submit=(a.cmd == "test"))
            print(json.dumps(res, ensure_ascii=False, indent=1))
            if a.cmd == "post":
                record(st, row, res, manual=True)
    finally:
        save_state(st)


if __name__ == "__main__":
    main()
