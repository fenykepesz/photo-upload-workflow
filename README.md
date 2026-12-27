# Daily Photo Upload Workflow

Automated photo publishing to **DeviantArt**, **500px**, **35photo.pro**, **VK**, **X.com**, **Bluesky**, **Instagram**, and **Facebook** using Playwright browser automation. Photos are staged on Sta.sh, scheduled via a CSV queue, and published through `upload.py`.

---

## How It Works

`upload.py` reads the upload queue CSV, finds rows with status `Approved`, downloads the original image from Sta.sh (preserving EXIF), and publishes to each platform listed in the row's `platforms` field. Upload order: 500px → 35photo → **[browser restart]** → VK → X → Bluesky → Instagram → Facebook → **[browser restart]** → DA last (publishing DA consumes the Sta.sh staging item). Two intentional browser restarts per run: before VK (clears memory from 35photo's tag-filling loop) and before DA (gives DA the cleanest possible browser for its complex multi-step form).

```
Sta.sh (staging) -> upload.py reads queue -> Downloads image with EXIF
-> 500px -> 35photo -> [restart] -> VK -> X -> Bluesky -> Instagram -> Facebook -> [restart] -> DeviantArt (last)
-> CSV updated after each platform
-> Telegram summary sent to uploads channel (even on crash or SIGTERM)
```

---

## Folder Structure

```
photo-upload-workflow/
├── upload.py                  # Main upload automation script
├── upload_queue.csv           # The upload schedule
├── config.json                # Platform accounts and social links
├── requirements.txt           # Python dependencies (playwright)
├── queue_manager.html         # Visual queue manager (open in browser)
├── upload_queue.example.csv   # Example CSV for reference
├── config.example.json        # Example config for reference
├── temp/                      # Temporary downloaded images (auto-cleaned)
└── chrome-profile/            # Playwright browser profile (login cookies)
```

---

## Setup

### 1. Prerequisites

- Python 3.8+
- [Playwright](https://playwright.dev/python/) (`pip install playwright && playwright install chromium`)

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. config.json

Copy `config.example.json` to `config.json` and fill in your usernames:

```json
{
  "accounts": {
    "deviantart": "YOUR_DEVIANTART_USERNAME",
    "500px": "YOUR_500PX_USERNAME"
  },
  "social_links": {
    "web": "yoursite.com/",
    "instagram": "www.instagram.com/you/",
    "500px": "500px.com/you",
    "deviantart": "you.deviantart.com/"
  }
}
```

Social links are appended to photo descriptions on DA and 500px. Only non-empty entries are included.

### 3. Browser Login (first time)

```bash
python upload.py --login
```

This opens a Chromium window with a persistent profile. Log into 500px, then 35photo.pro, then VK, then X.com, then Bluesky, then Facebook, then DeviantArt when prompted. Cookies are saved to `chrome-profile/` and reused on subsequent runs.

### 4. Sta.sh

Upload each photo to [Sta.sh](https://sta.sh) (DeviantArt's staging area) before its scheduled date. Copy the Sta.sh URL into the queue CSV.

> **Important:** Do not publish a Sta.sh item manually before running the script — publishing removes the item and breaks the automation.

---

## The Upload Queue (`upload_queue.csv`)

Each row represents one scheduled upload. Open `queue_manager.html` via `queue_server.py` (`http://hermes:8484/queue_manager.html`) for a visual editor — the dashboard auto-fetches the CSV from the server on every page load so it always reflects the latest upload results. You can also edit the CSV directly.

### Column Reference

| Column | Description | Example |
|---|---|---|
| `upload_id` | Unique ID | `PH-2026-001` |
| `scheduled_date` | Date to publish (`YYYY-MM-DD`) | `2026-03-01` |
| `scheduled_time` | Time of day (rows are skipped until this time passes) | `10:00` |
| `stash_url_nsfw` | Sta.sh URL for the photo (primary image) | `https://sta.sh/0abc123` |
| `stash_url_safe` | Sta.sh URL for safe crop (used for NSFW photos on Facebook) | |
| `title` | Photo title | `The Delivery Man, Bangkok` |
| `caption` | Description/caption | `A candid moment on the streets...` |
| `keywords` | Comma-separated tags | `Bangkok,street,Fujifilm` |
| `da_nsfw_flag` | Mark as Mature/NSFW (all platforms) | `TRUE` / `FALSE` |
| `category_500px` | 500px category name (Fashion/People/Nude require model_name) | `Travel` |
| `category_35p` | 35photo style/category | `City/Architecture` |
| `platforms` | Comma-separated target platforms | `DA,500PX,35P,VK,X,BSKY,FB` |
| `status` | Current state | `Approved` / `Uploaded` / `Partial` / `Failed` |
| `upload_timestamp` | Filled automatically after upload | `2026-03-01 15:12:18` |
| `da_deviation_url` | DA result URL (filled automatically) | |
| `url_500px` | 500px result (filled automatically) | |
| `url_35p` | 35photo result (filled automatically) | |
| `url_vk` | VK wall post URL (filled automatically) | |
| `url_x` | X.com post URL (filled automatically) | |
| `url_bsky` | Bluesky post URL (filled automatically) | |
| `url_fb` | Facebook post URL (filled automatically) | |
| `notes` | Free-form notes | `Golden mount. XT-20` |
| `error_log` | Errors during upload (filled automatically) | |
| `model_name` | Model name (required for Fashion/People/Nude/Portrait categories) | `Elena` |
| `da_gallery` | DA galleries (comma-separated) | `Featured,Travel` |
| `da_groups` | DA groups (`Group:Folder` format) | `TheSpiritofArt:Featured` |
| `location_500px` | 500px / Facebook location (skipped if EXIF provides it) | `Tel Aviv, Israel` |
| `fb_tag_people` | Facebook tag people (comma-separated handles) | `sienna.modeling, john.doe` |
| `vk_tag_people` | VK @mention handles (comma-separated) — inserted between caption and signature | `id123456789, some_user` |
| `vk_groups` | VK group slugs to suggest post to (comma-separated) | `nuart.photo, another_group` |
| `vk_group_caption` | Caption for VK group suggestions (falls back to main caption if empty) | `Check out this photo!` |
| `vk_groups_result` | Per-group outcome (filled automatically) | `nuart.photo:OK, other:FAILED` |
| `film_used` | Mark as film photography | `TRUE` / `FALSE` |
| `film_camera` | Camera used (required if `film_used=TRUE`) | `Yashica MAT-124g` |
| `film_stock` | Film stock used (required if `film_used=TRUE`) | `Kodak Portra 400` |
| `film_developed_by` | Development lab or self (optional) | `Carmit Lab` |

### Status Values

| Status | Meaning |
|---|---|
| `Pending` | Scheduled, metadata not yet finalized |
| `Approved` | Ready for upload (script picks up these rows) |
| `Uploaded` | Successfully published to all target platforms |
| `Partial` | Some platforms succeeded; check `error_log` |
| `Skipped` | Manually skipped or deferred |
| `Failed` | All platforms failed; check `error_log` |

---

## Usage

### Upload all approved rows

```bash
python upload.py
```

### Upload a specific row (any status)

```bash
python upload.py --row PH-2026-001
```

### Re-upload one platform only

```bash
python upload.py --row PH-2026-001 --platform DA
```

### Preview what would happen

```bash
python upload.py --dry-run
```

### Fill forms without submitting

```bash
python upload.py --no-submit
```

### Custom CSV or config path

```bash
python upload.py --csv path/to/queue.csv --config path/to/config.json
```

### All flags

| Flag | Description |
|---|---|
| `--row ID` | Upload only this row (bypasses status filter) |
| `--platform NAME` | Restrict to one platform only — must be used with `--row` (e.g. `--platform DA`) |
| `--dry-run` | Preview without launching browser |
| `--no-submit` | Fill forms but don't click Submit/Publish |
| `--csv PATH` | Custom CSV path (default: `upload_queue.csv`) |
| `--config PATH` | Custom config path (default: `config.json`) |
| `--profile PATH` | Custom browser profile directory |
| `--login` | Open browser for first-time platform logins |

---

## Platform Details

### DeviantArt

- Published via the **Sta.sh web submission form** (not the API)
- Publishing **consumes the Sta.sh item** — always runs last
- Fills: title, description, tags, galleries, groups, mature flag, NoAI flag
- Disables "Allow free download of source file" automatically

### 500px

- Requires a **file upload** (not a URL) — the script downloads the original image from Sta.sh automatically, preserving EXIF data
- Uses 500px's 3-step upload wizard: file upload, details, publish
- Fills: title, description, category, keywords, location, NSFW flag
- **Location**: If the photo has EXIF GPS data, 500px auto-fills the location field — the script leaves it as-is. If no EXIF location, the script uses the `location_500px` value from the queue and picks the first autocomplete suggestion
- Downloaded images are stored temporarily in `temp/` and cleaned up after upload

### 35photo.pro

- Requires a **file upload** — reuses the same image downloaded from Sta.sh
- Simple HTML form (not a wizard)
- Fills: style (category), title, description, tags, adult content flag
- Style categories: Female portrait, City/Architecture, Fine Nudes, Portrait

### VK

- Posts a photo to the user's **VK wall** as a new post with a caption
- **@mentions**: Set `vk_tag_people` to a comma-separated list of VK handles. Mentions are typed inline after the caption body (before the social links signature), prefixed with "With: "
- **Group suggestions**: Set `vk_groups` to a comma-separated list of group slugs. After the wall post, the script navigates to each group and submits a "Suggest post" with the photo. Use `vk_group_caption` for a separate caption for groups (falls back to main caption if empty). Film info is appended automatically. Results are tracked per-group in `vk_groups_result`
- **Note:** The Settings dialog at the end of group posting has two "Suggest post" elements on the page — the script picks the one at the bottom of the screen (inside the dialog) using position-based selection
- No API app registration needed — uses existing browser session cookies

### X.com (Twitter)

- Posts a photo with a short text to the user's **X.com timeline**
- Text is composed from the photo **title + up to 5 hashtags** from keywords, respecting the **280-character limit**
- Title and hashtags are separated by a blank line; hyphens are stripped from tags
- Uses the browser compose flow: no API keys or developer account needed

### Bluesky

- Posts a photo with a short text to the user's **Bluesky timeline**
- Text is composed from the photo **title + up to 5 hashtags** from keywords, respecting the **300-character limit**
- Title and hashtags are separated by a blank line; hyphens are stripped from tags
- **NSFW handling:** If a content warning dialog appears automatically, Bluesky's **Nudity** label is selected
- Uses the browser compose flow: no API keys or app passwords needed

### Platforms posted by another tool

If another tool (here: Meta's Muse agent) posts Instagram and Facebook, list them in `config.json`:

```json
"muse": { "platforms": ["IG", "FB"], "fb_groups_from": "PH-2026-292" }
```

- The platforms stay ticked in the queue, but every script here ignores them: uploads, login checks, retries, verification and the Telegram summary. The row counts as `Uploaded` without them.
- The safe image of NSFW rows is still saved to `image_cache/<id>_safe.jpg`.
- `fbgroup_poster.py` leaves rows from `fb_groups_from` on to the other tool.
- `muse_check.py` (run once a day, late morning) checks yesterday's photo: that the other tool saved its Instagram and Facebook links and that both posts are live. Read-only; it sends a Telegram message only if something is missing or couldn't be checked.
- Remove the block to take the platforms back.

### Facebook

- Posts a photo with **model credit + caption + film info** to the user's **personal timeline** (no social links)
- **NSFW safety:** If `da_nsfw_flag` is `TRUE`, only the safe image (`stash_url_safe`) is used — if missing, the upload **fails** (NSFW photos are never uploaded to Facebook)
- For non-NSFW photos, uses the standard `stash_url_nsfw` image
- **Location:** Uses the `location_500px` CSV field via the "Check in" composer button
- **Tag people:** Uses the `fb_tag_people` CSV field (comma-separated Facebook handles) to tag people on the post
- **Feeling:** Supports adding a feeling/sentiment (e.g. happy, blessed, loved) via the smiley icon
- Uses the browser "Create post" flow: open composer, write caption, attach photo, post
- No API app registration needed — uses existing browser session cookies

---

## DeviantArt Customizations

### Gallery Selection

Set `da_gallery` to a comma-separated list of galleries:

```
Featured,Travel
```

### Group Submissions

Set `da_groups` to comma-separated `Group:Folder` pairs:

```
TheSpiritofArt:Featured,Street-Shooters:Candid
```

### Model Credit

If `model_name` is set (e.g. `Elena`), this is prepended to descriptions (before the caption):

> Model: Elena
> Please respect the model.

**Note:** Model name is **required** when the 500px category is Fashion, People, or Nude, or when the 35photo category is Portrait, Female portrait, or Fine Nudes.

### Social Links

Social media links from `config.json` are appended to descriptions on DA and 500px.

---

## Film Photography

If a photo was shot on film, check **Film Used** in the queue manager and fill in the Camera and Film Stock fields (required). Developed By is optional.

When `film_used=TRUE`, the following is appended after the caption in all platform descriptions:

```
Camera: Yashica MAT-124g
Film: Kodak Portra 400
Developed by: Carmit Lab
```

Film info is also included in X.com and Bluesky posts (inserted between the title and hashtags). All three fields support autocomplete from previously used values (stored in your browser).

---

## Safety Features

| Feature | What it does |
|---|---|
| **Skip already-uploaded** | Skips a platform if its result URL column is already filled |
| **EXIF preservation** | Downloads original files from Sta.sh via the Download menu (not browser image save) |
| **`--no-submit` mode** | Fills all forms without publishing — visual verification |
| **`--dry-run` mode** | Shows what would happen without launching a browser |
| **DA always last** | 500px, 35photo, VK, X, Bluesky, and Facebook run first; Sta.sh is preserved until DA is done |
| **Error screenshots** | Saves `error_*.png` on failure for debugging |
| **Failed platform indicator** | Dashboard shows which specific platforms failed (red "✗ Platform — Failed") |
| **Save-failure detection** | Dashboard add/edit/delete/reset/retry actions await the server save; a dropped connection shows a persistent banner (plus a one-time alert) instead of failing silently |
| **Live CSV sync** | Dashboard polls the server every 5s and reloads if `upload.py` wrote changes, so a long-open tab can't save stale data over a fresh upload run's results |

---

## Stability & Recovery

### Memory management (VPS)

- A **6 GB swap file** (`/swapfile`) is active and persisted in `/etc/fstab`. This prevents the Linux OOM killer from terminating Chromium during memory spikes.
- The browser **restarts twice per run**: before VK (clears memory from 35photo's tag-filling loop) and before DA (gives DA the cleanest possible browser for its complex multi-step form). Cookies and sessions persist to `chrome-profile/` so no re-login is needed.

### Graceful Chrome shutdown

All browser close calls use `close_context_gracefully()`, which sends a `Browser.close` CDP command before Playwright tears down the process. This lets Chrome write its session state cleanly, preventing the "browser didn't shut down correctly" restore dialog on the next launch.

### Crash and signal handling

The script has two layers of recovery that fire even when a run crashes or is killed:

- **Crash handler** (`except Exception`): catches any unhandled exception in the row loop, sends a Telegram summary with whatever platforms succeeded, and saves `status=Partial` (or `Failed`) to the CSV.
- **Signal handler** (SIGTERM / SIGINT): registered at startup. If the process is killed externally (e.g. by systemd or Ctrl-C), reads the CSV (already updated per-platform) to build an accurate ok_map, fires the Telegram summary, updates CSV status, then exits with `128 + signum`.

### Chrome crash recovery

If a run fails with *"Opening in existing browser session"* or *"Target page, context or browser has been closed"*:

```bash
pkill -f chrome-profile
rm -f /root/photo-upload-workflow/chrome-profile/Singleton*
```

Then retry the upload with `--row ID`.

---

## Notifications & Logging

### Telegram summary

After each photo row completes, a summary is sent to the configured Telegram channel:

```
✅ PH-2026-128 — Cobblestone and Cathedral
⏱ 8m 02s

500PX ✅  35P ✅  VK ✅  X ✅
BSKY ✅  IG ⏭  FB ⏭  DA ✅
VK groups: 14/15  (❌ some_group)
🔄 1 planned restart(s)
🔗 https://www.deviantart.com/flyy1/art/...
```

Requires `TELEGRAM_BOT_TOKEN` and `TELEGRAM_UPLOADS_CHANNEL` in `/root/.hermes/.env`. Falls back to `TELEGRAM_HOME_CHANNEL` if the uploads channel is not set.

### Per-run logs

Each run writes a timestamped log to `logs/run_YYYYMMDD_HHMMSS.log` with one line per platform and per VK group, including Chromium PID. A gap in the log or a PID change shows exactly where a crash occurred.

```
2026-07-07 10:01:00  START           PID=?   rows=PH-2026-128
2026-07-07 10:01:02  LAUNCH          PID=123 initial browser
2026-07-07 10:05:00  500PX           PID=123 SUCCESS
2026-07-07 10:08:00  35P             PID=123 SUCCESS
2026-07-07 10:08:05  RESTART         PID=456 intentional pre-VK
2026-07-07 10:09:00  VK              PID=456 SUCCESS
2026-07-07 10:09:10  VK/nuart.photo  PID=456 OK
...
```

---

## Stability & Recovery

### Memory management (VPS)

- A **6 GB swap file** (`/swapfile`) is active and persisted in `/etc/fstab`. This prevents the Linux OOM killer from terminating Chromium during memory spikes.
- The **browser restarts automatically after VK** (before X). VK's group submissions — up to 14 consecutive page loads with file uploads — are the heaviest browser operation. Restarting here releases accumulated memory. All cookies and sessions are persisted to the `chrome-profile/` directory, so no re-login is needed.

### Chrome crash recovery

If a run fails with *"Opening in existing browser session"* or *"Target page, context or browser has been closed"*:

```bash
pkill -f chrome-profile
rm -f /root/photo-upload-workflow/chrome-profile/Singleton*
```

Then retry the upload with `--row ID`.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| "No browser profile found" | Run `python upload.py --login` first |
| "No rows to upload" | Check that rows have `status=Approved` and a supported platform |
| Sta.sh "Page not found" | URL may be wrong, or the item was already published to DA |
| EXIF missing on 500px | Ensure the Sta.sh download works (check for "..." menu on the Sta.sh page) |
| Wrong account on platform | Run `--login` again to log into the correct account |
| Platform upload failed | Status will be `Partial`; check `error_log`; fix and re-run |
| VK "Not logged into VK" | Run `--login` and log into VK when prompted |
| X "Not logged into X" | Run `--login` and log into X.com when prompted |
| BSKY "Not logged into Bluesky" | Run `--login` and log into Bluesky when prompted |
| FB "Not logged into Facebook" | Run `--login` and log into Facebook when prompted |

---

## AI Metadata Generation

The queue manager dashboard includes built-in AI-powered metadata generation using the Anthropic Claude Vision API. Instead of manually writing titles, captions, and keywords, you can generate them directly from the photo.

### Setup

1. Get an API key from [console.anthropic.com](https://console.anthropic.com/)
2. In the queue manager, click the key icon in the header bar
3. Enter your API key — it's stored in your browser's `localStorage`

### How to Use

1. Create or edit an entry and enter a Sta.sh URL
2. Click **Generate with AI** in the Metadata section
3. The AI analyzes the photo thumbnail (loaded via Sta.sh oEmbed) and returns:
   - **3 title options** (Poetic/Artistic, Minimalist, Technical) — click to select
   - **3 caption options** (Poetic/Artistic, Minimalist, Technical) — click to select
   - **30 single-word keywords** — displayed as removable chips
   - **Suggested categories** for 500px and 35photo
4. Click **Apply Selected** to fill the form fields
5. Edit the results as needed before saving

If the Sta.sh thumbnail can't be loaded (e.g., NSFW/private items), a file picker appears as a fallback to select the image from your computer.

### Notes

- Three model options (selectable in Settings): Opus 4.6 (best quality), Sonnet 4.5 (balanced, default), Haiku 4.5 (fastest/cheapest)
- A system prompt establishes fine art photography context, enabling all models to process artistic nudes professionally
- The AI prompt is fully customizable in the Settings dialog (with Reset to Default)
- API calls go directly from your browser to the Anthropic API — no server needed
- Keywords are generated as single words (e.g., `portrait`, `fashion`, `monochrome`)
- Model names, locations, and tag people handles autocomplete from previously used values (stored in browser)
- If the model refuses to process an image, a clear error message suggests switching models

---

## Adding New Entries

1. Open `queue_manager.html` in your browser, or edit `upload_queue.csv` directly
2. Add a row with a unique `upload_id`, `scheduled_date`, Sta.sh URL, and metadata
3. Set `status` to `Approved` when ready
4. Run `python upload.py`
