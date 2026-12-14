"""Unit tests for server/poller.py using Python stdlib only."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import poller


class PollerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name)
        self.channels = {
            "zuri": {
                "playlistId": "UULVJIvYaB3fUHn6gXVl4hHyog",
                "scheduleRegex": "(schedule|free\\s*chat)",
            }
        }
        (self.base_dir / "channels.json").write_text(
            json.dumps(self.channels), encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_first_run_discovery_classification_and_pruning(self) -> None:
        now = 1765690000  # 2025-12-14T05:26:40Z
        calls: list[str] = []

        def fake_fetcher(url: str) -> dict:
            calls.append(url)
            parsed = urllib.parse.urlparse(url)
            if parsed.path.endswith("/playlistItems"):
                return {
                    "items": [
                        {"contentDetails": {"videoId": "VID_DONE"}},
                        {"contentDetails": {"videoId": "VID_NEXT_LATER"}},
                        {"contentDetails": {"videoId": "VID_NEXT_SOON"}},
                        {"contentDetails": {"videoId": "VID_SCHED"}},
                    ]
                }
            if parsed.path.endswith("/videos"):
                return {
                    "items": [
                        {
                            "id": "VID_DONE",
                            "snippet": {
                                "title": "Old VOD",
                                "liveBroadcastContent": "none",
                            },
                            "liveStreamingDetails": {},
                        },
                        {
                            "id": "VID_NEXT_LATER",
                            "snippet": {
                                "title": "Later Stream",
                                "liveBroadcastContent": "upcoming",
                            },
                            "liveStreamingDetails": {
                                "scheduledStartTime": "2025-12-16T00:00:00Z"
                            },
                        },
                        {
                            "id": "VID_NEXT_SOON",
                            "snippet": {
                                "title": "Soon Stream",
                                "liveBroadcastContent": "upcoming",
                            },
                            "liveStreamingDetails": {
                                "scheduledStartTime": "2025-12-15T00:00:00Z"
                            },
                        },
                        {
                            "id": "VID_SCHED",
                            "snippet": {
                                "title": "【Weekly Schedule 🐚🫧】",
                                "liveBroadcastContent": "upcoming",
                            },
                            "liveStreamingDetails": {
                                "scheduledStartTime": "2026-06-01T00:00:00Z"
                            },
                        },
                    ]
                }
            raise AssertionError(f"Unexpected URL: {url}")

        rc = poller.run_poll(self.base_dir, "TEST_KEY", now_ts=now, fetcher=fake_fetcher)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)

        out = json.loads((self.base_dir / "out" / "zuri.json").read_text(encoding="utf-8"))
        self.assertFalse(out["isLive"])
        self.assertIsNone(out["live"])
        self.assertEqual(out["nextStream"]["id"], "VID_NEXT_SOON")
        self.assertEqual(out["scheduleRoom"]["id"], "VID_SCHED")
        self.assertEqual(out["updatedAt"], now)

        state = json.loads((self.base_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["quota"]["units"], 2)
        self.assertNotIn("VID_DONE", state["channels"]["zuri"]["trackedIds"])
        self.assertEqual(state["channels"]["zuri"]["scheduleRoomId"], "VID_SCHED")

    def test_second_run_skips_discovery_and_preserves_mtime_when_unchanged(self) -> None:
        now = 1765690000

        def fake_fetcher(url: str) -> dict:
            if "/playlistItems" in url:
                return {"items": [{"contentDetails": {"videoId": "VID_LIVE"}}]}
            return {
                "items": [
                    {
                        "id": "VID_LIVE",
                        "snippet": {
                            "title": "Live Now!",
                            "liveBroadcastContent": "live",
                        },
                        "liveStreamingDetails": {
                            "actualStartTime": "2025-12-14T05:00:00Z"
                        },
                    }
                ]
            }

        self.assertEqual(poller.run_poll(self.base_dir, "K", now_ts=now, fetcher=fake_fetcher), 0)
        out_path = self.base_dir / "out" / "zuri.json"
        # Set a known older mtime so we can verify it is untouched on identical payload.
        os.utime(out_path, (now - 100, now - 100))
        mtime_before = out_path.stat().st_mtime

        second_calls: list[str] = []

        def second_fetcher(url: str) -> dict:
            second_calls.append(url)
            return fake_fetcher(url)

        # 2 minutes later (< 15 min discovery interval)
        rc = poller.run_poll(self.base_dir, "K", now_ts=now + 120, fetcher=second_fetcher)
        self.assertEqual(rc, 0)
        self.assertEqual(len(second_calls), 1)
        self.assertIn("/videos?", second_calls[0])
        self.assertEqual(out_path.stat().st_mtime, mtime_before)

        state = json.loads((self.base_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["quota"]["units"], 3)

    def test_schedule_room_prefers_regex_over_30_day_horizon(self) -> None:
        now = 1765690000
        videos = {
            "FAR_OTHER": {
                "id": "FAR_OTHER",
                "snippet": {"title": "Mystery Event", "liveBroadcastContent": "upcoming"},
                "liveStreamingDetails": {"scheduledStartTime": "2026-03-01T00:00:00Z"},
            },
            "REGEX_ROOM": {
                "id": "REGEX_ROOM",
                "snippet": {"title": "Free Chat Room", "liveBroadcastContent": "upcoming"},
                "liveStreamingDetails": {"scheduledStartTime": "2026-05-01T00:00:00Z"},
            },
        }
        payload, _, sched_id = poller.classify_channel_videos(
            self.channels["zuri"], ["FAR_OTHER", "REGEX_ROOM"], videos, now
        )
        self.assertEqual(sched_id, "REGEX_ROOM")
        self.assertEqual(payload["scheduleRoom"]["id"], "REGEX_ROOM")

        # Without regex match, >30 days horizon still detects schedule room.
        payload2, _, sched_id2 = poller.classify_channel_videos(
            self.channels["zuri"], ["FAR_OTHER"], videos, now
        )
        self.assertEqual(sched_id2, "FAR_OTHER")
        self.assertEqual(payload2["scheduleRoom"]["id"], "FAR_OTHER")

    def test_quota_exceeded_pauses_until_next_pacific_day(self) -> None:
        now = 1765690000
        out_path = self.base_dir / "out" / "zuri.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sentinel = {"isLive": False, "live": None, "nextStream": None, "scheduleRoom": None, "updatedAt": 1}
        out_path.write_text(json.dumps(sentinel), encoding="utf-8")

        def failing_fetcher(_url: str) -> dict:
            raise poller.QuotaExceededError("quotaExceeded")

        rc = poller.run_poll(self.base_dir, "K", now_ts=now, fetcher=failing_fetcher)
        self.assertEqual(rc, 0)
        # Existing output untouched
        self.assertEqual(json.loads(out_path.read_text(encoding="utf-8")), sentinel)

        # Subsequent call on same Pacific day makes 0 API calls
        called = False

        def should_not_call(_url: str) -> dict:
            nonlocal called
            called = True
            return {}

        rc2 = poller.run_poll(self.base_dir, "K", now_ts=now + 120, fetcher=should_not_call)
        self.assertEqual(rc2, 0)
        self.assertFalse(called)

        # Next Pacific day resets quota and resumes polling
        next_day_calls = 0

        def next_day_fetcher(_url: str) -> dict:
            nonlocal next_day_calls
            next_day_calls += 1
            return {"items": []}

        rc3 = poller.run_poll(self.base_dir, "K", now_ts=now + 86400, fetcher=next_day_fetcher)
        self.assertEqual(rc3, 0)
        self.assertGreaterEqual(next_day_calls, 1)

    def test_soft_cap_skips_discovery_and_throttles_status_to_10_min(self) -> None:
        now = 1765690000
        state = poller.default_state(poller.get_pacific_date(now))
        state["quota"]["units"] = 8001
        state["lastDiscoveryAt"] = 0
        state["lastStatusCheckAt"] = now - 300  # 5 min ago (< 10 min)
        state["channels"]["zuri"] = {"trackedIds": ["V1"], "scheduleRoomId": None}
        (self.base_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

        calls: list[str] = []

        def fetcher(url: str) -> dict:
            calls.append(url)
            return {"items": []}

        # 5 minutes since last check -> throttled (0 calls)
        self.assertEqual(poller.run_poll(self.base_dir, "K", now_ts=now, fetcher=fetcher), 0)
        self.assertEqual(len(calls), 0)

        # 11 minutes since last check -> runs Tier 2 only (skips Tier 1 discovery)
        self.assertEqual(poller.run_poll(self.base_dir, "K", now_ts=now + 360, fetcher=fetcher), 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("/videos?", calls[0])

    def test_multichannel_videos_batched_in_single_call(self) -> None:
        now = 1765690000
        multi_channels = {
            "zuri": {"playlistId": "UULV_ZURI", "scheduleRegex": "(schedule|free\\s*chat)"},
            "isa": {"playlistId": "UULV_ISA", "scheduleRegex": "(schedule|free\\s*chat)"},
        }
        (self.base_dir / "channels.json").write_text(json.dumps(multi_channels), encoding="utf-8")

        video_calls: list[str] = []

        def fetcher(url: str) -> dict:
            if "/playlistItems" in url:
                if "UULV_ZURI" in url:
                    return {"items": [{"contentDetails": {"videoId": "Z1"}}]}
                return {"items": [{"contentDetails": {"videoId": "I1"}}]}
            video_calls.append(url)
            return {
                "items": [
                    {
                        "id": "Z1",
                        "snippet": {"title": "Zuri Live", "liveBroadcastContent": "live"},
                        "liveStreamingDetails": {"actualStartTime": "2025-12-14T05:00:00Z"},
                    },
                    {
                        "id": "I1",
                        "snippet": {"title": "Isa Soon", "liveBroadcastContent": "upcoming"},
                        "liveStreamingDetails": {"scheduledStartTime": "2025-12-15T05:00:00Z"},
                    },
                ]
            }

        rc = poller.run_poll(self.base_dir, "K", now_ts=now, fetcher=fetcher)
        self.assertEqual(rc, 0)
        self.assertEqual(len(video_calls), 1)

        zuri_out = json.loads((self.base_dir / "out" / "zuri.json").read_text(encoding="utf-8"))
        isa_out = json.loads((self.base_dir / "out" / "isa.json").read_text(encoding="utf-8"))
        self.assertTrue(zuri_out["isLive"])
        self.assertFalse(isa_out["isLive"])
        self.assertEqual(isa_out["nextStream"]["id"], "I1")


if __name__ == "__main__":
    unittest.main()
