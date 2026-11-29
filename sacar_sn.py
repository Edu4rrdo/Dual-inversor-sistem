import os
import json
import requests
import hashlib
import hmac
import base64
from datetime import datetime
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

KEY = os.getenv("SOLIS_KEY_ID")
SECRET = os.getenv("SOLIS_SECRET")

if not KEY or not SECRET:
    raise SystemExit("Error: Configura SOLIS_KEY_ID y SOLIS_SECRET en el archivo .env")

def llamar_api(endpoint, body):
    url = f"https://www.soliscloud.com:13333{endpoint}"
    md5 = hashlib.md5(body.encode("utf-8")).digest()
    content_md5 = base64.b64encode(md5).decode("utf-8")
    date_str = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
    param = f"POST\n{content_md5}\napplication/json\n{date_str}\n{endpoint}"
    sign = base64.b64encode(
        hmac.new(SECRET.encode("utf-8"), param.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")

    headers = {
        "Content-MD5": content_md5,
        "Date": date_str,
        "Authorization": f"API {KEY}:{sign}",
        "Content-Type": "application/json"
    }
    res = requests.post(url, headers=headers, data=body, timeout=(15, 30))
    res.raise_for_status()
    return res.json()

print("Conectando con SolisCloud...")
res_plantas = llamar_api("/v1/api/userStationList", '{"pageNo": 1, "pageSize": 10}')
plantas = res_plantas.get("data", {}).get("page", {}).get("records", [])

if plantas:
    id_planta = plantas[0]["id"]
    print("-> Planta encontrada. Buscando inversores...")
    body_inv = json.dumps({"stationId": str(id_planta), "pageNo": 1, "pageSize": 10})
    res_inv = llamar_api("/v1/api/inverterList", body_inv)
    inversores = res_inv.get("data", {}).get("page", {}).get("records", [])

    print("\n=== RESULTADO ===")
    for inv in inversores:
        print(f"NUMERO DE SERIE (SN): {inv.get('sn')}")
    print("=================\n")
else:
    print("No se encontraron plantas en esta cuenta.")
