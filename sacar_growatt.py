import os
import json
import growattServer
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

GROWATT_USER = os.getenv("GROWATT_USER")
GROWATT_PASS = os.getenv("GROWATT_PASS")

if not GROWATT_USER or not GROWATT_PASS:
    raise SystemExit("Error: Configura GROWATT_USER y GROWATT_PASS en el archivo .env")

try:
    api = growattServer.GrowattApi(True)
    login = api.login(GROWATT_USER, GROWATT_PASS)
    user_id = login["user"]["id"]
    plantas = api.plant_list(user_id)
    plant_id = plantas["data"][0]["plantId"]
    dispositivos = api.device_list(plant_id)

    print("\n=== TUS DISPOSITIVOS GROWATT ===")
    print(json.dumps(dispositivos, indent=2))
    print("==================================\n")
except Exception as e:
    print("Error:", type(e).__name__, e)
