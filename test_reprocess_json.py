import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from models import AppConfig, DayBatch, Order, ShipmentInfo
from services import LiverpoolService
from viewmodel import LiverpoolViewModel


class ReprocessJsonTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = AppConfig(self.root, self.root / "profile", "", timeout=1)

    def test_merges_two_runs_by_date_and_order_preserving_artifacts(self):
        service = LiverpoolService(self.config)
        first = self.root / "run-1.json"
        second = self.root / "run-2.json"
        service.save_orders_to_json({"2026-12-13": DayBatch("2026-12-13", [
            Order("1", "https://example.com/1", "2026-12-13", "", "Pendiente de aceptación", status="error"),
            Order("2", "https://example.com/2", "2026-12-13", "", "Aceptado", status="ok"),
        ])}, str(first))
        order = Order("1", "https://example.com/1", "2026-12-13", "", "Aceptado", status="ok")
        order.shipments = [ShipmentInfo(tracking_number="TRACK123")]
        service.save_orders_to_json({"2026-12-13": DayBatch("2026-12-13", [order])}, str(second))

        vm = LiverpoolViewModel(self.config)
        vm.load_and_merge_orders_json([str(first), str(second)])
        merged = vm.days["2026-12-13"].orders

        self.assertEqual([order.order_id for order in merged], ["1", "2"])
        self.assertEqual(merged[0].status, "ok")
        self.assertEqual(merged[0].shipments[0].tracking_number, "TRACK123")

    def test_reprocess_uses_accept_or_download_flow_and_saves_results(self):
        service = LiverpoolService(self.config)
        service._init_driver = Mock(return_value=Mock())
        service._get_items_from_detail = Mock(return_value=[])
        service._take_item_screenshots = Mock()
        service._process_label_for_order = Mock()
        service._retry_missing_guides = Mock()
        service._generate_outputs_for_day = Mock()
        service._merge_labels_for_day = Mock()
        batch = DayBatch("2026-12-13", [
            Order("1", "https://example.com/1", "2026-12-13", "", "Pendiente de aceptación"),
            Order("2", "https://example.com/2", "2026-12-13", "", "Aceptado"),
        ])

        with patch("services.WebDriverWait"):
            service.reprocess_orders_execution({batch.date: batch}, [batch.date])

        self.assertEqual(service._process_label_for_order.call_count, 2)
        self.assertTrue(all(call.kwargs["accept_orders"] for call in service._process_label_for_order.call_args_list))
        service._retry_missing_guides.assert_called_once()


if __name__ == "__main__":
    unittest.main()
