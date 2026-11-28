from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from config import PENDING_TEXT
from models import AppConfig, DayBatch, Order
from services import _is_sent_status
from services import LiverpoolService


assert _is_sent_status("Enviado")
assert _is_sent_status("PEDIDO ENVIADO")
assert not _is_sent_status("Pendiente de envío")
assert not _is_sent_status("")

with TemporaryDirectory() as tmp:
    base_dir = Path(tmp)
    service = LiverpoolService(AppConfig(base_dir, base_dir, "Default"))
    service._accept_and_download_for_order = Mock()
    service._download_guide_only = Mock()
    driver = Mock()
    batch = DayBatch("2026-09-08", [
        Order("123", "https://example.com/123", "2026-09-08", "", "Aceptado")
    ])

    with patch("services.WebDriverWait") as wait:
        wait.return_value.until.return_value = True
        service._retry_missing_guides(batch, base_dir / batch.date, driver, accept_orders=False)

    service._accept_and_download_for_order.assert_not_called()
    service._download_guide_only.assert_called_once()

    service._init_driver = Mock(return_value=driver)
    with patch("services.WebDriverWait"):
        service.process_old_orders_execution({batch.date: DayBatch(batch.date)}, [batch.date])
    driver.quit.assert_called_once()


    for scan, args in (
        (service.scan_orders, ()),
        (service.scan_orders_in_range, (batch.date, batch.date)),
    ):
        order = Order("456", "https://example.com/456", batch.date, "", PENDING_TEXT)
        driver = Mock()
        service._init_driver = Mock(return_value=driver)
        with (
            patch.object(service, "_check_and_handle_login"),
            patch.object(service, "_set_page_size_250"),
            patch.object(service, "_collect_orders_from_table", side_effect=[[], [order]]) as collect,
            patch("services.WebDriverWait") as wait,
            patch("services.time.sleep"),
        ):
            next_button = wait.return_value.until.return_value
            next_button.is_enabled.side_effect = [True, False]

            assert scan(*args)[batch.date].orders == [order]
            assert collect.call_count == 2

        driver.quit.assert_called_once()

print("old orders filter: ok")
