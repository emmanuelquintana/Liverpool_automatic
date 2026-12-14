import json
import mimetypes
import os
import re
import shutil
import smtplib
import zlib
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from email.policy import SMTP
from itertools import chain
from pathlib import Path

from PyPDF2.errors import PdfReadError

from pdf_email_compression import smaller_pdf_versions


_ORDERS_PDF = "PEDIDOS_{}_print.pdf"
_MANIFEST_PDF = "MANIFIESTO_{}.pdf"
_EMAIL_PDF = re.compile(r"(?:PEDIDOS_(\d{4}-\d{2}-\d{2})_print|MANIFIESTO_(\d{4}-\d{2}-\d{2}))\.pdf", re.IGNORECASE)
_GMAIL_ATTACHMENT_LIMIT = 25_000_000


@dataclass(frozen=True)
class FolderEmailDay:
    attachments: tuple[Path, ...] = ()
    problem: str = ""


def scan_print_email_folder(folder):
    """Encuentra los PDF de correo en la carpeta elegida y sus subcarpetas."""
    folder = Path(folder).resolve(strict=True)
    files_by_date = {}

    def raise_walk_error(error):
        raise error

    for directory, _, filenames in os.walk(folder, onerror=raise_walk_error):
        for filename in filenames:
            match = _EMAIL_PDF.fullmatch(filename)
            if not match:
                continue
            day = match[1] or match[2]
            try:
                date.fromisoformat(day)
            except ValueError:
                continue
            path = Path(directory) / filename
            if path.is_file() and not path.is_symlink():
                files_by_date.setdefault(day, []).append(path)

    days = {}
    for day, paths in sorted(files_by_date.items(), reverse=True):
        orders = [path for path in paths if path.name.lower() == _ORDERS_PDF.format(day).lower()]
        manifests = [path for path in paths if path.name.lower() == _MANIFEST_PDF.format(day).lower()]
        if len(orders) > 1 or len(manifests) > 1:
            days[day] = FolderEmailDay(problem="Hay copias duplicadas. Elige una carpeta más específica.")
        elif not orders or not manifests:
            days[day] = FolderEmailDay(problem="Falta el PDF de pedidos." if not orders else "Falta el manifiesto PDF.")
        else:
            days[day] = FolderEmailDay(attachments=(orders[0], manifests[0]))
    return days


def send_print_emails_from_folder(days, selected_dates, log=print):
    if not selected_dates:
        raise ValueError("Selecciona al menos una fecha.")
    files = []
    for day in dict.fromkeys(selected_dates):
        selection = days.get(day)
        if not selection or selection.problem or len(selection.attachments) != 2:
            raise ValueError(f"La fecha {day} no tiene un PDF de pedidos y un manifiesto disponibles.")
        files.append((day, selection.attachments))
    return _send_print_emails(files, log)


def send_print_files_and_copy_guides(base_dir, selected_dates, log=print):
    if not selected_dates:
        raise ValueError("Selecciona al menos una fecha.")

    files = []
    missing = []
    for date in selected_dates:
        day_dir = Path(base_dir) / date
        print_pdf = day_dir / _ORDERS_PDF.format(date)
        guides_pdf = day_dir / f"GUIAS_{date}.pdf"
        manifest_pdf = day_dir / _MANIFEST_PDF.format(date)
        if not print_pdf.is_file():
            missing.append(str(print_pdf))
        if not guides_pdf.is_file():
            missing.append(str(guides_pdf))
        if not manifest_pdf.is_file():
            missing.append(str(manifest_pdf))
        files.append((date, print_pdf, guides_pdf, manifest_pdf))
    if missing:
        raise FileNotFoundError("Faltan archivos:\n" + "\n".join(missing))

    result = _send_print_emails(
        [(date, (print_pdf, manifest_pdf)) for date, print_pdf, _, manifest_pdf in files], log
    )
    print_dir = Path.home() / "Desktop" / "guias-shein" / "imprimir"
    print_dir.mkdir(parents=True, exist_ok=True)
    for date, _, guides_pdf, _ in files:
        shutil.copy2(guides_pdf, print_dir / guides_pdf.name)
        log(f"  [OK] Guías de {date} copiadas a imprimir.")
    return {**result, "copied": len(files)}


def _build_print_email(day, sender, recipients, label, description, attachments):
    message = EmailMessage(policy=SMTP)
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message["Subject"] = f"{label} Liverpool - {day}"
    message.set_content(f"Hola,\n\nAdjunto {description} de Liverpool del {day}.\n\nSaludos.")
    for name, data in attachments:
        mime_type, _ = mimetypes.guess_type(name)
        maintype, subtype = (mime_type or "application/octet-stream").split("/", 1)
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return message.as_bytes()


def _prepare_print_emails(day, sender, recipients, attachments, smtp_limit, log):
    if sum(len(data) for _, data in attachments) <= _GMAIL_ATTACHMENT_LIMIT:
        label = "Pedidos y manifiesto"
        combined = _build_print_email(day, sender, recipients, label, "el archivo de pedidos y el manifiesto PDF", attachments)
        if not smtp_limit or len(combined) <= smtp_limit:
            return [(label, combined)]

    orders, manifest = attachments
    messages = []
    for label, description, attachment in (
        ("Manifiesto", "el manifiesto PDF", manifest),
        ("Pedidos", "el PDF de pedidos", orders),
    ):
        name, original = attachment
        try:
            for data in chain((original,), smaller_pdf_versions(original)):
                if len(data) > _GMAIL_ATTACHMENT_LIMIT:
                    continue
                message = _build_print_email(day, sender, recipients, label, description, ((name, data),))
                if not smtp_limit or len(message) <= smtp_limit:
                    break
            else:
                raise ValueError(f"{name} sigue superando el límite de Gmail después de intentar comprimirlo.")
        except (PdfReadError, OSError, zlib.error) as error:
            raise ValueError(f"No se pudo comprimir {name} para enviarlo por correo.") from error
        if data is not original:
            log(f"  [PDF] {name} reducido de {len(original) / 1e6:.2f} a {len(data) / 1e6:.2f} MB para adjuntarlo.")
        messages.append((label, message))
    return messages


def _send_print_emails(files, log):
    gmail_config_path = Path(__file__).resolve().parent / "gmail.json"
    try:
        gmail_config = json.loads(gmail_config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"No se encontró el archivo de configuración: {gmail_config_path}") from exc
    password = gmail_config.get("app_password")
    if not password:
        raise RuntimeError(f"No se encontró 'app_password' en {gmail_config_path}.")

    sender = "quintanatorresjoseemmanuel1dm@gmail.com"
    recipients = ("cecilia.unipride@gmail.com", "almacenu4u@gmail.com")
    batches = [(day, [(path.name, path.read_bytes()) for path in attachments]) for day, attachments in files]

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login(sender, password.replace(" ", ""))
        size = smtp.esmtp_features.get("size", "").strip()
        smtp_limit = int(size) if size.isdecimal() else None
        messages = [
            (day, label, message)
            for day, attachments in batches
            for label, message in _prepare_print_emails(day, sender, recipients, attachments, smtp_limit, log)
        ]
        del batches
        for day, label, message in messages:
            smtp.sendmail(sender, recipients, message)
            log(f"  [OK] {label} del {day}: correo enviado.")

    return {
        "sent": len(messages),
        "manifests_attached": len(files),
        "recipients": recipients,
    }
