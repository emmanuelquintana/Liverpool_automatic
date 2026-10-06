# main.py

import time

START_TIME = time.perf_counter()


def mark(message: str):
    elapsed = time.perf_counter() - START_TIME
    print(f"[{elapsed:8.3f}s] {message}", flush=True)


mark("🚀 Python inició")


# ============================================================
# IMPORTS
# ============================================================

mark("Importando logging...")
import logging
from logging.handlers import RotatingFileHandler

mark("Importando pathlib...")
from pathlib import Path

mark("Importando customtkinter...")
import customtkinter as ctk
mark("✓ customtkinter importado")

mark("Importando models.AppConfig...")
from models import AppConfig
mark("✓ models importado")

mark("Importando config...")
from config import (
    DEFAULT_BASE_DIR,
    DEFAULT_EDGE_USER_DATA_DIR,
    DEFAULT_EDGE_PROFILE_NAME,
    DEFAULT_TIMEOUT,
    DEFAULT_FALLBACK_DRIVER,
)
mark("✓ config importado")

mark("Importando settings...")
from settings import load_settings
mark("✓ settings importado")

mark("✅ Imports iniciales terminados")


# ============================================================
# LOGGING
# ============================================================

def _setup_file_logging():
    """Configura un log rotativo: liverpool_auto.log (máx 5 MB × 3 backups)."""

    log_file = Path(__file__).resolve().parent / "liverpool_auto.log"

    handler = RotatingFileHandler(
        str(log_file),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )

    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s  %(message)s",
            datefmt="[%Y-%m-%d %H:%M:%S]",
        )
    )

    logger = logging.getLogger("liverpool")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


# ============================================================
# MAIN
# ============================================================

def main():
    mark("Entrando a main()")

    mark("Cargando settings...")
    saved = load_settings()
    mark("✓ Settings cargados")

    # Apariencia debe configurarse ANTES de importar view
    mark("Configurando CustomTkinter...")

    appearance = saved.get("appearance_mode", "Dark")

    ctk.set_appearance_mode(appearance)
    ctk.set_default_color_theme("dark-blue")

    mark("✓ CustomTkinter configurado")

    # Logging a archivo
    mark("Configurando logging...")
    _setup_file_logging()
    mark("✓ Logging configurado")

    mark("Creando AppConfig...")

    config = AppConfig(
        base_dir=Path(
            saved.get(
                "base_dir",
                str(DEFAULT_BASE_DIR),
            )
        ),
        edge_user_data_dir=DEFAULT_EDGE_USER_DATA_DIR,
        edge_profile_name=DEFAULT_EDGE_PROFILE_NAME,
        timeout=int(
            saved.get(
                "timeout",
                DEFAULT_TIMEOUT,
            )
        ),
        fallback_driver=saved.get(
            "fallback_driver",
            DEFAULT_FALLBACK_DRIVER,
        ),
        overwrite_outputs=bool(
            saved.get(
                "overwrite_outputs",
                True,
            )
        ),
    )

    mark("✓ AppConfig creado")

    # Este import me interesa especialmente
    mark("⚠️ Importando view.LiverpoolApp...")

    from view import LiverpoolApp

    mark("✓ view.LiverpoolApp importado")

    # También puede estar aquí el retraso
    mark("⚠️ Creando LiverpoolApp...")

    app = LiverpoolApp(config)

    mark("✅ LiverpoolApp creado")
    mark("🖥️ Entrando a mainloop()")

    app.mainloop()

    mark("Programa cerrado")


if __name__ == "__main__":
    main()