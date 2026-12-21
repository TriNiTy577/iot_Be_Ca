import asyncio
import json
import logging
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import paho.mqtt.client as mqtt
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from pydantic import BaseModel, Field

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("aquarium")

# ================= CẤU HÌNH TỪ BIẾN MÔI TRƯỜNG =================
DEVICE_ID = os.getenv("DEVICE_ID", "tank01")
MQTT_HOST = os.getenv("MQTT_HOST", "broker.emqx.io")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_TLS = os.getenv("MQTT_TLS", "false").lower() == "true"
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASS = os.getenv("MQTT_PASS", "")

GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "").strip()
GOOGLE_SHEET_TAB = os.getenv("GOOGLE_SHEET_TAB", "Logs").strip()
GOOGLE_SA_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
GOOGLE_SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
SHEETS_ENABLED = bool(GOOGLE_SHEET_ID and (GOOGLE_SA_JSON or GOOGLE_SA_FILE))

SHEET_LOG_INTERVAL_SEC = int(os.getenv("SHEET_LOG_INTERVAL_SEC", "120"))
DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN", "").strip()

TOPIC_TEL = f"aquarium/{DEVICE_ID}/telemetry"
TOPIC_CMD = f"aquarium/{DEVICE_ID}/cmd"
TOPIC_ACK = f"aquarium/{DEVICE_ID}/status/ack"
TOPIC_LWT = f"aquarium/{DEVICE_ID}/lwt"

VN_TZ = timezone(timedelta(hours=7))
SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
SHEET_HEADER = [
    "time_vn", "device_id", "seq", "temp_c", "err",
    "mode", "light", "pump", "heater", "aux",
    "sp_min", "sp_max", "reason",
]

# ================= TRẠNG THÁI TRONG BỘ NHỚ =================
state_lock = threading.Lock()
state = {
    "device_id": DEVICE_ID,
    "mqtt_connected": False,
    "esp_online": False,
    "uart_online": False,
    "last_tel_ts": 0.0,
    "last_lwt_ts": 0.0,
    "telemetry": None,
    "last_ack": None,
    "sheets_last_ok_ts": 0.0,
    "sheets_last_err": "",
}
history = deque(maxlen=200)
sheet_queue = deque(maxlen=500)
last_sheet_push_ts = 0.0
last_signature = None
cmd_seq = int(time.time()) % 20000

# Hàng đợi chờ ACK trực tiếp để trả về ngay trong POST /api/cmd
main_loop: Optional[asyncio.AbstractEventLoop] = None
pending_acks: dict[int, asyncio.Event] = {}
ack_results: dict[int, dict] = {}

mqtt_client: Optional[mqtt.Client] = None
sheets_service = None
sheet_header_checked = False
stop_event = asyncio.Event()


def now_vn_str() -> str:
    return datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S")


# ================= GOOGLE SHEETS API =================
def get_sheets_service():
    global sheets_service
    if sheets_service is not None:
        return sheets_service
    if GOOGLE_SA_JSON:
        info = json.loads(GOOGLE_SA_JSON)
        creds = Credentials.from_service_account_info(info, scopes=SHEETS_SCOPES)
    else:
        creds = Credentials.from_service_account_file(GOOGLE_SA_FILE, scopes=SHEETS_SCOPES)
    sheets_service = build("sheets", "v4", credentials=creds, cache_discovery=False)
    return sheets_service


def append_rows_sync(rows: list) -> int:
    global sheet_header_checked
    svc = get_sheets_service()
    sheet_api = svc.spreadsheets().values()

    if not sheet_header_checked:
        res = sheet_api.get(
            spreadsheetId=GOOGLE_SHEET_ID,
            range=f"{GOOGLE_SHEET_TAB}!A1:M1",
        ).execute()
        if not res.get("values"):
            sheet_api.append(
                spreadsheetId=GOOGLE_SHEET_ID,
                range=f"{GOOGLE_SHEET_TAB}!A1",
                valueInputOption="RAW",
                body={"values": [SHEET_HEADER]},
            ).execute()
        sheet_header_checked = True

    values = [
        [
            r["time_vn"], r["device_id"], r["seq"], r["tmp"], r["err"],
            r["mod"],
            r["r"][0] if len(r["r"]) > 0 else 0,
            r["r"][1] if len(r["r"]) > 1 else 0,
            r["r"][2] if len(r["r"]) > 2 else 0,
            r["r"][3] if len(r["r"]) > 3 else 0,
            r["sp"][0] if len(r["sp"]) > 0 else "",
            r["sp"][1] if len(r["sp"]) > 1 else "",
            r["reason"],
        ]
        for r in rows
    ]

    sheet_api.append(
        spreadsheetId=GOOGLE_SHEET_ID,
        range=f"{GOOGLE_SHEET_TAB}!A:M",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": values},
    ).execute()
    return len(values)


def enqueue_sheet_row(tel: dict, reason: str) -> None:
    if not SHEETS_ENABLED:
        return
    sheet_queue.append({
        "time_vn": now_vn_str(),
        "device_id": tel.get("id", DEVICE_ID),
        "seq": tel.get("seq", ""),
        "tmp": tel.get("tmp", ""),
        "err": tel.get("err", 0),
        "mod": tel.get("mod", ""),
        "r": tel.get("r", [0, 0, 0, 0]),
        "sp": tel.get("sp", ["", ""]),
        "reason": reason,
    })


async def sheets_worker():
    if not SHEETS_ENABLED:
        log.info("GOOGLE_SHEET_ID / Service Account empty -> Sheets disabled")
        return

    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=15.0)
            break
        except asyncio.TimeoutError:
            pass

        if not sheet_queue:
            continue

        batch = []
        with state_lock:
            while sheet_queue and len(batch) < 20:
                batch.append(sheet_queue.popleft())

        try:
            count = await asyncio.to_thread(append_rows_sync, batch)
            with state_lock:
                state["sheets_last_ok_ts"] = time.time()
                state["sheets_last_err"] = ""
            log.info("Sheets API appended %d rows", count)
        except Exception as exc:
            log.warning("Sheets API failed (%s), requeueing %d rows", exc, len(batch))
            with state_lock:
                state["sheets_last_err"] = str(exc)[:120]
                for item in reversed(batch):
                    sheet_queue.appendleft(item)


# ================= MQTT CALLBACKS (PAHO V2) =================
def on_connect(client, userdata, flags, reason_code, properties):
    ok = (reason_code == 0)
    with state_lock:
        state["mqtt_connected"] = ok
    if ok:
        log.info("MQTT connected to %s:%s", MQTT_HOST, MQTT_PORT)
        client.subscribe([(TOPIC_TEL, 0), (TOPIC_ACK, 1), (TOPIC_LWT, 1)])
    else:
        log.error("MQTT connect failed, reason_code=%s", reason_code)


def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    with state_lock:
        state["mqtt_connected"] = False
    log.warning("MQTT disconnected (reason_code=%s), auto-reconnecting...", reason_code)


def on_message(client, userdata, msg):
    global last_sheet_push_ts, last_signature
    try:
        payload = json.loads(msg.payload.decode("utf-8"))
    except Exception as exc:
        log.warning("Drop bad JSON from %s: %s", msg.topic, exc)
        return

    now = time.time()

    if msg.topic == TOPIC_LWT:
        with state_lock:
            state["esp_online"] = bool(payload.get("online", False))
            state["uart_online"] = bool(payload.get("uart", False))
            state["last_lwt_ts"] = now
        return

    if msg.topic == TOPIC_ACK:
        seq = payload.get("seq")
        with state_lock:
            state["last_ack"] = {**payload, "recv_ts": now}
            # Cập nhật tức thì trạng thái relay/mode mới vào state
            if state["telemetry"] is not None and "r" in payload:
                state["telemetry"]["r"] = payload["r"]
                if "mod" in payload:
                    state["telemetry"]["mod"] = payload["mod"]
            ev = pending_acks.get(seq)
            if ev is not None:
                ack_results[seq] = payload
                if main_loop is not None:
                    main_loop.call_soon_threadsafe(ev.set)
        log.info("ACK seq=%s ok=%s", seq, payload.get("ok"))
        return

    if msg.topic == TOPIC_TEL:
        err = int(payload.get("err", 0))
        raw_tmp = payload.get("tmp")
        valid_tmp = None
        if err == 0 and raw_tmp is not None:
            try:
                tmp_val = float(raw_tmp)
                if -10.0 < tmp_val < 80.0:
                    valid_tmp = round(tmp_val, 1)
            except (TypeError, ValueError):
                valid_tmp = None

        sig = (
            payload.get("mod"),
            tuple(payload.get("r", [0, 0, 0, 0])),
            err,
        )
        time_str = datetime.now(VN_TZ).strftime("%H:%M:%S")
        ts_val = int(payload.get("ts") or now)

        with state_lock:
            state["telemetry"] = payload
            state["last_tel_ts"] = now
            state["esp_online"] = True
            state["uart_online"] = True

            # Chỉ đưa nhiệt độ hợp lệ vào biểu đồ (loại bỏ -127.0 / err=1)
            if valid_tmp is not None:
                history.append({
                    "t": time_str,
                    "time": time_str,
                    "ts": ts_val,
                    "tmp": valid_tmp,
                    "err": 0,
                })

            if last_signature is None:
                enqueue_sheet_row(payload, "boot")
                last_sheet_push_ts = now
                last_signature = sig
            elif sig != last_signature:
                enqueue_sheet_row(payload, "state_change")
                last_sheet_push_ts = now
                last_signature = sig
            elif (now - last_sheet_push_ts) >= SHEET_LOG_INTERVAL_SEC:
                enqueue_sheet_row(payload, "periodic")
                last_sheet_push_ts = now


# ================= KHỞI TẠO FASTAPI & MQTT =================
@asynccontextmanager
async def lifespan(app: FastAPI):
    global mqtt_client, main_loop
    main_loop = asyncio.get_running_loop()

    client_id = f"aquarium-web-{DEVICE_ID}-{int(time.time()) % 10000}"
    mqtt_client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )
    if MQTT_USER:
        mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)
    if MQTT_TLS:
        mqtt_client.tls_set()

    mqtt_client.on_connect = on_connect
    mqtt_client.on_disconnect = on_disconnect
    mqtt_client.on_message = on_message
    mqtt_client.reconnect_delay_set(min_delay=2, max_delay=30)
    mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
    mqtt_client.loop_start()

    worker = asyncio.create_task(sheets_worker())
    yield

    stop_event.set()
    worker.cancel()
    mqtt_client.loop_stop()
    mqtt_client.disconnect()


app = FastAPI(title="Smart Aquarium Dashboard", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


# ================= MODEL & ROUTES =================
class CommandRequest(BaseModel):
    mod: Optional[str] = Field(default=None, pattern="^(auto|manual)$")
    r: Optional[List[int]] = Field(default=None, min_length=4, max_length=4)
    sp: Optional[List[float]] = Field(default=None, min_length=2, max_length=2)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"device_id": DEVICE_ID, "auth_required": bool(DASHBOARD_TOKEN)},
    )


@app.get("/api/health")
async def health():
    return {"ok": True}


@app.get("/api/state")
async def get_state():
    now = time.time()
    with state_lock:
        fresh = state["last_tel_ts"] > 0 and (now - state["last_tel_ts"] <= 12.0)
        return {
            **state,
            "esp_fresh": fresh,
            "history": list(history),
            "sheets_enabled": SHEETS_ENABLED,
            "sheets_queue_len": len(sheet_queue),
        }


@app.get("/api/history")
async def get_history(limit: int = Query(60, ge=5, le=200)):
    with state_lock:
        items = list(history)[-limit:]
    return {"ok": True, "count": len(items), "items": items}


@app.post("/api/cmd")
async def send_cmd(
    body: CommandRequest,
    x_api_token: Optional[str] = Header(default=None),
):
    global cmd_seq
    if DASHBOARD_TOKEN and x_api_token != DASHBOARD_TOKEN:
        raise HTTPException(status_code=401, detail="Sai mã PIN điều khiển")

    with state_lock:
        if not state["mqtt_connected"] or mqtt_client is None:
            raise HTTPException(status_code=503, detail="Backend chưa kết nối MQTT Broker")
        cmd_seq = (cmd_seq % 30000) + 1
        seq = cmd_seq
        ev = asyncio.Event()
        pending_acks[seq] = ev

    payload = {"t": "cmd", "seq": seq}
    if body.mod is not None:
        payload["mod"] = body.mod
    if body.r is not None:
        if any(v not in (-1, 0, 1) for v in body.r):
            with state_lock:
                pending_acks.pop(seq, None)
            raise HTTPException(status_code=400, detail="Giá trị relay chỉ được là -1, 0, 1")
        payload["r"] = body.r
    if body.sp is not None:
        if not (10.0 <= body.sp[0] < body.sp[1] <= 40.0):
            with state_lock:
                pending_acks.pop(seq, None)
            raise HTTPException(status_code=400, detail="Ngưỡng nhiệt độ không hợp lệ")
        payload["sp"] = [round(body.sp[0], 1), round(body.sp[1], 1)]

    info = mqtt_client.publish(TOPIC_CMD, json.dumps(payload, separators=(",", ":")), qos=1)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        with state_lock:
            pending_acks.pop(seq, None)
        raise HTTPException(status_code=502, detail="Gửi lệnh MQTT thất bại")

    try:
        # Chờ ACK từ Uno trả về trực tiếp (tối đa 2.5 giây)
        await asyncio.wait_for(ev.wait(), timeout=2.5)
        with state_lock:
            ack = ack_results.pop(seq, None)
            pending_acks.pop(seq, None)
        return {"ok": True, "seq": seq, "ack": ack}
    except asyncio.TimeoutError:
        with state_lock:
            pending_acks.pop(seq, None)
            ack_results.pop(seq, None)
        return {"ok": False, "seq": seq, "err": "timeout"}