# view.py
import os
import tkinter as tk
from tkinter import filedialog
import threading
from datetime import datetime
import customtkinter as ctk
from pathlib import Path

from email_delivery import scan_print_email_folder
from models import AppConfig
from viewmodel import LiverpoolViewModel, AUTO_SAVE_PATH, _AUTO_SAVE_BACKUP
from dialogs import (
    show_info, show_success, show_warning, show_error, show_confirm,
    show_settings, show_history, show_model_catalog,
)
from settings import save_settings

# NO llamar ctk.set_appearance_mode aquí — lo hace main.py con el valor guardado


def _timestamp() -> str:
    return datetime.now().strftime("[%H:%M:%S]")


def _play_done_sound():
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception:
        pass


def _stats_msg(stats: dict) -> str:
    lines = [
        f"✔  OK:        {stats['ok']}",
        f"✗  Errores:   {stats['error']}",
        f"⏭  Saltados:  {stats['skipped']}",
        "─────────────────",
        f"Total: {stats['total']}",
    ]
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════════
#  LiverpoolApp
# ══════════════════════════════════════════════════════════════════════

class LiverpoolApp(ctk.CTk):
    def __init__(self, config: AppConfig):
        super().__init__()
        self.title("Liverpool Orders Automation")
        self.geometry("1000x800")

        self.config_obj = config
        self._operation_running = False

        self.vm = LiverpoolViewModel(self.config_obj)
        self.vm.set_log_callback(self.append_log)
        self.vm.set_progress_callback(self._on_progress)

        self.container = ctk.CTkFrame(self)
        self.container.pack(side="top", fill="both", expand=True)

        self.frames = {}
        for F in (MainScreen, ReprocessScreen, ManualGuidesScreen):
            page_name = F.__name__
            frame = F(parent=self.container, controller=self)
            self.frames[page_name] = frame
            frame.grid(row=0, column=0, sticky="nsew")

        self.container.grid_rowconfigure(0, weight=1)
        self.container.grid_columnconfigure(0, weight=1)

        self.show_frame("MainScreen")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def show_frame(self, page_name):
        frame = self.frames[page_name]
        if page_name == "MainScreen":
            frame.refresh_dates_checkboxes()
        elif page_name == "ReprocessScreen":
            frame._refresh_dates()
        frame.tkraise()

    def append_log(self, msg: str):
        stamped = f"{_timestamp()} {msg}"
        self.after(0, self._dispatch_log, stamped)

    def _dispatch_log(self, stamped_msg: str):
        for frame in self.frames.values():
            if hasattr(frame, "append_log_screen"):
                frame.append_log_screen(stamped_msg)

    def _on_progress(self, current: int, total: int, label: str = ""):
        self.after(0, self._dispatch_progress, current, total, label)

    def _dispatch_progress(self, current: int, total: int, label: str):
        for frame in self.frames.values():
            if hasattr(frame, "update_progress"):
                frame.update_progress(current, total, label)

    def run_in_thread(self, fn, *args, on_finish=None):
        self._operation_running = True

        def _worker():
            error_ref = [None]
            try:
                fn(*args)
            except Exception as e:
                error_ref[0] = e
                self.append_log(f"[ERROR] {e}")
            finally:
                self._operation_running = False

                def _finish():
                    if error_ref[0] is not None:
                        show_error(self, "Error en la operación", str(error_ref[0]))
                    if on_finish:
                        on_finish()

                self.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_close(self):
        if self._operation_running:
            if show_confirm(
                self, "Cerrar aplicación",
                "Hay una operación en curso.\n¿Deseas cerrar de todas formas?\n(El navegador puede quedar abierto)",
            ):
                self.destroy()
        else:
            self.destroy()


# ══════════════════════════════════════════════════════════════════════
#  MainScreen
# ══════════════════════════════════════════════════════════════════════

class MainScreen(ctk.CTkFrame):
    def __init__(self, parent, controller):
        super().__init__(parent)
        self.controller = controller
        self.vm = controller.vm
        self.selected_dates_vars = {}
        self.folder_dates_vars = {}
        self.folder_email_days = None
        self._action_buttons: list = []
        self._build_ui()

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # ── Header fila 0: Carpeta Base ──────────────────────────────────
        self.header_frame = ctk.CTkFrame(self, corner_radius=10)
        self.header_frame.grid(row=0, column=0, sticky="ew", padx=20, pady=(20, 5))
        self.header_frame.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            self.header_frame, text="Carpeta Base:", font=("Roboto Medium", 14)
        ).grid(row=0, column=0, padx=15, pady=12)

        self.base_dir_var = tk.StringVar(value=str(self.controller.config_obj.base_dir))
        ctk.CTkEntry(
            self.header_frame, textvariable=self.base_dir_var, height=34
        ).grid(row=0, column=1, sticky="ew", padx=8)

        self.btn_choose_base_dir = ctk.CTkButton(
            self.header_frame, text="Elegir...", command=self.choose_base_dir,
            width=85, height=34,
        )
        self.btn_choose_base_dir.grid(row=0, column=2, padx=4)

        ctk.CTkButton(
            self.header_frame, text="📁", command=self._open_in_explorer,
            width=36, height=34, font=("Segoe UI", 15),
            fg_color="transparent", hover_color="#2c2c2c",
            border_width=1, border_color="#555",
        ).grid(row=0, column=3, padx=4)

        # ── Header fila 1: acciones secundarias ──────────────────────────
        toolbar = ctk.CTkFrame(self.header_frame, fg_color="transparent")
        toolbar.grid(row=1, column=0, columnspan=5, sticky="ew", padx=15, pady=(0, 10))

        ctk.CTkButton(
            toolbar, text="Ir a Reprocesar JSON",
            command=lambda: self.controller.show_frame("ReprocessScreen"),
            fg_color="#8e44ad", hover_color="#732d91", height=30, width=150
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            toolbar, text="🏷️ Modelos",
            command=lambda: show_model_catalog(self),
            height=30, width=105, fg_color="#7d3c98", hover_color="#6c3483",
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            toolbar, text="⚙ Config",
            command=lambda: show_settings(self, self.controller.config_obj),
            height=30, width=95, fg_color="#2c3e50", hover_color="#34495e",
        ).pack(side="left", padx=(0, 6))

        ctk.CTkButton(
            toolbar, text="📋 Historial",
            command=lambda: show_history(self),
            height=30, width=105, fg_color="#1a5276", hover_color="#21618c",
        ).pack(side="left", padx=(0, 6))

        self.btn_load_shipments_json = ctk.CTkButton(
            toolbar, text="📂 Cargar JSON",
            command=self.on_load_shipments_json_click,
            height=30, width=115, fg_color="#475569", hover_color="#334155",
        )
        self.btn_load_shipments_json.pack(side="left", padx=(0, 6))

        self.btn_sync_shipments = ctk.CTkButton(
            toolbar, text="🚚 Procesar envíos",
            command=self.on_sync_shipments_click,
            height=30, width=135, fg_color="#0f766e", hover_color="#115e59",
        )
        self.btn_sync_shipments.pack(side="left", padx=(0, 6))

        self.btn_review_guides = ctk.CTkButton(
            toolbar, text="🔎 Revisar guías",
            command=lambda: self.controller.show_frame("ManualGuidesScreen"),
            height=30, width=125, fg_color="#7e22ce", hover_color="#6b21a8",
        )
        self.btn_review_guides.pack(side="left", padx=(0, 6))

        self.btn_upload_portal = ctk.CTkButton(
            toolbar, text="↑ Subir portal",
            command=self.on_upload_portal_click,
            height=30, width=115, fg_color="#2563eb", hover_color="#1d4ed8",
        )
        self.btn_upload_portal.pack(side="left", padx=(0, 6))

        # Tema toggle
        initial_icon = "☀" if ctk.get_appearance_mode() == "Light" else "🌙"
        self.btn_theme = ctk.CTkButton(
            toolbar, text=initial_icon, command=self._toggle_theme,
            width=36, height=30, font=("Segoe UI", 14),
            fg_color="transparent", hover_color="#333",
            border_width=1, border_color="#555",
        )
        self.btn_theme.pack(side="right")

        # ── Panel central ────────────────────────────────────────────────
        self.center_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.center_frame.grid(row=1, column=0, sticky="nsew", padx=20, pady=5)
        self.center_frame.grid_columnconfigure(0, weight=1)
        self.center_frame.grid_columnconfigure(1, weight=1)
        self.center_frame.grid_rowconfigure(0, weight=1)

        # ── Columna izquierda: Acciones ──────────────────────────────────
        self.actions_frame = ctk.CTkScrollableFrame(self.center_frame, corner_radius=10)
        self.actions_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        self.actions_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(self.actions_frame, text="Acciones", font=("Roboto Medium", 16)).pack(pady=(15, 10))

        btn_params = {"height": 40, "font": ("Roboto", 13), "corner_radius": 8}

        self.btn_scan = ctk.CTkButton(
            self.actions_frame, text="1) Escanear Pedidos (Dry-run)",
            command=self.on_scan_click, fg_color="#2ecc71", hover_color="#27ae60", **btn_params)
        self.btn_scan.pack(fill="x", padx=20, pady=(10, 5))

        self.btn_process = ctk.CTkButton(
            self.actions_frame, text="2) Procesar Detalles (3 navegadores)",
            command=self.on_process_click, fg_color="#3498db", hover_color="#2980b9", **btn_params)
        self.btn_process.pack(fill="x", padx=20, pady=5)

        self.btn_accept = ctk.CTkButton(
            self.actions_frame, text="3) Aceptar y Descargar Guías (3 navegadores)",
            command=self.on_accept_click, fg_color="#e67e22", hover_color="#d35400", **btn_params)
        self.btn_accept.pack(fill="x", padx=20, pady=5)

        self.btn_download = ctk.CTkButton(
            self.actions_frame, text="Solo descargar guías (sin aceptar)",
            command=self.on_download_click, **btn_params)
        self.btn_download.pack(fill="x", padx=20, pady=5)

        self.btn_auto_2_3 = ctk.CTkButton(
            self.actions_frame, text="2+3) Procesar + Aceptar + Descargar (3 navegadores)",
            command=self.on_auto_process_accept_click, fg_color="#D35400", hover_color="#A04000", **btn_params)
        self.btn_auto_2_3.pack(fill="x", padx=20, pady=5)

        self.btn_merge = ctk.CTkButton(
            self.actions_frame, text="4) Escanear carpeta y unir guías",
            command=self.on_merge_click, fg_color="#9b59b6", hover_color="#8e44ad", **btn_params)
        self.btn_merge.pack(fill="x", padx=20, pady=5)

        self.btn_send_print = ctk.CTkButton(
            self.actions_frame, text="✉ Enviar pedidos + copiar guías",
            command=self.on_send_print_click, fg_color="#166534", hover_color="#14532d", **btn_params)
        self.btn_send_print.pack(fill="x", padx=20, pady=5)

        self.btn_merge_days_pdf = ctk.CTkButton(
            self.actions_frame, text="📚 Fusionar días en un PDF único",
            command=self.on_merge_days_pdf_click, fg_color="#0f766e", hover_color="#115e59", **btn_params)
        self.btn_merge_days_pdf.pack(fill="x", padx=20, pady=5)

        self.btn_scan_email_folder = ctk.CTkButton(
            self.actions_frame, text="✉ Escanear carpeta de PDF para correo",
            command=self.on_scan_email_folder_click, fg_color="#166534", hover_color="#14532d", **btn_params)
        self.btn_scan_email_folder.pack(fill="x", padx=20, pady=5)

        self.btn_missing_guides = ctk.CTkButton(
            self.actions_frame, text="📦 Revisar Guías Faltantes",
            command=self.on_check_missing_click, fg_color="#16a085", hover_color="#117864", **btn_params)
        self.btn_missing_guides.pack(fill="x", padx=20, pady=5)

        self.btn_manifest = ctk.CTkButton(
            self.actions_frame, text="Generar manifiesto PDF + Excel",
            command=self.on_manifest_click, **btn_params)
        self.btn_manifest.pack(fill="x", padx=20, pady=5)
        self.btn_manifest_upload = ctk.CTkButton(
            self.actions_frame, text="Subir manifiesto al portal",
            command=self.on_manifest_upload_click, **btn_params)
        self.btn_manifest_upload.pack(fill="x", padx=20, pady=5)
        self.btn_integrity = ctk.CTkButton(
            self.actions_frame, text="Validar integridad de pedidos",
            command=self.on_integrity_click, **btn_params)
        self.btn_integrity.pack(fill="x", padx=20, pady=5)

        # ── Progreso + Cancelar ──────────────────────────────────────────
        prog_outer = ctk.CTkFrame(self.actions_frame, fg_color="transparent")
        prog_outer.pack(fill="x", padx=20, pady=(0, 10))
        self.progress_bar = ctk.CTkProgressBar(prog_outer, height=8, corner_radius=4)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", pady=(0, 5))
        prog_row = ctk.CTkFrame(prog_outer, fg_color="transparent")
        prog_row.pack(fill="x")
        prog_row.grid_columnconfigure(0, weight=1)
        self.progress_label = ctk.CTkLabel(
            prog_row, text="Listo", font=("Roboto", 11), text_color="gray", anchor="w")
        self.progress_label.grid(row=0, column=0, sticky="w")
        self.btn_cancel = ctk.CTkButton(
            prog_row, text="⏹ Detener", command=self._on_cancel_click,
            fg_color="#c0392b", hover_color="#96281b",
            width=100, height=28, font=("Roboto", 11), corner_radius=6, state="disabled")
        self.btn_cancel.grid(row=0, column=1, padx=(10, 0))

        # ── Separador + Antiguos ──────────────────────────────────────────
        ctk.CTkFrame(self.actions_frame, height=2, fg_color="gray").pack(fill="x", padx=10, pady=5)
        ctk.CTkLabel(self.actions_frame, text="Atrasados (últimos 5 días)",
                     font=("Roboto Medium", 14)).pack(pady=(0, 5))

        self.btn_scan_old = ctk.CTkButton(
            self.actions_frame, text="5) Escanear sin Enviados",
            command=self.on_scan_old_click, fg_color="#7f8c8d", hover_color="#95a5a6", **btn_params)
        self.btn_scan_old.pack(fill="x", padx=20, pady=5)

        self.btn_process_old = ctk.CTkButton(
            self.actions_frame, text="6) Procesar Atrasados",
            command=self.on_process_old_click, fg_color="#6c7a89", hover_color="#bdc3c7", **btn_params)
        self.btn_process_old.pack(fill="x", padx=20, pady=(5, 15))

        self._action_buttons = [
            self.btn_scan, self.btn_process, self.btn_accept, self.btn_download,
            self.btn_auto_2_3, self.btn_merge, self.btn_send_print, self.btn_merge_days_pdf, self.btn_scan_email_folder,
            self.btn_missing_guides,
            self.btn_load_shipments_json, self.btn_sync_shipments, self.btn_upload_portal,
            self.btn_manifest, self.btn_manifest_upload, self.btn_choose_base_dir,
            self.btn_integrity,
            self.btn_scan_old, self.btn_process_old,
        ]
        self._order_date_buttons = (
            self.btn_process, self.btn_accept, self.btn_download, self.btn_auto_2_3,
            self.btn_merge, self.btn_send_print, self.btn_sync_shipments,
            self.btn_upload_portal, self.btn_manifest, self.btn_process_old,
        )

        # ── Columna derecha: Fechas ──────────────────────────────────────
        self.dates_container = ctk.CTkFrame(self.center_frame, corner_radius=10)
        self.dates_container.grid(row=0, column=1, sticky="nsew", padx=(10, 0))
        self.dates_container.grid_rowconfigure(2, weight=1)
        self.dates_container.grid_columnconfigure(0, weight=1)

        # Badge con totales (se actualiza en refresh_dates_checkboxes)
        self.lbl_dates_title = ctk.CTkLabel(
            self.dates_container, text="Fechas con Pendientes",
            font=("Roboto Medium", 14))
        self.lbl_dates_title.grid(row=0, column=0, pady=(15, 8))

        sel_row = ctk.CTkFrame(self.dates_container, fg_color="transparent")
        sel_row.grid(row=1, column=0, sticky="ew", padx=15, pady=(0, 6))
        ctk.CTkButton(sel_row, text="✓ Todos", command=self._select_all_dates,
                      width=80, height=26, font=("Roboto", 11),
                      fg_color="#27ae60", hover_color="#1e8449", corner_radius=6
                      ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(sel_row, text="✗ Ninguno", command=self._deselect_all_dates,
                      width=80, height=26, font=("Roboto", 11),
                      fg_color="#555", hover_color="#666", corner_radius=6
                      ).pack(side="left")

        self.btn_restore_dates = ctk.CTkButton(sel_row, text="Recuperar lista anterior",
                                               command=self.on_restore_dates, width=130)
        self.btn_restore_dates.pack(side="left", padx=(6, 0))
        self._action_buttons.append(self.btn_restore_dates)

        self.dates_scroll_frame = ctk.CTkScrollableFrame(
            self.dates_container, label_text="Selecciona fechas")
        self.dates_scroll_frame.grid(row=2, column=0, sticky="nsew", padx=15, pady=(0, 15))

        self.folder_dates_actions = ctk.CTkFrame(self.dates_container, fg_color="transparent")
        self.folder_dates_actions.grid(row=3, column=0, sticky="ew", padx=15, pady=(0, 15))
        self.btn_back_to_order_dates = ctk.CTkButton(
            self.folder_dates_actions, text="Volver a pedidos", command=self.show_order_dates,
        )
        self.btn_back_to_order_dates.pack(side="left")
        self.btn_send_folder_emails = ctk.CTkButton(
            self.folder_dates_actions, text="Enviar correos", command=self.on_send_folder_emails_click,
            fg_color="#166534", hover_color="#14532d",
        )
        self.btn_send_folder_emails.pack(side="right")
        self.folder_dates_actions.grid_remove()

        # ── Log ──────────────────────────────────────────────────────────
        self.log_frame = ctk.CTkFrame(self, corner_radius=10)
        self.log_frame.grid(row=2, column=0, sticky="nsew", padx=20, pady=10)
        self.log_frame.grid_rowconfigure(1, weight=1)
        self.log_frame.grid_columnconfigure(0, weight=1)

        log_header = ctk.CTkFrame(self.log_frame, fg_color="transparent")
        log_header.grid(row=0, column=0, sticky="ew", padx=15, pady=(10, 5))
        log_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(log_header, text="Registro de Actividad",
                     font=("Roboto Medium", 14)).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(log_header, text="💾 Exportar", command=self._export_log,
                      width=85, height=26, font=("Roboto", 11),
                      fg_color="#2980b9", hover_color="#2471a3", corner_radius=6
                      ).grid(row=0, column=1, sticky="e", padx=(0, 6))
        ctk.CTkButton(log_header, text="🗑 Limpiar", command=self._clear_log,
                      width=80, height=26, font=("Roboto", 11),
                      fg_color="#555", hover_color="#666", corner_radius=6
                      ).grid(row=0, column=2, sticky="e")

        self.log_text = ctk.CTkTextbox(self.log_frame, height=90, font=("Consolas", 12))
        self.log_text.grid(row=1, column=0, sticky="nsew", padx=15, pady=(0, 15))

        ctk.CTkLabel(self, text="Desarrollado por Jose Emmanuel Quintana Torres",
                     font=("Roboto", 10), text_color="gray",
                     ).grid(row=3, column=0, pady=(0, 10))

    # ------------------------------------------------------------------
    # Helpers UI
    # ------------------------------------------------------------------

    def _set_buttons_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for btn in self._action_buttons:
            btn.configure(state=state)
        if enabled and self.folder_email_days is not None:
            for btn in self._order_date_buttons:
                btn.configure(state="disabled")
        self.btn_back_to_order_dates.configure(state=state)
        self.btn_send_folder_emails.configure(state=state if self.folder_dates_vars else "disabled")

    def _run_action(self, action_fn, *args, post_ui=None):
        self._set_buttons_enabled(False)
        self.btn_cancel.configure(state="normal", text="⏹ Detener")
        self.progress_bar.set(0)
        self.progress_label.configure(text="Iniciando...", text_color="gray")
        succeeded = [False]

        def _run():
            action_fn(*args)
            succeeded[0] = True

        def _finish():
            self._set_buttons_enabled(True)
            self.btn_cancel.configure(state="disabled", text="⏹ Detener")
            if not succeeded[0]:
                self.progress_label.configure(text="Error ✗", text_color="#e74c3c")
                return
            self.progress_bar.set(1.0)
            self.progress_label.configure(text="Completado ✔", text_color="#2ecc71")
            _play_done_sound()
            if post_ui:
                post_ui()

        self.controller.run_in_thread(_run, on_finish=_finish)

    def update_progress(self, current: int, total: int, label: str = ""):
        if total > 0:
            self.progress_bar.set(current / total)
        txt = f"{label}  ({current}/{total})" if label else f"Procesando {current}/{total}"
        self.progress_label.configure(text=txt, text_color="white")

    def _on_cancel_click(self):
        self.vm.request_cancel()
        self.btn_cancel.configure(state="disabled", text="Cancelando...")
        self.progress_label.configure(text="Cancelando...", text_color="#e67e22")

    def _toggle_theme(self):
        current = ctk.get_appearance_mode()
        new_mode = "Light" if current == "Dark" else "Dark"
        ctk.set_appearance_mode(new_mode)
        save_settings({"appearance_mode": new_mode})
        self.btn_theme.configure(text="☀" if new_mode == "Light" else "🌙")

    def _open_in_explorer(self):
        base = str(self.controller.config_obj.base_dir)
        os.makedirs(base, exist_ok=True)
        os.startfile(base)

    def _select_all_dates(self):
        variables = self.folder_dates_vars if self.folder_email_days is not None else self.selected_dates_vars
        for var in variables.values():
            var.set(True)

    def _deselect_all_dates(self):
        variables = self.folder_dates_vars if self.folder_email_days is not None else self.selected_dates_vars
        for var in variables.values():
            var.set(False)

    def _clear_log(self):
        self.log_text.delete("1.0", tk.END)

    def _export_log(self):
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
        filepath = filedialog.asksaveasfilename(
            title="Guardar log como...",
            defaultextension=".txt",
            initialfile=f"LOG_{ts}.txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
            initialdir=str(self.controller.config_obj.base_dir),
        )
        if filepath:
            content = self.log_text.get("1.0", tk.END)
            try:
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(content)
                show_success(self, "Log exportado", f"Guardado en:\n{filepath}")
            except Exception as e:
                show_error(self, "Error", f"No se pudo guardar el log:\n{e}")

    def _get_selected_dates(self) -> list:
        return [d for d, var in self.selected_dates_vars.items() if var.get()]

    def _get_pdf_merge_dates(self) -> list:
        variables = self.folder_dates_vars if self.folder_email_days is not None else self.selected_dates_vars
        return [d for d, var in variables.items() if var.get()]

    def show_order_dates(self):
        selected = self._get_selected_dates()
        self.refresh_dates_checkboxes()
        for day in selected:
            if day in self.selected_dates_vars:
                self.selected_dates_vars[day].set(True)

    def choose_base_dir(self):
        folder = filedialog.askdirectory(
            title="Selecciona carpeta base",
            initialdir=str(self.controller.config_obj.base_dir),
        )
        if folder:
            self.base_dir_var.set(folder)
            self.controller.config_obj.base_dir = Path(folder)
            save_settings({"base_dir": folder})
            if self.folder_email_days is not None:
                self.show_folder_dates({})
                self.on_scan_email_folder_click()
            else:
                show_info(self, "Carpeta actualizada", f"Carpeta base cambiada a:\n{folder}")

    def append_log_screen(self, msg: str):
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)

    def refresh_dates_checkboxes(self):
        previous = {date: var.get() for date, var in self.selected_dates_vars.items()}
        self.folder_email_days = None
        self.folder_dates_vars.clear()
        self.folder_dates_actions.grid_remove()
        self.dates_scroll_frame.configure(label_text="Selecciona fechas")
        self._set_buttons_enabled(True)
        for widget in self.dates_scroll_frame.winfo_children():
            widget.destroy()
        self.selected_dates_vars.clear()

        dates_summary = self.vm.get_dates_summary()

        # Actualizar badge
        if dates_summary:
            total_orders = sum(count for _, count in dates_summary)
            self.lbl_dates_title.configure(
                text=f"Fechas con Pendientes\n{total_orders} pedidos · {len(dates_summary)} fecha(s)"
            )
        else:
            self.lbl_dates_title.configure(text="Fechas con Pendientes\n(Sin pendientes)")

        if not dates_summary:
            ctk.CTkLabel(self.dates_scroll_frame,
                         text="Sin pedidos cargados. Escanea o recupera la lista anterior.", text_color="gray", wraplength=320,
                         ).pack(anchor="w", pady=5)
            return

        for fecha, count in dates_summary:
            var = ctk.BooleanVar(master=self, value=previous.get(fecha, False))
            self.selected_dates_vars[fecha] = self._add_date_checkbox(
                f"{fecha}  →  {count} pedidos", variable=var
            )

    def _add_date_checkbox(self, text, enabled=True, variable=None):
        var = variable or ctk.BooleanVar(master=self, value=False)
        ctk.CTkCheckBox(
            self.dates_scroll_frame, text=text, variable=var,
            state="normal" if enabled else "disabled",
        ).pack(anchor="w", pady=5)
        return var

    def show_folder_dates(self, days):
        self.folder_email_days = days
        self.folder_dates_vars.clear()
        for widget in self.dates_scroll_frame.winfo_children():
            widget.destroy()
        self.lbl_dates_title.configure(text="Fechas con PDF guardados")
        self.dates_scroll_frame.configure(label_text="Selecciona los días para enviar por correo")
        if not days:
            ctk.CTkLabel(
                self.dates_scroll_frame, text="No se encontraron PDF de pedidos ni manifiestos.",
                text_color="gray", wraplength=310, justify="left",
            ).pack(anchor="w", pady=5)
        for day, files in days.items():
            if files.problem:
                self._add_date_checkbox(day, enabled=False)
                ctk.CTkLabel(
                    self.dates_scroll_frame, text=files.problem, text_color="gray",
                    wraplength=310, justify="left",
                ).pack(anchor="w", padx=(26, 0))
            else:
                self.folder_dates_vars[day] = self._add_date_checkbox(f"{day}  →  Pedidos + manifiesto")
        self.folder_dates_actions.grid()
        self._set_buttons_enabled(True)

    # ------------------------------------------------------------------
    # Handlers de botones
    # ------------------------------------------------------------------

    def on_scan_click(self):
        self.controller.append_log("=== Iniciando escaneo ===")

        def _do():
            self.vm.scan_orders()

        def _after():
            self.refresh_dates_checkboxes()
            self.controller.append_log("=== Escaneo terminado ===")
            self.controller.after(
                0, lambda: show_success(
                    self, "Escaneo completado",
                    "Lista guardada automáticamente.\n(backup anterior en orders_auto_save.bak.json)"
                )
            )

        self._run_action(_do, post_ui=_after)

    def on_restore_dates(self):
        if not Path(_AUTO_SAVE_BACKUP).is_file():
            show_warning(self, "Sin respaldo", "No existe una lista anterior guardada.")
            return
        if not show_confirm(self, "Recuperar lista", "El respaldo puede contener pedidos ya aceptados. ¿Cargarlo para revisar las fechas?"):
            return
        self.vm.load_orders_json(_AUTO_SAVE_BACKUP)
        self.refresh_dates_checkboxes()
        self.controller.append_log("Lista anterior recuperada. Verifica el estado actual de los pedidos.")

    def on_integrity_click(self):
        dates = self._get_selected_dates()
        if not dates:
            show_warning(self, "Sin fechas", "Selecciona las fechas para validar.")
            return
        def done():
            show_success(self, "Integridad validada", "Todos los pedidos seleccionados superaron la conciliación. Consulta el registro.")
        self.vm._reset_cancel()
        self._run_action(self.vm.validate_integrity, dates, post_ui=done)

    def on_process_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para procesar.")
            return
        self.controller.append_log(
            f"=== Procesando detalles para fechas: {', '.join(selected_dates)} ===")

        def _do():
            self.vm.process_details_dry_run(selected_dates)

        def _after():
            self.controller.append_log("=== Proceso Fase 1 completado ===")
            stats = self.vm.get_batch_stats(selected_dates)
            msg = f"Detalles procesados.\n\n{_stats_msg(stats)}"
            self.controller.after(0, lambda: show_success(self, "Fase 1 completada", msg))

        self._run_action(_do, post_ui=_after)

    def on_accept_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para aceptar guías.")
            return

        # ── Confirmación antes de aceptar pedidos reales ──
        total = sum(
            len(self.vm.days[d].orders) for d in selected_dates if d in self.vm.days
        )
        if not show_confirm(
            self, "Confirmar Fase 2",
            f"Se procesarán detalles, se ACEPTARÁN y descargarán las guías de {total} pedidos en Liverpool.\n"
            f"Fechas: {', '.join(selected_dates)}\n\n¿Continuar?"
        ):
            return

        self.controller.append_log(
            f"=== Fase 2: Aceptar + descargar guías para: {', '.join(selected_dates)} ===")

        def _do():
            self.vm.accept_and_download_labels(selected_dates)

        def _after():
            self.controller.append_log("=== Proceso Fase 2 completado ===")
            stats = self.vm.get_batch_stats(selected_dates)
            msg = f"Guías descargadas.\n\n{_stats_msg(stats)}"
            self.controller.after(0, lambda: show_success(self, "Fase 2 completada", msg))

        self._run_action(_do, post_ui=_after)

    def on_download_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Carga la lista de pedidos y selecciona al menos una fecha para descargar guías.")
            return
        self.controller.append_log(
            f"=== Solo descargar guías (sin aceptar): {', '.join(selected_dates)} ===")

        def _do():
            self.vm.download_labels(selected_dates)

        def _after():
            self.controller.append_log("=== Descarga de guías finalizada; revisa el registro para ver faltantes ===")
            show_info(
                self, "Descarga finalizada",
                "Se consultaron los documentos de los pedidos seleccionados.\n"
                "Las guías disponibles y el PDF unido están en la carpeta de cada fecha.\n"
                "Revisa el registro para ver guías faltantes o errores.")

        self._run_action(_do, post_ui=_after)

    def on_auto_process_accept_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para el proceso automático.")
            return

        # Confirmación para auto también (incluye aceptar pedidos reales)
        total = sum(
            len(self.vm.days[d].orders) for d in selected_dates if d in self.vm.days
        )
        if total > 0 and not show_confirm(
            self, "Confirmar proceso automático",
            f"El proceso automático ACEPTARÁ {total} pedidos.\n¿Continuar?"
        ):
            return

        self.controller.append_log(
            f"=== PROCESO AUTOMÁTICO (2+3) para: {', '.join(selected_dates)} ===")

        def _do():
            self.controller.append_log("--- [Auto] Paso 1: Procesar Detalles ---")
            self.vm.process_details_dry_run(selected_dates)
            self.controller.append_log("--- [Auto] Paso 2: Aceptar y Descargar ---")
            self.vm.accept_and_download_labels(selected_dates)

        def _after():
            self.controller.append_log("=== PROCESO AUTOMÁTICO COMPLETADO ===")
            stats = self.vm.get_batch_stats(selected_dates)
            msg = f"Fases 2 y 3 ejecutadas correctamente.\n\n{_stats_msg(stats)}"
            self.controller.after(0, lambda: show_success(self, "Proceso automático completado", msg))

        self._run_action(_do, post_ui=_after)

    def on_check_missing_click(self):
        initial_dir = str(self.controller.config_obj.base_dir) if self.controller.config_obj.base_dir.exists() else None
        filepath = filedialog.askopenfilename(
            title="Seleccionar Excel de Guías Faltantes",
            initialdir=initial_dir,
            filetypes=[("Archivos Excel", "*.xlsx"), ("Todos los archivos", "*.*")]
        )
        if not filepath:
            return

        self.controller.append_log(f"=== Revisando Guías Faltantes desde: {filepath} ===")

        result_holder = [None]

        def _do():
            result_holder[0] = self.vm.process_missing_guides(filepath)

        def _after():
            res = result_holder[0] or {}
            total = res.get("total", 0)
            downloaded = res.get("downloaded", 0)
            still_missing = res.get("still_missing", 0)
            f1 = res.get("file1")
            f2 = res.get("file2")

            msg_parts = [
                f"Total de pedidos revisados: {total}",
                f"Guías nuevas recuperadas: {downloaded}",
            ]
            if still_missing > 0:
                msg_parts.append(f"Aún pendientes en Liverpool: {still_missing}")
            else:
                msg_parts.append("¡Todas las guías pendientes quedaron completas!")

            if f1:
                msg_parts.append(f"\n📄 Archivo 1 (nuevas unidas):\n{f1}")
            if f2:
                msg_parts.append(f"\n📚 Archivo 2 (todas unidas):\n{f2}")

            full_msg = "\n".join(msg_parts)
            self.controller.append_log("=== Proceso de Guías Faltantes Finalizado ===")
            self.controller.append_log(full_msg)
            self.controller.after(
                0, lambda: show_success(self, "Revisión de Guías Faltantes", full_msg)
            )

        self._run_action(_do, post_ui=_after)

    def on_upload_portal_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para subir al portal.")
            return
        result_holder = [None]
        self.controller.append_log(f"=== Subiendo al portal: {', '.join(selected_dates)} ===")

        def _do():
            result_holder[0] = self.vm.upload_to_portal(selected_dates)

        def _after():
            result = result_holder[0]
            if not result:
                return
            message = (
                f"Pedidos recibidos: {result.get('imported_orders', 0)}\n"
                f"Guías recibidas: {result.get('imported_shipments', 0)}"
            )
            self.controller.append_log(message)
            self.controller.after(0, lambda: show_success(self, "Portal actualizado", message))

        self._run_action(_do, post_ui=_after)

    def on_manifest_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Carga los pedidos y selecciona las fechas del manifiesto.")
            return
        files = []

        def generate():
            files.extend(self.vm.export_manifests(selected_dates))

        def done():
            show_success(self, "Manifiesto generado", "Se conservaron las marcas existentes.\n\n" + "\n".join(files))

        self._run_action(generate, post_ui=done)

    def on_manifest_upload_click(self):
        path = filedialog.askopenfilename(title="Selecciona el manifiesto revisado", filetypes=[("Manifiesto Excel", "*.xlsx")], initialdir=str(self.controller.config_obj.base_dir))
        if not path:
            return
        from shipping_manifest import read_manifest
        try:
            manifest = read_manifest(path)
        except Exception as error:
            show_error(self, "Revisa el manifiesto", str(error))
            return
        sent = sum(row["sent"] for row in manifest["rows"])
        message = (f"Archivo: {Path(path).name}\nEnviadas: {sent}\nNo enviadas: {len(manifest['rows'])-sent}\n"
                   f"Pendientes sin modificar: {manifest['pending']}\n\n"
                   "Se registrarán las fechas declaradas por almacén. El rastreo de la paquetería se conserva.\n¿Subir al portal?")
        if not show_confirm(self, "Confirmar manifiesto", message):
            return
        result = [None]

        def upload():
            result[0] = self.vm.upload_manifest(manifest["rows"])

        def done():
            response = result[0]
            message = f"Guías registradas: {response.get('updated', 0)}\nSin cambios: {response.get('unchanged', 0)}"
            self.controller.append_log("[MANIFIESTO] " + message)
            show_success(self, "Salidas registradas en el portal", message)

        self._run_action(upload, post_ui=done)

    def on_load_shipments_json_click(self):
        if not os.path.exists(AUTO_SAVE_PATH):
            show_warning(self, "JSON no encontrado", f"No existe:\n{AUTO_SAVE_PATH}")
            return
        self.vm.load_orders_json(AUTO_SAVE_PATH)
        self.refresh_dates_checkboxes()
        total = sum(len(batch.orders) for batch in self.vm.days.values())
        self.controller.append_log(f"JSON cargado: {total} pedidos. Selecciona las fechas a procesar.")
        show_success(self, "JSON cargado", f"{total} pedidos disponibles.\nAhora selecciona las fechas que quieres procesar.")

    def on_sync_shipments_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Primero carga el JSON y selecciona al menos una fecha.")
            return
        total = sum(len(self.vm.days[date].orders) for date in selected_dates if date in self.vm.days)
        if not show_confirm(
            self, "Leer información de envío",
            f"Se abrirán {total} pedidos de {len(selected_dates)} fecha(s) para consultar la pestaña Envío.\n"
            "Se generará el manifiesto PDF + Excel con las guías capturadas.\nNo se aceptarán pedidos.\n\n¿Continuar?",
        ):
            return

        result_holder = [None]
        self.controller.append_log(f"=== Consultando Envío para: {', '.join(selected_dates)} ===")

        def _do():
            result_holder[0] = self.vm.sync_shipments(selected_dates)

        def _after():
            result = result_holder[0]
            if not result:
                return
            message = (
                f"Pedidos revisados: {result['orders']}\n"
                f"Pedidos con guía: {result['orders_with_shipments']}\n"
                f"Guías encontradas: {result['shipments']}\n"
                f"Pedidos sin lectura válida o con error: {result['errors']}\n\n"
                "Manifiesto PDF y Excel guardado en la carpeta de cada fecha."
            )
            self.controller.append_log("=== Información de envío guardada en orders_auto_save.json ===")
            self.controller.after(0, lambda: show_success(self, "Envíos actualizados", message))

        self._run_action(_do, post_ui=_after)

    def on_send_print_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para enviar.")
            return
        if not show_confirm(
            self,
            "Confirmar envío",
            "Cecilia y Almacén U4U recibirán el PDF de pedidos y el manifiesto de cada fecha. "
            "Si rebasan el límite juntos, se enviarán por separado. Si un PDF rebasa el límite por sí solo, "
            "el programa intentará comprimir su copia para el correo. Las guías unidas se copiarán a imprimir. "
            "Este botón no bloqueará el envío por faltantes de integridad; solo requiere que existan los PDFs.\n\n"
            f"Fechas: {', '.join(selected_dates)}\n\n¿Continuar?",
        ):
            return

        result_holder = [None]
        self.controller.append_log(f"=== Enviando pedidos para: {', '.join(selected_dates)} ===")

        def _do():
            result_holder[0] = self.vm.send_print_files_and_copy_guides(selected_dates, validate=False)

        def _after():
            result = result_holder[0]
            if not result:
                return
            recipients = ", ".join(result["recipients"])
            message = (
                f"{result['sent']} correo(s) enviado(s) a {recipients}.\n"
                f"{result['manifests_attached']} archivo(s) de manifiesto adjunto(s).\n"
                f"{result['copied']} archivo(s) de guías copiado(s) a la carpeta imprimir."
            )
            self.controller.append_log("=== Envío y copia completados ===")
            self.controller.after(0, lambda: show_success(self, "Proceso completado", message))

        self._run_action(_do, post_ui=_after)

    def on_merge_days_pdf_click(self):
        selected_dates = self._get_pdf_merge_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona los días que quieres fusionar.")
            return
        if not show_confirm(
            self,
            "Fusionar días",
            "Se combinarán los PDFs de pedidos, manifiestos y guías de las fechas seleccionadas "
            "en un solo archivo. No se enviará ningún correo.\n\n"
            f"Fechas: {', '.join(selected_dates)}\n\n¿Continuar?",
        ):
            return

        result_holder = [None]
        self.controller.append_log(
            f"=== Fusionando PDFs de días: {', '.join(selected_dates)} ==="
        )

        def _do():
            result_holder[0] = self.vm.merge_days_pdfs(selected_dates)

        def _after():
            output = result_holder[0]
            self.controller.append_log(f"=== PDF único creado: {output} ===")
            self.controller.after(
                0,
                lambda: show_success(
                    self,
                    "PDF único creado",
                    f"Se combinaron pedidos, manifiestos y guías.\n\n{output}",
                ),
            )

        self._run_action(_do, post_ui=_after)

    def on_scan_email_folder_click(self):
        folder = self.controller.config_obj.base_dir
        inventory = [None]
        self._set_buttons_enabled(False)
        self.progress_label.configure(text="Buscando PDF en la carpeta…", text_color="gray")

        def scan():
            inventory[0] = scan_print_email_folder(folder)

        def show_dates():
            if inventory[0] is None:
                self._set_buttons_enabled(True)
                self.progress_label.configure(text="Error al leer la carpeta", text_color="#e74c3c")
                return
            self.show_folder_dates(inventory[0])
            self.progress_label.configure(text="Listo", text_color="gray")
            self.controller.append_log(f"[PDF] Se encontraron {len(inventory[0])} fecha(s) en {folder}.")

        self.controller.run_in_thread(scan, on_finish=show_dates)

    def on_send_folder_emails_click(self):
        days = self.folder_email_days
        selected_dates = [day for day, var in self.folder_dates_vars.items() if var.get()]
        if not selected_dates:
            show_warning(self, "Sin fechas", "Marca al menos un día con PDF de pedidos y manifiesto.")
            return
        if not show_confirm(
            self, "Confirmar envío",
            "Cecilia y Almacén U4U recibirán el PDF de pedidos y el manifiesto de cada día marcado. "
            "Si rebasan el límite juntos, se enviarán por separado. Si un PDF rebasa el límite por sí solo, "
            "el programa intentará comprimir su copia para el correo.\n\n"
            + ", ".join(selected_dates),
        ):
            return

        result_holder = [None]
        self.controller.append_log(f"=== Envío desde carpeta para {', '.join(selected_dates)} ===")

        def send():
            result_holder[0] = self.vm.send_print_files_from_folder(days, selected_dates)

        def done():
            result = result_holder[0]
            recipients = ", ".join(result["recipients"])
            message = f"{result['sent']} correo(s) enviado(s) a {recipients}."
            self.controller.append_log(message)
            show_success(self, "Envío completado", message)

        self._run_action(send, post_ui=done)

    def on_merge_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para unir guías.")
            return
        self.controller.append_log(
            f"=== Fase 3: Uniendo guías para: {', '.join(selected_dates)} ===")

        def _do():
            self.vm.merge_labels(selected_dates)

        def _after():
            self.controller.append_log("=== Fase 3 completada ===")
            self.controller.after(
                0, lambda: show_success(self, "Guías unidas",
                                        "PDF unificado generado.\nRevisa GUIAS_<fecha>.pdf en la carpeta del día."))

        self._run_action(_do, post_ui=_after)

    def on_scan_old_click(self):
        self.controller.append_log("=== Escaneando atrasados de los últimos 5 días (sin Enviados) ===")
        result_holder = [None]

        def _do_wrapper():
            result_holder[0] = self.vm.scan_old_orders_5_days_ago()

        def _after():
            self.controller.after(0, self.refresh_dates_checkboxes)
            date_str = result_holder[0] or "?"
            self.controller.append_log(f"=== Escaneo de antiguos ({date_str}) finalizado ===")
            self.controller.after(
                0, lambda: show_success(self, "Escaneo completado", f"Pedidos antiguos en:\n{date_str}"))

        self._run_action(_do_wrapper, post_ui=_after)

    def on_process_old_click(self):
        selected_dates = self._get_selected_dates()
        if not selected_dates:
            show_warning(self, "Sin fechas", "Selecciona al menos una fecha para procesar atrasados.")
            return
        self.controller.append_log(f"=== Procesando Atrasados para: {', '.join(selected_dates)} ===")

        def _do():
            self.vm.process_old_orders_execution(selected_dates)

        def _after():
            self.controller.append_log("=== Proceso de Atrasados completado ===")
            stats = self.vm.get_batch_stats(selected_dates)
            msg = f"Screenshots, guías y manifiestos generados.\n\n{_stats_msg(stats)}"
            self.controller.after(
                0, lambda: show_success(self, "Proceso de atrasados completado", msg))

        self._run_action(_do, post_ui=_after)


# ══════════════════════════════════════════════════════════════════════
#  ReprocessScreen
# ══════════════════════════════════════════════════════════════════════

class ReprocessScreen(ctk.CTkFrame):
    def __init__(self, parent, controller):
        super().__init__(parent)
        self.controller = controller
        self.vm = controller.vm
        self.selected_dates_vars = {}
        self._action_buttons: list = []
        self._build_ui()

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # ── Header ──────────────────────────────────────────────────────
        self.header = ctk.CTkFrame(self, corner_radius=10)
        self.header.grid(row=0, column=0, sticky="ew", padx=20, pady=20)

        ctk.CTkLabel(
            self.header,
            text="Reprocesar pedidos por día (aceptar pendientes / descargar aceptados)",
            font=("Roboto Medium", 18)
        ).pack(pady=10)

        self.btns_frame = ctk.CTkFrame(self.header, fg_color="transparent")
        self.btns_frame.pack(fill="x", padx=20, pady=(0, 5))

        self.btn_load_last = ctk.CTkButton(
            self.btns_frame, text="⚡ Cargar último guardado",
            command=self.on_load_last_saved,
            fg_color="#16a085", hover_color="#1abc9c",
        )
        self.btn_load_last.pack(side="left", padx=(0, 6))

        self.btn_load = ctk.CTkButton(
            self.btns_frame, text="📂 Cargar JSON(s)",
            command=self.on_load_json,
            fg_color="#f39c12", hover_color="#e67e22"
        )
        self.btn_load.pack(side="left", padx=(0, 6))

        self.btn_run_reprocess = ctk.CTkButton(
            self.btns_frame, text="Reprocesar día",
            command=self.on_run_reprocess,
            fg_color="#e74c3c", hover_color="#c0392b"
        )
        self.btn_run_reprocess.pack(side="left", padx=(0, 6))

        self.btn_back = ctk.CTkButton(
            self.btns_frame, text="← Volver",
            command=lambda: self.controller.show_frame("MainScreen"),
            fg_color="gray"
        )
        self.btn_back.pack(side="right", padx=10)

        self._action_buttons = [self.btn_load_last, self.btn_load, self.btn_run_reprocess]

        # ── Progreso + Cancelar ──────────────────────────────────────────
        prog_frame = ctk.CTkFrame(self.header, fg_color="transparent")
        prog_frame.pack(fill="x", padx=20, pady=(5, 10))

        self.progress_bar = ctk.CTkProgressBar(prog_frame, height=8, corner_radius=4)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", pady=(0, 5))

        prog_row = ctk.CTkFrame(prog_frame, fg_color="transparent")
        prog_row.pack(fill="x")
        prog_row.grid_columnconfigure(0, weight=1)

        self.progress_label = ctk.CTkLabel(
            prog_row, text="Listo", font=("Roboto", 11), text_color="gray", anchor="w")
        self.progress_label.grid(row=0, column=0, sticky="w")

        self.btn_cancel = ctk.CTkButton(
            prog_row, text="⏹ Detener", command=self._on_cancel_click,
            fg_color="#c0392b", hover_color="#96281b",
            width=100, height=28, font=("Roboto", 11), corner_radius=6, state="disabled")
        self.btn_cancel.grid(row=0, column=1, padx=(10, 0))

        # ── Lista de fechas ──────────────────────────────────────────────
        self.mid_frame = ctk.CTkFrame(self)
        self.mid_frame.grid(row=1, column=0, sticky="nsew", padx=20, pady=10)
        self.mid_frame.grid_rowconfigure(1, weight=1)
        self.mid_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.mid_frame, text="Fechas en archivo cargado:", font=("Roboto Medium", 14)
        ).grid(row=0, column=0, sticky="w", padx=10, pady=5)

        self.dates_scroll = ctk.CTkScrollableFrame(self.mid_frame, height=200)
        self.dates_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=10)

        # ── Log ──────────────────────────────────────────────────────────
        self.log_frame = ctk.CTkFrame(self)
        self.log_frame.grid(row=2, column=0, sticky="nsew", padx=20, pady=10)
        self.log_frame.grid_rowconfigure(1, weight=1)
        self.log_frame.grid_columnconfigure(0, weight=1)

        log_header = ctk.CTkFrame(self.log_frame, fg_color="transparent")
        log_header.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 5))
        log_header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(log_header, text="Registro de Actividad",
                     font=("Roboto Medium", 14)).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(log_header, text="💾 Exportar", command=self._export_log,
                      width=85, height=26, font=("Roboto", 11),
                      fg_color="#2980b9", hover_color="#2471a3", corner_radius=6
                      ).grid(row=0, column=1, sticky="e", padx=(0, 6))
        ctk.CTkButton(log_header, text="🗑 Limpiar", command=self._clear_log,
                      width=80, height=26, font=("Roboto", 11),
                      fg_color="#555", hover_color="#666", corner_radius=6
                      ).grid(row=0, column=2, sticky="e")

        self.log_text = ctk.CTkTextbox(self.log_frame, font=("Consolas", 12))
        self.log_text.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _set_buttons_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for btn in self._action_buttons:
            btn.configure(state=state)

    def update_progress(self, current: int, total: int, label: str = ""):
        if total > 0:
            # El contador de pedidos puede llegar al total mientras aún
            # continúan reintentos, manifiestos y PDFs finales. El 100% lo
            # reserva _finish cuando la acción completa realmente terminó.
            fraction = current / total
            self.progress_bar.set(min(fraction, 0.96) if current >= total else fraction)
        txt = f"{label}  ({current}/{total})" if label else f"Procesando {current}/{total}"
        if current >= total:
            txt += " · finalizando archivos..."
        self.progress_label.configure(text=txt, text_color="white")

    def _on_cancel_click(self):
        self.vm.request_cancel()
        self.btn_cancel.configure(state="disabled", text="Cancelando...")
        self.progress_label.configure(text="Cancelando...", text_color="#e67e22")

    def _clear_log(self):
        self.log_text.delete("1.0", tk.END)

    def _export_log(self):
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
        filepath = filedialog.asksaveasfilename(
            title="Guardar log como...", defaultextension=".txt",
            initialfile=f"LOG_{ts}.txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if filepath:
            content = self.log_text.get("1.0", tk.END)
            try:
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(content)
                show_success(self, "Log exportado", f"Guardado en:\n{filepath}")
            except Exception as e:
                show_error(self, "Error", f"No se pudo guardar el log:\n{e}")

    def append_log_screen(self, msg: str):
        self.log_text.insert(tk.END, msg + "\n")
        self.log_text.see(tk.END)

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def on_load_last_saved(self):
        if not os.path.exists(AUTO_SAVE_PATH):
            show_warning(self, "Archivo no encontrado",
                         f"No existe el archivo auto-guardado:\n{AUTO_SAVE_PATH}")
            return
        try:
            self.controller.append_log(f"Cargando último guardado: {AUTO_SAVE_PATH}")
            self.vm.load_orders_json(AUTO_SAVE_PATH)
            self._refresh_dates()
            show_success(self, "Carga exitosa", "Último auto-guardado cargado correctamente.")
        except Exception as e:
            show_error(self, "Error de carga", f"No se pudo cargar el archivo:\n{e}")

    def on_load_json(self):
        filepaths = filedialog.askopenfilenames(
            title="Seleccionar uno o más JSON de pedidos",
            filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")]
        )
        if not filepaths:
            return
        try:
            self.controller.append_log(
                f"Combinando {len(filepaths)} JSON de pedidos: "
                + ", ".join(Path(path).name for path in filepaths)
            )
            self.vm.load_and_merge_orders_json(list(filepaths))
            self._refresh_dates()
            total = sum(len(batch.orders) for batch in self.vm.days.values())
            show_success(self, "JSON combinados", f"{total} pedidos disponibles para reprocesar.")
        except Exception as e:
            show_error(self, "Error de carga", f"No se pudo cargar el archivo:\n{e}")

    def _refresh_dates(self):
        for w in self.dates_scroll.winfo_children():
            w.destroy()
        self.selected_dates_vars.clear()
        summary = self.vm.get_dates_summary()
        if not summary:
            ctk.CTkLabel(self.dates_scroll, text="No hay pedidos cargados.").pack()
            return
        for fecha, count in summary:
            var = ctk.BooleanVar(value=True)
            cb = ctk.CTkCheckBox(self.dates_scroll,
                                 text=f"{fecha} ({count} pedidos)", variable=var)
            cb.pack(anchor="w", pady=2)
            self.selected_dates_vars[fecha] = var

    def on_run_reprocess(self):
        selected = [d for d, var in self.selected_dates_vars.items() if var.get()]
        if not selected:
            show_warning(self, "Sin fechas", "Selecciona fechas para reprocesar.")
            return

        self.controller.append_log(f"Iniciando REPROCESO para: {len(selected)} fechas.")
        self._set_buttons_enabled(False)
        self.btn_cancel.configure(state="normal", text="⏹ Detener")
        self.progress_bar.set(0)
        self.progress_label.configure(text="Iniciando...", text_color="gray")

        def _do():
            self.vm.reprocess_orders_json(selected)

        def _finish():
            self._set_buttons_enabled(True)
            self.btn_cancel.configure(state="disabled", text="⏹ Detener")
            self.progress_bar.set(1.0)
            self.progress_label.configure(text="Completado ✔", text_color="#2ecc71")
            _play_done_sound()
            self.controller.append_log("Reproceso completado.")
            stats = self.vm.get_batch_stats(selected)
            msg = f"Pedidos reprocesados.\n\n{_stats_msg(stats)}"
            self.controller.after(
                0, lambda: show_success(self, "Reproceso completado", msg))

        self.controller.run_in_thread(_do, on_finish=_finish)


# ══════════════════════════════════════════════════════════════════════
#  ManualGuidesScreen
# ══════════════════════════════════════════════════════════════════════

class ManualGuidesScreen(ctk.CTkFrame):
    """
    Revisa con el navegador de esta máquina las guías que el portal no puede leer.

    El portal entrega un JSON con las guías pendientes, aquí se abren una por una en
    Edge para leer la barra de avance de la paquetería, y el mismo archivo se guarda
    con el estado de cada una para volver a subirlo en el portal.
    """

    def __init__(self, parent, controller):
        super().__init__(parent)
        self.controller = controller
        self.vm = controller.vm
        self._document: dict = {}
        self._guides: list = []
        self._status_vars: dict = {}
        self._action_buttons: list = []
        self._build_ui()

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self.header = ctk.CTkFrame(self, corner_radius=10)
        self.header.grid(row=0, column=0, sticky="ew", padx=20, pady=20)

        ctk.CTkLabel(
            self.header, text="Revisar Guías Manualmente (Navegador)",
            font=("Roboto Medium", 18)
        ).pack(pady=(10, 0))

        ctk.CTkLabel(
            self.header,
            text="Descarga el JSON desde el portal (Seguimientos → Descargar guías), revísalo aquí y súbelo de vuelta.",
            font=("Roboto", 11), text_color="gray"
        ).pack(pady=(2, 8))

        btns = ctk.CTkFrame(self.header, fg_color="transparent")
        btns.pack(fill="x", padx=20, pady=(0, 5))

        self.btn_load = ctk.CTkButton(
            btns, text="📂 Cargar JSON del portal", command=self.on_load_json,
            fg_color="#f39c12", hover_color="#e67e22", width=190,
        )
        self.btn_load.pack(side="left", padx=(0, 6))

        self.btn_review = ctk.CTkButton(
            btns, text="🌐 Revisar con navegador", command=self.on_review_click,
            fg_color="#8e44ad", hover_color="#732d91", width=185,
        )
        self.btn_review.pack(side="left", padx=(0, 6))

        self.btn_save = ctk.CTkButton(
            btns, text="💾 Guardar JSON revisado", command=self.on_save_click,
            fg_color="#16a085", hover_color="#1abc9c", width=185,
        )
        self.btn_save.pack(side="left", padx=(0, 6))

        self.btn_back = ctk.CTkButton(
            btns, text="← Volver", command=lambda: self.controller.show_frame("MainScreen"),
            fg_color="gray", width=90,
        )
        self.btn_back.pack(side="right", padx=10)

        self._action_buttons = [self.btn_load, self.btn_review, self.btn_save]

        prog_frame = ctk.CTkFrame(self.header, fg_color="transparent")
        prog_frame.pack(fill="x", padx=20, pady=(5, 10))

        self.progress_bar = ctk.CTkProgressBar(prog_frame, height=8, corner_radius=4)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", pady=(0, 5))

        prog_row = ctk.CTkFrame(prog_frame, fg_color="transparent")
        prog_row.pack(fill="x")
        prog_row.grid_columnconfigure(0, weight=1)

        self.progress_label = ctk.CTkLabel(
            prog_row, text="Sin guías cargadas", font=("Roboto", 11),
            text_color="gray", anchor="w")
        self.progress_label.grid(row=0, column=0, sticky="w")

        self.btn_cancel = ctk.CTkButton(
            prog_row, text="⏹ Detener", command=self._on_cancel_click,
            fg_color="#c0392b", hover_color="#96281b",
            width=100, height=28, font=("Roboto", 11), corner_radius=6, state="disabled")
        self.btn_cancel.grid(row=0, column=1, padx=(10, 0))

        self.list_frame = ctk.CTkFrame(self)
        self.list_frame.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 20))
        self.list_frame.grid_rowconfigure(1, weight=1)
        self.list_frame.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self.list_frame, text="Guías por revisar", font=("Roboto Medium", 14)
        ).grid(row=0, column=0, sticky="w", padx=10, pady=5)

        self.guides_scroll = ctk.CTkScrollableFrame(self.list_frame)
        self.guides_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.guides_scroll.grid_columnconfigure(0, weight=1)

        self._refresh_guides()

    def _set_buttons_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for btn in self._action_buttons:
            btn.configure(state=state)

    def _on_cancel_click(self):
        self.vm.request_cancel()
        self.btn_cancel.configure(state="disabled", text="Cancelando...")
        self.progress_label.configure(text="Cancelando...", text_color="#e67e22")

    def _refresh_guides(self):
        for widget in self.guides_scroll.winfo_children():
            widget.destroy()
        self._status_vars.clear()

        if not self._guides:
            ctk.CTkLabel(
                self.guides_scroll,
                text="Carga el JSON que descargaste del portal para empezar.",
                text_color="gray",
            ).pack(pady=20)
            return

        from guide_review import STATUS_LABELS

        options = ["(sin revisar)"] + [STATUS_LABELS[key] for key in STATUS_LABELS]
        for index, guide in enumerate(self._guides):
            row = ctk.CTkFrame(self.guides_scroll, corner_radius=8)
            row.pack(fill="x", padx=5, pady=4)
            row.grid_columnconfigure(1, weight=1)

            ctk.CTkLabel(
                row, text=f"{guide.get('carrier', '')}\n#{guide.get('order_id', '')}",
                font=("Roboto Medium", 11), width=110, justify="left", anchor="w",
            ).grid(row=0, column=0, rowspan=2, padx=(12, 8), pady=8, sticky="w")

            ctk.CTkLabel(
                row, text=guide.get("tracking_number", ""), font=("Consolas", 12), anchor="w",
            ).grid(row=0, column=1, sticky="w", pady=(8, 0))

            detail = guide.get("detalle_revisado") or guide.get("detalle_actual") or ""
            ctk.CTkLabel(
                row, text=detail[:110], font=("Roboto", 10), text_color="gray", anchor="w",
            ).grid(row=1, column=1, sticky="w", pady=(0, 8))

            current = guide.get("estado_revisado", "")
            var = tk.StringVar(value=STATUS_LABELS.get(current, "(sin revisar)"))
            self._status_vars[index] = var
            ctk.CTkOptionMenu(
                row, values=options, variable=var, width=155,
                command=lambda choice, i=index: self._on_status_change(i, choice),
            ).grid(row=0, column=2, rowspan=2, padx=6, pady=8)

            ctk.CTkButton(
                row, text="Abrir", width=62, height=28, font=("Roboto", 11),
                fg_color="#475569", hover_color="#334155",
                command=lambda g=guide: self._open_in_browser(g),
            ).grid(row=0, column=3, rowspan=2, padx=(0, 12), pady=8)

    def _on_status_change(self, index: int, choice: str):
        from guide_review import STATUS_LABELS

        reverse = {label: key for key, label in STATUS_LABELS.items()}
        guide = self._guides[index]
        guide["estado_revisado"] = reverse.get(choice, "")
        if guide["estado_revisado"] and not guide.get("detalle_revisado"):
            guide["detalle_revisado"] = "Revisada a mano en la app"

    def _open_in_browser(self, guide: dict):
        import webbrowser

        url = guide.get("tracking_url") or ""
        if not url:
            show_warning(self, "Sin liga", "Esta guía no trae liga de rastreo.")
            return
        webbrowser.open(url)

    def update_progress(self, current: int, total: int, label: str = ""):
        if total > 0:
            self.progress_bar.set(current / total)
        txt = f"{label}  ({current}/{total})" if label else f"Revisando {current}/{total}"
        self.progress_label.configure(text=txt, text_color="white")

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    def on_load_json(self):
        from guide_review import load_guides

        filepath = filedialog.askopenfilename(
            title="Seleccionar JSON de guías del portal",
            filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        try:
            self._document, self._guides = load_guides(filepath)
        except Exception as error:
            show_error(self, "Error de carga", f"No se pudo leer el archivo:\n{error}")
            return
        self._refresh_guides()
        self.progress_bar.set(0)
        self.progress_label.configure(
            text=f"{len(self._guides)} guías cargadas", text_color="gray")
        self.controller.append_log(f"Guías por revisar cargadas: {len(self._guides)} ({filepath})")

    def on_review_click(self):
        if not self._guides:
            show_warning(self, "Sin guías", "Primero carga el JSON que descargaste del portal.")
            return

        self._set_buttons_enabled(False)
        self.btn_cancel.configure(state="normal", text="⏹ Detener")
        self.progress_bar.set(0)
        self.progress_label.configure(text="Abriendo navegador...", text_color="gray")
        self.vm._reset_cancel()

        def _do():
            self._review_all()

        def _finish():
            self._set_buttons_enabled(True)
            self.btn_cancel.configure(state="disabled", text="⏹ Detener")
            self._refresh_guides()
            revisadas = sum(1 for guide in self._guides if guide.get("estado_revisado"))
            self.progress_bar.set(1.0)
            self.progress_label.configure(
                text=f"Revisadas {revisadas} de {len(self._guides)}", text_color="#2ecc71")
            _play_done_sound()
            self.controller.after(0, lambda: show_success(
                self, "Revisión terminada",
                f"Se leyeron {revisadas} de {len(self._guides)} guías.\n\n"
                "Corrige a mano las que haga falta y guarda el JSON revisado."))

        self.controller.run_in_thread(_do, on_finish=_finish)

    def _review_all(self):
        from guide_review import review_guide

        service = self.vm.service
        total = len(self._guides)
        driver = None
        try:
            driver = service._init_driver()
            for index, guide in enumerate(self._guides, start=1):
                if self.vm._cancel_event.is_set():
                    self.controller.append_log("  [INFO] Revisión cancelada por el usuario.")
                    break
                tracking_number = guide.get("tracking_number", "")
                self.controller.after(
                    0, lambda i=index, t=total, n=tracking_number: self.update_progress(i, t, n))
                try:
                    status, detail = review_guide(driver, guide)
                except Exception as error:
                    status, detail = "", f"Error al leer: {error}"
                if status:
                    guide["estado_revisado"] = status
                    guide["detalle_revisado"] = detail
                    self.controller.append_log(f"  [OK] {tracking_number}: {detail}")
                else:
                    self.controller.append_log(f"  [--] {tracking_number}: {detail or 'sin estado legible'}")
        except Exception as error:
            self.controller.append_log(f"  [ERROR] No se pudo revisar: {error}")
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass

    def on_save_click(self):
        from guide_review import save_guides

        if not self._guides:
            show_warning(self, "Sin guías", "No hay nada que guardar.")
            return
        revisadas = sum(1 for guide in self._guides if guide.get("estado_revisado"))
        if not revisadas:
            show_warning(self, "Sin revisar", "Ninguna guía tiene estado revisado todavía.")
            return

        ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
        filepath = filedialog.asksaveasfilename(
            title="Guardar JSON revisado como...", defaultextension=".json",
            initialfile=f"guias-revisadas_{ts}.json",
            filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")],
        )
        if not filepath:
            return
        try:
            save_guides(filepath, self._document, self._guides)
        except Exception as error:
            show_error(self, "Error al guardar", f"No se pudo guardar el archivo:\n{error}")
            return
        self.controller.append_log(f"JSON revisado guardado: {filepath}")
        show_success(
            self, "Archivo guardado",
            f"{revisadas} guías revisadas.\n\nSúbelo en el portal:\nSeguimientos → Subir revisadas")
