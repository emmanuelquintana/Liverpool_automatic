# services.py
import base64
import binascii
import os
import re
import time
import unicodedata
import io
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Lock
from typing import Dict, List, Callable, Optional
from uuid import uuid4

from PIL import Image  # Para convertir GIF a PDF
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import NoSuchElementException, TimeoutException, WebDriverException

from PyPDF2 import PdfMerger, PdfReader, PdfWriter

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from PIL import Image as PILImage
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from models import AppConfig, DayBatch, Order, OrderItem, ShipmentInfo, valid_tracking_number
from email_delivery import send_print_files_and_copy_guides
import json
import logging
from config import (
    LIVERPOOL_ORDERS_URL,
    PENDING_TEXT,
    TIMEOUT,
)

_WORKER_MARKERS = {1: "🔵", 2: "🟢", 3: "🟣"}


def _worker_marker(number: int) -> str:
    return _WORKER_MARKERS.get(number, "⚪")


def _normalize_status(value):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", str(value or ""))
                            if not unicodedata.combining(c)).casefold().split())


def _pending_status(value):
    return _normalize_status(PENDING_TEXT) in _normalize_status(value)


def _accepted_status(value):
    value = _normalize_status(value)
    return not _pending_status(value) and any(value == s or value.startswith(s + " ")
        for s in ("aceptado", "pedido aceptado", "pendiente de envio", "listo para envio",
                  "listo para enviar", "enviado", "pedido enviado", "entregado"))


def _is_sent_status(status: str) -> bool:
    return "enviado" in (status or "").casefold()


def _is_cancelled_status(status: str) -> bool:
    normalized = _normalize_status(status)
    return any(word in normalized for word in ("cancelado", "cancelada", "pedido cancelado"))

# Ruta base de este archivo
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JS_DIR = os.path.join(BASE_DIR, "js")

with open(os.path.join(JS_DIR, "detail_items.js"), "r", encoding="utf-8") as f:
    DETAIL_ITEMS_JS = f.read()

with open(os.path.join(JS_DIR, "item_capture_rect.js"), "r", encoding="utf-8") as f:
    ITEM_CAPTURE_RECT_JS = f.read()

DETAIL_ITEMS_JS = ITEM_CAPTURE_RECT_JS + "\n" + DETAIL_ITEMS_JS


class LiverpoolService:
    """
    Capa de servicios:
    - Controla Selenium
    - Escanea /orders
    - Procesa detalles (dry-run)
    - Genera Excel + PDF
    - Acepta pedidos y descarga etiquetas (Fase 2)
    """

    def __init__(
        self,
        config: AppConfig,
        log_callback: Optional[Callable[[str], None]] = None,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
        input_callback: Optional[Callable[[str, str, str], str]] = None,
        cancel_event=None,
    ):
        self.config = config
        self.log_callback = log_callback
        self.progress_callback = progress_callback
        self.input_callback = input_callback
        self.cancel_event = cancel_event

    # ---------- logging / progreso / cancelación ----------

    def log(self, msg: str):
        print(msg)
        logging.getLogger("liverpool").info(msg)
        if self.log_callback:
            self.log_callback(msg)

    def _notify_progress(self, current: int, total: int, label: str = ""):
        """Notifica el progreso al View si hay callback registrado."""
        if self.progress_callback:
            self.progress_callback(current, total, label)

    def _is_cancelled(self) -> bool:
        """Devuelve True si el usuario solicitó cancelar la operación."""
        return self.cancel_event is not None and self.cancel_event.is_set()

    @property
    def _timeout(self) -> int:
        """Timeout dinámico: se actualiza en vivo cuando el usuario cambia la config."""
        return self.config.timeout

    # ---------- Selenium driver ----------

    def _init_driver(self) -> webdriver.Edge:
        r"""
        Inicializa Edge usando un perfil exclusivo para la automatización.
        - Usa un user-data-dir propio (C:\EdgeProfiles\LiverpoolAuto)
        - Reutiliza sesión después de la primera vez.
        """
        options = webdriver.EdgeOptions()

        # carpeta exclusiva para este bot
        if self.config.edge_user_data_dir:
            options.add_argument(f"--user-data-dir={self.config.edge_user_data_dir}")
        options.add_argument("--start-maximized")
        # Restablecer también en modo normal: Edge guarda las preferencias del perfil.
        download_dir = self.config.download_dir or (Path.home() / "Downloads")
        download_dir.mkdir(parents=True, exist_ok=True)
        options.add_experimental_option("prefs", {
            "download.default_directory": str(download_dir.resolve()),
            "download.prompt_for_download": False,
            "plugins.always_open_pdf_externally": True,
        })

        if self.config.headless:
            options.add_argument("--headless=new")
            options.add_argument("--disable-gpu")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")

        # Intentar auto-detectar el driver con Selenium Manager (Selenium ≥ 4.6).
        # Si no funciona, caer al path fijo como fallback.
        FALLBACK_DRIVER = self.config.fallback_driver
        try:
            driver = webdriver.Edge(options=options)
            self.log("  [INFO] Edge driver detectado automáticamente por Selenium Manager.")
        except Exception:
            self.log(f"  [INFO] Usando driver fijo: {FALLBACK_DRIVER}")
            service = EdgeService(executable_path=FALLBACK_DRIVER)
            driver = webdriver.Edge(service=service, options=options)
        return driver

    def _set_page_size_250(self, driver: webdriver.Edge):
        """
        Intenta abrir el combo 'Resultados por página' y seleccionar 250.
        Usa el <div role="combobox" class="MuiTablePagination-select ...">.
        Si ya está en 250 o no lo encuentra, sólo registra un warning.
        """
        try:
            wait = WebDriverWait(driver, 10)

            combo = wait.until(
                EC.presence_of_element_located(
                    (
                        By.XPATH,
                        "//div[@role='combobox' and contains(@class,'MuiTablePagination-select')]",
                    )
                )
            )

            current = combo.text.strip()
            if current == "250":
                self.log("Resultados por página ya está en 250.")
                return

            # Abrir el desplegable
            wait.until(
                EC.element_to_be_clickable(
                    (
                        By.XPATH,
                        "//div[@role='combobox' and contains(@class,'MuiTablePagination-select')]",
                    )
                )
            ).click()

            # Seleccionar la opción 250
            opt_250 = wait.until(
                EC.element_to_be_clickable(
                    (
                        By.XPATH,
                        "//li[@role='option' and normalize-space(.)='250']",
                    )
                )
            )
            opt_250.click()
            time.sleep(2)
            self.log("Se seleccionó '250' resultados por página.")
        except Exception as e:
            self.log(f"[WARN] No se pudo forzar 250 por página: {e}")

    # ---------- utilidades de interacción ----------

    def request_user_input(self, label: str, placeholder: str = "", input_type: str = "text") -> str:
        """Pausa la ejecución y solicita una entrada al usuario vía callback (web/gui)."""
        if self.input_callback:
            return self.input_callback(label, placeholder, input_type)
        return ""

    def _check_and_handle_login(self, driver: webdriver.Edge):
        """Detecta si estamos en la página de login y solicita credenciales si es necesario."""
        try:
            # Espera breve para ver si redirige
            time.sleep(2)

            # Selectores comunes de login en Liverpool Marketplace
            email_fields = driver.find_elements(By.NAME, "email") or driver.find_elements(By.ID, "email")
            if email_fields:
                self.log("[INTERACTIVE] Se detectó página de inicio de sesión.")
                email = self.request_user_input("Correo electrónico de Liverpool", "usuario@ejemplo.com")
                password = self.request_user_input("Contraseña", "", "password")

                # Ingresar datos
                email_fields[0].send_keys(email)
                pass_fields = driver.find_elements(By.NAME, "password") or driver.find_elements(By.ID, "password")
                if pass_fields:
                    pass_fields[0].send_keys(password)

                submit_btns = driver.find_elements(By.XPATH, "//button[@type='submit']")
                if submit_btns:
                    submit_btns[0].click()

                # Check for MFA (OTP)
                time.sleep(5)
                mfa_field = driver.find_elements(By.NAME, "otp") or driver.find_elements(By.ID, "otp") or driver.find_elements(By.XPATH, "//input[contains(@id,'verification')]")
                if mfa_field:
                    otp = self.request_user_input("Código de Verificación (MFA)", "123456")
                    mfa_field[0].send_keys(otp)
                    submit_btns = driver.find_elements(By.XPATH, "//button[@type='submit']")
                    if submit_btns:
                        submit_btns[0].click()
                    time.sleep(5)
        except Exception as e:
            self.log(f"[WARN] Error en el flujo de login interactivo: {e}")

    # ---------- utilidades ----------

    def _parse_fecha_clave(self, fecha_texto: str) -> str:
        """
        Recibe algo como '17/11/2025 - 11:36 PM' y devuelve '2025-11-17'
        """
        if not fecha_texto:
            return ""
        parte_fecha = fecha_texto.split("-")[0].strip()
        m = re.search(r"(\d{1,2})\/(\d{1,2})\/(\d{4})", parte_fecha)
        if not m:
            return ""
        d, mth, y = m.groups()
        d = d.zfill(2)
        mth = mth.zfill(2)
        return f"{y}-{mth}-{d}"

    def _collect_orders_from_table(self, driver: webdriver.Edge) -> List[Order]:
        """
        Lee la tabla de la página actual de /orders
        y devuelve una lista de Order (sin items).
        """
        orders: List[Order] = []
        rows = driver.find_elements(
            By.XPATH,
            "//table//tbody//tr[not(td[@id='row-cell-5' and normalize-space(.)='Fulfillment'])]",
        )

        for row in rows:
            try:
                link = row.find_element(By.XPATH, './/a[contains(@href,"/orders/detail/")]')
            except Exception:
                continue

            order_id = link.text.strip()
            url = link.get_attribute("href")

            tds = row.find_elements(By.TAG_NAME, "td")
            fecha_texto = ""
            for td in tds:
                txt = td.text.strip()
                if re.search(r"\d{1,2}\/\d{1,2}\/\d{4}", txt):
                    fecha_texto = txt
                    break

            fecha_clave = self._parse_fecha_clave(fecha_texto)

            chips = row.find_elements(By.XPATH, ".//*[contains(@class,'MuiChip-label')]")
            spans = row.find_elements(By.TAG_NAME, "span")
            candidates = [el.text.strip() for el in chips + spans + tds if el.text.strip()]
            # Cancelado tiene prioridad: algunas filas conservan textos de estados
            # anteriores y no deben entrar al lote aunque también aparezca pendiente.
            estado = next((txt for txt in candidates if _is_cancelled_status(txt)), "")
            if not estado:
                estado = next((txt for txt in candidates if _pending_status(txt)), "")
            if not estado:
                estado = next((txt for txt in candidates if any(
                    word in _normalize_status(txt) for word in
                    ("pendiente", "entregado", "listo", "enviado", "aceptado",
                     "cancelado", "rechazado", "devuelto", "reembolsado", "en preparacion", "en transito")
                )), "")

            orders.append(
                Order(
                    order_id=order_id,
                    url=url,
                    fecha_clave=fecha_clave,
                    fecha_texto=fecha_texto,
                    estado=estado,
                )
            )
        return orders

    # ---------- ESCANEO /orders ----------

    @staticmethod
    def _orders_page_marker(driver):
        try:
            rows = list(driver.find_elements(By.XPATH, "//table//tbody//tr"))
        except TypeError:
            return ()
        marker = []
        for row in rows[:3]:
            try:
                link = row.find_element(By.XPATH, './/a[contains(@href,"/orders/detail/")]')
                marker.append((link.text.strip(), link.get_attribute("href")))
            except Exception:
                continue
        return tuple(marker)

    def _wait_for_orders_page(self, driver, previous_marker=None):
        """Wait for the table rows of the requested page, not a transient empty render."""
        def loaded(browser):
            marker = self._orders_page_marker(browser)
            return marker if marker and marker != previous_marker else False

        return WebDriverWait(driver, max(10, self._timeout), poll_frequency=0.25).until(
            loaded, message="La tabla de pedidos no terminó de cargar."
        )

    def scan_orders(self) -> Dict[str, DayBatch]:
        """
        Escanea /orders hasta que una página con pedidos fuera de Fulfillment
        no tenga ninguno en 'Pendiente de aceptación'.
        Devuelve dict[fecha -> DayBatch] solo con pendientes.
        """
        days: Dict[str, DayBatch] = {}
        self.log("Iniciando escaneo de órdenes (Fase 1, sin aceptar)...")

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)

        try:
            driver.get(LIVERPOOL_ORDERS_URL)
            self._check_and_handle_login(driver)
            wait.until(EC.presence_of_element_located((By.TAG_NAME, "table")))

            # Intentar fijar 250 por página
            self._set_page_size_250(driver)
            self._wait_for_orders_page(driver)

            page_index = 1
            seen_ids: set = set()  # Evita duplicados entre páginas
            while True:
                self.log(f"Escaneando página {page_index}...")

                orders_page = self._collect_orders_from_table(driver)

                if self._is_cancelled():
                    raise RuntimeError("Escaneo cancelado; se conserva la lista anterior.")
                if any(not o.order_id or not o.fecha_clave or not o.estado for o in orders_page):
                    raise RuntimeError(f"Página {page_index}: datos incompletos; no se reemplazará la lista anterior.")
                page_has_pending = False
                for o in orders_page:
                    if _is_cancelled_status(o.estado):
                        self.log(f"Pedido {o.order_id} ignorado por estado cancelado.")
                        continue
                    if _pending_status(o.estado):
                        page_has_pending = True
                        if not o.fecha_clave:
                            continue
                        if o.order_id in seen_ids:
                            continue
                        seen_ids.add(o.order_id)
                        if o.fecha_clave not in days:
                            days[o.fecha_clave] = DayBatch(date=o.fecha_clave)
                        days[o.fecha_clave].orders.append(o)

                self.log(
                    f"Página {page_index}: {len(orders_page)} pedidos, "
                    f"{'con' if page_has_pending else 'sin'} pendientes de aceptación."
                )

                if orders_page and not page_has_pending:
                    self.log(
                        "Se encontró una página sin 'Pendiente de aceptación'. "
                        "Se detiene el paginado."
                    )
                    break

                # ---------- siguiente página ----------
                try:
                    wait_page = WebDriverWait(driver, 10)
                    previous_marker = self._orders_page_marker(driver)

                    next_btn = wait_page.until(
                        EC.presence_of_element_located(
                            (By.XPATH, '//button[@aria-label="next page"]')
                        )
                    )

                    if not next_btn.is_enabled():
                        self.log("Botón 'siguiente' deshabilitado. Fin del paginado.")
                        break

                    driver.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'});", next_btn
                    )
                    wait_page.until(
                        EC.element_to_be_clickable(
                            (By.XPATH, '//button[@aria-label="next page"]')
                        )
                    )
                    driver.execute_script("arguments[0].click();", next_btn)
                    self._wait_for_orders_page(driver, previous_marker)
                    page_index += 1

                except Exception as e:
                    raise RuntimeError(f"No se pudo verificar el paginado en página {page_index}; escaneo incompleto.") from e
                # -------------------------------------

            total_pend = sum(len(batch.orders) for batch in days.values())
            self.log(
                f"Escaneo completado. Fechas con pendientes: {len(days)}, "
                f"total pedidos pendientes: {total_pend}"
            )
            return days

        finally:
            driver.quit()

    def scan_orders_in_range(self, start_date_str: str, end_date_str: str) -> Dict[str, DayBatch]:
        """
        Escanea /orders buscando pedidos dentro del RANGO [start_date_str, end_date_str] (inclusive).
        Se detiene AL MOMENTO de encontrar una fecha MENOR a start_date_str (asumiendo orden descendente).
        """
        days: Dict[str, DayBatch] = {}
        self.log(f"Iniciando escaneo de rango: {start_date_str} al {end_date_str}")

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)

        try:
            driver.get(LIVERPOOL_ORDERS_URL)
            self._check_and_handle_login(driver)
            wait.until(EC.presence_of_element_located((By.TAG_NAME, "table")))
            self._set_page_size_250(driver)

            page_index = 1
            stop_scan = False
            seen_ids: set = set()  # Evita duplicados entre páginas

            # Limite de seguridad alto por si acaso
            MAX_PAGES = 50 

            while page_index <= MAX_PAGES and not stop_scan:
                self.log(f"Escaneando página {page_index} (Rango {start_date_str} - {end_date_str})...")
                orders_page = self._collect_orders_from_table(driver)
                

                for o in orders_page:
                    if not o.fecha_clave:
                        continue
                    if _is_cancelled_status(o.estado):
                        self.log(f"Pedido {o.order_id} ignorado por estado cancelado.")
                        continue
                    
                    # 1. Si fecha < start_date -> Ya nos pasamos, son muy viejos viajos. FIN.
                    if o.fecha_clave < start_date_str:
                        self.log(f"Fecha encontrada {o.fecha_clave} es menor al inicio del rango {start_date_str}. Deteniendo escaneo.")
                        stop_scan = True
                        break

                    # 2. Si fecha > end_date -> Es más nuevo de lo que queremos. Ignorar.
                    if o.fecha_clave > end_date_str:
                        continue

                    # 3. Si está en rango -> Guardar
                    if start_date_str <= o.fecha_clave <= end_date_str:
                        if _is_sent_status(o.estado):
                            self.log(f"Pedido {o.order_id} ignorado porque su estado es '{o.estado}'.")
                            continue
                        if o.order_id in seen_ids:
                            continue
                        seen_ids.add(o.order_id)
                        if o.fecha_clave not in days:
                            days[o.fecha_clave] = DayBatch(date=o.fecha_clave)
                        days[o.fecha_clave].orders.append(o)
                
                if stop_scan:
                    break

                # Siguiente página
                try:
                    wait_page = WebDriverWait(driver, 5)
                    next_btn = wait_page.until(
                        EC.presence_of_element_located(
                            (By.XPATH, '//button[@aria-label="next page"]')
                        )
                    )
                    if not next_btn.is_enabled():
                        self.log("Botón Siguiente deshabilitado.")
                        break
                    
                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", next_btn)
                    wait_page.until(EC.element_to_be_clickable((By.XPATH, '//button[@aria-label="next page"]')))
                    driver.execute_script("arguments[0].click();", next_btn)
                    time.sleep(2)
                    page_index += 1
                except Exception:
                    self.log("Fin de paginación o error al avanzar página.")
                    break

            total_orders = sum(len(b.orders) for b in days.values())
            self.log(f"Escaneo de rango completado. Encontrados {total_orders} pedidos en {len(days)} fechas dentro del rango.")
            return days

        finally:
            driver.quit()

    # ---------- DETALLES (dry-run) ----------

    def _get_order_id_from_detail(self, driver: webdriver.Edge) -> str:
        try:
            h4 = driver.find_element(
                By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]"
            )
            txt = h4.text.strip()
            m = re.search(r"(\d{6,})", txt)
            return m.group(1) if m else ""
        except Exception:
            return ""

    def _wait_for_expected_detail(self, driver, wait, expected_order_id: str):
        """Espera a que la SPA termine de reemplazar el detalle anterior."""
        wait.until(
            EC.presence_of_element_located(
                (By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
            )
        )
        try:
            wait.until(
                lambda browser: self._get_order_id_from_detail(browser) == expected_order_id,
                message=f"El detalle no cargó el pedido esperado {expected_order_id}",
            )
        except TimeoutException as error:
            actual_order_id = self._get_order_id_from_detail(driver)
            try:
                current_url = driver.current_url
            except Exception:
                current_url = "desconocida"
            raise RuntimeError(
                f"ID de detalle incorrecto para {expected_order_id}; "
                f"se observó {actual_order_id or '<vacío>'}; URL={current_url}"
            ) from error
        self.log(
            f"  [TRACE DETALLE] ID confirmado: esperado={expected_order_id}, "
            f"real={self._get_order_id_from_detail(driver)}"
        )

    @staticmethod
    def _items_signature(items: List[OrderItem]):
        return tuple((item.title, item.qty, item.sku_oferta, item.talla) for item in items)

    def _wait_for_stable_detail(self, driver, expected_order_id: str, timeout: int):
        """Wait until the real ID and the item payload are present and stable."""
        previous = None
        stable_since = None

        def ready(browser):
            nonlocal previous, stable_since
            actual_id = self._get_order_id_from_detail(browser)
            if actual_id != expected_order_id:
                previous = None
                stable_since = None
                return False
            try:
                raw_items = browser.execute_script(DETAIL_ITEMS_JS) or []
                items = self._items_from_raw(raw_items)
            except Exception:
                previous = None
                stable_since = None
                return False
            if not items or any(item.qty <= 0 for item in items):
                previous = None
                stable_since = None
                return False
            signature = self._items_signature(items)
            now = time.monotonic()
            if signature != previous:
                previous, stable_since = signature, now
                return False
            return items if stable_since is not None and now - stable_since >= 0.8 else False

        return WebDriverWait(driver, timeout, poll_frequency=0.2).until(
            ready, message=f"El detalle de {expected_order_id} no cargó un ID y artículos estables."
        )

    @staticmethod
    def _items_from_raw(raw_items) -> List[OrderItem]:
        items: List[OrderItem] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            title = (raw.get("title") or "").strip()
            if not title:
                continue
            try:
                qty = int(raw.get("qtyNumber") or 1)
            except Exception:
                qty = 0
            items.append(OrderItem(
                title=title,
                qty=qty,
                sku_oferta=(raw.get("skuOferta") or "").strip(),
                talla=(raw.get("talla") or "").strip(),
            ))
        return items

    def _is_order_pending(self, driver: webdriver.Edge) -> bool:
        """
        Verifica si en el detalle del pedido sigue apareciendo el estado
        'Pendiente de aceptación' usando el chip que muestras en el HTML.
        """
        try:
            driver.implicitly_wait(0)
            elem = driver.find_element(
                By.XPATH,
                "//span[contains(@class,'MuiChip-label') and "
                "contains(normalize-space(.),'Pendiente de aceptación')]",
            )
            return elem is not None
        except NoSuchElementException:
            return False
        finally:
            driver.implicitly_wait(0)

    def _get_items_from_detail(self, driver: webdriver.Edge) -> List[OrderItem]:
        """
        Espera y obtiene los artículos visibles del detalle de Liverpool.
        """
        raw_items = WebDriverWait(driver, self._timeout).until(
            lambda browser: browser.execute_script(DETAIL_ITEMS_JS),
            message="No se encontraron artículos visibles en el detalle.",
        )
        self.log(f"  [DEBUG] JS devolvió {len(raw_items)} ítems.")

        return self._items_from_raw(raw_items)

    def _take_item_screenshots(self, driver: webdriver.Edge, order: Order, day_dir: Path):
        """
        Toma un screenshot recortado por ítem:
        - Incluye imagen, título y bloque 'Detalle del producto'.
        """
        if not order.items:
            return

        order_dir = day_dir / order.order_id
        order_dir.mkdir(parents=True, exist_ok=True)

        for item_idx, item in enumerate(order.items):
            img_path = order_dir / f"{order.order_id}_item{item_idx + 1}.png"
            if item.screenshot_path and item.screenshot_path.is_file():
                continue
            ok = take_item_screenshot(
                driver, item_idx, str(img_path), logger=self.log, expected_title=item.title,
            )
            if not ok:
                self.log(
                    f"    [ERROR] Screenshot item {item_idx + 1} "
                    f"en pedido {order.order_id}"
                )
                continue

            # Una imagen por ítem; se reutiliza para las unidades (qty)
            item.screenshot_path = img_path

    def _capture_order_details_with_retries(self, driver, order: Order, day_dir: Path, attempts: int = 3):
        """Capture a complete order, retrying late-rendered details without losing successes."""
        last_error = None
        for attempt in range(attempts):
            if self._is_cancelled():
                raise RuntimeError("Operación cancelada por el usuario.")
            try:
                previous_items = {
                    (item.title, item.qty, item.sku_oferta, item.talla): item.screenshot_path
                    for item in order.items
                    if item.screenshot_path and item.screenshot_path.is_file()
                }
                fresh_items = self._wait_for_stable_detail(driver, order.order_id, max(10, self._timeout))
                for item in fresh_items:
                    key = (item.title, item.qty, item.sku_oferta, item.talla)
                    if key in previous_items:
                        item.screenshot_path = previous_items[key]
                order.items = fresh_items
                if not self._is_order_pending(driver):
                    raise RuntimeError("el pedido ya no está pendiente de aceptación")
                self._take_item_screenshots(driver, order, day_dir)
                complete = bool(order.items) and all(
                    item.qty > 0 and item.screenshot_path and item.screenshot_path.is_file()
                    for item in order.items
                )
                if complete:
                    return True
                last_error = RuntimeError("faltan artículos o capturas válidas")
            except Exception as error:
                last_error = error
            if attempt + 1 < attempts:
                delay = 2 ** attempt
                self.log(f"  [RETRY] Detalle/capturas incompletos para {order.order_id}; reintento en {delay}s.")
                time.sleep(delay)
                driver.get(order.url)
                WebDriverWait(driver, max(10, self._timeout)).until(
                    EC.presence_of_element_located(
                        (By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
                    )
                )
        if last_error:
            raise last_error
        return False

    def process_details_dry_run(self, days: Dict[str, DayBatch], selected_dates: List[str]):
        """
        Visita el detalle de cada pedido de las fechas seleccionadas.
        - NO hace clic en 'Aceptar'
        - NO entra a Documentos
        - NO descarga guías
        Solo lee info y toma screenshots por ítem, y genera archivos por día.
        """
        if not selected_dates:
            self.log("No hay fechas seleccionadas.")
            return

        total_selected = sum(
            len(days.get(date).orders) for date in selected_dates if days.get(date)
        )
        if total_selected > 10:
            return self._process_details_parallel(days, selected_dates, total_selected)

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)

        try:
            for date in selected_dates:
                batch = days.get(date)
                if not batch:
                    continue

                self.log(f"\n=== Procesando detalles (dry-run) para el día {date} ===")

                day_dir = self.config.base_dir / date
                day_dir.mkdir(parents=True, exist_ok=True)

                total_orders = len(batch.orders)

                for idx, order in enumerate(batch.orders, start=1):
                    if self._is_cancelled():
                        self.log("  [INFO] Operación cancelada por el usuario.")
                        return
                    self._notify_progress(idx, total_orders, f"Pedido {order.order_id}")
                    self.log(f"[{date}] Pedido {order.order_id} ({idx}/{total_orders})")
                    try:
                        # Ir al detalle del pedido
                        driver.get(order.url)
                        self._check_and_handle_login(driver)
                        self._wait_for_expected_detail(driver, wait, order.order_id)
                        self._capture_order_details_with_retries(driver, order, day_dir)
                        order.status = "ok"

                    except Exception as e:
                        self.log(f"  [ERROR] Procesando pedido {order.order_id}: {e}")
                        order.status = "error_incomplete_details"

                # Generar archivos (Excel + PDF) para este día
                self._generate_outputs_for_day(batch, day_dir)

        finally:
            driver.quit()

    def _process_details_parallel(self, days, selected_dates, total_orders):
        """Procesa capturas con hasta tres sesiones aisladas de Edge."""
        jobs = Queue()
        for date in selected_dates:
            for order in days.get(date, DayBatch(date)).orders:
                jobs.put((date, order))

        worker_count = min(3, total_orders)
        download_root = self.config.base_dir / ".parallel-details" / uuid4().hex
        startup_lock, progress_lock = Lock(), Lock()
        completed = 0
        self.log(
            f"[PARALELO DETALLES] {total_orders} pedidos: "
            f"se usarán {worker_count} navegadores."
        )

        def run_worker(number):
            nonlocal completed
            profile = self.config.edge_user_data_dir
            if profile and number > 1:
                profile = Path(str(profile) + f"-details-worker-{number}")
            worker = LiverpoolService(
                replace(self.config, edge_user_data_dir=profile,
                        download_dir=download_root / f"browser-{number}"),
                input_callback=self.input_callback, cancel_event=self.cancel_event,
            )
            worker.log = lambda message: self.log(
                f"[Detalles {_worker_marker(number)} navegador {number}] {message}"
            )
            driver = None
            try:
                with startup_lock:
                    if self._is_cancelled() or jobs.empty():
                        return
                    driver = worker._init_driver()
                    date, first_order = jobs.queue[0]
                    driver.get(first_order.url)
                    worker._check_and_handle_login(driver)
                    WebDriverWait(driver, worker._timeout).until(
                        EC.presence_of_element_located(
                            (By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
                        )
                    )

                wait = WebDriverWait(driver, worker._timeout)
                while not worker._is_cancelled():
                    try:
                        date, order = jobs.get_nowait()
                    except Empty:
                        break
                    day_dir = self.config.base_dir / date
                    day_dir.mkdir(parents=True, exist_ok=True)
                    worker.log(f"[{date}] Procesando detalle {order.order_id}")
                    try:
                        driver.get(order.url)
                        worker._wait_for_expected_detail(driver, wait, order.order_id)
                        worker._capture_order_details_with_retries(driver, order, day_dir)
                        order.status = "ok"
                    except Exception as error:
                        order.status = "error_incomplete_details"
                        worker.log(f"  [ERROR] Detalle {order.order_id}: {error}")
                    finally:
                        with progress_lock:
                            completed += 1
                            self._notify_progress(completed, total_orders, f"Navegador {number}: {order.order_id}")
            finally:
                if driver is not None:
                    worker._cleanup_driver(driver)

        errors = []
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(run_worker, number) for number in range(1, worker_count + 1)]
            for future in futures:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
                    self.log(f"[WARN PARALELO DETALLES] Un navegador falló: {error}")

        for date in selected_dates:
            batch = days.get(date)
            if batch:
                self._generate_outputs_for_day(batch, self.config.base_dir / date)
        if not self._is_cancelled() and (not jobs.empty() or completed < total_orders):
            raise RuntimeError(
                f"Quedaron {total_orders - completed} pedidos sin procesar en detalles."
            ) from (errors[0] if errors else None)

    # ---------- FASE 2: Aceptar pedidos + descargar etiquetas ----------

    def accept_and_download_labels(
        self,
        days: Dict[str, DayBatch],
        selected_dates: List[str],
        accept_orders: bool = True,
    ):
        """
        Fase 2:
        - Para cada pedido de las fechas seleccionadas:
          * Abre el detalle del pedido
          * Si existe botón 'Aceptar', lo pulsa (y confirma si aplica)
          * Espera ~20s
          * Abre pestaña 'Documentos'
          * Descarga la 'Etiqueta de Envío'
          * Mueve el PDF a <base>/<fecha>/guias/<order_id>.pdf
        - Al final, une todas las guías del día en un solo PDF GUIAS_<fecha>.pdf
        Con accept_orders=False, entra directo a Documentos sin buscar aceptación.
        """
        if not selected_dates:
            self.log("No hay fechas seleccionadas para Fase 2.")
            return

        if accept_orders:
            selected_orders = [
                order for date in selected_dates
                for order in (days.get(date).orders if days.get(date) else [])
            ]
            ids = [order.order_id for order in selected_orders]
            if any(not order_id for order_id in ids) or len(ids) != len(set(ids)):
                raise RuntimeError("Hay pedidos con ID vacío o duplicado; no se puede aceptar.")
            incomplete = [
                order.order_id
                for order in selected_orders
                if not order.order_id or order.status != "ok" or not order.items or any(
                    item.qty <= 0 or not item.screenshot_path or not item.screenshot_path.is_file()
                    for item in order.items
                )
            ]
            if incomplete:
                raise RuntimeError(
                    "No se puede aceptar: faltan detalles o capturas válidas para "
                    + ", ".join(incomplete)
                )

        total = sum(len(days[date].orders) for date in selected_dates if date in days)
        if total > 10:
            return self._process_labels_parallel(days, selected_dates, accept_orders)

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)

        # Carpeta donde Edge deja las descargas
        download_dir = self.config.download_dir or (Path.home() / "Downloads")
        download_dir.mkdir(parents=True, exist_ok=True)

        try:
            for date in selected_dates:
                batch = days.get(date)
                if not batch:
                    continue

                action = "Aceptar + descargar" if accept_orders else "Solo descargar"
                self.log(f"\n=== Fase 2: {action} etiquetas para el día {date} ===")

                day_dir = self.config.base_dir / date
                day_dir.mkdir(parents=True, exist_ok=True)

                total_orders = len(batch.orders)

                for idx, order in enumerate(batch.orders, start=1):
                    if self._is_cancelled():
                        self.log("  [INFO] Operación cancelada por el usuario.")
                        return
                    action = "Aceptando" if accept_orders else "Descargando"
                    self._notify_progress(idx, total_orders, f"{action} {order.order_id}")
                    self.log(f"[{date}] (F2) Pedido {order.order_id} ({idx}/{total_orders})")
                    try:
                        self._process_label_for_order(
                            driver, wait, order, day_dir, download_dir, accept_orders)
                    except Exception as e:
                        self.log(f"  [ERROR F2] Pedido {order.order_id}: {e}")

                # Reintentar guías faltantes (1 vez)
                self._retry_missing_guides(batch, day_dir, driver, accept_orders=accept_orders)

                # Unir todas las guías de este día en un solo PDF (usando el orden de batch.orders)
                self._merge_labels_for_day(batch, day_dir, phase_label="F2")

        finally:
            self._cleanup_driver(driver)

    def _process_label_for_order(self, driver, wait, order, day_dir, download_dir, accept_orders):
        if accept_orders:
            self._accept_and_download_for_order(
                driver=driver, wait=wait, order=order,
                day_dir=day_dir, download_dir=download_dir)
        else:
            driver.get(order.url)
            wait.until(EC.presence_of_element_located(
                (By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
            ))
            self._download_guide_only(
                driver=driver, wait=wait, order=order,
                day_dir=day_dir, download_dir=download_dir)

    def _process_labels_parallel(self, days, selected_dates, accept_orders):
        jobs = Queue()
        seen = set()
        for date in selected_dates:
            for order in days.get(date, DayBatch(date)).orders:
                if order.order_id in seen:
                    raise RuntimeError(f"El pedido {order.order_id} está duplicado en la selección. Revisa la lista antes de procesar.")
                seen.add(order.order_id)
                jobs.put((date, order))

        total = jobs.qsize()
        first_order = next(order for date in selected_dates if date in days for order in days[date].orders)
        download_root = self.config.base_dir / ".parallel-downloads" / uuid4().hex
        startup_lock, progress_lock = Lock(), Lock()
        completed = 0
        worker_count = min(3, total)
        self.log(f"[PARALELO] {total} pedidos: se usarán {worker_count} navegadores con descargas separadas.")

        def run_browser(number):
            nonlocal completed
            profile = self.config.edge_user_data_dir
            if number > 1 and profile:
                profile = Path(str(profile) + f"-worker-{number}")
            worker = LiverpoolService(
                replace(self.config, edge_user_data_dir=profile,
                        download_dir=download_root / f"browser-{number}"),
                input_callback=self.input_callback, cancel_event=self.cancel_event)
            worker.log = lambda message: self.log(
                f"[Aceptación {_worker_marker(number)} navegador {number}] {message}"
            )
            driver = None
            assigned = {}
            try:
                # Los perfiles no se comparten; el inicio de sesión se atiende de uno en uno.
                with startup_lock:
                    if self._is_cancelled() or jobs.empty():
                        return
                    driver = worker._init_driver()
                    worker.log("Preparando sesión. Si aparece el acceso, inicia sesión en esta ventana.")
                    if worker.input_callback:
                        driver.get(LIVERPOOL_ORDERS_URL)
                        worker._check_and_handle_login(driver)
                    driver.get(first_order.url)
                    wait = WebDriverWait(driver, self._timeout)
                    wait.until(lambda browser: self._is_cancelled() or jobs.empty() or browser.find_elements(
                        By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
                    )

                while not self._is_cancelled():
                    try:
                        date, order = jobs.get_nowait()
                    except Empty:
                        break
                    assigned.setdefault(date, DayBatch(date)).orders.append(order)
                    day_dir = self.config.base_dir / date
                    day_dir.mkdir(parents=True, exist_ok=True)
                    worker.log(f"[{date}] Pedido {order.order_id}")
                    try:
                        worker._process_label_for_order(
                            driver, wait, order, day_dir, worker.config.download_dir, accept_orders)
                    except Exception as error:
                        worker.log(f"[ERROR F2] Pedido {order.order_id}: {error}")
                    finally:
                        with progress_lock:
                            completed += 1
                            self._notify_progress(completed, total, f"Navegador {number}: {order.order_id}")

                # Cada navegador reintenta únicamente los pedidos que tomó de la cola.
                for date, batch in assigned.items():
                    worker._retry_missing_guides(
                        batch, self.config.base_dir / date, driver, accept_orders=accept_orders)
            finally:
                if driver is not None:
                    worker._cleanup_driver(driver)

        errors = []
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(run_browser, number) for number in range(1, worker_count + 1)]
            for future in futures:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
                    self.log(f"[WARN PARALELO] Un navegador no pudo continuar: {error}")

        # Ningún navegador escribe el PDF unido mientras otro sigue descargando.
        for date in selected_dates:
            batch = days.get(date)
            if batch:
                self._merge_labels_for_day(batch, self.config.base_dir / date, phase_label="F2")
        if not self._is_cancelled() and (not jobs.empty() or completed < total):
            raise RuntimeError(
                f"Quedaron {total - completed} pedidos sin procesar. "
                "Las guías descargadas se conservaron. Revisa la sesión de los navegadores."
            ) from (errors[0] if errors else None)

    def sync_shipments(self, days: Dict[str, DayBatch], selected_dates: List[str]) -> dict:
        """Abre Envío de cada pedido y actualiza sus guías sin aceptar ni descargar."""
        orders = [
            order
            for date in selected_dates
            for order in (days.get(date).orders if days.get(date) else [])
        ]
        if not orders:
            raise RuntimeError("El JSON no contiene pedidos para revisar.")

        driver = self._init_driver()
        result = {"orders": len(orders), "orders_with_shipments": 0, "shipments": 0, "errors": 0}
        try:
            for index, order in enumerate(orders, start=1):
                if self._is_cancelled():
                    self.log("  [INFO] Sincronización cancelada por el usuario.")
                    break
                self._notify_progress(index, len(orders), f"Envío {order.order_id}")
                self.log(f"[ENVÍO] Pedido {order.order_id} ({index}/{len(orders)})")
                try:
                    driver.get(order.url)
                    self._check_and_handle_login(driver)
                    count = self._capture_shipments_from_shipping_tab(driver, order)
                    result["shipments"] += count
                    result["errors"] += int(count == 0)
                    result["orders_with_shipments"] += int(count > 0)
                except Exception as error:
                    result["errors"] += 1
                    self.log(f"  [ERROR ENVÍO] Pedido {order.order_id}: {error}")
        finally:
            self._cleanup_driver(driver)
        return result

    def reprocess_orders_execution(self, days: Dict[str, DayBatch], selected_dates: List[str]):
        """
        Reproceso de lista guardada:
        1. Recorre pedidos cargados.
        2. Si sigue pendiente, acepta y descarga la guía.
        3. Si ya está aceptado, entra directamente a Documentos y descarga la guía.
        4. Toma screenshots de detalles.
        5. Genera Excel y PDF final.
        """
        if not selected_dates:
            self.log("No hay fechas para reprocesar.")
            return
        download_dir = self.config.download_dir or (Path.home() / "Downloads")
        download_dir.mkdir(parents=True, exist_ok=True)

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)

        try:
            for date in selected_dates:
                batch = days.get(date)
                if not batch:
                    continue

                self.log(f"\n=== Reprocesando lista cargada para: {date} ===")
                day_dir = self.config.base_dir / date
                day_dir.mkdir(parents=True, exist_ok=True)

                total = len(batch.orders)
                for idx, order in enumerate(batch.orders, start=1):
                    if self._is_cancelled():
                        self.log("  [INFO] Operación cancelada por el usuario.")
                        return
                    self._notify_progress(idx, total, f"Reprocesando {order.order_id}")
                    self.log(f"[{date}] Reprocesando {order.order_id} ({idx}/{total})")

                    try:
                        # 1. Ir al detalle
                        driver.get(order.url)
                        wait.until(EC.presence_of_element_located((By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")))

                        # 2. Tomar screenshots (sin validar status)
                        try:
                            order.items = self._get_items_from_detail(driver)
                            self._take_item_screenshots(driver, order, day_dir)
                            order.status = "ok"
                        except Exception as e:
                            self.log(f"  [WARN] Falló screenshot detalles: {e}")
                            order.status = "error_details"

                        # 3. Aceptar solo si sigue pendiente; si ya está aceptado,
                        #    _process_label_for_order entra directo a Documentos.
                        try:
                            self._process_label_for_order(
                                driver, wait, order, day_dir, download_dir, accept_orders=True
                            )
                        except Exception as e:
                            self.log(f"  [WARN] No se pudo aceptar/descargar guía: {e}")

                    except Exception as e:
                        self.log(f"  [ERROR] Falló reproceso pedido {order.order_id}: {e}")

                # Reintentar guías faltantes
                self._retry_missing_guides(batch, day_dir, driver)

                # Generar reporte y unir PDFs
                self._generate_outputs_for_day(batch, day_dir)
                self._merge_labels_for_day(batch, day_dir, phase_label="REPROCESS")

        finally:
            self._cleanup_driver(driver)

    def _cleanup_driver(self, driver):
        try:
            driver.quit()
        except Exception:
            pass

    def save_orders_to_json(self, days: Dict[str, DayBatch], filepath: str = "orders_latest.json"):
        """
        Guarda el diccionario de días en un archivo JSON.
        """
        try:
            data = {date: batch.to_dict() for date, batch in days.items()}
            from order_integrity import atomic_json
            atomic_json(Path(filepath), data)
            self.log(f"Lista de pedidos guardada en: {filepath}")
        except Exception as e:
            self.log(f"[ERROR] No se pudo guardar JSON: {e}")
            raise

    def load_orders_from_json(self, filepath: str) -> Dict[str, DayBatch]:
        """
        Carga el diccionario de días desde un archivo JSON.
        """
        try:
            if not os.path.exists(filepath):
                self.log(f"[WARN] Archivo no encontrado: {filepath}")
                return {}

            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)

            days = {}
            for date, batch_data in data.items():
                days[date] = DayBatch.from_dict(batch_data)
            
            self.log(f"Lista cargada desde {filepath}. {len(days)} fechas encontradas.")
            return days
        except Exception as e:
            self.log(f"[ERROR] No se pudo cargar JSON: {e}")
            return {}

    def merge_labels_for_dates(
        self,
        days: Dict[str, DayBatch],
        selected_dates: List[str],
    ):
        """
        Fase 3 (botón 4):
        - Para cada fecha seleccionada:
          * Busca PDFs en <base_dir>/<fecha>/guias
          * Une las guías existentes en GUIAS_<fecha>.pdf
          * Genera GUIAS_FALTANTES_<fecha>.txt con los pedidos sin PDF
        """
        if not selected_dates:
            self.log("No hay fechas seleccionadas para unir guías.")
            return

        for date in selected_dates:
            batch = days.get(date)
            if not batch:
                self.log(f"[WARN F3] No hay batch para la fecha {date}.")
                continue

            day_dir = self.config.base_dir / date
            self.log(f"\n=== Fase 3: Unir guías para el día {date} ===")
            
            # El botón 4 solo escanea la carpeta; los reintentos se hacen
            # desde el flujo de procesamiento, no durante la unión.
            self._merge_labels_for_day(batch, day_dir, phase_label="F3")

    def merge_days_pdfs(self, selected_dates: List[str]) -> Path:
        """Combina pedidos, manifiestos y guías de varios días en un PDF opcional."""
        dates = list(dict.fromkeys(selected_dates))
        if not dates:
            raise ValueError("Selecciona al menos un día para fusionar.")

        files = []
        missing = []
        for date in dates:
            day_dir = self.config.base_dir / date
            day_files = (
                day_dir / f"PEDIDOS_{date}_print.pdf",
                day_dir / f"MANIFIESTO_{date}.pdf",
                day_dir / f"GUIAS_{date}.pdf",
            )
            missing.extend(str(path) for path in day_files if not path.is_file())
            files.extend((date, path) for path in day_files if path.is_file())

        if missing:
            raise FileNotFoundError(
                "No se puede fusionar: faltan archivos de una o más fechas:\n"
                + "\n".join(missing)
            )

        first, last = dates[0], dates[-1]
        output = self.config.base_dir / f"PAQUETE_ENVIO_{first}_A_{last}.pdf"
        merger = PdfMerger()
        try:
            for date, path in files:
                merger.append(str(path))
                self.log(f"  [INFO PDF] Añadido {path.name} ({date}) al paquete único.")
            with output.open("wb") as stream:
                merger.write(stream)
        finally:
            merger.close()
        self.log(f"  [OK PDF] Paquete de {len(dates)} día(s) creado: {output}")
        return output

    def send_print_files_and_copy_guides(self, selected_dates: List[str]) -> dict:
        """Envía el PDF *_print de cada fecha y copia sus guías unidas a imprimir."""
        return send_print_files_and_copy_guides(self.config.base_dir, selected_dates, self.log)

    def _retry_missing_guides(
        self,
        batch: DayBatch,
        day_dir: Path,
        driver: Optional[webdriver.Edge] = None,
        accept_orders: bool = True,
    ):
        """
        Identifica pedidos sin PDF en <day_dir>/guias y reintenta descargarlos.
        Si 'driver' es None, se instancia uno nuevo (y se cierra al final).
        Cuando accept_orders=False, descarga sin buscar ni pulsar "Aceptar".
        """
        guides_dir = day_dir / "guias"
        if not guides_dir.exists():
            guides_dir.mkdir(parents=True, exist_ok=True)

        # Identificar faltantes
        missing_orders = []
        for order in batch.orders:
            pdf_path = guides_dir / f"{order.order_id}.pdf"
            from order_integrity import pdf_pages
            if pdf_pages(pdf_path) < max(1, len({s.tracking_number for s in order.shipments if valid_tracking_number(s.tracking_number)})):
                missing_orders.append(order)

        if not missing_orders:
            self.log(f"  [INFO] No hay guías faltantes para {batch.date}. Todo completo.")
            return

        self.log(
            f"  [INFO] Se detectaron {len(missing_orders)} pedidos sin guía. "
            "Iniciando reintento..."
        )

        # Manejo del driver
        local_driver = False
        if driver is None:
            self.log("  [INFO] Iniciando navegador para reintentos...")
            driver = self._init_driver()
            local_driver = True
        
        wait = WebDriverWait(driver, self._timeout)
        download_dir = self.config.download_dir or (Path.home() / "Downloads")

        try:
            total = len(missing_orders)
            for idx, order in enumerate(missing_orders, start=1):
                if self._is_cancelled():
                    self.log("  [INFO] Operación cancelada por el usuario.")
                    return
                self.log(f"  [RETRY] Procesando {order.order_id} ({idx}/{total})")
                try:
                    self._process_label_for_order(
                        driver, wait, order, day_dir, download_dir, accept_orders)
                except Exception as e:
                    self.log(f"    [ERROR RETRY] Falló reintento de {order.order_id}: {e}")

        finally:
            if local_driver:
                driver.quit()
                self.log("  [INFO] Navegador de reintentos cerrado.")

    def process_missing_guides_from_excel(self, excel_path: Path) -> dict:
        """
        Toma el Excel de pedidos sin guía (GUIAS_FALTANTES_<fecha>.xlsx),
        revisa en Liverpool si ya están listas las etiquetas, las descarga a <day_dir>/guias/<order_id>.pdf
        y genera 2 archivos:
          1) PDF con las guías faltantes que se acaban de descargar unidas (GUIAS_FALTANTES_UNIDAS_<fecha>.pdf).
          2) PDF con las guías que ya se tenían y las nuevas unidas (GUIAS_<fecha>.pdf).
        Actualiza el Excel con solo las que sigan pendientes si aplica.
        """
        import openpyxl
        excel_path = Path(excel_path).resolve()
        if not excel_path.exists():
            raise FileNotFoundError(f"No existe el archivo: {excel_path}")

        day_dir = excel_path.parent
        guides_dir = day_dir / "guias"
        guides_dir.mkdir(parents=True, exist_ok=True)

        # Detectar fecha
        m = re.search(r"(\d{4}-\d{2}-\d{2})", excel_path.name)
        date_str = m.group(1) if m else day_dir.name

        self.log(f"\n=== Procesando Guías Faltantes para fecha: {date_str} ===")
        self.log(f"Leyendo Excel: {excel_path.name}")

        wb = openpyxl.load_workbook(excel_path, data_only=True)
        ws = wb.active

        missing_orders: List[Dict[str, str]] = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row or not row[0]:
                continue
            oid = str(row[0]).strip()
            if not oid or oid.lower().startswith("pedido"):
                continue
            url = str(row[1]).strip() if len(row) > 1 and row[1] else ""
            if not url or not url.startswith("http"):
                url = f"https://marketplace.liverpool.com.mx/orders/detail/{oid}"
            missing_orders.append({"order_id": oid, "url": url})

        if not missing_orders:
            self.log("  [INFO] No se encontraron pedidos pendientes en el archivo.")
            return {
                "total": 0,
                "downloaded": 0,
                "still_missing": 0,
                "file1": None,
                "file2": None,
                "date": date_str,
            }

        total = len(missing_orders)
        self.log(f"  [INFO] Se encontraron {total} pedidos sin guía para revisar.")

        # Registrar guías previas
        previous_pdfs = {p.stem for p in guides_dir.glob("*.pdf") if not p.name.startswith("GUIAS_")}

        download_dir = self.config.download_dir or (Path.home() / "Downloads")
        download_dir.mkdir(parents=True, exist_ok=True)

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)

        downloaded_now: List[str] = []
        still_missing: List[Dict[str, str]] = []

        try:
            for idx, item in enumerate(missing_orders, start=1):
                if self._is_cancelled():
                    self.log("  [INFO] Operación cancelada por el usuario.")
                    still_missing.extend(missing_orders[idx - 1:])
                    break

                oid = item["order_id"]
                url = item["url"]
                self._notify_progress(idx, total, f"Revisando guía {oid}")
                self.log(f"[{date_str}] Revisando guía {oid} ({idx}/{total})")

                pdf_dest = guides_dir / f"{oid}.pdf"
                if pdf_dest.exists() and pdf_dest.stat().st_size > 0:
                    self.log(f"  [INFO] La guía de {oid} ya existía en la carpeta.")
                    if oid not in previous_pdfs:
                        downloaded_now.append(oid)
                    continue

                order_obj = Order(
                    order_id=oid,
                    url=url,
                    fecha_clave=date_str,
                    fecha_texto="",
                    estado="",
                )

                try:
                    self._accept_and_download_for_order(
                        driver=driver,
                        wait=wait,
                        order=order_obj,
                        day_dir=day_dir,
                        download_dir=download_dir,
                    )
                except Exception as e:
                    self.log(f"  [WARN] Error procesando pedido {oid}: {e}")

                if pdf_dest.exists() and pdf_dest.stat().st_size > 0:
                    self.log(f"  [OK] ¡Guía descargada exitosamente para {oid}!")
                    downloaded_now.append(oid)
                else:
                    self.log(f"  [PENDIENTE] La guía de {oid} aún no está disponible en Liverpool.")
                    still_missing.append(item)

        finally:
            self._cleanup_driver(driver)

        # ── 1) Archivo 1: PDF con las guías faltantes unidas (las recién recuperadas) ──
        file1_path = None
        if downloaded_now:
            file1_path = day_dir / f"GUIAS_FALTANTES_UNIDAS_{date_str}.pdf"
            merger1 = PdfMerger()
            count1 = 0
            for oid in downloaded_now:
                p = guides_dir / f"{oid}.pdf"
                if p.exists() and p.stat().st_size > 0:
                    try:
                        merger1.append(str(p))
                        count1 += 1
                    except Exception as e:
                        self.log(f"  [WARN] No se pudo unir {p.name} al Archivo 1: {e}")
            if count1 > 0:
                with open(file1_path, "wb") as f:
                    merger1.write(f)
                merger1.close()
                self.log(f"  [ÉXITO] Archivo 1 generado ({count1} guías faltantes unidas): {file1_path}")
            else:
                merger1.close()
                file1_path = None
        else:
            self.log("  [INFO] No se descargó ninguna guía nueva en esta revisión.")

        # ── 2) Archivo 2: PDF con todas las guías unidas (las que ya se tenían + las nuevas) ──
        file2_path = None
        all_guide_files = [p for p in sorted(guides_dir.glob("*.pdf")) if not p.name.startswith("GUIAS_")]
        if all_guide_files:
            file2_path = day_dir / f"GUIAS_{date_str}.pdf"
            merger2 = PdfMerger()
            count2 = 0
            for p in all_guide_files:
                if p.stat().st_size > 0:
                    try:
                        merger2.append(str(p))
                        count2 += 1
                    except Exception as e:
                        self.log(f"  [WARN] No se pudo unir {p.name} al Archivo 2: {e}")
            if count2 > 0:
                with open(file2_path, "wb") as f:
                    merger2.write(f)
                merger2.close()
                self.log(f"  [ÉXITO] Archivo 2 generado ({count2} guías totales unidas): {file2_path}")
            else:
                merger2.close()
                file2_path = None

        # ── 3) Actualizar el Excel de pedidos sin guía ──
        if still_missing:
            wb_remain = Workbook()
            ws_remain = wb_remain.active
            ws_remain.title = "Faltantes"
            ws_remain.append(["Pedido", "Link"])
            ws_remain.column_dimensions["A"].width = 20
            ws_remain.column_dimensions["B"].width = 80
            for item in still_missing:
                ws_remain.append([item["order_id"], item["url"]])
                cell = ws_remain.cell(row=ws_remain.max_row, column=2)
                cell.hyperlink = item["url"]
                cell.style = "Hyperlink"
            wb_remain.save(excel_path)
            self.log(f"  [INFO] Excel de faltantes actualizado con {len(still_missing)} órdenes que aún siguen pendientes.")
        else:
            self.log("  [ÉXITO] ¡Todas las guías faltantes han sido descargadas!")

        return {
            "total": total,
            "downloaded": len(downloaded_now),
            "still_missing": len(still_missing),
            "file1": str(file1_path) if file1_path else None,
            "file2": str(file2_path) if file2_path else None,
            "date": date_str,
        }

    def process_old_orders_execution(self, days: Dict[str, DayBatch], selected_dates: List[str]):
        """
        Workflow de ejecución para 'Procesar Antiguos':
        Recorre cada fecha seleccionada y procesa sus pedidos:
           - Toma screenshots (detalle).
           - Si sigue pendiente, acepta el pedido y confirma el cambio de estado.
           - Si ya estaba aceptado, entra directamente a Documentos y descarga la guía.
        3. Genera excels, pdfs y merge de guías.
        """
        if not selected_dates:
            self.log("No hay fechas seleccionadas para procesar antiguos.")
            return

        download_dir = self.config.download_dir or (Path.home() / "Downloads")
        download_dir.mkdir(parents=True, exist_ok=True)

        active_dates = []
        total_orders = 0
        for date in selected_dates:
            batch = days.get(date)
            if not batch or not batch.orders:
                self.log(f"No hay pedidos en memoria para la fecha {date}. Primero escanea.")
                continue
            sent_count = sum(_is_sent_status(order.estado) for order in batch.orders)
            batch.orders[:] = [order for order in batch.orders if not _is_sent_status(order.estado)]
            if sent_count:
                self.log(f"[{date}] Se ignoraron {sent_count} pedido(s) con estado Enviado.")
            if batch.orders:
                active_dates.append(date)
                total_orders += len(batch.orders)

        if not active_dates:
            return

        if total_orders > 10:
            return self._process_old_orders_parallel(days, active_dates, download_dir, total_orders)

        driver = self._init_driver()
        wait = WebDriverWait(driver, self._timeout)
        try:
            completed = 0
            for date in active_dates:
                batch = days[date]
                self.log(f"\n=== Procesando pedidos antiguos para {date} ===")
                day_dir = self.config.base_dir / date
                day_dir.mkdir(parents=True, exist_ok=True)
                for order in batch.orders:
                    if self._is_cancelled():
                        self.log("  [INFO] Operación cancelada por el usuario.")
                        return
                    completed += 1
                    self._notify_progress(completed, total_orders, f"Antiguo {order.order_id}")
                    self._process_old_order(driver, wait, order, day_dir, download_dir)
                # Si una guía faltó, el reintento también debe aceptar el
                # pedido si Liverpool todavía lo muestra pendiente.
                self._retry_missing_guides(batch, day_dir, driver, accept_orders=True)
                self._generate_outputs_for_day(batch, day_dir)
                self._merge_labels_for_day(batch, day_dir, phase_label="OldOrders")
                self.log(f"=== Fin proceso antiguos para {date} ===")
        finally:
            self._cleanup_driver(driver)

    def _process_old_order(self, driver, wait, order, day_dir, download_dir):
        self.log(
            f"[{order.fecha_clave}] Procesando atrasado {order.order_id}: "
            "capturas + aceptar si sigue pendiente + guía"
        )
        try:
            driver.get(order.url)
            self._wait_for_expected_detail(driver, wait, order.order_id)
            try:
                order.items = self._get_items_from_detail(driver)
                self._take_item_screenshots(driver, order, day_dir)
                order.status = "ok"
            except Exception as error:
                self.log(f"  [WARN] No se pudieron tomar screenshots: {error}")
                order.status = "error_screenshots"

            # Reabrir el detalle mediante el flujo normal de aceptación. Ese
            # flujo imprime el estado antes/después, espera el botón tardío,
            # reintenta si continúa pendiente y solo después entra a Documentos.
            self.log(
                f"  [INFO Old] Iniciando aceptación/descarga para {order.order_id}; "
                "no se abrirá Envío antes de confirmar aceptación."
            )
            self._process_label_for_order(
                driver, wait, order, day_dir, download_dir, accept_orders=True
            )
        except Exception as error:
            self.log(f"  [ERROR] Falló proceso antiguo para {order.order_id}: {error}")

    def _process_old_orders_parallel(self, days, selected_dates, download_dir, total_orders):
        jobs = Queue()
        for date in selected_dates:
            for order in days[date].orders:
                jobs.put((date, order))

        worker_count = min(3, total_orders)
        download_root = self.config.base_dir / ".parallel-old-orders" / uuid4().hex
        startup_lock, progress_lock = Lock(), Lock()
        completed = 0
        assigned_by_worker = {}
        self.log(f"[PARALELO ATRASADOS] {total_orders} pedidos: se usarán {worker_count} navegadores.")

        def run_worker(number):
            nonlocal completed
            profile = self.config.edge_user_data_dir
            if profile:
                profile = Path(str(profile) + f"-old-worker-{number}")
            worker = LiverpoolService(
                replace(self.config, edge_user_data_dir=profile,
                        download_dir=download_root / f"browser-{number}"),
                input_callback=self.input_callback, cancel_event=self.cancel_event,
            )
            worker.log = lambda message: self.log(
                f"[Atrasados {_worker_marker(number)} navegador {number}] {message}"
            )
            driver = None
            assigned = {}
            try:
                with startup_lock:
                    if self._is_cancelled() or jobs.empty():
                        return
                    driver = worker._init_driver()
                    first_date, first_order = jobs.queue[0]
                    driver.get(first_order.url)
                    if worker.input_callback:
                        worker._check_and_handle_login(driver)
                    wait = WebDriverWait(driver, self._timeout)
                    wait.until(EC.presence_of_element_located(
                        (By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
                    ))

                while not self._is_cancelled():
                    try:
                        date, order = jobs.get_nowait()
                    except Empty:
                        break
                    assigned.setdefault(date, DayBatch(date)).orders.append(order)
                    day_dir = self.config.base_dir / date
                    day_dir.mkdir(parents=True, exist_ok=True)
                    worker._process_old_order(driver, wait, order, day_dir, worker.config.download_dir)
                    with progress_lock:
                        completed += 1
                        self._notify_progress(completed, total_orders, f"Navegador {number}: {order.order_id}")

                for date, batch in assigned.items():
                    worker._retry_missing_guides(
                        batch, self.config.base_dir / date, driver, accept_orders=True
                    )
                assigned_by_worker[number] = assigned
            finally:
                if driver is not None:
                    worker._cleanup_driver(driver)

        errors = []
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(run_worker, number) for number in range(1, worker_count + 1)]
            for future in futures:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
                    self.log(f"[WARN PARALELO ATRASADOS] Un navegador no pudo continuar: {error}")

        for date in selected_dates:
            batch = days.get(date)
            if not batch:
                continue
            day_dir = self.config.base_dir / date
            self._generate_outputs_for_day(batch, day_dir)
            self._merge_labels_for_day(batch, day_dir, phase_label="OldOrders")

        if not self._is_cancelled() and (not jobs.empty() or completed < total_orders):
            raise RuntimeError(
                f"Quedaron {total_orders - completed} pedidos antiguos sin procesar."
            ) from (errors[0] if errors else None)

    def _download_guide_only(
        self,
        driver: webdriver.Edge,
        wait: WebDriverWait,
        order: Order,
        day_dir: Path,
        download_dir: Path
    ):
        """
        Entra a la pestaña documentos y descarga la guía.
        NO busca botones de aceptar.
        """
        # Abrir pestaña 'Documentos'
        try:
            documentos_tab = wait.until(
                EC.element_to_be_clickable(
                    (
                        By.XPATH,
                        "//button[contains(@class,'MuiTab-root') "
                        "and contains(normalize-space(.),'Documentos')]",
                    )
                )
            )
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", documentos_tab)
            time.sleep(0.3)
            driver.execute_script("arguments[0].click();", documentos_tab)
            self.log("  [INFO Old] Pestaña 'Documentos' abierta.")
        except Exception as e:
            self.log(f"  [WARN Old] No se pudo abrir pestaña 'Documentos': {e}")
            return

        # Esperar tabla
        try:
            wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//table//tr[contains(@class,'MuiTableRow-root')]")
                )
            )
        except TimeoutException:
            self.log("  [WARN Old] No se encontraron filas en Documentos.")
            return

        # Descargar
        self._download_label_pdf(
            driver=driver,
            wait=wait,
            order=order,
            day_dir=day_dir,
            download_dir=download_dir,
        )

    def _merge_labels_for_day(self, batch: DayBatch, day_dir: Path, phase_label: str = "F3"):
        guides_dir = day_dir / "guias"
        if not guides_dir.exists():
            self.log(
                f"  [WARN {phase_label}] Carpeta de guías no existe para {batch.date}: {guides_dir}"
            )
            return

        from order_integrity import pdf_pages
        merger = PdfMerger()
        added_any = False
        missing_orders: List[str] = []
        invalid_orders: List[str] = []
        used_files = set()
        guide_files = {
            path.stem: path for path in guides_dir.glob("*.pdf")
            if not path.name.startswith("GUIAS_")
        }

        # Recorremos todos los pedidos del día
        for order in batch.orders:
            pdf_path = guide_files.get(order.order_id)
            if pdf_path and pdf_pages(pdf_path) > 0:
                try:
                    merger.append(str(pdf_path))
                    added_any = True
                    used_files.add(pdf_path)
                    self.log(
                        f"  [INFO {phase_label}] Añadiendo guía al PDF unificado: {pdf_path.name}"
                    )
                except Exception as e:
                    missing_orders.append(order.order_id)
                    self.log(
                        f"  [WARN {phase_label}] No se pudo añadir {pdf_path.name} al unificado: {e}"
                    )
            else:
                (invalid_orders if pdf_path else missing_orders).append(order.order_id)

        extra_files = sorted(path.name for path in guide_files.values() if path not in used_files)
        self.log(
            f"  [INFO {phase_label}] Carpeta {guides_dir}: JSON={len(batch.orders)}, "
            f"válidas={len(used_files)}, faltantes={len(missing_orders)}, "
            f"inválidas={len(invalid_orders)}, extras={len(extra_files)}."
        )

        if not added_any:
            self.log(
                f"  [WARN {phase_label}] No hay ninguna guía para unir en {guides_dir}."
            )
            merger.close()
            return

        merged_path = day_dir / f"GUIAS_{batch.date}.pdf"
        try:
            with open(merged_path, "wb") as f:
                merger.write(f)
            self.log(f"  [OK {phase_label}] PDF unificado de guías creado: {merged_path}")
        except Exception as e:
            self.log(f"  [WARN {phase_label}] No se pudo escribir el PDF unificado: {e}")
        finally:
            merger.close()

        # Excel con guías faltantes (en lugar de TXT)
        report_orders = missing_orders + invalid_orders
        if report_orders:
            missing_path = day_dir / f"GUIAS_FALTANTES_{batch.date}.xlsx"
            try:
                wb_missing = Workbook()
                ws_missing = wb_missing.active
                ws_missing.title = "Faltantes"
                ws_missing.append(["Pedido", "Link"])
                
                # Ajustar ancho de columnas
                ws_missing.column_dimensions["A"].width = 20
                ws_missing.column_dimensions["B"].width = 80

                for oid in report_orders:
                    # Buscar el objeto order para obtener la URL
                    # (aunque es un poco ineficiente buscarlo de nuevo, es seguro)
                    found_order = next((o for o in batch.orders if o.order_id == oid), None)
                    url = found_order.url if found_order else ""
                    
                    ws_missing.append([oid, url])
                    
                    # Hacer el link clickable
                    if url:
                        cell = ws_missing.cell(row=ws_missing.max_row, column=2)
                        cell.hyperlink = url
                        cell.style = "Hyperlink"

                wb_missing.save(missing_path)
                self.log(
                    f"  [INFO {phase_label}] Archivo de guías faltantes generado: {missing_path}"
                )
            except Exception as e:
                self.log(
                    f"  [WARN {phase_label}] No se pudo escribir Excel de guías faltantes: {e}"
                )
        else:
            (day_dir / f"GUIAS_FALTANTES_{batch.date}.xlsx").unlink(missing_ok=True)
            self.log(f"  [INFO {phase_label}] No hay pedidos sin PDF de guía en este día.")

        if extra_files:
            self.log(
                f"  [WARN {phase_label}] PDFs en carpeta que no aparecen en JSON: "
                + ", ".join(extra_files[:20])
                + (" …" if len(extra_files) > 20 else "")
            )

    def _accept_and_download_for_order(
        self,
        driver: webdriver.Edge,
        wait: WebDriverWait,
        order: Order,
        day_dir: Path,
        download_dir: Path,
    ):
        """
        Abre el detalle, acepta el pedido si es posible y luego descarga la etiqueta.
        """
        # Ir al detalle
        driver.get(order.url)
        self._wait_for_expected_detail(driver, wait, order.order_id)

        def read_state(browser):
            states = [chip.text.strip() for chip in browser.find_elements(By.XPATH, "//span[contains(@class,'MuiChip-label')]")]
            return next((state for state in states if _pending_status(state)),
                        next((state for state in states if _accepted_status(state)), False))

        def log_acceptance_snapshot(browser, label):
            try:
                chips = [
                    chip.text.strip()
                    for chip in browser.find_elements(By.XPATH, "//span[contains(@class,'MuiChip-label')]")
                    if chip.text.strip()
                ]
                alerts = [
                    alert.text.strip()
                    for alert in browser.find_elements(By.XPATH, "//*[@role='alert']")
                    if alert.text.strip()
                ]
                buttons = browser.find_elements(By.ID, "btn_order_accept")
                button_state = "ausente"
                if buttons:
                    button_state = "visible=" + str(buttons[0].is_displayed()) + ", habilitado=" + str(buttons[0].is_enabled())
                self.log(
                    f"  [TRACE ACEPTACIÓN] {order.order_id} {label}: "
                    f"chips={chips!r}; alertas={alerts!r}; boton={button_state}"
                )
            except Exception as snapshot_error:
                self.log(
                    f"  [TRACE ACEPTACIÓN] {order.order_id} {label}: "
                    f"no se pudo leer el estado visual: {snapshot_error}"
                )

        order.estado = wait.until(read_state, message="Estado del pedido no reconocido")
        log_acceptance_snapshot(driver, f"estado inicial={order.estado!r}")
        # No esperes el botón aquí: en pedidos lentos aparece después del chip
        # de estado. La espera forma parte del ciclo de reintentos de abajo.
        accept_btn = _pending_status(order.estado)

        if accept_btn:
            # El aviso de precios/cantidades/plazo/envío es informativo y queda
            # dentro de la página; no debe tratarse como una confirmación modal.
            # Aun así, el portal puede tardar en cambiar el chip de estado o
            # mostrar un diálogo adicional. Reintentamos la aceptación solo
            # mientras el pedido siga pendiente y nunca continuamos a guías sin
            # comprobar que el estado cambió realmente.
            accepted_state = lambda browser: (
                state if _accepted_status(state := read_state(browser)) else False
            )
            accepted = False
            last_error = None
            for attempt in range(1, 4):
                try:
                    accept_btn = WebDriverWait(driver, self._timeout).until(
                        EC.element_to_be_clickable((By.ID, "btn_order_accept"))
                    )
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'});", accept_btn
                    )
                    time.sleep(0.3)
                    driver.execute_script("arguments[0].click();", accept_btn)
                    self.log(
                        f"  [INFO F2] Click en botón 'Aceptar' "
                        f"(intento {attempt}/3)."
                    )
                    log_acceptance_snapshot(driver, f"después del clic {attempt}/3")

                    # Algunas versiones muestran una confirmación; el aviso
                    # compartido por el usuario no es ese diálogo.
                    try:
                        confirm_btn = WebDriverWait(driver, 1.5).until(
                            EC.element_to_be_clickable(
                                (
                                    By.XPATH,
                                    "//*[@role='dialog']//button["
                                    "contains(translate(normalize-space(.),"
                                    "'ABCDEFGHIJKLMNOPQRSTUVWXYZÁÉÍÓÚ',"
                                    "'abcdefghijklmnopqrstuvwxyzáéíóú'), 'aceptar') "
                                    "or contains(translate(normalize-space(.),"
                                    "'ABCDEFGHIJKLMNOPQRSTUVWXYZÁÉÍÓÚ',"
                                    "'abcdefghijklmnopqrstuvwxyzáéíóú'), 'confirmar')]",
                                )
                            )
                        )
                        driver.execute_script("arguments[0].click();", confirm_btn)
                        self.log("  [INFO F2] Confirmación de aceptación seleccionada.")
                    except TimeoutException:
                        pass

                    self.log("  [INFO F2] Esperando aceptación confirmada...")
                    order.estado = WebDriverWait(driver, self._timeout).until(
                        accepted_state,
                        message=f"No se confirmó aceptación del pedido {order.order_id}",
                    )
                    log_acceptance_snapshot(driver, f"aceptación confirmada={order.estado!r}")
                    accepted = True
                    break
                except Exception as error:
                    last_error = error
                    self.log(
                        f"  [WARN F2] El pedido sigue pendiente tras intento "
                        f"{attempt}/3: {error}"
                    )
                    if attempt < 3:
                        driver.refresh()
                        wait.until(
                            EC.presence_of_element_located(
                                (By.XPATH, "//h4[contains(normalize-space(.),'Pedido n.')]")
                            )
                        )

            if not accepted:
                raise RuntimeError(
                    f"No se confirmó aceptación del pedido {order.order_id} "
                    f"después de 3 intentos: {last_error}"
                )
        else:
            self.log(
                f"  [TRACE ACEPTACIÓN] {order.order_id}: no hay botón porque el estado "
                f"ya es {order.estado!r}; se continuará a Envío/Documentos."
            )
            order.estado = wait.until(
                lambda browser: (state if _accepted_status(state := read_state(browser)) else False),
                message=f"No se confirmó aceptación del pedido {order.order_id}",
            )
        self.log(
            f"  [TRACE ACEPTACIÓN] {order.order_id}: aceptación verificada como "
            f"{order.estado!r}; ahora se abrirá Envío para leer rastreos."
        )
        self._capture_shipments_from_shipping_tab(driver, order)
        self.log(
            f"  [TRACE ACEPTACIÓN] {order.order_id}: terminó Envío; "
            "ahora se abrirá Documentos para descargar la guía."
        )

        # Abrir pestaña 'Documentos'
        try:
            documentos_tab = wait.until(
                EC.element_to_be_clickable(
                    (
                        By.XPATH,
                        "//button[contains(@class,'MuiTab-root') "
                        "and contains(normalize-space(.),'Documentos')]",
                    )
                )
            )
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'});", documentos_tab
            )
            time.sleep(0.3)
            driver.execute_script("arguments[0].click();", documentos_tab)
            self.log("  [INFO F2] Pestaña 'Documentos' abierta.")
        except Exception as e:
            self.log(f"  [WARN F2] No se pudo abrir pestaña 'Documentos': {e}")
            return

        # Esperar a que haya filas en la tabla de Documentos
        try:
            wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//table//tr[contains(@class,'MuiTableRow-root')]")
                )
            )
        except TimeoutException:
            self.log(
                "  [WARN F2] No se encontraron filas en la tabla de Documentos (timeout)."
            )
            return

        # Descargar la etiqueta de envío
        self._download_label_pdf(
            driver=driver,
            wait=wait,
            order=order,
            day_dir=day_dir,
            download_dir=download_dir,
        )

    def _capture_shipments_from_shipping_tab(self, driver: webdriver.Edge, order: Order):
        """Wait for shipping values, not merely the presence of MUI's loading rows."""
        try:
            tab = WebDriverWait(driver, 12).until(
                EC.element_to_be_clickable((
                    By.XPATH,
                    "//button[contains(@class,'MuiTab-root') and normalize-space(.)='Envío']",
                ))
            )
            driver.execute_script("arguments[0].click();", tab)
            script = Path(JS_DIR, "shipping_table.js").read_text(encoding="utf-8")
            previous, stable_since = [], 0.0

            def shipping_loaded(browser):
                nonlocal previous, stable_since
                current = browser.execute_script(script) or []
                if current != previous:
                    previous, stable_since = current, time.monotonic()
                return current if current and time.monotonic() - stable_since >= 0.8 else False

            captured = WebDriverWait(driver, 25, poll_frequency=0.3).until(shipping_loaded)
            shipments = []
            seen = set()
            for entry in captured:
                number = entry["tracking_number"]
                if number in seen:
                    continue
                seen.add(number)
                entry["tracking_url"] = entry.get("tracking_url") or self._tracking_url(entry["carrier"], number)
                shipments.append(ShipmentInfo(**entry))
        except TimeoutException:
            self.log("  [WARN ENVÍO] Liverpool no cargó un número de rastreo válido en 25 s. Se conservan las guías anteriores; vuelve a Procesar envíos.")
            return 0
        except Exception as error:
            self.log(f"  [WARN ENVÍO] No se pudo leer la pestaña Envío: {error}")
            return 0

        # Preserve earlier guides if Liverpool temporarily renders only part of an order.
        known = {shipment.tracking_number: shipment for shipment in order.shipments
                 if valid_tracking_number(shipment.tracking_number)}
        known.update({shipment.tracking_number: shipment for shipment in shipments})
        order.shipments = list(known.values())
        self.log(f"  [OK ENVÍO] {len(shipments)} guía(s) capturada(s): {', '.join(s.tracking_number for s in shipments)}")
        return len(shipments)


    @staticmethod
    def _tracking_url(carrier: str, tracking_number: str) -> str:
        from urllib.parse import quote
        guide = quote(tracking_number)
        carrier = carrier.upper()
        if "ESTAFETA" in carrier:
            return f"https://cs.estafeta.com/es/Tracking/searchByGet?wayBill={guide}&isShipmentDetail=True"
        if "UPS" in carrier:
            return f"https://www.ups.com/track?loc=es_MX&tracknum={guide}"
        if "DHL" in carrier:
            return f"https://www.dhl.com/mx-es/home/rastreo.html?tracking-id={guide}&submit=1"
        if "FEDEX" in carrier:
            return f"https://www.fedex.com/apps/fedextrack/?tracknumbers={guide}&locale=es_MX&cntry_code=mx"
        return ""

    def _download_label_pdf(
        self,
        driver: webdriver.Edge,
        wait: WebDriverWait,
        order: Order,
        day_dir: Path,
        download_dir: Path,
    ):
        """
        Hace clic en el botón de descarga dentro de la fila
        cuyo tipo de documento es 'Etiqueta de Envío' y mueve el PDF
        a <day_dir>/guias/<order_id>.pdf.

        IMPORTANTE:
        - Ya no intentamos cerrar pestañas nuevas (para evitar 'failed to close window')
        - Sólo observamos la carpeta de descargas para detectar el PDF nuevo.
        """
        guides_dir = day_dir / "guias"
        guides_dir.mkdir(parents=True, exist_ok=True)

        # PDFs o GIFs existentes antes del click
        before_pdfs = set(download_dir.glob("*.pdf"))
        before_gifs = set(download_dir.glob("*.gif"))

        try:
            # Fila cuyo tipo de documento es 'Etiqueta de Envío'
            row_xpath = (
                "//tr[contains(@class,'MuiTableRow-root') and "
                ".//div[contains(normalize-space(.),'Etiqueta de Envío')]]"
            )

            wait.until(EC.presence_of_element_located((By.XPATH, row_xpath)))
            rows = driver.find_elements(By.XPATH, row_xpath)
            self.log(
                f"  [INFO F2] Filas con 'Etiqueta de Envío' encontradas en Documentos: {len(rows)}"
            )

            if not rows:
                self.log("  [WARN F2] No hay ninguna fila con 'Etiqueta de Envío'.")
                return

            row = rows[0]

            # --- DEBUG: HTML parcial de la fila ---
            try:
                row_html = row.get_attribute("innerHTML") or ""
                snippet = (row_html[:300] + "...") if len(row_html) > 300 else row_html
                self.log(f"  [DEBUG F2] HTML parcial de la fila 'Etiqueta de Envío': {snippet}")
            except Exception as e:
                self.log(f"  [DEBUG F2] No se pudo obtener innerHTML de la fila: {e}")

            # --- Buscar el botón de descarga por varios selectores ---
            btn = None
            tried_selectors = []

            # 1) SVG con data-testid tipo FileDownload
            sel1 = ".//svg[contains(@data-testid,'FileDownload')]/ancestor::button[1]"
            tried_selectors.append(sel1)
            try:
                elems1 = row.find_elements(By.XPATH, sel1)
                if elems1:
                    btn = elems1[0]
                    self.log(
                        f"  [INFO F2] Botón encontrado por selector 1 (svg[data-testid*='FileDownload']): {len(elems1)}"
                    )
            except Exception as e:
                self.log(f"  [DEBUG F2] Error usando selector 1: {e}")

            # 2) Cualquier botón tipo icon button dentro de la fila
            if btn is None:
                sel2 = ".//button[contains(@class,'MuiIconButton-root')]"
                tried_selectors.append(sel2)
                try:
                    elems2 = row.find_elements(By.XPATH, sel2)
                    if elems2:
                        btn = elems2[0]
                        self.log(
                            f"  [INFO F2] Botón encontrado por selector 2 (MuiIconButton-root): {len(elems2)}"
                        )
                except Exception as e:
                    self.log(f"  [DEBUG F2] Error usando selector 2: {e}")

            # 3) Como último recurso, cualquier <button> dentro de la fila
            if btn is None:
                sel3 = ".//button"
                tried_selectors.append(sel3)
                try:
                    elems3 = row.find_elements(By.XPATH, sel3)
                    if elems3:
                        btn = elems3[0]
                        self.log(
                            f"  [INFO F2] Botón encontrado por selector 3 (primer <button> de la fila): {len(elems3)}"
                        )

                        # DEBUG: loguear todos los botones de la fila
                        for i, b in enumerate(elems3, start=1):
                            try:
                                bh = b.get_attribute("outerHTML") or ""
                                snippet_btn = (
                                    bh[:200] + "..." if len(bh) > 200 else bh
                                )
                                self.log(
                                    f"    [DEBUG F2] Button #{i} en fila: {snippet_btn}"
                                )
                            except Exception:
                                pass
                except Exception as e:
                    self.log(f"  [DEBUG F2] Error usando selector 3: {e}")

            if btn is None:
                self.log(
                    f"  [WARN F2] No se encontró ningún botón de descarga en la fila "
                    f"'Etiqueta de Envío'. Selectores probados: {tried_selectors}"
                )
                return

            # --- Click al botón encontrado ---
            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", btn
                )
                time.sleep(0.3)
                driver.execute_script("arguments[0].click();", btn)
                self.log(
                    "  [INFO F2] Click JS en botón de descarga dentro de la fila 'Etiqueta de Envío'."
                )
            except Exception as e:
                self.log(f"  [WARN F2] Error al hacer click en botón de descarga: {e}")
                return

        except Exception as e:
            self.log(
                f"  [WARN F2] Error localizando/clicando botón de descarga de etiqueta: {e}"
            )
            return

        # --- Esperar archivo nuevo (PDF o GIF) ---
        # Aumentamos timeout a 20s por si tarda en generar
        timeout = 20
        end_time = time.time() + timeout
        new_file = None

        while time.time() < end_time:
            current_pdfs = set(download_dir.glob("*.pdf"))
            current_gifs = set(download_dir.glob("*.gif"))

            new_pdfs = current_pdfs - before_pdfs
            new_gifs = current_gifs - before_gifs

            if new_pdfs:
                new_file = new_pdfs.pop()
                break
            if new_gifs:
                new_file = new_gifs.pop()
                break
            time.sleep(1)

        if not new_file:
            self.log("  [WARN F2] No se detectó archivo nuevo (PDF o GIF) tras el click.")
            return

        # --- Procesar el archivo descargado ---
        final_pdf_path = guides_dir / f"{order.order_id}.pdf"
        
        try:
            # Esperar a que termine de descargarse (tamaño estable)
            time.sleep(1.0) 
            
            # Si es GIF, convertir a PDF
            if new_file.suffix.lower() == ".gif":
                self.log(f"  [INFO F2] Se detectó guía en formato GIF: {new_file.name}")
                try:
                    with Image.open(new_file) as img:
                        # Rotar 90 grados a la derecha (clockwise) -> 270 grados counter-clockwise
                        # O usar transpose(Image.ROTATE_270)
                        rotated = img.transpose(Image.ROTATE_270)
                        
                        # Convertir a RGB para asegurar compatibilidad PDF
                        if rotated.mode != "RGB":
                            rotated = rotated.convert("RGB")
                        
                        rotated.save(final_pdf_path, "PDF", resolution=100.0)
                    
                    self.log(f"  [INFO F2] GIF convertido a PDF y guardado en: {final_pdf_path}")
                    
                    # Borrar el GIF original
                    try:
                        os.remove(new_file)
                    except Exception as e:
                        self.log(f"  [WARN F2] No se pudo borrar el GIF original: {e}")

                except Exception as e:
                    self.log(f"  [ERROR F2] Falló conversión de GIF a PDF: {e}")
                    return

            else:
                # Es PDF normal, moverlo
                shutil.move(str(new_file), str(final_pdf_path))
                self.log(f"  [INFO F2] PDF movido a: {final_pdf_path}")

        except Exception as e:
            self.log(f"  [ERROR F2] Error al procesar/mover el archivo descargado: {e}")




    # ---------- Generación de Excel / PDF ----------


    def _generate_outputs_for_day(self, batch: DayBatch, day_dir: Path):
        self.log(f"Generando archivos para el día {batch.date}...")

        ok_orders = [o for o in batch.orders if o.status == "ok"]
        if not ok_orders:
            self.log(f"  No hay pedidos 'ok' para {batch.date}. Se omiten archivos.")
            return

        excel_path = day_dir / f"PEDIDOS_{batch.date}.xlsx"
        if not self.config.overwrite_outputs and excel_path.exists():
            self.log(
                f"  [SKIP] Archivos del {batch.date} ya existen. "
                "Activa 'Sobreescribir archivos' en ⚙ Configuración para regenerarlos."
            )
            return

        # Excel principal
        wb = Workbook()
        ws = wb.active
        ws.title = "Pedidos"
        ws.column_dimensions["A"].width = 60
        row = 1

        for order in ok_orders:
            ws.cell(row=row, column=1, value=f"Pedido n. {order.order_id}")
            row += 1

            for item in order.items:
                for _ in range(item.qty):
                    if item.screenshot_path and item.screenshot_path.exists():
                        img = XLImage(str(item.screenshot_path))
                        ws.add_image(img, f"A{row}")
                    else:
                        ws.cell(
                            row=row,
                            column=1,
                            value=f"{item.title} (x{item.qty}) [SIN IMAGEN]",
                        )
                    row += 30

        excel_path = day_dir / f"PEDIDOS_{batch.date}.xlsx"
        wb.save(excel_path)
        self.log(f"  Excel principal: {excel_path}")

        # Excel múltiplos
        wb2 = Workbook()
        ws2 = wb2.active
        ws2.title = "Control_multiples"
        ws2.append(["Pedido", "Cantidad total", "URL detalle"])

        for order in ok_orders:
            total_qty = sum(item.qty for item in order.items)
            if total_qty > 1:
                ws2.append([order.order_id, total_qty, order.url])

        multi_path = day_dir / f"MULTIPLES_{batch.date}.xlsx"
        wb2.save(multi_path)
        self.log(f"  Excel múltiplos: {multi_path}")

        # PDF A4 imprimible
        pdf_path = day_dir / f"PEDIDOS_{batch.date}_print.pdf"
        self._generate_print_pdf(ok_orders, pdf_path)
        self.log(f"  PDF imprimible: {pdf_path}")

        # Excel de ventas por modelo
        try:
            from models_manager import generate_models_sales_excel
            models_excel_path = day_dir / f"VENTAS_MODELOS_{batch.date}.xlsx"
            generate_models_sales_excel(batch, models_excel_path)
            self.log(f"  Excel ventas por modelo: {models_excel_path}")
        except Exception as e:
            self.log(f"  [WARN] No se pudo generar Excel de ventas por modelo: {e}")

    def _generate_print_pdf(self, ok_orders: List[Order], pdf_path: Path):
        """
        Genera PDF A4:
        - Encabezado 'Pedido n. XXXXX' una sola vez por pedido
        - Por unidad: título y debajo la imagen recortada (foto + detalle).
        Intentando meter ~2 pedidos por página.
        """
        page_width, page_height = A4
        margin_left = margin_right = 36
        margin_top = margin_bottom = 36

        max_width = page_width - margin_left - margin_right
        max_image_height = 260  # puntos aprox.

        c = canvas.Canvas(str(pdf_path), pagesize=A4)
        y = page_height - margin_top

        for order in ok_orders:
            # Expandimos por cantidad
            units: List[OrderItem] = []
            for item in order.items:
                for _ in range(item.qty):
                    units.append(item)

            if not units:
                continue

            order_header_drawn = False  # sólo una vez por pedido
            unit_index = 0

            for item in units:
                unit_index += 1

                # Caso sin imagen
                if not (item.screenshot_path and item.screenshot_path.exists()):
                    header_h = 18 if not order_header_drawn else 0
                    title_h = 14
                    block_height = header_h + title_h

                    if y - block_height < margin_bottom:
                        c.showPage()
                        y = page_height - margin_top

                    if not order_header_drawn:
                        c.setFont("Helvetica-Bold", 12)
                        c.drawString(margin_left, y, f"Pedido n. {order.order_id}")
                        y -= header_h
                        order_header_drawn = True

                    c.setFont("Helvetica", 10)
                    label = item.title
                    if len(units) > 1:
                        # Si son muchas unidades, mostramos que es la N de M
                        label_part = f" [SIN IMAGEN] (unidad {unit_index})"
                        c.drawString(margin_left, y, label + label_part)
                        
                        # --- MODIFICACION: Añadir leyenda roja ---
                        c.saveState()
                        c.setFillColorRGB(1, 0, 0) # Rojo
                        # La ponemos un poco a la derecha o debajo. 
                        # Para no romper layout, la ponemos a la derecha alineada (ej. x=350)
                        c.drawString(350, y, "SE REQUIERE TOMAR FOTO")
                        c.restoreState()
                        # -----------------------------------------
                    else:
                        label += " [SIN IMAGEN]"
                        c.drawString(margin_left, y, label)

                    y -= title_h + 10
                    continue

                # Hay screenshot recortado
                img = PILImage.open(str(item.screenshot_path))
                w, h = img.size

                if w > 0 and h > 0:
                    scale_w = max_width / float(w) if w > max_width else 1.0
                    scale_h = max_image_height / float(h) if h > max_image_height else 1.0
                    scale = min(scale_w, scale_h, 1.0)
                else:
                    scale = 1.0

                new_w = w * scale
                new_h = h * scale

                header_h = 18 if not order_header_drawn else 0
                title_h = 14
                block_height = header_h + title_h + new_h + 10

                # ¿Cabe el bloque en esta página?
                if y - block_height < margin_bottom:
                    c.showPage()
                    y = page_height - margin_top

                # Encabezado solo la primera vez de este pedido
                if not order_header_drawn:
                    c.setFont("Helvetica-Bold", 12)
                    c.drawString(margin_left, y, f"Pedido n. {order.order_id}")
                    y -= header_h
                    order_header_drawn = True

                # Título (opcionalmente marcamos unidad)
                c.setFont("Helvetica", 10)
                label = item.title
                if len(units) > 1:
                    label += f" (unidad {unit_index})"
                    
                    # --- MODIFICACION: Añadir leyenda roja ---
                    c.saveState()
                    c.setFillColorRGB(1, 0, 0) # Rojo
                    # La ponemos a la derecha alineada (ej. x=350)
                    c.drawString(350, y, "SE REQUIERE TOMAR FOTO")
                    c.restoreState()
                    # -----------------------------------------

                c.drawString(margin_left, y, label)
                y -= title_h

                # Imagen
                y -= new_h
                c.drawInlineImage(
                    img,
                    margin_left,
                    y,
                    width=new_w,
                    height=new_h,
                )
                y -= 10

            # Espacio extra entre pedidos
            y -= 20
            if y < margin_bottom:
                c.showPage()
                y = page_height - margin_top

        c.save()


# ---------- Función helper global para screenshots por ítem ----------

def take_item_screenshot(driver, item_index: int, out_path: str, logger=print, *, expected_title="") -> bool:
    """Captura la ficha completa fuera de los paneles que recortan el contenido."""
    stage = None
    try:
        wait = WebDriverWait(driver, 8, poll_frequency=0.2)
        stage = wait.until(
            lambda browser: browser.execute_script(
                ITEM_CAPTURE_RECT_JS + "\nreturn stageItemCapture(...arguments);", item_index, expected_title,
            ),
            message="No se detectó una ficha con título, foto cargada y detalle del producto.",
        )
        frame = wait.until(
            lambda browser: browser.execute_script(
                ITEM_CAPTURE_RECT_JS + "\nreturn measureItemCapture(arguments[0]);", stage,
            ),
            message="No se pudo medir la ficha completa.",
        )
        clip = frame["clip"]
        result = driver.execute_cdp_cmd("Page.captureScreenshot", {
            "format": "png", "fromSurface": True, "captureBeyondViewport": True, "clip": clip,
        })
        png = base64.b64decode(result["data"], validate=True)
        with PILImage.open(io.BytesIO(png)) as image:
            image.load()
            width, height = image.size
        expected_width = clip["width"] * frame["dpr"]
        expected_height = clip["height"] * frame["dpr"]
        if abs(width - expected_width) > 1 or abs(height - expected_height) > 1:
            raise ValueError(f"Captura incompleta: {width}x{height}, se esperaba {expected_width:g}x{expected_height:g}.")

        target = Path(out_path)
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_bytes(png)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

        logger(f"    [INFO] Captura completa ítem {item_index + 1}: {width}x{height}")
        return True
    except (WebDriverException, OSError, ValueError, KeyError, binascii.Error, TypeError) as error:
        reason = getattr(error, "msg", None) or str(error)
        logger(f"    [ERROR] No se guardó la captura del ítem {item_index + 1}: {reason}")
        return False
    finally:
        if stage is not None:
            try:
                driver.execute_script("arguments[0].remove();", stage)
            except WebDriverException as error:
                logger(f"    [WARN] No se pudo retirar el área temporal de captura: {error.msg}")
