"""Synthetic images and mock processes only. No actual CLI or network."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2 as cv
import numpy as np

from drapo.stream import verified_menu
from portal import recovery as r


def row(text="お知らせ", **overrides):
    return {**dict(text=text, x=150, y=400, w=220, h=29, confidence=0.9), **overrides}


class MaskTests(TestCase):
    def setUp(self):
        self.image = np.full((1200, 540, 3), 215, np.uint8)

    def test_copy_only_matching_body_text_and_never_whole_screen(self):
        rows = [
            row(),
            row("閉じる", y=982),
            row("お知らせ", y=140),
            row("unrelated", y=310),
            row("通信中", y=640, confidence=0.4),
            row("接続中", x=4),
            row("メンテナンス中", y=510, w=495),
        ]
        with patch.object(r, "recognize", return_value=rows):
            png = r.notice_image(self.image)
        pixels = cv.imdecode(np.frombuffer(png, np.uint8), cv.IMREAD_GRAYSCALE)
        expected = np.zeros((780, 480), np.uint8)
        expected[210:239, 120:340] = 215
        np.testing.assert_array_equal(pixels, expected)

    def test_protected_invalid_and_unreadable_fail_before_cli(self):
        with (
            patch.object(r, "executable", return_value=Path("codex-proxy")),
            patch.object(r, "recognize") as reader,
            patch.object(r, "_ask") as ask,
        ):
            for text in (
                "機種変更",
                "引き継ぎ",
                "パスキー発行",
                "ユーザーID",
                "購入する",
                "チャット",
                "龍石を消費",
                "復活",
                "ログイン",
                "GooglePlay",
                "https://example.test",
                "987654",
            ):
                reader.return_value = [row(), row(text, y=100)]
                reports = []
                self.assertEqual(r.diagnose(self.image, lambda: False, reports.append), "stop")
                self.assertEqual(reports, ["withheld"])
            reader.return_value = []
            self.assertIsNone(r.notice_image(self.image))
            self.assertIsNone(r.notice_image(self.image[:800]))
            reader.side_effect = ValueError("local OCR unavailable")
            self.assertEqual(r.diagnose(self.image, lambda: False, Mock()), "stop")
            ask.assert_not_called()

    def test_stopped_session_failed_identity_or_lost_foreground(self):
        phone, identity, stop = Mock(), Mock(), Event()
        identity.owns.return_value = False
        self.assertFalse(verified_menu(phone, identity, self.image, stop))
        phone.call.assert_not_called()
        identity.owns.return_value = True
        phone.path = "/mock"
        phone.call.return_value = {"data": {"foreground": False}}
        with self.assertRaises(RuntimeError):
            verified_menu(phone, identity, self.image, stop)
        phone.call.return_value = {"data": {"foreground": True}}
        self.assertTrue(verified_menu(phone, identity, self.image, stop))
        stop.set()
        self.assertFalse(verified_menu(phone, identity, self.image, stop))
        phone.act.assert_not_called()


class ProxyTests(TestCase):
    def test_only_trusted_wrapper_or_disabled_no_path_lookup(self):
        with (
            TemporaryDirectory() as temp,
            patch.object(Path, "home", return_value=Path(temp)),
            patch.dict(os.environ, {"DRAPO_CODEX_RECOVERY": "on", "PATH": temp}),
        ):
            path = Path(temp) / ".local/bin/codex-proxy"
            path.parent.mkdir(parents=True)
            self.assertIsNone(r.executable())
            path.touch(mode=0o700)
            self.assertEqual(r.executable(), path)
            path.chmod(0o777)
            self.assertIsNone(r.executable())
            path.chmod(0o700)
            os.environ["DRAPO_CODEX_RECOVERY"] = "off"
            self.assertIsNone(r.executable())

    def test_wrapper_policy_environment_cleanup_and_closed_schema(self):
        root = None

        def fake(argv, **kw):
            nonlocal root
            root = Path(kw["cwd"])
            self.assertEqual(root.stat().st_mode & 0o077, 0)
            self.assertEqual(argv[0], "/mock/codex-proxy")
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.2-sol")
            self.assertIn('model_reasoning_effort="low"', argv)
            self.assertIn('service_tier="ultrafast"', argv)
            self.assertIn("model_providers.drapo.supports_websockets=false", argv)
            self.assertIn("model_providers.drapo.stream_max_retries=0", argv)
            self.assertIn("model_providers.drapo.request_max_retries=0", argv)
            self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
            self.assertEqual(argv[argv.index("-a") + 1], "never")
            for option in ("--ignore-user-config", "--no-daemon", "--ephemeral", "exec"):
                self.assertIn(option, argv)
            self.assertIn('web_search="disabled"', argv)
            self.assertTrue(
                {"apps", "plugins", "shell_tool", "unified_exec", "computer_use", "hooks", "memories"}
                <= {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
            )
            self.assertEqual(set(kw["env"]), {"HOME", "PATH", "LANG"})
            self.assertNotIn("CLOUSD_API_KEY", kw["env"])
            self.assertFalse(kw.get("shell"))
            self.assertTrue(kw["start_new_session"])
            self.assertEqual(kw["stdin"], subprocess.DEVNULL)
            self.assertEqual(Path(argv[argv.index("--image") + 1]).read_bytes(), b"masked")
            schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text())
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(schema["required"], ["scene"])
            Path(argv[argv.index("-o") + 1]).write_text('{"scene":"loading"}')
            return Mock(returncode=0, **{"poll.return_value": 0})

        with patch.object(r.subprocess, "Popen", side_effect=fake):
            self.assertEqual(r._ask("/mock/codex-proxy", b"masked", lambda: False), "loading")
        self.assertFalse(root.exists())

    def test_untrusted_response_cannot_request_input(self):
        with TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            self.assertEqual(r._read(out), "invalid")
            for payload in (
                '{"scene":"tap"}',
                '{"scene":"transition","x":33}',
                '["wait"]',
                '{"scene":null}',
                '{"scene":"wait","scene":"loading"}',
                '{"scene":{"scene":"loading"}}',
                "x" * 1000,
                "cmd",
            ):
                out.write_text(payload)
                try:
                    scene = r._read(out)
                except ValueError:
                    continue
                self.assertEqual(scene, "invalid")

    def test_timeout_and_cancellation_kill_only_own_process_group(self):
        for cancel, reason in (([False, False], "timeout"), ([False, True], "cancelled")):
            proc = Mock(pid=99999)
            proc.poll.return_value = None
            proc.wait.side_effect = [subprocess.TimeoutExpired("mock", 1), -9]
            with (
                patch.object(r, "TIMEOUT", 0),
                patch.object(r.subprocess, "Popen", return_value=proc),
                patch.object(r.os, "killpg") as kill,
            ):
                self.assertEqual(r._ask("mock", b"masked", Mock(side_effect=cancel)), reason)
                self.assertEqual(kill.call_args_list[0].args, (99999, r.signal.SIGTERM))
                self.assertEqual(kill.call_args_list[1].args, (99999, r.signal.SIGKILL))
        with patch.object(r.subprocess, "Popen") as start:
            self.assertEqual(r._ask("mock", b"masked", lambda: True), "cancelled")
            start.assert_not_called()

    def test_limits_concurrent_requests_and_never_uses_direct_cli(self):
        with (
            patch.object(r, "executable", return_value=None),
            patch.object(r, "notice_image", return_value=b"masked"),
            patch.object(r, "_ask") as ask,
        ):
            statuses = []
            with r._SLOT:
                self.assertEqual(r.diagnose(None, lambda: False, statuses.append), "stop")
            self.assertEqual(r.diagnose(None, lambda: False, statuses.append), "stop")
            self.assertEqual(statuses, ["busy", "unavailable"])
            ask.assert_not_called()

    def test_advice_changes_only_observation_timing(self):
        with (
            patch.object(r, "executable", return_value=Path("mock")),
            patch.object(r, "notice_image", return_value=b"masked"),
            patch.object(r, "_ask") as ask,
        ):
            for scene in r.PLANS:
                ask.return_value = scene
                statuses = []
                result = r.diagnose(None, lambda: False, statuses.append)
                self.assertEqual(statuses, ["checking", scene])
                self.assertEqual(result, {"transition": "rescan", "loading": "wait"}.get(scene, "stop"))
            for exc, expected in ((OSError("proxy"), "unavailable"), (ValueError("invalid"), "invalid")):
                ask.side_effect = exc
                statuses = []
                self.assertEqual(r.diagnose(None, lambda: False, statuses.append), "stop")
                self.assertEqual(statuses, ["checking", expected])
