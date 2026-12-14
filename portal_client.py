import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from http.client import HTTPSConnection, HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


DEFAULT_PORTAL_URL = "https://liverpool-seguimiento-goldval.vercel.app/functions/shipment-control"
LEGACY_PORTAL_URL = "https://hbfjb9ga.us-east.insforge.app/functions/shipment-control"
KEYCHAIN_SERVICE = "KodauraPortalToken"
MAC_KEYCHAIN_SERVICE = "KodauraPortalMacToken"


def build_payload(days, selected_dates):
    return {"days": [days[date].to_dict() for date in selected_dates if date in days]}


def get_portal_token():
    token = os.environ.get("KODAURA_PORTAL_TOKEN", "").strip()
    if token or sys.platform != "darwin":
        return token
    return _get_keychain_portal_token(MAC_KEYCHAIN_SERVICE) or _get_keychain_portal_token(KEYCHAIN_SERVICE)


def _get_keychain_portal_token(service):
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-w", "-s", service],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def create_mac_portal_token_digest():
    if sys.platform != "darwin":
        raise RuntimeError("Esta configuración usa el llavero de macOS.")
    token = _get_keychain_portal_token(MAC_KEYCHAIN_SERVICE)
    if not token:
        token = secrets.token_urlsafe(32)
        try:
            subprocess.run(
                ["/usr/bin/security", "-q", "-i"],
                input=f"add-generic-password -a LiverpoolAutomatic -s {MAC_KEYCHAIN_SERVICE} -w {token}\n",
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("No se pudo guardar el token en el llavero de macOS.") from None
        if _get_keychain_portal_token(MAC_KEYCHAIN_SERVICE) != token:
            raise RuntimeError("No se pudo confirmar el token en el llavero de macOS.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise RuntimeError(f"El ítem «{MAC_KEYCHAIN_SERVICE}» contiene una credencial de otro formato.")
    return hashlib.sha256(token.encode()).hexdigest()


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


def check_mac_portal_token():
    url, token = _portal_connection()
    if url != DEFAULT_PORTAL_URL or not token:
        raise RuntimeError("Configura el token y la URL vigente de Goldval antes de verificar.")
    endpoint = urlsplit(url)
    connection = HTTPSConnection(endpoint.hostname, timeout=15)
    try:
        connection.request(
            "POST", endpoint.path, b'{"action":"mac_token_check"}',
            {"Content-Type": "application/json", "x-portal-token": token},
        )
        response = connection.getresponse()
        if response.status == 403:
            payload = json.loads(response.read(1024))
            if isinstance(payload, dict) and payload.get("error") == "Acción fuera del alcance del token de Mac":
                return "Goldval aceptó el token de la Mac. La prueba no modificó pedidos ni manifiestos."
        raise RuntimeError(f"Goldval no confirmó el token de la Mac (HTTP {response.status}).")
    except (OSError, HTTPException, ValueError) as error:
        raise RuntimeError("No se pudo verificar el token de la Mac contra Goldval.") from error
    finally:
        connection.close()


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
        if sys.platform == "darwin":
            raise RuntimeError(
                f"Falta el token de carga de Goldval. Guarda el token vigente en el llavero "
                f"«Inicio de sesión» como «{KEYCHAIN_SERVICE}» o genera uno para esta Mac con "
                "python3 portal_client.py --create-mac-token."
            )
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
        if error.code == 401 and sys.platform == "darwin":
            if url == LEGACY_PORTAL_URL:
                raise RuntimeError(
                    "Portal de Goldval (401). KODAURA_PORTAL_URL apunta al portal anterior de "
                    "InsForge. Elimina esa variable para usar el portal vigente y configura su token."
                ) from error
            token_source = (
                "de la variable KODAURA_PORTAL_TOKEN"
                if os.environ.get("KODAURA_PORTAL_TOKEN", "").strip()
                else "del llavero de macOS"
            )
            raise RuntimeError(
                f"El portal de Goldval respondió 401 al usar el token {token_source}. "
                "Verifica que sea el token de carga vigente para ese portal."
            ) from error
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"El portal rechazó la carga ({error.code}): {detail[:300]}") from error
    except URLError as error:
        raise RuntimeError(f"No se pudo conectar con el portal: {error.reason}") from error


if __name__ == "__main__":
    commands = {
        "--create-mac-token": create_mac_portal_token_digest,
        "--check-mac-token": check_mac_portal_token,
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit("Uso: python3 portal_client.py --create-mac-token | --check-mac-token")
    try:
        print(commands[sys.argv[1]]())
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
