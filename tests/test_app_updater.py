"""Tests for BorealisSwapper self-update SemVer parsing, SHA-256 verification, and updater script."""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from borealis_swapper.core.app_updater import (
    AppReleaseInfo,
    AppUpdateError,
    StagedAppUpdate,
    build_clean_updater_env,
    check_app_update,
    cleanup_stale_update_artifacts,
    download_and_verify_app_update,
    evaluate_self_install_capability,
    is_newer_version,
    launch_windows_self_update,
    parse_semver,
    parse_sha256sums,
    write_windows_updater_script,
)


class _FakeHttpResponse:
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)
        self.headers = {"Content-Length": str(len(payload))}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestAppUpdater(unittest.TestCase):
    def test_semver_parsing_and_ordering(self) -> None:
        self.assertEqual(str(parse_semver("v1.0.3")), "1.0.3")
        self.assertEqual(str(parse_semver("1.2")), "1.2.0")
        self.assertEqual(str(parse_semver("v1.1.0-beta.2+build9")), "1.1.0-beta.2")
        self.assertIsNone(parse_semver("not-a-version"))

        self.assertTrue(is_newer_version("v1.1.0", "1.0.3"))
        self.assertTrue(is_newer_version("1.0.10", "1.0.9"))
        self.assertTrue(is_newer_version("1.1.0", "1.1.0-rc.1"))
        self.assertFalse(is_newer_version("1.1.0-rc.1", "1.1.0"))
        self.assertTrue(is_newer_version("1.1.0-beta.10", "1.1.0-beta.2"))
        self.assertFalse(is_newer_version("1.0.3", "1.0.3"))
        self.assertFalse(is_newer_version("0.9.9", "1.0.0"))

    def test_parse_sha256sums_handles_formats_and_rejects_conflicts(self) -> None:
        h1 = "a" * 64
        h2 = "b" * 64
        self.assertEqual(
            parse_sha256sums(f"# comment\n{h1}  BorealisSwapper.exe\n", "BorealisSwapper.exe"),
            h1,
        )
        self.assertEqual(
            parse_sha256sums(f"{h1} *dist/BorealisSwapper.exe\n", "BorealisSwapper.exe"),
            h1,
        )
        self.assertIsNone(parse_sha256sums(f"{h1}  other.exe\n", "BorealisSwapper.exe"))
        with self.assertRaises(AppUpdateError):
            parse_sha256sums(
                f"{h1}  BorealisSwapper.exe\n{h2}  BorealisSwapper.exe\n",
                "BorealisSwapper.exe",
            )

    def test_check_app_update_filters_draft_and_prerelease_and_picks_highest_semver(self) -> None:
        releases_payload = [
            {
                "tag_name": "v2.0.0",
                "draft": True,
                "prerelease": False,
                "name": "Draft",
                "assets": [],
            },
            {
                "tag_name": "v1.3.0-rc.1",
                "draft": False,
                "prerelease": True,
                "name": "Pre-release",
                "assets": [],
            },
            {
                "tag_name": "v1.0.3",
                "draft": False,
                "prerelease": False,
                "name": "v1.0.3",
                "html_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.0.3",
                "published_at": "2026-12-26T00:00:00Z",
                "assets": [],
            },
            {
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "name": "Borealis Firmware Swapper v1.2.0",
                "body": "Release notes here",
                "html_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.2.0",
                "published_at": "2026-12-27T01:00:00Z",
                "assets": [
                    {
                        "name": "BorealisSwapper.exe",
                        "size": 12345678,
                        "browser_download_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/BorealisSwapper.exe",
                        "digest": "sha256:" + ("c" * 64),
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "size": 90,
                        "browser_download_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/SHA256SUMS.txt",
                    },
                ],
            },
        ]

        with patch("borealis_swapper.core.app_updater._http_json", return_value=releases_payload):
            st = check_app_update(current_version="1.1.0", include_prerelease=False)
            self.assertTrue(st.update_available)
            assert st.latest_release is not None
            self.assertEqual(st.latest_release.tag_name, "v1.2.0")
            self.assertTrue(st.latest_release.has_verifiable_exe)

            st_latest = check_app_update(current_version="1.2.0", include_prerelease=False)
            self.assertFalse(st_latest.update_available)
            self.assertFalse(st_latest.can_self_install)

            st_pre = check_app_update(current_version="1.2.0", include_prerelease=True)
            self.assertTrue(st_pre.update_available)
            assert st_pre.latest_release is not None
            self.assertEqual(st_pre.latest_release.tag_name, "v1.3.0-rc.1")

            # P1-6 regression: default channel isolates prereleases to prerelease builds only!
            st_stable_default = check_app_update(current_version="1.2.0")
            self.assertFalse(st_stable_default.update_available)
            assert st_stable_default.latest_release is not None
            self.assertEqual(st_stable_default.latest_release.tag_name, "v1.2.0")

            st_beta_default = check_app_update(current_version="1.3.0-beta.1")
            self.assertTrue(st_beta_default.update_available)
            assert st_beta_default.latest_release is not None
            self.assertEqual(st_beta_default.latest_release.tag_name, "v1.3.0-rc.1")

        # P2-8 regression: exact `BorealisSwapper.exe` MUST NOT be overwritten by a later helper EXE
        multi_exe_payload = [
            {
                "tag_name": "v2.2.0",
                "draft": False,
                "prerelease": False,
                "name": "v2.2.0",
                "assets": [
                    {
                        "name": "BorealisSwapper.exe",
                        "size": 25000000,
                        "browser_download_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v2.2.0/BorealisSwapper.exe",
                        "digest": "sha256:" + ("e" * 64),
                    },
                    {
                        "name": "BorealisSwapper-debug.exe",
                        "size": 30000000,
                        "browser_download_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v2.2.0/BorealisSwapper-debug.exe",
                        "digest": "sha256:" + ("f" * 64),
                    },
                ],
            }
        ]
        with patch("borealis_swapper.core.app_updater._http_json", return_value=multi_exe_payload):
            st_multi = check_app_update(current_version="2.1.0")
            assert st_multi.latest_release is not None
            self.assertEqual(st_multi.latest_release.exe_asset_name, "BorealisSwapper.exe")
            self.assertEqual(st_multi.latest_release.exe_api_sha256, "e" * 64)

    def test_v1_1_0_to_v2_0_0_upgrade_compatible_with_release_tag_title_format(self) -> None:
        v2_release = [
            {
                "tag_name": "v2.0.0",
                "draft": False,
                "prerelease": False,
                "name": "Release v2.0.0",
                "body": "## Borealis Firmware Swapper v2.0.0\n\nMulti-device selective swap & redesigned UI.",
                "html_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v2.0.0",
                "published_at": "2026-12-26T09:00:00Z",
                "assets": [
                    {
                        "name": "BorealisSwapper.exe",
                        "size": 24000000,
                        "browser_download_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v2.0.0/BorealisSwapper.exe",
                        "digest": "sha256:" + ("d" * 64),
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "size": 90,
                        "browser_download_url": "https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v2.0.0/SHA256SUMS.txt",
                    },
                ],
            }
        ]
        with patch("borealis_swapper.core.app_updater._http_json", return_value=v2_release):
            st = check_app_update(current_version="1.1.0", include_prerelease=False)
            self.assertTrue(st.update_available)
            assert st.latest_release is not None
            self.assertEqual(st.latest_release.tag_name, "v2.0.0")
            self.assertEqual(st.latest_release.version, "2.0.0")
            self.assertEqual(st.latest_release.title, "Release v2.0.0")
            self.assertIn("## Borealis Firmware Swapper v2.0.0", st.latest_release.body)
            self.assertTrue(st.latest_release.has_verifiable_exe)

            st_same = check_app_update(current_version="2.0.0", include_prerelease=False)
            self.assertFalse(st_same.update_available)

    def test_download_verifies_dual_sha256_pe_header_and_caches(self) -> None:
        fake_exe = b"MZ" + b"\x90" * 512
        exe_sha = _sha256(fake_exe)
        sums_bytes = f"{exe_sha}  BorealisSwapper.exe\n".encode("ascii")

        rel = AppReleaseInfo(
            tag_name="v1.2.0",
            version="1.2.0",
            title="v1.2.0",
            body="",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.2.0",
            published_at="2026-12-27T01:00:00Z",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/BorealisSwapper.exe",
            exe_size=len(fake_exe),
            exe_api_sha256=exe_sha,
            checksum_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/SHA256SUMS.txt",
        )
        url_map = {
            rel.exe_download_url: fake_exe,
            rel.checksum_download_url: sums_bytes,
        }
        exe_downloads = 0

        def fake_urlopen(req, timeout=60):
            nonlocal exe_downloads
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url == rel.exe_download_url:
                exe_downloads += 1
            return _FakeHttpResponse(url_map[url])

        with tempfile.TemporaryDirectory() as td:
            upd_dir = Path(td) / "updates"
            with (
                patch("borealis_swapper.core.app_updater.urllib.request.urlopen", side_effect=fake_urlopen),
                patch("borealis_swapper.core.github_sync.urllib.request.urlopen", side_effect=fake_urlopen),
            ):
                staged1 = download_and_verify_app_update(rel, upd_dir)
                self.assertEqual(staged1.sha256, exe_sha)
                self.assertTrue(staged1.staged_exe_path.is_file())
                self.assertEqual(exe_downloads, 1)

                # Second call reuses verified cached EXE without re-downloading EXE
                staged2 = download_and_verify_app_update(rel, upd_dir)
                self.assertEqual(staged2.staged_exe_path, staged1.staged_exe_path)
                self.assertEqual(exe_downloads, 1)

    def test_download_fails_closed_on_digest_conflict_missing_checksum_or_non_pe(self) -> None:
        fake_exe = b"MZ" + b"\x00" * 128
        exe_sha = _sha256(fake_exe)
        other_sha = "f" * 64

        # 1) API digest disagrees with SHA256SUMS.txt
        rel_conflict = AppReleaseInfo(
            tag_name="v1.2.0",
            version="1.2.0",
            title="v1.2.0",
            body="",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.2.0",
            published_at="",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/BorealisSwapper.exe",
            exe_size=len(fake_exe),
            exe_api_sha256=exe_sha,
            checksum_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/SHA256SUMS.txt",
        )
        with tempfile.TemporaryDirectory() as td:
            with patch(
                "borealis_swapper.core.app_updater.urllib.request.urlopen",
                side_effect=lambda req, timeout=20: _FakeHttpResponse(
                    f"{other_sha}  BorealisSwapper.exe\n".encode("ascii")
                ),
            ):
                with self.assertRaises(AppUpdateError) as ctx:
                    download_and_verify_app_update(rel_conflict, Path(td))
                self.assertIn("다릅니다", str(ctx.exception))

        # 2) Missing both API digest and SHA256SUMS.txt -> must refuse to run unverified binary
        rel_no_sha = AppReleaseInfo(
            tag_name="v1.2.0",
            version="1.2.0",
            title="v1.2.0",
            body="",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.2.0",
            published_at="",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/BorealisSwapper.exe",
            exe_size=len(fake_exe),
            exe_api_sha256=None,
            checksum_download_url=None,
        )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(AppUpdateError) as ctx:
                download_and_verify_app_update(rel_no_sha, Path(td))
            self.assertIn("SHA-256", str(ctx.exception))

        # 3) Non-PE payload (e.g. HTML error page) even if hash matches -> rejected & deleted
        bad_payload = b"<html>not an exe</html>"
        bad_sha = _sha256(bad_payload)
        rel_bad_pe = AppReleaseInfo(
            tag_name="v1.2.0",
            version="1.2.0",
            title="v1.2.0",
            body="",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.2.0",
            published_at="",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/BorealisSwapper.exe",
            exe_size=len(bad_payload),
            exe_api_sha256=bad_sha,
            checksum_download_url=None,
        )
        with tempfile.TemporaryDirectory() as td:
            upd_dir = Path(td)
            with patch(
                "borealis_swapper.core.github_sync.urllib.request.urlopen",
                side_effect=lambda req, timeout=60: _FakeHttpResponse(bad_payload),
            ):
                with self.assertRaises(AppUpdateError) as ctx:
                    download_and_verify_app_update(rel_bad_pe, upd_dir)
                self.assertIn("PE/MZ", str(ctx.exception))
            self.assertEqual(list(upd_dir.glob("*.exe")), [])

    def test_self_install_capability_updater_script_and_cleanup(self) -> None:
        rel_ok = AppReleaseInfo(
            tag_name="v1.2.0",
            version="1.2.0",
            title="v1.2.0",
            body="",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v1.2.0",
            published_at="",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v1.2.0/BorealisSwapper.exe",
            exe_size=1024,
            exe_api_sha256="a" * 64,
            checksum_download_url=None,
        )

        can_dev, reason_dev = evaluate_self_install_capability(rel_ok, frozen_windows=False)
        self.assertFalse(can_dev)
        self.assertIn("개발/소스", reason_dev)

        with tempfile.TemporaryDirectory() as td:
            fake_target = Path(td) / "BorealisSwapper.exe"
            fake_target.write_bytes(b"MZ")
            can_win, reason_win = evaluate_self_install_capability(
                rel_ok, target_exe=fake_target, frozen_windows=True
            )
            self.assertTrue(can_win)
            self.assertEqual(reason_win, "")

            upd_dir = Path(td) / "updates"
            script = write_windows_updater_script(upd_dir)
            raw = script.read_bytes()
            # UTF-8 BOM required so Windows PowerShell 5.1 handles Korean/Unicode paths safely
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            text = raw.decode("utf-8-sig")
            self.assertIn("[int]$OldPid", text)
            self.assertIn("[int]$ParentPid", text)
            self.assertIn("[string]$LogFile", text)
            self.assertIn("PYINSTALLER_RESET_ENVIRONMENT", text)
            self.assertIn("System.Security.Cryptography.SHA256", text)
            self.assertIn("[System.IO.File]::Move", text)
            # PowerShell 5.1 rejects `Split-Path -LiteralPath ... -Parent` and fails on `Get-FileHash`
            # when `PSModulePath` is altered by pwsh 7 or third-party launchers!
            self.assertNotIn("Split-Path -LiteralPath", text)
            self.assertNotIn("Get-FileHash", text)
            self.assertIn("[System.IO.Path]::GetDirectoryName($TargetExe)", text)

            old_bak = Path(f"{fake_target}.old")
            new_tmp = Path(f"{fake_target}.new")
            old_bak.write_bytes(b"old")
            new_tmp.write_bytes(b"new")
            cleanup_stale_update_artifacts(upd_dir, exe_path=fake_target)
            self.assertFalse(script.exists())
            self.assertFalse(old_bak.exists())
            self.assertFalse(new_tmp.exists())
            self.assertTrue(fake_target.exists())

    def test_launch_windows_self_update_sanitizes_pyinstaller_env_flags_and_passes_parent_and_log(
        self,
    ) -> None:
        # 1) Direct test of `build_clean_updater_env` against PyInstaller 6.x --onefile vars & _MEI paths
        old_mei = r"C:\Users\tester\AppData\Local\Temp\_MEI99999"
        dirty_env = {
            "SYSTEMROOT": r"C:\Windows",
            "PATH": rf"{old_mei};{old_mei}\PySide6;C:\Windows\System32;C:\Tools",
            "QT_PLUGIN_PATH": rf"{old_mei}\PySide6\plugins",
            "QML2_IMPORT_PATH": rf"{old_mei}\PySide6\qml;C:\Shared\qml",
            "TCL_LIBRARY": rf"{old_mei}\_tcl_data",
            "_PYI_APPLICATION_HOME_DIR": old_mei,
            "_PYI_PARENT_PROCESS_LEVEL": "1",
            "_PYI_ARCHIVE_FILE": r"C:\Apps\BorealisSwapper.exe",
            "_PYI_SPLASH_IPC": "12345",
            "_PYI_CUSTOM_INTERNAL": "abc",
            "_MEIPASS2": old_mei,
        }
        cleaned = build_clean_updater_env(dirty_env, meipass=old_mei)
        self.assertEqual(cleaned["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        for forbidden in (
            "_PYI_APPLICATION_HOME_DIR",
            "_PYI_PARENT_PROCESS_LEVEL",
            "_PYI_ARCHIVE_FILE",
            "_PYI_SPLASH_IPC",
            "_PYI_CUSTOM_INTERNAL",
            "_MEIPASS2",
            "QT_PLUGIN_PATH",
            "TCL_LIBRARY",
        ):
            self.assertNotIn(forbidden, cleaned)
        self.assertEqual(cleaned["PATH"], r"C:\Windows\System32;C:\Tools")
        self.assertEqual(cleaned["QML2_IMPORT_PATH"], r"C:\Shared\qml")
        self.assertEqual(cleaned["SYSTEMROOT"], r"C:\Windows")

        # 2) Test `launch_windows_self_update` Popen call (env, flags, ParentPid, LogFile)
        fake_exe = b"MZ" + b"\x90" * 128
        exe_sha = _sha256(fake_exe)
        rel = AppReleaseInfo(
            tag_name="v2.0.1",
            version="2.0.1",
            title="Release v2.0.1",
            body="",
            html_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/tag/v2.0.1",
            published_at="",
            prerelease=False,
            exe_asset_name="BorealisSwapper.exe",
            exe_download_url="https://github.com/IchiyaLuna/borealis-firmware-swapper/releases/download/v2.0.1/BorealisSwapper.exe",
            exe_size=len(fake_exe),
            exe_api_sha256=exe_sha,
            checksum_download_url=None,
        )
        captured: dict[str, object] = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["kwargs"] = dict(kwargs)
            return object()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upd_dir = root / "updates"
            upd_dir.mkdir()
            target_exe = root / "BorealisSwapper.exe"
            staged_exe = upd_dir / "BorealisSwapper-v2.0.1.exe"
            target_exe.write_bytes(b"MZold")
            staged_exe.write_bytes(fake_exe)
            staged = StagedAppUpdate(release=rel, staged_exe_path=staged_exe, sha256=exe_sha)

            det_flag = 0x00000008
            new_grp_flag = 0x00000200
            no_win_flag = 0x08000000
            with (
                patch("borealis_swapper.core.app_updater.sys.platform", "win32"),
                patch("borealis_swapper.core.app_updater.sys._MEIPASS", old_mei, create=True),
                patch.dict("borealis_swapper.core.app_updater.os.environ", dirty_env, clear=True),
                patch("borealis_swapper.core.app_updater._resolve_powershell_exe", return_value="powershell.exe"),
                patch("borealis_swapper.core.app_updater._find_same_exe_parent_pid", return_value=4242),
                patch("borealis_swapper.core.app_updater.subprocess.DETACHED_PROCESS", det_flag, create=True),
                patch("borealis_swapper.core.app_updater.subprocess.CREATE_NEW_PROCESS_GROUP", new_grp_flag, create=True),
                patch("borealis_swapper.core.app_updater.subprocess.CREATE_NO_WINDOW", no_win_flag, create=True),
                patch("borealis_swapper.core.app_updater.subprocess.Popen", side_effect=fake_popen),
            ):
                launch_windows_self_update(
                    staged,
                    updates_dir=upd_dir,
                    target_exe=target_exe,
                    current_pid=9876,
                )

        cmd = captured["cmd"]
        kwargs = captured["kwargs"]
        assert isinstance(cmd, list) and isinstance(kwargs, dict)

        # Verify ParentPid & LogFile args passed
        self.assertIn("-OldPid", cmd)
        self.assertEqual(cmd[cmd.index("-OldPid") + 1], "9876")
        self.assertIn("-ParentPid", cmd)
        self.assertEqual(cmd[cmd.index("-ParentPid") + 1], "4242")
        self.assertIn("-LogFile", cmd)
        self.assertTrue(cmd[cmd.index("-LogFile") + 1].endswith("apply_update.log"))

        # Verify creationflags uses CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW (NEVER DETACHED_PROCESS!)
        flags = int(kwargs["creationflags"])
        self.assertEqual(flags, new_grp_flag | no_win_flag)
        self.assertEqual(flags & det_flag, 0)

        # Verify sanitized child env passed to Popen
        env = kwargs["env"]
        assert isinstance(env, dict)
        self.assertEqual(env["PYINSTALLER_RESET_ENVIRONMENT"], "1")
        self.assertNotIn("_PYI_APPLICATION_HOME_DIR", env)
        self.assertNotIn("_PYI_PARENT_PROCESS_LEVEL", env)
        self.assertNotIn("_MEIPASS2", env)
        self.assertNotIn(old_mei, env["PATH"])

    @unittest.skipUnless(sys.platform.startswith("win"), "Windows PowerShell 5.1 end-to-end test")
    def test_windows_powershell_updater_script_executes_end_to_end(self) -> None:
        """Run the actual generated `apply_update.ps1` under Windows PowerShell 5.1 end-to-end."""
        sys32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        ps_exe = sys32 / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        self.assertTrue(ps_exe.is_file(), f"Missing Windows PowerShell 5.1 at {ps_exe}")

        # Pick a tiny real Windows console EXE that exits 0 immediately without UI dialogs
        sample_exe: Path | None = None
        for cand in ("hostname.exe", "whoami.exe", "where.exe"):
            p = sys32 / cand
            if p.is_file():
                sample_exe = p
                break
        self.assertIsNotNone(sample_exe, "Could not find a harmless System32 EXE for E2E launch test")
        assert sample_exe is not None
        new_exe_bytes = sample_exe.read_bytes()
        new_sha = _sha256(new_exe_bytes)

        with tempfile.TemporaryDirectory() as td:
            # Include spaces, square brackets, and Korean characters to stress literal path handling
            work_dir = Path(td) / "target [v2] 한글 폴더"
            upd_dir = Path(td) / "updates [v2] 한글"
            work_dir.mkdir(parents=True)
            upd_dir.mkdir(parents=True)

            target_exe = work_dir / "BorealisSwapper.exe"
            staged_exe = upd_dir / "BorealisSwapper-v2.0.3.exe"
            log_file = upd_dir / "apply_update.log"
            target_exe.write_bytes(b"MZ_OLD_PLACEHOLDER_BINARY")
            staged_exe.write_bytes(new_exe_bytes)

            script_path = write_windows_updater_script(upd_dir)

            # Spawn a short-lived dummy process so the script exercises PID exit waiting
            dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
            try:
                cmd = [
                    str(ps_exe),
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-WindowStyle",
                    "Hidden",
                    "-File",
                    str(script_path),
                    "-OldPid",
                    str(dummy.pid),
                    "-StagedExe",
                    str(staged_exe),
                    "-TargetExe",
                    str(target_exe),
                    "-ExpectedSha256",
                    new_sha,
                    "-ParentPid",
                    "0",
                    "-LogFile",
                    str(log_file),
                ]
                proc = subprocess.run(
                    cmd,
                    cwd=str(upd_dir),
                    env=build_clean_updater_env(),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            finally:
                dummy.wait(timeout=5)

            log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
            self.assertEqual(
                proc.returncode,
                0,
                f"apply_update.ps1 failed (rc={proc.returncode})\n"
                f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}\nLOG:\n{log_text}",
            )
            self.assertEqual(target_exe.read_bytes(), new_exe_bytes)
            self.assertFalse(staged_exe.exists(), "Staged EXE should be cleaned up after swap")
            self.assertFalse(script_path.exists(), "Updater script should self-clean after swap")
            self.assertIn("Atomic EXE swap succeeded.", log_text)
            self.assertIn("Updater finished cleanly (exit=0).", log_text)
            self.assertNotIn("FATAL", log_text)
            self.assertNotIn("ERROR", log_text)


if __name__ == "__main__":
    unittest.main()
