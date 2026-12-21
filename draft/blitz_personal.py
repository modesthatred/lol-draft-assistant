"""Личная история матчей через Blitz API (вместо u.gg, который отдаёт 403).

Возвращает строки в формате u.gg-матчей, чтобы существующие
aggregate_losses / personal_items / save_player_matches работали без правок.

Blitz отдаёт не больше 100 матчей на аккаунт (список `/lol/match_list`).
Берём из них рейтинговые (соло/флекс) и режем по сезонам: сначала текущий
сезон (календарный год), а если в нём меньше лимита — добираем прошлым
сезоном. Так личная статистика банов не строится на 30 играх одного патча.
"""
from __future__ import annotations

import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from . import net
from .scout import norm_region

API = "https://lol.v2.iesdev.com"
_ROLE = {"TOP": 1, "JUNGLE": 2, "MIDDLE": 3, "BOTTOM": 4, "UTILITY": 5}
PROFILE = "https://blitz.gg/lol/profile/{r}/{n}-{t}"
RANKED_QUEUES = (420, 440)          # ranked solo/duo и ranked flex
DEFAULT_LIMIT = 100


def profile_url(region: str, name: str, tag: str) -> str:
    return PROFILE.format(r=norm_region(region), n=name.strip(),
                          t=tag.strip().lstrip("#"))


def season_of(ts_ms) -> int:
    """Сезон матча = календарный год (сезон 2026 идёт в 2026 году)."""
    try:
        return dt.datetime.fromtimestamp(int(ts_ms or 0) / 1000).year
    except (TypeError, ValueError, OSError, OverflowError):
        return 0


def select_history(rows: list, limit: int = DEFAULT_LIMIT,
                   now: float | None = None) -> list:
    """Последние матчи в рамках текущего сезона.

    Если в текущем сезоне набралось меньше `limit` матчей — добираем
    предыдущим сезоном (и только им: позапрошлый уже неинтересен).
    Возвращает список от новых к старым.
    """
    limit = max(1, int(limit))
    cur_year = dt.datetime.fromtimestamp(
        time.time() if now is None else now).year
    ordered = sorted(rows, key=lambda r: -int(r.get("gameCreation") or 0))
    cur = [r for r in ordered if season_of(r.get("gameCreation")) == cur_year]
    if len(cur) >= limit:
        return cur[:limit]
    prev = [r for r in ordered
            if season_of(r.get("gameCreation")) == cur_year - 1]
    return (cur + prev)[:limit]


def _get(path: str, timeout: float = 15.0):
    return net.get_json(API + path, timeout=timeout, retries=1)


def _row(match: dict, puuid: str, name: str, tag: str) -> dict | None:
    info = (match or {}).get("info") or {}
    parts = info.get("participants") or []
    me = None
    for p in parts:
        if puuid and p.get("puuid") == puuid:
            me = p
            break
    if me is None:
        for p in parts:
            gn = str(p.get("riotIdGameName") or p.get("summonerName") or "")
            tg = str(p.get("riotIdTagline") or "")
            if gn.lower() == name.strip().lower() and \
                    (not tg or tg.lower() == tag.strip().lstrip("#").lower()):
                me = p
                break
    if me is None:
        return None
    my_team = me.get("teamId")
    my_role = _ROLE.get(str(me.get("teamPosition") or "").upper()) or \
        _ROLE.get(str(me.get("individualPosition") or "").upper()) or 7
    ents = []
    for p in parts:
        pos = str(p.get("teamPosition") or p.get("individualPosition") or "")
        ents.append({"championId": int(p.get("championId") or 0),
                     "role": _ROLE.get(pos.upper(), 7),
                     "teamId": p.get("teamId")})
    items = [int(me.get(f"item{i}") or 0) for i in range(7)]
    return {"win": bool(me.get("win")), "championId": int(me.get("championId") or 0),
            "role": my_role, "items": [i for i in items if i],
            "teamA": ents, "teamB": [{"teamId": my_team}], "gameCreation":
            int(info.get("gameCreation") or 0)}


def matches(region: str, name: str, tag: str,
            limit: int = DEFAULT_LIMIT,
            now: float | None = None,
            row_cache: dict | None = None) -> list:
    """Матчи аккаунта (ranked solo/duo) в формате u.gg-строк.

    Берём все рейтинговые матчи из последних 100 матчей Blitz (а не только
    30, как раньше) и отбираем по сезонам: текущий сезон, а при нехватке
    до `limit` — ещё и предыдущий.

    row_cache — изменяемый словарь {match_id: строка} между запусками:
    уже разобранные матчи не запрашиваются заново (100 деталей матчей на
    каждый синк — это долго). Нерейтинговые помечаются {"_skip": 1}.
    """
    r = norm_region(region)
    nm = quote(name.strip(), safe="")
    tg = quote(tag.strip().lstrip("#"), safe="")
    acc = _get(f"/riot_account/lol/{r}/{nm}/{tg}", timeout=12.0)
    puuid = str(((acc or {}).get("account") or {}).get("puuid") or "")
    raw = _get(f"/lol/match_list/{r}/{nm}/{tg}", timeout=12.0)
    ids = [str(k) for k in
           (raw.keys() if isinstance(raw, dict) else raw or [])]
    rc = row_cache if row_cache is not None else {}

    rows = []
    todo = []
    for mid in ids:
        if mid in rc:
            cached = rc[mid]
            if isinstance(cached, dict) and not cached.get("_skip") \
                    and cached.get("gameCreation") is not None:
                rows.append(cached)
            continue
        todo.append(mid)

    def load(mid):
        try:
            return _get(f"/lol/match/{mid}", timeout=15.0), True
        except Exception:                              # noqa: BLE001
            return None, False

    if todo:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for mid, (m, ok) in zip(todo, ex.map(load, todo)):
                if not ok:
                    continue          # сбой сети: не кэшируем, повторим позже
                q = int(((m or {}).get("info") or {}).get("queueId") or 0)
                if q not in RANKED_QUEUES:
                    rc[mid] = {"_skip": True}
                    continue
                row = _row(m, puuid, name, tag)
                if row is None:
                    rc[mid] = {"_skip": True}
                    continue
                rc[mid] = row
                rows.append(row)

    # чистим из кэша матчи, которых больше нет в списке аккаунта
    if row_cache is not None:
        alive = set(ids)
        for mid in [k for k in rc if k not in alive]:
            del rc[mid]
    return select_history(rows, limit=limit, now=now)
