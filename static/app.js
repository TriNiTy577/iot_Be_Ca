const authRequired = document.body.dataset.authRequired === "1";
const MAX_CHART_POINTS = 60;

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
  chartInfo: document.getElementById("chartInfo"),
  sheetsInfo: document.getElementById("sheetsInfo"),
};

let latestTel = null;
let spInitialized = false;

const chartCanvas = document.getElementById("tempChart");
let chart = null;

if (chartCanvas && typeof Chart !== "undefined") {
  const ctx = chartCanvas.getContext("2d");

  const areaGradient = ctx.createLinearGradient(0, 0, 0, 260);
  areaGradient.addColorStop(0, "rgba(56, 189, 248, 0.28)");
  areaGradient.addColorStop(1, "rgba(56, 189, 248, 0.0)");

  chart = new Chart(ctx, {
    type: "line",
    data: {
      labels: [],
      datasets: [
        {
          label: "Nhiệt độ (°C)",
          data: [],
          borderColor: "#38bdf8",
          backgroundColor: areaGradient,
          borderWidth: 2,
          fill: true,
          tension: 0.3,
          pointRadius: 0,
          pointHoverRadius: 5,
          pointHoverBackgroundColor: "#38bdf8",
          pointHoverBorderColor: "#0f172a",
          pointHoverBorderWidth: 2,
          pointHitRadius: 12,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: {
        mode: "index",
        intersect: false,
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: "rgba(15, 23, 42, 0.92)",
          titleColor: "#93a4c3",
          bodyColor: "#e2e8f0",
          borderColor: "#334155",
          borderWidth: 1,
          padding: 10,
          displayColors: false,
          callbacks: {
            label: (c) => `Nhiệt độ: ${c.parsed.y.toFixed(1)}°C`,
          },
        },
      },
      scales: {
        x: {
          ticks: { color: "#93a4c3", maxTicksLimit: 7 },
          grid: { display: false },
        },
        y: {
          min: 0,
          max: 50,
          ticks: {
            stepSize: 10,
            color: "#93a4c3",
            callback: (v) => `${v}°C`,
          },
          grid: { color: "rgba(148, 163, 184, 0.12)" },
        },
      },
    },
  });
}

function setBadge(node, online, text) {
  node.textContent = text;
  node.className = "badge " + (online ? "online" : "offline");
}

function setStatus(msg, cls = "") {
  el.cmdStatus.textContent = msg;
  el.cmdStatus.className = "status-msg " + cls;
}

function updateRelayBtn(btn, isOn, disabled = false) {
  btn.classList.toggle("on", Boolean(isOn));
  btn.querySelector(".relay-state").textContent = isOn ? "BẬT" : "TẮT";
  btn.disabled = disabled;
}

function applyRelayAndModeUI(mod, r, isErr = false) {
  const effectiveMod = mod || latestTel?.mod || "auto";
  const isAuto = effectiveMod === "auto";
  el.modeLabel.textContent = isAuto ? "AUTO" : "MANUAL";
  el.btnAuto.classList.toggle("active", isAuto);
  el.btnManual.classList.toggle("active", !isAuto);
  if (latestTel) latestTel.mod = effectiveMod;

  if (r) {
    updateRelayBtn(el.btnLight, r[0] === 1, false);
    updateRelayBtn(el.btnPump, r[1] === 1, false);
    updateRelayBtn(el.btnHeat, r[2] === 1, isAuto || isErr);
    if (latestTel) latestTel.r = r;
  }
}

async function sendCmd(body) {
  const headers = { "Content-Type": "application/json" };
  if (authRequired && el.pinInput) {
    headers["X-API-Token"] = el.pinInput.value.trim();
  }
  setStatus("Đang gửi lệnh...");
  const t0 = performance.now();

  try {
    const res = await fetch("/api/cmd", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Lỗi gửi lệnh");

    const rttMs = Math.round(performance.now() - t0);
    if (data.ok && data.ack) {
      const ack = data.ack;
      if (Number(ack.ok) === 1) {
        applyRelayAndModeUI(ack.mod, ack.r, Number(latestTel?.err) === 1);
        setStatus(`Uno đã thực thi #${data.seq} (${rttMs} ms)`, "ok");
      } else {
        setStatus(`Lệnh #${data.seq} lỗi: ${ack.err || "fail"}`, "err");
      }
    } else {
      setStatus(`Lệnh #${data.seq} quá thời gian chờ ACK`, "err");
    }
  } catch (err) {
    setStatus(err.message, "err");
  }
}

function updateChart(rawHistory) {
  const filtered = (rawHistory || []).filter((p) => {
    const tmp = Number(p.tmp);
    return (
      Number(p.err) === 0 &&
      p.tmp !== null &&
      Number.isFinite(tmp) &&
      tmp > -10 &&
      tmp < 80
    );
  });

  const hist = filtered.slice(-MAX_CHART_POINTS);

  if (chart) {
    chart.data.labels = hist.map((p) => p.t || p.time || "");
    chart.data.datasets[0].data = hist.map((p) => Number(Number(p.tmp).toFixed(1)));
    chart.update("none");
  }

  if (el.chartInfo) {
    if (hist.length > 0) {
      const last = hist[hist.length - 1];
      const lastLabel = last.t || last.time || "";
      el.chartInfo.textContent = `${hist.length} điểm gần nhất • Cập nhật: ${lastLabel}`;
    } else {
      el.chartInfo.textContent = "Chưa có dữ liệu nhiệt độ";
    }
  }
}

async function pollState() {
  try {
    const res = await fetch("/api/state");
    const data = await res.json();

    setBadge(
      el.badgeMqtt,
      data.mqtt_connected,
      data.mqtt_connected ? "MQTT: Online" : "MQTT: Offline"
    );
    setBadge(
      el.badgeEsp,
      data.esp_online && data.esp_fresh,
      data.esp_online && data.esp_fresh ? "ESP32: Online" : "ESP32: Offline"
    );
    setBadge(
      el.badgeUart,
      data.uart_online && data.esp_fresh,
      data.uart_online && data.esp_fresh ? "UART: Online" : "UART: Offline"
    );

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

      applyRelayAndModeUI(tel.mod, tel.r || [0, 0, 0, 0], isErr);

      el.sensorLabel.textContent = isErr ? "Lỗi DS18B20" : "Bình thường";
      el.seqLabel.textContent = `#${tel.seq}`;

      const sp = tel.sp || [25, 27];
      el.spLabel.textContent = `${Number(sp[0]).toFixed(1)} / ${Number(sp[1]).toFixed(1)} °C`;
      if (!spInitialized) {
        el.spMin.value = Number(sp[0]).toFixed(1);
        el.spMax.value = Number(sp[1]).toFixed(1);
        spInitialized = true;
      }
    }

    updateChart(data.history);
  } catch (err) {
    setBadge(el.badgeMqtt, false, "Mất kết nối server");
  }
}

el.btnAuto.addEventListener("click", () => sendCmd({ mod: "auto" }));
el.btnManual.addEventListener("click", () => sendCmd({ mod: "manual" }));

[el.btnLight, el.btnPump, el.btnHeat].forEach((btn) => {
  btn.addEventListener("click", () => {
    const idx = Number(btn.dataset.idx);
    const current = latestTel?.r?.[idx] ?? 0;
    const r = [-1, -1, -1, -1];
    r[idx] = current ? 0 : 1;
    sendCmd({ r });
  });
});

el.spForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const minVal = parseFloat(el.spMin.value);
  const maxVal = parseFloat(el.spMax.value);
  sendCmd({ sp: [minVal, maxVal] });
});

pollState();
setInterval(pollState, 1500);