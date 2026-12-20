"""Exercise the VMOS preview request with a simulated provider."""
import hashlib
import os
from unittest import TestCase
from unittest.mock import patch

from .vmos import Inventory, InventoryError
from .vmos_preview import preview_url


class NativePreviewTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DRAPO_COMPONENT="worker"))
        self.enterContext(patch("time.time", return_value=1756021167))
        self.request = self.enterContext(patch("portal.vmos.requests.request"))
        self.request.return_value.status_code = 200
        self.client = Inventory("access", "secret")
        self.row = dict(padCode="phone", url="https://example.invalid/private", success=True,
                        expireAt=1756024767163)

    def test_signed_request_and_expiry(self):
        self.request.return_value.json.return_value = dict(code=200, data=[self.row])
        self.assertEqual(preview_url(self.client, "phone"), (self.row["url"], self.row["expireAt"]))
        self.request.assert_called_once()
        path = "/vcpcloud/api/padApi/getLongGenerateUrl"
        body = '{"padCodes":["phone"],"format":"jpg","width":"360","height":"800","quality":60}'
        args, kwargs = self.request.call_args
        self.assertEqual(args, ("POST", "https://api.vmoscloud.com" + path))
        self.assertEqual(kwargs["data"], body)
        signed = hashlib.sha256(("secret1756021167" + path + body).encode()).hexdigest()
        self.assertEqual(kwargs["headers"]["X-Sign"], signed)
        self.assertFalse(kwargs["allow_redirects"])

    def test_hk_expiry_in_seconds(self):
        self.request.return_value.json.return_value = dict(code=200, data=[dict(self.row, expireAt=1756024767)])
        self.assertEqual(preview_url(self.client, "phone"), (self.row["url"], 1756024767000))

    def test_unavailable_or_mismatched_result_yields_no_url(self):
        for data in ([], [self.row, self.row], [dict(self.row, padCode="other")],
                     [dict(self.row, success=False, reason="unavailable", expireAt=None, url="")],
                     [dict(self.row, expireAt=1756021167000)], [dict(self.row, url="")]):
            self.request.return_value.json.return_value = dict(code=200, data=data)
            with self.assertRaises(InventoryError) as error:
                preview_url(self.client, "phone")
            self.assertNotIn("private", str(error.exception))
