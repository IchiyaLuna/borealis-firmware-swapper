"""Tests for Nyabsi/Borealis commit/compare & Aurora FPGA update tracking."""

from __future__ import annotations

import email.message
import io
import json
import struct
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.config import AURORA_API_BASE
from borealis_swapper.core.device_db import classify_hwid
from borealis_swapper.core.github_sync import (
    SyncError,
    check_upstream_updates,
    fetch_latest_aurora_release,
    format_iso_date_short,
)
from borealis_swapper.core.state_store import StateStore
from borealis_swapper.core.watchman_hid import (
    DeviceSnapshot,
    parse_console_info,
    parse_flash_info,
    parse_version_report,
)


def _commit_item(sha: str, msg: str, date_iso: str, author: str = "Nyabsi") -> dict:
    return {
        "sha": sha,
        "html_url": f"https://github.com/Nyabsi/Borealis/commit/{sha}",
        "commit": {
            "message": msg,
            "author": {"name": author, "date": date_iso},
            "committer": {"name": author, "date": date_iso},
        },
    }


def _aurora_releases(
    tag: str = "1.0.0",
    sha256: str = "aa" * 32,
    asset_name: str | None = None,
    prerelease: bool = False,
) -> list[dict]:
    fname = asset_name or f"aurora-{tag}.zip"
    return [
        {
            "tag_name": tag,
            "draft": False,
            "prerelease": prerelease,
            "published_at": "2026-12-29T07:39:44Z",
            "html_url": f"https://github.com/Nyabsi/Aurora/releases/tag/{tag}",
            "assets": [
                {
                    "name": fname,
                    "browser_download_url": f"https://github.com/Nyabsi/Aurora/releases/download/{tag}/{fname}",
                    "digest": f"sha256:{sha256}",
                }
            ],
        }
    ]


class TestUpstreamUpdateTracking(unittest.TestCase):
    def test_fast_path_detects_commits_ahead_without_extra_compare_call(self) -> None:
        c_new2 = "2" * 40
        c_new1 = "1" * 40
        c_local = "0" * 40
        calls: list[str] = []

        def fake_http_json(url: str, timeout: int = 20):
            calls.append(url)
            if "/commits?" in url:
                return [
                    _commit_item(c_new2, "feat: improve sleep timer\n\nbody details", "2026-12-26T04:00:00Z"),
                    _commit_item(c_new1, "fix: imu calibration bias", "2026-12-25T18:30:00Z"),
                    _commit_item(c_local, "chore: previous baseline", "2026-12-24T10:00:00Z"),
                ]
            if url == f"{AURORA_API_BASE}/releases":
                return _aurora_releases(tag="1.0.0", sha256="aa" * 32)
            raise AssertionError(f"Unexpected API URL: {url}")

        with patch("borealis_swapper.core.github_sync._http_json", side_effect=fake_http_json):
            st = check_upstream_updates(
                local_commit_sha=c_local,
                local_aurora_tag="1.0.0",
                local_aurora_sha256="aa" * 32,
            )

        # Must NOT have invoked /compare since local_sha was inside recent commits list!
        self.assertEqual(len(calls), 2)
        self.assertTrue(st.source_update_available)
        self.assertEqual(st.compare_status, "update_available")
        self.assertEqual(st.ahead_by, 2)
        self.assertEqual(st.remote_commit.sha, c_new2)
        self.assertEqual(st.remote_commit.message, "feat: improve sleep timer")
        self.assertEqual([c.sha for c in st.recent_commits], [c_new2, c_new1])
        self.assertIn("/compare/", st.compare_url)
        self.assertFalse(st.aurora_update_available)
        self.assertTrue(st.any_update_available)

    def test_up_to_date_source_and_aurora_update_available_on_digest_change(self) -> None:
        c_head = "a" * 40

        def fake_http_json(url: str, timeout: int = 20):
            if "/commits?" in url:
                return [_commit_item(c_head, "latest commit", "2026-12-26T00:00:00Z")]
            if url == f"{AURORA_API_BASE}/releases":
                return _aurora_releases(tag="1.0.0", sha256="bb" * 32)
            raise AssertionError(f"Unexpected API URL: {url}")

        with patch("borealis_swapper.core.github_sync._http_json", side_effect=fake_http_json):
            st = check_upstream_updates(
                local_commit_sha=c_head,
                local_aurora_tag="1.0.0",
                local_aurora_sha256="aa" * 32,
            )

        self.assertFalse(st.source_update_available)
        self.assertEqual(st.compare_status, "up_to_date")
        self.assertEqual(st.ahead_by, 0)
        self.assertTrue(st.aurora_update_available)
        self.assertTrue(st.any_update_available)

    def test_compare_api_used_when_local_commit_is_older_than_window(self) -> None:
        c_head = "f" * 40
        c_old_local = "9" * 40
        c_mid = "e" * 40
        calls: list[str] = []

        def fake_http_json(url: str, timeout: int = 20):
            calls.append(url)
            if "/commits?" in url:
                return [_commit_item(c_head, "newest head", "2026-12-26T05:00:00Z")]
            if f"/compare/{c_old_local}...{c_head}" in url:
                return {
                    "status": "ahead",
                    "ahead_by": 15,
                    "html_url": f"https://github.com/Nyabsi/Borealis/compare/{c_old_local[:7]}...{c_head[:7]}",
                    # GitHub Compare returns oldest -> newest
                    "commits": [
                        _commit_item(c_mid, "older change", "2026-12-25T01:00:00Z"),
                        _commit_item(c_head, "newest head", "2026-12-26T05:00:00Z"),
                    ],
                }
            if url == f"{AURORA_API_BASE}/releases":
                return _aurora_releases(tag="1.0.0", sha256="cc" * 32)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("borealis_swapper.core.github_sync._http_json", side_effect=fake_http_json):
            st = check_upstream_updates(
                local_commit_sha=c_old_local,
                local_aurora_tag="v0.0.1-fpga",
                local_aurora_sha256="aa" * 32,
            )

        self.assertEqual(len(calls), 3)
        self.assertTrue(st.source_update_available)
        self.assertEqual(st.ahead_by, 15)
        # Reversed to newest -> oldest for display
        self.assertEqual([c.sha for c in st.recent_commits], [c_head, c_mid])
        self.assertTrue(st.aurora_update_available)

    def test_compare_api_failure_and_aurora_failure_degrade_gracefully(self) -> None:
        c_head = "c" * 40
        c_orphan = "d" * 40

        def fake_http_json(url: str, timeout: int = 20):
            if "/commits?" in url:
                return [_commit_item(c_head, "rewritten history head", "2026-12-26T05:00:00Z")]
            if "/compare/" in url:
                raise SyncError("GitHub API 오류 (404)")
            if url.endswith("/releases"):
                raise SyncError("GitHub API 오류 (503)")
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("borealis_swapper.core.github_sync._http_json", side_effect=fake_http_json):
            st = check_upstream_updates(local_commit_sha=c_orphan)

        self.assertTrue(st.source_update_available)
        self.assertEqual(st.compare_status, "update_available")
        self.assertIsNone(st.ahead_by)
        self.assertEqual(st.remote_commit.sha, c_head)
        self.assertIsNone(st.remote_aurora)
        self.assertIn("503", st.aurora_error or "")

    def test_rate_limit_http_403_produces_clear_message(self) -> None:
        hdrs = email.message.Message()
        hdrs["X-RateLimit-Remaining"] = "0"
        hdrs["X-RateLimit-Reset"] = "1800000000"
        err = urllib.error.HTTPError(
            "https://api.github.com/repos/Nyabsi/Borealis/commits?sha=master&per_page=12",
            403,
            "rate limit exceeded",
            hdrs,
            io.BytesIO(b""),
        )
        with patch("borealis_swapper.core.github_sync.urllib.request.urlopen", side_effect=err):
            with self.assertRaises(SyncError) as ctx:
                check_upstream_updates()
            self.assertIn("한도", str(ctx.exception))

    def test_state_store_exposes_installed_commit_sha_and_commit_lookup(self) -> None:
        commit_sha = "e512bd05a46f8afe37b7b5abf053f6bde6e31f8d"
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            store.record_build(
                board_type="vive_tracker_ver3",
                commit_sha=commit_sha,
                build_epoch=1798049792,
                fw_path=Path(td) / "firmware.fw",
                bin_path=Path(td) / "firmware.bin",
                app_raw_size=123456,
                app_raw_crc32=0x12345678,
                fw_sha256="ab" * 32,
            )
            found = store.find_build_by_commit("vive_tracker_ver3", commit_sha)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found["short_sha"], "e512bd0")

            store.record_upstream_check({"remote_sha": commit_sha, "remote_short_sha": "e512bd0"})
            self.assertEqual(store.get_upstream_check()["remote_short_sha"], "e512bd0")
            store.set_dismissed_app_tag("v1.2.0")
            self.assertEqual(store.get_dismissed_app_tag(), "v1.2.0")

            buf = bytearray(64)
            buf[0] = 0x05
            struct.pack_into("<I", buf, 1, 1798049792)
            struct.pack_into("<I", buf, 41, 0x84020109)
            snap = DeviceSnapshot(
                serial="LHR-TEST",
                usb_path="mock",
                version_report=parse_version_report(bytes(buf)),
                identity=classify_hwid(0x84020109),
                console_info=parse_console_info(
                    "S/N: LHR-TEST\nHWID: 0x84020109\nApp ver: 0x1 1 / 2026 git: borealis\n"
                ),
                flash_regions=parse_flash_info(
                    "[  application ]: 0x00412000 - 0x00443fff (123456 of 204800 bytes used) CRC: 0x12345678 v1"
                ),
                aurora_design_log=2,
                beam_status=None,
                battery=None,
            )
            verdict = store.resolve_installed_status(snap)
            self.assertEqual(verdict.installed_commit_sha, commit_sha)
            self.assertEqual(verdict.installed_short_sha, "e512bd0")

    def test_fetch_latest_aurora_release_uses_aurora_repo_and_prefers_stable_aurora_zip(self) -> None:
        seen_urls: list[str] = []

        def fake_http_json(url: str, timeout: int = 20):
            seen_urls.append(url)
            return [
                {
                    "tag_name": "2.0.0-draft",
                    "draft": True,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "aurora-2.0.0-draft.zip",
                            "browser_download_url": "https://github.com/Nyabsi/Aurora/releases/download/2.0.0-draft/aurora-2.0.0-draft.zip",
                        }
                    ],
                },
                {
                    "tag_name": "1.1.0-rc1",
                    "draft": False,
                    "prerelease": True,
                    "published_at": "2026-12-30T00:00:00Z",
                    "html_url": "https://github.com/Nyabsi/Aurora/releases/tag/1.1.0-rc1",
                    "assets": [
                        {
                            "name": "aurora-1.1.0-rc1.zip",
                            "browser_download_url": "https://github.com/Nyabsi/Aurora/releases/download/1.1.0-rc1/aurora-1.1.0-rc1.zip",
                            "digest": "sha256:" + "11" * 32,
                        }
                    ],
                },
                {
                    "tag_name": "1.0.0",
                    "draft": False,
                    "prerelease": False,
                    "published_at": "2026-12-29T07:39:44Z",
                    "html_url": "https://github.com/Nyabsi/Aurora/releases/tag/1.0.0",
                    "assets": [
                        {
                            "name": "debug-symbols.zip",
                            "browser_download_url": "https://github.com/Nyabsi/Aurora/releases/download/1.0.0/debug-symbols.zip",
                        },
                        {
                            "name": "aurora-1.0.0.zip",
                            "browser_download_url": "https://github.com/Nyabsi/Aurora/releases/download/1.0.0/aurora-1.0.0.zip",
                            "digest": "sha256:" + "22" * 32,
                        },
                    ],
                },
            ]

        with patch("borealis_swapper.core.github_sync._http_json", side_effect=fake_http_json):
            rel = fetch_latest_aurora_release()

        self.assertEqual(seen_urls, [f"{AURORA_API_BASE}/releases"])
        self.assertEqual(rel.tag_name, "1.0.0")
        self.assertEqual(rel.asset_name, "aurora-1.0.0.zip")
        self.assertEqual(rel.expected_sha256, "22" * 32)
        self.assertEqual(rel.html_url, "https://github.com/Nyabsi/Aurora/releases/tag/1.0.0")

        # Falls back to non-aurora-named zip or prerelease if no stable `*aurora*.zip` exists
        with patch(
            "borealis_swapper.core.github_sync._http_json",
            return_value=_aurora_releases(
                tag="1.1.0-rc1", sha256="33" * 32, asset_name="fpga-bundle.zip", prerelease=True
            ),
        ):
            rel_pre = fetch_latest_aurora_release()
        self.assertEqual(rel_pre.tag_name, "1.1.0-rc1")
        self.assertEqual(rel_pre.asset_name, "fpga-bundle.zip")

        # Empty releases list fails closed with clear message mentioning Nyabsi/Aurora
        with patch("borealis_swapper.core.github_sync._http_json", return_value=[]):
            with self.assertRaisesRegex(SyncError, "Nyabsi/Aurora"):
                fetch_latest_aurora_release()

    def test_format_iso_date_short(self) -> None:
        self.assertEqual(format_iso_date_short("2026-12-26T04:05:00Z"), "2026-12-26 04:05 UTC")
        self.assertEqual(format_iso_date_short(""), "-")


if __name__ == "__main__":
    unittest.main()
