const PRESET_NAMES = {
  mini: "Мини",
  easy: "Лёгкое",
  mid: "Среднее",
  big: "Большое",
};

const $ = (selector) => document.querySelector(selector);

let preset = sessionStorage.getItem("preset") || "easy";

let ws = null;
let state = null;
let joined = false;
let stopReconnect = false;
let pendingEntry = null;
let movePending = false;

function send(msg) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function mineSvg() {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "mine-icon");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = `
    <circle cx="12" cy="12" r="6.5" fill="currentColor"/>
    <g stroke="currentColor" stroke-width="2" stroke-linecap="round">
      <line x1="12" y1="2" x2="12" y2="5"/>
      <line x1="12" y1="19" x2="12" y2="22"/>
      <line x1="2" y1="12" x2="5" y2="12"/>
      <line x1="19" y1="12" x2="22" y2="12"/>
      <line x1="4.8" y1="4.8" x2="6.9" y2="6.9"/>
      <line x1="17.1" y1="17.1" x2="19.2" y2="19.2"/>
      <line x1="17.1" y1="6.9" x2="19.2" y2="4.8"/>
      <line x1="4.8" y1="19.2" x2="6.9" y2="17.1"/>
    </g>
  `;
  return svg;
}

function renderBoard(host, board) {
  host.replaceChildren();
  const rows = board?.length || state?.rows || 9;
  const cols = board?.[0]?.length || state?.cols || 9;
  const grid = document.createElement("div");
  grid.className = "board";
  if (cols >= 14) grid.classList.add("is-dense");
  grid.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
  for (let y = 0; y < rows; y += 1) {
    for (let x = 0; x < cols; x += 1) {
      const value = board?.[y]?.[x] ?? "closed";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "cell";
      button.dataset.x = String(x);
      button.dataset.y = String(y);
      if (value === "closed") {
        button.classList.add("closed");
      } else if (value === "mine") {
        button.classList.add("mine");
        button.append(mineSvg());
      } else {
        button.classList.add("open");
        if (value !== "0") {
          button.classList.add(`n${value}`);
          button.textContent = value;
        }
      }
      grid.append(button);
    }
  }
  host.append(grid);
  return grid;
}

function renderScores() {
  const root = $("#scores");
  root.replaceChildren();
  if (!state) return;
  state.scores.forEach((score, index) => {
    const card = document.createElement("article");
    card.className = "score";
    card.dataset.seat = String(index);
    if (index === state.you) card.classList.add("is-you");
    if (!score) {
      card.innerHTML = "<h2>Свободно</h2>";
      root.append(card);
      return;
    }
    if (!score.connected) card.classList.add("is-offline");
    if (state.phase === "battle" && state.turn === index) card.classList.add("is-turn");
    card.innerHTML = `
      <h2>${escapeHtml(score.name)}</h2>
      <dl>
        <div><dt>победы</dt><dd class="wins">${score.wins}</dd></div>
        <div><dt>открыто</dt><dd class="opens">${score.opens}</dd></div>
        <div><dt>мины</dt><dd class="mines">${score.mines_hit}</dd></div>
      </dl>
    `;
    root.append(card);
  });
}

function render() {
  if (!state) return;
  $("#status").textContent = state.status;
  $("#notice").textContent = state.notice || "";
  $("#home").hidden = true;

  const badge = $("#table-code");
  if (state.bot) {
    badge.hidden = false;
    badge.classList.remove("is-code");
    const levels = { easy: "лёгкий", normal: "обычный", hard: "сложный" };
    badge.textContent = state.botLevel
      ? `против бота · ${levels[state.botLevel] || state.botLevel}`
      : "против бота";
  } else if (state.code) {
    badge.hidden = false;
    badge.classList.add("is-code");
    badge.textContent = state.code;
  } else {
    badge.hidden = true;
    badge.classList.remove("is-code");
  }

  $("#mines-left").hidden = true;

  const phone = $("#phone");
  if (!state.bot && state.code) {
    showPhone(state.code);
    const inMatch = state.phase === "battle" || state.phase === "finished";
    phone.classList.toggle("is-compact", inMatch);
    $("#qr-caption").textContent = inMatch
      ? "QR и код остаются на столе, если кто-то переподключится."
      : "Наведи камеру — телефон откроет этот стол.";
  } else {
    phone.hidden = true;
    phone.classList.remove("is-compact");
  }

  const title = $("#field-title");
  if (title && state.cols && state.rows) {
    const label = PRESET_NAMES[state.preset] || "Поле";
    title.textContent = `${label} · ${state.cols}×${state.rows} · ${state.mineCount} мин`;
  }

  $("#battle").hidden = state.phase !== "battle" && state.phase !== "finished";
  $("#rematch").hidden = state.phase !== "finished";
  const votes = state.rematchVotes || [false, false];
  const myVote = Boolean(votes[state.you]);
  const theirVote = Boolean(votes[1 - state.you]);
  $("#rematch").disabled = myVote;
  $("#rematch").textContent = myVote
    ? "Ждём соперника…"
    : theirVote
      ? "Соперник согласен: реванш"
      : "Реванш";
  $("#leave").hidden = state.phase === "battle";

  renderScores();

  if (state.phase === "battle" || state.phase === "finished") {
    const grid = renderBoard($("#board-host"), state.board);
    for (const button of grid.querySelectorAll("button")) {
      const closed = button.classList.contains("closed");
      button.disabled = !state.yourTurn || !closed;
    }
  }
}

function applyState(next) {
  movePending = false;
  state = next;
  $("#error").hidden = true;
  render();
}

function showHome(text) {
  stopReconnect = true;
  joined = false;
  state = null;
  sessionStorage.removeItem("playerId");
  sessionStorage.removeItem("code");
  $("#home").hidden = false;
  $("#phone").classList.remove("is-compact");
  $("#table-code").hidden = true;
  $("#mines-left").hidden = true;
  showPhone("");
  $("#leave").hidden = true;
  $("#battle").hidden = true;
  $("#status").textContent = text;
}

function showError(text) {
  movePending = false;
  $("#error").hidden = false;
  $("#error").textContent = text;
  if (text === "Такого стола нет" || text === "Этот стол занят" || text === "Введи код стола") {
    showHome(text);
    return;
  }
  if (state) render();
}

function resumeEntry() {
  return {
    type: "join",
    code: sessionStorage.getItem("code") || "",
    playerId: sessionStorage.getItem("playerId") || "",
    name: $("#name").value.trim() || sessionStorage.getItem("name") || "",
  };
}

function connect(entry) {
  pendingEntry = entry;
  if (ws && ws.readyState === WebSocket.OPEN) {
    send(entry);
    return;
  }
  if (ws && ws.readyState === WebSocket.CONNECTING) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const socket = new WebSocket(`${proto}://${location.host}/ws`);
  ws = socket;
  socket.addEventListener("open", () => {
    if (ws === socket) send(pendingEntry);
  });
  socket.addEventListener("message", (event) => {
    if (ws !== socket) return;
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }
    if (msg.type === "replaced") {
      stopReconnect = true;
      $("#status").textContent = "Игра открыта в другой вкладке. Здесь подключение остановлено.";
      return;
    }
    if (msg.type === "error") {
      showError(msg.error);
      return;
    }
    if (msg.type === "state") {
      sessionStorage.setItem("playerId", msg.playerId);
      if (msg.code) sessionStorage.setItem("code", msg.code);
      joined = true;
      applyState(msg);
    }
  });
  socket.addEventListener("close", (event) => {
    if (ws !== socket) return;
    ws = null;
    if (stopReconnect || event.code === 4000) return;
    if (!sessionStorage.getItem("code") || !sessionStorage.getItem("playerId")) {
      $("#status").textContent = "Нет связи с сервером.";
      return;
    }
    $("#status").textContent = "Нет связи. Подключаемся снова…";
    setTimeout(() => connect(resumeEntry()), 800);
  });
}

function onOpen(event) {
  const button = event.target.closest("button[data-x]");
  if (!button || !state?.yourTurn || button.disabled || movePending) return;
  movePending = true;
  for (const cell of $("#board-host").querySelectorAll("button")) cell.disabled = true;
  send({ type: "open", x: Number(button.dataset.x), y: Number(button.dataset.y) });
}

$("#home").addEventListener("submit", (event) => {
  event.preventDefault();
  const name = $("#name").value.trim();
  sessionStorage.setItem("name", name);
  sessionStorage.removeItem("playerId");
  sessionStorage.removeItem("code");
  stopReconnect = false;
  joined = false;
  $("#status").textContent = "Создаём стол…";
  $("#error").hidden = true;
  connect({ type: "create", name, preset });
});

$("#bot").addEventListener("click", () => {
  const name = $("#name").value.trim();
  const difficulty = $("#difficulty").value;
  sessionStorage.setItem("name", name);
  sessionStorage.setItem("difficulty", difficulty);
  sessionStorage.setItem("preset", preset);
  sessionStorage.removeItem("playerId");
  sessionStorage.removeItem("code");
  stopReconnect = false;
  joined = false;
  $("#status").textContent = "Сажаем бота…";
  $("#error").hidden = true;
  connect({ type: "bot", name, difficulty, preset });
});

$("#enter").addEventListener("click", () => {
  const name = $("#name").value.trim();
  const code = $("#code").value.trim().toUpperCase();
  sessionStorage.setItem("name", name);
  stopReconnect = false;
  joined = false;
  $("#status").textContent = "Входим…";
  $("#error").hidden = true;
  connect({ type: "join", code, name, playerId: "" });
});

$("#code").addEventListener("input", () => {
  $("#code").value = $("#code").value.toUpperCase();
});

function selectPreset(id) {
  preset = PRESET_NAMES[id] ? id : "easy";
  sessionStorage.setItem("preset", preset);
  for (const button of $("#presets").querySelectorAll(".preset")) {
    button.classList.toggle("is-on", button.dataset.preset === preset);
  }
}

$("#presets").addEventListener("click", (event) => {
  const button = event.target.closest(".preset");
  if (!button) return;
  selectPreset(button.dataset.preset);
});

selectPreset(preset);

$("#leave").addEventListener("click", () => {
  if (!state || state.phase === "battle") return;
  send({ type: "leave" });
  showHome("Стол покинут. Создай новый или введи код.");
});

$("#rematch").addEventListener("click", () => send({ type: "rematch" }));
$("#board-host").addEventListener("click", onOpen);

function showPhone(code) {
  const box = $("#phone");
  if (!box) return;
  box.hidden = false;
  const target = code && hostUrl ? `${hostUrl}?code=${code}` : hostUrl;
  const src = code ? `/qr.svg?code=${encodeURIComponent(code)}` : "/qr.svg";
  if ($("#qr").getAttribute("src") !== src) $("#qr").src = src;
  $("#qr-url").textContent = target || "";
  $("#qr-caption").textContent = code
    ? "Наведи камеру — телефон откроет этот стол."
    : "Наведи камеру телефона. Оба устройства должны быть в одной Wi-Fi.";
}

let hostUrl = "";

const incomingCode = new URLSearchParams(location.search).get("code") || "";
if (incomingCode) {
  $("#code").value = incomingCode.toUpperCase().replace(/[^A-Z0-9]/g, "").slice(0, 4);
}

const savedName = sessionStorage.getItem("name");
if (savedName) $("#name").value = savedName;
const savedDifficulty = sessionStorage.getItem("difficulty");
if (savedDifficulty) $("#difficulty").value = savedDifficulty;

fetch("/host")
  .then((response) => response.json())
  .then((info) => {
    hostUrl = info.url || "";
    if (!$("#phone").hidden) showPhone($("#code").value.trim().toUpperCase());
  })
  .catch(() => {});

if (sessionStorage.getItem("playerId") && sessionStorage.getItem("code")) {
  connect(resumeEntry());
} else if ($("#code").value && $("#name").value.trim()) {
  const name = $("#name").value.trim();
  sessionStorage.setItem("name", name);
  stopReconnect = false;
  $("#status").textContent = "Входим…";
  connect({ type: "join", code: $("#code").value, name, playerId: "" });
}
