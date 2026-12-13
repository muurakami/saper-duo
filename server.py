"""Сапёр на двоих: сервер хранит мины и счёт, браузер рисует туман и шлёт open."""

from __future__ import annotations

import asyncio
import errno
import io
import json
import logging
import os
import random
import socket
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_VENV_PY = ROOT / ".venv" / "bin" / "python"


def _ensure_venv() -> None:
    """System python3 has no deps — re-exec via .venv/bin/python (argv0 finds pyvenv.cfg)."""
    try:
        import fastapi  # noqa: F401
        return
    except ModuleNotFoundError:
        pass
    in_project_venv = Path(sys.prefix).resolve() == (ROOT / ".venv").resolve()
    if not in_project_venv and _VENV_PY.exists():
        os.execv(str(_VENV_PY), [str(_VENV_PY), str(ROOT / "server.py"), *sys.argv[1:]])
    raise SystemExit(
        "Нет зависимостей. Один раз:\n"
        f"  cd {ROOT} && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt\n"
        "Потом:\n"
        "  python3 server.py   # или ./run"
    )


_ensure_venv()

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
import segno
import uvicorn

# id -> (cols, rows, mines). Лёгкое = прежние 9×9 / 10.
PRESETS: dict[str, tuple[int, int, int]] = {
    "mini": (8, 8, 8),
    "easy": (9, 9, 10),
    "mid": (12, 12, 22),
    "big": (16, 16, 40),
}
SIZE, _ROWS, MINE_COUNT = PRESETS["easy"]
BOT_LEVELS = ("easy", "normal", "hard")
STATIC = ROOT / "static"

VIEW_KEYS = {
    "type",
    "you",
    "playerId",
    "phase",
    "turn",
    "yourTurn",
    "board",
    "minesLeft",
    "preset",
    "cols",
    "rows",
    "mineCount",
    "scores",
    "status",
    "notice",
    "winner",
    "rematchVotes",
    "botLevel",
}


def is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def clean_name(name: str, fallback: str) -> str:
    cleaned = "".join(ch for ch in name.strip() if ch.isprintable())[:16]
    return cleaned or fallback


def bot_level(value: object) -> str:
    return value if isinstance(value, str) and value in BOT_LEVELS else "normal"


def clean_preset(value: object) -> str:
    return value if isinstance(value, str) and value in PRESETS else "easy"


def neighbors(x: int, y: int, cols: int = SIZE, rows: int = SIZE) -> list[tuple[int, int]]:
    cells: list[tuple[int, int]] = []
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dx == 0 and dy == 0:
                continue
            nx, ny = x + dx, y + dy
            if 0 <= nx < cols and 0 <= ny < rows:
                cells.append((nx, ny))
    return cells


def _dims(board: list[list[str]]) -> tuple[int, int]:
    rows = len(board)
    cols = len(board[0]) if rows else 0
    return cols, rows


def _new_player(player_id: str, name: str) -> dict:
    return {
        "id": player_id,
        "name": name,
        "connected": True,
        "wins": 0,
        "opens": 0,
        "mines_hit": 0,
    }


def _score(player: dict | None) -> dict | None:
    if player is None:
        return None
    return {
        "name": player["name"],
        "wins": player["wins"],
        "opens": player["opens"],
        "mines_hit": player["mines_hit"],
        "connected": player["connected"],
    }


class Game:
    def __init__(self, rng: random.Random | None = None, preset: str = "easy") -> None:
        self.rng = rng or random.Random()
        self.preset = clean_preset(preset)
        self.cols, self.rows, self.mine_count = PRESETS[self.preset]
        self.players: list[dict | None] = [None, None]
        self.phase = "lobby"
        self.turn: int | None = None
        self.winner: int | None = None
        self.notice = ["", ""]
        self.rematch_votes: set[int] = set()
        self.mines: set[tuple[int, int]] = set()
        self.numbers = self._zeros()
        self.opened: set[tuple[int, int]] = set()
        self.generated = False
        self.first_open_done = False

    def _zeros(self) -> list[list[int]]:
        return [[0] * self.cols for _ in range(self.rows)]

    def _near(self, x: int, y: int) -> list[tuple[int, int]]:
        return neighbors(x, y, self.cols, self.rows)

    def join(self, player_id: str, name: str) -> tuple[int | None, str | None, str | None]:
        player_id = player_id.strip()[:64]
        if player_id:
            for index, player in enumerate(self.players):
                if player and player["id"] == player_id and not player.get("bot"):
                    if name.strip():
                        player["name"] = clean_name(name, player["name"])
                    player["connected"] = True
                    self.refresh_phase()
                    return index, player["id"], None
        for index, player in enumerate(self.players):
            if player is None:
                assigned = player_id or str(uuid.uuid4())
                self.players[index] = _new_player(
                    assigned, clean_name(name, f"Игрок {index + 1}")
                )
                self.refresh_phase()
                return index, assigned, None
        return None, None, "Стол занят"

    def refresh_phase(self) -> None:
        if self.players[0] is None or self.players[1] is None:
            self.phase = "lobby"
            return
        if self.phase == "finished":
            return
        if self.phase != "battle":
            self.start_battle()

    def start_battle(self) -> None:
        self.phase = "battle"
        self.turn = self.rng.randrange(2)
        self.winner = None
        self.notice = ["", ""]
        self.rematch_votes = set()
        self.mines = set()
        self.numbers = self._zeros()
        self.opened = set()
        self.generated = False
        self.first_open_done = False
        for player in self.players:
            if player is None:
                continue
            player["opens"] = 0
            player["mines_hit"] = 0

    def generate(self, safe_x: int | None = None, safe_y: int | None = None) -> None:
        # Первый клик безопасен: эта клетка не мина. Соседей не запрещаем.
        forbidden: set[tuple[int, int]] = set()
        if (
            safe_x is not None
            and safe_y is not None
            and 0 <= safe_x < self.cols
            and 0 <= safe_y < self.rows
        ):
            forbidden.add((safe_x, safe_y))
        cells = [
            (x, y)
            for y in range(self.rows)
            for x in range(self.cols)
            if (x, y) not in forbidden
        ]
        self.mines = set(self.rng.sample(cells, self.mine_count))
        self.numbers = self._zeros()
        for mx, my in self.mines:
            for nx, ny in self._near(mx, my):
                if (nx, ny) not in self.mines:
                    self.numbers[ny][nx] += 1
        self.generated = True

    def _flood(self, x: int, y: int) -> list[tuple[int, int]]:
        if (x, y) in self.opened or (x, y) in self.mines:
            return []
        revealed: list[tuple[int, int]] = []
        stack = [(x, y)]
        while stack:
            cx, cy = stack.pop()
            if (cx, cy) in self.opened or (cx, cy) in self.mines:
                continue
            self.opened.add((cx, cy))
            revealed.append((cx, cy))
            if self.numbers[cy][cx] != 0:
                continue
            for nx, ny in self._near(cx, cy):
                if (nx, ny) not in self.opened and (nx, ny) not in self.mines:
                    stack.append((nx, ny))
        return revealed

    def open(self, seat: int, x: object, y: object) -> str | None:
        if self.phase != "battle":
            return "Партия не идёт"
        if not all(player and player["connected"] for player in self.players):
            return "Соперник отключился"
        if self.turn != seat:
            return "Не ваш ход"
        if not is_int(x) or not is_int(y) or not (0 <= x < self.cols and 0 <= y < self.rows):
            return "Мимо поля"
        if (x, y) in self.opened:
            return "Уже открыто"
        player = self.players[seat]
        assert player is not None

        if not self.generated:
            self.generate(x, y)
        elif not self.first_open_done and (x, y) in self.mines:
            # Safe first click: regenerate so the first cell is never a mine.
            self.generate(x, y)

        self.first_open_done = True

        if (x, y) in self.mines:
            self.opened.add((x, y))
            player["mines_hit"] = 1
            self.phase = "finished"
            self.winner = 1 - seat
            self.turn = None
            winner = self.players[1 - seat]
            if winner is not None:
                winner["wins"] += 1
            self.notice[seat] = "Мина"
            self.notice[1 - seat] = "Соперник подорвался"
            return None

        revealed = self._flood(x, y)
        player["opens"] += len(revealed)
        safe_total = self.cols * self.rows - self.mine_count
        if len(self.opened) >= safe_total:
            self.phase = "finished"
            self.winner = seat
            self.turn = None
            player["wins"] += 1
            self.notice[seat] = "Поле очищено"
            self.notice[1 - seat] = "Соперник очистил поле"
            return None

        self.turn = 1 - seat
        self.notice[seat] = f"Открыто: {len(revealed)}"
        self.notice[1 - seat] = "Соперник открыл клетки"
        return None

    def surrender(self, seat: int) -> str | None:
        if self.phase != "battle":
            return "Сейчас не бой"
        winner = self.players[1 - seat]
        if winner is None:
            return "Соперник вышел"
        self.phase = "finished"
        self.winner = 1 - seat
        self.turn = None
        winner["wins"] += 1
        self.notice[seat] = "Вы сдались"
        self.notice[1 - seat] = "Соперник сдался"
        return None

    def leave(self, seat: int) -> None:
        self.players[seat] = None
        other = self.players[1 - seat]
        if other is not None:
            other["opens"] = 0
            other["mines_hit"] = 0
        self.phase = "lobby"
        self.turn = None
        self.winner = None
        self.notice = ["", ""]
        self.rematch_votes = set()
        self.mines = set()
        self.numbers = self._zeros()
        self.opened = set()
        self.generated = False
        self.first_open_done = False

    def rematch(self, seat: int) -> str | None:
        if self.phase != "finished":
            return "Реванш сейчас недоступен"
        if self.players[seat] is None:
            return "Сначала сядьте за стол"
        if seat in self.rematch_votes:
            return None
        self.rematch_votes.add(seat)
        other = self.players[1 - seat]
        if other is not None and other.get("bot"):
            self.rematch_votes.add(1 - seat)
        if len(self.rematch_votes) < 2:
            self.notice[seat] = "Ждём согласия соперника"
            self.notice[1 - seat] = "Соперник предлагает реванш"
            return None
        self.start_battle()
        return None

    def status_for(self, seat: int) -> str:
        me = self.players[seat]
        other = self.players[1 - seat]
        if me is None:
            return ""
        if self.phase == "lobby":
            return "Ждём второго игрока. Назови ему код стола"
        if self.phase == "battle":
            if not me["connected"] or other is None or not other["connected"]:
                return "Соперник отключился. Партия на паузе"
            if self.turn == seat:
                return "Ваш ход"
            return "Ход соперника"
        if self.winner == seat:
            return "Победа"
        return "Поражение"

    def visible_board(self) -> list[list[str]]:
        reveal = self.phase == "finished"
        board: list[list[str]] = []
        for y in range(self.rows):
            row: list[str] = []
            for x in range(self.cols):
                cell = (x, y)
                if cell in self.mines and (reveal or cell in self.opened):
                    row.append("mine")
                elif cell in self.opened:
                    row.append(str(self.numbers[y][x]))
                else:
                    row.append("closed")
            board.append(row)
        return board

    def view(self, seat: int) -> dict:
        player = self.players[seat]
        assert player is not None
        online = all(item and item["connected"] for item in self.players)
        mines_left = max(0, self.mine_count - sum(1 for p in self.players if p and p["mines_hit"]))
        payload = {
            "type": "state",
            "you": seat,
            "playerId": player["id"],
            "phase": self.phase,
            "turn": self.turn,
            "yourTurn": self.phase == "battle" and self.turn == seat and online,
            "board": self.visible_board(),
            "minesLeft": mines_left if self.phase in ("battle", "finished") else None,
            "preset": self.preset,
            "cols": self.cols,
            "rows": self.rows,
            "mineCount": self.mine_count,
            "scores": [_score(item) for item in self.players],
            "status": self.status_for(seat),
            "notice": self.notice[seat],
            "winner": self.winner,
            "rematchVotes": [index in self.rematch_votes for index in range(2)],
            "botLevel": next(
                (
                    item.get("level", "normal")
                    for item in self.players
                    if item and item.get("bot")
                ),
                None,
            ),
        }
        assert set(payload) == VIEW_KEYS
        return payload


def obvious_mines(board: list[list[str]]) -> set[tuple[int, int]]:
    """Cells that must be mines given opened numbers (simple 1-with-1-closed rule)."""
    cols, rows = _dims(board)
    marked: set[tuple[int, int]] = set()
    for y in range(rows):
        for x in range(cols):
            value = board[y][x]
            if value not in {"1", "2", "3", "4", "5", "6", "7", "8"}:
                continue
            closed = [(nx, ny) for nx, ny in neighbors(x, y, cols, rows) if board[ny][nx] == "closed"]
            if len(closed) == int(value):
                marked.update(closed)
    return marked


def deduced_safe(board: list[list[str]]) -> list[tuple[int, int]]:
    """Closed cells that cannot be mines: number already equals known mine neighbors."""
    cols, rows = _dims(board)
    known = obvious_mines(board)
    found: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for y in range(rows):
        for x in range(cols):
            value = board[y][x]
            if value not in {"1", "2", "3", "4", "5", "6", "7", "8"}:
                continue
            closed = [(nx, ny) for nx, ny in neighbors(x, y, cols, rows) if board[ny][nx] == "closed"]
            marked = [cell for cell in closed if cell in known]
            if not marked or len(marked) != int(value):
                continue
            for cell in closed:
                if cell not in known and cell not in seen:
                    seen.add(cell)
                    found.append(cell)
    return found


def choose_open(game: Game, level: str = "normal") -> tuple[int, int]:
    board = game.visible_board()
    closed = [
        (x, y)
        for y in range(game.rows)
        for x in range(game.cols)
        if board[y][x] == "closed"
    ]
    if not closed:
        return 0, 0
    if level == "hard":
        forced = deduced_safe(board)
        if forced:
            return game.rng.choice(forced)
    if level == "easy":
        return game.rng.choice(closed)
    avoid = obvious_mines(board)
    safe = [cell for cell in closed if cell not in avoid]
    if safe:
        return game.rng.choice(safe)
    return game.rng.choice(closed)


def play_bot(table: "Table") -> None:
    game = table.game
    seat = next(
        (index for index, player in enumerate(game.players) if player and player.get("bot")),
        None,
    )
    if seat is None:
        return
    bot = game.players[seat]
    assert bot is not None
    for _ in range(game.cols * game.rows):
        if game.phase != "battle" or game.turn != seat:
            return
        if not all(player and player["connected"] for player in game.players):
            return
        x, y = choose_open(game, bot.get("level", "normal"))
        if game.open(seat, x, y):
            return


CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class Table:
    def __init__(self, code: str, preset: str = "easy") -> None:
        self.code = code
        self.game = Game(preset=preset)
        self.sockets: dict[int, WebSocket] = {}


app = FastAPI()
tables: dict[str, Table] = {}
_lock: asyncio.Lock | None = None


def reset_table() -> None:
    global _lock
    tables.clear()
    _lock = None


def _new_code() -> str:
    while True:
        code = "".join(random.choice(CODE_ALPHABET) for _ in range(4))
        if code not in tables:
            return code


def clean_code(value: str) -> str:
    return "".join(ch for ch in value.upper() if ch in CODE_ALPHABET)[:4]


def _frames(table: Table) -> list[tuple[WebSocket, dict]]:
    frames = []
    for index, sock in table.sockets.items():
        payload = table.game.view(index)
        payload["code"] = table.code
        payload["bot"] = any(player and player.get("bot") for player in table.game.players)
        frames.append((sock, payload))
    return frames


def _take_seat(
    table: Table, ws: WebSocket, player_id: str, name: str
) -> tuple[str | None, int | None, WebSocket | None]:
    new_seat, _assigned, error = table.game.join(player_id, name)
    if error or new_seat is None:
        return "Этот стол занят", None, None
    previous = table.sockets.get(new_seat)
    table.sockets[new_seat] = ws
    if previous is ws:
        previous = None
    return None, new_seat, previous


def _table_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _static(name: str, media_type: str) -> FileResponse:
    return FileResponse(
        STATIC / name,
        media_type=media_type,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/")
async def index() -> FileResponse:
    return _static("index.html", "text/html; charset=utf-8")


@app.get("/style.css")
async def css() -> FileResponse:
    return _static("style.css", "text/css; charset=utf-8")


@app.get("/app.js")
async def javascript() -> FileResponse:
    return _static("app.js", "text/javascript; charset=utf-8")


def public_url(code: str = "") -> str:
    base = f"http://{lan_ip()}:8000/"
    cleaned = clean_code(code)
    if len(cleaned) == 4:
        return f"{base}?code={cleaned}"
    return base


@app.get("/host")
def host() -> dict[str, str]:
    return {"url": public_url()}


@app.get("/qr.svg")
def qr(code: str = "") -> Response:
    drawing = segno.make(public_url(code), error="m")
    buffer = io.BytesIO()
    drawing.save(
        buffer,
        kind="svg",
        scale=5,
        border=2,
        dark="#141210",
        light="#efe6d8",
        xmldecl=False,
        svgns=True,
        nl=False,
    )
    return Response(buffer.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


def _dispatch(
    table: Table | None, seat: int | None, msg: dict, ws: WebSocket
) -> tuple[str | None, int | None, Table | None, WebSocket | None]:
    kind = msg.get("type")
    name = msg.get("name") if isinstance(msg.get("name"), str) else ""
    player_id = msg.get("playerId") if isinstance(msg.get("playerId"), str) else ""
    if kind in ("create", "join", "bot"):
        if table is not None and seat is not None and table.sockets.get(seat) is ws:
            return None, seat, table, None
        preset = clean_preset(msg.get("preset"))
        if kind == "bot":
            table = Table(_new_code(), preset)
            tables[table.code] = table
            error, new_seat, previous = _take_seat(table, ws, player_id, name)
            if error or new_seat is None:
                return error or "Этот стол занят", seat, table, previous
            bot_seat, _, bot_error = table.game.join(f"bot-{table.code}", "Бот")
            if bot_error or bot_seat is None:
                return bot_error or "Этот стол занят", new_seat, table, previous
            bot = table.game.players[bot_seat]
            assert bot is not None
            bot["bot"] = True
            bot["level"] = bot_level(msg.get("difficulty"))
            return None, new_seat, table, previous
        if kind == "create":
            table = Table(_new_code(), preset)
            tables[table.code] = table
            error, new_seat, previous = _take_seat(table, ws, player_id, name)
            return error, new_seat, table, previous
        code = clean_code(msg.get("code") if isinstance(msg.get("code"), str) else "")
        if len(code) != 4:
            return "Введи код стола", seat, table, None
        found = tables.get(code)
        if found is None:
            return "Такого стола нет", seat, table, None
        error, new_seat, previous = _take_seat(found, ws, player_id, name)
        return error, new_seat if error is None else seat, found if error is None else table, previous
    if table is None or seat is None or table.game.players[seat] is None:
        return "Сначала создай стол или введи код", seat, table, None
    if table.sockets.get(seat) is not ws:
        return "Подключение заменено", seat, table, None
    game = table.game
    if kind == "open":
        return game.open(seat, msg.get("x"), msg.get("y")), seat, table, None
    if kind == "surrender":
        return game.surrender(seat), seat, table, None
    if kind == "leave":
        if game.phase == "battle":
            return "Нельзя выйти во время партии", seat, table, None
        table.sockets.pop(seat, None)
        game.leave(seat)
        other_seat = 1 - seat
        other = game.players[other_seat]
        if other is not None and other.get("bot"):
            game.leave(other_seat)
        if all(player is None for player in game.players):
            tables.pop(table.code, None)
            return None, None, None, None
        return None, None, table, None
    if kind == "rematch":
        return game.rematch(seat), seat, table, None
    return "Некорректное сообщение", seat, table, None


async def _push(frames: list[tuple[WebSocket, dict]]) -> None:
    for sock, frame in frames:
        try:
            await sock.send_json(frame)
        except Exception:
            pass


@app.websocket("/ws")
async def socket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    seat: int | None = None
    table: Table | None = None
    try:
        while True:
            try:
                raw = await ws.receive_text()
            except WebSocketDisconnect:
                break
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await ws.send_json({"type": "error", "error": "Некорректное сообщение"})
                continue
            if not isinstance(msg, dict):
                await ws.send_json({"type": "error", "error": "Некорректное сообщение"})
                continue
            async with _table_lock():
                frames = []
                previous = None
                try:
                    error, new_seat, new_table, previous = _dispatch(table, seat, msg, ws)
                except Exception:
                    logging.exception("ws dispatch")
                    error, new_seat, new_table = "Ошибка сервера", seat, table
                if error is None:
                    seat = new_seat
                    table = new_table
                    if table is not None:
                        try:
                            play_bot(table)
                            frames = _frames(table)
                        except Exception:
                            logging.exception("ws state")
                            error = "Ошибка сервера"
                            frames = []
            if previous is not None:
                try:
                    await previous.send_json({"type": "replaced"})
                except Exception:
                    pass
                try:
                    await previous.close(code=4000)
                except Exception:
                    pass
            if error:
                try:
                    await ws.send_json({"type": "error", "error": error})
                except Exception:
                    break
                continue
            await _push(frames)
    finally:
        async with _table_lock():
            frames = []
            if table is not None and seat is not None and table.sockets.get(seat) is ws:
                table.sockets.pop(seat, None)
                player = table.game.players[seat]
                if player is not None:
                    player["connected"] = False
                frames = _frames(table)
        await _push(frames)


def _private_ip(ip: str) -> bool:
    parts = ip.split(".")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return False
    a, b = int(parts[0]), int(parts[1])
    return a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31)


def lan_ip() -> str:
    try:
        listing = subprocess.check_output(["ifconfig"], text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        listing = ""
    iface = ""
    wifi: list[str] = []
    other: list[str] = []
    for line in listing.splitlines():
        if line and not line[:1].isspace():
            iface = line.split(":", 1)[0]
        if "inet " not in line:
            continue
        ip = line.split()[1]
        if iface.startswith(("lo", "utun", "awdl", "llw", "bridge", "gif", "stf")):
            continue
        if not _private_ip(ip):
            continue
        if iface.startswith("en"):
            wifi.append(ip)
        else:
            other.append(ip)
    if wifi:
        return wifi[0]
    if other:
        return other[0]
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        ip = probe.getsockname()[0]
        return ip if _private_ip(ip) else "127.0.0.1"
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def bind_port(port: int) -> socket.socket:
    """Dual-stack so both localhost (::1) and 127.0.0.1 hit the server."""
    try:
        return socket.create_server(("::", port), family=socket.AF_INET6, dualstack_ipv6=True)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, errno.EACCES):
            raise
        return socket.create_server(("0.0.0.0", port), family=socket.AF_INET)


def main() -> None:
    port = 8000
    if not (STATIC / "index.html").is_file():
        raise SystemExit(f"Нет {STATIC / 'index.html'}")
    try:
        sock = bind_port(port)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            raise SystemExit(
                f"Порт {port} уже занят — предыдущий server.py ещё запущен.\n"
                f"Останови его (Ctrl+C в том терминале) и запусти снова."
            ) from exc
        raise
    url = public_url()
    print("Открой: http://127.0.0.1:8000")
    print("или:    http://localhost:8000")
    print(f"С телефона в той же Wi-Fi: {url}")
    try:
        segno.make(url, error="m").terminal(compact=True)
    except Exception:
        logging.exception("qr terminal")
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="info")
    uvicorn.Server(config).run(sockets=[sock])


if __name__ == "__main__":
    main()
