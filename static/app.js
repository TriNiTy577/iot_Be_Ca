const authRequired = document.body.dataset.authRequired === "1";

const el = {
  badgeMqtt: document.getElementById("badgeMqtt"),
  badgeEsp: document.getElementById("badgeEsp"),
  badgeUart: document.getElementById("badgeUart"),
  tempValue: document.getElementById("tempValue"),
  modeLabel: document.getElementById("modeLabel"),
  spLabel: document.getElementById("spLabel"),
  sensorLabel: document.getElementById("sensorLabel"),
  seqLabel: document.getElementById("seqLabel"),
  btnAuto: document.getElementById("btnAuto"),
  btnManual: document.getElementById("btnManual"),
  btnLight: document.getElementById("btnLight"),
  btnPump: document.getElementById("btnPump"),
  btnHeat: document.getElementById("btnHeat"),
  spForm: document.getElementById("spForm"),
  spMin: document.getElementById("spMin"),
  spMax: document.getElementById("spMax"),
  pinInput: document.getElementById("pinInput"),
  cmdStatus: document.getElementById("cmdStatus"),
  sheetsInfo: document.getElementById("sheetsInfo"),
};

let latestTel = null;
let spInitialized = false;

const chart = new Chart(document.getElementById("tempChart"), {
  type: "line",
  data: {
    labels: [],
    datasets: [{
      label: "Nhiệt độ (°C)",
      data: [],
      borderColor: "#38bdf8",
      backgroundColor: "rgba(56, 189, 248, 0.14)",
      fill: true,
      tension: 0.25,
      pointRadius: 2,
    }],
  },
  options: {
    responsive: true,
    maintainAspectRatio: false,
    animation: false,
    plugins: { legend: { display: false } },
    scales: {
      x: { ticks: { color: "#93a4c3", maxTicksLimit: 8 }, grid: { color: "#1e293b" } },
      y: { ticks: { color: "#93a4c3" }, grid: { color: "#1e293b" } },
    },
  },
});

function setBadge(node, online, text) {
  node.textContent = text;
  node.className = "badge " + (online ? "online" : "offline");
}

function setStatus(msg, cls = "") {
  el.cmdStatus.textContent = msg;
  el.cmdStatus.className = "status-msg " + cls;
}

async function sendCmd(body) {
  const headers = { "Content-Type": "application/json" };
  if (authRequired && el.pinInput) {
    headers["X-API-Token"] = el.pinInput.value.trim();
  }
  setStatus("Đang gửi lệnh xuống ESP32...");
  try {
    const res = await fetch("/api/cmd", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Lỗi gửi lệnh");
    setStatus(`Đã gửi lệnh #${data.seq}, đang chờ ACK từ Uno...`, "ok");
  } catch (err) {
    setStatus(err.message, "err");
  }
}

function updateRelayBtn(btn, isOn, disabled = false) {
  btn.classList.toggle("on", Boolean(isOn));
  btn.querySelector(".relay-state").textContent = isOn ? "BẬT" : "TẮT";
  btn.disabled = disabled;
}

async function pollState() {
  try {
    const res = await fetch("/api/state");
    const data = await res.json();

    setBadge(el.badgeMqtt, data.mqtt_connected, data.mqtt_connected ? "MQTT: Online" : "MQTT: Offline");
    setBadge(el.badgeEsp, data.esp_online && data.esp_fresh, data.esp_online && data.esp_fresh ? "ESP32: Online" : "ESP32: Offline");
    setBadge(el.badgeUart, data.uart_online && data.esp_fresh, data.uart_online && data.esp_fresh ? "UART: Online" : "UART: Offline");

    if (data.sheets_enabled) {
      el.sheetsInfo.textContent = `Google Sheets: Bật (hàng đợi: ${data.sheets_queue_len})`;
    } else {
      el.sheetsInfo.textContent = "Google Sheets: Chưa cấu hình";
    }

    const tel = data.telemetry;
    if (tel) {
      latestTel = tel;
      const isErr = Number(tel.err) === 1;
      el.tempValue.textContent = isErr ? "ERR!" : `${Number(tel.tmp).toFixed(1)} °C`;
      el.tempValue.classList.toggle("err", isErr);

      const isAuto = tel.mod === "auto";
      el.modeLabel.textContent = isAuto ? "AUTO" : "MANUAL";
      el.btnAuto.classList.toggle("active", isAuto);
      el.btnManual.classList.toggle("active", !isAuto);

      el.sensorLabel.textContent = isErr ? "Lỗi DS18B20" : "Bình thường";
      el.seqLabel.textContent = `#${tel.seq}`;

      const sp = tel.sp || [25, 27];
      el.spLabel.textContent = `${Number(sp[0]).toFixed(1)} / ${Number(sp[1]).toFixed(1)} °C`;
      if (!spInitialized) {
        el.spMin.value = Number(sp[0]).toFixed(1);
        el.spMax.value = Number(sp[1]).toFixed(1);
        spInitialized = true;
      }

      const r = tel.r || [0, 0, 0, 0];
      updateRelayBtn(el.btnLight, r[0] === 1, false);
      updateRelayBtn(el.btnPump, r[1] === 1, false);
      // Khi đang ở AUTO hoặc lỗi cảm biến, khóa nút bấm tay cho Sưởi
      updateRelayBtn(el.btnHeat, r[2] === 1, isAuto || isErr);
    }

    const hist = (data.history || []).filter(p => Number(p.err) === 0 && p.tmp !== null);
    chart.data.labels = hist.map(p => p.t);
    chart.data.datasets[0].data = hist.map(p => p.tmp);
    chart.update();

    if (data.last_ack && (Date.now() / 1000 - data.last_ack.recv_ts) < 6) {
      const ok = Number(data.last_ack.ok) === 1;
      setStatus(
        ok ? `Uno đã thực thi #${data.last_ack.seq}` : `Lệnh #${data.last_ack.seq} lỗi: ${data.last_ack.err || "fail"}`,
        ok ? "ok" : "err"
      );
    }
  } catch (err) {
    setBadge(el.badgeMqtt, false, "Mất kết nối server");
  }
}

el.btnAuto.addEventListener("click", () => sendCmd({ mod: "auto" }));
el.btnManual.addEventListener("click", () => sendCmd({ mod: "manual" }));

[el.btnLight, el.btnPump, el.btnHeat].forEach(btn => {
  btn.addEventListener("click", () => {
    const idx = Number(btn.dataset.idx);
    const current = latestTel?.r?.[idx] ?? 0;
    const r = [-1, -1, -1, -1];
    r[idx] = current ? 0 : 1;
    sendCmd({ r });
  });
});

el.spForm.addEventListener("submit", e => {
  e.preventDefault();
  const minVal = parseFloat(el.spMin.value);
  const maxVal = parseFloat(el.spMax.value);
  sendCmd({ sp: [minVal, maxVal] });
});

pollState();
setInterval(pollState, 2000);