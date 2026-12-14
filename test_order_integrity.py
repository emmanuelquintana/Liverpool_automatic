import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from PyPDF2 import PdfWriter
from models import AppConfig, DayBatch, Order
from services import LiverpoolService, _pending_status, _is_cancelled_status
from order_integrity import capture_lot, audit_lot, pdf_pages


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.date = "2026-12-13"
        self.order = Order("123456", "https://example.com/123456", self.date, "", "Pendiente de aceptación")
        self.days = {self.date: DayBatch(self.date, [self.order])}

    def test_scan_stops_after_a_populated_page_without_pending_orders(self):
        service = LiverpoolService(AppConfig(self.root, self.root, ""))
        service._init_driver = Mock()
        old = Order("987654", "https://example.com/987654", "2026-12-11", "", "Enviado")
        with patch.object(service, "_check_and_handle_login"), patch.object(service, "_set_page_size_250"), patch.object(service, "_collect_orders_from_table", return_value=[old]) as page, patch.object(service, "_wait_for_orders_page"), patch("services.WebDriverWait"):
            self.assertEqual(service.scan_orders(), {})
            page.assert_called_once()
        self.assertTrue(_pending_status("  PENDIENTE  DE ACEPTACION "))
        self.assertTrue(_is_cancelled_status("Pedido cancelado"))

    def test_missing_original_detected_even_if_current_list_empty(self):
        lot = capture_lot(self.days, self.root)
        self.days[self.date].orders.clear()
        report = audit_lot(lot, self.days, [self.date], self.root, "details")
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["complete"], 0)
        self.assertTrue(any(i["order"] == "123456" for i in report["issues"]))

    def test_invalid_and_missing_guides_are_not_success(self):
        lot = capture_lot(self.days, self.root)
        folder = self.root / self.date / "guias"
        folder.mkdir(parents=True)
        path = folder / "123456.pdf"
        path.write_bytes(b"not a pdf")
        self.assertEqual(pdf_pages(path), 0)
        self.assertEqual(audit_lot(lot, self.days, [self.date], self.root, "guides")["complete"], 0)
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        with path.open("wb") as stream:
            writer.write(stream)
        self.assertEqual(pdf_pages(path), 1)
        self.assertEqual(audit_lot(lot, self.days, [self.date], self.root, "guides")["complete"], 0)
        import shutil
        shutil.copyfile(path, folder.parent / f"GUIAS_{self.date}.pdf")
        self.assertFalse(audit_lot(lot, self.days, [self.date], self.root, "guides")["issues"])

    def test_duplicate_order_is_rejected(self):
        self.days[self.date].orders.append(self.order)
        with self.assertRaisesRegex(RuntimeError, "duplicado"):
            capture_lot(self.days, self.root)

    def test_encrypted_pdf_with_empty_password_is_valid(self):
        path = self.root / "guide.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("")
        with path.open("wb") as stream:
            writer.write(stream)
        self.assertEqual(pdf_pages(path), 1)


if __name__ == "__main__":
    unittest.main()
