import asyncio
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional

import paho.mqtt.client as mqtt
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from pydantic import BaseModel, Field

# ===== CẤU HÌNH =====
load_dotenv()
DEVICE_ID = os.getenv("DEVICE_ID", "tank01")
MQTT_HOST = os.getenv("MQTT_HOST", "broker.emqx.io")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_TLS = os.getenv("MQTT_TLS", "false").lower() == "true"
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASS = os.getenv("MQTT_PASS", "")
TOKEN = os.getenv("DASHBOARD_TOKEN", "")
SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "")
SHEET_TAB = os.getenv("GOOGLE_SHEET_TAB", "Logs")
SA_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")
SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "")
LOG_INTERVAL = int(os.getenv("SHEET_LOG_INTERVAL_SEC", "120"))
SHEETS_ENABLED = bool(SHEET_ID and (SA_JSON or SA_FILE))

TOPIC = f"aquarium/{DEVICE_ID}"

# ===== DỮ LIỆU TRONG BỘ NHỚ =====
telemetry = None                  # bản tin mới nhất
last_tel_time = 0.0
esp_online = False
uart_online = False
history = deque(maxlen=60)        # 60 điểm nhiệt độ cho biểu đồ
acks = {}                         # seq -> ACK đã nhận
cmd_seq = 0
sheet_queue = deque(maxlen=500)   # các dòng chờ ghi Google Sheets
last_log_time = 0.0
last_state = None


def now_vn(fmt):
    return datetime.now(timezone(timedelta(hours=7))).strftime(fmt)


# ===== GOOGLE SHEETS =====
def log_to_sheet(tel):
    """Ghi một dòng khi: mới khởi động, đổi trạng thái, hoặc đủ 120 giây."""
    global last_log_time, last_state
    state = (tel["mod"], tel["r"], tel["err"])
    if last_state is None:
        reason = "boot"
    elif state != last_state:
        reason = "state_change"
    elif time.time() - last_log_time >= LOG_INTERVAL:
        reason = "periodic"
    else:
        return
    last_state, last_log_time = state, time.time()
    sheet_queue.append([now_vn("%Y-%m-%d %H:%M:%S"), DEVICE_ID, tel["seq"], tel["tmp"],
                        tel["err"], tel["mod"], *tel["r"], *tel["sp"], reason])


def sheets_worker():
    """Luồng nền: mỗi 15 giây gửi các dòng đang chờ."""
    creds_info = json.loads(SA_JSON) if SA_JSON else json.load(open(SA_FILE, encoding="utf-8"))
    creds = Credentials.from_service_account_info(
        creds_info, scopes=["https://www.googleapis.com/auth/spreadsheets"])
    sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)

    while True:
        time.sleep(15)
        rows = [sheet_queue.popleft() for _ in range(len(sheet_queue))]
        if not rows:
            continue
        try:
            sheets.spreadsheets().values().append(
                spreadsheetId=SHEET_ID, range=f"{SHEET_TAB}!A:M",
                valueInputOption="USER_ENTERED", body={"values": rows}).execute()
        except Exception as error:
            print("Ghi Sheets lỗi:", error)
            sheet_queue.extendleft(reversed(rows))   # trả lại hàng đợi


# ===== MQTT =====
def on_connect(client, userdata, flags, reason_code, properties):
    client.subscribe([(f"{TOPIC}/telemetry", 0), (f"{TOPIC}/status/ack", 1), (f"{TOPIC}/lwt", 1)])


def on_message(client, userdata, msg):
    global telemetry, last_tel_time, esp_online, uart_online
    try:
        data = json.loads(msg.payload)
    except ValueError:
        return

    if msg.topic.endswith("/lwt"):
        esp_online = data.get("online", False)
        uart_online = data.get("uart", False)
    elif msg.topic.endswith("/ack"):
        acks[data.get("seq")] = data
    else:
        telemetry = data
        last_tel_time = time.time()
        esp_online = uart_online = True
        if data["err"] == 0:
            history.append({"t": now_vn("%H:%M:%S"), "tmp": data["tmp"]})
        if SHEETS_ENABLED:
            log_to_sheet(data)


mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
if MQTT_USER:
    mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
if MQTT_TLS:
    mqtt_client.tls_set()
mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message
mqtt_client.connect_async(MQTT_HOST, MQTT_PORT)
mqtt_client.loop_start()          # chạy MQTT ở luồng riêng, tự kết nối lại

if SHEETS_ENABLED:
    threading.Thread(target=sheets_worker, daemon=True).start()

# ===== WEB =====
app = FastAPI(title="Smart Aquarium Dashboard")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


class Command(BaseModel):
    mod: Optional[Literal["auto", "manual"]] = None
    r: Optional[List[Literal[-1, 0, 1]]] = Field(None, min_length=4, max_length=4)
    sp: Optional[List[float]] = Field(None, min_length=2, max_length=2)


@app.get("/")
def index(request: Request):
    return templates.TemplateResponse(
        request=request, name="index.html",
        context={"device_id": DEVICE_ID, "auth_required": bool(TOKEN)})


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/state")
def get_state():
    fresh = time.time() - last_tel_time <= 12
    return {
        "mqtt_connected": mqtt_client.is_connected(),
        "esp_online": esp_online and fresh,
        "uart_online": uart_online and fresh,
        "telemetry": telemetry,
        "history": list(history),
        "sheets_enabled": SHEETS_ENABLED,
        "sheets_queue_len": len(sheet_queue),
    }


@app.post("/api/cmd")
async def send_cmd(cmd: Command, x_api_token: Optional[str] = Header(None)):
    global cmd_seq
    if TOKEN and x_api_token != TOKEN:
        raise HTTPException(401, "Sai mã PIN điều khiển")
    if cmd.sp and not 10 <= cmd.sp[0] < cmd.sp[1] <= 40:
        raise HTTPException(400, "Ngưỡng nhiệt độ không hợp lệ")
    if not mqtt_client.is_connected():
        raise HTTPException(503, "Backend chưa kết nối MQTT Broker")

    cmd_seq = cmd_seq % 30000 + 1
    seq = cmd_seq
    acks.pop(seq, None)
    payload = {"t": "cmd", "seq": seq, **cmd.model_dump(exclude_none=True)}
    info = mqtt_client.publish(f"{TOPIC}/cmd", json.dumps(payload, separators=(",", ":")), qos=1)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise HTTPException(502, "Gửi lệnh MQTT thất bại")

    for _ in range(25):           # chờ ACK tối đa 2,5 giây
        await asyncio.sleep(0.1)
        if seq in acks:
            return {"ok": True, "seq": seq, "ack": acks.pop(seq)}
    return {"ok": False, "seq": seq, "err": "timeout"}