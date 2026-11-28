"""Warehouse manifest: editable Excel, printable/fillable PDF and validated import."""
from datetime import date, datetime
from pathlib import Path
import os
import re
import unicodedata
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas
from models import valid_tracking_number

HEADERS = (
    "Día pedido", "Pedido", "Guía", "Paquetería", "Enviado",
    "Fecha envío", "Observaciones",
)


def _text(value):
    return "" if value is None else str(value).strip()


def _normal(value):
    return "".join(c for c in unicodedata.normalize("NFD", _text(value).lower()) if not unicodedata.combining(c))


def _day(value):
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    text = _text(value)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError("Usa fechas AAAA-MM-DD o una celda de fecha de Excel")
    return date.fromisoformat(text).isoformat()


def _read_sheet(path):
    path = Path(path)
    if path.suffix.lower() != ".xlsx" or path.stat().st_size > 1_000_000:
        raise ValueError("Elige un Excel .xlsx de hasta 1 MB")
    with ZipFile(path) as archive:
        if sum(item.file_size for item in archive.infolist()) > 20_000_000:
            raise ValueError("El Excel contiene demasiado contenido")
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        if "Manifiesto" not in workbook.sheetnames:
            raise ValueError("Falta la hoja Manifiesto; usa el archivo generado por Liverpool")
        sheet = workbook["Manifiesto"]
        if sheet.max_row > 1001 or sheet.max_column > 20:
            raise ValueError("El manifiesto admite hasta 1000 filas y 20 columnas")
        rows = list(sheet.iter_rows())
        headers = [_normal(cell.value) for cell in rows[0]]
        columns = []
        for name in HEADERS:
            matching = headers.count(_normal(name))
            if name == "Paquetería" and matching == 0:
                columns.append(None)
                continue
            if matching != 1:
                raise ValueError(f"Falta la columna única: {name}")
            columns.append(headers.index(_normal(name)))
        result = []
        for number, cells in enumerate(rows[1:], start=2):
            if not any(cell.value is not None for cell in cells):
                continue
            chosen = [cells[index] if index is not None else None for index in columns]
            if any(cell.data_type == "f" for cell in chosen):
                raise ValueError(f"Fila {number}: usa valores, no fórmulas")
            result.append((number, [cell.value for cell in chosen]))
        return result
    finally:
        workbook.close()


def read_manifest(path):
    result, seen, pending = [], set(), 0
    for number, values in _read_sheet(path):
        batch, order, guide, carrier, sent, shipped, note = values
        state = ("si" if sent else "no") if isinstance(sent, bool) else _normal(sent)
        if state in ("", "pendiente"):
            pending += 1
            continue
        try:
            if state not in ("si", "no", "x", "true", "false"):
                raise ValueError("Enviado debe ser Sí, No o Pendiente")
            if not isinstance(order, str) or not re.fullmatch(r"\d{1,80}", order):
                raise ValueError("Pedido debe conservarse como texto, incluidos los ceros iniciales")
            if not isinstance(guide, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{4,119}", guide) or not re.search(r"\d", guide):
                raise ValueError("Guía inválida")
            if guide in seen:
                raise ValueError("Guía duplicada")
            seen.add(guide)
            batch = _day(batch)
            is_sent = state in ("si", "x", "true")
            shipped_on = _day(shipped) if _text(shipped) else None
            if is_sent and (not shipped_on or shipped_on < batch or shipped_on > date.today().isoformat()):
                raise ValueError("Indica fecha real de envío entre el día del pedido y hoy")
            if not is_sent and shipped_on:
                raise ValueError("Un pedido no enviado debe tener la fecha de envío vacía")
            if len(_text(note)) > 500:
                raise ValueError("Observaciones admite hasta 500 caracteres")
            result.append(dict(batch_date=batch, order_id=order, tracking_number=guide,
                               carrier=_text(carrier), sent=is_sent, shipped_on=shipped_on,
                               note=_text(note)))
        except ValueError as error:
            raise ValueError(f"Fila {number}: {error}") from error
    if not result:
        raise ValueError("No hay guías confirmadas. Marca Sí o No y captura la fecha cuando corresponda")
    return {"rows": result, "pending": pending}


def generate_manifest(batch, folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    excel_path = folder / f"MANIFIESTO_{batch.date}.xlsx"
    pdf_path = folder / f"MANIFIESTO_{batch.date}.pdf"
    # An operator's edits are authoritative; merge new guides without resetting marks.
    saved = {}
    if excel_path.exists():
        for _, row in _read_sheet(excel_path):
            key = (_text(row[1]), _text(row[2]))
            if key in saved:
                raise ValueError("El manifiesto existente contiene guías duplicadas; revísalo antes de regenerar")
            saved[key] = row
    rows = []
    for order in batch.orders:
        shipments = [
            shipment for shipment in order.shipments
            if valid_tracking_number(shipment.tracking_number)
        ]
        guides = [shipment.tracking_number for shipment in shipments] or [""]
        carriers = {shipment.tracking_number: _text(shipment.carrier) for shipment in shipments}
        placeholder = saved.get((order.order_id, ""))
        if guides != [""] and placeholder and _normal(placeholder[4]) in ("", "pendiente") and not _text(placeholder[6]):
            saved.pop((order.order_id, ""))
        for guide in dict.fromkeys(guides):
            key = (order.order_id, guide)
            row = saved.pop(key, [batch.date, str(order.order_id), guide, "", "Pendiente", None, ""])
            if carriers.get(guide):
                row[3] = carriers[guide]
            rows.append(row)
    rows.extend(saved.values())
    if len(rows) > 1000:
        raise ValueError("El manifiesto admite hasta 1000 filas; divide el lote")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Manifiesto"
    sheet.append(HEADERS)
    for row in rows:
        sheet.append(row)
    widths = (16, 19, 34, 24, 18, 18, 56)
    for column, width in zip("ABCDEFG", widths):
        sheet.column_dimensions[column].width = width
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="17231E")
        cell.font = Font(name="Calibri", size=11, color="FFFFFF", bold=True)
    sheet.row_dimensions[1].height = 30
    for row in sheet.iter_rows(min_row=2):
        sheet.row_dimensions[row[0].row].height = 32
        for cell in row:
            cell.font = Font(name="Calibri", size=11, color="1756A9" if cell.column >= 4 else "17231E")
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.fill = PatternFill("solid", fgColor="F2F5F3" if cell.row % 2 == 0 else "FFFFFF")
            if isinstance(cell.value, str):
                cell.data_type = "s"
        for cell in (row[1], row[2]):
            cell.number_format = "@"
        for cell in (row[0], row[5]):
            cell.number_format = "yyyy-mm-dd"
    states = DataValidation(type="list", formula1='"Pendiente,Sí,No"', allow_blank=True)
    states.errorTitle, states.error = "Marca inválida", "Selecciona Pendiente, Sí o No"
    states.showErrorMessage, states.errorStyle = True, "stop"
    sheet.add_data_validation(states)
    states.add(f"D2:D{max(2, sheet.max_row)}")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "portrait"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_LETTER
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.print_title_rows = "1:1"
    sheet.print_options.horizontalCentered = True
    temporary = excel_path.with_name(excel_path.stem + ".tmp.xlsx")
    workbook.save(temporary)
    os.replace(temporary, excel_path)
    _write_pdf(rows, batch.date, pdf_path)
    return excel_path, pdf_path


def _write_pdf(rows, day, path):
    temporary = path.with_suffix(".tmp.pdf")
    page_width, page_height = letter
    pdf = canvas.Canvas(str(temporary), pagesize=letter)
    pdf.setTitle(f"Manifiesto de salidas · {day}")
    left, right = 36, page_width - 36
    widths = (68, 68, 114, 92, 48, 68, 82)
    positions = [left]
    for width in widths:
        positions.append(positions[-1]+width)

    def cell_lines(value, column):
        font = "Courier" if column == 2 else "Helvetica"
        width = widths[column]-12
        wrapped = []
        for line in simpleSplit(value, font, 9, width):
            part = ""
            for character in line:
                if part and stringWidth(part+character, font, 9) > width:
                    wrapped.append(part)
                    part = ""
                part += character
            wrapped.append(part)
        return wrapped

    def header():
        pdf.setFillColor(HexColor("#17231E"))
        pdf.setFont("Helvetica-Bold", 19)
        pdf.drawString(left, page_height-42, "Manifiesto de salidas")
        pdf.setFont("Helvetica", 10)
        pdf.drawString(left, page_height-62, f"Liverpool · Pedidos del {day} · {len(rows)} guías / registros")
        pdf.setFont("Helvetica", 8)
        pdf.drawString(left, page_height-80, "La marca confirma salida de almacén; no sustituye el escaneo ni el acuse de la paquetería.")
        pdf.setFillColor(HexColor("#17231E"))
        pdf.rect(left, page_height-113, right-left, 23, fill=1, stroke=0)
        pdf.setFillColor(white)
        pdf.setFont("Helvetica-Bold", 8)
        for x, label in zip(positions, HEADERS):
            pdf.drawString(x+6, page_height-105, label)
        return page_height-113

    def footer():
        pdf.setFillColor(HexColor("#56635C"))
        pdf.setFont("Helvetica", 8)
        pdf.drawString(left, 32, "Responsable / firma: __________________________________")
        pdf.drawRightString(right, 32, f"Página {pdf.getPageNumber()} · Carta vertical")

    y = header()
    for index, row in enumerate(rows):
        values = [_text(value) if not isinstance(value, (datetime,date)) else value.strftime("%Y-%m-%d") for value in row]
        lines = [cell_lines(value or ("Sin guía" if column == 2 else ""), column) for column,value in enumerate(values)]
        height = max(48, max(map(len, lines))*11+14)
        if y-height < 60:
            footer()
            pdf.showPage()
            y = header()
        pdf.setFillColor(HexColor("#F2F5F3") if index % 2 == 0 else white)
        pdf.rect(left, y-height, right-left, height, fill=1, stroke=0)
        pdf.setFillColor(HexColor("#17231E"))
        for column in range(len(HEADERS)):
            pdf.setFont("Courier" if column == 2 else "Helvetica", 9)
            if column == 4:
                checked = row[4] is True or _normal(row[4]) in ("si", "x", "true")
                pdf.acroForm.checkbox(name=f"enviado_{index}", tooltip=f"Enviado: pedido {values[1]}, guía {values[2]}",
                                      x=positions[column]+23, y=y-25, size=14, checked=checked,
                                      buttonStyle="check", borderWidth=1, forceBorder=True,
                                      fillColor=white, borderColor=HexColor("#56635C"), textColor=HexColor("#17231E"))
                pdf.setFont("Helvetica", 7.5)
                pdf.drawCentredString(positions[column]+25, y-38, "Sí" if checked else "No" if _normal(row[4]) in ("no", "false") else "Pendiente")
            else:
                for offset, line in enumerate(lines[column]):
                    pdf.drawString(positions[column]+6, y-17-offset*11, line)
        y -= height
    footer()
    pdf.save()
    os.replace(temporary, path)
