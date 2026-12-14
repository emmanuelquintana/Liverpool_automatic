import random
import unittest
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image
from PyPDF2 import PdfReader
from reportlab.pdfgen.canvas import Canvas

from email_delivery import scan_print_email_folder, send_print_emails_from_folder, send_print_files_and_copy_guides
from pdf_email_compression import smaller_pdf_versions


class SendPrintFilesTest(unittest.TestCase):
    def test_sends_print_per_date_and_copies_merged_guides(self):
        class FakeSmtp:
            sent = []
            esmtp_features = {}

            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def login(self, sender, password): self.login_args = (sender, password)
            def sendmail(self, sender, recipients, message): self.sent.append((recipients, message))

        date = "2026-09-09"
        root = Path("C:/Liverpool/auto")
        home = Path("C:/Users/test")
        with patch.object(Path, "read_text", return_value='{"app_password":"secret"}'), patch(
            "email_delivery.smtplib.SMTP_SSL", FakeSmtp
        ), patch("email_delivery.Path.home", return_value=home), patch.object(
            Path, "is_file", return_value=True
        ), patch.object(Path, "read_bytes", return_value=b"%PDF-pedidos"), patch.object(
            Path, "mkdir"
        ), patch("email_delivery.shutil.copy2") as copy2:
            result = send_print_files_and_copy_guides(root, [date], log=lambda _: None)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(
            result["recipients"],
            ("cecilia.unipride@gmail.com", "almacenu4u@gmail.com"),
        )
        self.assertEqual(len(FakeSmtp.sent), 1)
        message = BytesParser(policy=policy.default).parsebytes(FakeSmtp.sent[0][1])
        attachment_names = {
            part.get_filename()
            for part in message.iter_attachments()
        }
        self.assertEqual(
            attachment_names,
            {
                f"PEDIDOS_{date}_print.pdf",
                f"MANIFIESTO_{date}.pdf",
            },
        )
        self.assertEqual(result["manifests_attached"], 1)
        copy2.assert_called_once_with(
            root / date / f"GUIAS_{date}.pdf",
            home / "Desktop" / "guias-shein" / "imprimir" / f"GUIAS_{date}.pdf",
        )


class FolderEmailTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def create_file(self, path):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-test")
        return path

    def test_detects_available_incomplete_and_duplicate_dates(self):
        orders = self.create_file("2026-11/2026-11-27/PEDIDOS_2026-11-27_print.pdf")
        manifest = self.create_file("2026-11/2026-11-27/MANIFIESTO_2026-11-27.pdf")
        self.create_file("2026-11-26/PEDIDOS_2026-11-26_print.pdf")
        self.create_file("2026-11-25/PEDIDOS_2026-11-25_print.pdf")
        self.create_file("2026-11-25/MANIFIESTO_2026-11-25.pdf")
        self.create_file("respaldo/2026-11-25/PEDIDOS_2026-11-25_print.pdf")
        self.create_file("MANIFIESTO_2026-11-24.xlsx")
        self.create_file("PEDIDOS_2026-02-30_print.pdf")

        days = scan_print_email_folder(self.root)

        self.assertEqual(list(days), ["2026-11-27", "2026-11-26", "2026-11-25"])
        self.assertEqual(days["2026-11-27"].attachments, (orders, manifest))
        self.assertIn("Falta el manifiesto", days["2026-11-26"].problem)
        self.assertIn("duplicadas", days["2026-11-25"].problem)
        self.assertEqual(scan_print_email_folder(orders.parent), {"2026-11-27": days["2026-11-27"]})

    @patch("email_delivery.shutil.copy2")
    @patch("email_delivery.smtplib.SMTP_SSL")
    def test_only_selected_dates_send_existing_attachments(self, smtp_ssl, copy2):
        days = ["2026-11-27", "2026-11-28", "2026-11-29"]
        for day in days:
            self.create_file(f"{day}/PEDIDOS_{day}_print.pdf")
            self.create_file(f"{day}/MANIFIESTO_{day}.pdf")
        inventory = scan_print_email_folder(self.root)
        smtp = smtp_ssl.return_value.__enter__.return_value
        smtp.esmtp_features = {}

        with patch.object(Path, "read_text", return_value='{"app_password":"secret"}'):
            result = send_print_emails_from_folder(inventory, [days[0], days[2]], log=Mock())

        self.assertEqual(result["sent"], 2)
        self.assertEqual(smtp.sendmail.call_count, 2)
        for (day, call) in zip([days[0], days[2]], smtp.sendmail.call_args_list):
            message = BytesParser(policy=policy.default).parsebytes(call.args[2])
            self.assertIn(day, message["Subject"])
            self.assertEqual(
                [part.get_filename() for part in message.iter_attachments()],
                [f"PEDIDOS_{day}_print.pdf", f"MANIFIESTO_{day}.pdf"],
            )
        copy2.assert_not_called()

    @patch("email_delivery.smtplib.SMTP_SSL")
    def test_splits_attachments_when_combined_total_or_smtp_size_is_exceeded(self, smtp_ssl):
        day = "2026-11-29"
        orders = self.create_file(f"PEDIDOS_{day}_print.pdf")
        manifest = self.create_file(f"MANIFIESTO_{day}.pdf")
        orders.write_bytes(b"%PDF-pedidos" * 600)
        manifest.write_bytes(b"%PDF-manifiesto" * 300)
        inventory = scan_print_email_folder(self.root)
        smtp = smtp_ssl.return_value.__enter__.return_value

        for attachment_limit, server_features in ((10_000, {}), (25_000_000, {"size": "12500"})):
            with (
                self.subTest(attachment_limit=attachment_limit, server_features=server_features),
                patch("email_delivery._GMAIL_ATTACHMENT_LIMIT", attachment_limit),
                patch.object(Path, "read_text", return_value='{"app_password":"secret"}'),
            ):
                smtp.sendmail.reset_mock()
                smtp.esmtp_features = server_features
                result = send_print_emails_from_folder(inventory, [day], log=Mock())

                self.assertEqual(result["sent"], 2)
                self.assertEqual(result["manifests_attached"], 1)
                for path, label, call in zip((manifest, orders), ("Manifiesto", "Pedidos"), smtp.sendmail.call_args_list):
                    message = BytesParser(policy=policy.default).parsebytes(call.args[2])
                    self.assertEqual(message["Subject"], f"{label} Liverpool - {day}")
                    part, = message.iter_attachments()
                    self.assertEqual(part.get_filename(), path.name)
                    self.assertEqual(part.get_payload(decode=True), path.read_bytes())

    @patch("email_delivery.smtplib.SMTP_SSL")
    def test_compresses_an_oversized_pdf_losslessly_and_keeps_the_manifest_separate(self, smtp_ssl):
        day = "2026-11-29"
        orders = self.create_file(f"PEDIDOS_{day}_print.pdf")
        manifest = self.create_file(f"MANIFIESTO_{day}.pdf")
        pixels = random.Random(42).randbytes(128 * 128 * 3)
        image = Image.frombytes("RGB", (128, 128), pixels)
        pdf = Canvas(str(orders))
        for index in range(3):
            pdf.drawString(25, 200, f"Pedido {index}")
            pdf.drawInlineImage(image, 25, 25, 128, 128)
            pdf.showPage()
        pdf.save()
        original = orders.read_bytes()
        limit = len(original) // 2
        inventory = scan_print_email_folder(self.root)
        smtp = smtp_ssl.return_value.__enter__.return_value
        smtp.esmtp_features = {}

        with (
            patch("email_delivery._GMAIL_ATTACHMENT_LIMIT", limit),
            patch.object(Path, "read_text", return_value='{"app_password":"secret"}'),
        ):
            result = send_print_emails_from_folder(inventory, [day], log=Mock())

        self.assertEqual(result["sent"], 2)
        prepared = [BytesParser(policy=policy.default).parsebytes(call.args[2]) for call in smtp.sendmail.call_args_list]
        [manifest_part], [orders_part] = [list(message.iter_attachments()) for message in prepared]
        self.assertEqual(manifest_part.get_payload(decode=True), manifest.read_bytes())
        self.assertEqual(orders_part.get_filename(), orders.name)
        compressed = orders_part.get_payload(decode=True)
        self.assertLessEqual(len(compressed), limit)
        self.assertEqual(orders.read_bytes(), original)
        pages = PdfReader(BytesIO(compressed)).pages
        self.assertEqual([page.extract_text().strip() for page in pages], ["Pedido 0", "Pedido 1", "Pedido 2"])
        for page in pages:
            resources = page["/Resources"]["/XObject"]
            picture, = (reference.get_object() for reference in resources.values())
            self.assertEqual(picture["/Filter"], "/FlateDecode")
            self.assertEqual(picture.get_data(), pixels)

    def test_jpeg_fallback_keeps_resolution_and_interactive_form_fields(self):
        stream = BytesIO()
        pixels = random.Random(7).randbytes(256 * 256 * 3)
        pdf = Canvas(stream)
        pdf.acroForm.checkbox(name="salida", checked=True, x=15, y=15)
        pdf.drawInlineImage(Image.frombytes("RGB", (256, 256), pixels), 25, 25)
        pdf.showPage()
        pdf.save()

        versions = iter(smaller_pdf_versions(stream.getvalue()))
        lossless = next(versions)
        jpeg = next(versions)
        self.assertLess(len(jpeg), len(lossless))
        reader = PdfReader(BytesIO(jpeg))
        field, = reader.trailer["/Root"]["/AcroForm"]["/Fields"]
        widget, = reader.pages[0]["/Annots"]
        self.assertEqual(field, widget)
        self.assertEqual(reader.get_fields()["salida"]["/V"], "/Yes")
        photo, = reader.pages[0]["/Resources"]["/XObject"].values()
        photo = photo.get_object()
        self.assertEqual(photo["/Filter"], "/DCTDecode")
        self.assertEqual((photo["/Width"], photo["/Height"]), (256, 256))

    @patch("email_delivery.smtplib.SMTP_SSL")
    def test_rejects_a_pdf_that_cannot_be_reduced_before_sending_either_part(self, smtp_ssl):
        day = "2026-11-29"
        orders = self.create_file(f"PEDIDOS_{day}_print.pdf")
        pdf = Canvas(str(orders))
        pdf.drawString(25, 200, "Pedido")
        pdf.save()
        self.create_file(f"MANIFIESTO_{day}.pdf")
        inventory = scan_print_email_folder(self.root)
        smtp = smtp_ssl.return_value.__enter__.return_value
        smtp.esmtp_features = {}

        with (
            patch("email_delivery._GMAIL_ATTACHMENT_LIMIT", 100),
            patch.object(Path, "read_text", return_value='{"app_password":"secret"}'),
            self.assertRaisesRegex(ValueError, f"{orders.name}.*comprimirlo"),
        ):
            send_print_emails_from_folder(inventory, [day], log=Mock())
        smtp.sendmail.assert_not_called()

    @patch("email_delivery.smtplib.SMTP_SSL")
    def test_validates_every_selected_date_before_connecting(self, smtp_ssl):
        day = "2026-11-27"
        incomplete = "2026-11-26"
        self.create_file(f"PEDIDOS_{day}_print.pdf")
        self.create_file(f"MANIFIESTO_{day}.pdf")
        self.create_file(f"PEDIDOS_{incomplete}_print.pdf")
        inventory = scan_print_email_folder(self.root)

        with self.assertRaisesRegex(ValueError, incomplete):
            send_print_emails_from_folder(inventory, [day, incomplete], log=Mock())

        smtp_ssl.assert_not_called()

    def test_scans_base_folder_and_sends_dates_marked_in_main_panel(self):
        from view import MainScreen

        incomplete, first, second = "2026-11-26", "2026-11-27", "2026-11-28"
        self.create_file(f"{incomplete}/PEDIDOS_{incomplete}_print.pdf")
        for day in (first, second):
            self.create_file(f"{day}/PEDIDOS_{day}_print.pdf")
            self.create_file(f"{day}/MANIFIESTO_{day}.pdf")
        screen = Mock()
        screen.controller.config_obj.base_dir = self.root
        screen.folder_dates_vars = {}
        screen.selected_dates_vars = {first: Mock()}
        screen.controller.run_in_thread.side_effect = lambda scan, on_finish: (scan(), on_finish())
        screen.show_folder_dates.side_effect = lambda days: MainScreen.show_folder_dates(screen, days)
        screen.dates_scroll_frame.winfo_children.return_value = []
        screen._add_date_checkbox.side_effect = lambda *args, **kwargs: Mock(**{"get.return_value": False})
        screen._run_action.side_effect = lambda send, post_ui: (send(), post_ui())
        screen.vm.send_print_files_from_folder.return_value = {"recipients": ("test@example.com",), "sent": 1}

        with (
            patch("view.filedialog.askdirectory") as picker,
            patch("view.ctk.CTkLabel"),
            patch("view.show_confirm", side_effect=[False, True]) as confirm,
            patch("view.show_success"),
        ):
            MainScreen.on_scan_email_folder_click(screen)
            picker.assert_not_called()
            self.assertEqual(list(screen.folder_email_days), [second, first, incomplete])
            self.assertEqual(list(screen.folder_dates_vars), [second, first])
            screen._add_date_checkbox.assert_any_call(incomplete, enabled=False)
            screen.vm.send_print_files_from_folder.assert_not_called()

            MainScreen._select_all_dates(screen)
            screen.folder_dates_vars[first].set.assert_called_once_with(True)
            screen.selected_dates_vars[first].set.assert_not_called()
            screen.folder_dates_vars[second].get.return_value = True
            MainScreen.on_send_folder_emails_click(screen)
            screen.vm.send_print_files_from_folder.assert_not_called()
            MainScreen.on_send_folder_emails_click(screen)

        self.assertIn(second, confirm.call_args.args[2])
        screen.vm.send_print_files_from_folder.assert_called_once_with(screen.folder_email_days, [second])


if __name__ == "__main__":
    unittest.main()
