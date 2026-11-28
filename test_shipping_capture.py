from pathlib import Path
from unittest.mock import patch
import unittest

from models import AppConfig, Order, ShipmentInfo
from services import LiverpoolService


class Driver:
    def __init__(self, snapshots):
        self.snapshots = iter(snapshots)

    def execute_script(self, script, *args):
        if "querySelectorAll" in script:
            return next(self.snapshots)


class CaptureTests(unittest.TestCase):
    def test_waits_for_data_and_preserves_old_guides(self):
        service = LiverpoolService(AppConfig(Path("."), Path("."), "Default"))
        previous = ShipmentInfo(carrier="UPS", tracking_number="1ZOLD00001")
        order = Order("0890198795", "https://example.com", "2026-10-22", "", "", shipments=[previous, ShipmentInfo(tracking_number="-")])
        entry = dict(carrier="ESTAFETA", tracking_number="205871797990E70R01UE3Z", tracking_url="", guide_status="Descargada", guide_type="-", logistics_charge_status="")

        class Wait:
            calls = 0

            def __init__(self, *args, **kwargs):
                pass

            def until(self, predicate):
                Wait.calls += 1
                if Wait.calls == 1:
                    return object()
                for _ in range(8):
                    result = predicate(driver)
                    if result:
                        return result
                raise AssertionError("No esperó el contenido válido")

        driver = Driver([[], [], [entry], [entry], [entry], [entry]])
        with patch("services.WebDriverWait", Wait), patch("services.time.monotonic", side_effect=[0, .3, .6, 1.0, 1.5]):
            self.assertEqual(service._capture_shipments_from_shipping_tab(driver, order), 1)
        self.assertEqual([shipment.tracking_number for shipment in order.shipments], ["1ZOLD00001", entry["tracking_number"]])
        self.assertIn("estafeta.com", order.shipments[1].tracking_url)

    def test_timeout_never_clears_existing_shipments(self):
        from selenium.common.exceptions import TimeoutException
        service = LiverpoolService(AppConfig(Path("."), Path("."), "Default"))
        order = Order("123", "https://example.com", "2026-10-22", "", "", shipments=[ShipmentInfo(tracking_number="ABC123")])
        with patch("services.WebDriverWait") as wait:
            wait.return_value.until.side_effect = TimeoutException()
            self.assertEqual(service._capture_shipments_from_shipping_tab(Driver([]), order), 0)
        self.assertEqual(order.shipments[0].tracking_number, "ABC123")


if __name__ == "__main__":
    unittest.main()
