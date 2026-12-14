import hashlib
import os
from unittest import TestCase
from unittest.mock import call, patch
from urllib.error import HTTPError

from models import DayBatch, Order, ShipmentInfo
from portal_client import (
    DEFAULT_PORTAL_URL,
    KEYCHAIN_SERVICE,
    LEGACY_PORTAL_URL,
    MAC_KEYCHAIN_SERVICE,
    build_payload,
    check_mac_portal_token,
    create_mac_portal_token_digest,
    get_portal_token,
    upload_manifest_rows,
)


batch = DayBatch("2026-09-12", [Order(
    order_id="123",
    url="https://marketplace.liverpool.com.mx/orders/detail/123",
    fecha_clave="2026-09-12",
    fecha_texto="12/09/2026 - 06:00",
    estado="Pendiente de envío",
    shipments=[ShipmentInfo(carrier="UPS", tracking_number="1Z6751V50439609622", tracking_url="https://www.ups.com/track")],
)])
payload = build_payload({batch.date: batch}, [batch.date])
assert payload["days"][0]["orders"][0]["shipments"][0]["carrier"] == "UPS"

with patch.dict(os.environ, {"KODAURA_PORTAL_TOKEN": " env-token "}, clear=True):
    assert get_portal_token() == "env-token"

with (
    patch.dict(os.environ, {}, clear=True),
    patch("portal_client.sys.platform", "darwin"),
    patch("portal_client.subprocess.run") as run,
):
    run.return_value.returncode = 0
    run.return_value.stdout = "keychain-token\n"
    assert get_portal_token() == "keychain-token"

print("portal payload: ok")


class MacPortalUploadTests(TestCase):
    @patch("portal_client._portal_connection", return_value=(DEFAULT_PORTAL_URL, "mac-token"))
    @patch("portal_client.HTTPSConnection")
    def test_check_authenticates_without_uploading_orders(self, connection, _):
        response = connection.return_value.getresponse.return_value
        response.status = 403
        response.read.return_value = '{"error":"Acción fuera del alcance del token de Mac"}'.encode()
        self.assertIn("aceptó el token", check_mac_portal_token())
        connection.return_value.request.assert_called_once_with(
            "POST", "/functions/shipment-control", b'{"action":"mac_token_check"}',
            {"Content-Type": "application/json", "x-portal-token": "mac-token"},
        )
        response.status = 401
        with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            check_mac_portal_token()

    @patch("portal_client.sys.platform", "darwin")
    @patch("portal_client.subprocess.run")
    @patch("portal_client._get_keychain_portal_token")
    def test_creates_credential_in_keychain_and_returns_only_digest(self, read_token, run):
        token = "T" * 43
        read_token.side_effect = ["", token]
        with patch("portal_client.secrets.token_urlsafe", return_value=token):
            self.assertEqual(create_mac_portal_token_digest(), hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(read_token.call_args_list, [call(MAC_KEYCHAIN_SERVICE), call(MAC_KEYCHAIN_SERVICE)])
        self.assertNotIn(token, run.call_args.args[0])
        self.assertIn(token, run.call_args.kwargs["input"])
        self.assertIn(MAC_KEYCHAIN_SERVICE, run.call_args.kwargs["input"])

    @patch("portal_client.sys.platform", "darwin")
    @patch("portal_client.subprocess.run")
    @patch("portal_client._get_keychain_portal_token", return_value="T" * 43)
    def test_reuses_existing_credential_without_replacing_it(self, read_token, run):
        self.assertEqual(create_mac_portal_token_digest(), hashlib.sha256(("T" * 43).encode()).hexdigest())
        read_token.assert_called_once_with(MAC_KEYCHAIN_SERVICE)
        run.assert_not_called()

    @patch("portal_client.sys.platform", "darwin")
    @patch("portal_client._get_keychain_portal_token")
    def test_falls_back_to_original_keychain_item(self, read_token):
        read_token.side_effect = ["", "original-token"]
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_portal_token(), "original-token")
        self.assertEqual(read_token.call_args_list, [call(MAC_KEYCHAIN_SERVICE), call(KEYCHAIN_SERVICE)])

    @patch("portal_client.sys.platform", "darwin")
    @patch("portal_client.urlopen")
    @patch("portal_client.subprocess.run")
    def test_missing_token_is_reported_before_sending_request(self, run, urlopen):
        run.return_value.returncode = 44
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "Falta el token.*KodauraPortalToken"):
                upload_manifest_rows([])
        urlopen.assert_not_called()

    @patch("portal_client.sys.platform", "darwin")
    @patch("portal_client.urlopen")
    @patch("portal_client.subprocess.run")
    def test_401_identifies_token_source_or_legacy_endpoint(self, run, urlopen):
        run.return_value.returncode = 0
        run.return_value.stdout = "keychain-token\n"
        for env, url, expected in (
            ({}, DEFAULT_PORTAL_URL, "llavero de macOS"),
            ({"KODAURA_PORTAL_TOKEN": "env-token"}, DEFAULT_PORTAL_URL, "variable KODAURA_PORTAL_TOKEN"),
            ({"KODAURA_PORTAL_URL": LEGACY_PORTAL_URL}, LEGACY_PORTAL_URL, "portal anterior de InsForge"),
        ):
            with self.subTest(expected=expected), patch.dict(os.environ, env, clear=True):
                urlopen.side_effect = HTTPError(url, 401, "Unauthorized", {}, None)
                with self.assertRaisesRegex(RuntimeError, expected):
                    upload_manifest_rows([])
