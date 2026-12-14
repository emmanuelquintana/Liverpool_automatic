from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
import unittest

from PyPDF2 import PdfReader, PdfWriter

from models import AppConfig, DayBatch, Order, OrderItem
from services import LiverpoolService
from viewmodel import LiverpoolViewModel


class DownloadLabelsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.config = AppConfig(self.base, self.base, "Default", timeout=0, download_dir=self.base / "downloads")
        self.service = LiverpoolService(self.config)
        self.driver = Mock()
        self.service._init_driver = Mock(return_value=self.driver)
        self.service._accept_and_download_for_order = Mock()
        self.batch = DayBatch("2026-10-30", [
            Order("123", "https://example.com/123", "2026-10-30", "", "Aceptado", status="ok"),
        ])
        self.days = {
            self.batch.date: self.batch,
            "2026-10-29": DayBatch("2026-10-29", [
                Order("999", "https://example.com/999", "2026-10-29", "", "Aceptado"),
            ]),
        }
        self.capture = self.base / "capture.png"
        self.capture.write_bytes(b"validated capture")
        self.batch.orders[0].items = [OrderItem("Producto", 1, self.capture)]

    def write_pdf(self, **kwargs):
        output = kwargs["day_dir"] / "guias" / f"{kwargs['order'].order_id}.pdf"
        output.parent.mkdir(parents=True, exist_ok=True)
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        with output.open("wb") as stream:
            writer.write(stream)

    def test_direct_documents_and_retry_never_look_for_acceptance(self):
        selectors = []

        def find_element(by, selector):
            selectors.append(selector)
            self.assertNotIn("Aceptar", selector)
            self.assertNotIn("aceptación", selector)
            self.assertNotIn("btn_order_accept", selector)
            return Mock(is_displayed=Mock(return_value=True), is_enabled=Mock(return_value=True))

        self.driver.find_element.side_effect = find_element
        attempts = []

        def download(**kwargs):
            attempts.append(kwargs["order"].order_id)
            if len(attempts) == 2:
                self.write_pdf(**kwargs)

        self.service._download_label_pdf = Mock(side_effect=download)
        with patch("services.time.sleep") as sleep:
            self.service.accept_and_download_labels(self.days, [self.batch.date], accept_orders=False)

        self.service._accept_and_download_for_order.assert_not_called()
        self.assertEqual(attempts, ["123", "123"])
        self.assertEqual(self.driver.get.call_args_list, [call(self.batch.orders[0].url)] * 2)
        self.assertTrue(any("Documentos" in selector for selector in selectors))
        self.assertTrue(all(call.args[0] == 0.3 for call in sleep.call_args_list))
        merged = self.base / self.batch.date / f"GUIAS_{self.batch.date}.pdf"
        with merged.open("rb") as stream:
            self.assertEqual(len(PdfReader(stream).pages), 1)
        self.driver.quit.assert_called_once()

    def test_default_mode_still_accepts(self):
        self.service._accept_and_download_for_order.side_effect = self.write_pdf
        self.service.accept_and_download_labels(self.days, [self.batch.date])
        self.service._accept_and_download_for_order.assert_called_once()
        self.driver.quit.assert_called_once()

    def test_acceptance_is_blocked_when_details_are_incomplete(self):
        self.batch.orders[0].status = "error_incomplete_details"
        with self.assertRaisesRegex(RuntimeError, "No se puede aceptar"):
            self.service.accept_and_download_labels(self.days, [self.batch.date])
        self.service._accept_and_download_for_order.assert_not_called()
        self.service._init_driver.assert_not_called()

    def test_cancelled_download_does_not_start_orders_or_retries(self):
        self.service._is_cancelled = Mock(return_value=True)
        self.service.accept_and_download_labels(self.days, [self.batch.date], accept_orders=False)
        self.driver.get.assert_not_called()
        self.service._accept_and_download_for_order.assert_not_called()
        self.service._retry_missing_guides(self.batch, self.base / self.batch.date, self.driver, accept_orders=False)
        self.driver.get.assert_not_called()
        self.driver.quit.assert_called_once()

    def test_viewmodel_uses_download_mode_and_saves_list(self):
        vm = LiverpoolViewModel(self.config)
        vm.days = self.days
        vm.service = Mock()
        vm._record_history = Mock()
        vm._ensure_lot = Mock()
        vm.validate_integrity = Mock()
        vm.request_cancel()
        vm.download_labels([self.batch.date])
        vm.service.accept_and_download_labels.assert_called_once_with(self.days, [self.batch.date], accept_orders=False)
        vm.service.save_orders_to_json.assert_called_once()
        vm._record_history.assert_called_once_with("download_labels", [self.batch.date])
        self.assertFalse(vm._cancel_event.is_set())

    def test_send_email_can_skip_integrity_validation_explicitly(self):
        vm = LiverpoolViewModel(self.config)
        vm._ensure_lot = Mock()
        vm.export_manifests = Mock()
        vm.validate_integrity = Mock()
        vm.service = Mock()
        vm.service.send_print_files_and_copy_guides.return_value = {
            "sent": 1, "copied": 1, "manifests_attached": 1, "recipients": ()
        }

        result = vm.send_print_files_and_copy_guides([self.batch.date], validate=False)

        self.assertEqual(result["sent"], 1)
        vm.validate_integrity.assert_not_called()
        vm.service.send_print_files_and_copy_guides.assert_called_once_with([self.batch.date])

    def test_viewmodel_requires_loaded_orders(self):
        vm = LiverpoolViewModel(self.config)
        vm.service = Mock()
        with self.assertRaisesRegex(RuntimeError, "carga la lista"):
            vm.download_labels([self.batch.date])
        vm.service.accept_and_download_labels.assert_not_called()


if __name__ == "__main__":
    unittest.main()
