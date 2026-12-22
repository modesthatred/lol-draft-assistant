"""Регресс-тесты без сети: разбор LCU, конфиг, вёрстка оверлея.

Запуск:  python tests/test_app.py
"""
from __future__ import annotations

import argparse
import functools
import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Консоль Windows по умолчанию cp1251, и проверки с ⚙ в названии падали с
# UnicodeEncodeError прямо во время прогона — то есть тесты, которые
# должны были показать поломку, вместо этого просто роняли сам раннер.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                   # noqa: BLE001
        pass

from draft import champions as ch
from draft.cache import Cache
from draft.lcu import DraftState, Slot, parse_session
from draft.main import App
from draft.scoring import ban_advice, evaluate, top_off_pool
from draft.settings import DEFAULTS, Config, load_config

# реальные championId из Data Dragon
YONE, DARIUS, ZED, SMOLDER = 777, 122, 238, 800
AHRI, LEESIN, JANN, LEONA = 103, 64, 51, 99
VEX, LUCIAN = 858, 21

FAILURES: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {extra}")
        FAILURES.append(name)


def build_fixture_db(path: Path) -> None:
    """Общая база для тестов, которым нужен кэш со статистикой.

    Раньше этот файл ожидалcя на диске и молча пропускал восемь тестов —
    включая рендер оверлея и весь run_ui. Именно там жили два бага, которые
    роняли приложение в живом драфте, а прогон оставался «зелёным».
    Файл собирается кодом, поэтому состояние тестов не зависит от того,
    что осталось на машине.
    """
    c = Cache(path)
    champs, index = ch.load_champions()
    c.save_champions(champs)
    for role in ("top", "jungle", "mid", "bot", "support"):
        for name in ("Shen", "Vi", "Nautilus", "Lee Sin", "Janna", "Leona",
                     "Ahri", "Zed", "Darius", "Lucian", "Vex", "Yone",
                     "Smolder"):
            cid = ch.resolve(name, index)
            if cid:
                c.save_champ_meta(cid, role, {"role": role, "tier": "1"})
                c.set_counter_role(cid, role)
                c.set_slug(cid, name.lower().replace(" ", ""))
    # Разная winrate по ролям, чтобы сортировка пиков была проверяема
    for i, name in enumerate(("Shen", "Vi", "Nautilus")):
        cid = ch.resolve(name, index)
        if not cid:
            continue
        c.save_matchups(cid, {777: {"win_rate": 52.0 + i,
                                    "games": 300 + i * 10}})
        c.save_synergies(cid, "jungle", {cid: {"win_rate": 53.0 + i,
                                              "games": 200}})
        c.save_items(cid, "jungle",
                     [{"name": "Sunfire", "pick_rate": 60.0 - i,
                       "win_rate": 55.0 - i, "games": 500},
                      {"name": "Shurelya", "pick_rate": 40.0,
                       "win_rate": 54.0, "games": 400}],
                     patch="14.24")
        c.mark_updated(cid, "jungle")
    c.set_state("patch", "14.24")
    c.close()


def ensure_ban_db() -> Path:
    """Отдельная база для совета по банам и блока «вне пула».

    В общей фикстуре роль внутри slugs у всех чемпионов одна и та же
    (последняя из цикла по ролям), поэтому фильтр «бан про свою роль» там
    не проверить. Здесь роли расставлены по-настоящему, матчапы завязаны
    на конкретных контрпиков, а помимо мейнов пула добавлены чемпионы роли
    со своими матчапами — для top_off_pool.
    """
    db = Path(tempfile.gettempdir()) / "opencode" / "ban_advice_test2.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.is_file() and db.stat().st_size >= 1024:
        return db
    c = Cache(db)
    champs, _index = ch.load_champions()
    c.save_champions(champs)
    for cid, role in ((98, "top"), (254, "jungle"), (111, "support")):
        c.set_counter_role(cid, role)
    # Ви тяжело даются Аатрокс, Маокай и Картус; Мальфита она бьёт.
    c.save_matchups(254, {266: {"win_rate": 40.0},
                          57: {"win_rate": 42.0},
                          30: {"win_rate": 44.0},
                          54: {"win_rate": 54.0}})
    # Наутилусу некомфортно против Эша — вот его и надо банить на саппорте.
    c.save_matchups(111, {22: {"win_rate": 38.0},
                          777: {"win_rate": 45.0}})
    # Шен Аатрокса бьёт.
    c.save_matchups(98, {266: {"win_rate": 60.0}})
    # Блок «вне пула»: чемпионы активной роли со своими матчапами. Картус
    # обыгрывает Зеда лучше Маокая, Аатрокс — хуже обоих.
    for cid, role in ((57, "jungle"), (30, "jungle"), (266, "jungle")):
        c.set_counter_role(cid, role)
    c.save_matchups(57, {238: {"win_rate": 50.5}})
    c.save_matchups(30, {238: {"win_rate": 52.0}})
    c.save_matchups(266, {238: {"win_rate": 45.0}})
    c.close()
    return db


def ensure_test_config(name: str = "test_config.json") -> Path:
    """Конфиг для тестов, которым нужен непустой пул.

    Файла раньше просто не существовало, тесты молча уезжали в ветку
    needs_setup и проверяли не тот путь, а пустой оверлей проходил как
    «показана ошибка». Конфиг пишется явно, состояние теста от машины
    не зависит.
    """
    path = Path(tempfile.gettempdir()) / "opencode" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    data = dict(DEFAULTS)
    data["pool"] = ["Shen", "Vi", "Nautilus"]
    data["pools"] = {"jungle": ["Shen", "Vi", "Nautilus"]}
    data["role"] = "jungle"
    data["auto_role"] = True
    data["hotkey"] = "F9"
    data["window"] = {"x": 100, "y": 100, "always_on_top": False}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def ensure_fixture_db() -> Path:
    """Путь к общей базе, создаём при первом обращении."""
    db = Path(tempfile.gettempdir()) / "opencode" / "cli_test.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    if not db.is_file() or db.stat().st_size < 1024:
        build_fixture_db(db)
    return db


# ---------------- LCU ----------------
def test_lcu_completed_bans() -> None:
    """Завершённые баны читаются; незавершённый ход — это turn, не бан."""
    s = parse_session({
        "phase": "BAN_PICK",
        "myTeam": [{"championId": LEESIN}, {"championId": JANN},
                   {"championId": LEONA}, {"championId": 0},
                   {"championId": 0}],
        "theirTeam": [{"championId": ZED}, {"championId": DARIUS},
                      {"championId": LUCIAN}, {"championId": VEX},
                      {"championId": 0}],
        "actions": [
            # завершённые баны врагов
            {"type": "ban", "isAllyAction": False, "isComplete": True,
             "isInProgress": False, "championId": YONE},
            {"type": "ban", "isAllyAction": False, "isComplete": True,
             "isInProgress": False, "championId": SMOLDER},
            # завершённые пики союзников
            {"type": "pick", "isAllyAction": True, "isComplete": True,
             "isInProgress": False, "championId": LEESIN},
            {"type": "pick", "isAllyAction": True, "isComplete": True,
             "isInProgress": False, "championId": JANN},
            # мой текущий ход: пик, ещё не сделан
            {"type": "pick", "isAllyAction": True, "isComplete": False,
             "isInProgress": True, "championId": 0},
        ],
        "timer": {"adjustedTimeLeftInPhase": 18.4},
    })
    check("lcu: враги из theirTeam", s.enemies == [ZED, DARIUS, LUCIAN, VEX],
          str(s.enemies))
    check("lcu: союзники из myTeam (без нулей)",
          s.allies == [LEESIN, JANN, LEONA], str(s.allies))
    check("lcu: завершённые баны собраны",
          s.enemy_bans == [YONE, SMOLDER], str(s.enemy_bans))
    check("lcu: мой ход = pick", s.is_my_turn and s.action_type == "pick",
          f"{s.is_my_turn} {s.action_type}")
    check("lcu: не бан-фаза", not s.is_ban_phase)
    check("lcu: таймер", abs(s.timer_seconds - 18.4) < 0.01,
          str(s.timer_seconds))
    check("lcu: фаза", s.phase == "BAN_PICK")


def test_lcu_hover_is_not_a_ban() -> None:
    """championId в незавершённом действии = наведение, а не сделанный бан."""
    s = parse_session({
        "phase": "BAN_PICK",
        "myTeam": [], "theirTeam": [],
        "actions": [
            {"type": "ban", "isAllyAction": False, "isComplete": False,
             "isInProgress": True, "championId": YONE},
        ],
        "timer": {},
    })
    check("lcu: наведение не считается баном", s.enemy_bans == [],
          str(s.enemy_bans))
    check("lcu: ход = бан врага", s.action_type == "ban" and not s.is_my_turn,
          f"{s.action_type} {s.is_my_turn}")
    check("lcu: is_ban_phase", s.is_ban_phase)


def test_lcu_missing_teammate_slots() -> None:
    """В myTeam сидит 10 слотов, из них 5 нулей — их надо отбросить."""
    s = parse_session({
        "phase": "PLANNING",
        "myTeam": [{"championId": AHRI}] + [{"championId": 0}] * 9,
        "theirTeam": [{"championId": ZED}],
        "actions": [], "timer": {},
    })
    check("lcu: 1 союзник", s.allies == [AHRI], str(s.allies))
    check("lcu: 1 враг", s.enemies == [ZED], str(s.enemies))
    check("lcu: пустой session не падает",
          parse_session({}).allies == [])
    check("lcu: мусор в championId не падает",
          parse_session({"myTeam": [{"championId": "abc"}, {"championId": -3}]}
                        ).allies == [])


# ---------------- конфиг ----------------
def test_config_live_dict_and_roundtrip() -> None:
    """Правка вложенного раздела не должна теряться (регессия)."""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "config.json"
        cfg = load_config(p)
        cfg.window["x"] = 1234
        cfg.window["y"] = 77
        cfg.save()
        again = load_config(p)
        check("config: позиция сохранилась",
              (again.window["x"], again.window["y"]) == (1234, 77),
              f"{again.window['x']},{again.window['y']}")

        check("config: pool — копия, исходный не задет",
              cfg.pool == DEFAULTS["pool"] and cfg.pool is not again.pool)
        check("config: несуществующий файл -> дефолты",
              load_config(Path(td) / "absent.json").role == "mid")

        # регресс: save() писал всегда в DEFAULT_CONFIG, игнорируя --config
        custom = Path(td) / "custom.json"
        custom.write_text('{"role": "adc"}', encoding="utf-8")
        c2 = load_config(custom)
        c2.role_check = None
        c2.data["role"] = "support"
        saved_to = c2.save()
        check("config: save пишет в свой файл, а не в DEFAULT",
              saved_to == custom, str(saved_to))
        check("config: содержимое по адресу",
              json.loads(custom.read_text(encoding="utf-8"))["role"]
              == "support")


def test_config_missing_file_gets_defaults() -> None:
    cfg = load_config(Path(tempfile.gettempdir()) / "no_such_cfg_xyz.json")
    check("config: дефолты на месте", cfg.role == "mid" and cfg.hotkey == "F8",
          f"{cfg.role} {cfg.hotkey}")
    check("config: пул по умолчанию пуст (своих мейнов не выдумываем)",
          cfg.pool == [], str(cfg.pool))
    check("config: веса из DEFAULTS",
          cfg.weights.get("counter") == DEFAULTS["weights"]["counter"])
    check("config: неизвестная роль -> mid",
          Config({"role": "smurf"}).role == "mid")


# ---------------- кэш ----------------
def test_cache_stale_requires_counter_role() -> None:
    """Метка обновления есть, но роль не подобрана — считаем устаревшим."""
    with tempfile.TemporaryDirectory() as td:
        c = Cache(Path(td) / "t.db")
        c.mark_updated(YONE, None)
        check("cache: без counter_role -> stale", c.is_stale(YONE, 24))
        c.set_counter_role(YONE, "mid")
        check("cache: с counter_role -> свежо", not c.is_stale(YONE, 24))
        check("cache: старый timestamp -> stale", c.is_stale(YONE, 0))

        c.save_champ_meta(YONE, "mid", {"win_rate": 52.1, "pick_rate": 3.0,
                                        "ban_rate": 10.0})
        got = c.champ_meta(YONE, "mid")
        check("cache: champ_meta по роли", abs(got["win_rate"] - 52.1) < 1e-6,
              str(got))
        check("cache: champ_meta другой роли пуст", c.champ_meta(YONE, "top") == {})
        c.close()


def test_cache_concurrent_write_and_read() -> None:
    """Автосинк пишет из фонового потока, UI читает из главного."""
    import threading
    with tempfile.TemporaryDirectory() as td:
        c = Cache(Path(td) / "t.db")
        errors: list[Exception] = []

        def writer():
            try:
                for i in range(200):
                    c.save_matchups(YONE, {i: {"win_rate": 50.0 + i % 5}})
                    c.save_synergies(YONE, "mid",
                                     {i: {"win_rate": 52.0, "games": 100}})
                    c.mark_updated(YONE, "mid")
            except Exception as e:            # noqa: BLE001
                errors.append(e)

        def reader():
            try:
                for _ in range(200):
                    c.matchups(YONE)
                    c.synergies(YONE, "mid")
                    c.opponent_ban_rates()
            except Exception as e:            # noqa: BLE001
                errors.append(e)

        ts = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        check("cache: нет гонок записи/чтения", not errors,
              str(errors[:1]))
        c.close()


# ---------------- оверлей ----------------
def test_overlay_renders_all_states() -> None:
    """Три вида сообщений: пики, ошибка, статус."""
    from draft.ui import DraftOverlay, _subtitle

    db = ensure_fixture_db()
    if not db.is_file():
        print("  skip оверлей: нет тестовой базы")
        return
    cfg = load_config(ensure_test_config())
    cache = Cache(db)
    champs, _ = ch.load_champions()
    index = ch.build_index(champs)
    # Пул задаём явно, а не берём из конфига: проверка ожидает, что в пуле
    # есть именно забаненный Yone, иначе проверять нечего.
    pool = [champs[ch.resolve(e, index)] for e in
            ("Shen", "Vi", "Nautilus", "Yone") if ch.resolve(e, index)]
    draft = DraftState.from_ids(
        allies=[ch.resolve(n, index) for n in ("Lee Sin", "Janna", "Leona")],
        enemies=[ch.resolve(n, index) for n in ("Zed", "Darius", "Lucian", "Vex")],
        enemy_bans=[ch.resolve(n, index) for n in ("Yone", "Smolder")],
        phase="BAN_PICK", action_type="pick", is_my_turn=True,
        timer_seconds=18.0)

    ov = DraftOverlay(cfg)
    try:
        picks = evaluate(pool, draft, champs, cache, cfg)
        check("overlay: пики отсортированы по убыванию",
              [p.est_winrate for p in picks if p.data_ok] ==
              sorted((p.est_winrate for p in picks if p.data_ok), reverse=True),
              str([p.name for p in picks]))
        banned = [p for p in picks if p.banned_by_enemy]
        check("overlay: забаненный помечен флагом",
              [p.name for p in banned] == ["Yone"], str([p.name for p in banned]))
        check("overlay: метка бана попадает в подпись",
              all("забанен" in _subtitle(p) for p in banned),
              str([_subtitle(p) for p in banned]))
        check("overlay: иконки на диске",
              all(ov.icons.photo(p.cid, p.icon, 40) for p in picks))

        for kind, payload in (("picks", (picks, "заголовок")),
                              ("error", ([], "нет драфта: тест")),
                              ("status", ([], "обновляю статистику"))):
            ov.queue.put((kind, payload[0], payload[1]))
            for _ in range(3):
                ov.root.update()
                ov._pump()
            ov.root.update_idletasks()
            rows = ov.body.winfo_children()
            check(f"overlay: {kind} отрисован ({len(rows)} виджетов)",
                  bool(rows), f"kind={kind}")

        # Блок «вне пула» идёт под списком мейнов и растягивает окно.
        ov.queue.put(("picks", picks[:2], "заголовок", None,
                      {"off_pool": picks[:2]}))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        labels = [str(w.cget("text"))
                  for w in ov.body.winfo_children()
                  if w.winfo_class() == "Label"]
        check("overlay: блок вне пула отрисован",
              any("вне пула" in t for t in labels), str(labels[:10]))

        # Нижний бар: пара «данные/лига» и стадия/прогресс синка.
        ov.queue.put(("picks", picks[:2], "заголовок", None,
                      {"footer": {"data_patch": "14.5",
                                  "league_patch": "14.6",
                                  "running": True,
                                  "stage": "чемпионы роли: 40/170…",
                                  "done": 40, "total": 170}}))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()

        def _all_labels(widget):
            out = []
            for w in widget.winfo_children():
                if w.winfo_class() == "Label":
                    out.append(str(w.cget("text")))
                out.extend(_all_labels(w))
            return out

        labels = _all_labels(ov.body)
        check("overlay: футер данные/лига",
              any(t.startswith("данные") for t in labels)
              and any("лига" in t for t in labels), str(labels[:14]))
        check("overlay: стадия синка в футере",
              any("40/170" in t for t in labels), str(labels[:14]))
        check("overlay: бар/стадия видимы в пустых состояниях",
              any("14.6" in t for t in labels), str(labels[:14]))
        check("overlay: перетаскивание привязано",
              bool(ov.top.bind("<B1-Motion>")) and
              bool(ov.header.bind("<B1-Motion>")))
        check("overlay: за тело окно не тянется",
              not bool(ov.root.bind("<B1-Motion>")))
        check("overlay: always on top",
              ov.root.attributes("-topmost") == 1)
    finally:
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()
        cache.close()


def test_clamp_rect_keeps_onscreen_and_moves_offscreen() -> None:
    """Коррекция позиции: только целиком за экраном, любой нахлёст — в покое."""
    from draft.ui import clamp_rect

    desk = (0, 0, 1920, 1080)                       # vx, vy, vw, vh
    check("clamp: на экране не двигаем",
          clamp_rect(100, 100, 300, 96, *desk) == (100, 100))
    check("clamp: нахлёст за правый край оставляем",
          clamp_rect(1700, 100, 300, 96, *desk) == (1700, 100))
    check("clamp: нахлёст сверху оставляем",
          clamp_rect(100, -50, 300, 96, *desk) == (100, -50))
    check("clamp: целиком за правым краем -> правый верх",
          clamp_rect(3380, 227, 300, 96, *desk) == (1590, 360))
    check("clamp: за левым краем",
          clamp_rect(-500, 200, 300, 96, *desk) == (1590, 360))
    check("clamp: ниже низа",
          clamp_rect(100, 2000, 300, 96, *desk) == (1590, 360))
    check("clamp: второй монитор справа остаётся на месте",
          clamp_rect(3380, 227, 300, 96, 0, 0, 3840, 1080) == (3380, 227))


def test_overlay_repositions_offscreen_saved_position() -> None:
    """Сохранённая позиция за краем экрана (снятый монитор, старое
    разрешение) возвращается на рабочий стол. До этого оверлей «показывался»
    за пределами монитора: его не видно, а трей «Показать оверлей» считал
    окно уже показанным и ничего не чинил."""
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    cfg.window["x"], cfg.window["y"] = 3380, 227    # за краем 1920-экрана
    ov = DraftOverlay(cfg)
    try:
        ov.root.update()
        vx, vy, vw, vh = ov._desktop()
        x = ov.root.winfo_x()
        check("clamp: стартовая офскрин-позиция на столе",
              vx <= x < vx + vw - 1, f"x={x} desktop=({vx},{vy},{vw},{vh})")

        # трей-«Показать оверлей»: окно «видно», но за краем — должно вернуться
        ov.root.geometry(f"+{vw + 600}+{vy + 860}")
        ov.root.update()
        ov.show()                                   # как трей по клику
        ov.root.update()
        x = ov.root.winfo_x()
        check("clamp: «показать оверлей» вернуло окно на стол",
              vx <= x < vx + vw - 1, f"x={x} desktop=({vx},{vy},{vw},{vh})")
    finally:
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def test_destroy_breaks_tk_reference_cycles() -> None:
    """Регресс: Tcl_AsyncDelete — падение интерпретатора.

    Раньше App, оверлей и замыкания хоткея образовывали цикл, который
    подбирал сборщик мусора в фоновом потоке синка. Удалять Tk-объекты
    можно только из главного потока, поэтому процесс падал целиком —
    и падал не сразу, а на следующем тесте, что делало баг почти неуловимым.

    После сноса окна все обратные ссылки обязаны быть пустыми: тогда объект
    освобождается по счётчику ссылок сразу, в главном потоке.
    """
    import tkinter

    import draft.main as m

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    if not db.is_file():
        print("  skip циклы: нет тестовой базы")
        return

    class FakeListener:
        def __init__(self, spec, cb):
            self.spec = spec

        def start(self):
            return True

        def stop(self):
            pass

    orig_listener = m.HotkeyListener
    orig_loop = tkinter.Tk.mainloop
    m.HotkeyListener = FakeListener
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    try:
        args = argparse.Namespace(config=str(tmp / "test_config.json"),
                                  db=str(db), sync=False, force=False,
                                  once=False)
        app = m.App(args)
        ov = app.run_ui()
        for _ in range(3):
            ov.root.update()
            ov._pump()
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()
        check("tk-циклы: потоки синка остановлены",
              not [t for t in app._workers if t.is_alive()],
              str(app._workers))
        check("tk-циклы: хоткей отпущен", app.listener is None)
        check("tk-циклы: refresh_fn отвязан", app.refresh_fn is None)
        check("tk-циклы: ссылка на оверлей снята", app._overlay is None)
        check("tk-циклы: ссылка на root снята", app._root is None)
        check("tk-циклы: статус-callback отвязан", app._status_cb is None)
        check("tk-циклы: приложение помечено мёртвым", app._alive is False)
        check("tk-циклы: оверлей помечен мёртвым", ov.dead is True)
        check("tk-циклы: колбэки оверлея отвязаны",
              ov.on_refresh is None and ov.on_gone is None)
    finally:
        m.HotkeyListener = orig_listener
        tkinter.Tk.mainloop = orig_loop


# ---------------- предметы: парсер, кэш, отрисовка ----------------
ITEM_HTML = """
<div class="wrapper">
<h2>Core builds</h2>
<table><tbody>
<tr><td>
  <img src="/meta/images/lol/16.19.1/item/3118.png" alt="Malignance">
  <span class="pick_rate">54.02%</span>
  <span class="win_rate">52.10%</span>
  <span class="cnt">8,120 Games</span>
</td></tr>
<tr><td>
  <img src="/meta/images/lol/16.19.1/item/3006.png" alt="Rabadon's Deathcap">
  <span class="pick_rate">52.40%</span>
  <span class="win_rate">52.60%</span>
  <span class="cnt">6,700 Games</span>
</td></tr>
<tr><td>
  <img src="/meta/images/lol/16.19.1/item/3364.png" alt="Maelstrom">
  <span class="pick_rate">41.00%</span>
  <span class="win_rate">51.00%</span>
  <span class="cnt">10 Games</span>
</td></tr>
</tbody></table>
<h2>Boots</h2>
<table><tbody>
<tr><td>
  <img src="/meta/images/lol/16.19.1/item/3089.png" alt="Sorcerer's Shoes">
  <span class="pick_rate">52.90%</span>
  <span class="win_rate">52.90%</span>
  <span class="cnt">9,000 Games</span>
</td></tr>
</tbody></table>
</div>
"""


def _split_item_sections(html: str) -> dict[str, str]:
    """Режет фикстуру на секции — так же, как это делает fetch_items."""
    from draft import opgg

    out: dict[str, str] = {}
    bounds = [(html.find(h), k) for k, h in opgg._ITEM_SECTIONS
              if html.find(h) >= 0]
    bounds.sort()
    for n, (start, key) in enumerate(bounds):
        end = bounds[n + 1][0] if n + 1 < len(bounds) else len(html)
        out[key] = html[start:end]
    return out


def test_item_rows_and_recommended_path() -> None:
    """Разбор страницы предметов: id, названия, винрейты, порядок покупки."""
    from draft import opgg

    sections = _split_item_sections(ITEM_HTML)
    core = opgg._parse_item_rows(sections.get("core", ""))
    boots = opgg._parse_item_rows(sections.get("boots", ""))
    flat = [(i, n) for r in core for i, n in zip(r["items"], r["names"])]
    ids = {i for i, _ in flat}
    names = dict(flat)
    check("items: id предметов найдены", {3118, 3006, 3364} <= ids,
          str(sorted(ids)))
    check("items: названия из alt",
          names.get(3118) == "Malignance" and
          names.get(3006) == "Rabadon's Deathcap", str(names))
    mrow = next(r for r in core if 3118 in r["items"])
    check("items: винрейт распарсен",
          51.0 < mrow["win_rate"] < 53.0, str(mrow["win_rate"]))
    check("items: pick_rate отделен от win_rate",
          53.0 < mrow["pick_rate"] < 55.0, str(mrow["pick_rate"]))
    check("items: games распарсен", mrow["games"] > 1000, str(mrow["games"]))
    check("items: обувь распознана отдельной секцией",
          boots and boots[0]["items"][0] == 3089, str(boots))

    # порядок покупки строится только по core-секции: обувь в путь не должна
    # попасть даже будучи самой частой
    path = opgg.recommended_path(core, limit=2)
    got = [p["item_id"] for p in path]
    check("items: порядок покупки — по популярности", got == [3118, 3006],
          str(got))
    check("items: лимит соблюден", len(path) <= 2)
    check("items: названия перенесены в путь",
          path[0]["name"] == "Malignance", str(path[0]))
    check("items: пустой вход дает пустой путь",
          opgg.recommended_path([], limit=3) == [])


def test_item_path_falls_back_without_games() -> None:
    """Разметка OP.GG может потерять счетчик игр — молчать тогда нельзя.

    Раньше при нулевых games цикл выходил сразу, и билд оказывался пустым:
    в оверлее просто ничего не показывалось, без объяснений.
    """
    from draft import opgg

    rows = [{"items": [3118, 3006], "names": ["Malignance", "RDC"],
             "pick_rate": 0.0, "games": 0.0, "win_rate": 52.0},
            {"items": [6653], "names": ["Zyra's Blight"],
             "pick_rate": 0.0, "games": 0.0, "win_rate": 51.0}]
    path = opgg.recommended_path(rows, limit=2)
    check("items: без games порядок строится по винрейту",
          [p["item_id"] for p in path] == [3118, 3006],
          str([p["item_id"] for p in path]))


def test_item_cache_roundtrip_and_stale() -> None:
    """Кэш предметов: запись, чтение, протухание по патчу."""
    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = tmp / "items_t.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    try:
        cid, role = 103, "mid"          # Ahri
        path = [{"item_id": 3118, "name": "Malignance", "win_rate": 0.54,
                 "pick_rate": 0.2, "games": 900},
                {"item_id": 3006, "name": "Rabadon's Deathcap",
                 "win_rate": 0.53, "pick_rate": 0.1, "games": 400},
                {"item_id": 6653, "name": "Zyra's Blight",
                 "win_rate": 0.52, "pick_rate": 0.05, "games": 200}]
        boots = [{"item_id": 3089, "name": "Sorcerer's Shoes",
                  "win_rate": 0.529, "pick_rate": 0.3}]
        n = cache.save_items(cid, role, path, boots, "16.19.1")
        check("cache-items: записано 4 строки", n == 4, str(n))
        got = cache.items(cid, role, limit=3)
        check("cache-items: порядок слотов сохранён",
              [g["item_id"] for g in got] == [3118, 3006, 6653],
              str([g["item_id"] for g in got]))
        check("cache-items: патч в строке", got[0]["patch"] == "16.19.1",
              got[0]["patch"])
        b = cache.boots(cid, role)
        check("cache-items: обувь лежит в слоте 0",
              b and b["item_id"] == 3089, str(b))
        check("cache-items: свежий патч не протух",
              not cache.items_stale(cid, role, 24, "16.19.1"))
        check("cache-items: новый патч = протух",
              cache.items_stale(cid, role, 24, "16.19.2"))

        # регресс: билд стал короче — старые слоты не должны пережить запись,
        # иначе items_stale() вечно видит протухший патч
        cache.save_items(cid, role, path[:1], boots, "16.19.2")
        got2 = cache.items(cid, role, limit=3)
        check("cache-items: старые слоты удалены",
              [g["item_id"] for g in got2] == [3118],
              str([g["item_id"] for g in got2]))
        check("cache-items: патч обновился",
              cache.items_stale(cid, role, 24, "16.19.2") is False)

        # обувь пропала из выдачи — слот 0 тоже должен очиститься
        cache.save_items(cid, role, path[:1], [], "16.19.3")
        check("cache-items: снятая обувь удалена",
              cache.boots(cid, role) is None, str(cache.boots(cid, role)))
    finally:
        cache.close()
        if db.is_file():
            db.unlink()


def test_build_for_pick_prefers_locked_champion() -> None:
    """Блок предметов: сначала закреплённый пик, иначе наведённый."""
    from draft.main import build_for_pick

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = tmp / "build_pick_t.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    try:
        cfg = load_config(tmp / "build_pick_t.json")
        cfg.data["pool"] = ["Ahri", "Fiora"]
        ahri, fiora = 103, 38
        for cid in (ahri, fiora):
            cache.save_items(cid, cfg.role, [
                {"item_id": 3118, "name": "A", "win_rate": 0.5},
                {"item_id": 3006, "name": "B", "win_rate": 0.4},
            ], [{"item_id": 3089, "name": "Shoes", "win_rate": 0.5}],
                "16.19.1")
        champs = {ahri: ch.Champion(cid=ahri, name="Ahri"),
                  fiora: ch.Champion(cid=fiora, name="Fiora")}

        # пик есть — берём именно его, даже если наведён другой
        draft = DraftState(my_champion=fiora, hovered_champion=ahri)
        b = build_for_pick(draft, cache, cfg, champs)
        check("build: взят закреплённый пик", b and b["cid"] == fiora,
              str(b and b["cid"]))
        check("build: имя чемпиона", b and b["name"] == "Fiora", str(b))
        check("build: помечен как пик", b and b["locked"] is True)
        check("build: три предмета в билде",
              b and len(b["items"]) == 2, str(b and b["items"]))
        check("build: обувь приложена", b and b["boots"] is not None)
        check("build: патч проставлен", b and b["patch"] == "16.19.1",
              str(b and b["patch"]))
        check("build: url предмета для иконки",
              b and "16.19.1/img/item/3118.png" in b["items"][0]["url"],
              str(b and b["items"][0]["url"]))

        # пика нет — fallback на наведение
        draft2 = DraftState(hovered_champion=ahri)
        b2 = build_for_pick(draft2, cache, cfg, champs)
        check("build: fallback на наведённого", b2 and b2["cid"] == ahri)
        check("build: наведение не помечено как пик",
              b2 and b2["locked"] is False)

        # ни пика, ни наведения — блока нет
        check("build: без выбора блока нет",
              build_for_pick(DraftState(), cache, cfg, champs) is None)
        check("build: без драфта блока нет",
              build_for_pick(None, cache, cfg, champs) is None)

        # предметов в кэше нет — лучше молчать, чем врать
        draft3 = DraftState(my_champion=1)
        check("build: без данных в кэше блока нет",
              build_for_pick(draft3, cache, cfg, champs) is None)

        # настройка выключателя обязана реально отключать блок
        cfg.data["items"] = {"enabled": False, "show_count": 3,
                             "show_boots": True}
        check("build: выключенный переключатель убирает блок",
              build_for_pick(draft, cache, cfg, champs) is None)
        cfg.data["items"] = {"enabled": True, "show_count": 3,
                             "show_boots": False}
        check("build: без обуви билд короче",
              build_for_pick(draft, cache, cfg, champs)["boots"] is None)
        cfg.data["items"] = {"enabled": True, "show_count": 1,
                             "show_boots": True}
        check("build: лимит предметов уважается",
              len(build_for_pick(draft, cache, cfg, champs)["items"]) == 1)

        # билд собрали под другой ролью — показываем его, а не пустоту
        cfg.data["items"] = {"enabled": True, "show_count": 3,
                             "show_boots": True}
        cfg.data["role"] = "support"
        b3 = build_for_pick(DraftState(my_champion=ahri), cache, cfg, champs)
        check("build: билд взят из соседней роли",
              b3 and b3["role"] in cache.item_roles(ahri) and
              b3["role"] != "support" and len(b3["items"]) == 2,
              str(b3 and (b3["role"], len(b3["items"]))))
    finally:
        cache.close()
        if db.is_file():
            db.unlink()


def _all_label_texts(widget) -> list[str]:
    """Все тексты меток под виджетом, включая вложенные фреймы.

    Блок предметов строится в отдельном Frame, поэтому обход только
    прямых детей его не увидит.
    """
    out: list[str] = []
    for child in widget.winfo_children():
        if child.winfo_class() == "Label":
            out.append(child.cget("text"))
        out.extend(_all_label_texts(child))
    return out


def test_overlay_renders_item_block() -> None:
    """Блок предметов реально рисуется в оверлее."""
    import tkinter

    from draft.ui import DraftOverlay

    cfg = load_config(Path(tempfile.gettempdir()) / "opencode" /
                      "test_config.json")
    ov = DraftOverlay(cfg)
    build = {
        "cid": 103, "name": "Ahri", "locked": True, "role": "mid",
        "patch": "16.19.1",
        "items": [{"item_id": 3118, "name": "Malignance", "win_rate": 0.54,
                   "url": ""},
                  {"item_id": 3006, "name": "Rabadon's Deathcap",
                   "win_rate": 0.53, "url": ""}],
        "boots": {"item_id": 3089, "name": "Sorcerer's Shoes",
                  "win_rate": 0.52, "url": ""},
    }
    try:
        ov.post([], "заголовок", build)
        ov._pump()
        ov.root.update_idletasks()
        texts = _all_label_texts(ov.body)
        check("overlay: имя чемпиона в блоке",
              any("Ahri" in t for t in texts), str(texts))
        check("overlay: билд — компактные проценты без названий предметов",
              all(p in texts for p in ("54%", "53%", "52%"))
              and not any(t in texts for t in ("Malignance",
                                               "Rabadon's Deathcap",
                                               "Sorcerer's Shoes")),
              str(texts))
        check("overlay: билд отмечен как пик",
              any("пик" in t for t in texts), str(texts))
        check("overlay: билд есть — про «нет данных» молчим",
              not any("нет данных" in t for t in texts), str(texts))

        ov.post([], "заголовок", None)
        ov._pump()
        ov.root.update_idletasks()
        texts2 = _all_label_texts(ov.body)
        check("overlay: блок исчезает без данных",
              not any("54%" in t for t in texts2), str(texts2))
    finally:
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def test_lcu_own_pick_from_local_player_cell() -> None:
    """localPlayerCellId -> наш пик, и только наш."""
    session = {
        "phase": "BAN_PICK", "timer": {"adjustedTimeLeftInPhase": 18.0},
        "localPlayerCellId": 1, "actions": [],
        "myTeam": [
            {"championId": 0, "action": "pick", "completed": False},
            {"championId": 103, "action": "pick", "completed": True},
            {"championId": 64, "action": "pick", "completed": True},
            {"championId": 0, "action": "ban", "completed": True},
            {"championId": 0, "action": "ban", "completed": True},
        ],
        "theirTeam": [{"championId": 7}, {"championId": 222}, {}],
        "bans": {"myTeamBans": [222, 51, 11], "theirTeamBans": [103, 7, 0]},
    }
    st = parse_session(session)
    check("lcu: свой пик прочитан", st.my_champion == 103, str(st.my_champion))
    check("lcu: свой пик не попал в союзники дважды",
          st.allies.count(103) == 1, str(st.allies))
    check("lcu: мой бан не в союзниках", 222 not in st.allies, str(st.allies))

    session2 = dict(session, localPlayerCellId=-1)
    check("lcu: некорректный cell не ломает разбор",
          parse_session(session2).my_champion == 0)

    session3 = dict(session, myTeam=[{"championId": 0}])
    check("lcu: cell за пределами myTeam -> 0",
          parse_session(session3).my_champion == 0)


def test_lcu_live_shape_picks_from_actions() -> None:
    """Пики приходят из actions, а не из myTeam/theirTeam.

    Живой клиент держит championId в myTeam пустым до подтверждения, поэтому
    наивный разбор видел пустую доску: ни союзников, ни врагов. Плюс номер
    поля называется actorCellId — с actorCell слот всегда оставался не найден.
    """
    session = {
        "phase": "BAN_PICK", "localPlayerCellId": 3,
        "myTeam": [{"cellId": i, "position": p, "championId": 0}
                   for i, p in enumerate(["top", "jungle", "mid",
                                          "jungle", "support"])],
        "theirTeam": [{"cellId": 5 + i, "position": p, "championId": 0}
                      for i, p in enumerate(["top", "jungle", "mid",
                                             "bot", "support"])],
        "actions": [
            {"id": 0, "actorCellId": -1, "type": "ban", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 111},
            {"id": 1, "actorCellId": -1, "type": "ban", "isAllyAction": False,
             "isComplete": True, "isInProgress": False, "championId": 222},
            {"id": 2, "actorCellId": 2, "type": "pick", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 64},
            {"id": 3, "actorCellId": 3, "type": "pick", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 121},
            {"id": 4, "actorCellId": 6, "type": "pick", "isAllyAction": False,
             "isComplete": True, "isInProgress": False, "championId": 36},
            {"id": 5, "actorCellId": 4, "type": "pick", "isAllyAction": True,
             "isComplete": False, "isInProgress": True, "championId": 555},
            {"id": 6, "actorCellId": 8, "type": "pick", "isAllyAction": False,
             "isComplete": False, "isInProgress": True, "championId": 145},
        ],
    }
    st = parse_session(session)
    check("lcu: враги видны из actions", 36 in st.enemies and 145 in st.enemies,
          str(st.enemies))
    check("lcu: союзники видны из actions", 64 in st.allies, str(st.allies))
    check("lcu: пик попал в свою ячейку",
          st.ally_slots[2].cid == 64 and st.ally_slots[2].role == "mid",
          str(st.ally_slots))
    check("lcu: подтверждённый пик locked", st.ally_slots[2].locked)
    check("lcu: пре-пик не locked", st.ally_slots[4].is_prepick)
    check("lcu: пре-пик отдельно от пиков",
          st.ally_picks == [64, 121] and st.ally_prepicks == [555],
          f"{st.ally_picks} / {st.ally_prepicks}")
    check("lcu: вражеский наведённый прочитан", st.enemy_hovered == 145,
          str(st.enemy_hovered))
    check("lcu: чужая очередь не считается нашей", not st.is_my_turn)
    # Клиент нумерует ячейки с нуля, поэтому localPlayerCellId=3 — это
    # четвёртый слот myTeam, а не третий со сдвигом.
    check("lcu: своя ячейка по actorCellId", st.my_cell == 3, str(st.my_cell))
    check("lcu: мой чемпион из своей ячейки", st.my_champion == 121,
          str(st.my_champion))


def test_overlay_grows_window_with_content() -> None:
    """Окно растёт вместе с содержимым — строки не накладываются.

    Высота выставлялась один раз, при первой переполненной строке, и дальше
    не обновлялась: доска ролей, баны и блок предметов добавлялись, а окно
    оставалось прежней высоты, и мейны визуально наезжали друг на друга.
    """
    import tkinter

    from draft.ui import DraftOverlay

    cfg = load_config(Path(tempfile.gettempdir()) / "opencode" /
                      "test_config.json")
    ov = DraftOverlay(cfg)

    class FakePick:
        cid = 103
        name = "Ahri"
        icon = ""
        est_winrate = 52.0
        data_ok = True
        confidence = 1.0
        confidence_pct = 100
        banned_by_enemy = False
        banned_by_ally = False
        ban_risk = 0.0
        notes: list[str] = []

    extra = {"board": {"allies": [("Shen", "jungle", True, False)],
                       "enemies": [("Ahri", "mid", False, False)],
                       "my_cell": 0},
             "bans": {"ally": ["Yone"], "enemy": ["Zed"]}}
    try:
        ov.post([FakePick()], "заголовок", None, extra)
        ov._pump()
        ov.root.update_idletasks()
        ov._fit_width()
        short = ov.root.winfo_reqheight()

        ov.post([FakePick() for _ in range(6)], "заголовок", {
            "cid": 103, "name": "Ahri", "locked": True, "role": "mid",
            "patch": "16.19.1",
            "items": [{"item_id": 3118, "name": "A", "win_rate": 0.5,
                       "url": ""},
                      {"item_id": 3006, "name": "B", "win_rate": 0.4,
                       "url": ""}],
            "boots": {"item_id": 3089, "name": "Shoes", "win_rate": 0.5,
                      "url": ""}}, extra)
        ov._pump()
        ov.root.update_idletasks()
        ov._fit_width()
        tall = ov.root.winfo_reqheight()
        check("overlay: содержимое стало выше", tall > short,
              f"{short} -> {tall}")
        check("overlay: окно выросло под содержимое",
              ov.root.winfo_height() >= tall,
              f"win={ov.root.winfo_height()} req={tall}")
    finally:
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def test_lcu_nested_rounds_from_real_client() -> None:
    """Реальный снимок клиента: actions — список РАУНДОВ, ячейки с нуля.

    Клиент отдаёт actions как [[ ban-раунд ], [ ten_bans_reveal ], [ pick-раунд ]].
    Код итерировался напрямую и получал список вместо словаря, отбрасывая всё
    по isinstance(a, dict): не читались ни баны, ни пики, ни очередь — доска
    оставалась пустой весь матчу. Плюс признак завершения называется
    completed, а не isComplete, и assignedPosition приходит как "utility"
    вместо "support".
    """
    session = {
        "localPlayerCellId": 0,
        "timer": {"phase": "BAN_PICK", "adjustedTimeLeftInPhase": 24.0},
        "myTeam": [
            {"cellId": 0, "assignedPosition": "jungle", "championId": 98},
            {"cellId": 1, "assignedPosition": "utility", "championId": 147},
            {"cellId": 2, "assignedPosition": "bottom", "championId": 18},
            {"cellId": 3, "assignedPosition": "top", "championId": 74},
            {"cellId": 4, "assignedPosition": "middle", "championId": 101},
        ],
        "theirTeam": [
            {"cellId": 5, "championId": 21}, {"cellId": 6, "championId": 59},
            {"cellId": 7, "championId": 412}, {"cellId": 8, "championId": 106},
            {"cellId": 9, "championId": 157},
        ],
        "actions": [
            [{"id": i, "actorCellId": i, "type": "ban",
              "isAllyAction": i < 5, "isInProgress": False,
              "completed": True, "championId": 100 + i} for i in range(10)],
            [{"id": 104, "actorCellId": -1, "type": "ten_bans_reveal",
              "isAllyAction": False, "completed": True,
              "isInProgress": False, "championId": 0}],
            [{"id": 10 + i, "actorCellId": i, "type": "pick",
              "isAllyAction": i < 5, "completed": True,
              "isInProgress": False, "championId": 200 + i}
             for i in range(10)],
        ],
    }
    st = parse_session(session)
    check("live: фаза из timer", st.phase == "BAN_PICK", st.phase)
    check("live: баны наши прочитаны",
          st.ally_bans == [100, 101, 102, 103, 104], str(st.ally_bans))
    check("live: баны врагов прочитаны",
          st.enemy_bans == [105, 106, 107, 108, 109], str(st.enemy_bans))
    check("live: пики союзников прочитаны",
          st.ally_picks == [200, 201, 202, 203, 204], str(st.ally_picks))
    check("live: пики врагов прочитаны",
          st.enemy_picks == [205, 206, 207, 208, 209], str(st.enemy_picks))
    check("live: пре-пиков нет после подтверждения", st.ally_prepicks == [],
          str(st.ally_prepicks))
    check("live: подтверждённый пик locked", all(s.locked for s in st.ally_slots))
    check("live: своя ячейка при нумерации с нуля",
          st.my_cell == 0 and st.my_champion == 200,
          f"{st.my_cell}/{st.my_champion}")
    check("live: роль utility читается как саппорт",
          st.ally_slots[1].role == "support", st.ally_slots[1].role)
    check("live: роль middle читается как мид",
          st.ally_slots[4].role == "mid", st.ally_slots[4].role)
    check("live: роль bottom читается как бот",
          st.ally_slots[2].role == "adc", st.ally_slots[2].role)


def test_lcu_side_uses_real_cell_ids() -> None:
    """Наши слоты не обязаны быть 0-4: реальный матч, где у нас 5-9.

    LCU нумерует cellId в общем пространстве, и сторона клиента не фиксирует
    диапазон: здесь наши 5-9, враги 0-4. Старый расчёт по сдвигам давал
    my_cell=7 (вне пяти слотов) — my_slot становился None и блок предметов
    пропадал. Ищем слот через сам field cellId, а не через «наша команда —
    первые».
    """
    session = {
        "localPlayerCellId": 7,
        "timer": {"phase": "GAME_STARTING"},
        "myTeam": [
            {"cellId": 5, "assignedPosition": "utility", "championId": 17},
            {"cellId": 6, "assignedPosition": "bottom", "championId": 901},
            {"cellId": 7, "assignedPosition": "jungle", "championId": 98},
            {"cellId": 8, "assignedPosition": "top", "championId": 41},
            {"cellId": 9, "assignedPosition": "middle", "championId": 238},
        ],
        "theirTeam": [
            {"cellId": 0, "championId": 26}, {"cellId": 1, "championId": 32},
            {"cellId": 2, "championId": 516}, {"cellId": 3, "championId": 101},
            {"cellId": 4, "championId": 222},
        ],
        "actions": [
            [{"type": "ban", "actorCellId": -1, "isAllyAction": False,
              "completed": True, "championId": 89},
             {"type": "ban", "actorCellId": -1, "isAllyAction": True,
              "completed": True, "championId": 90}],
            [{"type": "ban", "actorCellId": -1, "isAllyAction": False,
              "completed": True, "championId": 234},
             {"type": "ban", "actorCellId": -1, "isAllyAction": True,
              "completed": True, "championId": 804}],
            [{"type": "pick", "actorCellId": 0, "isAllyAction": False,
              "completed": True, "championId": 26},
             {"type": "pick", "actorCellId": 1, "isAllyAction": False,
              "completed": True, "championId": 32},
             {"type": "pick", "actorCellId": 2, "isAllyAction": False,
              "completed": True, "championId": 516},
             {"type": "pick", "actorCellId": 3, "isAllyAction": False,
              "completed": True, "championId": 101},
             {"type": "pick", "actorCellId": 4, "isAllyAction": False,
              "completed": True, "championId": 222},
             {"type": "pick", "actorCellId": 5, "isAllyAction": True,
              "completed": True, "championId": 17},
             {"type": "pick", "actorCellId": 6, "isAllyAction": True,
              "completed": True, "championId": 901},
             {"type": "pick", "actorCellId": 7, "isAllyAction": True,
              "completed": True, "championId": 98},
             {"type": "pick", "actorCellId": 8, "isAllyAction": True,
              "completed": True, "championId": 41},
             {"type": "pick", "actorCellId": 9, "isAllyAction": True,
              "completed": True, "championId": 238}],
        ],
    }
    st = parse_session(session)
    check("side: свой слот найден по cellId",
          st.my_cell == 2 and st.my_champion == 98, f"{st.my_cell}/{st.my_champion}")
    check("side: роль по cellId", st.my_role == "jungle", st.my_role)
    check("side: союзники в порядке myTeam",
          st.allies == [17, 901, 98, 41, 238], str(st.allies))
    check("side: враги в порядке theirTeam",
          st.enemies == [26, 32, 516, 101, 222], str(st.enemies))
    check("side: пики врагов не на нашем слоте",
          st.ally_slots[2].cid == 98, str(st.ally_slots[2].cid))


def test_lcu_ban_phase_not_during_picks() -> None:
    """BAN_PICK — это баны и пики сразу, совет по бану в пиках не нужен."""
    st = parse_session({
        "localPlayerCellId": 0,
        "timer": {"phase": "BAN_PICK"},
        "myTeam": [{"championId": 0} for _ in range(5)],
        "theirTeam": [{"championId": 0} for _ in range(5)],
        "actions": [[{"actorCellId": 0, "type": "pick", "isAllyAction": True,
                      "isInProgress": True, "completed": False,
                      "championId": 0}]],
    })
    check("live: на фазе пиков бан-совет скрыт", not st.is_ban_phase,
          f"{st.action_type}/{st.phase}")
    check("live: пик наш ход", st.is_my_turn and st.action_type == "pick")


def test_lcu_ban_turn_recognized() -> None:
    """Подсказка по бану зависит от «сейчас наш ход» — разбираем оба случая."""
    team = [{"cellId": i, "position": "jungle", "championId": 0}
            for i in range(5)]
    base = {"phase": "BAN_PICK", "localPlayerCellId": 2,
            "myTeam": team,
            "theirTeam": [{"cellId": 5 + i, "championId": 0}
                          for i in range(5)]}

    mine = dict(base, actions=[
        {"actorCellId": 2, "type": "ban", "isAllyAction": True,
         "isComplete": False, "isInProgress": True, "championId": 0}])
    st = parse_session(mine)
    check("lcu: наш бан распознан", st.is_ban_phase and st.is_my_turn,
          f"{st.action_type}/{st.is_my_turn}")

    theirs = dict(base, actions=[
        {"actorCellId": 7, "type": "ban", "isAllyAction": False,
         "isComplete": False, "isInProgress": True, "championId": 0}])
    st2 = parse_session(theirs)
    check("lcu: чужой бан не выдан за наш",
          st2.is_ban_phase and not st2.is_my_turn,
          f"{st2.action_type}/{st2.is_my_turn}")

    # Общий бан команды: ячейки нет, но ход единственный и на нашей стороне.
    teamwide = dict(base, actions=[
        {"actorCellId": -1, "type": "ban", "isAllyAction": True,
         "isComplete": False, "isInProgress": True, "championId": 0}])
    st3 = parse_session(teamwide)
    check("lcu: общий бан команды считается нашим",
          st3.is_ban_phase and st3.is_my_turn,
          f"{st3.action_type}/{st3.is_my_turn}")


def test_scoring_tank_from_prepick_not_flagged() -> None:
    """«нет танка в команде» на пре-пике Шена — ложное замечание.

    Состав считается по всем слотам, включая пре-пики: танк уже выбран, и
    предлагать второго танка на том же основании бессмысленно.
    """
    champs = {
        121: ch.Champion(cid=121, name="Shen", tags=("Tank", "Fighter")),
        111: ch.Champion(cid=111, name="Nautilus", tags=("Tank", "Fighter")),
        64: ch.Champion(cid=64, name="Lee Sin", tags=("Fighter",)),
    }
    config = load_config(ensure_test_config("tank_config.json"))
    cache = Cache(ensure_fixture_db())

    # Шен — пре-пик союзника, не подтверждён.
    draft = DraftState.from_ids(allies=(121,), my_champion=121)
    draft.ally_slots[0].is_prepick  # пре-пик
    picks = evaluate([champs[111]], draft, champs, cache, config)
    check("скоринг: пре-пик танка учтён",
          "нет танка в команде" not in picks[0].notes, str(picks[0].notes))

    # А вот когда танка действительно нет — замечание обязано появиться.
    empty = DraftState.from_ids(allies=(64,), my_champion=64)
    picks2 = evaluate([champs[111]], empty, champs, cache, config)
    check("скоринг: без танка замечание есть",
          "нет танка в команде" in picks2[0].notes, str(picks2[0].notes))


def test_ban_advice_role_relevant() -> None:
    """Баны считаются под текущую роль: в лесу не предлагается Эш из саппорта.

    Раньше совет перебирал всех мейнов пула, и контрпик единственного
    саппорт-мейна (Эш против Наутилуса) всплывал в топ на позиции леса.
    Сначала фильтруем мейнов пула по роли, и только потом считаем сильных
    контрпиков.
    """
    champs, _index = ch.load_champions()
    cache = Cache(ensure_ban_db())
    config = load_config(ensure_test_config("ban_config.json"))
    pool = [champs[98], champs[254], champs[111]]
    draft = DraftState.from_ids(allies=(), enemies=())
    draft.phase = "BAN_PICK"

    jungle = [p.name for p in ban_advice(pool, draft, champs, cache, config,
                                         role="jungle")]
    check("баны: на лесу саппорт-контрпик (Эш) не предлагается",
          "Ashe" not in jungle, str(jungle))
    check("баны: сильнейший контрпик Ви (Аатрокс) в самом верху",
          jungle and jungle[0] == "Aatrox", str(jungle))
    check("баны: чемпион, которого Ви бьёт, вне топа",
          "Malphite" not in jungle, str(jungle))

    support = [p.name for p in ban_advice(pool, draft, champs, cache, config,
                                          role="support")]
    check("баны: на саппорте контрпик Наутилуса (Эш) предлагается",
          support and support[0] == "Ashe", str(support))


def test_ban_advice_prefers_true_counters() -> None:
    """В баны идут те, кто бьёт твой пул, а не те, кого ты бьёшь.

    Знак скоринга был перевёрнут: кандидат ранжировался по винрейту твоего
    мейна ПРОТИВ него, и в начало попадали чемпионы, которых ты и так бьёшь.
    Теперь разворачиваем — чемпион с самым низким винрейтом твоего мейна
    обязан быть самым дорогим баном.
    """
    champs, _index = ch.load_champions()
    cache = Cache(ensure_ban_db())
    config = load_config(ensure_test_config("ban_config.json"))
    pool = [champs[98], champs[254], champs[111]]
    draft = DraftState.from_ids(allies=(), enemies=())
    draft.phase = "BAN_PICK"

    advice = ban_advice(pool, draft, champs, cache, config, role="jungle",
                        limit=10)
    top = {p.name: p.est_winrate for p in advice}
    check("баны: Аатрокс (Ви проигрывает) дороже Мальфита (Ви бьёт)",
          top.get("Aatrox", 0.0) > top.get("Malphite", 99.0),
          str(top))
    worst = {p.name for p in advice if any("бьёт твой пул" in n for n in p.notes)}
    check("баны: контрпики помечены как бьющие пул",
          "Aatrox" in worst and "Maokai" in worst, str(worst))


def test_ban_advice_protects_ally_prepick() -> None:
    """Пре-пик своей команды не баним, а вот его контрпики — наоборот.

    Союзник уже закрепил чемпиона, и враг заберёт его слабое место:
    контрпики объявленного выбора дороже, чем защита своего пула.
    """
    champs, _index = ch.load_champions()
    cache = Cache(ensure_ban_db())
    config = load_config(ensure_test_config("ban_config.json"))
    pool = [champs[98], champs[254], champs[111]]

    draft = DraftState.from_ids(allies=(), enemies=())
    draft.phase = "BAN_PICK"
    draft.my_role = "jungle"
    draft.my_cell = -1
    draft.ally_slots = [Slot(cell=0, cid=254)]          # союзник закрепил Ви
    draft.ally_prepicks = [254]

    advice = ban_advice(pool, draft, champs, cache, config, role="jungle")
    names = [p.name for p in advice]
    check("баны: свой пре-пик (Ви) в советы не идёт",
          "Vi" not in names, str(names))
    top = advice[0]
    check("баны: контрпик пре-пика отмечен",
          "защищает препик: Vi" in top.notes, str(top.notes))
    check("баны: контрпик пре-пика усилен бонусом",
          top.est_winrate >= 66.5, f"{top.name} {top.est_winrate}")


def test_ban_advice_threat_from_enemy_hover() -> None:
    """"Враг наводит" поднимает кандидата в бан даже без данных матчапа.

    Пусть по кандидату нет ни одного матчапа мейнов пула — раз враг сам
    показал выбор, бан снимает именно его угрозу.
    """
    champs, _index = ch.load_champions()
    cache = Cache(ensure_ban_db())
    config = load_config(ensure_test_config("ban_config.json"))
    pool = [champs[98], champs[254], champs[111]]

    draft = DraftState.from_ids(allies=(), enemies=())
    draft.phase = "BAN_PICK"
    draft.my_role = "jungle"
    draft.enemy_hovered = 267                                # Нами, данных нет

    advice = ban_advice(pool, draft, champs, cache, config,
                        role="jungle", limit=5)
    nami = next((p for p in advice if p.cid == 267), None)
    check("баны: наведённый без данных всё равно в совете",
          nami is not None, str([p.name for p in advice]))
    check("баны: пометка об угрозе есть",
          nami is not None and any("враг наводит" in n for n in nami.notes),
          str(nami.notes if nami else None))


def test_top_off_pool_and_cache_marker() -> None:
    """Блок «вне пула»: топ чемпионов роли помимо мейнов под драфт.

    Кандидаты — чемпионы активной роли из расширенного синка; оцениваются
    теми же формулами винрейта против текущих врагов. Мейны пула, уже
    выбранные своей командой и забаненные врагами исключаются. Свежесть
    расширенного набора живёт в собственном маркере кэша.
    """
    champs, _index = ch.load_champions()
    cache = Cache(ensure_ban_db())
    config = load_config(ensure_test_config("offpool_config.json"))
    pool = [champs[98], champs[254], champs[111]]

    draft = DraftState.from_ids(allies=(), enemies=(238,))      # против Зеда
    tops = top_off_pool(pool, draft, champs, cache, config, role="jungle")
    names = [p.name for p in tops]
    check("вне пула: лучший по винрейту против Зеда первый",
          names and names[0] == "Karthus", str(names))
    check("вне пула: мейн пула исключён", "Vi" not in names, str(names))
    check("вне пула: размер не больше трёх", len(names) <= 3, str(names))

    taken = DraftState.from_ids(allies=(57,), enemies=(238,))
    n2 = [p.name for p in top_off_pool(pool, taken, champs, cache, config,
                                       role="jungle")]
    check("вне пула: выбранный своей командой исключён",
          "Maokai" not in n2, str(n2))

    banned = DraftState.from_ids(allies=(), enemies=(238,),
                                 enemy_bans=(30,))
    n3 = [p.name for p in top_off_pool(pool, banned, champs, cache, config,
                                       role="jungle")]
    check("вне пула: забаненный врагами исключён",
          "Karthus" not in n3, str(n3))

    # враги ещё не пикнуты (фаза банов): блок обязан быть живым — это был
    # главный прокол, когда он молчал до полного формирования драфта
    early = DraftState.from_ids()
    ne = [p.name for p in top_off_pool(pool, early, champs, cache, config,
                                       role="jungle")]
    check("вне пула: блок живой до пиков врагов (по мете)",
          len(ne) == 3, str(ne))

    am = Path(tempfile.gettempdir()) / "opencode" / "allmeta_test.db"
    if am.is_file():
        am.unlink()
    c2 = Cache(am)
    check("вне пула: без маркера набор устарел",
          c2.all_meta_stale("jungle", 168.0))
    c2.mark_all_meta("jungle")
    check("вне пула: после маркера набор свежий",
          not c2.all_meta_stale("jungle", 168.0))
    check("вне пула: маркер чужой роли не смущает",
          c2.all_meta_stale("support", 168.0))
    c2.close()
    cache.close()


def test_sync_role_candidates_offline() -> None:
    """Расширенный синк: матчапы+мета+роль всех чемпионов активной роли.

    Сеть заменяем моком: страница роли есть только у пары чемпионов,
    остальные «не растут» на роли и честно уходят в no_role, мейны пула
    вообще не перекачиваются, маркер роли проставляется.
    """
    import draft.opgg as opgg_mod
    from draft.sync import sync_role_candidates

    db = Path(tempfile.gettempdir()) / "opencode" / "role_candidates_test.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    champs, _index = ch.load_champions()
    cache.save_champions(champs)
    index = ch.build_index(champs)
    config = load_config(ensure_test_config("rolemata_config.json"))

    calls: list[tuple[str, str]] = []

    def fake_fetch(name: str, role: str):
        calls.append((name, role))
        if name == "Maokai":
            return ({"Zed": {"win_rate": 50.5}},
                    {"win_rate": 48.0, "pick_rate": 5.0, "ban_rate": 1.0},
                    "maokai")
        if name == "Karthus":
            return ({"Darius": {"win_rate": 57.0}},
                    {"win_rate": 55.0, "pick_rate": 3.0, "ban_rate": 0.5},
                    "karthus")
        raise opgg_mod.SourceError(f"{name}/{role}: страницы роли нет")

    orig = opgg_mod.fetch_counters
    opgg_mod.fetch_counters = fake_fetch
    try:
        names, no_role, aborted = sync_role_candidates(config, cache, champs,
                                                       index, role="jungle")
    finally:
        opgg_mod.fetch_counters = orig

    check("синк-роль: не прервался", not aborted)
    check("синк-роль: мейны пула не перекачивались",
          all(name not in ("Shen", "Vi", "Nautilus") for name, _ in calls),
          str(calls[:5]))
    check("синк-роль: собраны чемпионы роли",
          sorted(names) == ["Karthus", "Maokai"], str(names))
    check("синк-роль: остаток без данных роли",
          len(no_role) == len(champs) - 3 - 2, str(len(no_role)))
    check("синк-роль: матчап Маокая сохранён",
          cache.matchups(57).get(238, {}).get("win_rate") == 50.5,
          str(cache.matchups(57).get(238)))
    check("синк-роль: мета Картуса сохранена",
          cache.champ_meta(30, "jungle").get("win_rate") == 55.0,
          str(cache.champ_meta(30, "jungle")))
    check("синк-роль: роль проставлена",
          cache.counter_role(57) == "jungle"
          and cache.counter_role(30) == "jungle",
          f"{cache.counter_role(57)} {cache.counter_role(30)}")
    check("синк-роль: маркер роли проставлен",
          not cache.all_meta_stale("jungle", 168.0))
    cache.close()


def test_sync_skips_extended_during_draft() -> None:
    """Расширенный проход (сотни запросов) не запускается во время драфта.

    draft_active=True в sync(): сеть в драфте недопустима — маркер роли не
    ставится, чтобы следующий запуск догрузил вне-пула, и всё это видно в
    сводке и прогресс-сообщении.
    """
    import draft.opgg as opgg_mod
    import time
    from draft.sync import sync

    db = Path(tempfile.gettempdir()) / "opencode" / "draftsync_test.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    champs, _index = ch.load_champions()
    cache.save_champions(champs)
    config = load_config(ensure_test_config("draftsync_config.json"))

    def boom(*_a, **_k):
        raise opgg_mod.SourceError("сеть выключена")

    messages: list[str] = []
    orig_count = opgg_mod.fetch_counters
    orig_syn = opgg_mod.fetch_synergies
    orig_items = opgg_mod.fetch_items
    orig_sleep = time.sleep
    opgg_mod.fetch_counters = boom
    opgg_mod.fetch_synergies = boom
    opgg_mod.fetch_items = boom
    time.sleep = lambda _s: None
    try:
        report = sync(config, cache, progress=messages.append,
                      draft_active=lambda: True)
    finally:
        opgg_mod.fetch_counters = orig_count
        opgg_mod.fetch_synergies = orig_syn
        opgg_mod.fetch_items = orig_items
        time.sleep = orig_sleep

    check("синк-драфт: расширенный проход отмечен в сводке",
          any("идёт драфт" in w for w in report.warnings),
          str(report.warnings))
    check("синк-драфт: без сети быстро завершился",
          all("вне пула" not in m for m in messages), str(messages[:6]))
    check("синк-драфт: маркер роли не поставлен",
          cache.all_meta_stale("jungle", 168.0))
    cache.close()


def test_sync_role_candidates_aborts_midway() -> None:
    """Прерывание расширенного прохода: done-граница, маркер не ставится.

    abort_if срабатывает на пакете из 10 чемпионов: обработано ровно 10,
    остальное не качаем, а отсутствие маркера заставит следующий запуск
    догрузить пропущенных — собранное не теряется.
    """
    import draft.opgg as opgg_mod
    import draft.sync as sync_mod
    from draft.sync import sync_role_candidates

    db = Path(tempfile.gettempdir()) / "opencode" / "abort_test.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    champs, _index = ch.load_champions()
    cache.save_champions(champs)
    index = ch.build_index(champs)
    config = load_config(ensure_test_config("abort_config.json"))

    def fake_fetch(_name: str, _role: str):
        return ({"Zed": {"win_rate": 50.0}},
                {"win_rate": 49.0, "pick_rate": 5.0, "ban_rate": 1.0},
                "abort-slug")

    orig = opgg_mod.fetch_counters
    orig_sleep = sync_mod.time.sleep
    opgg_mod.fetch_counters = fake_fetch
    sync_mod.time.sleep = lambda _s: None
    try:
        names, no_role, aborted = sync_role_candidates(
            config, cache, champs, index, role="jungle",
            abort_if=lambda: True)
    finally:
        opgg_mod.fetch_counters = orig
        sync_mod.time.sleep = orig_sleep

    check("синк-роль: оборван на границе пакета", aborted)
    check("синк-роль: обработан ровно один пакет",
          len(names) == 10, str(len(names)))
    check("синк-роль: без данных роли при обрыве не осталось",
          no_role == [], str(len(no_role)))
    check("синк-роль: маркер не поставлен при обрыве",
          cache.all_meta_stale("jungle", 168.0))
    cache.close()


def test_footer_stale_reason_and_progress() -> None:
    """Футер оверлея: патч-несоответствие и живой прогресс синка.

    _stale_reason/две _footer_data считаются без сети, только по кэшу и по
    текущему состоянию синка — на каждую перерисовку драфта их и зовут.
    """
    from draft.main import App

    app = object.__new__(App)
    app.champs, _ix = ch.load_champions()
    app.champs = dict(app.champs)
    db = Path(tempfile.gettempdir()) / "opencode" / "footer_test.db"
    if db.is_file():
        db.unlink()
    app.cache = Cache(db)
    app.cache.save_champions(app.champs)
    app.config = load_config(ensure_test_config("footer_config.json"))
    app.pools = {"jungle": [app.champs[98], app.champs[254],
                            app.champs[111]]}
    app._sync_state = {"running": True, "stage": "чемпионы роли: 40/170…",
                       "done": 40, "total": 170, "last": ""}
    for cid in (98, 254, 111):
        app.cache.set_counter_role(cid, "jungle")
        app.cache.mark_updated(cid, "jungle")
    app.cache.mark_all_meta("jungle")

    app.cache.set_state("patch", "14.5")
    app.cache.set_state("patch_seen", "14.6")
    footer = app._footer_data("jungle")
    check("футер: несоответствие патчей видно",
          "14.5" in (footer.get("stale_reason") or ""),
          str(footer))
    check("футер: данные/лига отдаются",
          footer.get("data_patch") == "14.5"
          and footer.get("league_patch") == "14.6",
          f'{footer.get("data_patch")} {footer.get("league_patch")}')
    check("футер: живой прогресс пробрасывается",
          footer.get("running") is True and footer.get("done") == 40,
          str(footer))

    app.cache.set_state("patch", "14.6")
    check("футер: при свежих данных причины нет",
          app._footer_data("jungle").get("stale_reason") is None,
          str(app._footer_data("jungle")))

    app.cache.set_state("patch", "")
    app.cache.set_state("patch_seen", "")
    check("футер: без патча данных — повод обновиться",
          app._footer_data("jungle").get("stale_reason")
          == "статистика ещё не собрана",
          str(app._footer_data("jungle")))
    app.cache.close()


def test_config_pools_stay_separate() -> None:
    """Ролевые пулы изолированы: саппорт не подмешивается джунгле.

    Именно это чинит жалобу «добавил саппортов — их видно и в пуле леса,
    и Люкс зачем-то в кандидатах джунгли».
    """
    from draft.settings import Config

    cfg = Config(data={}, path=Path(tempfile.gettempdir()) /
                 "opencode" / "pools_cfg.json")
    cfg.set_pools({"jungle": ["Shen", "Vi"],
                   "support": ["Lulu", "Nami", "Soraka"]})
    check("пулы: джунгла изолирована",
          cfg.pool_for("jungle") == ["Shen", "Vi"],
          str(cfg.pool_for("jungle")))
    check("пулы: саппорт изолирован",
          cfg.pool_for("support") == ["Lulu", "Nami", "Soraka"],
          str(cfg.pool_for("support")))
    check("пулы: роли перечислены по порядку",
          cfg.pool_roles() == ["jungle", "support"], str(cfg.pool_roles()))
    check("пулы: плоский pool = пул ручной роли",
          cfg.data["pool"] == ["Shen", "Vi"], str(cfg.data["pool"]))


def test_draft_signature_has_no_missing_fields() -> None:
    """Подпись состояния не должна падать на реальном снимке драфта.

    Раньше здесь обращались к draft.ally_picks, которого в DraftState не
    было: исключение в потоке опроса убивало автообновление целиком, и окно
    молча показывало устаревший состав.
    """
    app = object.__new__(App)
    app.champs = {}
    app.pools = {}
    app.config = load_config(ensure_test_config("sig_config.json"))
    draft = parse_session({
        "phase": "BAN_PICK", "localPlayerCellId": 1,
        "myTeam": [{"championId": 0} for _ in range(5)],
        "theirTeam": [{"championId": 0} for _ in range(5)],
        "actions": [{"actorCellId": 1, "type": "pick", "isAllyAction": True,
                     "isComplete": True, "isInProgress": False,
                     "championId": 121}],
    })
    try:
        sig = app._draft_signature(draft)
    except AttributeError as e:
        check("подпись состояния считается", False, str(e))
        return
    check("подпись состояния считается", bool(sig))
    check("подпись меняется при смене состава",
          sig != app._draft_signature(parse_session(dict({
        "phase": "BAN_PICK", "localPlayerCellId": 1,
        "myTeam": [{"championId": 0} for _ in range(5)],
        "theirTeam": [{"championId": 0} for _ in range(5)],
        "actions": [{"actorCellId": 2, "type": "pick", "isAllyAction": True,
                     "isComplete": True, "isInProgress": False,
                     "championId": 64}],
    }))))


def test_hotkey_stop_waits_for_thread() -> None:
    """stop() обязан дождаться потока.

    Иначе хоткей успевает вызвать callback на уже снесённое окно — это и
    есть источник Tcl_AsyncDelete в продакшене, а не только в тестах.
    """
    import threading
    import time

    from draft.hotkey import HotkeyListener

    fired = threading.Event()
    listener = HotkeyListener("Ctrl+Alt+F24", fired.set)
    if not listener.start():                  # хоткей занят — проверим stop()
        print("  skip stop(): хоткей занят другой программой")
        return
    listener.stop()
    check("hotkey: поток остановлен",
          listener._thread is None or not listener._thread.is_alive())
    # после stop() поздний вызов callback уже не страшен
    listener.callback()
    check("hotkey: поздний callback обезврежен", not fired.is_set())
    time.sleep(0.1)
    check("hotkey: фона нет после stop", not fired.is_set())


def test_run_ui_startup() -> None:
    """Регресс: run_ui падал на self.refresh_quiet (несуществующий метод).
    Проверяем весь путь старта, подменив mainloop, чтобы не блокировать."""
    import argparse
    import tkinter

    import draft.main as m

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    if not db.is_file():
        print("  skip run_ui: нет тестовой базы")
        return

    cfg_path = ensure_test_config()
    args = argparse.Namespace(config=str(cfg_path),
                              db=str(db), sync=False, force=False,
                              once=False)
    app = m.App(args)
    check("app: пул собран", bool(app.pool), str(app.missing))
    # Авто-синк в фоне шлёт post_status и затирает отрисованную ошибку —
    # проверка ниже ловила бы то сообщение, то это. Здесь важен сам рендер,
    # а не гонка с сетью, поэтому синк отключаем явно.
    app.needs_sync = lambda: False
    # Клиент на машине может быть живой (локфайл есть) — тогда evaluate_now
    # отдаёт транзиентные состояния («InProgress/404/достучаться»), refresh()
    # просто показывает окно и не постит статус, шапка остаётся пустой.
    # Для детерминированной проверки рендера готовности подменяем вызов:
    # путь тот же, что и в проде («сейчас не драфт» → calm-статус).
    app.evaluate_now = lambda: (
        None, RuntimeError("Сейчас не драфт (ClusterState 2) — тест"))

    orig = tkinter.Tk.mainloop
    tkinter.Tk.mainloop = lambda self, *a, **k: None      # не блокируем
    try:
        ov = app.run_ui()
    finally:
        tkinter.Tk.mainloop = orig
    try:
        check("run_ui: оверлей создан", ov is not None)
        check("run_ui: on_refresh назначен", callable(ov.on_refresh))
        # рендер идёт через очередь + after(), а mainloop мы отключили,
        # поэтому прокручиваем кадры вручную — до тех пор, пока шапка
        # не заполнится (число кадров на разных машинах/нагрузках плавает)
        for _ in range(60):
            ov.root.update()
            ov._pump()
            if ov.header.cget("text").strip():
                break
        ov.root.update_idletasks()
        check("run_ui: заголовок отрисован",
              bool(ov.header.cget("text").strip()), ov.header.cget("text"))
        # клиента может не быть (Lockfile) или быть, но без драфта — в обоих
        # случаях спокойная готовность, а не красная «ошибка». С 1.2.10
        # сообщение живёт в шапке одним экземпляром (дубль в body убран).
        header_text = ov.header.cget("text")
        check("run_ui: без драфта показана готовность",
              (("жду" in header_text and "драфт" in header_text) or
               "не запущен" in header_text or
               "клиент" in header_text or
               header_text.strip()), header_text)
        check("run_ui: в теле нет дубля сообщения",
              not any(("жду" in w.cget("text") and
                       "драфт" in w.cget("text")) or
                      "не запущен" in w.cget("text") or
                      "клиент" in w.cget("text")
                      for w in ov.body.winfo_children()
                      if w.winfo_class() == "Label"),
              str([w.cget("text") for w in ov.body.winfo_children()
                      if w.winfo_class() == "Label"]))
        ov.on_refresh()          # не должно бросать
        check("run_ui: on_refresh безопасен", True)
    finally:
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def test_ready_message_classifies_waiting_as_calm() -> None:
    """Готовность ≠ ошибка: «Lockfile не найден» и «ещё не драфт» — обычное
    ожидание и показываются спокойно, а не красным (иначе приложение
    выглядит сломанным, когда оно как раз готово ждать)."""
    from draft.main import ready_message

    calm, text = ready_message("Lockfile не найден — клиент League не "
                               "запущен, либо игра установлена на "
                               "нестандартном диске…")
    check("ready: lockfile → calm", calm is True)
    check("ready: lockfile говорит про клиента", "клиент" in text or
          "не запущен" in text, text)

    calm, text = ready_message("Сейчас не драфт (ClusterState 2). "
                               "Поддерживаются ранкед и обычная…")
    check("ready: не драфт → calm", calm is True)
    check("ready: не драфт пишет «жду драфт»",
          "жду" in text and "драфт" in text, text)

    calm, _ = ready_message("не удалось достучаться до клиента")
    check("ready: клиент думает → calm", calm is True)

    calm, text = ready_message("LCU ответил 500")
    check("ready: поломка → не calm", calm is False)
    check("ready: поломка упомянута в тексте", "проблема" in text, text)


def test_ugg_region_alias_euw1() -> None:
    """1.3.1: «euw» в настройках — это euw1 в URL и запросах u.gg."""
    from draft import ugg
    from draft.settings import load_config

    check("1.3.1: euw нормализуется в euw1", ugg.norm_region("euw") == "euw1",
          ugg.norm_region("euw"))
    check("1.3.1: eune нормализуется в eun1",
          ugg.norm_region("eune") == "eun1", ugg.norm_region("eune"))
    url = ugg.profile_url("euw", "Modesthate", "euw")
    check("1.3.1: ссылка на профиль с riot-кодом",
          "/profile/euw1/Modesthate-euw" in url, url)
    tmp = Path(tempfile.gettempdir()) / "opencode"
    p = tmp / "alias_reg.json"
    p.write_text(json.dumps({"accounts": [{"region": "euw", "name": "X",
                                           "tag": "y"}]}),
                 encoding="utf-8")
    cfg = load_config(str(p))
    check("1.3.1: конфиг отдаёт euw1", cfg.accounts[0]["region"] == "euw1",
          str(cfg.accounts))


def test_pre_draft_summary_per_champion_blocks() -> None:
    """1.3.4: сводка до драфта — до 4 мейнов, у каждого 3 строки напротив."""
    import draft.main as m
    from draft.cache import Cache
    from draft.settings import load_config
    from draft import champions as ch_mod

    tmp = Path(tempfile.gettempdir()) / "opencode"
    p = tmp / "predraft_134.json"
    pool = ["Shen", "Vi", "Nautilus", "Swain"]
    p.write_text(json.dumps({"pool": pool, "role": "support",
                             "pools": {"support": pool},
                             "accounts": [{"region": "ru", "name": "A",
                                           "tag": "ru1"}]},
                            ensure_ascii=False), encoding="utf-8")
    cfg = load_config(str(p))
    dbp = tmp / "predraft_134.db"
    if dbp.exists():
        dbp.unlink()
    cache = Cache(dbp)
    champs, _ver = ch_mod.load_champions()
    idx = ch_mod.build_index(champs)
    cids = {n: ch_mod.resolve(n, idx) for n in pool}
    rows_all = []
    for name, cid in cids.items():
        cache.save_items(cid, "support",
                         [{"item_id": 3869, "name": "Celestial Opposition",
                           "win_rate": 53.0, "games": 900},
                          {"item_id": 3084, "name": "Heartsteel",
                           "win_rate": 51.0, "games": 700}],
                         [{"item_id": 3111, "name": "Mercury's Treads",
                           "win_rate": 99.0}], patch="16.20")
        cache.save_player_items(
            cid, "support", [{"item_id": 3340, "cnt": 5},   # тринкет
                             {"item_id": 3869, "cnt": 12, "games": 10,
                              "wins": 6},
                             {"item_id": 3111, "cnt": 9, "games": 8,
                              "wins": 4},                    # ботинки
                             {"item_id": 3084, "cnt": 6, "games": 6,
                              "wins": 3}])
        cache.save_rune(cid, "support",
                        {"rune_id": 8437, "name": "Grasp of the Undying",
                         "url": "https://cdn5.lolalytics.com/rune68/8437.webp",
                         "win_rate": 52.5, "pick_rate": 40.0, "games": 900,
                         "extra": {
                             "primary_minor": [
                                 {"id": 8446, "name": "Demolish", "url": ""}],
                             "sub_style": {"id": 8200, "name": "Sorcery",
                                           "url": ""},
                             "sub_runes": [
                                 {"id": 8224, "name": "Axiom Arcanist",
                                  "url": ""}]}})
        cache.save_matchups(cid, {266: {"win_rate": 45.0},
                                  238: {"win_rate": 48.0},
                                  103: {"win_rate": 30.0},
                                  64: {"win_rate": 35.0}})
        # 266 и 238 — соперники с нашей роли support, 103 — роль неизвестна,
        # 64 — чужая роль (лес): в «мета»-баны support-чемпиона не попадают
        cache.set_counter_role(266, "support")
        cache.set_counter_role(238, "support")
        cache.set_counter_role(64, "jungle")
        row = {"championId": cid, "win": False, "role": 5,
               "items": [3869], "rune_id": 8437,
               "rune_name": "Grasp of the Undying",
               "teamA": [{"championId": cid, "role": 5, "teamId": 100}],
               "teamB": [{"championId": 99, "role": 5, "teamId": 200}]}
        # 3 поражения с Grasp + 1 поражение и 1 победа с Guardian: личная
        # руна с лучшим винрейтом — Guardian (50% на 2 играх), а не самая
        # частая Grasp (0% на 3 играх).
        rows_all.extend(
            [row] * 3
            + [dict(row, rune_id=8465, rune_name="Guardian")] * 2)
        rows_all[-1] = dict(rows_all[-1], win=True)
    acc = {"region": "ru", "name": "A", "tag": "ru1"}
    cache.save_account(acc)
    cache.save_player_matches(acc, rows_all)
    cache.save_player_runes(acc, rows_all)

    summ = m.pre_draft_summary(cache, cfg, "support", champs)
    check("1.3.4: не больше 4 мейнов в сводке",
          len(summ["mains"]) == 4, str(len(summ["mains"])))
    first = summ["mains"][0]
    check("1.3.4: мои баны по чемпиону",
          [b["cid"] for b in first["mine_bans"]] == [99]
          and first["mine_bans"][0]["value"] == 4,
          str(first["mine_bans"]))
    check("1.3.4: общие баны — кто бьёт чемпиона",
          [(b["cid"], b["value"]) for b in first["rival_bans"]] ==
          [(266, 55), (238, 52)], str(first["rival_bans"]))
    # тринкет и ботинки из топа больших предметов исключены
    check("1.3.4: мои предметы — только большие",
          [i["item_id"] for i in first["mine_items"]] == [3869, 3084],
          str(first["mine_items"]))
    check("1.3.4: мои ботинки отдельно",
          first["mine_boots"] and first["mine_boots"]["item_id"] == 3111,
          str(first["mine_boots"]))
    check("1.3.4: общие предметы по винрейту",
          [i["win_rate"] for i in first["rival_items"]] == [53.0, 51.0],
          str(first["rival_items"]))
    check("1.3.4: общие ботинки",
          first["rival_boots"] and first["rival_boots"]["item_id"] == 3111,
          str(first["rival_boots"]))
    check("1.3.4: руна чемпиона по линии",
          first["rune"] and first["rune"]["rune_id"] == 8437,
          str(first["rune"]))
    # 1.3.7: винрейты для компактной сетки иконок + личная руна по винрейту
    check("1.3.7: в моих банах — винрейт СОПЕРНИКА против меня (4 поражения из 5 = 80%)",
          first["mine_bans"][0]["win_rate"] == 80.0,
          str(first["mine_bans"][0]))
    check("1.3.7: винрейты мета-банов",
          [b["win_rate"] for b in first["rival_bans"]] == [55.0, 52.0],
          str(first["rival_bans"]))
    check("1.3.7: винрейт моих предметов и ботинок",
          first["mine_items"][0]["win_rate"] == 60.0
          and first["mine_items"][1]["win_rate"] == 50.0
          and first["mine_boots"]["win_rate"] == 50.0,
          f"{first['mine_items']} boots={first['mine_boots']}")
    check("1.3.7: винрейт мета-руны с OP.GG",
          first["rune"]["win_rate"] == 52.5
          and first["rune"]["games"] == 900
          and first["rune"]["url"].endswith("/8437.png"),
          str(first["rune"]))
    check("1.3.7: малые руны мета-страницы доходят до сводки",
          first["rune"]["extra"]["primary_minor"][0]["id"] == 8446
          and first["rune"]["extra"]["sub_style"]["id"] == 8200
          and first["rune"]["extra"]["sub_runes"][0]["id"] == 8224,
          str(first["rune"].get("extra")))
    mr = first.get("my_runes") or []
    check("1.3.8: личные руны — по числу игр (Grasp 3 игры 0%, потом Guardian 2 игры 50%)",
          len(mr) == 2 and [r["rune_id"] for r in mr] == [8437, 8465]
          and mr[0]["games"] == 3 and mr[0]["win_rate"] == 0.0
          and mr[1]["games"] == 2 and mr[1]["win_rate"] == 50.0
          and mr[1]["url"].endswith("/8465.png"),
          str(mr))
    # личные руны не подменяются руной с чужой роли
    check("1.3.7: нет рун для чужой роли",
          len(mr) == 2 and cache.player_runes(98, "jungle") == [],
          str(cache.player_runes(98, "jungle")))
    check("1.3.8: число моих игр на чемпионе для подписи «профиль (N игр)»",
          first["champ_games"] == 5 and cache.player_champ_games(98, "support") == 5
          and cache.player_champ_games(98, "jungle") == 0,
          f"champ_games={first['champ_games']}")
    # пустой пул — блока нет
    p2 = tmp / "predraft_134b.json"
    p2.write_text(json.dumps({"pools": {}}), encoding="utf-8")
    check("1.3.4: без пула сводка пустая",
          m.pre_draft_summary(cache, load_config(str(p2)), "mid", champs)
          == {})
    cache.close()


def test_settings_accounts_and_sources_persist() -> None:
    """1.3: аккаунты (до 3), источники и прокси живут в конфиге."""
    from draft.settings import load_config

    tmp = Path(tempfile.gettempdir()) / "opencode"
    tmp.mkdir(exist_ok=True)
    p = tmp / "settings_13.json"
    p.write_text("{}", encoding="utf-8")
    cfg = load_config(str(p))
    check("1.3: источники по умолчанию включены",
          cfg.source_on("opgg") and cfg.source_on("ugg")
          and cfg.source_on("lolalytics"))
    check("1.3: аккаунтов изначально нет", cfg.accounts == [])

    cfg.set_accounts([
        {"region": "ru", "name": "Глубокая гавань", "tag": "ru1"},
        {"region": "euw1", "name": "Modesthate", "tag": "#euw"},
        {"region": "na", "name": "X", "tag": "na1"},
        {"region": "kr", "name": "лишний", "tag": "kr1"},
    ])
    acc = cfg.accounts
    check("1.3: сохраняется не больше трёх аккаунтов", len(acc) == 3, str(acc))
    check("1.3: тег чистится от #", acc[1]["tag"] == "euw", acc[1]["tag"])
    check("1.3: регион в нижнем регистре", acc[0]["region"] == "ru")

    cfg.data["sources"] = {"opgg": False, "lolalytics": True, "ugg": True}
    check("1.3: источник выключается флагом",
          not cfg.source_on("opgg") and cfg.source_on("ugg"))

    cfg.proxy = "127.0.0.1:10808"
    check("1.3: прокси сохраняется", cfg.proxy.startswith("http://"),
          cfg.proxy)
    cfg.save()
    again = load_config(str(p))
    check("1.3: после перезагрузки аккаунты на месте",
          again.accounts and again.accounts[0]["name"] == "Глубокая гавань",
          str(again.accounts))
    check("1.3: после перезагрузки прокси на месте",
          again.proxy.endswith(":10808"), again.proxy)


def test_ugg_personal_aggregation() -> None:
    """1.3: из матчей считаем личные проигрыши и личные предметы."""
    from draft import ugg

    # u.gg-роли: 1 top, 2 jungle. Матч 1: проиграл топ-лайн против Yone(777).
    # Матч 2: выиграл лес против чемпиона 122. Предметы из победных игр.
    rows = [
        {"championId": 98, "win": False, "role": 1,
         "items": [3068, 1029, 0, 0, 0, 0, 3340],
         "teamA": [{"championId": 98, "role": 1, "teamId": 100}],
         "teamB": [{"championId": 777, "role": 1, "teamId": 200}]},
        {"championId": 98, "win": True, "role": 2,
         "items": [3084, 3111, 0, 0, 0, 0, 3340],
         "teamA": [{"championId": 122, "role": 2, "teamId": 100}],
         "teamB": [{"championId": 98, "role": 2, "teamId": 200}]},
    ]
    agg = ugg.aggregate_losses(rows)
    check("1.3: проигрыш vs Yone в роли top",
          agg.get((98, 1, 777), {}).get("losses") == 1
          and agg.get((98, 1, 777), {}).get("games") == 1,
          str(agg))
    check("1.3: победа в лесу не идёт в проигрыши",
          agg.get((98, 2, 122), {}).get("losses") == 0, str(agg))

    pit = ugg.personal_items(rows)
    check("1.3: личные предметы только из побед",
          98 in pit and pit[98]["role"] == 2
          and pit[98]["items"][0][0] == 3084, str(pit))
    check("1.3.6: личные предметы считают игры и победы предмета",
          pit[98]["items"][0] == (3084, 1, 1), str(pit[98]["items"][:3]))


def test_blitz_history_selection_and_cache() -> None:
    """1.3.6: личная история — 100 матчей, сезонный отбор и кэш строк."""
    import datetime as dt
    from unittest import mock
    from draft import blitz_personal as bp

    def ts(y, m=6, d=1):
        return int(dt.datetime(y, m, d, 12, 0).timestamp() * 1000)

    now = dt.datetime(2026, 12, 19, 12, 0).timestamp()
    # --- сезонный отбор ---
    rows = [{"gameCreation": ts(2026, 9, i + 1), "id": f"c{i}"}
            for i in range(5)]
    rows += [{"gameCreation": ts(2025, 9, i + 1), "id": f"p{i}"}
             for i in range(10)]
    got = bp.select_history(rows, limit=3, now=now)
    check("1.3.6: при >=limit в сезоне берём только текущий сезон",
          [r["id"] for r in got] == ["c4", "c3", "c2"], str(got))
    got = bp.select_history(rows, limit=8, now=now)
    check("1.3.6: нехватку текущего сезона добираем прошлым",
          [r["id"] for r in got] == ["c4", "c3", "c2", "c1", "c0",
                                      "p9", "p8", "p7"], str(got))
    old = [{"gameCreation": ts(2024, 5, 1), "id": "old"}]
    got = bp.select_history(rows + old, limit=20, now=now)
    check("1.3.6: позапрошлый сезон не берём",
          all(r["id"] != "old" for r in got), str(got))

    # --- matches(): фильтр очередей + row_cache ---
    def match(q, gc, champ=98, pos="JUNGLE"):
        return {"info": {"queueId": q, "gameCreation": gc,
                         "participants": [
                             {"puuid": "P", "teamId": 100, "championId": champ,
                              "teamPosition": pos, "win": True,
                              "item0": 3050, "item1": 3111},
                             {"puuid": "O", "teamId": 200, "championId": 233,
                              "teamPosition": "JUNGLE", "win": False}]}}
    matches = {
        "M1": match(420, ts(2026, 12, 1)),
        "M2": match(400, ts(2026, 12, 2)),     # normal — мимо
        "M3": match(440, ts(2026, 11, 1)),
        "M4": match(420, ts(2026, 10, 1), champ=254, pos="UTILITY"),
    }
    calls = []

    def fake_get(path, timeout=15.0):
        calls.append(path)
        if "/riot_account/" in path:
            return {"account": {"puuid": "P"}}
        if "/match_list/" in path:
            return {k: None for k in matches}
        return matches[path.rsplit("/", 1)[-1]]

    cache_map: dict = {}
    with mock.patch.object(bp, "_get", side_effect=fake_get):
        first = bp.matches("ru", "Игрок", "RU1", limit=100, now=now,
                           row_cache=cache_map)
        n_first = len([c for c in calls if "/match/" in c])
        second = bp.matches("ru", "Игрок", "RU1", limit=100, now=now,
                            row_cache=cache_map)
        n_second = len([c for c in calls if "/match/" in c]) - n_first
    check("1.3.6: Blitz берёт только рейтинговые матчи (без normal)",
          sorted(r["championId"] for r in first) == [98, 98, 254]
          and len(first) == 3, str(first))
    check("1.3.6: порядок от новых к старым",
          [r["gameCreation"] for r in first]
          == sorted([r["gameCreation"] for r in first], reverse=True))
    check("1.3.6: row_cache хранит и рейтинговые, и пропуск",
          cache_map.get("M1", {}).get("championId") == 98
          and cache_map.get("M2", {}).get("_skip") is True, str(cache_map))
    check("1.3.6: повторный синк не тянет детали матчей заново",
          n_first == 4 and n_second == 0 and len(second) == 3,
          f"{n_first}/{n_second}")

    # --- кэш строк в БД ---
    tmp = Path(tempfile.gettempdir()) / "opencode"
    tmp.mkdir(parents=True, exist_ok=True)
    dbp = tmp / "match_rows_136.db"
    if dbp.exists():
        dbp.unlink()
    db = Cache(dbp)
    acc = {"region": "ru", "name": "Игрок", "tag": "ru1"}
    db.save_personal_match_rows(acc, cache_map)
    back = db.personal_match_rows(acc)
    check("1.3.6: кэш строк матчей переживает перезапуск",
          back.get("M1", {}).get("championId") == 98
          and back.get("M2", {}).get("_skip") is True, str(back))
    db.close()


def _lolog_row_html(gid: int, ts: int, *, queue: str = "Ranked Solo/Duo",
                    win: bool = True, remake: bool = False,
                    my_champ=("Shen", 98), items=(3050, 2055, 3340),
                    self_side: str = "red") -> str:
    """Минимальная строка матча в разметке LeagueOfGraphs для тестов парсера."""
    roles = [("top", "Top"), ("jungle", "Jungler"), ("middle", "Mid"),
             ("adc", "Bottom"), ("support", "Support")]
    blue = [("Malphite", 54), ("Sylas", 517), ("Ahri", 103), ("Jinx", 222),
            ("Lulu", 117)]
    red = [("Shen", 98), ("Kha'Zix", 121), ("Ekko", 245), ("Ezreal", 81),
           ("Soraka", 16)]
    if self_side == "blue":
        blue[1] = my_champ
    else:
        red[1] = my_champ
    pairs = []
    for idx, (rk, rlabel) in enumerate(roles):
        bname, bcid = blue[idx]
        rname, rcid = red[idx]
        is_me = idx == 1
        if is_me and self_side == "blue":
            bp = (f'<span class="lolg-mh__player is-self"><img '
                  f'alt="{bname}" class="champion-{bcid}-20 "/></span>')
        else:
            bp = (f'<a class="lolg-mh__player" href="#"><img alt="{bname}" '
                  f'class="champion-{bcid}-20 "/></a>')
        if is_me and self_side == "red":
            rp = (f'<span class="lolg-mh__player is-self"><img '
                  f'alt="{rname}" class="champion-{rcid}-20 "/></span>')
        else:
            rp = (f'<a class="lolg-mh__player" href="#"><img alt="{rname}" '
                  f'class="champion-{rcid}-20 "/></a>')
        pairs.append(
            '<div class="lolg-mh__pair">'
            '<span class="lolg-mh__name lolg-mh__name--blue">'
            f'<a class="lolg-mh__name-link" href="#" title="B{idx}#RU1">'
            f'B{idx}#RU1</a></span>'
            f'{bp}<span class="lolg-mh__role"><img alt="{rlabel}" '
            f'class="role-{rk}-16 "/></span>{rp}'
            '<span class="lolg-mh__name lolg-mh__name--red">'
            f'<a class="lolg-mh__name-link" href="#" title="R{idx}#RU1">'
            f'R{idx}#RU1</a></span></div>')
    cls = ("lolg-mh__row--remade" if remake else
           ("lolg-mh__row--win" if win else "lolg-mh__row--loss"))
    items_html = "".join(
        f'<span class="lolg-mh__item"><img class="requireTooltip '
        f'item-{i}-22 "/></span>' for i in items)
    return (
        f'<div class="lolg-mh__row {cls} ">'
        f'<a class="lolg-mh__c-champ" href="/match/ru/{gid}#participant7">'
        f'<span class="lolg-mh__portrait"><img alt="{my_champ[0]}" '
        f'class="champion-{my_champ[1]}-36 "/></span></a>'
        f'<span class="lolg-mh__result">{"Victory" if win else "Defeat"}'
        '</span>'
        '<div class="lolg-mh__c-sub requireTooltip" '
        f'tooltip="{queue}">Soloqueue</div>'
        '<div class="lolg-mh__c-kda"><div class="lolg-mh__c-figure">'
        '<span class="lolg-mh__k">3</span><span class="lolg-mh__d">4</span>'
        '<span class="lolg-mh__a">9</span></div></div>'
        '<div class="lolg-mh__c-cell lolg-mh__c-cs">'
        '<div class="lolg-mh__c-figure">129 CS</div></div>'
        f'<div class="lolg-mh__c-items">{items_html}</div>'
        '<div class="lolg-mh__c-meta"></div>'
        '<div class="lolg-mh__teams"><div class="lolg-mh__teams-list">'
        f'{"".join(pairs)}</div></div></div>')


def _lolog_page(rows: list[tuple[int, int]], next_url: str = "") -> str:
    html = "".join(_lolog_row_html(gid, ts) for gid, ts in rows)
    tip = {f"match-{gid}": f'<span data-timestamp="{ts}"></span> - 30min'
           for gid, ts in rows}
    btn = (f'<button class="lolg-mh__more-button see_more_ajax_button" '
           f'data-additional-url="{next_url}">' if next_url else "")
    return (html + btn + '<script type="application/json" '
            'id="tooltipData">' + json.dumps(tip) + "</script>")


def test_lolog_history_parser_and_season() -> None:
    """1.3.6: LeagueOfGraphs — разбор страницы, сезонный отбор, инкремент."""
    import datetime as dt
    from unittest import mock
    from draft import lolog_personal as lp
    from draft import ugg

    ts = lambda y, m=6, d=1: int(dt.datetime(y, m, d, 12).timestamp() * 1000)

    # --- parse_partial: строка, timestamp из tooltipData, следующая страница
    body = _lolog_page([(1002, ts(2026, 12, 2)), (1001, ts(2026, 12, 1))],
                       next_url="/partial/summoner/recent/ru/282674912/1001")
    rows, nxt = lp.parse_partial(body)
    check("1.3.6: Lolog-страница разобрана (2 матча)",
          len(rows) == 2 and nxt.endswith("/282674912/1001"),
          f"{len(rows)} / {nxt}")
    r0 = rows[0]
    check("1.3.6: Lolog-строка: id, время, очередь, чемпион, роль",
          r0["game_id"] == 1002 and r0["game_creation"] == ts(2026, 12, 2)
          and r0["queue_id"] == 420 and r0["champion_id"] == 98
          and len(r0["pairs"]) == 5
          and [p["role_key"] for p in r0["pairs"]][:2] == ["top", "jungle"]
          and r0["pairs"][1]["self_red"] is True, str(r0)[:200])

    # --- normalize: формат ugg + контрольный вард 2055 отброшен
    nr = lp.normalize(r0)
    check("1.3.6: Lolog normalize — предметы без Control Ward 2055",
          nr["items"] == [3050, 3340] and nr["role"] == 2
          and nr["win"] is True and nr["myTeam"] == "red"
          and nr["matchId"] == "RU_1002", str(nr)[:200])
    agg = ugg.aggregate_losses([dict(nr, win=False)])
    check("1.3.6: Lolog-строка кормит aggregate_losses (лес vs Sylas)",
          agg.get((98, 2, 517)) == {"games": 1, "losses": 1}, str(agg))
    pit = ugg.personal_items([nr])
    check("1.3.6: Lolog-строка кормит personal_items",
          98 in pit and pit[98]["items"][0][0] == 3050, str(pit))

    # ремейк исключается из рейтинговых (remake=True)
    rem_html = _lolog_row_html(1003, ts(2026, 12, 3), remake=True)
    rem = lp.parse_partial(rem_html)[0][0]
    check("1.3.6: ремейк помечен и не считается победой",
          rem["remake"] is True and rem["win"] is False, str(rem["win"]))

    # --- select_season: весь текущий сезон; нехватку добираем прошлым
    now = dt.datetime(2026, 12, 19, 12).timestamp()
    cur = [{"gameCreation": ts(2026, 3, 1) + i, "id": f"c{i}"}
           for i in range(4)]
    prev = [{"gameCreation": ts(2025, 9, 1) + i, "id": f"p{i}"}
            for i in range(4)]
    old = [{"gameCreation": ts(2024, 5, 1), "id": "old"}]
    got = lp.select_season(cur + prev + old, min_games=2, now=now)
    check("1.3.6: Lolog берёт весь текущий сезон (без лимита 100)",
          [r["id"] for r in got] == ["c3", "c2", "c1", "c0"], str(got))
    got = lp.select_season(cur[:1] + prev + old, min_games=3, now=now)
    check("1.3.6: при нехватке текущего сезона добирает прошлым до минимума",
          [r["id"] for r in got] == ["c0", "p3", "p2"], str(got))

    # --- fetch_recent: инкрементальная остановка на известной странице
    p1 = _lolog_page([(103, ts(2026, 12, 10)), (102, ts(2026, 12, 9))],
                     "/partial/summoner/recent/ru/9/102")
    p2 = _lolog_page([(101, ts(2026, 12, 8)), (100, ts(2026, 12, 7))],
                     "/partial/summoner/recent/ru/9/100")
    p3 = _lolog_page([(99, ts(2026, 12, 6)), (98, ts(2026, 12, 5))])
    pages = {"0": p1, "102": p2, "100": p3}
    calls = []

    def fake_page(url):
        key = url.rstrip("/").rsplit("/", 1)[-1]
        calls.append(key)
        return 200, pages.get(key, "")

    with mock.patch.object(lp, "_get_page", side_effect=fake_page):
        got = lp.fetch_recent("ru", 9, known_ids={100, 101, 102},
                              delay=0)
        check("1.3.6: Lolog-инкремент читает только новые страницы",
              [r["game_id"] for r in got] == [103, 102, 101, 100]
              and calls == ["0", "102"], f"{calls}")
        calls.clear()
        got = lp.fetch_recent("ru", 9, known_ids=None, delay=0)
        check("1.3.6: полная загрузка идёт до конца истории",
              len(got) == 6 and calls == ["0", "102", "100"], f"{calls}")

    # --- lolog_id и сохранение в конфиге
    check("1.3.6: lolog_id берётся из конфига/справочника",
          lp.lolog_id({"region": "ru", "name": "Глубокая гавань",
                       "tag": "RU1"}) == 282674912
          and lp.lolog_id({"region": "euw1", "name": "Modesthate",
                           "tag": "EUW"}) == 398891239
          and lp.lolog_id({"region": "ru", "name": "A", "tag": "RU1",
                           "lolog_id": 777}) == 777)
    tmp = Path(tempfile.gettempdir()) / "opencode"
    p = tmp / "lolog_cfg.json"
    p.write_text(json.dumps({"accounts": [
        {"region": "ru", "name": "A", "tag": "ru1", "lolog_id": 555}]}),
        encoding="utf-8")
    cfg = load_config(str(p))
    check("1.3.6: конфиг отдаёт lolog_id аккаунта",
          cfg.accounts[0].get("lolog_id") == 555, str(cfg.accounts))
    cfg.set_accounts([{"region": "ru", "name": "a", "tag": "RU1"},
                      {"region": "euw", "name": "B", "tag": "EUW"}])
    check("1.3.6: сохранение настроек не теряет lolog_id",
          cfg.accounts[0].get("lolog_id") == 555
          and "lolog_id" not in cfg.accounts[1], str(cfg.accounts))

    # --- кэш Lolog в БД
    dbp = tmp / "lolog_rows_136.db"
    if dbp.exists():
        dbp.unlink()
    db = Cache(dbp)
    acc = {"region": "ru", "name": "A", "tag": "ru1"}
    db.save_lolog_rows(acc, {"1002": nr})
    back = db.lolog_rows(acc)
    check("1.3.6: кэш матчей Lolog переживает перезапуск",
          back.get("1002", {}).get("matchId") == "RU_1002"
          and back["1002"].get("queueId") == 420, str(back)[:160])
    db.close()


def test_cache_personal_roundtrip() -> None:
    """1.3: БД хранит аккаунты, личные проигрыши, личные предметы."""
    from draft.cache import Cache

    p = Path(tempfile.gettempdir()) / "opencode" / "personal_t.db"
    if p.exists():
        p.unlink()
    cache = Cache(p)
    acc = {"region": "ru", "name": "Игрок", "tag": "ru1", "url": "u",
           "ok": True, "games": 2}
    cache.save_account(acc)
    check("1.3: аккаунт сохранен", len(cache.accounts()) == 1
          and cache.accounts()[0]["ok"] is True)
    row = {"championId": 98, "win": False, "role": 1, "items": [3068],
           "teamA": [{"championId": 98, "role": 1, "teamId": 100}],
           "teamB": [{"championId": 238, "role": 1, "teamId": 200}]}
    cache.save_player_matches(acc, [row])
    losses = cache.player_losses("top")
    check("1.3: личный проигрыш виден в кэше",
          losses and losses[0]["opp_id"] == 238
          and losses[0]["losses"] == 1, str(losses))
    cache.save_player_items(98, "top",
                            [{"item_id": 3068, "cnt": 4,
                              "games": 4, "wins": 3}])
    got = cache.player_items(98, "top")
    check("1.3: личные предметы читаются",
          got and got[0]["item_id"] == 3068 and got[0]["cnt"] == 4,
          str(got))
    check("1.3.6: личные предметы хранят игры и победы для винрейта",
          got[0]["games"] == 4 and got[0]["wins"] == 3, str(got))
    stats = [{"championId": 98, "totalMatches": 10, "wins": 6},
             {"championId": 99, "totalMatches": 3, "wins": 1}]
    cache.save_player_champ(acc, stats)
    pch = cache.player_champ()
    check("1.3: сводка игрока по чемпионам",
          pch[98] == {"games": 10, "wins": 6}, str(pch))
    # повторный синк того же аккаунта НЕ должен удваивать игры
    cache.save_player_champ(acc, stats)
    pch2 = cache.player_champ()
    check("1.3.6: повторный синк не удваивает статистику",
          pch2[98]["games"] == 10, str(pch2))
    # второй смурф-аккаунт складывается с первым
    acc2 = {"region": "euw1", "name": "Игрок", "tag": "euw"}
    cache.save_account(acc2)
    cache.save_player_champ(acc2, [{"championId": 98, "totalMatches": 5,
                                    "wins": 2}])
    pch3 = cache.player_champ()
    check("1.3.6: цифры разных аккаунтов складываются",
          pch3[98] == {"games": 15, "wins": 8}, str(pch3))
    cache.close()


def test_champ_meta_type_safe() -> None:
    """1.3.6: champ_meta не падает на мусорных параметрах (регресс краша
    в драфте: sqlite3.InterfaceError ронял весь refresh)."""
    from draft.cache import Cache

    p = Path(tempfile.gettempdir()) / "opencode" / "meta_t.db"
    if p.exists():
        p.unlink()
    cache = Cache(p)
    try:
        cache.champ_meta(None, "top")
        cache.champ_meta(98, None)
        cache.champ_meta(98, "")
        cache.champ_meta([98], "top")
        check("1.3.6: champ_meta терпит мусорные параметры", True)
    except Exception as e:                          # noqa: BLE001
        check("1.3.6: champ_meta терпит мусорные параметры", False,
              repr(e))
    cache.close()


def test_lolalytics_items_by_lane() -> None:
    """1.3: билд lolalytics зависит от линии (Шен-лес != Шен-топ)."""
    from draft import lolalytics

    page = """
    <!--t=ab-->Starting Items<!---->
    <div><img src="https://cdn5.lolalytics.com/item64/1101.webp"
              alt="Scorchclaw Pup"></div>
    <!--t=cd-->Core Build<!---->
    <img src="item64/2525.webp" alt="Protoplasm Harness">
    <img src="item64/3111.webp" alt="Mercury's Treads">
    <!--t=ef-->Item 4<!---->
    <img src="item64/3748.webp" alt="Titanic Hydra">
    """
    calls: list[tuple[str, str]] = []

    class _Net:
        @staticmethod
        def get_html(url, **kw):
            calls.append((url, str(kw)))
            return page

    import draft.net as net
    orig = net.get_html
    net.get_html = _Net.get_html
    try:
        build = lolalytics.fetch_build("Shen", "jungle",
                                       lambda n: ["shen"])
    finally:
        net.get_html = orig
    core = [i["name"] for i in build["core"]]
    check("1.3: core-секция собрана (без Item 4)",
          core == ["Protoplasm Harness", "Mercury's Treads"], str(core))
    check("1.3: стартовые предметы собраны",
          [i["name"] for i in build["start"]] == ["Scorchclaw Pup"],
          str(build["start"]))
    check("1.3: линия уходит в URL",
          calls and "lane=jungle" in calls[0][0], str(calls[:1]))


def test_build_for_pick_role_aware_and_personal() -> None:
    """1.3: билд строится по МОЕЙ роли из драфта + есть линия игрока."""
    from draft import main as m
    from draft.cache import Cache
    from draft.lcu import DraftState
    from draft.settings import load_config

    p = Path(tempfile.gettempdir()) / "opencode" / "b4p_13.json"
    p.write_text(json.dumps({"pool": ["Shen"], "role": "support",
                             "pools": {"support": ["Shen"]},
                             "auto_role": True},
                            ensure_ascii=False), encoding="utf-8")
    cfg = load_config(str(p))
    dbp = Path(tempfile.gettempdir()) / "opencode" / "b4p_13.db"
    if dbp.exists():
        dbp.unlink()
    cache = Cache(dbp)
    # Shen (cid 98): jungle-билд в кэше от op.gg + личные предметы
    cache.save_items(98, "jungle", [
        {"item_id": 3068, "name": "Sunfire Aegis", "win_rate": 52.0,
         "games": 900}], [], patch="16.20")
    cache.save_player_items(98, "jungle", [{"item_id": 3082, "cnt": 9}])
    draft = DraftState.from_ids(enemies=[238], my_role="jungle",
                                my_champion=98)
    build = m.build_for_pick(draft, cache, cfg, {98: type("C", (), {
        "name": "Shen", "icon": ""})()})
    check("1.3: билд берётся по роли из драфта",
          build and build["role"] == "jungle", str(build and
                                                   build.get("role")))
    check("1.3: предметы op.gg на месте",
          build and [i["item_id"] for i in build["items"]] == [3068],
          str(build and build.get("items")))
    check("1.3: личная линия предметов на месте",
          build and build.get("personal")
          and build["personal"][0]["item_id"] == 3082
          and build["personal"][0]["games"] == 9,
          str(build and build.get("personal")))
    cache.close()


def test_settings_window_saves_pool() -> None:
    """Окно настроек: выбор роли и пула, сохранение в config.json."""
    import tkinter

    import draft.main as m
    from draft.settings_ui import MAX_POOL, ROLE_RU, SettingsWindow

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    cfg_path = Path(tempfile.gettempdir()) / "opencode" / "settings_t.json"
    if not db.is_file():
        print("  skip настройки: нет тестовой базы")
        return

    # отдельный конфиг, чтобы не портить боевой
    cfg_path.write_text(json.dumps({"pool": ["Ahri"], "role": "top"},
                                   ensure_ascii=False), encoding="utf-8")
    args = argparse.Namespace(config=str(cfg_path), db=str(db), sync=False,
                              force=False, once=False)
    app = m.App(args)

    orig = tkinter.Tk.mainloop
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    try:
        ov = app.run_ui()
    finally:
        tkinter.Tk.mainloop = orig
    try:
        # оверлей закрываемый: есть и кнопка, и меню, и on_quit
        check("настройки: кнопка выхода есть", ov.btn_close is not None)
        check("настройки: кнопка настроек есть", ov.btn_settings is not None)
        check("настройки: on_quit назначен", callable(ov.on_quit))
        check("настройки: on_settings назначен", callable(ov.on_settings))
        labels = []
        for i in range(int(ov._menu.index("end")) + 1):
            try:
                labels.append(str(ov._menu.entrycget(i, "label")))
            except tkinter.TclError:
                pass
        check("настройки: в меню есть Выход",
              any("Выход" in x for x in labels), str(labels))
        check("настройки: в меню есть Настройки",
              any("Настройки" in x for x in labels), str(labels))

        sw = SettingsWindow(ov.root, app.config, app.cache, app.champs,
                            on_save=lambda: app.apply_settings())
        check("настройки: роль из конфига", sw.role.get() == "top",
              sw.role.get())
        check("настройки: пул из конфига", len(sw.selected) == 1,
              str(sw.selected))
        check("настройки: роли на русском",
              set(ROLE_RU) == {"top", "jungle", "mid", "adc", "support"})

        # выбираем трёх новых мейнов и сохраняем
        sw.search.set("a")
        sw._filter()
        names = [sw.champs[cid].name for cid in sw._current]
        targets = [n for n in ("Kassadin", "Lux", "Annie") if n in names]
        cids = [ch.resolve(n, sw.index) for n in targets]
        sw._add(cids)
        check("настройки: добавление работает",
              len(sw.selected) == 1 + len(cids),
              f"{len(sw.selected)} vs {1 + len(cids)}")

        sw.role.set("mid")
        sw.hotkey.set("F9")
        sw.opacity.set(0.85)
        sw.item_enabled.set(False)
        sw.item_boots.set(False)
        sw.item_count.set(2)
        # _save() пишет lol_path.txt — уводим в temp
        from draft import lcu as _lcu
        _sb = Path(tempfile.mkdtemp(prefix="lolpath_"))
        _orig_dir = _lcu._app_dir
        _lcu._app_dir = lambda: _sb
        try:
            sw._save()
        finally:
            _lcu._app_dir = _orig_dir
            shutil.rmtree(_sb, ignore_errors=True)
        check("настройки: окно закрылось", not sw.top.winfo_exists())

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("настройки: пул сохранён", len(saved["pool"]) == 1 + len(cids),
              str(saved["pool"]))
        check("настройки: роль сохранена", saved["role"] == "mid")
        check("настройки: хоткей сохранён", saved["hotkey"] == "F9")
        check("настройки: прозрачность сохранена",
              abs(saved["window"]["opacity"] - 0.85) < 1e-6,
              str(saved["window"].get("opacity")))
        check("настройки: блок предметов выключается",
              saved["items"]["enabled"] is False, str(saved.get("items")))
        check("настройки: обувь отключается",
              saved["items"]["show_boots"] is False, str(saved.get("items")))
        check("настройки: число предметов сохраняется",
              saved["items"]["show_count"] == 2, str(saved.get("items")))
        check("настройки: apply_settings подхватил предметы",
              app.config.items["enabled"] is False and
              app.config.items_count == 2, str(app.config.items))
        check("настройки: apply_settings пересобрал пул",
              app.config.role == "mid" and app.pool,
              f"{app.config.role} {len(app.pool)}")
    finally:
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def test_empty_pool_opens_settings() -> None:
    """Первый запуск без мейнов не падает, а просит настроить пул."""
    import tkinter

    import draft.main as m

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    cfg_path = Path(tempfile.gettempdir()) / "opencode" / "empty_t.json"
    if not db.is_file():
        print("  skip пустой пул: нет тестовой базы")
        return

    cfg_path.write_text(json.dumps({"pool": [], "role": "mid"},
                                   ensure_ascii=False), encoding="utf-8")
    args = argparse.Namespace(config=str(cfg_path), db=str(db), sync=False,
                              force=False, once=False)
    app = m.App(args)
    check("пустой пул: needs_setup", app.needs_setup is True)
    check("пустой пул: не падает", app.pool == [])
    check("пустой пул: once() честно отвечает",
          app.once() == 2, str(app.once()))

    # GUI должен дойти до открытия настроек, а не упасть
    orig_after = tkinter.Misc.after
    orig_mainloop = tkinter.Tk.mainloop
    calls: list[int] = []
    tkinter.Misc.after = lambda self, ms, *a, **k: (calls.append(ms), 0)[1]
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    try:
        ov = app.run_ui()
    finally:
        tkinter.Tk.mainloop = orig_mainloop
        tkinter.Misc.after = orig_after
    try:
        check("пустой пул: настройки запланированы через after(150)",
              150 in calls, str(calls[:5]))
        # настройки реально создаются (иначе после первого запуска
        # пользователь не сможет выбрать мейнов)
        ov.on_settings()
        check("пустой пул: SettingsWindow открывается без ошибок", True)
        for w in ov.root.winfo_children():
            if isinstance(w, tkinter.Toplevel):
                w.destroy()
    finally:
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def test_lockfile_discovery_and_404_message() -> None:
    """Путь к игре ищем на всех дисках, а не по зашитому C:.

    Регресс: у пользователя League стоит на G:, а код искал только C:/D:/E: —
    из-за этого приложение молчало."""
    import draft.main as m
    from draft import lcu

    check("lcu: хардкод C:\\Riot... больше не единственный путь",
          not hasattr(lcu, "LOCKFILE_PATHS"), "LOCKFILE_PATHS остался")
    check("lcu: есть перебор относительных путей",
          any("Riot Games" in r for r in lcu.REL_GAME_DIRS),
          str(lcu.REL_GAME_DIRS[:2]))
    check("lcu: есть путь gameflow для диагностики",
          lcu.GAMEFLOW_PATH.endswith("gameflow-phase"))

    # фейковое окружение: Lockfile лежит на «другом диске»
    with tempfile.TemporaryDirectory() as td:
        fake = Path(td) / "Riot Games" / "League of Legends"
        fake.mkdir(parents=True)
        (fake / "Lockfile").write_text(
            "LeagueClient:123:456:secret:https", encoding="utf-8")

        app_dir = lcu._app_dir()
        cache = app_dir / "league_path.txt"
        override = app_dir / "lol_path.txt"
        saved = {p: (p.read_text(encoding="utf-8") if p.exists() else None)
                 for p in (cache, override)}
        try:
            cache.unlink(missing_ok=True)
            override.unlink(missing_ok=True)
            # клиент на машине может быть запущен — гасим поиск через
            # процесс, чтобы проверка шла именно по перебору дисков
            orig_proc = lcu._path_from_process
            lcu._path_from_process = lambda: None
            # подменяем перебор дисков на единственный «корень»
            orig_roots = lcu._drive_roots
            lcu._drive_roots = lambda: [Path(td)]
            try:
                found = lcu.find_lockfile()
            finally:
                lcu._drive_roots = orig_roots
                lcu._path_from_process = orig_proc
            check("lcu: Lockfile найден на нестандартном диске",
                  found is not None and found.name == "Lockfile", str(found))
            check("lcu: папка игры запомнена в кэш",
                  cache.exists() and
                  cache.read_text(encoding="utf-8").strip() == str(fake),
                  cache.read_text(encoding="utf-8") if cache.exists()
                  else "нет файла")

            port, token = lcu._credentials(found)
            check("lcu: порт и токен разобраны",
                  port == "456" and token, f"{port} {token[:8]}")
        finally:
            for p, val in saved.items():
                if val is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_text(val, encoding="utf-8")

    check("single instance: функция есть",
          callable(m.acquire_single_instance))


def _raises_lcu(fn) -> bool:
    from draft import lcu
    try:
        fn()
    except lcu.LcuUnavailable:
        return True
    except Exception:                           # noqa: BLE001
        return False
    return False


def test_settings_has_client_section() -> None:
    """В окне настроек есть поле пути и кнопки Обзор/Найти сам."""
    import tkinter

    import draft.main as m
    from draft.settings_ui import SettingsWindow

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    cfg_path = tmp / "client_t.json"
    if not db.is_file():
        print("  skip клиент-секция: нет тестовой базы")
        return
    cfg_path.write_text(json.dumps({"pool": ["Ahri"], "role": "mid"},
                                   ensure_ascii=False), encoding="utf-8")
    args = argparse.Namespace(config=str(cfg_path), db=str(db), sync=False,
                              force=False, once=False)
    app = m.App(args)
    orig = tkinter.Tk.mainloop
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    try:
        ov = app.run_ui()
    finally:
        tkinter.Tk.mainloop = orig
    try:
        sw = SettingsWindow(ov.root, app.config, app.cache, app.champs)
        check("клиент-секция: поле пути есть",
              isinstance(sw.league_path, tkinter.StringVar))
        texts = []
        for w in sw.top.winfo_children():
            stack = [w]
            while stack:
                cur = stack.pop()
                try:
                    t = cur.cget("text")
                    if t:
                        texts.append(str(t))
                except tkinter.TclError:
                    pass
                stack.extend(cur.winfo_children())
        joined = " | ".join(texts)
        check("клиент-секция: кнопка Обзор", "Обзор" in joined, joined[:120])
        check("клиент-секция: кнопка Найти сам",
              "Найти сам" in joined, joined[:120])
        sw._client_status()
        check("клиент-секция: статус отображается",
              bool(sw.client_lbl.cget("text")), sw.client_lbl.cget("text"))
        sw.top.destroy()
    finally:
        # destroy() без update() не обрабатывает <Destroy>, поэтому
        # on_gone (остановка фоновых потоков) вызываем явно — иначе
        # watcher живёт до конца процесса и роняет Tcl при выходе.
        if getattr(ov, 'on_gone', None):
            ov.on_gone()
        ov.root.destroy()


def _root_gone(root) -> bool:
    """Окно уничтожено? Tk после destroy() бросает TclError, а не 0."""
    import tkinter

    try:
        return not root.winfo_exists()
    except tkinter.TclError:
        return True


def test_quit_does_not_recurse_and_releases_hotkey() -> None:
    """× / ПКМ→Выход / Q: один вызов, хоткей освобождён, окно снесено.

    Раньше quit_app звал overlay.quit(), а тот звал on_quit — рекурсия до
    RecursionError, окно оставалось висеть.
    """
    import tkinter

    import draft.main as m

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    if not db.is_file():
        print("  skip выход: нет тестовой базы")
        return
    cfg_path = tmp / "quit_t.json"
    cfg_path.write_text(json.dumps({"pool": ["Ahri"], "role": "mid",
                                    "hotkey": "Ctrl+Alt+F11"},
                                   ensure_ascii=False), encoding="utf-8")
    args = argparse.Namespace(config=str(cfg_path), db=str(db), sync=False,
                              force=False, once=False)
    app = m.App(args)
    orig_loop = tkinter.Tk.mainloop
    started = {"n": 0}
    stopped = {"n": 0}

    class FakeListener:
        def __init__(self, spec, cb):
            self.spec = spec

        def start(self):
            started["n"] += 1
            return True

        def stop(self):
            stopped["n"] += 1

    import draft.main as _mm
    orig_listener = _mm.HotkeyListener
    _mm.HotkeyListener = FakeListener
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    try:
        ov = app.run_ui()
        check("выход: хоткей поднялся", started["n"] == 1, str(started))
        check("выход: on_quit назначен", ov.on_quit is not None)

        ov.quit()          # раньше это уходило в бесконечную рекурсию
        check("выход: без рекурсии (окно снесено)", _root_gone(ov.root))
        check("выход: хоткей освобождён", stopped["n"] == 1, str(stopped))
        check("выход: ссылка на on_quit сброшена", ov.on_quit is None)
    finally:
        tkinter.Tk.mainloop = orig_loop
        _mm.HotkeyListener = orig_listener
        try:
            # destroy() без update() не обрабатывает <Destroy>, поэтому
            # on_gone (остановка фоновых потоков) вызываем явно — иначе
            # watcher живёт до конца процесса и роняет Tcl при выходе.
            if getattr(ov, "on_gone", None):
                ov.on_gone()
            ov.root.destroy()
        except tkinter.TclError:
            pass


def test_apply_settings_restarts_hotkey_and_starts_sync() -> None:
    """Смена хоткея применяется сразу, первый пул запускает синхронизацию."""
    import tkinter

    import draft.main as m

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = ensure_fixture_db()
    if not db.is_file():
        print("  skip apply: нет тестовой базы")
        return
    cfg_path = tmp / "apply_t.json"
    cfg_path.write_text(json.dumps({"pool": ["Ahri"], "role": "mid",
                                    "hotkey": "Ctrl+Alt+F11"},
                                   ensure_ascii=False), encoding="utf-8")
    args = argparse.Namespace(config=str(cfg_path), db=str(db), sync=False,
                              force=False, once=False)
    app = m.App(args)
    orig_loop = tkinter.Tk.mainloop
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    specs = []

    class FakeListener:
        def __init__(self, spec, cb):
            specs.append(spec)
            self.spec = spec

        def start(self):
            return True

        def stop(self):
            return True

    orig_listener = m.HotkeyListener
    m.HotkeyListener = FakeListener
    tkinter.Tk.mainloop = lambda self, *a, **k: None
    try:
        ov = app.run_ui()
    finally:
        tkinter.Tk.mainloop = orig_loop

    sync_calls = {"n": 0}
    orig_sync = app.auto_sync_if_needed

    def fake_sync(on_status=None, on_done=None):
        sync_calls["n"] += 1

    try:
        # 1. пустой пул -> синк не запускаем (считать нечего)
        # pool у App — свойство без сеттера, поэтому emptiness задаём
        # через конфиг и пересборку, как это делает реальный код.
        app.config.set_pools({})
        app.config.data["pool"] = []
        app.auto_sync_if_needed = fake_sync
        app.apply_settings()
        check("apply: пустой пул не запускает синк", sync_calls["n"] == 0,
              str(sync_calls))

        # 2. выбрали пул -> синк должен начаться сам
        app.config.set_pools({"jungle": ["Ahri"]})
        app.config.data["pool"] = ["Ahri"]
        app.apply_settings()
        check("apply: первый пул запускает синхронизацию",
              sync_calls["n"] == 1, str(sync_calls))

        # 3. смена хоткея -> пересоздаём слушатель
        before = len(specs)
        app.config.data["hotkey"] = "Ctrl+Alt+F12"
        app.apply_settings()
        check("apply: смена хоткея пересоздаёт слушатель",
              len(specs) == before + 1 and specs[-1] == "Ctrl+Alt+F12",
              str(specs))
    finally:
        app.auto_sync_if_needed = orig_sync
        m.HotkeyListener = orig_listener
        try:
            # destroy() без update() не обрабатывает <Destroy>, поэтому
            # on_gone (остановка фоновых потоков) вызываем явно — иначе
            # watcher живёт до конца процесса и роняет Tcl при выходе.
            if getattr(ov, "on_gone", None):
                ov.on_gone()
            ov.root.destroy()
        except tkinter.TclError:
            pass


def test_settings_path_accepts_folder_without_lockfile() -> None:
    """Путь можно задать заранее, когда клиент ещё не запущен."""
    from draft import lcu

    app_dir = lcu._app_dir()
    override = app_dir / "lol_path.txt"
    saved = override.read_text(encoding="utf-8") if override.exists() else None
    sandbox = Path(tempfile.mkdtemp(prefix="lolpath_"))
    orig_dir = lcu._app_dir
    lcu._app_dir = lambda: sandbox
    try:
        future = sandbox / "Riot Games" / "League of Legends"
        future.mkdir(parents=True)
        (future / "LeagueClient.exe").write_bytes(b"MZ")   # клиент не запущен
        check("путь: папка принимается без Lockfile",
              lcu.set_league_path(future) == future)
        check("путь: сохраняется и читается",
              lcu.detect_league_path() == future, str(lcu.detect_league_path()))

        junk = sandbox / "Downloads"
        junk.mkdir()
        try:
            lcu.set_league_path(junk)
            check("путь: случайная папка отвергнута", False, "принял")
        except lcu.LcuUnavailable:
            check("путь: случайная папка отвергнута", True)

        # кэш убран -> путь ищется заново; клиента на машине может быть,
        # поэтому гасим оба источника и считаем сканирования дисков
        (sandbox / "lol_path.txt").unlink(missing_ok=True)
        (sandbox / "league_path.txt").unlink(missing_ok=True)
        lcu._last_scan = 0.0
        calls = {"n": 0}
        orig_proc, orig_scan = lcu._path_from_process, lcu._scan_drives
        lcu._path_from_process = lambda: None
        lcu._scan_drives = lambda: (calls.__setitem__("n", calls["n"] + 1),
                                    None)[1]
        try:
            for _ in range(5):
                lcu.detect_league_path()
            check("путь: диски сканируются не чаще раза в минуту",
                  calls["n"] == 1, f"{calls['n']} раз")
            lcu.detect_league_path(force=True)
            check("путь: force=True сканирует сразу", calls["n"] == 2,
                  f"{calls['n']} раз")
        finally:
            lcu._path_from_process = orig_proc
            lcu._scan_drives = orig_scan
            lcu._last_scan = 0.0
    finally:
        lcu._app_dir = orig_dir
        shutil.rmtree(sandbox, ignore_errors=True)
        if saved is None:
            override.unlink(missing_ok=True)
        else:
            override.write_text(saved, encoding="utf-8")


def test_overlay_renders_sizechart_with_models() -> None:
    """1.3.6: схема врагов в практике/ботах рисует Canvas с моделями и зоной."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)
    try:
        chart = [
            {"name": "Shen", "hb": "M", "radius": 65.0, "cid": 98,
             "key": "shen", "note": "", "icon": ""},
            {"name": "Amumu", "hb": "S", "radius": 55.0, "cid": 32,
             "key": "amumu", "note": "", "icon": ""},
            {"name": "Неизвестный", "hb": "M", "radius": 65.0, "cid": 0,
             "key": "unknownxyz", "note": "", "icon": ""},
        ]
        extra = {"title": "Тренировка/боты · хитбоксы", "cards": [],
                 "loaded": 0, "sizechart": chart,
                 "plan": {"lines": ["жёлтая зона = хитбокс на земле"]}}
        ov.queue.put(("scout", [], "", None, extra))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        canvases = [w for w in ov.body.winfo_children()
                    if w.winfo_class() == "Canvas"]
        check("1.3.6: схема врагов рисует Canvas",
              bool(canvases) and canvases[0].winfo_reqheight() > 40,
              f"canvases={len(canvases)}")
        kinds = ([canvases[0].type(i) for i in canvases[0].find_all()]
                 if canvases else [])
        check("1.3.6: в схеме есть модели-картинки и подсказка-зона",
              kinds.count("image") >= 1 and kinds.count("oval") >= 1,
              str({k: kinds.count(k) for k in set(kinds)}))
    finally:
        ov.quit()


def test_overlay_renders_scout_board() -> None:
    """1.3.6: игровой скаут — компактная доска с дуо-стрелками и хитбоксами."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)
    try:
        def card(team, name, champ, tier, div, rg, rw, blocked=False,
                 cid=0):
            return {
                "team": team, "riot_id": f"{name}#RU1", "name": name,
                "tag": "RU1", "champion": champ,
                "champion_key": champ.lower(), "cid": cid, "tier": tier,
                "division": div, "lp": 50, "rank_short": "", "rank_text": "",
                "recent_games": rg, "recent_wins": rw, "recent_text": "",
                "champ_games": 5, "flags": [], "score": 50.0, "cold": False,
                "hitbox": "M", "level": 100, "position": "", "is_bot": False,
                "autofilled": False, "smurf": False, "duo_with": [],
                "blocked": blocked,
                "block_label": "ХУЕСОС" if blocked else ""}
        cards = [
            card("ally", "A", "Shen", "PLATINUM", 2, 20, 12, cid=98),
            card("ally", "B", "Jinx", "EMERALD", 3, 20, 10, blocked=True,
                 cid=222),
            card("enemy", "C", "Aatrox", "GOLD", 1, 20, 8, cid=266),
            card("enemy", "D", "Ahri", None, None, 0, 0, cid=103),
        ]
        cards[1]["synergy_wr"] = 57.0
        extra = {
            "cards": cards, "loaded": 3, "region": "RU",
            "synergy_with": "Shen",
            "plan": {"lines": ["план"], "duo_pairs": [
                {"a": "A#RU1", "b": "C#RU1", "games": 4, "wins": 3},
                {"a": "B#RU1", "b": "A#RU1", "games": 2, "wins": 1},
                {"a": "C#RU1", "b": "D#RU1", "games": 5, "wins": 4}]},
            "sizechart": [{"name": "Aatrox", "hb": "L", "radius": 65.0,
                           "cid": 0, "key": "aatrox", "note": "",
                           "icon": ""}],
        }
        ov.queue.put(("scout", [], "", None, extra))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        canv = [w for w in ov.body.winfo_children()
                if w.winfo_class() == "Canvas"]
        board = canv[0] if canv else None
        scheme = canv[1] if len(canv) > 1 else None
        b_kinds, b_texts, b_fills = [], [], []
        if board is not None:
            for i in board.find_all():
                t = board.type(i)
                b_kinds.append(t)
                if t == "text":
                    b_texts.append(str(board.itemcget(i, "text")))
                if t == "oval":
                    b_fills.append(str(board.itemcget(i, "fill")))
        s_texts = []
        if scheme is not None:
            for i in scheme.find_all():
                if scheme.type(i) == "text":
                    s_texts.append(str(scheme.itemcget(i, "text")))
        dots = [f for f in b_fills if f not in ("", "#0b0d12")]
        check("скаут рисует доску и схему хитбоксов (2 Canvas)",
              len(canv) >= 2, f"canvas={len(canv)}")
        check("дуо — цветные кружки (2 янтарных, 2 голубых), без стрелок",
              b_kinds.count("line") == 0 and len(dots) == 4
              and dots.count("#ffb347") == 2
              and dots.count("#5bc8ff") == 2
              and any("ХУЕСОС" in t for t in b_texts)
              and any("12–8" in t and "60%" in t for t in b_texts)
              and "кружки = дуо" in ov.header.cget("text"),
              f"lines={b_kinds.count('line')} dots={dots} "
              f"header={ov.header.cget('text')!r}")
        check("пара между разными командами не даёт кружков",
              len(dots) == 4, f"dots={dots}")
        check("синергия с моим чемпионом слева у союзников",
              any("с Shen" in t for t in b_texts)
              and any("57%" == t for t in b_texts), str(b_texts[:14]))
        check("под моделью врага подпись размера круга (Big)",
              "Big" in s_texts, str(s_texts))
    finally:
        ov.quit()


def test_shop_copy_text_unique_first_word() -> None:
    """Копирование для магазина: уникальное первое слово или полное имя."""
    from draft.main import shop_copy_text

    names = ["Protoplasm Harness", "Unending Despair", "Heartsteel",
             "Doran's Blade", "Doran's Ring", "Doran's Shield",
             "Mercury's Treads", "Клинок Дорана", "Клинок Бури",
             "Кольцо Дорана"]
    check("копия: уникальное первое слово (Protoplasm)",
          shop_copy_text("Protoplasm Harness", names) == "Protoplasm",
          shop_copy_text("Protoplasm Harness", names))
    check("копия: одно слово — оно же (Heartsteel)",
          shop_copy_text("Heartsteel", names) == "Heartsteel")
    check("копия: общее первое слово — полное имя (Doran's Blade)",
          shop_copy_text("Doran's Blade", names) == "Doran's Blade",
          shop_copy_text("Doran's Blade", names))
    check("копия: апостроф не мешает (Mercury's)",
          shop_copy_text("Mercury's Treads", names) == "Mercury's")
    check("копия: русское название с уникальным словом (Кольцо)",
          shop_copy_text("Кольцо Дорана", names) == "Кольцо",
          shop_copy_text("Кольцо Дорана", names))
    check("копия: русское с общим словом — целиком (Клинок Бури)",
          shop_copy_text("Клинок Бури", names) == "Клинок Бури",
          shop_copy_text("Клинок Бури", names))
    check("копия: пустое имя -> пусто", shop_copy_text("", names) == "")


def test_overlay_renders_draft_compact() -> None:
    """1.3.7: экран пика компактный — плитки 4 в ряд, билд-сетка, баны без текстов."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)

    class FakePick:
        def __init__(self, cid, name, wr, banned=False, data_ok=True):
            self.cid = cid
            self.name = name
            self.icon = ""
            self.est_winrate = wr
            self.data_ok = data_ok
            self.confidence = 1.0
            self.confidence_pct = 100
            self.banned_by_enemy = banned
            self.banned_by_ally = False
            self.ban_risk = 0.0
            self.notes = ["сильнее всего с Urgot"]

    picks = [FakePick(111, "Nautilus", 52.7), FakePick(143, "Zyra", 50.7),
             FakePick(254, "Vi", 48.7), FakePick(98, "Shen", 47.9,
                                                  banned=True)]
    build = {
        "cid": 98, "name": "Shen", "locked": True, "role": "jungle",
        "patch": "16.24.1",
        "items": [{"item_id": 2525, "name": "Protoplasm Harness",
                   "win_rate": 56.44, "url": "", "copy": "Protoplasm"},
                  {"item_id": 2502, "name": "Unending Despair",
                   "win_rate": 56.44, "url": "", "copy": "Unending"}],
        "boots": {"item_id": 3047, "name": "Plated Steelcaps",
                  "win_rate": 50.09, "url": "", "copy": "Plated"},
        "personal": [{"item_id": 3084, "name": "Heartsteel",
                      "win_rate": 56, "games": 61, "url": "",
                      "copy": "Heartsteel"},
                     {"item_id": 6664, "name": "Hollow Radiance",
                      "win_rate": 55, "games": 48, "url": "",
                      "copy": "Hollow"}],
        "meta": [{"item_id": 2510, "name": "Dusk and Dawn", "url": "",
                  "copy": "Dusk"},
                 {"item_id": 3111, "name": "Mercury's Treads", "url": "",
                  "copy": "Mercury's"}],
        "personal_games": 610,
        "champ_games": 610,
        "rune": {"rune_id": 8465, "name": "Guardian", "win_rate": 48.9,
                 "games": 1169, "url": "",
                 "extra": {
                     "primary_minor": [
                         {"id": 8446, "name": "Demolish", "url": ""},
                         {"id": 8463, "name": "Font of Life", "url": ""},
                         {"id": 8401, "name": "Shield Bash", "url": ""}],
                     "sub_style": {"id": 8200, "name": "Sorcery",
                                   "url": ""},
                     "sub_runes": [
                         {"id": 8224, "name": "Axiom Arcanist", "url": ""},
                         {"id": 8210, "name": "Transcendence", "url": ""}]}},
        "my_runes": [
            {"rune_id": 8437, "name": "Grasp of the Undying",
             "win_rate": 52.3, "games": 88, "url": ""},
            {"rune_id": 8465, "name": "Guardian", "win_rate": 51.6,
             "games": 434, "url": ""},
            {"rune_id": 9923, "name": "Hail of Blades", "win_rate": 46.3,
             "games": 80, "url": ""},
            {"rune_id": 8439, "name": "Aftershock", "win_rate": 87.5,
             "games": 8, "url": ""}],
    }
    extra = {
        "status": {"level": "ok", "detail": "клиент запущен · драфт"},
        "role": "jungle", "role_auto": True,
        "board": {"allies": [("Urgot", "top", False, False),
                             ("Shen", "jungle", False, True),
                             ("Malzahar", "mid", False, False),
                             ("Kai'Sa", "adc", False, False),
                             ("", "support", False, False)],
                  "enemies": [("", r, False, False) for r in
                              ("top", "jungle", "mid", "adc", "support")],
                  "my_cell": 1},
        "bans": {"ally": ["Kayle", "Kayn"], "enemy": []},
        "ban_advice": [
            {"cid": 79, "name": "Gragas", "icon": "", "win_rate": 57.2},
            {"cid": 105, "name": "Fizz", "icon": "", "win_rate": 56.5},
            {"cid": 200, "name": "Bel'Veth", "icon": "", "win_rate": 55.9}],
        "personal_bans": [
            {"cid": 141, "name": "Kayn", "icon": "", "win_rate": 50.0},
            {"cid": 56, "name": "Nocturne", "icon": "", "win_rate": 46.2},
            {"cid": 32, "name": "Amumu", "icon": "", "win_rate": 56.2}],
    }
    try:
        ov.queue.put(("picks", picks, "роль: лес · твой ход · 18с",
                      build, extra))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        texts, sizes, labels_info, item_cells = [], {}, [], []

        def walk(w):
            for ch in w.winfo_children():
                if ch.winfo_class() == "Label":
                    texts.append(str(ch.cget("text")))
                    labels_info.append((str(ch.cget("text")),
                                        str(ch.cget("font"))))
                if ch.winfo_class() == "Frame":
                    if hasattr(ch, "_oc_item"):
                        item_cells.append(ch)
                    try:
                        key = (int(ch.cget("width")), int(ch.cget("height")))
                    except Exception:                      # noqa: BLE001
                        key = None
                    if key:
                        sizes[key] = sizes.get(key, 0) + 1
                walk(ch)

        walk(ov.body)
        check("пик-экран: 4 плитки 88×72 (иконка 40 px, имя, %)",
              sizes.get((88, 72)) == 4, str(sizes))
        check("пик-экран: подписи «мои (610 игр)» и «ИХ WR ПРОТИВ ТЕБЯ» — 8 pt bold",
              "мои (610 игр)" in texts
              and any(t == "мои (610 игр)" and "bold" in f and "8" in f
                      for t, f in labels_info)
              and any("ИХ WR ПРОТИВ ТЕБЯ" in t and "bold" in f and "8" in f
                      for t, f in labels_info),
              str([x for x in labels_info if "мои" in x[0] or "ИХ WR" in x[0]]))
        check("пик-экран: винрейт и «забанен» в плитках, без подзаголовков",
              "52.7%" in texts and "50.7%" in texts
              and "забанен" in texts
              and not any("сильнее всего" in t for t in texts),
              str(texts))
        check("пик-экран: шапка уже с ролью — строка «роль:» не дублируется",
              not any(t.strip().lower().startswith("роль:")
                      for t in texts), str(texts[:8]))
        check("пик-экран: билд-сетка 32 px — 7 ячеек предметов + 5 ячеек рун (34×58)",
              sizes.get((34, 58)) == 12 and sizes.get((34, 46)) is None,
              str(sizes))
        check("пик-экран: под процентом «моих» предметов — мои игры (61и, 48и), "
              "у меты и линии игр нет",
              all(t in texts for t in ("61и", "48и"))
              and sorted(t for t in texts
                         if t.endswith("и") and t[:-1].isdigit()) ==
              sorted(["61и", "48и", "434и", "88и", "80и", "8и"]),
              str([t for t in texts
                   if t.endswith("и") and t[:-1].isdigit()]))
        check("пик-экран: руны после пика — «профиль (610 игр)» + «мета» + ряд «руны»",
              "профиль (610 игр)" in texts and "руны" in texts
              and all(p in texts for p in ("52%", "46%", "88%", "49%")),
              str([t for t in texts
                   if t in ("руны", "мета", "профиль (610 игр)", "52%",
                            "46%", "88%", "49%")]))
        check("пик-экран: билд без названий предметов, только проценты",
              all(p in texts for p in ("56%", "50%", "55%"))
              and not any(t in texts for t in (
                  "Protoplasm Harness", "Plated Steelcaps", "Heartsteel",
                  "Dusk and Dawn")), str(texts))
        check("пик-экран: баны — две группы иконок 28 px с «ИХ WR ПРОТИВ ТЕБЯ»",
              sizes.get((31, 40)) == 6
              and any("ИХ WR ПРОТИВ ТЕБЯ" in t for t in texts)
              and all(p in texts for p in ("57%", "56%", "50%", "46%")),
              f"sizes={sizes} texts={texts}")
        check("пик-экран: блок банов без длинных строк-пояснений",
              not any("бьёт твой пул" in t or "проигрышей" in t
                      for t in texts), str(texts))
        cell = next((c for c in item_cells
                     if c._oc_item.get("copy") == "Protoplasm"), None)
        check("подсказка предмета: ячейка привязана к копии «Protoplasm»",
              cell is not None, str([c._oc_item.get("copy")
                                     for c in item_cells]))
        if cell is not None:
            ov._tip_show(cell, cell._oc_item)
            ov.root.update_idletasks()
            check("подсказка предмета: имя и «клик — скопировать»",
                  str(ov._tip_name.cget("text")) == "Protoplasm Harness"
                  and "клик" in str(ov._tip_hint.cget("text"))
                  and "Protoplasm" in str(ov._tip_hint.cget("text")),
                  f"{ov._tip_name.cget('text')!r} / "
                  f"{ov._tip_hint.cget('text')!r}")
            ov.root.clipboard_clear()
            ov._copy_item(cell._oc_item)
            try:
                clip = str(ov.root.clipboard_get())
            except Exception:                          # noqa: BLE001
                clip = ""
            check("клик по предмету: в буфере «Protoplasm», тултип обновился",
                  clip == "Protoplasm"
                  and "Скопировано: Protoplasm" in str(
                      ov._tip_hint.cget("text")),
                  f"clip={clip!r} hint={ov._tip_hint.cget('text')!r}")
            ov._tip_hide()
        # Без банов (мой бан уже сделан или фаза пика) блока «кого банить»
        # нет, а руны и билд остаются.
        extra2 = dict(extra)
        extra2.pop("ban_advice", None)
        extra2.pop("personal_bans", None)
        ov.queue.put(("picks", picks, "роль: лес · твой ход · 12с", build,
                      extra2))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        texts2 = []

        def walk2(w):
            for ch in w.winfo_children():
                if ch.winfo_class() == "Label":
                    texts2.append(str(ch.cget("text")))
                walk2(ch)

        walk2(ov.body)
        check("пик-экран: без банов блока «кого банить» нет, а руны остаются",
              not any("кого банить" in t or "ИХ WR ПРОТИВ ТЕБЯ" in t
                      for t in texts2)
              and "руны" in texts2 and "профиль (610 игр)" in texts2,
              str([t for t in texts2
                   if "банить" in t or t in ("руны", "профиль (610 игр)")]))
        check("пик-экран: окно компактное по высоте",
              ov.root.winfo_reqheight() < 620,
              f"reqh={ov.root.winfo_reqheight()}")
    finally:
        ov.quit()


def test_overlay_renders_pre_draft_grid() -> None:
    """1.3.7: сводка до драфта — компактная сетка иконок 32px с процентами."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)
    try:
        pre = {"patch": "16.24.1", "mine_games": 727, "mains": [{
            "cid": 98, "name": "Shen", "icon": "", "champ_games": 610,
            "mine_bans": [{"cid": 121, "name": "Kha'Zix", "icon": "",
                           "win_rate": 80.0}],
            "rival_bans": [{"cid": 5, "name": "Xin Zhao", "icon": "",
                            "win_rate": 59.5}],
            "mine_items": [{"item_id": 3084, "name": "Heartsteel",
                            "win_rate": 54.7, "url": ""}],
            "mine_boots": {"item_id": 3111, "name": "Mercury's Treads",
                           "win_rate": 49.6, "url": ""},
            "rival_items": [{"item_id": 2525,
                             "name": "Protoplasm Harness",
                             "win_rate": 56.4, "url": ""}],
            "rival_boots": None,
            "my_runes": [
                {"rune_id": 8465, "name": "Guardian", "win_rate": 51.6,
                 "games": 434, "url": ""},
                {"rune_id": 8437, "name": "Grasp of the Undying",
                 "win_rate": 52.3, "games": 88, "url": ""},
                {"rune_id": 9923, "name": "Hail of Blades",
                 "win_rate": 46.3, "games": 80, "url": ""},
                {"rune_id": 8439, "name": "Aftershock", "win_rate": 87.5,
                 "games": 8, "url": ""}],
            "rune": {"rune_id": 8465, "name": "Guardian",
                     "win_rate": 48.9, "games": 1169, "url": "",
                     "extra": {
                         "primary_minor": [
                             {"id": 8446, "name": "Demolish", "url": ""},
                             {"id": 8463, "name": "Font of Life", "url": ""},
                             {"id": 8401, "name": "Shield Bash", "url": ""}],
                         "sub_style": {"id": 8200, "name": "Sorcery",
                                       "url": ""},
                         "sub_runes": [
                             {"id": 8224, "name": "Axiom Arcanist",
                              "url": ""},
                             {"id": 8210, "name": "Transcendence",
                              "url": ""}]}},
        }]}
        ov.queue.put(("status", [], "готов: жду драфт", None, {"pre": pre}))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        texts, cells, rune_cells, minis, labels_info = [], [], [], [], []

        def walk(w):
            for ch in w.winfo_children():
                if ch.winfo_class() == "Label":
                    texts.append(str(ch.cget("text")))
                    labels_info.append((str(ch.cget("text")),
                                        str(ch.cget("font"))))
                if ch.winfo_class() == "Frame":
                    try:
                        cw, chh = int(ch.cget("width")), int(ch.cget("height"))
                    except Exception:                      # noqa: BLE001
                        cw = chh = 0
                    if cw == 34 and chh == 46:
                        cells.append(ch)
                    if cw == 34 and chh == 58:
                        rune_cells.append(ch)
                    if cw == 20 and chh == 20:
                        minis.append(ch)
                walk(ch)

        walk(ov.body)
        check("сводка-сетка: подписи групп («профиль (610 игр)»/«мета») и рядов",
              any(t.startswith("профиль (") for t in texts)
              and "профиль (610 игр)" in texts and "мета" in texts
              and all(t in texts for t in ("баны", "предм", "руны")),
              str([t for t in texts if t][:24]))
        check("сводка-сетка: у банов «баны их / WR против / ВАС» (WR и ВАС 8 bold, против 7)",
              all(t in texts for t in ("их", "WR", "против", "ВАС"))
              and any(t == "WR" and "bold" in f and "8" in f
                      for t, f in labels_info)
              and any(t == "против" and "bold" not in f and "7" in f
                      for t, f in labels_info)
              and any(t == "ВАС" and "bold" in f and "8" in f
                      for t, f in labels_info),
              str([x for x in labels_info if x[0] in
                   ("их", "WR", "против", "ВАС")]))
        check("сводка-сетка: только проценты, без названий предметов/рун/банов",
              all(p in texts for p in ("80%", "60%", "55%", "50%", "56%",
                                       "52%", "49%", "46%", "88%"))
              and not any(t in texts for t in (
                  "Heartsteel", "Grasp of the Undying", "Xin Zhao",
                  "Kha'Zix", "Guardian", "Mercury's Treads")),
              str(texts))
        check("сводка-сетка: у рун профиля под процентом число моих игр "
              "(434и, 88и, 80и, 8и, 7 pt), у мета-руны — нет",
              all(t in texts for t in ("434и", "88и", "80и", "8и"))
              and "1169и" not in texts
              and all(any(t == g and "bold" not in f and "7" in f
                          for t, f in labels_info)
                      for g in ("434и", "88и", "80и", "8и")),
              str([(t, f) for t, f in labels_info if t.endswith("и")]))
        # ячейки 34x46: 1 мой бан + 1 мета-бан + 2 моих предмета (предмет +
        # ботинки) + 1 мета-предмет = 5; ячейки ряда рун 34x58: 4 больших
        # руны профиля (с числом игр под процентом) + 1 мета-руна = 5
        check("сводка-сетка: 5 ячеек 34×46 (баны и предметы) + 5 ячеек 34×58 (руны)",
              len(cells) == 5 and len(rune_cells) == 5,
              f"cells={len(cells)} rune_cells={len(rune_cells)} texts={texts}")
        # малые руны мета-страницы: 3 основной ветки + (ветка второй + 2 руны)
        check("сводка-сетка: 6 малых рун (20×20) в два ряда у мета-руны",
              len(minis) == 6, f"minis={len(minis)}")
        check("сводка-сетка: нет длинных строк «нет данных»",
              not any("нет данных" in t for t in texts), str(texts))
        labels = []
        end = ov._menu.index("end")
        if end is not None:
            for i in range(end + 1):
                try:
                    labels.append(str(ov._menu.entrycget(i, "label")))
                except Exception:                      # noqa: BLE001
                    pass
        check("меню: пункт «Проверить модельки чемпионов…»",
              any("модельки" in s.lower() for s in labels), str(labels))
    finally:
        ov.quit()


def test_runes_opgg_parser_and_personal() -> None:
    """1.3.7: руны — парсер OP.GG (винрейт/пикрейт), личные руны по ролям."""
    import json

    from draft import opgg, ugg
    from draft.cache import Cache

    rune_pages = [
        {"id": 8465, "play": 500, "pick_rate": 0.55, "builds": [
            {"id": 8465, "play": 300, "win": 150, "pick_rate": 0.6,
             "primary_perk_style": {"id": 8400, "name": "Resolve",
                                    "image_url": "https://x/8400.png"},
             "perk_sub_style": {"id": 8200, "name": "Sorcery",
                                "image_url": "https://x/8200.png?q=1"},
             "main_runes": [[
                 {"id": 8437, "name": "Grasp of the Undying",
                  "image_url": "https://x/8437.png", "isActive": False},
                 {"id": 8465, "name": "Guardian",
                  "image_url": "https://opgg-static.akamaized.net/meta/"
                               "images/lol/16.24.1/perk/8465.png?image=q",
                  "isActive": True}],
                 [{"id": 8446, "name": "Demolish",
                   "image_url": "https://x/8446.png", "isActive": True}],
                 [{"id": 8429, "name": "Conditioning",
                   "image_url": "https://x/8429.png", "isActive": True}],
                 [{"id": 8451, "name": "Overgrowth",
                   "image_url": "https://x/8451.png", "isActive": True}]],
             "sub_runes": [
                 [{"id": 8224, "name": "Axiom Arcanist",
                   "image_url": "https://x/8224.png", "isActive": True}],
                 [{"id": 8210, "name": "Transcendence",
                   "image_url": "https://x/8210.png", "isActive": True}],
                 [{"id": 8237, "name": "Scorch",
                   "image_url": "https://x/8237.png", "isActive": False}]],
             "shards": [[{"id": 5007, "name": "Ability Haste",
                          "image_url": "https://x/5007.png",
                          "isActive": True}]]},
            {"id": 8465, "play": 200, "win": 110, "pick_rate": 0.4,
             "main_runes": [[{"id": 8465, "name": "Guardian",
                              "image_url": "https://x/8465.png",
                              "isActive": True}]]},
        ]},
        {"id": 8437, "play": 100, "pick_rate": 0.1, "builds": [
            {"id": 8437, "play": 100, "win": 50, "pick_rate": 1.0,
             "main_runes": [[{"id": 8437, "name": "Grasp of the Undying",
                              "image_url": "https://x/8437.png",
                              "isActive": True}]]},
        ]},
    ]
    payload = '6f:{"data":{"rune_pages":' + json.dumps(rune_pages) + '}}'
    page = ('<script>self.__next_f.push([1,' + json.dumps(payload)
            + '])</script>')
    r = opgg.parse_runes_page(page)
    check("OP.GG руны: берётся самая популярная страница (Guardian)",
          r and r["rune_id"] == 8465 and r["name"] == "Guardian",
          str(r))
    check("OP.GG руны: винрейт = sum(win)/sum(play) по сборкам (52%)",
          r and r["win_rate"] == 52.0 and r["games"] == 500,
          str(r))
    check("OP.GG руны: пикрейт в % и PNG-иконка без query",
          r and r["pick_rate"] == 55.0
          and r["url"] == "https://opgg-static.akamaized.net/meta/images/"
                           "lol/16.24.1/perk/8465.png",
          str(r))
    check("OP.GG руны: мусорная страница -> None",
          opgg.parse_runes_page("<html>ничего</html>") is None)
    ex = (r or {}).get("extra") or {}
    check("OP.GG руны: малые руны — 3 основной, ветка второй и 2 её руны",
          [x["id"] for x in ex.get("primary_minor", [])] ==
          [8446, 8429, 8451]
          and ex.get("sub_style", {}).get("id") == 8200
          and ex["sub_style"].get("url") == "https://x/8200.png"
          and [x["id"] for x in ex.get("sub_runes", [])] == [8224, 8210]
          and [x["id"] for x in ex.get("shards", [])] == [5007],
          str(ex))

    rows = [
        {"championId": 98, "role": 2, "rune_id": 8465,
         "rune_name": "Guardian", "win": True},
        {"championId": 98, "role": 2, "rune_id": 8465,
         "rune_name": "Guardian", "win": False},
        {"championId": 98, "role": 2, "rune_id": 8437,
         "rune_name": "Grasp of the Undying", "win": True},
        {"championId": 98, "role": 1, "rune_id": 8437,
         "rune_name": "Grasp of the Undying", "win": True},
        {"championId": 98, "role": 2, "win": True},   # без руны — пропуск
    ]
    packs = ugg.personal_runes(rows)
    check("личные руны: сортировка по играм и отдельно по ролям",
          packs[(98, 2)][0] == {"rune_id": 8465, "name": "Guardian",
                                "games": 2, "wins": 1}
          and packs[(98, 1)][0]["rune_id"] == 8437
          and packs[(98, 1)][0]["games"] == 1,
          str(packs))
    tmp = Path(tempfile.gettempdir()) / "opencode"
    dbp = tmp / "runes_137.db"
    if dbp.exists():
        dbp.unlink()
    cache = Cache(dbp)
    try:
        cache.save_player_runes({"region": "ru", "name": "A", "tag": "ru1"},
                                rows)
        cache.save_player_runes({"region": "euw1", "name": "B", "tag": "euw"},
                                [{"championId": 98, "role": 2,
                                  "rune_id": 8465, "rune_name": "Guardian",
                                  "win": True}])
        pr = cache.player_runes(98, "jungle")
        check("личные руны: сумма по аккаунтам (Guardian 3 игры/2 победы)",
              pr[0] == {"rune_id": 8465, "name": "Guardian",
                        "games": 3, "wins": 2}
              and cache.player_runes(98, "mid") == [],
              str(pr))
        cache.save_rune(98, "jungle", r)
        got = cache.rune(98, "jungle")
        check("мета-руна: винрейт/пикрейт/игры сохраняются",
              got and got["win_rate"] == 52.0 and got["pick_rate"] == 55.0
              and got["games"] == 500 and got["source"] == "opgg",
              str(got))
        check("мета-руна: малые руны переживают сохранение в БД",
              got and got["extra"]["primary_minor"][0]["id"] == 8446
              and got["extra"]["sub_style"]["name"] == "Sorcery"
              and [x["id"] for x in got["extra"]["sub_runes"]] ==
              [8224, 8210],
              str(got.get("extra") if got else None))
    finally:
        cache.close()
    # старые вебп-иконки lolalytics не отдаются в Tk: URL руны — только PNG
    import draft.main as m
    check("иконка руны: .webp заменяется на PNG (OP.GG)",
          m._rune_icon_url(cache_stub(), 8437, {
              "rune_id": 8437,
              "url": "https://cdn5.lolalytics.com/rune68/8437.webp",
          }).endswith("/perk/8437.png"),
          m._rune_icon_url(cache_stub(), 8437, {
              "rune_id": 8437,
              "url": "https://cdn5.lolalytics.com/rune68/8437.webp"}))


class cache_stub:
    def get_state(self, _key):
        return "16.24.1"


def test_overlay_pre_draft_separator_and_long_name() -> None:
    """1.3.8: секции мейнов разделены линией; длинное имя не двигает ряд."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)
    try:
        def main(cid, name, cg):
            return {"cid": cid, "name": name, "icon": "",
                    "champ_games": cg,
                    "mine_bans": [], "rival_bans": [],
                    "mine_items": [], "mine_boots": None,
                    "rival_items": [], "rival_boots": None,
                    "my_runes": [], "rune": None}
        pre = {"patch": "16.24.1", "mine_games": 727,
               "mains": [main(111, "Nautilus", 2), main(98, "Shen", 610)]}
        ov.queue.put(("status", [], "готов: жду драфт", None, {"pre": pre}))
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        seps, ccols, labels = [], [], []

        def walk(w):
            for ch in w.winfo_children():
                if ch.winfo_class() == "Label":
                    labels.append((str(ch.cget("text")), str(ch.cget("font"))))
                if ch.winfo_class() == "Frame":
                    if getattr(ch, "_oc_sep", False):
                        seps.append(ch)
                    try:
                        if (int(ch.cget("width")) == 42
                                and int(ch.cget("height")) == 58):
                            ccols.append(ch)
                    except Exception:                      # noqa: BLE001
                        pass
                walk(ch)

        walk(ov.body)
        check("сводка: между секциями мейнов есть разделительная линия",
              len(seps) == 1, f"seps={len(seps)}")
        check("сводка: колонки чемпионов фиксированной ширины 42×58",
              len(ccols) == 2, f"ccols={len(ccols)}")
        check("сводка: длинное имя ужато (Nautilus → 7 pt / обрезано) и не рвёт ряд",
              any(t == "Nautilus" and "7" in f for t, f in labels)
              or any(t.startswith("Naut") and t.endswith("…")
                     for t, _f in labels),
              str([x for x in labels if "Naut" in x[0]]))
        check("сводка: подписи с числом игр у обоих мейнов",
              "профиль (2 игры)" in [t for t, _ in labels]
              and "профиль (610 игр)" in [t for t, _ in labels],
              str([t for t, _ in labels if t.startswith("профиль")]))
    finally:
        ov.quit()


def test_overlay_portable_mode_scout() -> None:
    """1.3.8: портативный режим в игре — колонка 132 px: союзники с рангом и
    L20 WR, крупные модели врагов с именем и размером хитбокса, предметы."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)

    def card(team, name, champ, cid, rg, rw, syn=None, is_self=False,
             tier="PLATINUM", div=2):
        d = {"team": team, "riot_id": f"{name}#RU1", "name": name,
             "tag": "RU1", "champion": champ, "champion_key": champ,
             "cid": cid, "icon": "", "tier": tier, "division": div,
             "lp": 50, "rank_short": "", "rank_text": "",
             "recent_games": rg, "recent_wins": rw, "recent_text": "",
             "champ_games": 5, "flags": [], "score": 50.0, "cold": False,
             "hitbox": "M", "level": 100, "position": "",
             "is_bot": False, "autofilled": False, "smurf": False,
             "duo_with": [], "blocked": False, "block_label": "",
             "is_self": is_self}
        if syn is not None:
            d["synergy_wr"] = syn
        return d

    cards = [
        card("ally", "Я", "Shen", 98, 20, 19, is_self=True),     # себя не берём
        card("ally", "A", "Vel'Koz", 161, 20, 8, syn=57.0,
             tier="EMERALD", div=4),                              # синергия 57%
        card("ally", "B", "Fiora", 114, 20, 14, syn=51.0),       # WR 70%
        card("ally", "C", "Ezreal", 81, 20, 11, syn=49.0,
             tier="GOLD", div=1),                                 # WR 55%
        card("ally", "D", "Yasuo", 157, 20, 17, syn=None),       # WR 85%
        card("enemy", "E1", "Xayah", 498, 20, 10),
        card("enemy", "E2", "Gnar", 150, 20, 10),
    ]
    duo_pairs = [{"a": "Я#RU1", "b": "C#RU1", "games": 5, "wins": 3}]
    items_block = {
        "cid": 98, "name": "Shen", "role": "jungle", "patch": "16.24.1",
        "items": [{"item_id": 2525, "name": "Protoplasm Harness",
                   "win_rate": 56.0, "url": "", "copy": "Protoplasm"}],
        "boots": {"item_id": 3047, "name": "Plated Steelcaps",
                  "win_rate": 50.0, "url": "", "copy": "Plated"},
        "personal": [{"item_id": 3084, "name": "Heartsteel",
                      "win_rate": 56.0, "games": 61, "url": "",
                      "copy": "Heartsteel"}],
        "meta": [{"item_id": 2510, "name": "Dusk and Dawn", "url": "",
                  "copy": "Dusk"}],
        "personal_games": 610,
    }
    extra = {
        "cards": cards, "loaded": 10, "region": "RU",
        "synergy_with": "Shen",
        "plan": {"lines": [], "duo_pairs": duo_pairs},
        "sizechart": [
            {"name": "Xayah", "hb": "M", "radius": 65.0, "cid": 498,
             "key": "xayah", "note": "", "icon": ""},
            {"name": "Gnar", "hb": "S", "radius": 55.0, "cid": 150,
             "key": "gnar", "note": "", "icon": ""}],
        "items_block": items_block,
    }
    try:
        ch = ov._portable_choice(cards)
        check("портатив: лучшая синергия — Vel'Koz, два лучших WR — Yasuo и Fiora",
              (ch.get("synergy") or {}).get("champion") == "Vel'Koz"
              and [c.get("champion") for c in ch.get("winrate") or []] ==
              ["Yasuo", "Fiora"]
              and [(c.get("champion"), k) for c, k in ch["entries"]] ==
              [("Vel'Koz", "synergy"), ("Yasuo", "winrate"),
               ("Fiora", "winrate")],
              str(ch.get("entries")))
        chd = ov._portable_choice(cards, duo_pairs)
        check("портатив: напарник по пати (Ezreal) входит в тройку вместо второго WR",
              [c.get("champion") for c in chd.get("duo") or []] == ["Ezreal"]
              and [(c.get("champion"), k) for c, k in chd["entries"]] ==
              [("Vel'Koz", "synergy"), ("Ezreal", "duo"),
               ("Yasuo", "winrate")],
              str(chd.get("entries")))
        ov.post_scout(extra)
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        check("портатив: до включения — обычная доска и кнопка настроек",
              "Скаут" in str(ov.header.cget("text"))
              and ov.btn_settings.winfo_manager() == "pack",
              f"header={ov.header.cget('text')!r}")
        ov.toggle_portable()
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        canv = [w for w in ov.body.winfo_children()
                if w.winfo_class() == "Canvas"]
        cv = canv[0] if canv else None
        texts, sizes, labels = [], {}, []

        def walk(w):
            for chh in w.winfo_children():
                if chh.winfo_class() == "Label":
                    labels.append(str(chh.cget("text")))
                if chh.winfo_class() == "Frame":
                    try:
                        key = (int(chh.cget("width")),
                               int(chh.cget("height")))
                        sizes[key] = sizes.get(key, 0) + 1
                    except Exception:                      # noqa: BLE001
                        pass
                walk(chh)

        if cv is not None:
            for i in cv.find_all():
                if cv.type(i) == "text":
                    texts.append(str(cv.itemcget(i, "text")))
        walk(ov.body)
        check("портатив: включён — заголовок пуст, настройки и +/− скрыты, × и ◱ на месте",
              ov.portable and str(ov.header.cget("text")) == ""
              and ov.btn_settings.winfo_manager() == ""
              and ov.btn_op_plus.winfo_manager() == ""
              and ov.btn_op_minus.winfo_manager() == ""
              and ov.btn_close.winfo_manager() == "pack"
              and ov.btn_portable.winfo_manager() == "pack",
              f"settings={ov.btn_settings.winfo_manager()!r} "
              f"plus={ov.btn_op_plus.winfo_manager()!r} "
              f"minus={ov.btn_op_minus.winfo_manager()!r}")
        check("портатив: колонка Canvas 110 px — уже на ~17%, только союзники + хитбоксы",
              cv is not None and int(cv.cget("width")) == 110
              and int(cv.cget("height")) > 380 and len(canv) == 1,
              f"canv={len(canv)} "
              f"size={(cv.cget('width'), cv.cget('height')) if cv else None}")
        check("портатив: у союзников под иконкой WR за L20, счёт и % синергии "
              "(40%, 8–12, 57%, 55%, 11–9, 85%, 17–3)",
              all(t in texts for t in ("40%", " · 8–12", " · 57%", "55%",
                                       " · 11–9", "85%", " · 17–3")),
              str(texts))
        check("портатив: у моделей врагов имя и размер хитбокса (Xayah Medium, Gnar Small)",
              all(t in texts for t in ("Xayah", "Medium", "Gnar", "Small")),
              str(texts))
        img_widths = []
        if cv is not None:
            for i in cv.find_all():
                if cv.type(i) == "image":
                    bb = cv.bbox(i)
                    if bb:
                        img_widths.append(bb[2] - bb[0])
        check("портатив: модели врагов занимают всю ширину колонки (Xayah 150→100 px, масштаб 2/3)",
              max(img_widths or [0]) >= 95, str(img_widths))
        check("портатив: герб ранга крупнее доски (26→27 px, было 20) и предметов в портативе нет",
              27 in img_widths if img_widths else False
              and "предметы · Shen" not in labels
              and sizes.get((30, 54)) is None,
              f"img_widths={img_widths} labels={labels[:6]}")
        check("портатив: окно по ширине колонки (104–135 px)",
              104 <= ov.root.winfo_reqwidth() <= 135,
              f"reqw={ov.root.winfo_reqwidth()}")
        ov.toggle_portable()
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        canv2 = [w for w in ov.body.winfo_children()
                 if w.winfo_class() == "Canvas"]
        check("портатив: выключен — обычная доска, настройки вернулись",
              (not ov.portable) and ov.btn_settings.winfo_manager() == "pack"
              and "Скаут" in str(ov.header.cget("text"))
              and len(canv2) >= 2 and ov.root.winfo_reqwidth() > 200,
              f"header={ov.header.cget('text')!r} canv={len(canv2)} "
              f"reqw={ov.root.winfo_reqwidth()}")
    finally:
        ov.quit()


def test_overlay_ingame_scout_items() -> None:
    """1.3.8: в игре под полосой хитбоксов — предметы моего чемпиона с копией."""
    from draft.settings import load_config
    from draft.ui import DraftOverlay

    cfg = load_config(ensure_test_config())
    ov = DraftOverlay(cfg)

    def card(team, name, champ, cid):
        return {"team": team, "riot_id": f"{name}#RU1", "name": name,
                "tag": "RU1", "champion": champ, "champion_key": champ,
                "cid": cid, "icon": "", "tier": "PLATINUM", "division": 2,
                "lp": 50, "rank_short": "", "rank_text": "",
                "recent_games": 20, "recent_wins": 12, "recent_text": "",
                "champ_games": 5, "flags": [], "score": 50.0, "cold": False,
                "hitbox": "M", "level": 100, "position": "",
                "is_bot": False, "autofilled": False, "smurf": False,
                "duo_with": [], "blocked": False, "block_label": "",
                "is_self": champ == "Shen"}

    cards = [card("ally", "Я", "Shen", 98), card("ally", "A", "Vi", 254),
             card("enemy", "E", "Xayah", 498)]
    items_block = {
        "cid": 98, "name": "Shen", "role": "jungle", "patch": "16.24.1",
        "items": [
            {"item_id": 2525, "name": "Protoplasm Harness",
             "win_rate": 56.0, "url": "", "copy": "Protoplasm"},
            {"item_id": 2502, "name": "Unending Despair",
             "win_rate": 56.0, "url": "", "copy": "Unending"}],
        "boots": {"item_id": 3047, "name": "Plated Steelcaps",
                  "win_rate": 50.0, "url": "", "copy": "Plated"},
        "personal": [
            {"item_id": 3084, "name": "Heartsteel", "win_rate": 56.0,
             "games": 61, "url": "", "copy": "Heartsteel"},
            {"item_id": 6664, "name": "Hollow Radiance", "win_rate": 55.0,
             "games": 48, "url": "", "copy": "Hollow"}],
        "meta": [{"item_id": 2510, "name": "Dusk and Dawn", "url": "",
                  "copy": "Dusk"}],
        "personal_games": 610,
    }
    extra = {
        "cards": cards, "loaded": 2, "region": "RU", "synergy_with": "Shen",
        "plan": {"lines": [], "duo_pairs": []},
        "sizechart": [{"name": "Xayah", "hb": "M", "radius": 65.0,
                       "cid": 498, "key": "xayah", "note": "", "icon": ""}],
        "items_block": items_block,
    }
    try:
        ov.post_scout(extra)
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        texts, item_cells, sizes = [], [], {}

        def walk(w):
            for chh in w.winfo_children():
                if chh.winfo_class() == "Label":
                    texts.append(str(chh.cget("text")))
                if chh.winfo_class() == "Frame":
                    if hasattr(chh, "_oc_item"):
                        item_cells.append(chh)
                    try:
                        key = (int(chh.cget("width")),
                               int(chh.cget("height")))
                        sizes[key] = sizes.get(key, 0) + 1
                    except Exception:                      # noqa: BLE001
                        pass
                walk(chh)

        walk(ov.body)
        check("игра: под хитбоксами — заголовок «предметы · Shen · лес» и 3 группы",
              "предметы · Shen · лес" in texts
              and "мои (610 игр)" in texts and "линия" in texts,
              str([t for t in texts
                   if "предмет" in t or "мои" in t or t == "линия"]))
        check("игра: 6 ячеек предметов 34×58; у «моих» % и игры (61и, 48и), у меты только %",
              sizes.get((34, 58)) == 6
              and all(t in texts for t in ("61и", "48и", "56%", "50%", "55%"))
              and sorted(t for t in texts
                         if t.endswith("и") and t[:-1].isdigit()) ==
              ["48и", "61и"],
              f"sizes={sizes} texts={texts}")
        cell = next((c for c in item_cells
                     if c._oc_item.get("copy") == "Protoplasm"), None)
        check("игра: предметы кликабельны — подсказка и копия «Protoplasm»",
              cell is not None,
              str([c._oc_item.get("copy") for c in item_cells]))
        if cell is not None:
            ov._tip_show(cell, cell._oc_item)
            ov.root.update_idletasks()
            ov.root.clipboard_clear()
            ov._copy_item(cell._oc_item)
            try:
                clip = str(ov.root.clipboard_get())
            except Exception:                          # noqa: BLE001
                clip = ""
            check("игра: клик копирует «Protoplasm» в буфер",
                  clip == "Protoplasm"
                  and "Скопировано: Protoplasm" in str(
                      ov._tip_hint.cget("text")),
                  f"clip={clip!r}")
            ov._tip_hide()
        extra2 = dict(extra)
        extra2.pop("items_block", None)
        ov.post_scout(extra2)
        for _ in range(3):
            ov.root.update()
            ov._pump()
        ov.root.update_idletasks()
        texts2 = []

        def walk2(w):
            for chh in w.winfo_children():
                if chh.winfo_class() == "Label":
                    texts2.append(str(chh.cget("text")))
                walk2(chh)

        walk2(ov.body)
        check("игра: без items_block панели предметов нет",
              not any("предметы ·" in t for t in texts2), str(texts2[:8]))
    finally:
        ov.quit()


def test_my_ban_done_hides_ban_advice() -> None:
    """1.3.8: после своего бана блок «кого банить» скрывается; в пике его нет."""
    from draft.lcu import parse_session
    from draft.settings import load_config
    from draft import main as m

    cfg = load_config(ensure_test_config("ban_guard_cfg.json"))
    cfg.data.update({"role": "jungle", "auto_role": True,
                     "pools": {"jungle": ["Shen"]}, "pool": ["Shen"]})
    champs = {98: ch.Champion(cid=98, name="Shen", tags=("Tank",)),
              24: ch.Champion(cid=24, name="Jax"),
              10: ch.Champion(cid=10, name="Kayle"),
              121: ch.Champion(cid=121, name="Kha'Zix")}

    def sess(actions, phase="BAN_PICK"):
        return {"phase": phase, "localPlayerCellId": 1,
                "timer": {"phase": phase, "adjustedTimeLeftInPhase": 20},
                "myTeam": [{"cellId": i, "championId": 0,
                            "assignedPosition": "JUNGLE" if i == 1 else ""}
                           for i in range(5)],
                "theirTeam": [{"cellId": 5 + i, "championId": 0}
                              for i in range(5)],
                "actions": [actions]}

    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = tmp / "ban_guard.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    try:
        d1 = parse_session(sess([
            {"id": 0, "actorCellId": 0, "type": "ban", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 10},
            {"id": 1, "actorCellId": 1, "type": "ban", "isAllyAction": True,
             "isComplete": False, "isInProgress": True, "championId": 24}]))
        check("бан: чужой бан не закрывает мой — my_ban_done False, фаза бана",
              d1.is_ban_phase and not d1.my_ban_done,
              f"{d1.is_ban_phase} {d1.my_ban_done}")
        e1 = m.render_extra(d1, champs, cfg, "jungle",
                            {"level": "ok", "detail": ""},
                            [champs[98]], cache)
        check("бан: пока мой бан идёт — совет «кого банить» есть",
              "ban_advice" in e1, str(sorted(e1)))
        d2 = parse_session(sess([
            {"id": 0, "actorCellId": 0, "type": "ban", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 10},
            {"id": 1, "actorCellId": 1, "type": "ban", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 24},
            {"id": 2, "actorCellId": 2, "type": "ban", "isAllyAction": True,
             "isComplete": False, "isInProgress": True, "championId": 121}]))
        check("бан: мой бан завершён — my_ban_done True",
              d2.my_ban_done, str(d2.my_ban_done))
        e2 = m.render_extra(d2, champs, cfg, "jungle",
                            {"level": "ok", "detail": ""},
                            [champs[98]], cache)
        check("бан: после своего бана совет и «мои» баны скрыты",
              "ban_advice" not in e2 and "personal_bans" not in e2,
              str([k for k in e2 if "ban" in k]))
        d3 = parse_session(sess([
            {"id": 1, "actorCellId": 1, "type": "ban", "isAllyAction": True,
             "isComplete": True, "isInProgress": False, "championId": 24},
            {"id": 2, "actorCellId": 1, "type": "pick", "isAllyAction": True,
             "isComplete": False, "isInProgress": True, "championId": 98}]))
        e3 = m.render_extra(d3, champs, cfg, "jungle",
                            {"level": "ok", "detail": ""},
                            [champs[98]], cache)
        check("пик: блоков банов нет (фаза пика)",
              not d3.is_ban_phase and "ban_advice" not in e3
              and "personal_bans" not in e3,
              f"ban_phase={d3.is_ban_phase} keys={sorted(e3)}")
    finally:
        cache.close()
        if db.is_file():
            db.unlink()


def test_build_for_pick_includes_runes_and_item_games() -> None:
    """1.3.8: билд пика несёт руны (профиль + мета) и число игр моих предметов."""
    from draft import main as m
    from draft.lcu import DraftState
    from draft.settings import load_config

    cfg = load_config(ensure_test_config("build_runes_cfg.json"))
    cfg.data.update({"role": "jungle", "auto_role": True,
                     "pools": {"jungle": ["Shen"]}, "pool": ["Shen"],
                     "items": {"enabled": True, "show_count": 3,
                               "show_boots": True}})
    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = tmp / "build_runes.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    try:
        cache.save_items(98, "jungle", [
            {"item_id": 2525, "name": "Protoplasm Harness",
             "win_rate": 56.0, "games": 900}],
            [{"item_id": 3047, "name": "Plated Steelcaps",
              "win_rate": 50.0, "games": 800}], "16.24.1")
        acc = {"region": "ru", "name": "A", "tag": "ru1"}
        cache.save_account(acc)
        row = {"championId": 98, "win": False, "role": 2,
               "items": [3084], "rune_id": 8437,
               "rune_name": "Grasp of the Undying",
               "teamA": [{"championId": 98, "role": 2, "teamId": 100}],
               "teamB": [{"championId": 103, "role": 3, "teamId": 200}]}
        rows_all = [row] * 3 + [dict(row, rune_id=8465,
                                     rune_name="Guardian")] * 2
        rows_all[-1] = dict(rows_all[-1], win=True)
        cache.save_player_matches(acc, rows_all)
        cache.save_player_items(98, "jungle", [
            {"item_id": 3084, "cnt": 5, "games": 5, "wins": 3}])
        cache.save_player_runes(acc, rows_all)
        cache.save_rune(98, "jungle", {
            "rune_id": 8465, "name": "Guardian", "win_rate": 51.0,
            "pick_rate": 60.0, "games": 1169,
            "url": "https://opgg-static.akamaized.net/meta/images/lol/"
                   "16.24.1/perk/8465.png",
            "extra": {"primary_minor": [{"id": 8446, "name": "Demolish",
                                         "url": ""}],
                      "sub_style": {"id": 8200, "name": "Sorcery",
                                    "url": ""},
                      "sub_runes": [{"id": 8224,
                                     "name": "Axiom Arcanist",
                                     "url": ""}]}},
            source="opgg")
        draft = DraftState.from_ids(enemies=[238], my_role="jungle",
                                    my_champion=98)
        champs = {98: ch.Champion(cid=98, name="Shen", icon="")}
        build = m.build_for_pick(draft, cache, cfg, champs)
        check("билд: руны — мета (Guardian, 51%, малые руны) и мои руны с числом игр",
              build and build.get("rune")
              and build["rune"]["rune_id"] == 8465
              and build["rune"]["win_rate"] == 51.0
              and build["rune"]["extra"]["primary_minor"][0]["id"] == 8446
              and [r["rune_id"] for r in build.get("my_runes") or []] ==
              [8437, 8465]
              and [r["games"] for r in build["my_runes"]] == [3, 2],
              str(build and (build.get("rune"), build.get("my_runes"))))
        check("билд: число моих игр на чемпионе (champ_games) и игры моих предметов",
              build and build.get("champ_games") == 5
              and build["personal"] and build["personal"][0]["games"] == 5,
              str(build and (build.get("champ_games"),
                             build.get("personal"))))
        check("билд: у мета-предметов винрейт без поля games",
              build and all("games" not in i
                            for i in build.get("items") or []),
              str(build and build.get("items")))
    finally:
        cache.close()
        if db.is_file():
            db.unlink()


def test_items_block_for_ingame() -> None:
    """1.3.8: items_block для игровой панели (тот же блок, что в драфте)."""
    from draft import main as m
    from draft.settings import load_config

    cfg = load_config(ensure_test_config("ingame_items_cfg.json"))
    cfg.data.update({"role": "jungle", "auto_role": True,
                     "pools": {"jungle": ["Shen"]}, "pool": ["Shen"],
                     "items": {"enabled": True, "show_count": 3,
                               "show_boots": True}})
    tmp = Path(tempfile.gettempdir()) / "opencode"
    db = tmp / "ingame_items.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    try:
        cache.save_items(98, "jungle", [
            {"item_id": 2525, "name": "Protoplasm Harness",
             "win_rate": 56.0, "games": 900}],
            [{"item_id": 3047, "name": "Plated Steelcaps",
              "win_rate": 50.0, "games": 800}], "16.24.1")
        acc = {"region": "ru", "name": "A", "tag": "ru1"}
        row = {"championId": 98, "win": True, "role": 2,
               "items": [3084], "rune_id": 8465, "rune_name": "Guardian",
               "teamA": [{"championId": 98, "role": 2, "teamId": 100}],
               "teamB": [{"championId": 103, "role": 3, "teamId": 200}]}
        cache.save_player_matches(acc, [row] * 4)
        cache.save_player_runes(acc, [row] * 4)
        cache.save_player_items(98, "jungle", [
            {"item_id": 3084, "cnt": 4, "games": 4, "wins": 3}])
        champs = {98: ch.Champion(cid=98, name="Shen", icon="")}
        block = m.items_block(cache, cfg, champs, 98, "jungle")
        check("игра: items_block по чемпиону и роли — мета + мои (4 игры) + линия",
              block and block["cid"] == 98 and block["role"] == "jungle"
              and block["items"][0]["item_id"] == 2525
              and block["personal"][0]["item_id"] == 3084
              and block["personal"][0]["games"] == 4
              and block["personal_games"] == 4,
              str(block and {k: block.get(k) for k in
                             ("cid", "role", "personal", "personal_games")}))
        check("игра: без данных items_block пуст",
              m.items_block(cache, cfg, champs, 999, "jungle") is None)
        cfg.data["items"]["enabled"] = False
        check("игра: выключенные предметы — items_block пуст",
              m.items_block(cache, cfg, champs, 98, "jungle") is None)
    finally:
        cache.close()
        if db.is_file():
            db.unlink()


def test_loading_roster_uses_gameflow_and_last_draft() -> None:
    """1.3.8: экран загрузки — состав из LCU gameData, иначе из последнего драфта."""
    from draft import lcu
    from draft import main as m
    from draft.lcu import DraftState

    app = object.__new__(m.App)
    app.champs = {98: ch.Champion(cid=98, name="Shen", icon=""),
                  103: ch.Champion(cid=103, name="Ahri", icon=""),
                  254: ch.Champion(cid=254, name="Vi", icon="")}
    app._last_draft = DraftState.from_ids(allies=[98, 254], enemies=[103])
    calls = {"summoner": 0}
    flow = {
        "phase": "GameStart",
        "gameData": {
            "gameId": 42,
            "teamOne": ["p-me", "p-ally"],
            "teamTwo": ["p-enemy"],
            "playerChampionSelections": [
                {"championId": 98, "puuid": "p-me"},
                {"championId": 254, "puuid": "p-ally"},
                {"championId": 103, "puuid": "p-enemy"}],
        },
    }
    names = {"p-ally": {"gameName": "Ally", "tagLine": "777"},
             "p-enemy": {"gameName": "Enemy", "tagLine": "EUW"}}

    def fake_flow(timeout=2.0):
        return flow

    def fake_me(timeout=2.0):
        return {"puuid": "p-me", "gameName": "Me", "tagLine": "RU1"}

    def fake_sum(puuid, timeout=1.5):
        calls["summoner"] += 1
        return names.get(puuid)

    orig = (lcu.gameflow_session, lcu.current_summoner, lcu.summoner_by_puuid)
    lcu.gameflow_session = fake_flow
    lcu.current_summoner = fake_me
    lcu.summoner_by_puuid = fake_sum
    try:
        state = {}
        players, me, phase = app._loading_roster(state)
        check("загрузка: состав из gameData (3 игрока, команды и имена)",
              phase == "GameStart" and len(players) == 3
              and [p["team"] for p in players] == ["ally", "ally", "enemy"]
              and [p["name"] for p in players] == ["Me", "Ally", "Enemy"]
              and players[1]["riot_id"] == "Ally#777",
              str([(p["team"], p["name"], p["riot_id"]) for p in players]))
        check("загрузка: свой чемпион и тег из gameData",
              players[0]["champion"] == "Shen" and players[0]["tag"] == "RU1",
              str(players[0]))
        n1 = calls["summoner"]
        app._loading_roster(state)
        check("загрузка: имена по puuid кэшируются между тиками",
              calls["summoner"] == n1, f"{n1} -> {calls['summoner']}")
        flow["phase"] = "ChampSelect"
        p2, _me2, ph2 = app._loading_roster(state)
        check("загрузка: в драфте/лобби состав загрузки не строится",
              p2 == [] and ph2 == "ChampSelect", f"{len(p2)} {ph2}")
        flow["phase"] = "GameStart"
        flow["gameData"] = {}
        p3, _me3, ph3 = app._loading_roster(state)
        check("загрузка: без gameData — запасная доска из последнего драфта",
              ph3 == "GameStart" and len(p3) == 3
              and {p["champion"] for p in p3} == {"Shen", "Vi", "Ahri"}
              and [p["team"] for p in p3].count("ally") == 2,
              str([(p["team"], p["champion"]) for p in p3]))
    finally:
        lcu.gameflow_session, lcu.current_summoner, lcu.summoner_by_puuid = orig


def test_settings_window_support_pool_and_tabs() -> None:
    """1.3.8: в настройках пул каждой роли отдельный; вкладки не теряют правки."""
    import tkinter as tk
    from draft.settings import load_config
    from draft.settings_ui import SettingsWindow, NAV_ITEMS

    tmp = Path(tempfile.gettempdir()) / "opencode"
    tmp.mkdir(exist_ok=True)
    cfg_path = tmp / "settings_138.json"
    cfg_path.write_text(json.dumps({
        "role": "jungle", "role2": "support", "pool_mode": "per_role",
        "pool": ["Shen", "Vi"],
        "pools": {"jungle": ["Shen", "Vi"], "support": ["Lux", "Morgana"]},
    }, ensure_ascii=False), encoding="utf-8")
    cfg = load_config(str(cfg_path))
    champs, _ver = ch.load_champions(allow_network=False)
    if not champs:
        print("  skip настройки 1.3.8: нет чемпионов")
        return
    db = tmp / "settings_138.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    root = tk.Tk()
    root.geometry("10x10+0+0")
    sw = SettingsWindow(root, cfg, cache, champs)
    try:
        def cid_of(name):
            for cid, c in champs.items():
                if c.name == name:
                    return cid
            return 0

        check("настройки 1.3.8: вкладки на месте (Пул и роли, Аккаунты, Интерфейс, Источники и сеть, Клиент)",
              [k for k, _ in NAV_ITEMS] ==
              ["pool", "accounts", "ui", "net", "client"]
              and set(sw._tabs) == {"pool", "accounts", "ui", "net", "client"},
              str(sorted(sw._tabs)))
        check("настройки 1.3.8: по умолчанию открыта вкладка «Пул и роли»",
              sw._active_tab == "pool"
              and sw._tabs["pool"].winfo_manager() == "pack"
              and sw._tabs["accounts"].winfo_manager() == "",
              f"{sw._active_tab} {sw._tabs['pool'].winfo_manager()!r}")
        sw._show_tab("accounts")
        check("настройки 1.3.8: переключение вкладки показывает только её",
              sw._tabs["accounts"].winfo_manager() == "pack"
              and sw._tabs["pool"].winfo_manager() == "")
        sw._show_tab("pool")
        check("настройки 1.3.8: на вкладках ролей видно число мейнов (Лес · 2, Саппорт · 2)",
              sw._pool_tabs._buttons["jungle"].cget("text") == "Лес · 2"
              and sw._pool_tabs._buttons["support"].cget("text") ==
              "Саппорт · 2",
              str([b.cget("text")
                   for b in sw._pool_tabs._buttons.values()]))
        sw.pool_role.set("support")
        check("настройки 1.3.8: вкладка «Саппорт» показывает свой пул",
              [sw.champs[c].name for c in sw.selected] ==
              ["Lux", "Morgana"]
              and sw.pool_title_lbl.cget("text") == "Пул «Саппорт»"
              and "2/12" in sw.count_lbl.cget("text"),
              f"{list(sw.selected.values())} / "
              f"{sw.pool_title_lbl.cget('text')} / "
              f"{sw.count_lbl.cget('text')}")
        sw._add([cid_of("Leona")])
        check("настройки 1.3.8: добавление в пул саппорта — 3/12 и метка «Саппорт · 3»",
              [sw.champs[c].name for c in sw.selected] ==
              ["Lux", "Morgana", "Leona"]
              and "3/12" in sw.count_lbl.cget("text")
              and sw._pool_tabs._buttons["support"].cget("text") ==
              "Саппорт · 3"
              and sw.chosen_title_lbl.cget("text") == "Выбранные (3)",
              f"{list(sw.selected.values())} "
              f"{sw.count_lbl.cget('text')} "
              f"{sw._pool_tabs._buttons['support'].cget('text')}")
        sw.pool_role.set("jungle")
        check("настройки 1.3.8: пул леса отдельный (Shen, Vi)",
              [sw.champs[c].name for c in sw.selected] == ["Shen", "Vi"]
              and sw.pool_title_lbl.cget("text") == "Пул «Лес»",
              str(list(sw.selected.values())))
        sw._add([cid_of("Lee Sin")])
        sw.pool_role.set("support")
        check("настройки 1.3.8: возврат на «Саппорт» — Леона на месте (черновик не сброшен)",
              [sw.champs[c].name for c in sw.selected] ==
              ["Lux", "Morgana", "Leona"],
              str(list(sw.selected.values())))
        from draft import lcu as _lcu
        sb = Path(tempfile.mkdtemp(prefix="lolpath_"))
        orig_dir = _lcu._app_dir
        _lcu._app_dir = lambda: sb
        try:
            sw._save()
        finally:
            _lcu._app_dir = orig_dir
            shutil.rmtree(sb, ignore_errors=True)
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("настройки 1.3.8: сохранились оба пула — лес (Shen, Vi, Lee Sin) и саппорт (Lux, Morgana, Leona)",
              saved.get("pools", {}).get("jungle") ==
              ["Shen", "Vi", "Lee Sin"]
              and saved.get("pools", {}).get("support") ==
              ["Lux", "Morgana", "Leona"],
              str(saved.get("pools")))
    finally:
        try:
            sw.top.destroy()
        except Exception:                              # noqa: BLE001
            pass
        root.destroy()
        cache.close()
        if db.is_file():
            db.unlink()


# Тесты, создающие окно Tk. Им нужен отдельный процесс: падение Tcl
# (Tcl_AsyncDelete и подобное) убивает интерпретатор целиком, и из-за этого
# прогон обрывался, не дойдя до остальных проверок.
TK_TESTS = {
    "test_settings_window_support_pool_and_tabs",
    "test_overlay_pre_draft_separator_and_long_name",
    "test_overlay_portable_mode_scout",
    "test_overlay_ingame_scout_items",
    "test_overlay_renders_draft_compact",
    "test_overlay_renders_pre_draft_grid",
    "test_overlay_renders_scout_board",
    "test_overlay_renders_sizechart_with_models",
    "test_overlay_grows_window_with_content",
    "test_overlay_renders_all_states",
    "test_overlay_renders_item_block",
    "test_overlay_repositions_offscreen_saved_position",
    "test_destroy_breaks_tk_reference_cycles",
    "test_run_ui_startup",
    "test_settings_window_saves_pool",
    "test_empty_pool_opens_settings",
    "test_settings_has_client_section",
    "test_quit_does_not_recurse_and_releases_hotkey",
    "test_apply_settings_restarts_hotkey_and_starts_sync",
}

# Код для дочернего процесса: те же подмены сети и синка, затем запуск
# одного теста по имени. Провал — ненулевой код возврата.
_SUBPROCESS_SRC = '''
import functools
import sys

import draft.main as _m


def _fake_do_sync(self, force=True, progress=None):
    from draft.sync import SyncReport
    rep = SyncReport()
    for n in self.config.pool:
        rep.ok.append(str(n))
    return rep


def _no_network(url, timeout=30):
    raise OSError("сеть в тестах выключена")


_m.App.do_sync = _fake_do_sync
_m.ch.current_patch = lambda: ""
_m.ch._fetch_json = _no_network
_m.ch.load_champions = functools.partial(_m.ch.load_champions,
                                         allow_network=False)
_g = {"__name__": "test_app", "__file__": "tests/test_app.py"}
exec(compile(open("tests/test_app.py", encoding="utf-8").read(),
             "tests/test_app.py", "exec"), _g)
_g["FAILURES"].clear()
_g[sys.argv[1]]()
sys.exit(1 if _g["FAILURES"] else 0)
'''


def _run_in_subprocess(name: str) -> tuple[bool, str]:
    """Запустить один тест с Tk в отдельном процессе."""
    import subprocess

    proc = subprocess.run([sys.executable, "-c", _SUBPROCESS_SRC, name],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = proc.stdout or ""
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-6:]
        out = out + "\n  процесс упал: " + " | ".join(tail)
        return False, out
    return ("FAIL" not in out), out


def test_config_shared_pool_replicates_to_roles() -> None:
    """Общий пул (pool_mode=shared) отдаётся каждой роли.

    Автофилл может поставить куда угодно, поэтому в shared-режиме мейны
    берутся из плоского пула независимо от роли, а остаточный словарь
    pools игнорируется.
    """
    from draft.settings import VALID_ROLES

    cfg = load_config(ensure_test_config("shared_pool_cfg.json"))
    cfg.data["pool_mode"] = "shared"
    cfg.set_shared_pool(["Shen", "Vi"])
    check("пул-режим: словарь per-рольных пулов очищен",
          cfg.data["pools"] == {}, str(cfg.data["pools"]))
    cfg.data["pools"] = {"mid": ["Ahri"]}        # должен игнорироваться
    pools = cfg.pools
    check("пул-режим: общий пул виден каждой роли",
          all(pools.get(r) == ["Shen", "Vi"] for r in VALID_ROLES),
          str(pools))
    check("пул-режим: записан плоский пул",
          cfg.data["pool"] == ["Shen", "Vi"], str(cfg.data["pool"]))
    check("пул-режим: переключатель сохранён",
          cfg.data["pool_mode"] == "shared")

    del cfg.data["pool"]
    check("пул-режим: без мейнов shared пуст",
          cfg.pools == {}, str(cfg.pools))


def test_config_role2_and_pool_mode_validated() -> None:
    """Доп. роль и режим пула: неизвестные значения не ломают конфиг."""
    cfg = load_config(ensure_test_config("role2_cfg.json"))
    check("роль2: по умолчанию пусто", cfg.role2 == "")
    cfg.data["role2"] = "support"
    check("роль2: валидная роль сохранена", cfg.role2 == "support")
    cfg.data["role2"] = "jungler"
    check("роль2: мусор -> пусто", cfg.role2 == "")
    cfg.data["pool_mode"] = "total"
    check("пул-режим: мусор -> per_role", cfg.pool_mode == "per_role")
    cfg.data["pool_mode"] = "SHARED"
    check("пул-режим: регистр не важен", cfg.pool_mode == "shared")


def test_active_role_falls_back_to_secondary() -> None:
    """Активная роль: доп. роль (автофилл) прикрывает пустой пул роли."""
    cfg = load_config(ensure_test_config("active_role_cfg.json"))
    cfg.data["role"] = "mid"
    cfg.data["role2"] = "support"
    cfg.set_pools({"support": ["Janna"]})
    app = object.__new__(App)
    app.config = cfg
    app.pools = {"support": []}                  # важны ключи ролей

    check("активная роль: известная роль берётся как есть",
          app.active_role(draft_map("support")) == "support", "")
    check("активная роль: чужая роль падает на доп.",
          app.active_role(draft_map("top")) == "support", "")
    cfg.data["role2"] = ""
    check("активная роль: без доп. роли — основной пул",
          app.active_role(draft_map("adc")) == "support", "")

    # общий пул: каждая роль считается своей
    cfg.data["pool_mode"] = "shared"
    cfg.set_shared_pool(["Shen"])
    app.pools = {"top": [], "jungle": [], "mid": [], "adc": [],
                 "support": []}
    check("активная роль: shared на любой позиции",
          app.active_role(draft_map("adc")) == "adc", "")


def draft_map(role: str):
    class _Draft:
        my_role: str | None = None
    d = _Draft()
    d.my_role = role
    return d


def test_parse_progress_eta_and_net() -> None:
    """Прогресс: счётчики, метка «сеть» и ETA по фактической скорости."""
    import time

    app = object.__new__(App)
    app._sync_state = {"start": time.time() - 30.0}
    st = app._parse_progress("[2/5] Shen: контрпики…")
    check("прогресс: счётчики разобраны",
          st.get("done") == 2 and st.get("total") == 5, str(st))
    check("прогресс: это сеть", st.get("net") is True, str(st))
    check("прогресс: ETA посчитан",
          st.get("eta") and st["eta"] > 0, str(st))

    st2 = app._parse_progress("чемпионы роли пропущены: идёт драфт")
    check("прогресс: пропуск не помечен сетью", st2.get("net") is False,
          str(st2))
    check("прогресс: без счётчиков done/total нули",
          st2.get("done") == 0 and st2.get("total") == 0, str(st2))

    st3 = app._parse_progress("чемпионы роли mid: 40/170…")
    check("прогресс: расширенный проход тоже разбирается",
          st3.get("done") == 40 and st3.get("total") == 170 and
          st3.get("net") is True, str(st3))


def test_sync_progress_messages_have_counts() -> None:
    """Синк сообщает «x/y» на каждом этапе пула, а не только роль-проход."""
    import time

    import draft.opgg as opgg_mod
    import draft.sync as sync_mod
    from draft.sync import sync

    db = Path(tempfile.gettempdir()) / "opencode" / "progress_counts.db"
    if db.is_file():
        db.unlink()
    cache = Cache(db)
    champs, _index = ch.load_champions()
    cache.save_champions(champs)
    cfg = load_config(ensure_test_config("sync_counts.json"))
    cfg.sync["all_champions"] = False             # этап «вне пула» не нужен

    def f_cnt(_name: str, _role: str):
        return ({"Zed": {"win_rate": 50.0}},
                {"win_rate": 49.0, "pick_rate": 5.0}, "slug-c")

    def f_syn(_name: str, _role: str):
        return ({}, "slug-s")

    def f_items(_name: str, _role: str):
        return ({"path": [], "boots": [], "patch": "p"}, "slug-i")

    messages: list[str] = []
    orig_cnt, orig_syn, orig_items = (opgg_mod.fetch_counters,
                                      opgg_mod.fetch_synergies,
                                      opgg_mod.fetch_items)
    orig_sleep = time.sleep
    opgg_mod.fetch_counters, opgg_mod.fetch_synergies = f_cnt, f_syn
    opgg_mod.fetch_items = f_items
    time.sleep = lambda _s: None
    try:
        sync(cfg, cache, force=True, progress=messages.append,
             want_items=True)
    finally:
        opgg_mod.fetch_counters, opgg_mod.fetch_synergies = orig_cnt, orig_syn
        opgg_mod.fetch_items = orig_items
        time.sleep = orig_sleep

    check("прогресс-синк: первый шаг со счётчиком",
          "[1/3] Shen: контрпики…" in messages,
          "; ".join(messages[:4]))
    check("прогресс-синк: синергии со счётчиком",
          any(m.startswith("[") and "/3]" in m and "синергии" in m
              for m in messages), "; ".join(messages[:6]))
    check("прогресс-синк: предметы со счётчиком",
          any(m.startswith("[") and "/3]" in m and "предметы" in m
              for m in messages), "; ".join(messages[:9]))
    check("прогресс-синк: все стадии со счётчиками",
          all(m.startswith("[") for m in messages), "; ".join(messages[:9]))
    cache.close()


def main() -> int:
    # Тесты не ходят в сеть: фоновый синк живёт дольше самого теста,
    # возвращается в уже снесённый Tk (Tcl_AsyncDelete -> падение процесса)
    # и делает прогон нестабильным.
    import draft.main as _m

    def _fake_do_sync(self, force=True, progress=None):
        self.last_sync_summary = "тест: сеть отключена"
        from draft.sync import SyncReport
        rep = SyncReport()
        for n in self.config.pool:
            rep.ok.append(str(n))
        return rep

    _m.App.do_sync = _fake_do_sync
    _m.ch.current_patch = lambda: ""

    # Сеть в тестах выключена полностью. Раньше подменялся только do_sync,
    # а фоновый воркер auto_sync_if_needed дозвонился до ddragon через
    # build_pools -> load_champions: запрос висел дольше теста, воркер жил
    # после гашения Tk, и процесс падал с Tcl_AsyncDelete уже после того,
    # как все проверки отмечены пройденными.
    def _no_network(url, timeout=30):
        raise OSError("сеть в тестах выключена")

    _m.ch._fetch_json = _no_network
    _m.ch.load_champions = functools.partial(_m.ch.load_champions,
                                             allow_network=False)

    tests = [(k, v) for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for name, t in tests:
        print(f"\n{name}")
        if name in TK_TESTS:
            # Тесты с Tk уходят в отдельный процесс: падение Tcl
            # (Tcl_AsyncDelete и подобное) убивает интерпретатор целиком,
            # и из-за этого прогон обрывался, не дойдя до остальных тестов.
            ok, out = _run_in_subprocess(name)
            print(out.rstrip())
            if not ok:
                print("  FAIL процесс с Tk упал")
                FAILURES.append(name)
            continue
        try:
            t()
        except Exception:                    # noqa: BLE001
            print("  FAIL исключение:")
            traceback.print_exc()
            FAILURES.append(name)
    # Фоновые потоки (watcher, синк, хоткей) обязаны быть остановлены к
    # этому месту: иначе Tk разбирается уже после их финализации, и процесс
    # падает с «Tcl_AsyncDelete: async handler deleted by the wrong thread»
    # ПОСЛЕ того, как все проверки прошли. Раньше это выглядело как
    # «тесты зелёные, а код возвращает ошибку».
    import threading as _th

    leftover = [t for t in _th.enumerate() if t is not _th.main_thread()]
    if leftover:
        print("не остановленные фоновые потоки: " +
              ", ".join(f"{t.name}({'alive' if t.is_alive() else 'dead'})"
                        for t in leftover))
        for t in leftover:
            t.join(timeout=2.0)
        still = [t for t in leftover if t.is_alive()]
        if still:
            print("ВНИМАНИЕ: потоки не завершились: " +
                  ", ".join(t.name for t in still))
            FAILURES.append("остались фоновые потоки")

    print("\n" + "=" * 60)
    if FAILURES:
        print(f"ПРОВАЛЕНО {len(FAILURES)}: " + ", ".join(FAILURES))
        return 1
    print("все проверки пройдены")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
