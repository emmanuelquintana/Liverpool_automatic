import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from models import AppConfig, Order, OrderItem
from services import LiverpoolService


class DetailRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.service = LiverpoolService(AppConfig(Path(self.temp.name), Path(self.temp.name), "", timeout=1))
        self.order = Order("123456", "https://example.com/123456", "2026-12-13", "", "Pendiente de aceptación")

    def test_waits_for_real_id_and_stable_items(self):
        heading = Mock()
        heading.text = "Pedido n. 123456"
        driver = Mock()
        driver.find_element.side_effect = [Mock(text="Cargando"), heading, heading]
        raw = [{"title": "Producto", "qtyNumber": 2, "skuOferta": "SKU", "talla": "M"}]
        driver.execute_script.return_value = raw

        class FakeWait:
            def __init__(self, driver, timeout, poll_frequency=0.2):
                self.driver = driver

            def until(self, predicate, message=None):
                for _ in range(3):
                    result = predicate(self.driver)
                    if result:
                        return result
                raise AssertionError(message)

        with patch("services.WebDriverWait", FakeWait), patch("services.time.monotonic", side_effect=[0, 1]):
            items = self.service._wait_for_stable_detail(driver, self.order.order_id, 5)

        self.assertEqual([(item.title, item.qty) for item in items], [("Producto", 2)])

    def test_retries_late_capture_and_preserves_success(self):
        capture = Path(self.temp.name) / "capture.png"
        capture.write_bytes(b"valid")
        first = OrderItem("Producto", 1)
        second = OrderItem("Producto", 1, capture)
        self.service._wait_for_stable_detail = Mock(side_effect=[RuntimeError("late"), [second]])
        self.service._take_item_screenshots = Mock()
        driver = Mock()

        with patch("services.time.sleep") as sleep:
            self.assertTrue(self.service._capture_order_details_with_retries(driver, self.order, Path(self.temp.name)))

        self.assertEqual(self.service._wait_for_stable_detail.call_count, 2)
        sleep.assert_called_once_with(1)
        driver.get.assert_called_once_with(self.order.url)

    def test_refresh_keeps_existing_capture_for_same_item(self):
        capture = Path(self.temp.name) / "capture.png"
        capture.write_bytes(b"valid")
        self.order.items = [OrderItem("Producto", 1, capture)]
        refreshed = OrderItem("Producto", 1)
        self.service._wait_for_stable_detail = Mock(return_value=[refreshed])
        self.service._take_item_screenshots = Mock()
        self.service._capture_order_details_with_retries(Mock(), self.order, Path(self.temp.name))
        self.assertEqual(self.order.items[0].screenshot_path, capture)

    def test_cancelled_retry_stops_before_reopening_detail(self):
        self.service._is_cancelled = Mock(return_value=True)
        with self.assertRaisesRegex(RuntimeError, "cancelada"):
            self.service._capture_order_details_with_retries(Mock(), self.order, Path(self.temp.name))


if __name__ == "__main__":
    unittest.main()
