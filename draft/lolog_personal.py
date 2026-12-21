# -*- coding: utf-8 -*-
"""Личная история матчей через LeagueOfGraphs (полный сезон, без лимита 100).

Почему не Blitz/u.gg: u.gg отдаёт 403, Blitz — ровно 100 последних матчей,
а OP.GG — окно ~100 матчей. LeagueOfGraphs через AJAX-эндпоинт
`/partial/summoner/recent/{region}/{lolog_id}/{cursor}` отдаёт страницы по
10 матчей без ограничения в 100: можно выгрузить весь сезон (и прошлый).
Cloudflare partial-запросы пропускает (нужен заголовок X-Requested-With).

В строке матча есть всё для личной статистики: gameId, точное время
(gameCreation из tooltipData), очередь, мой чемпион, роль, победа/поражение,
предметы (6 + тринкет; лишний Control Ward 2055 отбрасываем), обе команды
по 5 (чемпион + роль). Строки приводятся к формату `draft/ugg.py`
(`aggregate_losses` / `personal_items`) — дальше используется тот же путь
сохранения, что и для Blitz.

`lolog_id` — числовой id саммонера на LeagueOfGraphs (не puuid!); для
аккаунтов из конфига он хранится в поле `lolog_id` (или берётся из
DEFAULT_LOLOG_IDS). Если id нет или источник недоступен — вызывающий код
откатывается на Blitz (100 последних матчей).

Кэш разобранных матчей — таблица `lolog_match_rows` в data/draft.db:
повторный синк докачивает только новые страницы (обычно 1 запрос).
"""
from __future__ import annotations

import datetime as dt
import html as hm
import re
import time

from . import net

LOLOG = "https://www.leagueofgraphs.com"
RANKED_QUEUES = (420, 440)

# числовой id LeagueOfGraphs для аккаунтов из конфига (Riot puuid не подходит)
DEFAULT_LOLOG_IDS = {
    ("ru", "глубокая гавань", "ru1"): 282674912,
    ("euw", "modesthate", "euw"): 398891239,
}

QUEUE_ID_BY_NAME = {
    "Ranked Solo/Duo": 420,
    "Ranked Flex": 440,
    "Normal (Draft Pick)": 400,
    "Normal (Blind Pick)": 430,
    "Normal (Swiftplay)": 480,
    "Normal (Quickplay)": 490,
    "ARAM": 450,
    "ARAM: Mayhem": 2400,
    "Clash": 720,
    "Arena": 1700,
    "Ranked 5s": 710,
    "Intermediate": -1,
}
ROLE_INT = {"top": 1, "jungle": 2, "middle": 3, "adc": 4, "support": 5}
ROLE_RIOT = {"top": "TOP", "jungle": "JUNGLE", "middle": "MIDDLE",
             "adc": "BOTTOM", "support": "UTILITY"}
PLATFORM = {"ru": "RU", "euw": "EUW1", "eune": "EUN1", "tr": "TR1",
            "na": "NA1", "br": "BR1", "lan": "LA1", "las": "LA2",
            "kr": "KR", "jp": "JP1", "oce": "OC1", "vn": "VN2",
            "tw": "TW2", "sg": "SG2", "th": "TH2", "ph": "PH2", "me": "ME1"}
_LOLOG_REGION = {"euw1": "euw", "eun1": "eune", "na1": "na", "br1": "br",
                 "la1": "lan", "la2": "las", "oc1": "oce", "tr1": "tr",
                 "jp1": "jp", "ru1": "ru"}


class LologError(RuntimeError):
    """LeagueOfGraphs не ответил / нет lolog_id / сломалась вёрстка."""


def lolog_region(region: str) -> str:
    code = str(region or "").strip().lower()
    if code in _LOLOG_REGION:
        return _LOLOG_REGION[code]
    if code.endswith("1") and len(code) > 3:
        return code[:-1]
    return code or "ru"


def lolog_id(acc: dict) -> int | None:
    """Числовой id саммонера на LeagueOfGraphs для аккаунта (или None)."""
    try:
        v = int(acc.get("lolog_id") or 0)
    except (TypeError, ValueError):
        v = 0
    if v > 0:
        return v
    key = (lolog_region(acc.get("region", "")),
           str(acc.get("name", "")).strip().lower(),
           str(acc.get("tag", "")).strip().lstrip("#").lower())
    return DEFAULT_LOLOG_IDS.get(key)


# ------------------------------------------------------------------ парсинг
def parse_tooltip_timestamps(body: str) -> dict[int, int]:
    """tooltipData JSON: 'match-<id>': '<span data-timestamp="<ms>">...'."""
    m = re.search(
        r'<script type="application/json" id="tooltipData">(.*?)</script>',
        body, re.S)
    out: dict[int, int] = {}
    if not m:
        return out
    import json
    try:
        td = json.loads(m.group(1))
    except Exception:                                  # noqa: BLE001
        return out
    for k, v in (td or {}).items():
        if isinstance(k, str) and k.startswith("match-"):
            ts = re.search(r'data-timestamp=\\?"(\d+)', str(v or ""))
            if ts and k[6:].isdigit():
                out[int(k[6:])] = int(ts.group(1))
    return out


def parse_row(row: str) -> dict | None:
    m = re.search(r'/match/([a-z0-9]+)/(\d+)', row)
    if not m:
        return None
    d: dict = {"region": m.group(1), "game_id": int(m.group(2))}
    p = re.search(r'/match/[a-z0-9]+/\d+#participant(\d+)', row)
    d["self_participant"] = int(p.group(1)) if p else None
    d["remake"] = "lolg-mh__row--remade" in row[:200]
    d["win"] = bool(re.search(r'lolg-mh__row--win', row[:200])) \
        and not d["remake"]
    res = re.search(r'lolg-mh__result">([^<]+)<', row)
    d["result"] = res.group(1) if res else None
    q = re.search(r'lolg-mh__queue[^>]*tooltip="([^"]+)"', row) or \
        re.search(r'lolg-mh__c-sub requireTooltip"[^>]*tooltip="([^"]+)"',
                  row)
    d["queue_name"] = hm.unescape(q.group(1)) if q else None
    d["queue_id"] = QUEUE_ID_BY_NAME.get(d["queue_name"] or "")
    c = re.search(
        r'lolg-mh__portrait"><img[^>]*alt="([^"]+)"[^>]*'
        r'class="champion-(\d+)-', row)
    if c:
        d["champion_name"] = hm.unescape(c.group(1))
        d["champion_id"] = int(c.group(2))
    # моя главная руна (keystone) в строке матча: <span class="lolg-mh__c-rune">
    # <img alt="Guardian" ... class="perk-8465-16 ...">. Вторая такая же
    # «span» в строке — стиль/осколки без класса perk-<id>, её пропускаем.
    for rb in re.finditer(r'<span class="lolg-mh__c-rune">(.*?)</span>',
                          row, re.S):
        blk = rb.group(1)
        rp = re.search(r'perk-(\d+)-', blk)
        if not rp:
            continue
        ra = re.search(r'alt="([^"]*)"', blk)
        d["rune_id"] = int(rp.group(1))
        d["rune_name"] = hm.unescape(ra.group(1)) if ra else ""
        break
    kda = re.search(
        r'lolg-mh__c-kda">.*?lolg-mh__k">(\d+)</span>.*?'
        r'lolg-mh__d">(\d+)</span>.*?lolg-mh__a">(\d+)</span>', row, re.S)
    if kda:
        d["kills"], d["deaths"], d["assists"] = map(int, kda.groups())
    cs = re.search(r'lolg-mh__c-cs">\s*<div class="lolg-mh__c-figure">'
                   r'(\d+)\s*CS', row)
    if cs:
        d["cs"] = int(cs.group(1))
    dur = re.search(r'lolg-mh__c-duration">([^<]+)<', row) or \
        re.search(r'lolg-mh__meta-duration">([^<]+)<', row)
    if dur:
        d["duration_text"] = dur.group(1)

    # мои финальные предметы (6 слотов + возможный лишний расходник/тринкет)
    ci = row.find("lolg-mh__c-items")
    items: list[int] = []
    if ci >= 0:
        block = row[ci:ci + 6000].split("lolg-mh__c-meta")[0]
        items = [int(x) for x in re.findall(r"item-(\d+)-22", block)]
    d["items_raw"] = items

    # обе команды: 5 пар «синий игрок — красный игрок» одной роли
    ti = row.find("lolg-mh__teams")
    pairs = []
    if ti >= 0:
        rest = row[ti:]
        for part in rest.split('<div class="lolg-mh__pair">')[1:]:
            part = part.split('<div class="lolg-mh__teams-list">')[0]
            bn = re.search(
                r'lolg-mh__name--blue[^>]*>(?:<a[^>]*title="([^"]*)"[^>]*>'
                r'([^<]*)</a>|([^<]*))', part)
            rn = re.search(
                r'lolg-mh__name--red[^>]*>(?:<a[^>]*title="([^"]*)"[^>]*>'
                r'([^<]*)</a>|([^<]*))', part)
            blue_name = hm.unescape(
                next((g for g in (bn.groups() if bn else ()) if g), ""))
            red_name = hm.unescape(
                next((g for g in (rn.groups() if rn else ()) if g), ""))
            champs = re.findall(
                r'alt="([^"]*)"[^>]*class="champion-(\d+)-20', part)
            role = re.search(r'class="role-([a-z]+)-16\s*"', part)
            role_alt = re.search(
                r'class="lolg-mh__role"><img[^>]*alt="([^"]+)"', part)
            self_idx = part.find("lolg-mh__player is-self")
            role_idx = part.find("lolg-mh__role")
            pairs.append({
                "role_key": role.group(1) if role else None,
                "role_alt": hm.unescape(role_alt.group(1)) if role_alt
                else None,
                "blue": {
                    "name": blue_name,
                    "champion": hm.unescape(champs[0][0]) if champs
                    else None,
                    "champion_id": int(champs[0][1]) if champs else None},
                "red": {
                    "name": red_name,
                    "champion": hm.unescape(champs[1][0])
                    if len(champs) > 1 else None,
                    "champion_id": int(champs[1][1])
                    if len(champs) > 1 else None},
                "self_blue": (self_idx >= 0 and role_idx >= 0
                              and self_idx < role_idx),
                "self_red": (self_idx >= 0 and role_idx >= 0
                             and self_idx > role_idx),
            })
            if len(pairs) >= 5:
                break
    d["pairs"] = pairs
    return d


def parse_partial(body: str) -> tuple[list[dict], str | None]:
    ts = parse_tooltip_timestamps(body)
    rows = []
    for chunk in body.split('<div class="lolg-mh__row ')[1:]:
        r = parse_row('<div class="lolg-mh__row ' + chunk)
        if r:
            r["game_creation"] = ts.get(r["game_id"])
            rows.append(r)
    nxt = re.search(r'data-additional-url="([^"]+)"', body)
    return rows, (hm.unescape(nxt.group(1)) if nxt else None)


def normalize(raw: dict) -> dict:
    """Строка LeagueOfGraphs -> строка в формате u.gg-матчей + extras."""
    pairs = raw.get("pairs") or []
    self_pair = next((p for p in pairs if p["self_blue"] or p["self_red"]),
                     None)
    my_team = 100 if (self_pair and self_pair["self_blue"]) else 200
    role_key = self_pair["role_key"] if self_pair else None
    team_a = []
    for p in pairs:
        if p["blue"]["champion_id"]:
            team_a.append({"championId": p["blue"]["champion_id"],
                           "role": ROLE_INT.get(p["role_key"], 7),
                           "teamId": 100})
        if p["red"]["champion_id"]:
            team_a.append({"championId": p["red"]["champion_id"],
                           "role": ROLE_INT.get(p["role_key"], 7),
                           "teamId": 200})
    # 2055 (Control Ward) встречается в списке Lolog, но в Riot item0..6
    # его нет — убираем, чтобы не попадал в личные предметы
    items = [i for i in (raw.get("items_raw") or raw.get("items") or [])
             if i and i != 2055]
    qid = raw.get("queue_id")
    if qid is None:
        qid = QUEUE_ID_BY_NAME.get(raw.get("queue_name") or "")
    region_key = str(raw.get("region") or "").lower()
    return {
        # --- то, что читают ugg.aggregate_losses / personal_items ---
        "win": bool(raw.get("win")),
        "championId": raw.get("champion_id") or 0,
        "role": ROLE_INT.get(role_key, 7),
        "items": items,
        # главная руна матча (для личного винрейта рун в сводке до драфта)
        "rune_id": int(raw.get("rune_id") or 0),
        "rune_name": raw.get("rune_name") or "",
        "teamA": team_a,
        "teamB": [{"teamId": my_team}],
        "gameCreation": int(raw.get("game_creation") or 0),
        # --- extras ---
        "matchId": f"{PLATFORM.get(region_key, region_key.upper())}_"
                   f"{raw.get('game_id')}",
        "game_id": raw.get("game_id"),
        "queueId": qid,
        "queueName": raw.get("queue_name"),
        "champion": raw.get("champion_name"),
        "position": ROLE_RIOT.get(role_key),
        "remake": bool(raw.get("remake")),
        "kills": raw.get("kills"), "deaths": raw.get("deaths"),
        "assists": raw.get("assists"), "cs": raw.get("cs"),
        "myTeam": "blue" if my_team == 100 else "red",
    }


# ------------------------------------------------------------------ сеть
def _get_page(url: str) -> tuple[int | None, str]:
    try:
        body = net.request(
            url, accept="*/*", timeout=40, retries=2,
            headers={"X-Requested-With": "XMLHttpRequest",
                     "Referer": LOLOG + "/"})
        return 200, body
    except Exception:                                  # noqa: BLE001
        return None, ""


def fetch_recent(region: str, lid: int, *,
                 known_ids: set[int] | None = None,
                 max_pages: int = 120, delay: float = 0.25,
                 progress=None) -> list[dict]:
    """Страницы /partial/summoner/recent от новых к старым.

    known_ids — уже сохранённые gameId: останавливаемся, когда очередная
    страница целиком из известных матчей (инкрементальное обновление).
    """
    url = f"{LOLOG}/partial/summoner/recent/{lolog_region(region)}/{lid}/0"
    seen: dict[int, dict] = {}
    pages = 0
    while url and pages < max_pages:
        st, body = _get_page(url)
        if st != 200 or not body:
            if pages == 0:
                if known_ids:
                    # сеть/сайт недоступны, но история уже в кэше — работаем
                    # по ней, а не откатываемся к 100 матчам Blitz
                    return []
                raise LologError(
                    f"LeagueOfGraphs не ответил ({st or 'сеть'})")
            break                       # частичный результат лучше пустого
        rows, nxt = parse_partial(body)
        pages += 1
        for r in rows:
            seen.setdefault(r["game_id"], r)
        if progress and pages % 5 == 0:
            progress(f"история матчей: страница {pages}…")
        if not rows or not nxt or nxt == url:
            break
        if known_ids and all(r["game_id"] in known_ids for r in rows):
            break                       # дошли до уже известных матчей
        url = LOLOG + nxt
        if delay:
            time.sleep(delay)
    return sorted(seen.values(),
                  key=lambda r: r.get("game_creation") or 0, reverse=True)


# ------------------------------------------------------------------ отбор
def season_of(ts_ms) -> int:
    try:
        return dt.datetime.fromtimestamp(int(ts_ms or 0) / 1000).year
    except (TypeError, ValueError, OSError, OverflowError):
        return 0


def select_season(rows: list, min_games: int = 100,
                  now: float | None = None) -> list:
    """Все рейтинговые матчи текущего сезона; если их меньше min_games —
    добираем предыдущим сезоном (самые свежие) до min_games."""
    min_games = max(1, int(min_games))
    cur_year = dt.datetime.fromtimestamp(
        time.time() if now is None else now).year
    ordered = sorted(rows, key=lambda r: -int(r.get("gameCreation") or 0))
    cur = [r for r in ordered if season_of(r.get("gameCreation")) == cur_year]
    if len(cur) >= min_games:
        return cur
    prev = [r for r in ordered
            if season_of(r.get("gameCreation")) == cur_year - 1]
    return (cur + prev)[:max(len(cur), min_games)]


def sync_account(acc: dict, cache, *, min_games: int = 100,
                 now: float | None = None, max_pages: int = 120,
                 delay: float = 0.25, progress=None) -> tuple[list, dict]:
    """Обновляет историю аккаунта в кэше и возвращает отобранные матчи.

    Первый запуск выкачивает всю доступную историю (RU ~70 страниц ≈ 4 мин,
    в фоне), повторные — только новые страницы (обычно 1 запрос ~3 с).
    """
    lid = lolog_id(acc)
    if not lid:
        raise LologError("не задан lolog_id")
    region = lolog_region(acc.get("region", ""))
    cached = cache.lolog_rows(acc)            # {str(game_id): строка}
    known = {int(k) for k in cached if str(k).isdigit()}
    # 1.3.8: в старых строках кэша нет руны (rune_id) — один раз перечитываем
    # историю целиком и дописываем руну в уже известные матчи (added при этом
    # не растёт, поэтому кэш не раздувается). Дальше синк снова инкрементальный.
    need_runes = any(isinstance(r, dict) and "rune_id" not in r
                     for r in cached.values())
    if progress:
        progress(f"история {acc.get('name', '')}: "
                 + ("полная загрузка сезона…" if not known
                    else ("обновление рун…" if need_runes
                          else "обновление…")))
    raw_rows = fetch_recent(region, lid,
                            known_ids=None if need_runes else (known or None),
                            max_pages=max_pages, delay=delay,
                            progress=progress)
    added = 0
    enriched = 0
    for raw in raw_rows:
        key = str(raw["game_id"])
        old = cached.get(key)
        if old is not None:
            if (need_runes and isinstance(old, dict)
                    and "rune_id" not in old):
                old["rune_id"] = int(raw.get("rune_id") or 0)
                old["rune_name"] = raw.get("rune_name") or ""
                if old["rune_id"]:
                    enriched += 1
            continue
        cached[key] = normalize(raw)
        added += 1
    if added or enriched or need_runes or not cache.lolog_rows(acc):
        cache.save_lolog_rows(acc, cached)
    rows = [r for r in cached.values() if isinstance(r, dict)]
    ranked = [r for r in rows
              if int(r.get("queueId") or 0) in RANKED_QUEUES
              and not r.get("remake")]
    selected = select_season(ranked, min_games=min_games, now=now)
    return selected, {"added": added, "total": len(cached),
                      "ranked": len(ranked), "selected": len(selected),
                      "enriched": enriched, "lolog_id": lid}
