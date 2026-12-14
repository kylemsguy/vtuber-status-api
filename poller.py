#!/usr/bin/env python3
"""Unified multi-channel YouTube live stream status poller (stdlib only)."""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

YT_API_BASE = "https://www.googleapis.com/youtube/v3"
DISCOVERY_INTERVAL_SECONDS = 900  # 15 minutes
SOFT_CAP_UNITS = 8000
SOFT_CAP_STATUS_INTERVAL_SECONDS = 600  # 10 minutes
SCHEDULE_ROOM_HORIZON_SECONDS = 30 * 86400  # 30 days
VIDEO_BATCH_SIZE = 50
HTTP_TIMEOUT_SECONDS = 20


class QuotaExceededError(Exception):
    """Raised when YouTube Data API responds with HTTP 403 quotaExceeded."""


class YouTubeAPIError(Exception):
    """Raised on non-quota YouTube Data API or network errors."""


def get_pacific_date(now_ts: float) -> str:
    """Return YYYY-MM-DD for the current timestamp in America/Los_Angeles."""
    try:
        tz = ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        # Fallback for environments without system tzdata (e.g., bare Windows).
        tz = datetime.timezone(datetime.timedelta(hours=-8))
    return datetime.datetime.fromtimestamp(now_ts, tz=tz).strftime("%Y-%m-%d")


def parse_iso8601_to_unix(value: str | None) -> int | None:
    """Parse an ISO 8601 timestamp string into Unix epoch seconds."""
    if not value or not isinstance(value, str):
        return None
    try:
        normalized = value.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON to a temporary sibling file and atomically swap it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    with tmp_path.open("w", encoding="utf-8") as fh:
        fh.write(serialized)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def load_json_file(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def default_state(pacific_date: str) -> dict[str, Any]:
    return {
        "lastDiscoveryAt": 0,
        "lastStatusCheckAt": 0,
        "quota": {
            "date": pacific_date,
            "units": 0,
            "quotaExceeded": False,
        },
        "channels": {},
    }


def ensure_state_schema(state: dict[str, Any] | None, pacific_date: str) -> dict[str, Any]:
    if not isinstance(state, dict):
        return default_state(pacific_date)

    state.setdefault("lastDiscoveryAt", 0)
    state.setdefault("lastStatusCheckAt", 0)
    if not isinstance(state.get("channels"), dict):
        state["channels"] = {}

    quota = state.get("quota")
    if not isinstance(quota, dict) or quota.get("date") != pacific_date:
        state["quota"] = {
            "date": pacific_date,
            "units": 0,
            "quotaExceeded": False,
        }
    else:
        quota.setdefault("units", 0)
        quota.setdefault("quotaExceeded", False)

    return state


def is_quota_exceeded_body(body_text: str) -> bool:
    try:
        data = json.loads(body_text)
    except json.JSONDecodeError:
        return "quotaExceeded" in body_text
    errors = data.get("error", {}).get("errors", [])
    if isinstance(errors, list):
        for err in errors:
            if isinstance(err, dict) and err.get("reason") == "quotaExceeded":
                return True
    return False


def http_get_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "vtuber-status-poller/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            pass
        if exc.code == 403 and is_quota_exceeded_body(body):
            raise QuotaExceededError("YouTube Data API quota exceeded (HTTP 403)") from exc
        raise YouTubeAPIError(f"HTTP {exc.code} from YouTube API: {body[:300]}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise YouTubeAPIError(f"Request to YouTube API failed: {exc}") from exc


def build_api_url(endpoint: str, params: dict[str, Any]) -> str:
    query = urllib.parse.urlencode(params)
    return f"{YT_API_BASE}/{endpoint}?{query}"


def youtube_api_call(
    endpoint: str,
    params: dict[str, Any],
    api_key: str,
    state: dict[str, Any],
    fetcher: Callable[[str], dict[str, Any]] = http_get_json,
) -> dict[str, Any]:
    """Execute a YouTube API call and always charge 1 unit to the daily ledger."""
    full_params = dict(params)
    full_params["key"] = api_key
    url = build_api_url(endpoint, full_params)
    # YouTube charges quota even on failed calls; increment before/regardless of outcome.
    state["quota"]["units"] = int(state["quota"].get("units", 0)) + 1
    return fetcher(url)


def make_video_entry(video_id: str, title: str, start_time: int) -> dict[str, Any]:
    return {
        "id": video_id,
        "title": title,
        "startTime": start_time,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
    }


def classify_channel_videos(
    channel_cfg: dict[str, Any],
    tracked_ids: list[str],
    videos_by_id: dict[str, dict[str, Any]],
    now_ts: int,
) -> tuple[dict[str, Any], list[str], str | None]:
    """Classify videos for a single channel and return (payload, active_ids, schedule_room_id)."""
    schedule_pattern = channel_cfg.get("scheduleRegex")
    schedule_regex = re.compile(schedule_pattern, re.IGNORECASE) if schedule_pattern else None

    live_entry: dict[str, Any] | None = None
    upcoming_streams: list[dict[str, Any]] = []
    regex_schedule_candidates: list[dict[str, Any]] = []
    horizon_schedule_candidates: list[dict[str, Any]] = []
    active_ids: list[str] = []

    for vid in tracked_ids:
        item = videos_by_id.get(vid)
        if not item:
            # Missing/deleted video -> prune
            continue

        snippet = item.get("snippet") or {}
        live_details = item.get("liveStreamingDetails") or {}
        broadcast_content = snippet.get("liveBroadcastContent", "none")
        title = snippet.get("title", "")

        if broadcast_content == "live":
            active_ids.append(vid)
            if live_entry is None:
                started_at = (
                    live_details.get("actualStartTime")
                    or live_details.get("scheduledStartTime")
                )
                live_entry = {
                    "id": vid,
                    "title": title,
                    "startedAt": started_at,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                }
        elif broadcast_content == "upcoming":
            start_ts = parse_iso8601_to_unix(live_details.get("scheduledStartTime"))
            if start_ts is None:
                continue
            active_ids.append(vid)
            entry = make_video_entry(vid, title, start_ts)
            is_regex_match = bool(schedule_regex and schedule_regex.search(title))
            is_far_future = (start_ts - now_ts) > SCHEDULE_ROOM_HORIZON_SECONDS

            if is_regex_match:
                regex_schedule_candidates.append(entry)
            elif is_far_future:
                horizon_schedule_candidates.append(entry)
            else:
                upcoming_streams.append(entry)
        # broadcast_content == "none" or anything else -> prune

    upcoming_streams.sort(key=lambda e: e["startTime"])
    regex_schedule_candidates.sort(key=lambda e: e["startTime"])
    horizon_schedule_candidates.sort(key=lambda e: e["startTime"])

    next_stream = upcoming_streams[0] if upcoming_streams else None
    if regex_schedule_candidates:
        schedule_room = regex_schedule_candidates[0]
    elif horizon_schedule_candidates:
        schedule_room = horizon_schedule_candidates[0]
    else:
        schedule_room = None

    payload = {
        "isLive": live_entry is not None,
        "live": live_entry,
        "nextStream": next_stream,
        "scheduleRoom": schedule_room,
        "updatedAt": now_ts,
    }
    schedule_room_id = schedule_room["id"] if schedule_room else None
    return payload, active_ids, schedule_room_id


def strip_updated_at(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if payload is None:
        return None
    return {k: v for k, v in payload.items() if k != "updatedAt"}


def write_status_if_changed(out_path: Path, payload: dict[str, Any]) -> bool:
    """Write out/<slug>.json only if the semantic payload changed. Returns True if written."""
    existing = load_json_file(out_path)
    if existing is not None and strip_updated_at(existing) == strip_updated_at(payload):
        return False
    atomic_write_json(out_path, payload)
    return True


def run_poll(
    base_dir: Path,
    api_key: str,
    now_ts: int | None = None,
    fetcher: Callable[[str], dict[str, Any]] = http_get_json,
) -> int:
    """Execute one polling cycle. Returns process exit code."""
    now = int(time.time()) if now_ts is None else int(now_ts)
    pacific_date = get_pacific_date(now)

    channels_path = base_dir / "channels.json"
    state_path = base_dir / "state.json"
    out_dir = base_dir / "out"

    channels = load_json_file(channels_path)
    if channels is None:
        print(f"ERROR: Could not load channels config at {channels_path}", file=sys.stderr)
        return 1

    state = ensure_state_schema(load_json_file(state_path), pacific_date)

    # Guardrail 1: Hard pause after HTTP 403 quotaExceeded for today (America/Los_Angeles).
    if state["quota"].get("quotaExceeded"):
        return 0

    # Guardrail 2: Soft cap above 8000 units/day.
    units_used = int(state["quota"].get("units", 0))
    soft_capped = units_used > SOFT_CAP_UNITS
    last_status_at = int(state.get("lastStatusCheckAt", 0))
    if soft_capped and (now - last_status_at) < SOFT_CAP_STATUS_INTERVAL_SECONDS:
        return 0

    try:
        # Tier 1 — Discovery (every 15 min, skipped when soft-capped).
        last_discovery_at = int(state.get("lastDiscoveryAt", 0))
        needs_discovery = (not soft_capped) and (
            last_discovery_at == 0 or (now - last_discovery_at) >= DISCOVERY_INTERVAL_SECONDS
        )

        if needs_discovery:
            for slug, cfg in channels.items():
                playlist_id = cfg.get("playlistId")
                if not playlist_id:
                    continue
                resp = youtube_api_call(
                    "playlistItems",
                    {
                        "part": "contentDetails",
                        "playlistId": playlist_id,
                        "maxResults": 10,
                        "fields": "items(contentDetails/videoId)",
                    },
                    api_key,
                    state,
                    fetcher=fetcher,
                )
                ch_state = state["channels"].setdefault(
                    slug, {"trackedIds": [], "scheduleRoomId": None}
                )
                merged_ids: list[str] = []
                seen: set[str] = set()
                for existing_id in ch_state.get("trackedIds", []):
                    if existing_id and existing_id not in seen:
                        seen.add(existing_id)
                        merged_ids.append(existing_id)
                sched_id = ch_state.get("scheduleRoomId")
                if sched_id and sched_id not in seen:
                    seen.add(sched_id)
                    merged_ids.append(sched_id)
                for item in resp.get("items", []):
                    vid = (item.get("contentDetails") or {}).get("videoId")
                    if vid and vid not in seen:
                        seen.add(vid)
                        merged_ids.append(vid)
                ch_state["trackedIds"] = merged_ids

            state["lastDiscoveryAt"] = now

        # Tier 2 — Cross-channel batched videos.list status check.
        all_tracked_ids: list[str] = []
        seen_all: set[str] = set()
        for slug in channels:
            ch_state = state["channels"].setdefault(
                slug, {"trackedIds": [], "scheduleRoomId": None}
            )
            ids_for_channel = list(ch_state.get("trackedIds", []))
            sched_id = ch_state.get("scheduleRoomId")
            if sched_id and sched_id not in ids_for_channel:
                ids_for_channel.append(sched_id)
                ch_state["trackedIds"] = ids_for_channel
            for vid in ids_for_channel:
                if vid and vid not in seen_all:
                    seen_all.add(vid)
                    all_tracked_ids.append(vid)

        videos_by_id: dict[str, dict[str, Any]] = {}
        for i in range(0, len(all_tracked_ids), VIDEO_BATCH_SIZE):
            batch = all_tracked_ids[i : i + VIDEO_BATCH_SIZE]
            resp = youtube_api_call(
                "videos",
                {
                    "part": "snippet,liveStreamingDetails",
                    "id": ",".join(batch),
                    "fields": (
                        "items(id,snippet(title,liveBroadcastContent),"
                        "liveStreamingDetails(scheduledStartTime,actualStartTime))"
                    ),
                },
                api_key,
                state,
                fetcher=fetcher,
            )
            for item in resp.get("items", []):
                vid = item.get("id")
                if vid:
                    videos_by_id[vid] = item

        state["lastStatusCheckAt"] = now

        # Per-channel classification, pruning, and diff-gated atomic writes.
        for slug, cfg in channels.items():
            ch_state = state["channels"].setdefault(
                slug, {"trackedIds": [], "scheduleRoomId": None}
            )
            payload, active_ids, schedule_room_id = classify_channel_videos(
                cfg,
                ch_state.get("trackedIds", []),
                videos_by_id,
                now,
            )
            ch_state["trackedIds"] = active_ids
            ch_state["scheduleRoomId"] = schedule_room_id
            write_status_if_changed(out_dir / f"{slug}.json", payload)

        atomic_write_json(state_path, state)
        return 0

    except QuotaExceededError as exc:
        state["quota"]["quotaExceeded"] = True
        atomic_write_json(state_path, state)
        print(f"ERROR: {exc}. Pausing polling until next Pacific midnight.", file=sys.stderr)
        return 0
    except YouTubeAPIError as exc:
        atomic_write_json(state_path, state)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    api_key = os.environ.get("YT_API_KEY", "").strip()
    if not api_key:
        print("ERROR: YT_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    base_dir = Path(os.environ.get("VTUBER_API_DIR") or Path(__file__).resolve().parent)
    return run_poll(base_dir=base_dir, api_key=api_key)


if __name__ == "__main__":
    sys.exit(main())
