from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, get_ident
from unittest.mock import Mock, patch
import unittest

from PyPDF2 import PdfReader, PdfWriter

from models import AppConfig, DayBatch, Order, OrderItem
from services import LiverpoolService


class ParallelLabelsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.config = AppConfig(self.base, self.base / "profile", "Default", timeout=0)
        self.cancel = Event()
        self.progress = []
        self.service = LiverpoolService(
            self.config, cancel_event=self.cancel,
            progress_callback=lambda current, total, label: self.progress.append((current, total)))
        self.service.log = Mock()
        self.days = {
            date: DayBatch(date, [
                Order(str(1000 + index), f"https://example.com/{index}", date, "", "Aceptado")
                for index in indexes
            ])
            for date, indexes in (("2026-10-30", range(6)), ("2026-10-29", range(6, 11)))
        }
        self.capture = self.base / "capture.png"
        self.capture.write_bytes(b"validated capture")
        for batch in self.days.values():
            for order in batch.orders:
                order.status = "ok"
                order.items = [OrderItem("Producto", 1, self.capture)]

    def exercise(self, accept_orders, fail_start=(), retry_order=None, cancel=False):
        test = self
        lock = Lock()
        both_processing = Barrier(3) if not fail_start else None
        failed_start = Event()
        attempts, configs, closed, merged = [], {}, [], []
        original_merge = LiverpoolService._merge_labels_for_day

        class Driver:
            def __init__(self, number):
                self.number, self.owner = number, get_ident()

            def get(self, url):
                test.assertEqual(self.owner, get_ident())

            def find_elements(self, *args):
                test.assertEqual(self.owner, get_ident())
                return [object()]

            def find_element(self, *args):
                test.assertEqual(self.owner, get_ident())
                return object()

            def quit(self):
                test.assertEqual(self.owner, get_ident())
                with lock:
                    closed.append(self.number)

        def init(worker):
            number = int(worker.config.download_dir.name.rsplit("-", 1)[1])
            with lock:
                configs[number] = worker.config
            if number in fail_start:
                failed_start.set()
                raise RuntimeError(f"No abrió el navegador {number}")
            return Driver(number)

        def download(worker, **kwargs):
            driver, order = kwargs["driver"], kwargs["order"]
            self.assertEqual(driver.owner, get_ident())
            with lock:
                attempts.append((order.order_id, driver.number))
                first_for_browser = sum(number == driver.number for _, number in attempts) == 1
                attempt = sum(oid == order.order_id for oid, _ in attempts)
            if both_processing and first_for_browser:
                both_processing.wait(timeout=5)
            if fail_start and first_for_browser:
                self.assertTrue(failed_start.wait(timeout=5))
            if cancel:
                self.cancel.set()
            if order.order_id == retry_order and attempt == 1:
                return
            # Ambos navegadores reciben el mismo nombre de descarga en carpetas distintas.
            folder = kwargs["download_dir"]
            folder.mkdir(parents=True, exist_ok=True)
            pdf = folder / "etiqueta.pdf"
            writer = PdfWriter()
            writer.add_blank_page(width=int(order.order_id), height=100)
            with pdf.open("wb") as stream:
                writer.write(stream)
            pdf.replace(kwargs["day_dir"] / "guias" / f"{order.order_id}.pdf")

        def prepare_folders(worker, **kwargs):
            (kwargs["day_dir"] / "guias").mkdir(parents=True, exist_ok=True)
            return download(worker, **kwargs)

        def merge(worker, batch, day_dir, phase_label):
            self.assertEqual(set(closed), {1, 2, 3} - set(fail_start))
            merged.append(batch.date)
            original_merge(worker, batch, day_dir, phase_label)

        accept = prepare_folders if accept_orders else Mock(side_effect=AssertionError("No debe aceptar"))
        with patch.object(LiverpoolService, "_init_driver", init), \
                patch.object(LiverpoolService, "_accept_and_download_for_order", accept), \
                patch.object(LiverpoolService, "_download_guide_only", prepare_folders), \
                patch.object(LiverpoolService, "_merge_labels_for_day", merge):
            self.service.accept_and_download_labels(self.days, list(self.days), accept_orders=accept_orders)
        if not accept_orders:
            accept.assert_not_called()

        return attempts, configs, closed, merged

    def test_both_modes_process_once_with_isolated_drivers_and_ordered_merge(self):
        for accept_orders in (True, False):
            with self.subTest(accept_orders=accept_orders):
                self.progress.clear()
                attempts, configs, closed, merged = self.exercise(accept_orders)
                self.assertEqual(Counter(oid for oid, _ in attempts), Counter(
                    order.order_id for batch in self.days.values() for order in batch.orders))
                self.assertEqual({number for _, number in attempts}, {1, 2, 3})
                self.assertNotEqual(configs[1].download_dir, configs[2].download_dir)
                self.assertNotEqual(configs[1].edge_user_data_dir, configs[2].edge_user_data_dir)
                self.assertEqual(configs[1].edge_user_data_dir, self.config.edge_user_data_dir)
                self.assertIsNone(self.config.download_dir)
                self.assertEqual(self.progress, [(index, 11) for index in range(1, 12)])
                self.assertEqual(Counter(closed), Counter([1, 2, 3]))
                self.assertEqual(merged, list(self.days))
                for date, batch in self.days.items():
                    with (self.base / date / f"GUIAS_{date}.pdf").open("rb") as stream:
                        pages = PdfReader(stream).pages
                        self.assertEqual([int(page.mediabox.width) for page in pages],
                                         [int(order.order_id) for order in batch.orders])

    def test_download_only_never_accepts_even_in_retry(self):
        attempts, _, _, _ = self.exercise(False, retry_order="1000")
        owners = [number for oid, number in attempts if oid == "1000"]
        self.assertEqual(len(owners), 2)
        self.assertEqual(len(set(owners)), 1)

    def test_one_browser_failure_leaves_entire_queue_to_the_other(self):
        attempts, _, closed, _ = self.exercise(False, fail_start=(2,))
        self.assertEqual(len(attempts), 11)
        self.assertEqual({number for _, number in attempts}, {1, 3})
        self.assertEqual(set(closed), {1, 3})

    def test_no_browser_ready_reports_unprocessed_orders(self):
        with self.assertRaisesRegex(RuntimeError, "11 pedidos sin procesar"):
            self.exercise(False, fail_start=(1, 2, 3))

    def test_cancellation_stops_queue_and_retries_and_closes_both(self):
        attempts, _, closed, _ = self.exercise(False, cancel=True)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(oid for oid, _ in attempts)), 3)
        self.assertEqual(set(closed), {1, 2, 3})

    def test_ten_orders_keep_single_browser(self):
        self.days["2026-10-29"].orders.pop()
        self.service._init_driver = Mock()
        self.service._process_label_for_order = Mock()
        self.service._retry_missing_guides = Mock()
        self.service._merge_labels_for_day = Mock()
        with patch.object(self.service, "_process_labels_parallel") as parallel:
            self.service.accept_and_download_labels(self.days, list(self.days), accept_orders=False)
        parallel.assert_not_called()
        self.service._init_driver.assert_called_once()
        self.assertEqual(self.service._process_label_for_order.call_count, 10)

    def test_duplicate_order_rejected_before_opening_browsers(self):
        self.days["2026-10-29"].orders[0].order_id = "1000"
        with patch.object(LiverpoolService, "_init_driver") as init:
            with self.assertRaisesRegex(RuntimeError, "duplicado"):
                self.service.accept_and_download_labels(self.days, list(self.days))
            init.assert_not_called()

    def test_normal_launch_resets_previous_parallel_download_directory(self):
        with patch("services.webdriver.Edge") as edge, patch.object(Path, "mkdir"):
            self.service._init_driver()
        prefs = edge.call_args.kwargs["options"].experimental_options["prefs"]
        self.assertEqual(prefs["download.default_directory"], str((Path.home() / "Downloads").resolve()))
        self.assertFalse(prefs["download.prompt_for_download"])
        self.assertTrue(prefs["plugins.always_open_pdf_externally"])


if __name__ == "__main__":
    unittest.main()
