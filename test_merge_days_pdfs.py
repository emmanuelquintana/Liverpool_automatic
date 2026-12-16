import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PyPDF2 import PdfReader, PdfWriter

from models import AppConfig
from services import LiverpoolService


class MergeDaysPdfTests(unittest.TestCase):
    def test_merges_orders_manifest_and_guides_in_date_order(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            service = LiverpoolService(AppConfig(root, root, "Default"))
            for date, widths in (("2026-12-14", (14, 15, 16)), ("2026-12-15", (24, 25, 26))):
                folder = root / date
                folder.mkdir()
                for name, width in zip(
                    (f"PEDIDOS_{date}_print.pdf", f"MANIFIESTO_{date}.pdf", f"GUIAS_{date}.pdf"),
                    widths,
                ):
                    writer = PdfWriter()
                    writer.add_blank_page(width=width, height=100)
                    with (folder / name).open("wb") as stream:
                        writer.write(stream)

            output = service.merge_days_pdfs(["2026-12-14", "2026-12-15"])
            with output.open("rb") as stream:
                widths = [int(page.mediabox.width) for page in PdfReader(stream).pages]
            self.assertEqual(widths, [14, 15, 16, 24, 25, 26])

    def test_reports_missing_files_without_creating_package(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            service = LiverpoolService(AppConfig(root, root, "Default"))
            with self.assertRaises(FileNotFoundError):
                service.merge_days_pdfs(["2026-12-14"])
            self.assertFalse((root / "PAQUETE_ENVIO_2026-12-14_A_2026-12-14.pdf").exists())


if __name__ == "__main__":
    unittest.main()
