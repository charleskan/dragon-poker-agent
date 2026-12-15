"""Run the single-file Cloud Shell flow offline with a fake gcloud and Budget API."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parents[1]
PROJECT = "drapo-prod-12345"
ENDPOINT = "https://billingbudgets.googleapis.com/v1/billingAccounts/TEST-ACCOUNT/budgets"


class Budget(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        cloud = self.path / "gcloud"
        cloud.write_text("""#!/bin/bash
echo "$*" >> commands
[[ "$1" == --project=drapo-prod-12345 && "$2" == --quiet ]] || exit 99
shift 2
case "$*" in
    "projects describe drapo-prod-12345 "*) echo 123 ;;
    "billing projects describe drapo-prod-12345 "*billingEnabled*) echo True ;;
    "billing projects describe drapo-prod-12345 "*billingAccountName*) echo billingAccounts/TEST-ACCOUNT ;;
    "billing accounts describe TEST-ACCOUNT "*) echo "$CURRENCY" ;;
    "services enable billingbudgets.googleapis.com") exit 0 ;;
    "auth print-access-token") echo fake-owner-token ;;
    *) exit 99 ;;
esac
""")
        cloud.chmod(0o700)
        # Intercept the embedded Python program before it imports urlopen.
        python = self.path / "python3"
        python.write_text(f"#!{sys.executable}\n" + """
import io, json, sys, time, urllib.error, urllib.request
from pathlib import Path

time.sleep = lambda delay: None

def fake_api(req, timeout):
    assert req.get_header("Authorization") == "Bearer fake-owner-token"
    assert req.get_header("X-goog-user-project") == "drapo-prod-12345"
    body = json.loads(req.data) if req.data else None
    with open("requests", "a") as calls:
        print(json.dumps([req.get_method(), req.full_url, body]), file=calls)
    mode = Path("disabled")
    if mode.exists() and req.get_method() == mode.read_text():
        mode.unlink()
        info = {"error": {"details": [{"reason": "SERVICE_DISABLED"}]}}
        raise urllib.error.HTTPError(req.full_url, 403, "Disabled", {}, io.BytesIO(json.dumps(info).encode()))
    if body is not None:
        with open("saved", "w") as out:
            json.dump(body, out)
        return io.BytesIO(req.data)
    with open("server") as src:
        pages = json.load(src)
    if not pages:
        raise urllib.error.HTTPError(req.full_url, 403, "Denied", {}, io.BytesIO(b'{}'))
    return io.BytesIO(json.dumps(pages[int('pageToken=' in req.full_url)]).encode())

urllib.request.urlopen = fake_api
assert sys.argv.pop(1) == "-"
exec(sys.stdin.read())
""")
        python.chmod(0o700)

    def invoke(self, currency="USD", answer=PROJECT, pages=({},), success=True):
        for name in ("commands", "requests"):
            (self.path / name).write_text("")
        (self.path / "server").write_text(json.dumps(pages))
        result = subprocess.run(
            ["bash", str(ROOT / "bootstrap.sh"), "budget"], cwd=self.path,
            env={"PATH": f"{self.path}:/usr/bin:/bin", "CURRENCY": currency},
            input=answer + "\n", text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        self.assertNotIn("fake-owner-token", result.stdout + result.stderr)
        self.calls = [json.loads(s) for s in (self.path / "requests").read_text().splitlines()]
        self.commands = (self.path / "commands").read_text()
        return result.stdout

    def test_project_only_owner_email_and_thresholds(self):
        for currency, step in (("USD", 5), ("HKD", 39)):
            with self.subTest(currency=currency):
                self.assertIn(currency, self.invoke(currency))
                self.assertEqual(len(self.calls), 2)
                (method, url, _), (write, destination, body) = self.calls
                self.assertEqual((method, url.split("?")[0]), ("GET", ENDPOINT))
                self.assertEqual(parse_qs(urlparse(url).query), {"scope": ["projects/123"]})
                self.assertEqual((write, destination), ("POST", ENDPOINT))
                self.assertEqual(body["budgetFilter"], {"projects": ["projects/123"],
                                 "calendarPeriod": "MONTH", "creditTypesTreatment": "INCLUDE_ALL_CREDITS"})
                self.assertEqual(body["notificationsRule"], {"disableDefaultIamRecipients": True,
                                 "enableProjectLevelRecipients": True})
                self.assertNotIn("spendCap", body)
                amount = body["amount"]["specifiedAmount"]
                self.assertEqual(amount, {"currencyCode": currency, "units": str(6 * step)})
                self.assertEqual(len(body["thresholdRules"]), 4)
                for rule, multiplier in zip(body["thresholdRules"], [1, 2, 4, 6]):
                    self.assertEqual(rule["spendBasis"], "CURRENT_SPEND")
                    self.assertAlmostEqual(rule["thresholdPercent"] * int(amount["units"]), step * multiplier)

    def test_repeat_and_conflict_never_overwrite(self):
        self.invoke()
        saved = json.loads((self.path / "saved").read_text())
        saved["thresholdRules"].reverse()
        pages = [{"nextPageToken": "next"}, {"budgets": [saved]}]
        self.invoke(pages=pages)
        self.assertEqual([c[0] for c in self.calls], ["GET", "GET"])
        self.assertIn("pageToken=next", self.calls[1][1])
        for field, value in (("notificationsRule", {}), ("spendCap", {}),
                             ("budgetFilter", {"projects": ["projects/other"]}), ("thresholdRules", [])):
            self.invoke(pages=[{"budgets": [{**saved, field: value}]}], success=False)
            self.assertEqual([c[0] for c in self.calls], ["GET"])

    def test_cancel_unknown_currency_and_failed_listing(self):
        for currency, answer in [("CAD", PROJECT), ("USD", "wrong")]:
            self.invoke(currency, answer, success=False)
            self.assertNotIn("services enable", self.commands)
            self.assertFalse(self.calls)
        self.invoke(pages=[], success=False)
        self.assertEqual([c[0] for c in self.calls], ["GET"])
        self.invoke(currency="", answer="HKD\n" + PROJECT)
        self.assertEqual(self.calls[-1][2]["amount"]["specifiedAmount"]["currencyCode"], "HKD")

    def test_api_activation_delay_only_retries_reads(self):
        (self.path / "disabled").write_text("GET")
        self.invoke()
        self.assertEqual([c[0] for c in self.calls], ["GET", "GET", "POST"])
        (self.path / "disabled").write_text("POST")
        self.invoke(success=False)
        self.assertEqual([c[0] for c in self.calls], ["GET", "POST"])
