"""Local CLI tests with isolated files and a fake HTTPS transport."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import requests

from scripts import jev_check


class JevCheckTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.env = folder / ".env"
        self.env.write_text('OTHER=unrelated\nOPENROUTER_API_KEY="synthetic-${OTHER}"\n')
        self.env.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {"OPENROUTER_API_KEY": "ambient-key"}, clear=True))
        self.read = self.enterContext(patch.object(jev_check.cv, "imread",
                                                   return_value=np.zeros((600, 320, 3), np.uint8)))
        self.send = self.enterContext(patch("requests.adapters.HTTPAdapter.send"))
        self.response = self.send.return_value = requests.Response()
        self.response.status_code = 200
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.output))

    def invoke(self, *options):
        with patch("sys.argv", ["jev_check", *options, "stage", "sample.png"]):
            jev_check.main()

    def test_exact_opt_in_and_local_process_required(self):
        for flags in ((), ("--s",), ("--sen",)):
            with self.subTest(flags=flags), self.assertRaises(SystemExit):
                self.invoke(*flags)
        with patch.dict(os.environ, DRAPO_COMPONENT="worker"), self.assertRaises(SystemExit):
            self.invoke("--send")
        self.read.assert_not_called()
        self.send.assert_not_called()

    def test_nonprivate_symlink_missing_or_duplicate_key_never_falls_back(self):
        link = self.env.with_name("link")
        link.symlink_to(self.env)
        with self.assertRaises(SystemExit):
            self.invoke("--send", "--env-file", str(link))
        self.env.chmod(0o644)
        with self.assertRaises(SystemExit):
            self.invoke("--send", "--env-file", str(self.env))
        self.env.chmod(0o600)
        for text in ("OTHER=secret", "OPENROUTER_API_KEY=secret\nOPENROUTER_API_KEY=duplicate"):
            self.env.write_text(text)
            with self.assertRaises(SystemExit):
                self.invoke("--send", "--env-file", str(self.env))
        self.send.assert_not_called()

    def test_only_literal_selected_key_and_decision(self):
        self.response._content = json.dumps({
            "model": "typesafe/jev-1.16", "extra": "private-response",
            "answers": {
                "choice": {"type": "choice", "choice": "stage", "confidence": .99,
                           "probabilities": {"stage": .99, "wait": .01, "stop": 0, "unknown": 0, "unknown_notice": 0}},
                "valid_stage": {"type": "noul", "noul": .99},
                "valid_unknown": {"type": "noul", "noul": .01},
                "valid_unknown_notice": {"type": "noul", "noul": .01},
                "target_stage": {"type": "box", "confidence": .96,
                                 "box": {"left": .1, "right": .8, "top": .2, "bottom": .4}},
            }, "usage": {"cost": .0001, "input_tokens": 1900},
        }).encode()
        self.invoke("--send", "--env-file", str(self.env))
        self.send.assert_called_once()
        request, = self.send.call_args.args
        self.assertEqual(request.headers["Authorization"], "Bearer synthetic-${OTHER}")
        self.assertEqual(set(json.loads(request.body)["questions"]),
                         {"choice", "valid_stage", "target_stage", "valid_unknown", "valid_unknown_notice"})
        self.assertNotIn("OTHER", os.environ)
        output = self.output.getvalue()
        self.assertEqual(json.loads(output)["choice"], "stage")
        self.assertNotIn("base64", output)
        self.assertNotIn("private-response", output)
        for private in ("synthetic-", "ambient-key", "unrelated"):
            self.assertNotIn(private, output)
            self.assertNotIn(private.encode(), request.body)

    def test_error_does_not_echo_credentials_or_server_body(self):
        self.response.status_code = 401
        self.response._content = b"private-response ambient-key"
        with self.assertRaises(SystemExit) as error:
            self.invoke("--send")
        self.send.assert_called_once()
        message = self.output.getvalue() + str(error.exception)
        self.assertIn("401", message)
        self.assertNotIn("ambient-key", message)
        self.assertNotIn("private-response", message)
