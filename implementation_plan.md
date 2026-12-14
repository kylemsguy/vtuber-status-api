# `vtuber-status-api` (Multi-Channel VTuber Status Backend) — Implementation Plan

> **Companion Client Repository:** Static frontend implementation and GitHub Pages plan live in [`kylemsguy/imisszuri`](https://github.com/kylemsguy/imisszuri) (`imisszuri_com_implementation_plan.md`).

## 1. Overview & Goals

Build a lightweight, zero-dependency multi-channel YouTube live stream status backend starting with **Zuri Fuyuki** (`https://www.youtube.com/@ZuriFuyuki` → `api.imisszuri.com/status`), designed to scale cleanly to additional VTuber status sites (e.g., `imissisa`, `imissrina`) on a single Linux server and a single YouTube Data API v3 free-tier quota.

### Core Backend Requirements (v1)

1. **Multi-Channel Registry:** Support multiple channels via a single config file (`channels.json`), so adding new channels requires only a config edit—no new services or timers.
2. **Quota-Safe Two-Tier Polling:** Use two-tier polling and cross-channel `videos.list` batching to stay well below YouTube's 10,000 units/day free quota.
3. **Schedule Room Autodetection:** Automatically detect each channel's long-lived weekly schedule / free chat waiting room, separate it from normal upcoming streams, and expose both in the status JSON.
4. **Zero Runtime Dependencies:** Python 3 standard library only, `systemd` timer, and Nginx serving static JSON files (0 MB idle RAM).

---

## 2. Target Channels & YouTube API Identifiers

* **Initial Channel (`zuri`):**
  * **Channel URL:** `https://www.youtube.com/@ZuriFuyuki`
  * **Channel ID:** `UCJIvYaB3fUHn6gXVl4hHyog`
  * **Live Streams Playlist ID (`UC` → `UULV`):** `UULVJIvYaB3fUHn6gXVl4hHyog`
  * *Note:* Polling `UULV` instead of `UU` (all uploads) prevents Shorts and regular uploads from pushing waiting rooms off the first page.

**`/srv/vtuber-api/channels.json` Schema:**
```json
{
  "zuri": {
    "playlistId": "UULVJIvYaB3fUHn6gXVl4hHyog",
    "scheduleRegex": "(schedule|free\\s*chat)"
  }
}
```

---

## 3. Quota Budget (Two-Tier Polling)

YouTube Data API v3 provides **10,000 units/day** per Google Cloud project (resetting at `00:00 America/Los_Angeles`). Never use `search.list`.

* **Tier 1 — Discovery (every 15 min, 96×/day):** Calls `playlistItems.list` (`maxResults=10`, 1 unit per channel) to discover newly created waiting rooms and persist their IDs in `/srv/vtuber-api/state.json`.
* **Tier 2 — Status Check (every 2 min, 720×/day):** Collects all currently tracked `live`, `upcoming`, and `scheduleRoom` video IDs across **all** channels and queries them in **batched `videos.list` calls** (up to 50 IDs per 1-unit call).

| Channel Count | Discovery (15 min) | Batched Status (2 min) | Total Quota / Day | % of Free 10k Limit |
| :--- | :--- | :--- | :--- | :--- |
| **1 channel (`zuri`)** | 96 units | 720 units | **816 units** | 8.2% |
| **3 channels (`zuri`, `isa`, `rina`)** | 288 units | 720 units | **1,008 units** | 10.1% |
| **10 channels** | 960 units | 720 units | **1,680 units** | 16.8% |
| **20 channels** | 1,920 units | 720 units | **2,640 units** | 26.4% |

---

## 4. Data Contract (`GET https://api.imisszuri.com/status`)

The poller writes one JSON file per channel to `/srv/vtuber-api/out/<slug>.json`, and Nginx maps `api.imisszuri.com/status` → `/srv/vtuber-api/out/zuri.json`:

```json
{
  "isLive": false,
  "live": null,
  "nextStream": {
    "id": "VIDEO_ID",
    "title": "Stream Title",
    "startTime": 1765700000,
    "url": "https://www.youtube.com/watch?v=VIDEO_ID",
    "thumbnail": "https://i.ytimg.com/vi/VIDEO_ID/maxresdefault.jpg"
  },
  "scheduleRoom": {
    "id": "SCHEDULE_VIDEO_ID",
    "title": "【Weekly Schedule 🐚🫧】",
    "startTime": 1814400000,
    "url": "https://www.youtube.com/watch?v=SCHEDULE_VIDEO_ID",
    "thumbnail": "https://i.ytimg.com/vi/SCHEDULE_VIDEO_ID/maxresdefault.jpg"
  },
  "updatedAt": 1765690000
}
```

When live, `isLive` is `true` and `live` is populated:

```json
"live": {
  "id": "VIDEO_ID",
  "title": "Live Stream Title",
  "startedAt": "2026-12-14T02:00:00Z",
  "url": "https://www.youtube.com/watch?v=VIDEO_ID"
}
```

---

## 5. Server Milestones

### Milestone 1: Unified Multi-Channel Poller (`/srv/vtuber-api/poller.py`)

Single-file Python 3 script using **only the standard library** (`json`, `os`, `re`, `sys`, `time`, `urllib.error`, `urllib.parse`, `urllib.request`, `datetime`, `zoneinfo`, `pathlib`).

**Directory Layout on Server:**
```text
/srv/vtuber-api/
├── poller.py
├── channels.json        # channel registry (zuri, future: isa, rina, ...)
├── state.json           # internal poller state (last discovery time, tracked IDs, daily quota ledger)
└── out/
    └── zuri.json        # public status files served by Nginx
```

**Required Behavior:**

1. **Config & State Loading:** Read `YT_API_KEY` from the environment; load `channels.json` and `state.json`; key the daily quota ledger by current date in `America/Los_Angeles`.
2. **Quota Guardrails:**
   * If `state.json` records a `quotaExceeded` pause for today (Pacific time), exit `0` immediately.
   * Soft cap: if daily units used exceed `8000`, skip Tier 1 discovery and throttle Tier 2 checks to every 10 minutes.
   * Increment the ledger by `1` for **every** YouTube API HTTP request made (including errors).
   * On HTTP `403` with reason `quotaExceeded`, record the pause in `state.json`, log to `stderr`, and exit without modifying `out/<slug>.json`.
3. **Tier 1 — Discovery (every 15 min or first run):** Call `playlistItems.list` (`maxResults=10`) per channel and merge returned IDs into `state.json`, preserving any previously detected `scheduleRoomId`.
4. **Tier 2 — Batched Status Check (every run):** Deduplicate all tracked video IDs across all channels, chunk into batches of 50, and call `videos.list` (`part=snippet,liveStreamingDetails`).
5. **Per-Channel Classification & Pruning:**
   * `live`: `liveBroadcastContent == "live"` (first match).
   * `upcoming`: `liveBroadcastContent == "upcoming"` with valid `scheduledStartTime`. Classify as `scheduleRoom` if title matches `scheduleRegex` (case-insensitive) **OR** `scheduledStartTime - now > 30 days` (preferring regex matches). Otherwise sort ascending by `startTime` and pick `upcoming[0]` as `nextStream`.
   * Prune finished (`none`) or deleted videos from `state.json`.
6. **Diff-Gated Atomic Write:** Skip writing `out/<slug>.json` when the payload (excluding `updatedAt`) is unchanged to preserve `mtime`/`ETag` for HTTP `304`. When changed, write `<slug>.json.tmp` and swap with `os.replace()`.

### Milestone 2: Linux Server Automation (`systemd` & Nginx)

1. **Environment File (`/etc/vtuber-poller.env`):** Owned by `www-data:www-data`, permissions `0600`, containing `YT_API_KEY`.
2. **`systemd` Units:** `systemd/vtuber-poller.service` (`Type=oneshot`, `User=www-data`) and `systemd/vtuber-poller.timer` (`OnUnitActiveSec=2min`).
3. **Nginx Site Config (`nginx/api.imisszuri.com.conf`):** Cloudflare Origin Certificate at `/etc/ssl/cf-origin.{pem,key}`, `GET /status` → `/srv/vtuber-api/out/zuri.json` with `Access-Control-Allow-Origin: *` and `Cache-Control: no-cache`, returning `404` for all other paths.

### Verification Checklist

* [ ] `sudo systemctl start vtuber-poller.service` exits `0`, creates `/srv/vtuber-api/state.json`, and produces valid `/srv/vtuber-api/out/zuri.json`.
* [ ] Re-running within 15 minutes skips Tier 1 discovery, uses 1 quota unit for Tier 2, and preserves `out/zuri.json` `mtime` when unchanged.
* [ ] `sudo nginx -t && sudo systemctl reload nginx` succeeds with no warnings.
* [ ] `curl -i https://api.imisszuri.com/status` returns `200 OK`, `content-type: application/json`, `access-control-allow-origin: *`, and `cache-control: no-cache`.

---

## 6. Future Stretch Goals (Post-v1)

* **Migrating `imissisa` & `imissrina`:** Add their `UULV` playlist IDs to `channels.json` and add Nginx `server` blocks (or `/status/<slug>`).
* **Schedule Parsing (Low-Compute):** Parse text timestamps from the schedule room description first, or hash `scheduleRoom.thumbnail` and run OCR/vision extraction only when the thumbnail changes (~once/week).
* **"Do Your Reps" (Stateless VOD Picker):** Daily cron job appending archived `UULV` video IDs to a flat `vods/<slug>.json` file.
