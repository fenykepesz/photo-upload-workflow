#!/usr/bin/env python3
"""
Find the sharp picture of a Sta.sh file that is marked mature — READ-ONLY.

DeviantArt blurs the public preview of mature files, so "Generate with AI" on
the queue page would describe a blur. This opens the Sta.sh page in the shared,
logged-in browser profile and prints the address of the picture shown there.
It never clicks, downloads or changes anything. Called by queue_server.py.

Usage:  stash_photo.py STASH_URL FILE_ID
  FILE_ID  DeviantArt's id of the file (the "dmq7jyp" in the preview address),
           so that another photo on the same page can't be taken by mistake.
Prints one JSON line: {"url": ...} or {"error": ..., "busy": true/false}
"""

import contextlib
import json
import re
import sys
import time

STASH_RE = re.compile(r"https?://(?:(?:www\.)?deviantart\.com/stash|sta\.sh)/([0-9a-z]{6,20})/?")
FILE_RE = re.compile(r"d[0-9a-z]{5,9}")
WAIT = 20      # seconds for the picture to appear

IMAGES_JS = """() => Array.from(document.images).flatMap(i =>
    [i.currentSrc, i.src, ...(i.srcset || '').split(/,?\\s+/)]).filter(Boolean)"""


def pick(urls, file_id):
    """The widest unblurred picture of this file, or None."""
    best = None
    for url in urls:
        m = re.match(r"https://images-wixmp-[0-9a-f]+\.wixmp\.com/f/[0-9a-f-]+/(d[0-9a-z]+)-[0-9a-f-]+\.\w+(/[^?]*)?(\?|$)", url)
        if not m or m.group(1) != file_id or "blur_" in url:
            continue
        w = re.search(r"/w_(\d+),", m.group(2) or "")
        size = int(w.group(1)) if w else 0
        if size >= 300 and (best is None or size > best[0]):
            best = (size, url)
    return best[1] if best else None


def find(stash_url, file_id):
    import fbgroup_poster
    import upload as u
    import verify_upload as v
    from playwright.sync_api import sync_playwright
    if not v.acquire_lock(-1):       # an upload is running: don't wait for it
        return {"error": "the browser on the VPS is busy with an upload", "busy": True}
    try:
        with sync_playwright() as pw:
            ctx, page = fbgroup_poster.open_browser(pw)
            try:
                page.goto(stash_url, wait_until="domcontentloaded", timeout=25000)
                url, deadline = None, time.time() + WAIT
                while not url and time.time() < deadline:
                    page.wait_for_timeout(700)
                    url = pick(page.evaluate(IMAGES_JS), file_id)
                if url:
                    return {"url": url}
                if v.logged_out(page):
                    return {"error": "the browser on the VPS is logged out of DeviantArt", "busy": False}
                return {"error": "no sharp picture on the Sta.sh page", "busy": False}
            finally:
                u.close_context_gracefully(ctx)
    except Exception as e:
        return {"error": f"the Sta.sh page didn't load ({type(e).__name__})", "busy": False}
    finally:
        v.release_lock()


def main():
    if len(sys.argv) != 3 or not STASH_RE.fullmatch(sys.argv[1]) or not FILE_RE.fullmatch(sys.argv[2]):
        sys.exit("usage: stash_photo.py STASH_URL FILE_ID")
    with contextlib.redirect_stdout(sys.stderr):
        res = find(sys.argv[1], sys.argv[2])
    print(json.dumps(res))


if __name__ == "__main__":
    main()
