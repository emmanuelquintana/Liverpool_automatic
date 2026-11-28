from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook
from PyPDF2 import PdfReader
from models import DayBatch, Order, ShipmentInfo
from shipping_manifest import generate_manifest, read_manifest


class ManifestTests(unittest.TestCase):
    def test_roundtrip_preserves_edits_and_adds_new_guides(self):
        with TemporaryDirectory() as temp:
            today = date.today().isoformat()
            order = Order("0890198795", "https://example.com", today, "", "", shipments=[ShipmentInfo(carrier="ESTAFETA_MKP", tracking_number="205871797990E70R01UE3Z")])
            batch = DayBatch(today, [order])
            excel, pdf = generate_manifest(batch, temp)
            book = load_workbook(excel)
            sheet = book.active
            self.assertEqual(sheet["B2"].value, "0890198795")
            self.assertEqual(sheet["B2"].data_type, "s")
            self.assertEqual(sheet["D2"].value, "ESTAFETA_MKP")
            self.assertEqual(sheet["E2"].value, "Pendiente")
            sheet["E2"], sheet["F2"], sheet["G2"] = "Sí", today, "Entregado al recolector"
            book.save(excel)
            book.close()
            payload = read_manifest(excel)
            self.assertEqual(payload["rows"][0]["shipped_on"], today)
            self.assertTrue(payload["rows"][0]["sent"])
            self.assertEqual(payload["rows"][0]["carrier"], "ESTAFETA_MKP")
            order.shipments.append(ShipmentInfo(tracking_number="1ZNEW00001"))
            generate_manifest(batch, temp)
            payload = read_manifest(excel)
            self.assertEqual(payload["pending"], 1)
            self.assertEqual(payload["rows"][0]["note"], "Entregado al recolector")
            reader = PdfReader(pdf)
            self.assertEqual(tuple(map(float, reader.pages[0].mediabox[2:])), (612.0, 792.0))
            book = load_workbook(excel)
            self.assertEqual(book.active.page_setup.orientation, "portrait")
            self.assertEqual(str(book.active.page_setup.paperSize), str(book.active.PAPERSIZE_LETTER))
            book.close()
            self.assertIn("0890198795", reader.pages[0].extract_text())
            self.assertIn("ESTAFETA_MKP", reader.pages[0].extract_text())
            self.assertEqual(len(reader.get_fields()), 2)
            self.assertEqual(reader.get_fields()["enviado_0"]["/V"], "/Yes")

    def test_requires_date_and_rejects_numeric_ids(self):
        with TemporaryDirectory() as temp:
            today = date.today().isoformat()
            batch = DayBatch(today, [Order("0890198795", "https://example.com", today, "", "", shipments=[ShipmentInfo(tracking_number="ABC123456")])])
            excel, _ = generate_manifest(batch, temp)
            book = load_workbook(excel)
            book.active["E2"] = "Sí"
            book.save(excel)
            with self.assertRaisesRegex(ValueError, "fecha real"):
                read_manifest(excel)
            book.active["F2"] = today
            book.active["B2"] = 890198795
            book.save(excel)
            book.close()
            with self.assertRaisesRegex(ValueError, "texto"):
                read_manifest(excel)

    def test_no_shipments_are_not_silently_marked_sent(self):
        with TemporaryDirectory() as temp:
            batch = DayBatch(date.today().isoformat(), [Order("001", "", "", "", "")])
            excel, pdf = generate_manifest(batch, temp)
            with self.assertRaisesRegex(ValueError, "No hay guías confirmadas"):
                read_manifest(excel)
            self.assertIn("Sin guía", PdfReader(pdf).pages[0].extract_text())

    def test_letter_portrait_paginates_with_repeated_headers_and_preserves_widgets(self):
        with TemporaryDirectory() as temp:
            today = date.today().isoformat()
            batch = DayBatch(today, [Order(f"{i:010d}", "", today, "", "", shipments=[ShipmentInfo(tracking_number=f"ABC{i:0117d}")]) for i in range(26)])
            _, pdf = generate_manifest(batch, temp)
            reader = PdfReader(pdf)
            self.assertGreater(len(reader.pages), 1)
            self.assertEqual(len(reader.get_fields()), 26)
            widgets = []
            for page in reader.pages:
                self.assertEqual(tuple(map(float, page.mediabox[2:])), (612.0, 792.0))
                self.assertIn("Manifiesto de salidas", page.extract_text())
                for reference in page.get("/Annots", []):
                    widget = reference.get_object()
                    widgets.append(widget)
                    x0, y0, x1, y1 = map(float, widget["/Rect"])
                    self.assertTrue(36 <= x0 < x1 <= 576)
                    self.assertTrue(60 <= y0 < y1 <= 679)
                    self.assertEqual(widget["/V"], reader.get_fields()[widget["/T"]]["/V"])
                    self.assertIn("/N", widget["/AP"])
            self.assertEqual(len(widgets), 26)


if __name__ == "__main__":
    unittest.main()
