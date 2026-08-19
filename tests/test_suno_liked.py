#!/usr/bin/env python3
# Copyright (c) 2026 Martial Systems LLC. All rights reserved.
"""Offline tests for suno-liked-export. No Camoufox, no network."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import suno_liked as sl  # noqa: E402


class ParseWorkspaceTests(unittest.TestCase):
    def test_plain_uuid(self):
        wid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        self.assertEqual(sl.parse_workspace_arg(wid), wid)

    def test_url_wid(self):
        self.assertEqual(
            sl.parse_workspace_arg("https://suno.com/me?wid=abc-123&foo=1"),
            "abc-123",
        )

    def test_project_path(self):
        self.assertEqual(
            sl.parse_workspace_arg("https://suno.com/project/abc-123/"),
            "abc-123",
        )

    def test_empty(self):
        with self.assertRaises(ValueError):
            sl.parse_workspace_arg("  ")

    def test_url_without_wid_raises(self):
        with self.assertRaises(ValueError):
            sl.parse_workspace_arg("https://suno.com/me")

    def test_browser_url_none(self):
        self.assertIsNone(sl.workspace_id_from_browser_url("https://suno.com/me"))
        self.assertIsNone(sl.workspace_id_from_browser_url(""))

    def test_suno_app_url(self):
        self.assertTrue(sl.url_is_suno_app("https://suno.com/me"))
        self.assertTrue(sl.url_is_suno_app("https://suno.com/create"))
        self.assertFalse(sl.url_is_suno_app("https://accounts.google.com/signin"))
        self.assertFalse(
            sl.url_is_suno_app(
                "https://auth.suno.com/v1/client/handshake?__clerk_hs_reason=x"
            )
        )
        self.assertFalse(
            sl.url_is_suno_app("https://suno.com/create?__clerk_hs_reason=client-uat")
        )


class PageIndexTests(unittest.TestCase):
    def test_keeps_zero(self):
        self.assertEqual(sl.page_index(0), 0)
        self.assertEqual(sl.page_index("0"), 0)

    def test_none_uses_default(self):
        self.assertEqual(sl.page_index(None), 1)
        self.assertEqual(sl.page_index(None, 2), 2)
        self.assertEqual(sl.page_index({}.get("next_page")), 1)
        self.assertEqual(sl.page_index({}.get("start_page")), 1)

    def test_positive(self):
        self.assertEqual(sl.page_index(3), 3)
        self.assertEqual(sl.page_index("4"), 4)

    def test_checkpoint_and_choice_resume_zero(self):
        ck = {"next_page": 0, "strategy": "feed_v2_is_liked", "tracks": [{"id": "a"}]}
        choice = {"start_page": 0, "builder": object(), "name": "feed_v2_is_liked"}
        self.assertEqual(sl.page_index(ck.get("next_page")), 0)
        self.assertEqual(sl.page_index(choice.get("start_page")), 0)


class StrategyPickTests(unittest.TestCase):
    def test_main_uses_feed(self):
        names = [n for n, _ in sl.strategies_for("main")]
        self.assertIn("feed_v2_is_liked", names)
        self.assertNotIn("project_is_liked", names)

    def test_named_workspace_uses_project(self):
        names = [n for n, _ in sl.strategies_for("abc-123")]
        self.assertIn("project_is_liked", names)
        self.assertNotIn("feed_v2_is_liked", names)


class ProbeLockTests(unittest.TestCase):
    def test_stale_pid_is_replaced(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            (state / "probe.pid").write_text("99999999", encoding="utf-8")
            got = sl.acquire_probe_lock(state)
            self.assertIsNotNone(got)
            self.assertEqual(got.read_text(encoding="utf-8").strip(), str(os.getpid()))

    def test_live_pid_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            (state / "probe.pid").write_text(str(os.getpid()), encoding="utf-8")
            self.assertIsNone(sl.acquire_probe_lock(state))


class FilenameTests(unittest.TestCase):
    CID = "7b455d43-d51e-48ac-a860-5100de4100f4"

    def test_strips_fat32_illegal(self):
        name = sl.fat32_name('A<>:"/\\|?*B', self.CID)
        self.assertNotRegex(name, r'[<>:"/\\|?*]')
        self.assertTrue(name.endswith(f"-{self.CID}.mp3"))

    def test_empty_title(self):
        name = sl.fat32_name("   ", self.CID)
        self.assertTrue(name.startswith("untitled-"))

    def test_trailing_dot_and_space(self):
        name = sl.fat32_name("Song. ", self.CID)
        self.assertFalse(name.split("-")[0].endswith("."))
        self.assertIn(self.CID, name)

    def test_long_title_fits_255(self):
        name = sl.fat32_name("x" * 400, self.CID)
        self.assertLessEqual(len(name), 255)
        self.assertTrue(name.endswith(f"-{self.CID}.mp3"))

    def test_roundtrip_id(self):
        name = sl.fat32_name("Love Again (remix)", self.CID)
        self.assertEqual(sl.clip_id_from_filename(name), self.CID)


class ExtractTests(unittest.TestCase):
    def test_nested_project_clips(self):
        data = {
            "project_clips": [
                {"clip": {"id": "a", "title": "One", "is_liked": True}},
                {"clip": {"id": "b", "title": "Two"}},
            ]
        }
        clips = sl.extract_clips(data)
        self.assertEqual([c["id"] for c in clips], ["a", "b"])
        self.assertTrue(sl.clip_is_liked(clips[0]))
        self.assertFalse(sl.clip_is_liked(clips[1]))

    def test_flat_list(self):
        clips = sl.extract_clips([{"id": "x"}, {"nope": 1}])
        self.assertEqual(len(clips), 1)

    def test_reaction_like(self):
        self.assertTrue(sl.clip_is_liked({"id": "a", "reaction": {"reaction_type": "L"}}))
        self.assertTrue(sl.clip_is_liked({"id": "a", "vote": "up"}))
        self.assertFalse(sl.clip_is_liked({"id": "a"}))


class StopAndScoreTests(unittest.TestCase):
    def test_empty_page(self):
        self.assertEqual(sl.stop_reason([], ["a"], None, 0, 1), "empty_page")

    def test_repeated_page(self):
        self.assertEqual(sl.stop_reason(["a"], ["a"], None, 0, 1), "repeated_page")

    def test_has_more_false(self):
        self.assertEqual(sl.stop_reason(["b"], ["a"], False, 1, 1), "has_more_false")

    def test_no_new_ids_after_first(self):
        self.assertEqual(sl.stop_reason(["c"], ["a"], True, 0, 1), "no_new_ids")

    def test_first_page_zero_new_still_continues(self):
        # Resume: first fetched page may already be in the set.
        self.assertIsNone(sl.stop_reason(["a"], None, True, 0, 0))

    def test_score_prefers_paginating_liked(self):
        liked = [{"id": "1", "is_liked": True}, {"id": "2", "is_liked": True}]
        page2 = [{"id": "3", "is_liked": True}]
        mixed = [{"id": "1"}, {"id": "2"}]
        stuck = sl.score_strategy(liked, liked)
        good = sl.score_strategy(liked, page2)
        bad = sl.score_strategy(mixed, page2)
        self.assertTrue(good["paginates"])
        self.assertFalse(stuck["paginates"])
        self.assertGreater(good["score"], stuck["score"])
        self.assertGreater(good["score"], bad["score"])
        self.assertGreater(good["liked_ratio"], bad["liked_ratio"])


class VerifyTests(unittest.TestCase):
    CID_A = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    CID_B = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    CID_C = "cccccccc-dddd-eeee-ffff-000000000000"

    def _manifest(self, ids):
        return {"tracks": [{"id": i, "title": i} for i in ids]}

    def test_missing_tiny_extra(self):
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td)
            good = lib / sl.fat32_name("ok", self.CID_A)
            good.write_bytes(b"x" * (sl.TINY_BYTES + 10))
            tiny = lib / sl.fat32_name("tiny", self.CID_B)
            tiny.write_bytes(b"nope")
            extra = lib / sl.fat32_name("extra", self.CID_C)
            extra.write_bytes(b"x" * (sl.TINY_BYTES + 10))
            (lib / "_manifest.json").write_text("{}", encoding="utf-8")
            report = sl.verify_library(
                self._manifest([self.CID_A, self.CID_B, "dddddddd-eeee-ffff-0000-111111111111"]),
                lib,
            )
            self.assertEqual(report["ok"], 1)
            self.assertEqual(report["missing"], ["dddddddd-eeee-ffff-0000-111111111111"])
            self.assertEqual(len(report["tiny"]), 1)
            self.assertEqual(report["tiny"][0]["id"], self.CID_B)
            self.assertEqual(report["extra"], [self.CID_C])

    def test_empty_library(self):
        with tempfile.TemporaryDirectory() as td:
            report = sl.verify_library(self._manifest([self.CID_A]), Path(td))
            self.assertEqual(report["missing"], [self.CID_A])
            self.assertEqual(report["ok"], 0)


class FallbackUrlTests(unittest.TestCase):
    def test_dedupes_default(self):
        cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        default = f"https://cdn1.suno.ai/{cid}.mp3"
        urls = sl.fallback_audio_url(cid, default)
        self.assertEqual(urls, [default])
        urls2 = sl.fallback_audio_url(cid, "https://cdn.example/x.mp3")
        self.assertEqual(urls2[0], "https://cdn.example/x.mp3")
        self.assertEqual(urls2[1], default)


class DownloadBytesTests(unittest.TestCase):
    def test_ok_and_tiny(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "a.mp3"
            self.assertEqual(
                sl.download_bytes("http://x", dest, getter=lambda u: (200, b"x" * (sl.TINY_BYTES + 1))),
                "ok",
            )
            self.assertTrue(dest.exists())
            dest2 = Path(td) / "b.mp3"
            self.assertTrue(
                sl.download_bytes("http://x", dest2, getter=lambda u: (200, b"nope")).startswith("tiny_")
            )
            self.assertFalse(dest2.exists())

    def test_http_error(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "a.mp3"
            self.assertEqual(
                sl.download_bytes("http://x", dest, getter=lambda u: (403, b"no")),
                "http_403",
            )
            self.assertFalse(dest.exists())


class CliPathTests(unittest.TestCase):
    CID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def test_download_skips_existing_and_verify_ok(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            lib = root / "Liked"
            state.mkdir()
            lib.mkdir()
            sl.atomic_write_json(
                state / "liked-manifest.json",
                {
                    "workspace_id": "ws",
                    "expected": 1,
                    "count": 1,
                    "tracks": [
                        {
                            "id": self.CID,
                            "title": "Hello",
                            "audio_url": "http://127.0.0.1:1/no.mp3",
                        }
                    ],
                },
            )
            existing = lib / sl.fat32_name("Hello", self.CID)
            existing.write_bytes(b"x" * (sl.TINY_BYTES + 5))
            self.assertEqual(
                sl.main(
                    [
                        "--state",
                        str(state),
                        "--library",
                        str(lib),
                        "download",
                        "--delay",
                        "0",
                    ]
                ),
                0,
            )
            progress = sl.load_json(state / "progress.json", {})
            self.assertIn(self.CID, progress["downloaded"])
            self.assertTrue((lib / "_manifest.json").exists())
            self.assertEqual(
                sl.main(["--state", str(state), "--library", str(lib), "verify"]),
                0,
            )

    def test_download_without_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rc = sl.main(
                ["--state", str(root / "state"), "--library", str(root / "Liked"), "download"]
            )
            self.assertEqual(rc, 2)

    def test_download_missing_parent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            sl.atomic_write_json(state / "liked-manifest.json", {"tracks": []})
            rc = sl.main(
                [
                    "--state",
                    str(state),
                    "--library",
                    str(root / "missing-parent" / "Liked"),
                    "download",
                ]
            )
            # parent missing-parent does not exist
            self.assertEqual(rc, 2)


class TrackShapeTests(unittest.TestCase):
    def test_clip_to_track_defaults(self):
        track = sl.clip_to_track({"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"})
        self.assertTrue(track["audio_url"].endswith(".mp3"))
        self.assertTrue(track["title"].startswith("untitled-"))
        self.assertFalse(track["liked"])


class ProbeWorkspaceTests(unittest.TestCase):
    def test_defaults_to_main(self):
        wid, reason = sl.resolve_probe_workspace(None, None, False)
        self.assertEqual(wid, "main")
        self.assertEqual(reason, "default")

    def test_does_not_auto_select_named(self):
        # Even if project/me listed a single workspace, default stays main.
        wid, reason = sl.resolve_probe_workspace(None, None, False)
        self.assertEqual((wid, reason), ("main", "default"))

    def test_cli_wins(self):
        wid, reason = sl.resolve_probe_workspace("abc-123", "from-url", False)
        self.assertEqual((wid, reason), ("abc-123", "cli"))

    def test_url_wid(self):
        wid, reason = sl.resolve_probe_workspace(None, "from-url", False)
        self.assertEqual((wid, reason), ("from-url", "url"))

    def test_wait_leaves_unset(self):
        wid, reason = sl.resolve_probe_workspace(None, None, True)
        self.assertIsNone(wid)
        self.assertEqual(reason, "wait")


class ProbeExitTests(unittest.TestCase):
    def test_clean_stop_in_range(self):
        for reason in sl.CLEAN_PROBE_STOPS:
            self.assertEqual(sl.probe_exit_code(reason, sl.PAGE_SIZE - 1), 0)

    def test_short_count_nonzero(self):
        self.assertNotEqual(sl.probe_exit_code("empty_page", sl.PAGE_SIZE), 0)
        self.assertNotEqual(sl.probe_exit_code("empty_page", -sl.PAGE_SIZE), 0)

    def test_unclean_stop_nonzero(self):
        self.assertNotEqual(sl.probe_exit_code("http_500", 0), 0)
        self.assertNotEqual(sl.probe_exit_code("no_token", 0), 0)
        self.assertNotEqual(sl.probe_exit_code(None, 0), 0)
        self.assertNotEqual(sl.probe_exit_code("http_404", sl.PAGE_SIZE - 1), 0)


class CompareFeedTests(unittest.TestCase):
    def test_starts_at_strategy_page_and_counts_clip_pages(self):
        fetched = []

        def fetch(n):
            fetched.append(n)
            if n == 1:
                return ([{"id": "a"}, {"id": "b"}], True, 200)
            if n == 2:
                return ([{"id": "c"}], False, 200)
            return ([], True, 200)

        out = sl.compare_feed(
            None, None, "https://example", max_pages=3, start_page=1, fetch_page=fetch
        )
        self.assertEqual(fetched, [1, 2])
        self.assertEqual(out["pages_sampled"], 2)
        self.assertEqual(out["sample_count"], 3)
        self.assertIs(out["has_more"], False)

    def test_leading_empty_page0_does_not_abort_sample(self):
        fetched = []

        def fetch(n):
            fetched.append(n)
            if n == 0:
                return ([], True, 200)
            if n == 1:
                return ([{"id": "a"}], True, 200)
            if n == 2:
                return ([{"id": "b"}], True, 200)
            if n == 3:
                return ([{"id": "c"}], False, 200)
            return ([], False, 200)

        out = sl.compare_feed(
            None, None, "https://example", max_pages=3, start_page=0, fetch_page=fetch
        )
        self.assertEqual(fetched[0], 0)
        self.assertIn(1, fetched)
        self.assertGreaterEqual(out["pages_sampled"], 2)
        self.assertEqual(out["sample_count"], 3)
        self.assertEqual(out["pages_sampled"], 3)


if __name__ == "__main__":
    unittest.main()
