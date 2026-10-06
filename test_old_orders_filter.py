from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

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

print("old orders filter: ok")
