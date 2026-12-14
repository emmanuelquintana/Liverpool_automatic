"""Audit original order IDs and artifacts before reporting success."""
import hashlib
import json
import os
import re
from collections import Counter
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timezone
from PyPDF2 import PdfReader
from models import valid_tracking_number


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def pdf_pages(path):
    try:
        with Path(path).open("rb") as stream:
            reader = PdfReader(stream)
            # Algunas guías descargadas por el portal vienen marcadas como
            # cifradas aunque aceptan la contraseña vacía. PyPDF2 puede leer
            # sus páginas, pero `is_encrypted` por sí solo las hacía pasar
            # como inválidas y las excluía del PDF unificado.
            if reader.is_encrypted:
                try:
                    reader.decrypt("")
                except Exception:
                    pass
            return len(reader.pages)
    except Exception:
        return 0


def pdf_text(path):
    with Path(path).open("rb") as stream:
        return "\n".join(page.extract_text() or "" for page in PdfReader(stream).pages)


def pdf_fingerprints(path):
    with Path(path).open("rb") as stream:
        result = []
        for page in PdfReader(stream).pages:
            content = page.get_contents()
            data = content.get_data() if content is not None else b""
            result.append((str(page.mediabox), hashlib.sha256(data).hexdigest()))
        return result


def capture_lot(days, base_dir):
    entries, seen = {}, set()
    for date, batch in days.items():
        entries[date] = []
        for order in batch.orders:
            if not order.order_id or order.order_id in seen:
                raise RuntimeError(f"Pedido vacío o duplicado: {order.order_id}")
            seen.add(order.order_id)
            entries[date].append(order.order_id)
    lot = {"id": uuid4().hex, "created": datetime.now(timezone.utc).isoformat(), "dates": entries}
    atomic_json(Path(base_dir) / ".integridad" / lot["id"] / "original.json", lot)
    return lot


def audit_lot(lot, days, selected_dates, base_dir, stage="complete"):
    from services import _accepted_status
    from shipping_manifest import _read_sheet
    if stage not in ("details", "guides", "complete"):
        raise ValueError("Etapa de conciliación inválida")
    issues, bad, total, seen_guides, seen_files = [], set(), 0, {}, {}
    selected_dates = list(dict.fromkeys(selected_dates))

    def issue(date, oid, reason):
        issues.append(dict(date=date, order=oid, reason=reason))
        if oid:
            bad.add((date, oid))
        else:
            bad.update((date, order) for order in lot["dates"].get(date, []))

    for date in selected_dates:
        expected = lot["dates"].get(date, [])
        total += len(expected)
        if not expected:
            issue(date, "", "Fecha sin pedidos en el lote original")
            continue
        folder = Path(base_dir) / date
        batch = days.get(date)
        actual = batch.orders if batch else []
        counts = Counter(o.order_id for o in actual)
        lookup = {o.order_id: o for o in actual}
        for oid, count in counts.items():
            if oid not in expected or count != 1:
                issue(date, oid, "Pedido adicional o duplicado respecto al lote original")
        print_ids, manifest_pairs, fingerprints = Counter(), Counter(), []
        if stage in ("details", "complete"):
            try:
                content = pdf_text(folder / f"PEDIDOS_{date}_print.pdf")
                print_ids = Counter(re.findall(r"Pedido\s+n\.\s*([A-Za-z0-9-]+)", content))
            except Exception:
                issue(date, "", "PDF de pedidos ausente o inválido")
        if stage == "complete":
            try:
                manifest_pairs = Counter((str(row[1] or ""), str(row[2] or ""))
                                         for _, row in _read_sheet(folder / f"MANIFIESTO_{date}.xlsx"))
                manifest_text = re.sub(r"\s+", "", pdf_text(folder / f"MANIFIESTO_{date}.pdf"))
            except Exception:
                manifest_text = ""
                issue(date, "", "Manifiesto Excel/PDF ausente o inválido")
        for oid in expected:
            order = lookup.get(oid)
            if order is None:
                issue(date, oid, "Pedido original ausente de la lista actual")
                continue
            if stage in ("details", "complete"):
                if order.status != "ok" or not order.items or any(
                    item.qty <= 0 or not item.screenshot_path or not item.screenshot_path.is_file()
                    for item in order.items):
                    issue(date, oid, "Detalles, cantidades o imágenes incompletos")
                if print_ids[oid] != 1:
                    issue(date, oid, "El PDF de pedidos no contiene exactamente un encabezado de este pedido")
            if stage in ("guides", "complete"):
                tracking = {s.tracking_number for s in order.shipments if valid_tracking_number(s.tracking_number)}
                file = folder / "guias" / f"{oid}.pdf"
                if not pdf_pages(file):
                    issue(date, oid, "Guía PDF ausente, vacía o inválida")
                else:
                    try:
                        pages = pdf_fingerprints(file)
                        fingerprints.extend(pages)
                        digest = hashlib.sha256(file.read_bytes()).hexdigest()
                        if digest in seen_files:
                            other_date, other_id = seen_files[digest]
                            issue(date, oid, f"PDF idéntico al de {other_id}")
                            issue(other_date, other_id, f"PDF idéntico al de {oid}")
                        seen_files[digest] = (date, oid)
                        if tracking and len(pages) < len(tracking):
                            issue(date, oid, "Hay menos páginas de guía que números de rastreo")
                        if len(tracking) > 1:
                            label_text = re.sub(r"\s+", "", pdf_text(file))
                            if any(number not in label_text for number in tracking):
                                issue(date, oid, "No se pudo verificar cada rastreo en las guías múltiples; requiere revisión")
                    except Exception:
                        issue(date, oid, "No se pudo leer el contenido de la guía")
                if stage == "complete":
                    if not _accepted_status(order.estado):
                        issue(date, oid, "Aceptación no confirmada en Liverpool")
                    if not tracking:
                        issue(date, oid, "No se capturó el número de rastreo de Envío")
                    for number in tracking:
                        if manifest_pairs[(oid, number)] != 1 or number not in manifest_text:
                            issue(date, oid, f"Guía {number} ausente/duplicada en manifiesto")
                        if number in seen_guides and seen_guides[number] != (date, oid):
                            other_date, other_id = seen_guides[number]
                            issue(date, oid, f"Rastreo repetido: {number}")
                            issue(other_date, other_id, f"Rastreo repetido: {number}")
                        seen_guides[number] = (date, oid)
        if stage in ("details", "complete"):
            for oid in print_ids.keys() - set(expected):
                issue(date, oid, "Pedido ajeno al lote en PDF de pedidos")
        if stage in ("guides", "complete"):
            try:
                if not fingerprints or pdf_fingerprints(folder / f"GUIAS_{date}.pdf") != fingerprints:
                    raise ValueError("Guías distintas")
            except Exception:
                issue(date, "", "PDF unido no coincide con las guías individuales del lote")
        if stage == "complete":
            expected_pairs = {(oid, s.tracking_number) for oid in expected if oid in lookup
                              for s in lookup[oid].shipments if valid_tracking_number(s.tracking_number)}
            for oid, number in manifest_pairs.keys() - expected_pairs:
                issue(date, oid, f"Fila ajena al lote o sin rastreo en manifiesto: {number}")
    if not selected_dates:
        issue("", "", "No hay fechas seleccionadas")
    report = {"lot": lot["id"], "stage": stage, "total": total,
              "complete": total - sum((date, oid) in bad for date in selected_dates
                                     for oid in lot["dates"].get(date, [])),
              "issues": issues}
    path = Path(base_dir) / ".integridad" / lot["id"] / (stage + "-" + uuid4().hex + ".json")
    report["path"] = str(path)
    atomic_json(path, report)
    return report
