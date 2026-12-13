import random

from fastapi.testclient import TestClient

from server import (
    MINE_COUNT,
    SIZE,
    Game,
    Table,
    app,
    choose_open,
    play_bot,
    reset_table,
    tables,
)


def seated(turn=0, seed=0):
    game = Game(random.Random(seed))
    assert game.join("a", "Аня")[2] is None
    assert game.join("b", "Боря")[2] is None
    assert game.phase == "battle"
    game.turn = turn
    return game


def test_generate_places_exact_mine_count_on_sized_board():
    game = seated()
    game.generate(4, 4)
    assert len(game.mines) == MINE_COUNT
    assert all(0 <= x < SIZE and 0 <= y < SIZE for x, y in game.mines)
    assert (4, 4) not in game.mines
    board = game.visible_board()
    assert len(board) == SIZE
    assert all(len(row) == SIZE for row in board)


def test_open_safe_cell_updates_board_and_switches_turn():
    game = seated(turn=0, seed=1)
    game.generate(0, 0)
    # Force a known safe cell
    game.mines.discard((1, 1))
    for nx, ny in ((0, 0), (0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1), (2, 2)):
        game.mines.discard((nx, ny))
    # Rebuild numbers after manual mine edits
    game.numbers = [[0] * SIZE for _ in range(SIZE)]
    for mx, my in game.mines:
        for nx, ny in (
            (mx + dx, my + dy)
            for dy in (-1, 0, 1)
            for dx in (-1, 0, 1)
            if not (dx == 0 and dy == 0)
        ):
            if 0 <= nx < SIZE and 0 <= ny < SIZE and (nx, ny) not in game.mines:
                game.numbers[ny][nx] += 1
    # Ensure we still have MINE_COUNT by filling if needed
    while len(game.mines) < MINE_COUNT:
        for y in range(SIZE):
            for x in range(SIZE):
                if (x, y) not in game.mines and (x, y) != (1, 1):
                    game.mines.add((x, y))
                    if len(game.mines) >= MINE_COUNT:
                        break
            if len(game.mines) >= MINE_COUNT:
                break
    game.numbers = [[0] * SIZE for _ in range(SIZE)]
    for mx, my in game.mines:
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dx == 0 and dy == 0:
                    continue
                nx, ny = mx + dx, my + dy
                if 0 <= nx < SIZE and 0 <= ny < SIZE and (nx, ny) not in game.mines:
                    game.numbers[ny][nx] += 1

    before = game.visible_board()
    assert before[1][1] == "closed"
    assert game.open(0, 1, 1) is None
    after = game.visible_board()
    assert after[1][1] != "closed"
    assert game.turn == 1
    assert game.players[0]["opens"] >= 1


def test_open_mine_finishes_with_opponent_winner():
    game = seated(turn=0, seed=2)
    game.generate()
    mine = next(iter(game.mines))
    game.first_open_done = True
    assert game.open(0, mine[0], mine[1]) is None
    assert game.phase == "finished"
    assert game.winner == 1
    assert game.players[0]["mines_hit"] == 1
    assert game.players[1]["wins"] == 1


def test_state_hides_unopened_mines_until_finished():
    game = seated(turn=0, seed=3)
    game.generate(0, 0)
    view = game.view(0)
    flat = [cell for row in view["board"] for cell in row]
    assert "mine" not in flat
    assert all(cell == "closed" or cell.isdigit() for cell in flat)

    mine = next(iter(game.mines))
    game.first_open_done = True
    game.open(0, mine[0], mine[1])
    finished = game.view(0)
    assert any(cell == "mine" for row in finished["board"] for cell in row)


def test_wrong_turn_returns_error_without_changes():
    game = seated(turn=0, seed=4)
    game.generate(2, 2)
    board_before = [row[:] for row in game.visible_board()]
    opened_before = set(game.opened)
    assert game.open(1, 2, 2) == "Не ваш ход"
    assert game.visible_board() == board_before
    assert game.opened == opened_before
    assert game.turn == 0


def test_third_join_is_busy_and_create_gets_new_code():
    reset_table()
    client = TestClient(app)
    with client.websocket_connect("/ws") as first:
        first.send_json({"type": "create", "name": "Аня"})
        created = first.receive_json()
        assert created["type"] == "state"
        code = created["code"]
        with client.websocket_connect("/ws") as second:
            second.send_json({"type": "join", "name": "Боря", "code": code})
            joined = second.receive_json()
            assert joined["type"] == "state"
            assert joined["phase"] == "battle"
            with client.websocket_connect("/ws") as third:
                third.send_json({"type": "join", "name": "Кира", "code": code})
                busy = third.receive_json()
                assert busy["type"] == "error"
                assert busy["error"] == "Этот стол занят"
    with client.websocket_connect("/ws") as other:
        other.send_json({"type": "create", "name": "Новый"})
        again = other.receive_json()
        assert again["type"] == "state"
        assert again["code"] != code
    reset_table()


def test_reconnect_by_player_id_and_code():
    reset_table()
    client = TestClient(app)
    with client.websocket_connect("/ws") as first:
        first.send_json({"type": "create", "name": "Аня"})
        created = first.receive_json()
        code = created["code"]
        player_id = created["playerId"]
        with client.websocket_connect("/ws") as second:
            second.send_json({"type": "join", "name": "Боря", "code": code})
            second.receive_json()
            first.receive_json()
        with client.websocket_connect("/ws") as resume:
            resume.send_json(
                {"type": "join", "name": "Аня", "code": code, "playerId": player_id}
            )
            state = resume.receive_json()
            assert state["type"] == "state"
            assert state["playerId"] == player_id
            assert state["you"] == 0
            assert state["code"] == code
    reset_table()


def test_bot_easy_moves_when_turn_is_bots():
    table = Table("TEST")
    tables["TEST"] = table
    game = table.game
    game.rng = random.Random(5)
    assert game.join("human", "Аня")[2] is None
    bot_seat, _, err = game.join("bot-TEST", "Бот")
    assert err is None
    bot = game.players[bot_seat]
    bot["bot"] = True
    bot["level"] = "easy"
    game.turn = bot_seat
    assert game.phase == "battle"
    play_bot(table)
    assert len(game.opened) >= 1 or game.phase == "finished"
    tables.pop("TEST", None)


def test_choose_open_normal_avoids_obvious_mine():
    game = Game(random.Random(0))
    game.join("a", "Аня")
    game.join("b", "Боря")
    game.mines = {(0, 0)}
    game.generated = True
    game.first_open_done = True
    game.opened = {(1, 0)}
    game.numbers = [[0] * SIZE for _ in range(SIZE)]
    game.numbers[0][1] = 1
    for _ in range(20):
        x, y = choose_open(game, "normal")
        assert (x, y) != (0, 0)


def test_big_preset_is_16_by_16_with_40_mines():
    game = Game(random.Random(1), preset="big")
    assert game.join("a", "Аня")[2] is None
    assert game.join("b", "Боря")[2] is None
    game.turn = 0
    assert game.open(0, 0, 0) is None
    assert game.cols == 16 and game.rows == 16
    assert len(game.mines) == 40
    assert len(game.view(0)["board"]) == 16
    assert len(game.view(0)["board"][0]) == 16
    assert game.view(0)["preset"] == "big"


def test_safe_first_click_never_hits_mine():
    game = seated(turn=0, seed=9)
    assert game.open(0, 3, 3) is None
    assert (3, 3) not in game.mines
    assert (3, 3) in game.opened
    assert game.players[0]["mines_hit"] == 0
    assert len(game.mines) == MINE_COUNT


def test_leave_during_battle_does_not_wipe_match():
    reset_table()
    client = TestClient(app)
    with client.websocket_connect("/ws") as first:
        first.send_json({"type": "create", "name": "Аня"})
        created = first.receive_json()
        code = created["code"]
        with client.websocket_connect("/ws") as second:
            second.send_json({"type": "join", "name": "Боря", "code": code})
            second.receive_json()
            first.receive_json()
            first.send_json({"type": "leave"})
            err = first.receive_json()
            assert err["type"] == "error"
            assert err["error"] == "Нельзя выйти во время партии"
            assert tables[code].game.phase == "battle"
    reset_table()
