# viewmodel.py
import threading
from pathlib import Path
from typing import Dict, List, Callable, Optional

from email_delivery import send_print_emails_from_folder
from models import AppConfig, DayBatch, Order
from order_integrity import capture_lot, audit_lot
from services import LiverpoolService

# Rutas absolutas junto al script
AUTO_SAVE_PATH = str(Path(__file__).resolve().parent / "orders_auto_save.json")
_AUTO_SAVE_BACKUP = str(Path(__file__).resolve().parent / "orders_auto_save.bak.json")


class LiverpoolViewModel:
    def __init__(self, config: AppConfig):
        self.config = config
        self.days: Dict[str, DayBatch] = {}
        self._lot = None
        self._log_callback: Optional[Callable[[str], None]] = None
        self._progress_callback: Optional[Callable[[int, int, str], None]] = None
        self._cancel_event = threading.Event()

        self.service = LiverpoolService(
            config,
            log_callback=self._log_proxy,
            progress_callback=self._progress_proxy,
            cancel_event=self._cancel_event,
        )

    def _log_proxy(self, msg: str):
        if self._log_callback:
            self._log_callback(msg)

    def _progress_proxy(self, current: int, total: int, label: str = ""):
        if self._progress_callback:
            self._progress_callback(current, total, label)

    def set_log_callback(self, cb: Callable[[str], None]):
        self._log_callback = cb

    def set_progress_callback(self, cb: Callable[[int, int, str], None]):
        self._progress_callback = cb

    def request_cancel(self):
        self._cancel_event.set()

    def _reset_cancel(self):
        self._cancel_event.clear()

    def get_batch_stats(self, selected_dates: List[str]) -> dict:
        stats = {"ok": 0, "error": 0, "skipped": 0, "total": 0}
        for date in selected_dates:
            batch = self.days.get(date)
            if not batch:
                continue
            for order in batch.orders:
                stats["total"] += 1
                if order.status == "ok":
                    stats["ok"] += 1
                elif "error" in order.status:
                    stats["error"] += 1
                elif order.status == "skipped":
                    stats["skipped"] += 1
        return stats

    def _record_history(self, event_type: str, dates: List[str], stats: dict = None):
        try:
            from history import record
            record(event_type, dates, stats or {})
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────

    def scan_orders(self):
        self._reset_cancel()
        scanned = self.service.scan_orders()
        if self._cancel_event.is_set():
            raise RuntimeError("Escaneo cancelado; se conserva la lista anterior.")
        import json, shutil
        previous = Path(AUTO_SAVE_PATH)
        if previous.exists():
            try:
                saved = json.loads(previous.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                saved = {}
            if isinstance(saved, dict) and any(batch.get("orders") for batch in saved.values() if isinstance(batch, dict)):
                shutil.copy2(previous, _AUTO_SAVE_BACKUP)
        self.service.save_orders_to_json(scanned, AUTO_SAVE_PATH)
        self.days = scanned
        self._lot = None
        total = sum(len(b.orders) for b in self.days.values())
        self._record_history("scan", list(self.days.keys()), {"total": total})

    def _ensure_lot(self):
        if self._lot is None:
            self._lot = capture_lot(self.days, self.config.base_dir)
        return self._lot

    def validate_integrity(self, selected_dates, stage="complete"):
        report = audit_lot(self._ensure_lot(), self.days, selected_dates, self.config.base_dir, stage)
        self._log_proxy(f"[INTEGRIDAD] {report['complete']}/{report['total']} pedidos completos ({stage}). Reporte: {report['path']}")
        for entry in report["issues"]:
            self._log_proxy(f"[FALTANTE] {entry['date']} {entry['order']}: {entry['reason']}")
        if self._cancel_event.is_set() or report["issues"]:
            raise RuntimeError(f"Lote incompleto: {report['complete']}/{report['total']} pedidos correctos. Consulta Registro y {report['path']}")
        return report

    def get_dates_summary(self):
        return sorted(
            [(d, len(batch.orders)) for d, batch in self.days.items()],
            key=lambda x: x[0],
        )

    def process_details_dry_run(self, selected_dates: List[str]):
        self._reset_cancel()
        self._ensure_lot()
        try:
            self.service.process_details_dry_run(self.days, selected_dates)
        finally:
            self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
        self.validate_integrity(selected_dates, "details")
        stats = self.get_batch_stats(selected_dates)
        self._record_history("process_dry_run", selected_dates, stats)

    def process_missing_guides(self, excel_path: str) -> dict:
        self._reset_cancel()
        res = self.service.process_missing_guides_from_excel(Path(excel_path))
        date_str = res.get("date", "")
        self._record_history("check_missing_guides", [date_str] if date_str else [], {
            "total": res.get("total", 0),
            "ok": res.get("downloaded", 0),
            "still_missing": res.get("still_missing", 0),
        })
        return res

    def accept_and_download_labels(self, selected_dates: List[str]):
        if not self.days:
            raise RuntimeError("Primero ejecuta el escaneo de órdenes (Fase 1).")
        self._reset_cancel()
        self._ensure_lot()
        needs_details = any(
            order.status != "ok"
            or not order.items
            or any(
                item.qty <= 0
                or not item.screenshot_path
                or not item.screenshot_path.is_file()
                for item in order.items
            )
            for date in selected_dates
            for order in (self.days.get(date).orders if self.days.get(date) else [])
        )
        try:
            if needs_details:
                self._log_proxy(
                    "[FASE 2] Faltan detalles/capturas; procesando pedidos antes de aceptar..."
                )
                self.service.process_details_dry_run(self.days, selected_dates)
                self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
                self._log_proxy("[FASE 2] Detalles listos; iniciando aceptación y descarga...")
            self.service.accept_and_download_labels(self.days, selected_dates)
        finally:
            self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
            self._log_proxy(
                "[MANIFIESTO] Descarga terminada; regenerando números de guía y manifiesto..."
            )
            self.export_manifests(selected_dates)
        stats = self.get_batch_stats(selected_dates)
        self._record_history("accept_download", selected_dates, stats)
        self.validate_integrity(selected_dates, "complete")

    def download_labels(self, selected_dates: List[str]):
        if not self.days:
            raise RuntimeError("Primero carga la lista de pedidos guardada o ejecuta el escaneo.")
        self._reset_cancel()
        self._ensure_lot()
        try:
            self.service.accept_and_download_labels(self.days, selected_dates, accept_orders=False)
        finally:
            self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
        self._record_history("download_labels", selected_dates)
        self.validate_integrity(selected_dates, "guides")

    def upload_to_portal(self, selected_dates: List[str]) -> dict:
        if not self.days:
            raise RuntimeError("No hay pedidos cargados para enviar.")
        from portal_client import upload_batches
        return upload_batches(self.days, selected_dates)

    def sync_shipments(self, selected_dates: List[str]) -> dict:
        self._reset_cancel()
        result = self.service.sync_shipments(self.days, selected_dates)
        self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
        self._record_history("sync_shipments", selected_dates, result)
        self.export_manifests(selected_dates)
        return result

    def export_manifests(self, selected_dates: List[str]):
        from shipping_manifest import generate_manifest
        if not selected_dates or not any(self.days.get(day) for day in selected_dates):
            raise RuntimeError("Carga los pedidos y selecciona una fecha para generar el manifiesto")
        files = []
        for day in selected_dates:
            batch = self.days.get(day)
            if not batch:
                continue
            excel, pdf = generate_manifest(batch, self.config.base_dir / day)
            files.extend([str(excel), str(pdf)])
            self._log_proxy(f"[MANIFIESTO] Excel editable: {excel}")
            self._log_proxy(f"[MANIFIESTO] PDF con casillas: {pdf}")
        return files

    def upload_manifest(self, rows):
        from portal_client import upload_manifest_rows
        return upload_manifest_rows(rows)

    def merge_labels(self, selected_dates):
        self._ensure_lot()
        self.service.merge_labels_for_dates(self.days, selected_dates)
        self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
        self._record_history("merge_labels", selected_dates)

    def merge_days_pdfs(self, selected_dates: List[str]):
        output = self.service.merge_days_pdfs(selected_dates)
        self._record_history("merge_days_pdfs", selected_dates, {"output": str(output)})
        return output

    def send_print_files_and_copy_guides(self, selected_dates: List[str], *, validate=True) -> dict:
        self._ensure_lot()
        self.export_manifests(selected_dates)
        if validate:
            self.validate_integrity(selected_dates, "complete")
        result = self.service.send_print_files_and_copy_guides(selected_dates)
        if result.get("sent") != len(selected_dates) or result.get("copied") != len(selected_dates) or result.get("manifests_attached") != len(selected_dates):
            raise RuntimeError(f"Envío/copia incompletos: {result}")
        self._record_history("send_print_files", selected_dates, result)
        return result

    def send_print_files_from_folder(self, days, selected_dates: List[str]) -> dict:
        result = send_print_emails_from_folder(days, selected_dates, self.service.log)
        self._record_history("send_print_files", selected_dates, result)
        return result

    def scan_old_orders_5_days_ago(self):
        from datetime import datetime, timedelta
        self._reset_cancel()
        today = datetime.now()
        start_str = (today - timedelta(days=5)).strftime("%Y-%m-%d")
        end_str = (today - timedelta(days=1)).strftime("%Y-%m-%d")
        self.days = self.service.scan_orders_in_range(start_str, end_str)
        self._lot = None
        self._record_history("scan_old", list(self.days.keys()))
        return f"{start_str} al {end_str}"

    def process_old_orders_execution(self, selected_dates: List[str]):
        self._reset_cancel()
        try:
            self.service.process_old_orders_execution(self.days, selected_dates)
        finally:
            self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
        self.export_manifests(selected_dates)
        stats = self.get_batch_stats(selected_dates)
        self._record_history("process_old", selected_dates, stats)

    def save_orders_json(self, filepath: str):
        self.service.save_orders_to_json(self.days, filepath)

    def load_orders_json(self, filepath: str):
        self.days = self.service.load_orders_from_json(filepath)
        self._lot = None

    @staticmethod
    def _merge_order(existing: Order, incoming: Order) -> Order:
        """Merge two snapshots of one order, retaining the richest artifacts."""
        if not existing.url and incoming.url:
            existing.url = incoming.url
        if not existing.fecha_clave and incoming.fecha_clave:
            existing.fecha_clave = incoming.fecha_clave
        if not existing.fecha_texto and incoming.fecha_texto:
            existing.fecha_texto = incoming.fecha_texto
        if incoming.estado and existing.estado in ("", "pending"):
            existing.estado = incoming.estado

        by_item = {(item.title, item.sku_oferta, item.talla): item for item in existing.items}
        for item in incoming.items:
            key = (item.title, item.sku_oferta, item.talla)
            current = by_item.get(key)
            if current is None:
                existing.items.append(item)
                by_item[key] = item
            else:
                current.qty = max(current.qty, item.qty)
                if not current.screenshot_path and item.screenshot_path:
                    current.screenshot_path = item.screenshot_path

        by_tracking = {shipment.tracking_number: shipment for shipment in existing.shipments
                       if shipment.tracking_number}
        for shipment in incoming.shipments:
            if shipment.tracking_number not in by_tracking:
                existing.shipments.append(shipment)
                by_tracking[shipment.tracking_number] = shipment

        if existing.status != "ok" and incoming.status == "ok":
            existing.status = "ok"
        return existing

    def load_and_merge_orders_json(self, filepaths: List[str]):
        """Load multiple run snapshots and merge them by date and order ID."""
        merged: Dict[str, DayBatch] = {}
        for filepath in filepaths:
            loaded = self.service.load_orders_from_json(filepath)
            for date, batch in loaded.items():
                target = merged.setdefault(date, DayBatch(date))
                by_id = {order.order_id: order for order in target.orders if order.order_id}
                for order in batch.orders:
                    if not order.order_id:
                        continue
                    if order.order_id in by_id:
                        self._merge_order(by_id[order.order_id], order)
                    else:
                        target.orders.append(order)
                        by_id[order.order_id] = order
        self.days = merged
        self._lot = None
        return merged

    def reprocess_orders_json(self, selected_dates: List[str]):
        self._reset_cancel()
        try:
            self.service.reprocess_orders_execution(self.days, selected_dates)
        finally:
            self.service.save_orders_to_json(self.days, AUTO_SAVE_PATH)
        stats = self.get_batch_stats(selected_dates)
        self._record_history("reprocess", selected_dates, stats)
