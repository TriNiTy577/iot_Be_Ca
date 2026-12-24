const $ = (id) => document.getElementById(id);
const relayButtons = [$("btnLight"), $("btnPump"), $("btnHeat")];
let tel = null; // bản tin mới nhất

const chart = new Chart($("tempChart"), {
  type: "line",
  data: { labels: [], datasets: [{ data: [], borderColor: "#38bdf8", pointRadius: 0 }] },
  options: {
    maintainAspectRatio: false,
    animation: false,
    plugins: { legend: { display: false } },
    scales: { y: { min: 0, max: 50 } },
  },
});

function setBadge(id, name, online) {
  $(id).textContent = `${name}: ${online ? "Online" : "Offline"}`;
  $(id).className = "badge " + (online ? "online" : "offline");
}

function setStatus(message, type = "") {
  $("cmdStatus").textContent = message;
  $("cmdStatus").className = "status-msg " + type;
}

function showTelemetry() {
  const isAuto = tel.mod === "auto";
  const isErr = tel.err === 1;

  $("tempValue").textContent = isErr ? "ERR!" : `${tel.tmp.toFixed(1)} °C`;
  $("tempValue").classList.toggle("err", isErr);
  $("sensorLabel").textContent = isErr ? "Lỗi DS18B20" : "Bình thường";
  $("seqLabel").textContent = `#${tel.seq}`;
  $("modeLabel").textContent = isAuto ? "AUTO" : "MANUAL";
  $("spLabel").textContent = `${tel.sp[0].toFixed(1)} / ${tel.sp[1].toFixed(1)} °C`;
  $("btnAuto").classList.toggle("active", isAuto);
  $("btnManual").classList.toggle("active", !isAuto);

  relayButtons.forEach((button, i) => {
    button.classList.toggle("on", tel.r[i] === 1);
    button.querySelector(".relay-state").textContent = tel.r[i] === 1 ? "BẬT" : "TẮT";
  });
  $("btnHeat").disabled = isAuto || isErr;
}

async function poll() {
  try {
    const data = await (await fetch("/api/state")).json();
    setBadge("badgeMqtt", "MQTT", data.mqtt_connected);
    setBadge("badgeEsp", "ESP32", data.esp_online);
    setBadge("badgeUart", "UART", data.uart_online);
    $("sheetsInfo").textContent = data.sheets_enabled
      ? `Google Sheets: Bật (hàng đợi: ${data.sheets_queue_len})`
      : "Google Sheets: Chưa cấu hình";

    if (data.telemetry) {
      if (!tel) [$("spMin").value, $("spMax").value] = data.telemetry.sp; // điền 1 lần
      tel = data.telemetry;
      showTelemetry();
    }

    chart.data.labels = data.history.map((p) => p.t);
    chart.data.datasets[0].data = data.history.map((p) => p.tmp);
    chart.update();
    $("chartInfo").textContent = `${data.history.length} điểm gần nhất`;
  } catch {
    setBadge("badgeMqtt", "Server", false);
  }
}

async function sendCmd(body) {
  setStatus("Đang gửi lệnh...");
  try {
    const res = await fetch("/api/cmd", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-API-Token": $("pinInput")?.value ?? "" },
      body: JSON.stringify(body),
    });
    const data = await res.json();

    if (!res.ok) setStatus(typeof data.detail === "string" ? data.detail : "Lệnh không hợp lệ", "err");
    else if (!data.ok) setStatus(`Lệnh #${data.seq} quá thời gian chờ ACK`, "err");
    else if (data.ack.ok !== 1) setStatus(`Lệnh #${data.seq} lỗi: ${data.ack.err ?? "fail"}`, "err");
    else setStatus(`Uno đã thực thi #${data.seq}`, "ok");
  } catch {
    setStatus("Không kết nối được server", "err");
  }
}

$("btnAuto").onclick = () => sendCmd({ mod: "auto" });
$("btnManual").onclick = () => sendCmd({ mod: "manual" });

relayButtons.forEach((button, i) => {
  button.onclick = () => {
    const r = [-1, -1, -1, -1]; // -1 = giữ nguyên
    r[i] = tel?.r[i] ? 0 : 1;
    sendCmd({ r });
  };
});

$("spForm").onsubmit = (e) => {
  e.preventDefault();
  sendCmd({ sp: [Number($("spMin").value), Number($("spMax").value)] });
};

poll();
setInterval(poll, 1500);