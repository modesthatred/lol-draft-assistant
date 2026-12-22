"""Точка входа. Связывает LCU -> скоринг -> оверлей и держит хоткей.

Обычный запуск:       python -m draft
Синхронизация:        python -m draft --sync
Разовая выдача в консоль: python -m draft --once
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import threading
import time

from . import champions as ch
from . import trace
from .cache import Cache
from .hotkey import HotkeyListener
from .lcu import LcuUnavailable, fetch_session
from .scoring import evaluate
from .settings import (APP_DIR, DEFAULT_DB, ensure_dirs, load_config)
from .sync import sync, sync_personal

log = logging.getLogger("draft")

# Как часто опрашивать драфт, пока оверлей виден. Пользователь просил
# «1–2 секунды»: чаще — лишние запросы в LCU, реже — ощутимая задержка
# после чужого бана или пре-пика. 1.5 с попадает в середину.
POLL_SECONDS = 1.5


def setup_logging() -> None:
    """В .exe консоли нет, поэтому весь вывод идёт в файл рядом с данными."""
    ensure_dirs()
    _force_utf8_console()
    handler = logging.FileHandler(APP_DIR / "app.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s"))
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    log.propagate = False


def _force_utf8_console() -> None:
    """Переводим stdout/stderr в UTF-8 с заменой непечатных символов.

    Консоль Windows по умолчанию cp1251/cp866, и служебный текст с ⚙, ▸, ~
    или кириллицей на ней падает с UnicodeEncodeError — причём падает уже
    после старта, когда пользователь думает, что всё работает. В .exe потоков
    нет, поэтому проверка тут же и выходит.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:                           # noqa: BLE001
            pass


def _has_console() -> bool:
    """Есть ли вообще stdout. У собранного --windowed .exe он равен None.
    Именно isatty() НЕ подходит: перенаправление в файл — это тоже
    нормальный вывод, который нужно сохранить."""
    return getattr(sys, "stdout", None) is not None


def acquire_single_instance() -> bool:
    """Не даём запустить вторую копию: два оверлея перекрываются, а глобальный
    хоткей забирает первая копия. Windows-мьютекс — просто и надёжно."""
    global _mutex_handle
    import ctypes
    ERROR_ALREADY_EXISTS = 183
    _mutex_handle = ctypes.windll.kernel32.CreateMutexW(
        None, False, "Global\\LoLDraftAssistant_SingleInstance")
    return ctypes.windll.kernel32.GetLastError() != ERROR_ALREADY_EXISTS


_mutex_handle = None


def say(text: str) -> None:
    """Вывод пользователю: консоль (python -m draft) + всегда в app.log
    (в .exe консоли нет)."""
    log.info("%s", text)
    if _has_console():
        print(text)


def notify(text: str, *, title: str = "LoL Draft Assistant",
           error: bool = False) -> None:
    """В консольном режиме — печать, в .exe — диалоговое окно."""
    log.info("%s: %s", title, text)
    if _has_console():
        print(text)
        return
    try:
        from tkinter import messagebox
        (messagebox.showerror if error else messagebox.showinfo)(
            title, text)
    except Exception:                          # noqa: BLE001
        pass


def ready_message(err: str) -> tuple[bool, str]:
    """Обычное ожидание или настоящая поломка?

    «Lockfile не найден» (клиент не запущен), «Сейчас не драфт» (сидим в
    лобби) и звонок к клиенту «ещё думает» — не ошибки приложения, а
    состояния готовности. Показывать их красным «ошибкой» — значит внушать,
    что программа сломалась, и отбивать желание идти искать игру.
    Возвращает (calm, text): calm=True — нейтральная строка готовности,
    calm=False — реальная беда, её можно рисовать красным.
    """
    # Строки выводятся в шапку оверлея (ширина ~250 px) и должны влезать
    # в одну строку — иначе сообщение разъезжается на несколько рядов.
    if err.startswith("Lockfile не найден"):
        return True, "клиент не запущен — жду запуска игры"
    if err.startswith("Сейчас не драфт"):
        return True, "готов: жду драфт"
    if any(t in err for t in ("не удалось достучаться", "InProgress",
                              "404", "GameFlow")):
        return True, "клиент ещё созревает"
    return False, f"проблема с клиентом: {err}"


def build_pools(config, cache: Cache):
    """Мейны, разложенные по ролям: {"jungle": [Champion, ...], ...}.

    Раньше был один плоский пул, но в драфте роль меняется: попросят
    саппортом — а пул лесной, и считать нечего. Плюс роль нужна самой
    оценке (матчапы и синергии берутся по ней).
    """
    champs, _ = ch.load_champions()
    if not champs:
        champs = {}
        for row in cache.conn.execute("SELECT * FROM champions"):
            champs[row["cid"]] = ch.Champion(cid=row["cid"],
                                             name=row["name"] or "?",
                                             icon=row["icon"] or "",
                                             tags=tuple(
                                                 filter(None, (row["tags"] or "").split(","))),
                                             damage=row["damage"] or "")
    index = ch.build_index(champs)
    pools: dict[str, list] = {}
    missing: list[str] = []
    for role, names in config.pools.items():
        got = []
        for entry in names:
            name = entry if isinstance(entry, str) else entry.get("name", "")
            cid = ch.resolve(name, index)
            if cid and cid in champs:
                got.append(champs[cid])
            else:
                missing.append(str(name))
        if got:
            pools[role] = got
    return champs, pools, missing


DD_ITEM = "https://ddragon.leagueoflegends.com/cdn/{v}/img/item/{i}.png"
# как часто спрашивать у Data Dragon текущий патч (раз в 6 часов достаточно:
# патч всё равно не выходит среди ночи за 5 минут)
PATCH_CHECK_EVERY = 6 * 3600


def shop_copy_text(name: str, all_names) -> str:
    """Что скопировать для вставки в поиск магазина LoL.

    Если первое слово названия уникально среди всех предметов — копируем
    только его («Protoplasm Harness» → «Protoplasm»); если слово общее
    («Doran's Blade» / «Doran's Ring» / «Doran's Shield») — копируем полное
    название. Работает для любого языка: слово берётся из названия как есть,
    поэтому русские названия (когда появятся) копируются по-русски.
    """
    n = str(name or "").strip()
    if not n:
        return ""
    parts = n.split()
    if len(parts) == 1:
        return n
    first = parts[0].strip(".,;:!?").lower()
    same = 0
    seen: set[str] = set()
    for other in all_names or ():
        o = str(other or "").strip()
        if not o or o in seen:
            continue
        seen.add(o)
        if o.split()[0].strip(".,;:!?").lower() == first:
            same += 1
            if same > 1:
                break
    return parts[0] if same <= 1 else n


def runes_for_champion(cache, cid: int, role: str):
    """Руны чемпиона на роли: (мета-руна OP.GG, [мои частые руны]).

    Мета: рекомендуемая главная руна с винрейтом/пикрейтом/играми и малыми
    рунами страницы (`extra`). Мои: до 4 главных рун, которыми я реально
    играл чаще всего (сортировка по числу игр из `cache.player_runes`), у
    каждой — мой винрейт и число моих игр этой руной. Один и тот же набор
    идёт и в сводку до драфта, и в билд пика (чтобы после пика было видно,
    какие руны ставить).
    """
    rune_raw = cache.rune(cid, role)
    rune = None
    if rune_raw:
        rwr = rune_raw.get("win_rate")
        try:
            rwr = (float(rwr) if rwr is not None and float(rwr) > 0
                   else None)
        except (TypeError, ValueError):
            rwr = None
        rune = {
            "rune_id": rune_raw.get("rune_id"),
            "name": rune_raw.get("name") or "",
            "url": _rune_icon_url(cache, rune_raw.get("rune_id"),
                                  rune_raw),
            "win_rate": rwr,
            "pick_rate": rune_raw.get("pick_rate"),
            "games": int(rune_raw.get("games") or 0),
            "source": rune_raw.get("source") or "",
            "extra": rune_raw.get("extra") or {},
        }
    my_runes: list[dict] = []
    try:
        prunes = cache.player_runes(cid, role) or []
    except Exception:                              # noqa: BLE001
        prunes = []
    for r in prunes[:4]:
        g = int(r.get("games") or 0)
        w = int(r.get("wins") or 0)
        my_runes.append({
            "rune_id": r["rune_id"],
            "name": r.get("name") or "",
            "url": _rune_icon_url(cache, r["rune_id"], rune),
            "win_rate": _wr_pct(w, g),
            "games": g,
            "wins": w,
        })
    return rune, my_runes


def items_block(cache, config, champs, cid: int, role: str = "") -> dict | None:
    """Предметы чемпиона на роли: «мета» (OP.GG) + «мои» + «линия» (lolalytics).

    Один и тот же блок идёт в драфт (`build_for_pick`) и в игровую панель
    под хитбоксами, чтобы предметы можно было скопировать в магазин уже
    после входа в игру. Возвращает None, если включённый блок пуст (нет
    данных OP.GG).
    """
    if not cid or not config.items.get("enabled", True):
        return None
    # Роль, на которой я сейчас играю, — она и определяет билд. Жалоба была
    # ровно об этом: «на Шене в лесу предметы как для топа». counter_role —
    # всего лишь роль, для которой у чемпиона нашлись контрпики, и брать по
    # ней предметы нельзя: чемпион из пула top, а сел в лес — билд другой.
    role = config.active_role(role or "")
    if role not in (cache.counter_role(cid), config.role) and \
            not cache.has_items(cid, role):
        role = cache.counter_role(cid) or config.role
    items = cache.items(cid, role, limit=config.items_count)
    if not items:
        # роль пика может не совпасть с ролью в конфиге (пил top-чемпиона при
        # пуле на mid) — тогда берём любую роль, для которой билд есть,
        # вместо того чтобы молча показать пустоту
        for alt in cache.item_roles(cid):
            if alt == role:
                continue
            candidate = cache.items(cid, alt, limit=config.items_count)
            if candidate:
                role, items = alt, candidate
                break
    boots = cache.boots(cid, role) if config.items.get("show_boots", True) \
        else None
    if not items:
        return None
    patch = (items[0].get("patch") or cache.get_state("patch") or "").strip()
    if not patch:
        return None
    names = cache.item_names()
    all_names = list(names.values())

    def entry(row: dict) -> dict:
        iid = row.get("item_id") or 0
        nm = row.get("name") or names.get(iid, "")
        return {"item_id": iid, "name": nm,
                "copy": shop_copy_text(nm, all_names),
                "win_rate": row.get("win_rate") or 0.0,
                "url": DD_ITEM.format(v=patch, i=iid) if iid else ""}

    champ = champs.get(cid) if isinstance(champs, dict) else None
    block = {
        "cid": cid,
        "name": getattr(champ, "name", "") or f"чемпион #{cid}",
        "role": role,
        "patch": patch,
        "items": [entry(r) for r in items],
        "boots": entry(boots) if boots else None,
    }
    # Вторая линия предметов — моя собственная история: чем я реально
    # забираю игру на этом чемпионе/роли. Считается из матчей игрока, поэтому
    # пустая, пока аккаунты не заданы (см. настройки).
    # Только завершённые предметы (без тринкетов/зелий/вардов) — иначе в
    # «моей истории» первым висел Farsight Alteration с 60+ играми.
    personal = cache.player_items(cid, role, limit=config.items_count,
                                  big_only=True)
    if personal:
        def pstat(p):
            g, w, n = int(p.get("games") or 0), int(p.get("wins") or 0), \
                p.get("cnt") or 0
            if g > 0:
                return f"{round(100 * w / g)}% · {n}и"
            return f"{n}и"

        block["personal"] = []
        for p in personal:
            nm = names.get(p["item_id"], "") or str(p.get("name") or "")
            block["personal"].append({
                "item_id": p["item_id"], "name": nm,
                "copy": shop_copy_text(nm, all_names),
                "games": p["cnt"],
                "win_rate": (round(100 * p["wins"] / p["games"])
                             if p.get("games") else None),
                "stat": pstat(p),
                "url": DD_ITEM.format(v=patch, i=p["item_id"])
                       if p["item_id"] else ""})
        # сколько моих игр на этом чемпионе/роли посчитано в «моих»
        block["personal_games"] = cache.player_champ_games(cid, role)
        # мета-билд lolalytics по линии — «второе мнение» рядом с линией op.gg
        meta = cache.meta_items(cid, role, limit=config.items_count)
        if meta:
            block["meta"] = []
            for m in meta:
                nm = m.get("name") or names.get(m["item_id"], "")
                block["meta"].append({
                    "item_id": m["item_id"], "name": nm,
                    "copy": shop_copy_text(nm, all_names),
                    "patch": m.get("patch", ""),
                    "url": DD_ITEM.format(v=patch, i=m["item_id"])
                           if m["item_id"] else ""})
    return block


def build_for_pick(draft, cache, config, champs) -> dict | None:
    """Билд для пика, который уйдёт в игру.

    Берём сначала закреплённый пик, иначе того, кого навели прямо сейчас:
    и то и другое отвечает на вопрос «что мне собирать». Кроме предметов
    кладём руны (профиль + мета), чтобы после пика было видно, что ставить.
    """
    if draft is None:
        return None
    cid = getattr(draft, "my_champion", 0) or getattr(draft, "hovered_champion", 0)
    if not cid:
        return None
    role_hint = getattr(draft, "my_role", "") or ""
    build = items_block(cache, config, champs, cid, role_hint)
    if not build:
        return None
    build["locked"] = bool(getattr(draft, "my_champion_locked", False))
    role = build.get("role") or config.active_role(role_hint)
    # Ситуативные предметы под видимых врагов: оп.гг-порядок не трогаем, но
    # подсказка «антихил/щиты/МР/армор» должна быть привязана к драфту, а не
    # висеть статильно при каждом пике.
    enemies = getattr(draft, "enemies", None)
    if enemies and isinstance(champs, dict):
        from .situational import situational
        build["situational"] = situational(enemies, champs)
    # Руны: мета (OP.GG) + мои частые руны (профиль) для этого чемпиона/роли.
    try:
        rune, my_runes = runes_for_champion(cache, cid, role)
    except Exception:                              # noqa: BLE001
        rune, my_runes = None, []
    build["rune"] = rune
    build["my_runes"] = my_runes
    try:
        champ_games = int(cache.player_champ_games(cid, role))
    except Exception:                              # noqa: BLE001
        champ_games = 0
    build["champ_games"] = champ_games
    return build


def _rune_icon_url(cache, rune_id: int, meta: dict | None = None) -> str:
    """PNG-иконка руны (32-64 px) с OP.GG CDN: Tk не читает webp lolalytics."""
    try:
        rid = int(rune_id or 0)
    except (TypeError, ValueError):
        rid = 0
    if not rid:
        return ""
    meta_url = str((meta or {}).get("url") or "").split("?", 1)[0]
    if (meta_url.endswith(".png")
            and int((meta or {}).get("rune_id") or 0) == rid):
        return meta_url
    ver = ""
    m = re.search(r"/lol/(\d+\.\d+\.\d+)/", meta_url)
    if m:
        ver = m.group(1)
    if not ver:
        try:
            ver = str(cache.get_state("patch") or "")
        except Exception:                              # noqa: BLE001
            ver = ""
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver or ""):
        ver = "16.24.1"
    return (f"https://opgg-static.akamaized.net/meta/images/lol/"
            f"{ver}/perk/{rid}.png")


def _wr_pct(wins, games) -> float | None:
    try:
        g = int(games or 0)
        w = int(wins or 0)
    except (TypeError, ValueError):
        return None
    return round(100.0 * w / g, 1) if g > 0 else None


def pre_draft_summary(cache, config, role: str, champs) -> dict:
    """Сводка до драфта: до 4 мейнов, у каждого 3 ряда иконок.

    Ряды: баны, предметы (3 больших + ботинки), руны. В каждом ряду две
    группы по 3 иконки (в предметах — 3 + ботинки): «профиль» (моя история
    из загруженных аккаунтов) и «мета» (общая статистика). Под иконкой —
    только винрейт в процентах, без текстовых названий.

    Руны: «профиль» — моя главная руна с лучшим винрейтом (с порогом по
    числу игр, чтобы 1–2 матча не выносили случайную руну), «мета» —
    рекомендуемая главная руна роли с OP.GG (с винрейтом и популярностью).

    Всё из локальной базы: во время показа сеть не трогаем.
    """
    pool_names = config.pool_for(role) if role else []
    if not pool_names:
        return {}
    by_name = {getattr(c, "name", "").lower(): cid
               for cid, c in (champs.items() if isinstance(champs, dict)
                              else [])}
    item_names = cache.item_names()
    all_item_names = list(item_names.values())
    patch = cache.get_state("patch") or "latest"

    def item_url(iid) -> str:
        return DD_ITEM.format(v=patch, i=iid) if iid else ""

    def item_copy(nm: str) -> str:
        return shop_copy_text(nm, all_item_names)

    def champ_row(cid: int) -> dict:
        c = champs.get(cid) if isinstance(champs, dict) else None
        name = getattr(c, "name", f"#{cid}")
        icon = getattr(c, "icon", "")

        # --- баны мои: против кого я проигрываю на этом чемпионе ---
        # 1 поражение — это шум, а не закономерность: показываем только
        # соперников с >= 2 поражениями.
        mine = [r for r in cache.player_losses(role, cid=cid)
                if int(r.get("games") or 0) >= 2]
        # Сначала те, кому я проиграл больше всего встреч, затем — по доле
        # поражений. Раньше сортировка по проценту выносила наверх 1–4, но
        # могла спрятать 0–3 за 1–3 с чуть меньшим процентом.
        mine.sort(key=lambda r: (-r["losses"], -r["loss_rate"]))
        mine_bans = []
        for row in mine[:3]:
            o = champs.get(row["opp_id"]) if isinstance(champs, dict) \
                else None
            wins = row["games"] - row["losses"]
            mine_bans.append({
                "cid": row["opp_id"],
                "name": getattr(o, "name", f"#{row['opp_id']}"),
                "icon": getattr(o, "icon", ""),
                "value": row["losses"], "games": row["games"],
                "loss_rate": round(row["loss_rate"] * 100),
                # В сводке под иконкой бана везде один смысл: винрейт
                # соперника ПРОТИВ моего чемпиона (как и в мета-банах).
                "win_rate": _wr_pct(row["losses"], row["games"]),
                "stats": f"{wins}–{row['losses']} "
                         f"({round(100 * wins / row['games'])}%)"})

        # --- баны общие: кто мете бьёт этого чемпиона ---
        mu = cache.matchups(cid) or {}
        rivals = []
        if mu:
            by_rate = sorted(mu.items(),
                             key=lambda kv: kv[1].get("win_rate")
                             if kv[1].get("win_rate") is not None else 99)
            for opp_id, d in by_rate:
                wr = d.get("win_rate")
                if wr is None:
                    continue
                # Только соперники, которые реально играют на нашей роли:
                # иначе в лесном пуле всплывают Сенна/Браум с топ/саппорт-
                # страниц контрпиков. Если роль соперника неизвестна (None),
                # тоже не берём: проверить, что он не с чужой роли, нельзя.
                opp_role = cache.counter_role(opp_id)
                if role and opp_role != role:
                    continue
                o = champs.get(opp_id) if isinstance(champs, dict) else None
                rivals.append({
                    "cid": opp_id,
                    "name": getattr(o, "name", f"#{opp_id}"),
                    "icon": getattr(o, "icon", ""),
                    "value": round(100 - wr),
                    "win_rate": round(100.0 - wr, 1)})
                if len(rivals) >= 3:
                    break
            rivals.sort(key=lambda r: -r["value"])

        # --- предметы ---
        my_items = cache.player_items(cid, role, limit=3, big_only=True)
        my_boots = cache.player_boots(cid, role)
        his_items = cache.rival_items(cid, role, limit=3)
        his_boots = cache.rival_boots(cid, role)

        def my_item_row(i):
            g, w, n = int(i.get("games") or 0), int(i.get("wins") or 0), \
                i.get("cnt") or 0
            stat = f"{round(100 * w / g)}% · {n}и" if g > 0 else f"{n}и"
            nm = item_names.get(i["item_id"], "")
            return {"item_id": i["item_id"], "name": nm,
                    "copy": item_copy(nm),
                    "games": n,
                    "win_rate": _wr_pct(w, g),
                    "stats": stat,
                    "url": item_url(i["item_id"])}

        # --- руны: рекомендуемая мета (OP.GG) + мои частые руны ---
        # (тот же набор, что уходит в билд пика — см. runes_for_champion)
        try:
            rune, my_runes = runes_for_champion(cache, cid, role)
        except Exception:                              # noqa: BLE001
            rune, my_runes = None, []

        try:
            champ_games = int(cache.player_champ_games(cid, role))
        except Exception:                              # noqa: BLE001
            champ_games = 0
        mine_boots_entry = None
        if my_boots:
            nb = item_names.get(my_boots["item_id"], "")
            mine_boots_entry = {
                "item_id": my_boots["item_id"], "name": nb,
                "copy": item_copy(nb),
                "games": int(my_boots.get("games") or 0),
                "wins": int(my_boots.get("wins") or 0),
                "win_rate": _wr_pct(my_boots.get("wins"),
                                    my_boots.get("games")),
                "url": item_url(my_boots["item_id"])}
        rival_boots_entry = None
        if his_boots:
            rb = his_boots.get("name", "")
            rival_boots_entry = {
                "item_id": his_boots["item_id"], "name": rb,
                "copy": item_copy(rb),
                "win_rate": (float(his_boots["win_rate"])
                             if his_boots.get("win_rate") else None),
                "url": item_url(his_boots["item_id"])}
        rival_items_out = []
        for i in his_items:
            ni = i.get("name") or item_names.get(i["item_id"], "")
            rival_items_out.append({
                "item_id": i["item_id"], "name": ni, "copy": item_copy(ni),
                "win_rate": (float(i["win_rate"])
                             if i.get("win_rate") else None),
                "games": int(i.get("games") or 0),
                "url": item_url(i["item_id"])})
        return {"cid": cid, "name": name, "icon": icon,
                "champ_games": champ_games,
                "mine_bans": mine_bans, "rival_bans": rivals,
                "mine_items": [my_item_row(i) for i in my_items],
                "mine_boots": mine_boots_entry,
                "rival_items": rival_items_out,
                "rival_boots": rival_boots_entry,
                "rune": rune, "my_runes": my_runes}

    mains: list[dict] = []
    for name in pool_names[:4]:
        cid = by_name.get(str(name).lower())
        if cid is not None:
            mains.append(champ_row(cid))
    # сколько матчей реально лежит в персональной истории (для подписи
    # «мои: N игр», чтобы было видно, что это не 30 игр одного патча)
    try:
        mine_games = sum(int(a.get("games") or 0) for a in cache.accounts()
                         if a.get("ok"))
    except Exception:                              # noqa: BLE001
        mine_games = 0
    return {"role": role, "mains": mains, "patch": patch,
            "mine_games": mine_games}


def render_header(draft, config, n, role: str = "") -> str:
    """Заголовок оверлея.

    n — словарь чемпионов из кэша. Раньше третьим аргументом передавали
    len(picks), и строка «враги: ...» падала с AttributeError, как только
    в драфте появлялся хоть один враг, — то есть почти всегда.
    """
    from .lcu import ROLE_RU

    role = role or config.role
    if draft is None:
        return f"роль: {ROLE_RU.get(role, role)}  ·  нет данных драфта"
    bits = [f"роль: {ROLE_RU.get(role, role)}"]
    if draft.enemies:
        bits.append("враги: " + ", ".join(
            getattr(n.get(e), "name", "") or f"#{e}" for e in draft.enemies))
    elif draft.enemy_bans:
        bits.append(f"баны врагов: {len(draft.enemy_bans)}")
    if draft.is_my_turn:
        bits.append("твой ход" if not draft.is_ban_phase else "твой бан")
    bits.append(f"{draft.timer_seconds:.0f}с" if draft.timer_seconds else "")
    return "  ·  ".join(x for x in bits if x)


def render_extra(draft, champs, config, role: str, status: dict | None,
                 pool: list, cache: Cache) -> dict:
    """Всё, что оверлей рисует помимо списка мейнов.

    Собирается здесь, а не в UI, чтобы вёрстка не лезла в кэш и LCU:
    подписывающий слой — это просто словарь.
    """

    def name(cid: int) -> str:
        c = champs.get(cid)
        return getattr(c, "name", "") or f"#{cid}"

    def icon(cid: int) -> str:
        return getattr(champs.get(cid), "icon", "") or ""

    extra: dict = {
        "role": role,
        "role_auto": bool(getattr(draft, "my_role", "")) and
                      config.active_role(draft.my_role) == role,
        "role_manual": config.role,
        "status": status or {},
    }
    if draft is None:
        return extra

    extra["board"] = {
        "my_cell": draft.my_cell,
        "allies": [(s.cid and name(s.cid) or "", s.role, s.is_prepick,
                    s.cell == draft.my_cell)
                   for s in draft.ally_slots],
        "enemies": [(s.cid and name(s.cid) or "", s.role, s.is_prepick, False)
                    for s in draft.enemy_slots],
    }
    extra["bans"] = {
        "ally": [name(c) for c in dict.fromkeys(draft.ally_bans)],
        "enemy": [name(c) for c in dict.fromkeys(draft.enemy_bans)],
    }
    # Совет по бану нужен, только пока у меня ещё есть бан: в фазе пика
    # блока банов нет вовсе, а после своего бана («я уже забанил») совет
    # теряет смысл, даже если другие игроки ещё продолжают банить.
    bans_active = bool(draft.is_ban_phase
                       and not getattr(draft, "my_ban_done", False))
    if bans_active and pool:
        from .scoring import ban_advice

        extra["ban_advice"] = [
            {"cid": p.cid, "name": p.name, "icon": icon(p.cid),
             # винрейт кандидата ПРОТИВ моего пула: counter_dev — среднее
             # (50 - мой_WR против него), значит его WR = 50 + counter_dev
             "win_rate": (round(50.0 + float(p.counter_dev or 0.0), 1)
                          if getattr(p, "counters_used", 0) else None),
             "note": " · ".join(p.notes[:2])}
            for p in ban_advice(pool, draft, champs, cache, config,
                                role=role)
        ]
    # Вторая колонка банов — «с кем я сам проигрываю»: личная статистика
    # из аккаунтов игрока. Общий совет сверху отвечает «кого надо
    # банить по мете», этот — «кто лично ломает мне драфт». Показывается
    # только вместе с советом (фаза бана и мой бан ещё не сделан).
    personal_bans = cache.player_losses(role) if bans_active else []
    if personal_bans:
        p_rows = [row for row in personal_bans
                  if row["losses"] >= 1 and row["games"] >= 2][:3]
        if p_rows:
            extra["personal_bans"] = [
                {"cid": row["opp_id"], "name": name(row["opp_id"]),
                 "icon": icon(row["opp_id"]),
                 # винрейт соперника против меня = доля моих поражений
                 "win_rate": round(100.0 * row["losses"] / row["games"], 1),
                 "losses": row["losses"], "games": row["games"],
                 "note": f"проигрышей {row['losses']}/{row['games']}"}
                for row in p_rows
            ]
    # Блок «вне пула»: топ пиков помимо мейнов для активной роли. Data есть
    # только после расширенного синка, поэтому молча пустой, пока она не
    # собрана (см. sync_role_candidates).
    if pool:
        from .scoring import top_off_pool

        extra["off_pool"] = top_off_pool(pool, draft, champs, cache, config,
                                         role=role)
    return extra


class App:
    def __init__(self, args):
        ensure_dirs()
        self.config = load_config(args.config)
        # 1.3.5: окно шире на ~50% (300→450). Старым конфигам с 300 тоже
        # расширяем: сводка до драфта в узком окне уезжала в кашу из мелких
        # строк. У кему ширина больше — не трогаем.
        try:
            if int(self.config.window.get("width", 450)) < 420:
                self.config.window["width"] = 450
        except (TypeError, ValueError):
            self.config.window["width"] = 450
        # прокени/VPN для всех источников — до любого сетевого вызова
        from . import net
        net.set_proxy(self.config.proxy)
        self.cache = Cache(args.db or DEFAULT_DB)
        self.listener = None

        self.champs, self.pools, self.missing = build_pools(self.config,
                                                            self.cache)
        self.last_sync_summary = ""
        self.last_sync_failed: list = []
        # живое состояние синка — его читает нижний бар оверлея. Пишется из
        # фонового потока, читается из главного: словарь небольшой, обновление
        # целиком перезаписью словаря (update) атомарно под GIL.
        self._sync_state: dict = {
            "running": False, "stage": "", "done": 0, "total": 0, "last": "",
            "net": False, "eta": 0, "start": None,
        }
        self._force_sync = False
        self._hotkey_in_use = self.config.hotkey
        self.refresh_fn = None
        self._alive = True
        self._overlay = None
        self._workers: list[threading.Thread] = []
        # подпись последнего показанного драфта: перерисовываем, только когда
        # состав или фаза действительно изменились
        self._last_sig: tuple = ()
        # последний снимок драфта — запасной состав для экрана загрузки
        self._last_draft = None
        self.tray = None
        log.info("config=%s db=%s", args.config or "по умолчанию",
                 self.cache.path)
        if self.missing:
            say("не найдены чемпионы: " + ", ".join(self.missing))
        # пустой пул — не ошибка: значит, пользователь ещё не выбрал мейнов.
        # В GUI мы просто откроем окно настроек, в --once/--sync скажем об этом.
        self.needs_setup = not self.pools
        if self.needs_setup:
            say("пул пуст — откроются настройки, выбери 5-6 мейнов")
        else:
            for role, pool in self.pools.items():
                say(f"пул {role}: " + ", ".join(p.name for p in pool))

    # ---------- данные ----------
    @property
    def pool(self) -> list:
        """Мейны ручной роли — для --once, --sync и проверки устаревания."""
        return self.pools.get(self.config.role) or next(
            iter(self.pools.values()), [])

    def pool_for(self, role: str) -> list:
        """Мейны роли из драфта. Если под неё пул не заполнен, берём ручной —
        пустой оверлей в драфте хуже, чем список с чужой ролью."""
        return self.pools.get(role) or self.pool

    def active_role(self, draft=None) -> str:
        detected = getattr(draft, "my_role", "") if draft else ""
        role = self.config.active_role(detected)
        if role not in self.pools:
            # роль без пула: пробуем доп. роль (автофилл), затем основную
            for cand in (self.config.role2, self.config.role):
                if cand in self.pools:
                    role = cand
                    break
            else:
                role = next(iter(self.pools), role)
        return role

# ---------- патч-осведомлённое обновление ----------
    # Данные OP.GG после патча меняются заметно, но по времени они ещё
    # «свежие»: если считать только max_age_hours, то после патча приложение
    # до суток будет показывать винрейты и билды, которые уже неактуальны.

    def _pre_draft_extra(self) -> dict:
        """Данные для пре-драфт экрана (если пул не пуст)."""
        try:
            summary = pre_draft_summary(self.cache, self.config,
                                        self.config.role, self.champs)
        except Exception:                          # noqa: BLE001
            log.exception("pre-draft summary failed")
            return {}
        return {"pre": summary} if summary else {}

    def refresh_patch(self, force: bool = False) -> str:
        """Узнаёт текущий патч, но не чаще раза в 6 часов.

        Храним два значения: patch_seen — что сейчас на сервере, patch — под
        какой патч собраны наши данные. Разошлись — пора перекачивать.
        """
        now = time.time()
        if not force:
            last = self.cache.get_state("patch_checked_at")
            try:
                if last and now - float(last) < PATCH_CHECK_EVERY:
                    return self.cache.get_state("patch_seen") or ""
            except (TypeError, ValueError):
                pass
        ver = ch.current_patch()
        self.cache.set_state("patch_checked_at", str(now))
        if ver:
            self.cache.set_state("patch_seen", ver)
        return ver

    def patch_changed(self) -> bool:
        """Вышел ли патч, которого ещё нет в нашей базе."""
        seen = self.cache.get_state("patch_seen")
        known = self.cache.get_state("patch")
        return bool(seen and known and seen != known)

    def needs_sync(self) -> bool:
        """Нужен ли полный синк меты. Без таймера «раз в сутки»: внутри
        одного патча контрпики/синергии/предметы не меняются, поэтому
        перекачиваем только если данных нет, патч реально сменился или
        изменился пул (новый чемпион без данных). Сеть здесь не трогаем."""
        # Только пул активной роли: sync() качает именно config.pool. Раньше
        # здесь перебирались ВСЕ роли (включая support-пул), и чемпионы вроде
        # Lux/Shaco/Morgana навсегда оставались «без данных» — из-за этого
        # needs_sync() был True при каждом запуске и полный синк запускался
        # снова и снова.
        every = list(self.pool_for(self.config.role))
        for p in every:
            if self.cache.last_update(p.cid) is None or \
                    not self.cache.counter_role(p.cid):
                return True
        if self.patch_changed():
            log.info("patch changed: %s -> %s", self.cache.get_state("patch"),
                     self.cache.get_state("patch_seen"))
            return True
        if self.config.items.get("enabled", True):
            for p in every:
                role = self.cache.counter_role(p.cid) or self.config.role
                if not self.cache.has_items(p.cid, role):
                    return True
        return False

    def _draft_active(self) -> bool:
        """Идёт ли сейчас пик-бан — в это время расширенный набор не качаем."""
        try:
            fetch_session(timeout=1.0)
            return True
        except LcuUnavailable:
            return False

    # Честный прогресс-бар: "чемпионы роли jungle: 40/170..." — это done/total.
    _PROG_RE = re.compile(r"(\d+)/(\d+)")

    def _parse_progress(self, msg: str) -> dict:
        """Достаём из строки синка стадию, счётчики, сеть/локально и ETA.

        msg — строка из sync(): «[3/6] Vi: контрпики…» и т.п. ETA считаем от
        фактической скорости (сделанного за время), а не от константы.
        """
        m = self._PROG_RE.search(msg)
        state: dict = {"stage": msg, "net": True}
        if m:
            state["done"] = int(m.group(1))
            state["total"] = int(m.group(2))
        else:
            state["done"] = state["total"] = 0
        if "пропущ" in msg:
            # пропуск (например «идёт драфт») — это не работа с сетью
            state["net"] = False
        now = time.time()
        start = self._sync_state.get("start") or now
        done, total = state["done"], state["total"]
        if done and total and done < total and now > start:
            state["eta"] = int((now - start) / done * (total - done))
        return state

    def _stale_reason(self, role: str, data_patch: str,
                      league_patch: str) -> str | None:
        """Почему статистике нужен апдейт — без сети, только по кэшу.

        Это строка футера, её пересчитывают при каждой перерисовке драфта:
        сеть здесь недопустима. Патч и метки свежести уже лежат в базе.
        """
        if data_patch and league_patch and data_patch != league_patch:
            return f"данные за {data_patch} — вышло {league_patch}"
        max_age = float(self.config.sync.get("max_age_hours", 24))
        for p in [p for pool in self.pools.values() for p in pool]:
            if self.cache.is_stale(p.cid, max_age):
                return "мейны без статистики — обнови"
        if self.config.sync.get("all_champions", True):
            ttl = float(self.config.sync.get(
                "all_champions_ttl_hours", 168))
            if self.cache.all_meta_stale(role, ttl):
                return "вне пула: набор чемпионов роли устарел"
        if not data_patch:
            return "статистика ещё не собрана"
        return None

    def _footer_data(self, role: str) -> dict:
        """Свежесть данных + живой прогресс синка для нижнего бара оверлея."""
        data_patch = self.cache.get_state("patch") or ""
        league_patch = self.cache.get_state("patch_seen") or ""
        info = {
            "data_patch": data_patch,
            "league_patch": league_patch,
            "stale_reason": self._stale_reason(role, data_patch,
                                               league_patch),
        }
        info.update(dict(self._sync_state))
        return info

    def do_sync(self, force=True, progress=None, extended=True) -> None:
        def default(msg):
            say("   " + msg)
        report = sync(self.config, self.cache, force=force,
                      progress=progress or default,
                      draft_active=self._draft_active,
                      extended=extended)
        self.last_sync_summary = report.summary()
        say("Готово: " + self.last_sync_summary)
        self.last_sync_failed = report.failed
        for name, err in report.failed:
            log.warning("sync fail %s: %s", name, err)
            say(f"  ! {name}: {str(err)[:120]}")
        # отметка о проверке патча: теперь needs_sync() не ходит в сеть
        try:
            if report.patch:
                self.cache.set_state("patch_seen", report.patch)
            self.cache.set_state("patch_checked_at", str(time.time()))
        except Exception:                            # noqa: BLE001
            log.debug("patch state save failed", exc_info=True)
        # персональная история игрока и мета-предметы lolalytics: отдельная
        # стадия с собственным TTL (по умолчанию 12 ч) — не тащим при каждом
        # запуске, но и не держим вечно устаревшими
        try:
            p_ok, p_bad = sync_personal(self.config, self.cache,
                                         progress=progress or default,
                                         force=force)
            for name in p_ok:
                say(f"  + {name}")
            for err in p_bad:
                log.info("personal sync: %s", err)
                say(f"  ! {err[:120]}")
        except Exception:                            # noqa: BLE001
            log.exception("personal sync failed")

    def auto_sync_if_needed(self, on_status=None, on_done=None) -> None:
        """Первый запуск / устаревший кэш — обновляем сами, в фоне,
        чтобы окно не ждало сеть."""
        if not self.needs_sync() and not self._force_sync:
            self._personal_sync_if_needed(on_status=on_status, on_done=None)
            self._patch_check_if_needed(on_done=on_done)
            return None

        def worker():
            try:
                self._sync_state.update({
                    "running": True, "stage": "", "done": 0, "total": 0,
                    "last": "", "net": True, "eta": 0, "start": time.time(),
                })
                if on_status:
                    on_status("обновляю статистику с OP.GG…")

                last_post = [0.0, ""]

                def progress(msg):
                    self._sync_state.update(self._parse_progress(msg))
                    if not on_status:
                        return
                    # Не заваливаем Tk сотнями перерисовок: не чаще ~3 раз
                    # в секунду и только когда текст реально изменился.
                    now = time.time()
                    if msg != last_post[1] and now - last_post[0] >= 0.35:
                        last_post[0], last_post[1] = now, msg
                        on_status(msg)

                # extended=False: проход «все чемпионы роли» (сотни запросов)
                # не запускаем на старте — иначе после долгого перерыва
                # обновление висит десятки минут. Его можно догнать вручную:
                # python -m draft --sync (или --force --sync).
                self.do_sync(force=True, progress=progress, extended=False)
                log.info("auto-sync finished")
                summary = self.last_sync_summary or ""
                if on_status:
                    on_status("статистика обновлена: " + summary
                              if summary else "статистика обновлена")
            except Exception as e:                # noqa: BLE001
                log.exception("auto-sync failed")
                if on_status:
                    on_status(f"не удалось обновить: {e}")
            finally:
                self._sync_state.update(
                    {"running": False, "net": False, "eta": 0,
                     "last": self.last_sync_summary or ""})
                # перечитываем пул: после синка могли появиться иконки/метрики
                try:
                    self.champs, self.pools, self.missing = build_pools(
                        self.config, self.cache)
                except Exception:                   # noqa: BLE001
                    pass
                if on_done:
                    on_done()

        t = threading.Thread(target=worker, daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def _patch_check_if_needed(self, on_done=None) -> None:
        """Лёгкая фоновая проверка патча (раз в PATCH_CHECK_EVERY часов).

        Полный синк запускается только если патч реально сменился. Раньше
        любая устаревшая отметка времени гнала пересчёт контрпиков при
        каждом запуске, даже если патч тот же.
        """
        try:
            last = float(self.cache.get_state("patch_checked_at") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if time.time() - last < PATCH_CHECK_EVERY:
            if on_done:
                on_done()
            return None

        def worker():
            try:
                self.refresh_patch(force=True)
                if self.patch_changed():
                    log.info("new patch in background — syncing")
                    self.do_sync(force=True, extended=False)
                    try:
                        self.champs, self.pools, self.missing = \
                            build_pools(self.config, self.cache)
                    except Exception:                 # noqa: BLE001
                        log.debug("rebuild pools failed", exc_info=True)
            except Exception:                         # noqa: BLE001
                log.exception("background patch check failed")
            finally:
                if on_done:
                    on_done()

        t = threading.Thread(target=worker, daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def _personal_sync_if_needed(self, on_status=None, on_done=None) -> None:
        """Личная история игрока — отдельно от меты.

        Мета может быть свежей (сингл не нужен), но личные данные устарели
        или аккаунты только что добавлены — и тогда «мои» строки в сводке
        пустотали. Тянем их своим тихим проходом в фоне.
        """
        accounts = self.config.accounts
        if not (accounts and self.config.source_on("ugg")):
            return None
        try:
            stale = self.cache.player_data_stale(
                float(self.config.sync.get("personal_ttl_hours", 12)))
        except Exception:                            # noqa: BLE001
            stale = True
        if not stale:
            return None

        def worker():
            try:
                if on_status:
                    on_status("обновляю личную статистику…")
                ok, bad = sync_personal(self.config, self.cache,
                                        force=True)
                log.info("personal sync ok=%s bad=%s", ok, bad)
            except Exception:                        # noqa: BLE001
                log.exception("personal sync failed")
            finally:
                if on_done:
                    on_done()

        t = threading.Thread(target=worker, daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def _start_worker(self, target) -> threading.Thread:
        """Запуск короткого фонового воркера с учётом в списке.

        Воркер обязательно попадает в self._workers: teardown() дожидается их
        перед сносом Tk, иначе поток переживёт окно.
        """
        t = threading.Thread(target=target, daemon=True)
        self._workers.append(t)
        t.start()
        return t

    def _join_workers(self, timeout: float = 3.0) -> None:
        """Дожидаемся фоновых синков перед тем, как сносить Tk.

        Воркер может стоять на after() из своего потока; если в этот момент
        окно уничтожить, Tcl роняет весь интерпретатор. Поэтому выход идёт
        через join, а не через «авось успеет».
        """
        alive = [t for t in self._workers if t.is_alive()]
        for t in alive:
            t.join(timeout)
        still = [t for t in alive if t.is_alive()]
        if still:
            log.warning("%d sync thread(s) still running after join",
                        len(still))
        self._workers = [t for t in self._workers if t not in still]

    def _status_sink(self):
        """Куда писать статус синка. Поток синка не главный, поэтому
        текст уходит в очередь оверлея, а не трогает Tk напрямую."""
        return getattr(self, "_status_cb", None)

    def apply_settings(self, refresh=None) -> None:
        """После сохранения настроек перечитываем пул и обновляем оверлей."""
        old_hotkey = self._hotkey_in_use
        self.champs, self.pools, self.missing = build_pools(self.config,
                                                            self.cache)
        self.needs_setup = not self.pools
        if self.missing:
            say("не найдены чемпионы: " + ", ".join(self.missing))
        for role, pool in self.pools.items():
            say(f"пул {role}: " + ", ".join(p.name for p in pool))
        if self.pools:
            role_txt = "авто (по драфту)" if self.config.auto_role \
                else self.config.role
            say(f"роль: {role_txt}, хоткей: {self.config.hotkey}")

        # хоткей меняем на лету: иначе пришлось бы перезапускать приложение
        if self.listener is not None and old_hotkey and \
                old_hotkey != self.config.hotkey:
            self.listener.stop()
            self.listener = HotkeyListener(self.config.hotkey, self.refresh_fn)
            if not self.listener.start():
                say(f"! хоткей не сработал: {self.listener.error}")
            else:
                say(f"хоткей обновлён: {self.config.hotkey}")
        self._hotkey_in_use = self.config.hotkey

        # первый пул только что выбран — статистики для него ещё нет,
        # поэтому запускаем синхронизацию, иначе оверлей останется пустым
        done = refresh or self.refresh_fn
        if self.pools and done:
            self.auto_sync_if_needed(on_status=self._status_sink(),
                                     on_done=self._main_thread(done))
        if refresh:
            refresh()

    def _main_thread(self, fn):
        """Оборачивает вызов так, чтобы он пришёлся на главный поток Tk.

        Синк крутится в отдельном потоке, а трогать виджеты из него нельзя.
        Если приложение уже закрыто — не делаем ничего: после destroy() любое
        касание Tk из этого потока роняет интерпретатор.
        """
        root = getattr(self, "_root", None)
        if root is None:
            return fn

        def safe():
            if not getattr(self, "_alive", True):
                return
            try:
                root.after(0, fn)
            except Exception:                     # noqa: BLE001
                log.debug("gui gone, callback dropped")

        return safe

    def evaluate_now(self):
        try:
            draft = fetch_session()
        except LcuUnavailable as e:
            return None, str(e)
        role = self.active_role(draft)
        pool = self.pool_for(role)
        picks = evaluate(pool, draft, self.champs, self.cache, self.config,
                         role=role)
        # Последний увиденный драфт: по нему экран загрузки (GameStart)
        # может показать запасную доску, если LCU ещё не отдал gameData.
        self._last_draft = draft
        return (picks, draft), None

    def once(self) -> int:
        if self.needs_setup:
            say("Пул пуст — выбери мейнов в настройках (⚙ в оверлее).")
            return 2
        result, err = self.evaluate_now()
        if err:
            say(f"Нет драфта: {err}")
            return 1
        picks, draft = result
        say(render_header(draft, self.config, self.champs,
                          self.active_role(draft)))
        for i, p in enumerate(picks, 1):
            wr = "—" if not p.data_ok else f"{p.est_winrate:.1f}%"
            mark = " [забанен]" if p.banned_by_enemy else ""
            say(f"  {i:>2}. {wr:>6}  {p.name}{mark}")
            if p.notes:
                say(f"      {'; '.join(p.notes)}")
        return 0

    # ---------- оверлей ----------
    def _draft_signature(self, draft) -> tuple:
        """Что именно показываем оверлею — без плавающих секунд.

        Опрос идёт раз в POLL_SECONDS, а пересчитывать имеет смысл, только
        если состав или фаза изменились: за 2 секунды таймер отсчёта меняет
        цифру, но не меняет список мейнов. Без такой проверки список дёргался
        бы и перерисовывался бы на ровном месте.
        """
        if draft is None:
            return ()
        # hovered_champion тоже в подписи: блок предметов строится по нему,
        # и без него билд зависал на первом наведённом чемпе до конца драфта.
        return (
            draft.phase, draft.action_type, draft.is_my_turn,
            draft.is_ban_phase, getattr(draft, "my_ban_done", False),
            tuple(draft.ally_bans), tuple(draft.enemy_bans),
            tuple(draft.ally_picks), tuple(draft.ally_prepicks),
            tuple(draft.enemies), draft.enemy_hovered,
            tuple((s.cid, s.is_prepick, s.role) for s in draft.ally_slots),
            tuple((s.cid, s.is_prepick, s.role) for s in draft.enemy_slots),
            draft.my_champion, draft.my_role, draft.hovered_champion,
            self.active_role(draft),
        )

    def _champ_key_map(self) -> dict:
        """norm-ключ чемпиона (англ. имя или DDragon id из URL иконки) -> cid."""
        from . import scout as _sc
        out: dict = {}
        for cid, ch in (self.champs or {}).items():
            nm = getattr(ch, "name", "")
            if nm:
                out[_sc.norm_champ(nm)] = int(cid)
            ic = getattr(ch, "icon", "") or ""
            stem = ic.rsplit("/", 1)[-1].split(".")[0] if ic else ""
            if stem:
                out[_sc.norm_champ(stem)] = int(cid)
        return out

    def _decorate_scout(self, res: dict, players: list,
                        name_to_id: dict | None = None,
                        active: str = "") -> dict:
        """Дополняет карточки скаута cid/иконкой/англ. именем чемпиона и
        строит схему хитбоксов врагов (модельки с зоной прицела) — её
        оверлей показывает в игре, чтобы было видно, куда целиться Ешкой."""
        from . import scout as _sc
        if not isinstance(res, dict) or not res.get("ok"):
            return res
        kmap = self._champ_key_map()
        if name_to_id:
            for k, v in name_to_id.items():
                kmap.setdefault(_sc.norm_champ(k), v)
        for c in res.get("cards") or []:
            ck = _sc.norm_champ(
                c.get("champion_key") or c.get("champion") or "")
            cid = int(c.get("cid") or kmap.get(ck) or 0)
            ch = (self.champs or {}).get(cid) if cid else None
            c["cid"] = cid
            if ch is not None:
                icon = getattr(ch, "icon", "") or ""
                if icon:
                    c["icon"] = icon
                nm = getattr(ch, "name", "") or ""
                if nm:
                    c["champion"] = nm
        seen: set = set()
        chart: list[dict] = []
        for p in players or []:
            if p.get("team") != "enemy":
                continue
            raw = p.get("champion_key") or p.get("champion") or "?"
            ck = _sc.norm_champ(raw)
            if ck in seen:
                continue
            seen.add(ck)
            cid = int(kmap.get(ck) or 0)
            ch = (self.champs or {}).get(cid) if cid else None
            nm = getattr(ch, "name", "") or str(p.get("champion") or "?")
            rad = _sc.hitbox_radius(ck or nm)
            chart.append({
                "name": nm, "hb": _sc.hitbox_class(ck or nm),
                "radius": rad, "cid": cid, "key": ck,
                "note": _sc.movement_note(ck or nm),
                "icon": getattr(ch, "icon", "") if ch else ""})
        res["sizechart"] = chart
        # Синергия союзников с моим чемпионом (OP.GG: винрейт вместе с Шеном) —
        # левая колонка доски: с кем из союзников лучше взаимодействовать.
        try:
            self_card = None
            if active:
                al = str(active).lower()
                for c in res.get("cards") or []:
                    if str(c.get("riot_id") or "").lower() == al:
                        self_card = c
                        break
            # помечаем свою карточку: портативный режим не берёт себя
            # в «лучшую синергию» и «два лучших винрейта союзников»
            for c in res.get("cards") or []:
                c["is_self"] = bool(self_card is not None and c is self_card)
            cache = getattr(self, "cache", None)
            cfg = getattr(self, "config", None)
            if self_card is not None and cache is not None and \
                    self_card.get("team") == "ally" and self_card.get("cid"):
                self_cid = int(self_card["cid"])
                res["synergy_with"] = self_card.get("champion") or ""
                roles = []
                if cfg is not None:
                    roles.append(cfg.role)
                roles += [r for r in ("jungle", "support", "top", "mid",
                                      "adc") if r not in roles]
                syn: dict = {}
                for r in roles:
                    try:
                        part = cache.synergies(self_cid, r) or {}
                    except Exception:                 # noqa: BLE001
                        part = {}
                    for pid, d in part.items():
                        if pid not in syn and (d or {}).get("win_rate") is not None:
                            syn[pid] = d
                for c in res.get("cards") or []:
                    if c.get("team") != "ally" or c is self_card:
                        continue
                    pid = int(c.get("cid") or 0)
                    d = syn.get(pid)
                    if d and d.get("win_rate") is not None:
                        c["synergy_wr"] = float(d["win_rate"])
                        c["synergy_games"] = d.get("games")
        except Exception:                             # noqa: BLE001
            pass
        return res

    def _name_to_id_map(self) -> dict:
        """norm-имя чемпиона -> championId для скаута."""
        from . import scout as _sc
        out: dict = {}
        for cid, ch in (self.champs or {}).items():
            nm = getattr(ch, "name", "")
            if nm:
                out[_sc.norm_champ(nm)] = int(cid)
        return out

    def _attach_scout_items(self, res: dict, players: list[dict],
                            active: str = "") -> None:
        """Предметы моего чемпиона для игровой панели (под хитбоксами).

        После драфта блок предметов пропадает, а скопировать название в
        магазин по-прежнему нужно — поэтому в скаут кладём тот же
        items_block, что и в пике (мета / мои / линия, с подсказкой и
        копированием по клику).
        """
        try:
            from . import scout as _sc
            cache, cfg = getattr(self, "cache", None), getattr(self, "config", None)
            if not isinstance(res, dict) or not res.get("ok"):
                return
            if cache is None or cfg is None:
                return
            last = getattr(self, "_last_draft", None)
            card = None
            for c in res.get("cards") or []:
                if c.get("is_self"):
                    card = c
                    break
            if card is None and last is not None:
                my_cid = int(getattr(last, "my_champion", 0) or 0)
                if my_cid:
                    for c in res.get("cards") or []:
                        if c.get("team") == "ally" and \
                                int(c.get("cid") or 0) == my_cid:
                            card = c
                            break
            if card is None:
                return
            cid = int(card.get("cid") or 0)
            if not cid:
                return
            role = ""
            try:
                al = str(active or card.get("riot_id") or "").strip().lower()
                for p in players or []:
                    if al and str(p.get("riot_id") or "").strip().lower() == al:
                        role = _sc.role_from_position(p.get("position"))
                        break
                if not role:
                    role = _sc.role_from_position(card.get("position"))
            except Exception:                         # noqa: BLE001
                role = ""
            if not role and last is not None and \
                    int(getattr(last, "my_champion", 0) or 0) == cid:
                role = str(getattr(last, "my_role", "") or "")
            block = items_block(cache, cfg, self.champs, cid, role)
            if block:
                res["items_block"] = block
        except Exception:                             # noqa: BLE001
            log.debug("scout items attach failed", exc_info=True)

    def _loading_roster(self, state: dict):
        """Состав игры из LCU, пока Live Client API ещё не отвечает (загрузка).

        Возвращает (players, me, phase). В фазе GameStart (экран загрузки)
        клиент уже знает всех 10 чемпионов и puuid игроков
        (`/lol-gameflow/v1/session` → gameData), а Live Client API на порту
        2999 поднимается только в самой игре. Имена остальных игроков берём
        у LCU по puuid (по одному GET, кэшируем в state["names"]). Если
        gameData ещё пуст — запасной состав из последнего драфта (чемпионы
        без имён), чтобы оверлей уже переключился на игровую панель.
        """
        from . import lcu, scout
        try:
            flow = lcu.gameflow_session(timeout=1.2)
        except Exception:                             # noqa: BLE001
            flow = None
        if not flow:
            return [], None, ""
        phase = str(flow.get("phase") or "")
        if phase not in lcu.GAME_PHASES:
            return [], None, phase
        try:
            me = lcu.current_summoner(timeout=1.2)
        except Exception:                             # noqa: BLE001
            me = None
        me = me if isinstance(me, dict) else {}
        names_cache = state.setdefault("names", {})
        # новый матч (другой состав) — сбрасываем кэш имён по puuid
        try:
            gd = flow.get("gameData") or {}
            sig_flow = str(gd.get("gameId") or "") + "|" + "|".join(
                sorted(str(s.get("puuid") or "")
                       for s in (gd.get("playerChampionSelections") or [])
                       if isinstance(s, dict)))
            if sig_flow != state.get("flow_sig"):
                state["flow_sig"] = sig_flow
                names_cache.clear()
        except Exception:                             # noqa: BLE001
            pass

        def resolve(puuid):
            key = str(puuid or "")
            if not key:
                return None
            if key in names_cache:
                return names_cache[key]
            try:
                got = lcu.summoner_by_puuid(key, timeout=1.2)
            except Exception:                         # noqa: BLE001
                got = None
            if isinstance(got, dict) and (
                    got.get("gameName") or got.get("displayName")
                    or got.get("name")):
                names_cache[key] = got
            return got

        id_to_champ: dict = {}
        for cid, ch in (self.champs or {}).items():
            nm = getattr(ch, "name", "") or ""
            if nm:
                id_to_champ[int(cid)] = (nm, scout.norm_champ(nm))
        last = getattr(self, "_last_draft", None)
        ally_cids = set()
        enemy_cids = set()
        if last is not None:
            ally_cids = {int(s.cid) for s in (getattr(last, "ally_slots", None)
                                              or []) if getattr(s, "cid", 0)}
            enemy_cids = {int(s.cid) for s in (getattr(last, "enemy_slots", None)
                                               or []) if getattr(s, "cid", 0)}
        players = scout.players_from_gameflow(
            flow, me, id_to_champ, resolve_summoner=resolve,
            ally_cids=ally_cids, enemy_cids=enemy_cids)
        if not players and last is not None:
            players = scout.players_from_draft(last, self.champs)
        return players, me, phase

    def _start_scout_poll(self, overlay) -> None:
        """Скаут лобби в игре: Live Client Data -> профили -> панель оверлея.

        Работает только когда игра реально идёт (Live Client API отвечает),
        один запрос на состав; сеть — в фоновом воркере через кэш, Tk не
        блокируется. Никаких запросов, меняющих клиент, здесь нет.
        """
        from . import scout

        state = {"sig": "", "busy": False, "svc": None, "retry_at": 0.0,
                 "bl_at": 0.0, "bl": None}

        def run_probe():
            """Всё сетевое — только здесь, в фоновом потоке.

            Раньше tick() дёргал live_allgamedata() прямо в Tk-потоке каждые
            3 секунды: если игра не запущена / порт 2999 не отвечает, локальный
            HTTPS висел до таймаута, и окно замирало на секунду-две ровно
            посреди перетаскивания. Теперь Tk-поток не делает сетевых
            вызовов вообще.
            """
            res = None
            try:
                # Блэклист из клиента подтягиваем и без игры (раз в ~15 с):
                # если игрок добавил кого-то в блок после матки, запись
                # появится в blocklist.json автоматически, не дожидаясь
                # следующего лобби.
                now = time.time()
                if now - float(state.get("bl_at") or 0.0) >= 15.0:
                    state["bl_at"] = now
                    if state["svc"] is None:
                        state["svc"] = scout.ScoutService()
                    try:
                        added = scout.sync_from_client(
                            state["svc"].blacklist).get("added") or []
                        if added:
                            log.info("blocklist: добавлено из клиента: %s",
                                     added)
                            if state["sig"]:
                                state["sig"] = ""   # перерисовать скаут
                                state["retry_at"] = 0.0
                    except Exception:                 # noqa: BLE001
                        log.debug("blocklist sync failed", exc_info=True)
                name_to_id = self._name_to_id_map()
                data = scout.live_allgamedata()
                loading = False
                if not data:
                    # Экран загрузки (GameStart): Live Client API на порту
                    # 2999 ещё не поднялся, но состав уже есть у LCU
                    # (gameData). Пока грузится матч, показываем игровую
                    # панель, а не оставшуюся с драфта информацию.
                    players, me, _phase = self._loading_roster(state)
                    if not players:
                        state["sig"] = ""
                        state["retry_at"] = 0.0
                        return
                    loading = True
                    active = ""
                    if isinstance(me, dict) and me.get("gameName"):
                        nm_me = str(me.get("gameName") or "").strip()
                        tg_me = str(me.get("tagLine") or "").strip().lstrip("#")
                        active = f"{nm_me}#{tg_me}" if tg_me else nm_me
                    sig = "load|" + active + "|" + "|".join(sorted(
                        (p.get("riot_id") or p.get("champion_key") or "")
                        for p in players))
                else:
                    players = scout.live_players(data)
                    if not players:
                        return
                    active = scout.active_riot_id(data)
                    sig = active + "|" + "|".join(sorted(
                        p.get("riot_id") or "" for p in players))
                if sig == state["sig"]:
                    if not state["retry_at"] or \
                            time.time() < state["retry_at"]:
                        return
                    state["retry_at"] = 0.0
                state["sig"] = sig
                if state["svc"] is None:
                    state["svc"] = scout.ScoutService()
                if not loading:
                    # Каждый новый матч подтягиваем свежий блэклист из клиента
                    # (read-only GET, ошибки не страшны).
                    try:
                        scout.sync_from_client(state["svc"].blacklist)
                    except Exception:                 # noqa: BLE001
                        log.debug("scout blocklist sync failed", exc_info=True)
                region = scout.region_for_active(active, self.config.accounts)
                res = state["svc"].scout_live(players, region=region,
                                              name_to_id=name_to_id)
                if res and not res.get("practice"):
                    # cid/иконки/англ. имена + схема хитбоксов врагов для Е
                    self._decorate_scout(res, players, name_to_id,
                                         active=active)
                    # предметы моего чемпиона под хитбоксами (для копирования
                    # в магазин уже после входа в игру)
                    self._attach_scout_items(res, players, active=active)
                    if loading:
                        res["loading"] = True
                        res["title"] = ("Скаут"
                                        + (f" · {res.get('region')}"
                                           if res.get("region") else "")
                                        + " · загрузка…")
                if res and res.get("practice"):
                    state["retry_at"] = 0.0
                    if self._alive and not getattr(overlay, "dead", False):
                        from . import scout as _sc
                        seen, bots, chart = set(), [], []
                        for p in players:
                            if not p.get("is_bot") or \
                                    p.get("team") != "enemy":
                                continue
                            nm = p.get("champion") or "?"
                            if nm in seen:
                                continue
                            seen.add(nm)
                            key = p.get("champion_key") or nm
                            hb = _sc.hitbox_class(key)
                            rad = _sc.hitbox_radius(key)
                            bots.append(f"{nm} [{hb} {rad:g}]")
                            cid = name_to_id.get(_sc.norm_champ(key))
                            ch = (self.champs or {}).get(cid) if cid else None
                            chart.append({
                                "name": nm, "hb": hb, "radius": rad,
                                "cid": cid or 0,
                                "key": _sc.norm_champ(key),
                                "note": _sc.movement_note(key),
                                "icon": getattr(ch, "icon", "") if ch else ""})
                        lines = [
                            "жёлтая зона = хитбокс на земле под ногами "
                            "(радиус с LoL Wiki), красная точка — центр",
                            "целься в зону под ногами, а не в голову/плащ; "
                            "своих и союзников схема не трогает",
                        ]
                        if bots:
                            lines.append("враги: " + " · ".join(bots[:10]))
                        try:
                            overlay.post_scout({
                                "title": "Тренировка/боты · хитбоксы",
                                "cards": [], "loaded": 0, "sizechart": chart,
                                "plan": {"lines": lines}})
                        except Exception:                 # noqa: BLE001
                            pass
                    return
                # Ни один профиль не загрузился (нет сети/прокси) — повторим
                # позже, но не чаще раза в 20 секунд (на экране загрузки — 6 с).
                if res and not res.get("loaded"):
                    state["retry_at"] = time.time() + (6.0 if loading else 20.0)
            except Exception:                         # noqa: BLE001
                log.exception("scout worker failed")
            finally:
                state["busy"] = False
            if not res or not self._alive or getattr(overlay, "dead", False):
                return
            try:
                overlay.post_scout(res)
            except Exception:                         # noqa: BLE001
                log.exception("scout post failed")

        def tick():
            if not self._alive or getattr(overlay, "dead", False):
                return
            try:
                overlay.root.after(int(scout.SCOUT_POLL_SECONDS * 1000), tick)
            except Exception:                         # noqa: BLE001
                return
            if state["busy"]:
                return
            if state["sig"] and state["retry_at"] and \
                    time.time() < state["retry_at"]:
                return
            state["busy"] = True
            self._start_worker(run_probe)

        try:
            overlay.root.after(1500, tick)
        except Exception:                             # noqa: BLE001
            log.exception("scout poll start failed")

    def scout_once(self) -> int:
        """`--scout`: разовый отчёт по текущей игре в консоль."""
        from . import scout

        data = scout.live_allgamedata()
        if not data:
            print("Скаут: игра сейчас не идёт (Live Client API не отвечает).")
            return 1
        players = scout.live_players(data)
        active = scout.active_riot_id(data)
        region = scout.region_for_active(active, self.config.accounts)
        name_to_id = {}
        for cid, ch in (self.champs or {}).items():
            nm = getattr(ch, "name", "")
            if nm:
                name_to_id[scout.norm_champ(nm)] = int(cid)
        svc = scout.ScoutService()
        res = svc.scout_live(players, region=region,
                             name_to_id=name_to_id)
        print(scout.report_text(res))
        return 0 if res.get("ok") else 1

    def _poll_draft(self, overlay) -> None:
        """Пересчёт драфта по таймеру, запуск — из главного потока.

        Опрос намеренно НЕ крутится в отдельном постоянном потоке: такой
        поток периодически берёт сильную ссылку на оверлей, и если главный
        поток в этот момент сносит окно, последним владельцем Tk-объектов
        становится он, а сборщик мусора удаляет их не из главного потока —
        «Tcl_AsyncDelete: async handler deleted by the wrong thread».

        Здесь же применяется уже проверенный приём синхронизации: таймер
        только запускает разовый воркер, воркер кладёт результат в очередь
        оверлея, рисование делает главный поток в _pump(). Воркер короткий,
        и teardown() его дожидается.
        """
        if not self._alive or getattr(overlay, "dead", False):
            return

        def schedule_poll():
            """Планирует следующий тик. Вызывается только из главного потока."""
            root = getattr(self, "_root", None)
            if root is None or not self._alive:
                return
            try:
                root.after(int(POLL_SECONDS * 1000), self._poll_draft,
                           overlay)
            except Exception:                       # noqa: BLE001
                log.debug("таймер опроса не установлен")

        def worker():
            # Ни одного вызова Tk: только чтение флага и queue.put внутри
            # _post_view. Следующий тик уже запланирован выше — из главного
            # потока, из воркера root.after() вызывать нельзя.
            if not self._alive:
                return
            if overlay.visible and not self.needs_setup:
                result, err = self.evaluate_now()
                draft = result[1] if result else None
                sig = self._draft_signature(draft)
                if sig and sig != self._last_sig:
                    self._last_sig = sig
                    # Пишем только на смену состояния: за драфт это десятки
                    # строк, а не тысячи. Нужен факт «что в тот момент видел
                    # клиент и что показало окно», а не каждый тик.
                    if err:
                        s = str(err)
                        trace.event("poll", ok=False, err=s)
                        # Временные состояния (переходы в LCU, драфт в прогрессе)
                        # не считаем ошибкой отрисовки: оставляем предыдущее
                        # состояние, чтобы окно не моргало при каждом тике.
                        transient = ("InProgress", "404", "не удалось достучаться",
                                     "GameFlow")
                        if any(t in s for t in transient):
                            schedule_poll()
                            self._start_worker(worker)
                            return
                    else:
                        picks, _ = result
                        trace.event(
                            "poll", ok=True,
                            state=trace.draft_snapshot(draft, self.champs),
                            allies=[trace.describe(c, self.champs)
                                    for c in draft.allies],
                            enemies=[trace.describe(c, self.champs)
                                     for c in draft.enemies],
                            top=[p.name for p in picks[:3]])
                    self._post_view(overlay, result, err, self.config,
                                    self.champs, self.cache)

        schedule_poll()
        self._start_worker(worker)

    def _post_view(self, overlay, result, err, config, champs, cache) -> None:
        """Разбор результата опроса и отправка в очередь оверлея.

        Только сбор словарей и queue.put — ни одного вызова Tk.
        """
        if err:
            # Транзиентные уже отсеяны в воркере — сюда попадает настоящий
            # статус: нет драфта / клиент не запущен / поломка.
            calm, text = ready_message(str(err))
            overlay.post_status(text) if calm else overlay.post_error(text)
            return
        picks, draft = result
        role = self.active_role(draft)
        header = render_header(draft, config, champs, role)
        extra = render_extra(draft, champs, config, role,
                             self.current_status(), self.pool_for(role),
                             cache)
        extra["footer"] = self._footer_data(role)
        # Подсказку по бану рисуем только в фазе бана, иначе она пустая.
        overlay.post(picks, header, build_for_pick(draft, cache, config,
                                                   champs), extra)

    def current_status(self) -> dict:
        """Состояние клиента для строки статуса: запущен ли и в драфте ли."""
        from .lcu import client_status

        try:
            return client_status()
        except Exception:                           # noqa: BLE001
            return {"level": "warn", "detail": "клиент недоступен"}

    def run_ui(self, force_sync=False):
        from .ui import DraftOverlay

        # on_refresh назначаем ниже: замыкания должны быть определены раньше,
        # чем оверлей начнёт по ним обращаться.
        overlay = DraftOverlay(self.config)
        def refresh():
            t0 = time.time()
            trace.event("hotkey", hotkey=self.config.hotkey)
            result, err = self.evaluate_now()
            ms = (time.time() - t0) * 1000
            if err:
                s = str(err)
                trace.event("hotkey_result", ok=False, err=s, ms=round(ms))
                transient = ("InProgress", "404", "не удалось достучаться",
                             "GameFlow")
                if any(t in s for t in transient):
                    overlay.show()
                    return
                # Идёт загрузка или игра: драфта уже нет, но перекрывать
                # игровую панель скаута статусом «жду драфт» с пре-драфт
                # сводкой нельзя — просто показываем окно как есть.
                try:
                    from . import lcu as _lcu
                    if str(self.current_status().get("phase") or "") in \
                            _lcu.GAME_PHASES:
                        overlay.show()
                        return
                except Exception:                     # noqa: BLE001
                    pass
                # «нет драфта» и «клиент не запущен» — не поломка, а ожидание:
                # прятать окно нельзя (жмыханье F8 выглядит мёртвым), а рисовать
                # это красной ошибкой — внушать, что приложение сломалось.
                calm, text = ready_message(s)
                overlay.show()
                if calm:
                    overlay.post_status(text, self._pre_draft_extra())
                else:
                    overlay.post_error(text)
                return
            picks, draft = result
            role = self.active_role(draft)
            header = render_header(draft, self.config, self.champs, role)
            header += f"  ·  {ms:.0f} мс"
            extra = render_extra(draft, self.champs, self.config, role,
                                 self.current_status(), self.pool_for(role),
                                 self.cache)
            extra["footer"] = self._footer_data(role)
            build = build_for_pick(draft, self.cache, self.config, self.champs)
            overlay.post(picks, header, build, extra)
            overlay.show()
            # Что показали окну — целиком. Это и есть разбор жалобы: видно и
            # состав, и подсказку по бану, и её отсутствие.
            trace.event("hotkey_result", ok=True, ms=round(ms),
                        state=trace.draft_snapshot(draft, self.champs),
                        role=role,
                        header=header,
                        picks=[[p.name, p.est_winrate, p.notes]
                               for p in picks],
                        build={k: build[k] for k in ("name", "locked")
                               if build and k in build},
                        bans=[[trace.describe(c, self.champs)
                               for c in draft.ally_bans],
                              [trace.describe(c, self.champs)
                               for c in draft.enemy_bans]],
                        allies=[trace.describe(c, self.champs)
                                for c in draft.allies],
                        enemies=[trace.describe(c, self.champs)
                                 for c in draft.enemies],
                        ban_advice=[a.get("name", "")
                                    for a in extra.get("ban_advice", [])],
                        extra_keys=sorted(extra))

        def refresh_quiet():
            """Перерисовка только если окно видно — иначе зачем читать LCU."""
            if not overlay.visible:
                return
            result, err = self.evaluate_now()
            if err:
                return
            picks, draft = result
            role = self.active_role(draft)
            extra = render_extra(draft, self.champs, self.config, role,
                                 self.current_status(),
                                 self.pool_for(role), self.cache)
            extra["footer"] = self._footer_data(role)
            overlay.post(picks,
                         render_header(draft, self.config, self.champs,
                                       role),
                         build_for_pick(draft, self.cache, self.config,
                                        self.champs),
                         extra)

        settings_wnd = {"w": None}

        def open_settings():
            # один экземпляр: левый клик по трею / ⚙ несколько раз подряд
            # не должны штабелировать окна. Повторный вызов поднимает уже
            # открытое окно.
            from .settings_ui import SettingsWindow

            w = settings_wnd["w"]
            if w is not None:
                try:
                    if w.top.winfo_exists():
                        w.top.lift()
                        w.top.focus_force()
                        return
                except Exception:                   # noqa: BLE001
                    pass
            w = SettingsWindow(overlay.root, self.config, self.cache,
                               self.champs, on_save=self.apply_settings)
            settings_wnd["w"] = w

        quitting = {"v": False}

        def teardown():
            """Гасим всё, что живёт вне Tk: хоткей и фоновые колбэки.

            Вызывается и из quit_app, и из on_gone — окно могут снести мимо
            нас (диспетчер задач, перезагрузка), а хоткей тогда остался бы
            висеть в системе и держать процесс.
            """
            if quitting["v"]:
                return
            quitting["v"] = True
            self._alive = False
            if self.tray is not None:
                try:
                    self.tray.stop()
                except Exception:                   # noqa: BLE001
                    log.exception("tray stop failed")
                self.tray = None
            if self.listener is not None:
                try:
                    self.listener.stop()
                except Exception:                   # noqa: BLE001
                    log.exception("listener stop failed")
                self.listener = None
            # ждём синк ДО destroy(): иначе он дёрнет after() в мёртвый Tk
            self._join_workers()
            # Рвём циклы App <-> overlay. Иначе сборщик мусора выбирает их
            # в фоновом потоке синка, а удалять Tk-объекты можно только из
            # главного: иначе Tcl падает с Tcl_AsyncDelete.
            overlay.on_refresh = None
            overlay.on_settings = None
            overlay.on_quit = None
            overlay.on_gone = None
            # refresh_fn замыкает на overlay, а его держит и фоновый поток
            self.refresh_fn = None
            self._status_cb = None
            self._root = None
            self._overlay = None

        def quit_app():
            """×, ПКМ→Выход и Q.

            Важно: здесь не зовём overlay.quit() — тот сам вызывает on_quit,
            и получилась бы бесконечная рекурсия. Гасим ссылку и сносим
            окно напрямую, заодно освобождая хоткей.
            """
            teardown()
            overlay.on_quit = None
            overlay.on_gone = None
            try:
                overlay.root.destroy()
            except Exception:                       # noqa: BLE001
                log.exception("root destroy failed")

        overlay.on_refresh = refresh_quiet
        overlay.on_settings = open_settings
        overlay.on_quit = quit_app
        overlay.on_gone = teardown
        self._status_cb = overlay.post_status
        self._root = overlay.root
        # сильная ссылка: пока жив App, жив и Tk-объект, иначе gc может
        # удалить его из фонового потока (см. teardown)
        self._overlay = overlay

        self.refresh_fn = refresh
        # синк идёт в отдельном потоке, а трогать Tk можно только из
        # главного — возвращаемся в него через after()
        def after_startup_sync():
            """Стартовый синк дошёл до конца — показываем готовность.

            Раньше окно после синка исчезало молча через пару секунд:
            «обновлено» на миг — и пропало. Молчаливое исчезновение выглядело
            как поломка, хотя приложение как раз готово ждать драфт. Теперь
            окно остаётся на экране и явно говорит, что ждёт; убрать его можно
            Esc или треем. Если драфт уже идёт — рисуем состав.
            """
            try:
                fetch_session()
            except LcuUnavailable as e:
                draft_ok = False
                _, waiting = ready_message(str(e))
            else:
                draft_ok = True
                waiting = "готов: жду драфт"
            if draft_ok:
                refresh()
                return
            # Если сейчас идёт загрузка или игра, не затираем игровую панель
            # скаута статусом ожидания драфта с большой сводкой до драфта.
            try:
                from .lcu import client_status, GAME_PHASES
                if str(client_status().get("phase") or "") in GAME_PHASES:
                    return
            except Exception:                       # noqa: BLE001
                pass
            # Итог синка (сколько обновилось, сколько «появится позже») не
            # примешиваем — строка обязана оставаться однострочной. Он в логе,
            # а футер покажет, когда данные реально устареют.
            overlay.post_status(waiting, self._pre_draft_extra())

        def sync_then_refresh():
            self._force_sync = force_sync
            # обновление пойдёт — показываем окно сразу, иначе запуск выглядит
            # как «молчащий» экзешник: никакого бара, никаких дат, и неясно,
            # делает ли фон что-то вообще
            if self.needs_sync() or self._force_sync:
                overlay.post_status("обновляю статистику с OP.GG…")
                overlay.show()
            self.auto_sync_if_needed(on_status=overlay.post_status,
                                     on_done=self._main_thread(
                                         after_startup_sync))
        # Значок в трее: оверлей без заголовка и без кнопки закрытия, поэтому
        # «обратный адрес» к приложению должен быть всегда.
        try:
            from .tray import TrayIcon
            from .version import APP_NAME, VERSION

            tray = TrayIcon(f"{APP_NAME} {VERSION}",
                            on_restore=lambda: overlay.show(),
                            on_settings=open_settings,
                            on_quit=quit_app)
            if tray.start():
                self.tray = tray
        except Exception:                           # noqa: BLE001
            log.exception("tray init failed — закрыть можно только хоткеем")
            self.tray = None

        # Опрос драфта по таймеру: чужие баны и пре-пики меняют расчёт, а
        # ждать следующего нажатия хоткея нельзя.
        self._last_sig = ()
        self._poll_draft(overlay)
        if not self.needs_setup:
            self._start_scout_poll(overlay)

        self.listener = HotkeyListener(self.config.hotkey, refresh)
        self._hotkey_in_use = self.config.hotkey
        if not self.listener.start():
            say(f"! {self.listener.error}")
            say("  запасной вариант: держи окно клиента и жми Пробел.")

        say(f"Готово. Хоткей: {self.config.hotkey}. "
            f"Настройки — ⚙ или ПКМ по окну. Выход — × или Q.")

        # первый запуск / устаревший кэш: обновляем сами в фоне
        self._force_sync = force_sync
        sync_then_refresh()

        if self.needs_setup:
            # пустое окно бесполезно — сразу спрашиваем мейнов
            overlay.post_status("выбери роль и мейнов")
            overlay.root.after(150, open_settings)
            overlay.root.mainloop()
            return overlay

        refresh()          # первый показ сразу
        overlay.root.mainloop()
        return overlay      # возвращаем для тестов


def main(argv=None) -> int:
    setup_logging()
    ap = argparse.ArgumentParser(prog="draft",
                                 description="LoL Draft Assistant")
    ap.add_argument("--sync", action="store_true",
                    help="обновить статистику с OP.GG и выйти")
    ap.add_argument("--force", action="store_true",
                    help="обновить статистику при запуске, даже если кэш свежий")
    ap.add_argument("--once", action="store_true",
                    help="разовый расчёт в консоль")
    ap.add_argument("--scout", action="store_true",
                    help="скан текущей игры (скаут лобби) в консоль")
    ap.add_argument("--block", nargs="+", metavar="ID",
                    help="добавить Riot ID (Name#TAG) в личный блэклист")
    ap.add_argument("--unblock", nargs="+", metavar="ID",
                    help="убрать Riot ID из личного блэклиста")
    ap.add_argument("--blocklist", action="store_true",
                    help="показать личный блэклист")
    ap.add_argument("--blocklist-sync", action="store_true",
                    help="попробовать подтянуть блэклист из клиента (LCU)")
    ap.add_argument("--config", help="путь к config.json")
    ap.add_argument("--db", help="путь к sqlite-базе")
    args = ap.parse_args(argv)

    try:
        if not acquire_single_instance():
            # Второй экземпляр не молчит и не просто ругается: он поднимает
            # уже запущенное окно. Раньше здесь был диалог, после которого
            # живой оверлей всё равно оставался не там, где его ищут.
            from .tray import surface_existing
            from .version import APP_NAME, VERSION

            if surface_existing(f"{APP_NAME} {VERSION}"):
                return 0
            notify("Приложение уже запущено — значок в трее, "
                   "ПКМ по нему → Показать оверлей или Выход.")
            return 0
        app = App(args)
    except SystemExit:
        raise
    except Exception as e:                     # noqa: BLE001
        log.exception("startup failed")
        notify(f"Не удалось запустить:\n{e}", error=True)
        return 1

    if args.block or args.unblock or args.blocklist or args.blocklist_sync:
        from . import scout

        bl = scout.Blacklist()
        if args.block:
            for rid in args.block:
                got = bl.add(rid)
                print(f"В блэклист: {got}" if got
                      else f"Не понял Riot ID: {rid} (нужно Name#TAG)")
        if args.unblock:
            for rid in args.unblock:
                print(f"Убран: {rid}" if bl.remove(rid)
                      else f"Не было в списке: {rid}")
        if args.blocklist_sync:
            res = scout.sync_from_client(bl)
            if res.get("ok"):
                print(f"Клиент отдал {len(res.get('ids') or [])} ID "
                      f"({res.get('path')}); добавлено: "
                      f"{len(res.get('added') or [])}")
            else:
                print("Не вышло: " + str(res.get("error") or "нет данных"))
        if args.blocklist:
            print(f"Блэклист (метка «{bl.label}»), {len(bl.ids())} шт.:")
            for rid in bl.ids():
                print("  " + rid)
        return 0
    if args.scout:
        return app.scout_once()
    if args.sync:
        app.do_sync(force=True)
        notify("Синхронизация завершена:\n" + app.last_sync_summary)
        return 0
    if args.once:
        return app.once()
    app.run_ui(force_sync=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
