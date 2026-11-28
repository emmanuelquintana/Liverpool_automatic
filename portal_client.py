import json
import os
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


DEFAULT_PORTAL_URL = "https://liverpool-seguimiento-goldval.vercel.app/functions/shipment-control"
LEGACY_PORTAL_URL = "https://hbfjb9ga.us-east.insforge.app/functions/shipment-control"
KEYCHAIN_SERVICE = "KodauraPortalToken"


def build_payload(days, selected_dates):
    return {"days": [days[date].to_dict() for date in selected_dates if date in days]}


def get_portal_token():
    token = os.environ.get("KODAURA_PORTAL_TOKEN", "").strip()
    if token or sys.platform != "darwin":
        return token
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", KEYCHAIN_SERVICE],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _portal_connection():
    url = os.environ.get("KODAURA_PORTAL_URL", DEFAULT_PORTAL_URL).strip()
    token = get_portal_token()
    # Windows processes can retain the retired connection after its user settings change.
    if sys.platform == "win32" and url == LEGACY_PORTAL_URL:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                user_url = winreg.QueryValueEx(key, "KODAURA_PORTAL_URL")[0].strip()
                user_token = winreg.QueryValueEx(key, "KODAURA_PORTAL_TOKEN")[0].strip()
            if user_url and user_token:
                url, token = user_url, user_token
        except OSError:
            pass
    return url, token


def upload_batches(days, selected_dates):
    payload = build_payload(days, selected_dates)
    if not payload["days"]:
        raise RuntimeError("Las fechas seleccionadas no contienen pedidos.")
    return _upload_payload(payload)


def upload_manifest_rows(rows):
    return _upload_payload({"action": "dispatch_import", "rows": rows})


def _upload_payload(payload):
    url, token = _portal_connection()
    if not token:
        raise RuntimeError("Falta KODAURA_PORTAL_TOKEN o el token KodauraPortalToken del Llavero.")
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-portal-token": token},
        method="POST",
    )
    try:
        with urlopen(request, timeout=45) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"El portal rechazó la carga ({error.code}): {detail[:300]}") from error
    except URLError as error:
        raise RuntimeError(f"No se pudo conectar con el portal: {error.reason}") from error
