"""Скаут лобби: кто в игре надёжен, кто смурф/автофилл/дуо, через кого играть.

Только чтение. Модуль не вызывает ни одного LCU-эндпоинта, который что-то
меняет в клиенте (руны, заклинания, настройки) — «насрать в руны» здесь
физически нечем. Источники:

* Live Client Data API (`https://127.0.0.1:2999/liveclientdata/allgamedata`)
  — кто сегодня в игре: Riot ID, чемпион, команда;
* Blitz API (`https://lol.v2.iesdev.com`, только GET, работает через общий
  прокси из настроек): ранг/LP/уровень аккаунта и сводка последних 20 игр
  (форма, роли, чемпионы, «с кем недавно играл» = дуо).

Профили кэшируются в `data/scout_cache.db` на 12 часов, поэтому в следующей
игре те же люди открываются мгновенно и без сети.
"""
from __future__ import annotations

import json
import re
import sqlite3
import ssl
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote

from . import net

BLITZ_API = "https://lol.v2.iesdev.com"
LIVE_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
LIVE_TIMEOUT = 1.2
PROFILE_TIMEOUT = 6.0
TTL_HOURS = 12.0
SCOUT_POLL_SECONDS = 3.0
DUO_MIN_GAMES = 2
DEFAULT_BLOCK_LABEL = "ХУЕСОС"

# Кандидаты read-only эндпоинтов LCU, где может лежать личный блэклист.
# Riot API блэклист не отдаёт, поэтому пробуем по очереди и честно пишем в
# лог, если клиент ничего не вернул (тогда список ведётся вручную).
LCU_BLOCK_PATHS = (
    "/lol-chat/v1/blocked-players",
    "/lol-chat/v2/blocked-players",
    "/lol-chat/v1/blocked",
    "/lol-permissions/v1/blocked-players",
)

TIER_RU = {
    "IRON": "Железо", "BRONZE": "Бронза", "SILVER": "Серебро",
    "GOLD": "Золото", "PLATINUM": "Платина", "EMERALD": "Изумруд",
    "DIAMOND": "Алмаз", "MASTER": "Мастер", "GRANDMASTER": "Грандмастер",
    "CHALLENGER": "Челленджер",
}
TIER_BASE = {
    "IRON": 0, "BRONZE": 4, "SILVER": 8, "GOLD": 12, "PLATINUM": 16,
    "EMERALD": 20, "DIAMOND": 24, "MASTER": 28, "GRANDMASTER": 32,
    "CHALLENGER": 36,
}
APEX_TIERS = ("MASTER", "GRANDMASTER", "CHALLENGER")

# Blitz использует короткие коды платформ (RU, EUW, ...), у нас в конфиге
# может лежать ru / ru1 / euw1 — приводим к одному виду.
REGION_MAP = {
    "RU": "RU", "RU1": "RU", "EUW": "EUW", "EUW1": "EUW",
    "EUNE": "EUNE", "EUN1": "EUNE", "NA": "NA", "NA1": "NA",
    "TR": "TR", "TR1": "TR", "BR": "BR", "BR1": "BR", "KR": "KR",
    "JP": "JP", "JP1": "JP", "OCE": "OCE", "OC1": "OCE",
    "LAS": "LAS", "LAS1": "LAS", "LAN": "LAN", "LAN1": "LAN",
    "VN": "VN", "VN2": "VN", "TW": "TW", "TW2": "TW",
    "SG": "SG", "SG2": "SG", "ME": "ME", "ME1": "ME",
}

ROLE_RU = {
    "top": "топ", "jungle": "лес", "mid": "мид", "adc": "бот",
    "support": "сап", "": "",
}
LIVE_ROLE_RU = {
    "TOP": "топ", "JUNGLE": "лес", "MIDDLE": "мид", "MID": "мид",
    "BOTTOM": "бот", "BOT": "бот", "ADC": "бот", "SUPPORT": "сап",
    "UTILITY": "сап",
}
# Позиция из Live Client API / драфта -> наша роль (для блока предметов).
LIVE_ROLE_KEY = {
    "TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid", "MID": "mid",
    "BOTTOM": "adc", "BOT": "adc", "ADC": "adc", "SUPPORT": "support",
    "UTILITY": "support",
}


class ScoutError(RuntimeError):
    """Скаут не смог получить данные (сеть, прокси, API)."""


# ---------------------------------------------------------------- утилиты
def norm_region(region: str) -> str:
    key = str(region or "").strip().upper().replace(" ", "")
    return REGION_MAP.get(key) or (key[:4] if key else "RU")


def parse_riot_id(text: str) -> tuple[str, str]:
    """'Глубокая гавань#RU1' -> ('Глубокая гавань', 'RU1')."""
    raw = str(text or "").strip()
    if "#" in raw:
        name, tag = raw.rsplit("#", 1)
        return name.strip(), tag.strip()
    return raw, ""


def norm_champ(name: str) -> str:
    """Сравнение имён чемпионов без регистра, пробелов и знаков."""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _data_dir() -> Path:
    """Папка data рядом с программой (settings.APP_DIR уже указывает на неё)."""
    try:
        from .settings import APP_DIR
        folder = Path(APP_DIR)
    except Exception:                                 # noqa: BLE001
        folder = Path(__file__).resolve().parent.parent / "data"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _pkey(name: str, tag: str) -> tuple[str, str]:
    return (str(name or "").strip().lower(),
            str(tag or "").strip().lstrip("#").lower())


def _profile_for(profiles: dict, name: str, tag: str) -> dict | None:
    """Достаёт профиль по ключу-кортежу или по строке 'Name#TAG'."""
    if not profiles:
        return None
    key = _pkey(name, tag)
    if key in profiles:
        return profiles[key]
    for k, v in profiles.items():
        if isinstance(k, str):
            n, t = parse_riot_id(k)
            if _pkey(n, t) == key:
                return v
    return None


# ------------------------------------------------------------ Live Client
def live_allgamedata(timeout: float = LIVE_TIMEOUT) -> dict | None:
    """Сырой ответ Live Client Data API или None, если игры сейчас нет.

    Стучимся только в localhost, поэтому прокси не используем; сертификат
    у клиента самоподписанный.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(LIVE_URL, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:                                # noqa: BLE001
        return None


def active_riot_id(data: dict | None) -> str:
    """Riot ID активного игрока из ответа live-клиента."""
    if not isinstance(data, dict):
        return ""
    act = data.get("activePlayer") or {}
    rid = act.get("riotId") or ""
    if rid:
        return str(rid)
    name = act.get("summonerName") or ""
    for p in data.get("allPlayers") or []:
        if isinstance(p, dict) and name and p.get("summonerName") == name:
            return str(p.get("riotId") or name)
    return str(name)


def live_players(data: dict | None = None) -> list[dict]:
    """Игроки текущей игры: команда, Riot ID, чемпион.

    `team` = "ally" для команды активного игрока и "enemy" для врагов.
    """
    data = live_allgamedata() if data is None else data
    if not isinstance(data, dict):
        return []
    raw = [p for p in (data.get("allPlayers") or []) if isinstance(p, dict)]
    if not raw:
        return []
    act = data.get("activePlayer") or {}
    my_team = None
    a_rid = str(act.get("riotId") or "")
    a_name = str(act.get("summonerName") or "")
    for p in raw:
        if (a_rid and str(p.get("riotId") or "") == a_rid) or \
                (not a_rid and a_name and p.get("summonerName") == a_name):
            my_team = p.get("team")
            break
    out: list[dict] = []
    for p in raw:
        rid = str(p.get("riotId") or p.get("summonerName") or "").strip()
        name, tag = parse_riot_id(rid)
        team = "ally" if (my_team is None or p.get("team") == my_team) \
            else "enemy"
        raw = str(p.get("rawChampionName") or "")
        # championName локализован («Шен»), а rawChampionName — ключ
        # «game_character_displayname_Shen»: по нему ищем чемпиона в базе.
        key = raw.split("displayname_")[-1] if "displayname_" in raw \
            else str(p.get("championName") or "")
        out.append({
            "team": team,
            "riot_id": f"{name}#{tag}" if tag else name,
            "name": name,
            "tag": tag,
            "champion": str(p.get("championName") or ""),
            "champion_key": key,
            "summoner": str(p.get("summonerName") or ""),
            "position": str(p.get("position") or ""),
            "is_bot": bool(p.get("isBot")),
        })
    return out


def role_from_position(position) -> str:
    """'JUNGLE' / 'UTILITY' -> 'jungle' / 'support' ('' если неизвестно)."""
    return LIVE_ROLE_KEY.get(str(position or "").strip().upper(), "")


def _gameflow_name(obj) -> tuple[str, str]:
    """(gameName, tagLine) из ответа LCU (current-summoner / summoners)."""
    if not isinstance(obj, dict):
        return "", ""
    nm = str(obj.get("gameName") or obj.get("game_name") or "").strip()
    tg = str(obj.get("tagLine") or obj.get("tag_line") or "").strip().lstrip("#")
    if not nm:
        disp = str(obj.get("displayName") or obj.get("name") or "").strip()
        if "#" in disp:
            nm, tg = parse_riot_id(disp)
        elif disp:
            nm = disp
    return nm, tg


def players_from_gameflow(flow: dict, me: dict | None,
                          champs_by_id: dict | None = None,
                          resolve_summoner=None,
                          ally_cids=None, enemy_cids=None) -> list[dict]:
    """Игроки из /lol-gameflow/v1/session, пока Live Client API молчит.

    Во время загрузки (GameStart) Live Client Data API ещё не отвечает, зато
    LCU уже знает всех 10 чемпионов и puuid игроков: gameData.
    playerChampionSelections + teamOne/teamTwo. Возвращает список в том же
    формате, что live_players(): team, riot_id, name, tag, champion,
    champion_key, summoner, position, is_bot. Имена остальных игроков
    добываются через resolve_summoner(puuid) (по одному GET на игрока);
    если имя не досталось — карточка всё равно будет с чемпионом.
    ally_cids/enemy_cids (чемпионы последнего драфта) — запасной способ
    понять, где чья команда, если свой puuid получить не удалось.
    """
    if not isinstance(flow, dict):
        return []
    gd = flow.get("gameData")
    if not isinstance(gd, dict):
        return []
    sels = [s for s in (gd.get("playerChampionSelections") or [])
            if isinstance(s, dict)]
    if not sels:
        return []
    me = me if isinstance(me, dict) else {}
    champs_by_id = champs_by_id or {}
    my_puuid = str(me.get("puuid") or "").strip()

    def _puuids(seq) -> set:
        out = set()
        for x in seq or []:
            if isinstance(x, str) and x.strip():
                out.add(x.strip())
            elif isinstance(x, dict):
                p = x.get("puuid") or x.get("summonerPuuid") or ""
                if isinstance(p, str) and p.strip():
                    out.add(p.strip())
        return out

    team_one = _puuids(gd.get("teamOne"))
    team_two = _puuids(gd.get("teamTwo"))

    def _side(value) -> str:
        try:
            n = int(value)
        except (TypeError, ValueError):
            return ""
        if n in (1, 100):
            return "one"
        if n in (2, 200):
            return "two"
        return ""

    # Моя сторона: по teamOne/teamTwo, иначе по полю team у моей выборки.
    my_side = ""
    if my_puuid:
        if my_puuid in team_one and my_puuid not in team_two:
            my_side = "one"
        elif my_puuid in team_two and my_puuid not in team_one:
            my_side = "two"
    if not my_side and my_puuid:
        for s in sels:
            if str(s.get("puuid") or s.get("summonerPuuid") or "") == my_puuid:
                my_side = _side(s.get("team"))
                if my_side:
                    break
    if not my_side:
        my_side = "two" if (team_two and not team_one) else "one"

    out: list[dict] = []
    seen: set = set()
    for idx, s in enumerate(sels):
        try:
            cid = int(s.get("championId") or 0)
        except (TypeError, ValueError):
            cid = 0
        if cid <= 0:
            continue
        puuid = str(s.get("puuid") or s.get("summonerPuuid") or "").strip()
        key_id = puuid or f"idx{idx}"
        if key_id in seen:
            continue
        seen.add(key_id)
        sel_side = _side(s.get("team"))
        if puuid and puuid in team_one:
            side = "one"
        elif puuid and puuid in team_two:
            side = "two"
        elif sel_side:
            side = sel_side
        elif not (team_one or team_two):
            # teamOne/teamTwo пусты — делим выборку пополам: первая половина
            # наша сторона (на случай смены схемы LCU).
            side = my_side if idx < 5 else ("two" if my_side == "one" else "one")
        else:
            side = "one" if my_side == "two" else "two"
        team = "ally" if side == my_side else "enemy"
        if not my_puuid and (ally_cids or enemy_cids):
            if cid in (ally_cids or ()):
                team = "ally"
            elif cid in (enemy_cids or ()):
                team = "enemy"
        nm, tg = "", ""
        if puuid and puuid == my_puuid:
            nm, tg = _gameflow_name(me)
        elif resolve_summoner is not None and puuid:
            try:
                nm, tg = _gameflow_name(resolve_summoner(puuid))
            except Exception:                          # noqa: BLE001
                nm, tg = "", ""
        ch = champs_by_id.get(cid)
        if isinstance(ch, (tuple, list)) and len(ch) >= 2:
            champ, ckey = str(ch[0] or ""), str(ch[1] or "")
        elif ch:
            champ, ckey = str(ch), norm_champ(str(ch))
        else:
            champ, ckey = f"#{cid}", ""
        pos = str(s.get("assignedPosition") or s.get("position") or "")
        out.append({
            "team": team,
            "riot_id": f"{nm}#{tg}" if (nm and tg) else nm,
            "name": nm,
            "tag": tg,
            "champion": champ or f"#{cid}",
            "champion_key": ckey or norm_champ(champ),
            "summoner": nm,
            "position": pos,
            "is_bot": False,
        })
    return out


def players_from_draft(draft, champs=None) -> list[dict]:
    """Запасной состав для экрана загрузки: 10 чемпионов последнего драфта.

    Нужен, если LCU ещё не отдал gameData загрузки: лучше показать доску с
    чемпионами без профилей, чем оставить на экране старую информацию драфта.
    """
    out: list[dict] = []
    champs = champs or {}
    for slots, team in ((getattr(draft, "ally_slots", None) or [], "ally"),
                        (getattr(draft, "enemy_slots", None) or [], "enemy")):
        for s in slots:
            try:
                cid = int(getattr(s, "cid", 0) or 0)
            except (TypeError, ValueError):
                cid = 0
            if not cid:
                continue
            ch = champs.get(cid) if isinstance(champs, dict) else None
            nm = getattr(ch, "name", "") or f"#{cid}"
            out.append({
                "team": team,
                "riot_id": "",
                "name": "",
                "tag": "",
                "champion": nm,
                "champion_key": norm_champ(nm),
                "summoner": "",
                "position": str(getattr(s, "role", "") or ""),
                "is_bot": False,
            })
    return out


def region_for_active(active: str, accounts: list[dict] | None,
                      default: str = "ru") -> str:
    """Регион по активному Riot ID: ищем совпадение в настроенных аккаунтах."""
    key = active.strip().lower()
    for acc in accounts or []:
        if not isinstance(acc, dict):
            continue
        rid = f"{acc.get('name', '')}#{str(acc.get('tag', '')).lstrip('#')}"
        if key and rid.strip().lower() == key:
            return norm_region(acc.get("region") or default)
    return norm_region(default)


# --------------------------------------------------------------- Blitz API
def _blitz_url(kind: str, region: str, name: str, tag: str) -> str:
    # У Blitz пути несимметричны: riot_account/lol/... и lol/playstyles/...
    prefix = {"riot_account": "riot_account/lol",
              "playstyles": "lol/playstyles"}.get(kind, kind)
    return (f"{BLITZ_API}/{prefix}/{norm_region(region)}/"
            f"{quote(name.strip(), safe='')}/{quote(tag.strip().lstrip('#'), safe='')}")


_ROMAN_DIV = {"I": 1, "II": 2, "III": 3, "IV": 4}


def _div_num(value) -> int:
    """Дивизион из Blitz: 'II' / 2 / '2' -> 2; мусор -> 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if 1 <= value <= 4 else 0
    txt = str(value or "").strip().upper()
    if txt.isdigit():
        n = int(txt)
        return n if 1 <= n <= 4 else 0
    return _ROMAN_DIV.get(txt, 0)


def _solo_entry(league_rows: list | None) -> dict:
    rows = [r for r in (league_rows or []) if isinstance(r, dict)]
    for r in rows:
        if r.get("queue_type") == "RANKED_SOLO_5x5":
            return r
    for r in rows:
        if r.get("queue_type") == "RANKED_FLEX_SR" and r.get("tier"):
            return r
    return {}


def rank_text(tier: str | None, division, lp) -> str:
    """'Платина 2 · 89 LP' / 'Мастер · 350 LP' / 'Без ранга'."""
    t = str(tier or "").upper()
    if t not in TIER_RU:
        return "Без ранга"
    name = TIER_RU[t]
    div = _div_num(division)
    if t in APEX_TIERS or not 1 <= div <= 4:
        head = name
    else:
        head = f"{name} {div}"
    try:
        return f"{head} · {int(lp or 0)} LP"
    except (TypeError, ValueError):
        return head


def rank_short(tier: str | None, division, lp) -> str:
    t = str(tier or "").upper()
    if t not in TIER_RU:
        return "б/р"
    div = _div_num(division)
    if t in APEX_TIERS or not 1 <= div <= 4:
        head = {"MASTER": "M", "GRANDMASTER": "GM", "CHALLENGER": "CH"}.get(t, t[:2])
    else:
        head = f"{t[0]}{div}"
    try:
        return f"{head} {int(lp or 0)}LP"
    except (TypeError, ValueError):
        return head


def normalize_profile(region: str, name: str, tag: str,
                      account: dict | None, play: dict | None) -> dict:
    """Сводит ответы riot_account + playstyles в один профиль для кэша."""
    account = account if isinstance(account, dict) else {}
    play = play if isinstance(play, dict) else {}
    acc = account.get("account") or {}
    summ = account.get("summoner") or {}
    canon_name = str(acc.get("game_name") or name).strip()
    canon_tag = str(acc.get("tag_line") or tag).strip().lstrip("#")
    league = _solo_entry(account.get("league_lol"))
    played_with = []
    for r in play.get("recently_played_with") or []:
        if not isinstance(r, dict):
            continue
        played_with.append({
            "name": str(r.get("game_name") or "").strip(),
            "tag": str(r.get("tag_line") or "").strip().lstrip("#"),
            "games": int(r.get("games") or 0),
            "wins": int(r.get("wins") or 0),
        })
    return {
        "ok": True,
        "region": norm_region(region),
        "name": canon_name,
        "tag": canon_tag,
        "level": int(summ["summoner_level"]) if summ.get("summoner_level") else None,
        "tier": str(league.get("tier") or "").upper() or None,
        "division": _div_num(league.get("rank")) or None,
        "lp": league.get("league_points"),
        "wins": league.get("wins"),
        "losses": league.get("losses"),
        "queue": league.get("queue_type"),
        "rank_text": rank_text(league.get("tier"), league.get("rank"),
                               league.get("league_points")),
        "rank_short": rank_short(league.get("tier"), league.get("rank"),
                                 league.get("league_points")),
        "recent_games": int(play.get("total_games") or 0),
        "recent_wins": int(play.get("wins") or 0),
        "roles": {str(k).upper(): int(v or 0)
                  for k, v in (play.get("roles") or {}).items()},
        "champions": {str(k): int(v or 0)
                      for k, v in (play.get("champion_counts") or {}).items()},
        "played_with": played_with,
        "has_play": bool(play),
        "fetched_at": time.time(),
    }


def fetch_profile(region: str, name: str, tag: str,
                  timeout: float = PROFILE_TIMEOUT) -> dict:
    """Два GET-запроса к Blitz: аккаунт (ранг/уровень) и последние 20 игр."""
    name = str(name or "").strip()
    tag = str(tag or "").strip().lstrip("#")
    if not (name and tag):
        return {"ok": False, "error": "нужен Riot ID вида Имя#ТЕГ",
                "name": name, "tag": tag}
    account = play = None
    errors: list[str] = []
    for kind, slot in (("riot_account", "acc"), ("playstyles", "play")):
        url = _blitz_url(kind, region, name, tag)
        try:
            data = net.get_json(url, timeout=timeout, retries=0)
        except Exception as e:                        # noqa: BLE001
            errors.append(f"{kind}: {type(e).__name__}")
            continue
        if slot == "acc":
            account = data
        else:
            play = data
    if account is None and play is None:
        return {"ok": False, "name": name, "tag": tag,
                "error": "; ".join(errors)[:180] or "нет ответа"}
    if account is None:
        account = {}
    if play is None and account.get("account") is None:
        return {"ok": False, "name": name, "tag": tag,
                "error": "; ".join(errors)[:180] or "пустой ответ"}
    return normalize_profile(region, name, tag, account, play)


# ----------------------------------------------------------------- кэш
class ScoutCache:
    """Маленькая SQLite-таблица профилей рядом с draft.db."""

    def __init__(self, path: str | Path | None = None,
                 ttl_hours: float = TTL_HOURS):
        if path is None:
            path = _data_dir() / "scout_cache.db"
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl = float(ttl_hours) * 3600.0
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS scout_profiles ("
            "key TEXT PRIMARY KEY, fetched_at REAL NOT NULL, payload TEXT)")
        self.conn.commit()

    def _key(self, region: str, name: str, tag: str) -> str:
        n, t = _pkey(name, tag)
        return f"{norm_region(region)}|{n}#{t}"

    def get(self, region: str, name: str, tag: str,
            max_age_s: float | None = None) -> dict | None:
        limit = self.ttl if max_age_s is None else float(max_age_s)
        try:
            with self._lock:
                row = self.conn.execute(
                    "SELECT fetched_at, payload FROM scout_profiles WHERE key=?",
                    (self._key(region, name, tag),)).fetchone()
        except sqlite3.Error:
            return None
        if not row or time.time() - float(row[0]) > limit:
            return None
        try:
            data = json.loads(row[1])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("ok") else None

    def put(self, region: str, name: str, tag: str, profile: dict) -> None:
        if not isinstance(profile, dict) or not profile.get("ok"):
            return
        try:
            with self._lock:
                self.conn.execute(
                    "INSERT INTO scout_profiles (key, fetched_at, payload) "
                    "VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET "
                    "fetched_at=excluded.fetched_at, payload=excluded.payload",
                    (self._key(region, name, tag), time.time(),
                     json.dumps(profile, ensure_ascii=False)))
                self.conn.commit()
        except sqlite3.Error:
            pass

    def clear(self) -> None:
        try:
            with self._lock:
                self.conn.execute("DELETE FROM scout_profiles")
                self.conn.commit()
        except sqlite3.Error:
            pass

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass


class Blacklist:
    """Личный чёрный список игроков — метка «в бане» в скауте.

    Riot не отдаёт список заблокированных через API, поэтому источник —
    сам файл `data/blocklist.json`:

        {"label": "ХУЕСОС", "players": ["Name#TAG", ...]}

    Пополнять можно вручную (`--block "Name#TAG"`), а `sync_from_client()`
    пытается подтянуть список из LCU (на живом клиенте — как повезёт,
    см. LCU_BLOCK_PATHS) и дописывает найденные Riot ID сюда же.
    """

    def __init__(self, path: str | Path | None = None,
                 label: str = DEFAULT_BLOCK_LABEL):
        self.path = Path(path) if path else _data_dir() / "blocklist.json"
        self.label = label or DEFAULT_BLOCK_LABEL
        self._players: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        lab = str(data.get("label") or "").strip()
        if lab:
            self.label = lab
        for raw in data.get("players") or []:
            if isinstance(raw, str):
                n, t = parse_riot_id(raw)
            elif isinstance(raw, dict):
                n = str(raw.get("name") or raw.get("gameName") or "")
                t = str(raw.get("tag") or raw.get("tagLine") or "")
            else:
                continue
            if n and t:
                self._players[_pkey(n, t)] = f"{n.strip()}#{t.strip().lstrip('#')}"

    def save(self) -> None:
        payload = {"label": self.label,
                   "players": sorted(self._players.values(),
                                     key=str.lower)}
        try:
            self.path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            pass

    def keys(self) -> set[tuple[str, str]]:
        with self._lock:
            return set(self._players)

    def ids(self) -> list[str]:
        with self._lock:
            return sorted(self._players.values(), key=str.lower)

    def contains(self, name: str, tag: str) -> bool:
        with self._lock:
            return _pkey(name, tag) in self._players

    def add(self, riot_id: str, note: str = "") -> str | None:
        n, t = parse_riot_id(riot_id)
        if not (n and t):
            return None
        label = f"{n}#{t} — {note.strip()}" if note.strip() else f"{n}#{t}"
        with self._lock:
            self._players[_pkey(n, t)] = label
        self.save()
        return label

    def remove(self, riot_id: str) -> bool:
        n, t = parse_riot_id(riot_id)
        with self._lock:
            gone = self._players.pop(_pkey(n, t), None) is not None
        if gone:
            self.save()
        return gone


def _extract_riot_ids(payload, out: list[str] | None = None,
                      depth: int = 0) -> list[str]:
    """Ищет Riot ID (Name#TAG) в любом ответе LCU — структура не документирована."""
    out = [] if out is None else out
    if depth > 6 or len(out) >= 200:
        return out
    if isinstance(payload, str):
        n, t = parse_riot_id(payload)
        if n and t and "#" in payload:
            out.append(f"{n}#{t}")
        return out
    if isinstance(payload, dict):
        # Реальный ответ LCU /lol-chat/v1/blocked-players: gameName + gameTag
        for nk, tk in (("gameName", "gameTag"), ("gameName", "tagLine"),
                       ("name", "tag"), ("game_name", "tag_line")):
            n, t = payload.get(nk), payload.get(tk)
            if isinstance(n, str) and isinstance(t, str) and n and t:
                out.append(f"{n}#{t}")
                return out
        for v in payload.values():
            _extract_riot_ids(v, out, depth + 1)
        return out
    if isinstance(payload, (list, tuple)):
        for v in payload:
            _extract_riot_ids(v, out, depth + 1)
    return out


def fetch_client_blocklist() -> dict:
    """Пробует прочитать личный блэклист из запущенного клиента (только GET)."""
    from . import lcu

    try:
        lf = lcu.find_lockfile()
        if not lf:
            return {"ok": False, "ids": [], "path": "",
                    "error": "клиент League не запущен"}
        port, token = lcu._credentials(lf)
    except Exception as e:                            # noqa: BLE001
        return {"ok": False, "ids": [], "path": "",
                "error": f"LCU недоступен: {type(e).__name__}"}
    errors: list[str] = []
    for path in LCU_BLOCK_PATHS:
        try:
            raw = lcu.call(path, port, token, timeout=2.0)
        except Exception as e:                        # noqa: BLE001
            code = getattr(e, "code", "")
            errors.append(f"{path}: {code or type(e).__name__}")
            continue
        ids = _extract_riot_ids(raw)
        if ids or raw in ([], {}):
            return {"ok": True, "ids": sorted(set(ids), key=str.lower),
                    "path": path, "error": ""}
        errors.append(f"{path}: неожиданный формат")
    return {"ok": False, "ids": [], "path": "",
            "error": "LCU не отдал блэклист (" + "; ".join(errors) + ")"}


def sync_from_client(blacklist: Blacklist) -> dict:
    """Дописывает найденные в клиенте блокировки в наш blocklist.json."""
    res = fetch_client_blocklist()
    added = []
    if res.get("ok"):
        for rid in res.get("ids") or []:
            if not blacklist.contains(*parse_riot_id(rid)):
                if blacklist.add(rid):
                    added.append(rid)
    res["added"] = added
    return res


# ------------------------------------------------------------- хитбоксы
# Реальный радиус коллайдера (Gameplay Radius) с LoL Wiki: именно по нему
# регистрируются направленные снаряды (skillshots) и E Шена. Лежит в
# data/radii.json (снято из Module:ChampionData/data); у большинства 65,
# мелкие 55, крупные 80 и т.п. Скины/модели размер не меняют.
_RADII: dict | None = None


def _radii() -> dict:
    global _RADII
    if _RADII is None:
        try:
            _RADII = json.loads(
                (_data_dir() / "radii.json").read_text(encoding="utf-8"))
        except Exception:                              # noqa: BLE001
            _RADII = {}
    return _RADII


def hitbox_radius(champion: str) -> float:
    """Gameplay radius чемпиона в юнитах (по умолчанию 65 — как у большинства)."""
    try:
        v = _radii().get(norm_champ(champion))
        return float(v) if v is not None else 65.0
    except (TypeError, ValueError):
        return 65.0


# Длинные перемещения/полёты: где искать хитбокс и собьёт ли Е Шена.
FLIGHT_NOTES = {
    "aurelionsol": "W — полёт-канал: целься в землю под ним; Е Шена может сбить",
    "smolder": "E — полёт-рывок: целься в землю под ним; Е может сбить, если успел",
    "corki": "W — длинный рывок: целься в землю под ним; Е может сбить",
    "tristana": "W — прыжок: целься в землю под ней; Е может сбить в начале",
    "shyvana": "R — полёт: целься в землю под ней; Е не собьёт",
    "galio": "R — неудержим: Е не собьёт, не трать",
    "malphite": "R — неудержим: Е не собьёт",
    "vi": "R — неудержим: Е не собьёт",
    "camille": "R — неудержим: Е не собьёт",
    "nocturne": "R — неудержим: Е не собьёт",
    "tahmkench": "R — неудержим: Е не собьёт",
    "kayn": "E — сквозь стены: пока в стене, Е не достанет",
    "talon": "E — прыжки через стены: через стену Е не достанет",
}


def movement_note(champion: str) -> str:
    """Подсказка для врага с рывком/полётом (или пустая строка)."""
    return FLIGHT_NOTES.get(norm_champ(champion), "")


def hitbox_class(champion: str) -> str:
    """'S' | 'M' | 'L' — компактный размер хитбокса для бейджа (по радиусу)."""
    r = hitbox_radius(champion)
    if r <= 57.0:
        return "S"
    if r >= 70.0:
        return "L"
    return "M"


# ------------------------------------------------------------- анализ
def smurf_score(level, recent_games, recent_wins,
                wins, losses) -> int:
    """0 — не похоже, 1 — низкий уровень без аномалий, 2 — смурф?"""
    try:
        lvl = int(level) if level is not None else None
    except (TypeError, ValueError):
        lvl = None
    if lvl is None or lvl > 60:
        return 0
    try:
        rg, rw = int(recent_games or 0), int(recent_wins or 0)
        w, l = int(wins or 0), int(losses or 0)
    except (TypeError, ValueError):
        rg = rw = w = l = 0
    recent_wr = (rw / rg) if rg >= 8 else None
    ranked_g = w + l
    ranked_wr = (w / ranked_g) if ranked_g >= 10 else None
    strong = ((recent_wr is not None and recent_wr >= 0.65) or
              (ranked_wr is not None and ranked_wr >= 0.65))
    if not strong:
        return 0 if lvl > 40 else 1
    return 2 if lvl <= 50 else 1


def rank_points(tier, division) -> float | None:
    t = str(tier or "").upper()
    if t not in TIER_BASE:
        return None
    div = _div_num(division) or 4
    if t in APEX_TIERS or not 1 <= div <= 4:
        return float(TIER_BASE[t])
    return TIER_BASE[t] + (4 - div) * 0.9


def player_score(profile: dict | None, *, smurf: bool = False,
                 autofilled: bool = False, champ_games: int | None = None
                 ) -> float | None:
    """Грубая оценка «насколько на игрока можно опереться» 0..100.

    Это не MMR (его Riot не отдаёт), а прозрачная сумма ранга, формы за
    последние 20 игр и опыта на чемпионе. Нужна только для сортировки.
    """
    if not profile or not profile.get("ok"):
        return None
    rp = rank_points(profile.get("tier"), profile.get("division"))
    score = 25.0 + rp if rp is not None else 40.0
    rg = int(profile.get("recent_games") or 0)
    rw = int(profile.get("recent_wins") or 0)
    if rg >= 6:
        wr = rw / rg
        score += max(-15.0, min(20.0, (wr - 0.5) * 60.0))
    if champ_games is not None:
        score += min(int(champ_games), 15) * 1.0
    if autofilled:
        score -= 6.0
    if smurf:
        score += 6.0
    return round(max(0.0, min(100.0, score)), 1)


def analyze_card(live: dict, profile: dict | None, *,
                 ally_meta: dict | None = None,
                 name_to_id: dict | None = None) -> dict:
    """Одна строка скаута: ранг, форма, чемпион, флаги, оценка."""
    name = str(live.get("name") or "").strip()
    tag = str(live.get("tag") or "").strip()
    champ = str(live.get("champion") or "")
    meta = ally_meta or {}
    ok = bool(profile and profile.get("ok"))
    flags: list[str] = []

    level = profile.get("level") if ok else None
    tier = profile.get("tier") if ok else None
    div = profile.get("division") if ok else None
    lp = profile.get("lp") if ok else None
    r_text = profile.get("rank_text") if ok else ""
    r_short = profile.get("rank_short") if ok else ""
    rg = int(profile.get("recent_games") or 0) if ok else 0
    rw = int(profile.get("recent_wins") or 0) if ok else 0
    wins = profile.get("wins") if ok else None
    losses = profile.get("losses") if ok else None

    sm = smurf_score(level, rg, rw, wins, losses)
    if sm >= 2:
        flags.append("смурф?")
    autofilled = bool(meta.get("is_autofilled"))
    if autofilled:
        flags.append("автофилл")

    champ_games = None
    champ_key = str(live.get("champion_key") or champ)
    norm_key = norm_champ(champ_key)
    cid_val = None
    if name_to_id:
        # ключи могут прийти как "Shen" или уже нормализованными "shen"
        for k, v in name_to_id.items():
            if (norm_champ(k) if isinstance(k, str) else k) == norm_key:
                cid_val = v
                break
    if ok and profile.get("has_play"):
        if cid_val is not None:
            champ_games = int((profile.get("champions") or {}).get(str(cid_val), 0))
        elif profile.get("champions"):
            champ_games = 0
    if ok and champ_games == 0:
        flags.append("нет игр на чемпионе")

    recent_text = ""
    cold = False
    if rg > 0:
        wr = rw / rg
        recent_text = f"L20 {rw}–{rg - rw} ({round(wr * 100)}%)"
        if rg >= 8 and wr < 0.4:
            cold = True
            flags.append("холодный")

    if not ok:
        flags = ["нет данных"]

    score = player_score(profile, smurf=(sm >= 2), autofilled=autofilled,
                         champ_games=champ_games)

    position = str(meta.get("position") or "")
    if position:
        position = LIVE_ROLE_RU.get(position.upper(), position.lower())

    return {
        "team": live.get("team") or "ally",
        "riot_id": live.get("riot_id") or (f"{name}#{tag}" if tag else name),
        "name": name,
        "tag": tag,
        "champion": champ,
        "champion_key": norm_key,
        "cid": int(cid_val or 0),
        "is_bot": bool(live.get("is_bot")),
        "position": position,
        "autofilled": autofilled,
        "level": level,
        "tier": tier,
        "division": div,
        "lp": lp,
        "rank_text": r_text or "нет данных",
        "rank_short": r_short,
        "recent_games": rg,
        "recent_wins": rw,
        "recent_text": recent_text,
        "champ_games": champ_games,
        "flags": flags,
        "smurf": sm >= 2,
        "hitbox": hitbox_class(champ_key),
        "cold": cold,
        "score": score,
        "duo_with": [],
        "blocked": False,
        "block_label": "",
    }


def _flag_add(card: dict, flag: str) -> None:
    if flag not in card["flags"]:
        card["flags"].append(flag)


def build_scout(players: list[dict], profiles: dict, *,
                allies_meta: dict | None = None,
                name_to_id: dict | None = None,
                blacklist=None,
                block_label: str = DEFAULT_BLOCK_LABEL) -> dict:
    """Собирает карточки всех игроков и план «через кого играть».

    players: вывод live_players(); profiles: {(name.lower, tag.lower): профиль}
    или {"Name#TAG": профиль}; allies_meta: {"Name#TAG": {"position",
    "is_autofilled"}} из драфта (если есть). blacklist: набор ключей
    (name.lower, tag.lower) или Riot ID строк — такие игроки получают
    огромную метку block_label (по умолчанию «ХУЕСОС») и идут первыми.
    """
    bl_keys: set[tuple[str, str]] = set()
    for item in (blacklist or ()):
        if isinstance(item, (tuple, list)) and len(item) == 2:
            bl_keys.add(_pkey(item[0], item[1]))
        else:
            bl_keys.add(_pkey(*parse_riot_id(str(item))))
    label = (block_label or DEFAULT_BLOCK_LABEL).strip() or DEFAULT_BLOCK_LABEL

    meta_map: dict = {}
    for k, v in (allies_meta or {}).items():
        if isinstance(k, tuple):
            meta_map[_pkey(*k)] = v
        else:
            meta_map[_pkey(*parse_riot_id(str(k)))] = v

    cards: list[dict] = []
    for p in players or []:
        if p.get("is_bot"):
            continue
        live = dict(p)
        name, tag = str(live.get("name") or ""), str(live.get("tag") or "")
        rid_key = _pkey(name, tag)
        meta = meta_map.get(rid_key) or {}
        prof = _profile_for(profiles, name, tag)
        card = analyze_card(live, prof, ally_meta=meta,
                            name_to_id=name_to_id)
        card["_key"] = rid_key
        if rid_key in bl_keys:
            card["blocked"] = True
            card["block_label"] = label
        cards.append(card)

    # Практика/боты: в тренировке 1 живой игрок и манекены — большой скаут
    # там не нужен и только закрывает экран.
    tagged = [c for c in cards if c["_key"][1]]
    has_bots = any(bool(p.get("is_bot")) for p in (players or []))
    if has_bots and not any(c["team"] == "enemy" for c in tagged):
        return {"ok": True, "practice": True, "cards": [],
                "plan": {"lines": []}}

    # Дуо: Blitz отдаёт «недавно играл с» — если такой же игрок есть в
    # текущем лобби и они вместе сыграли >= 2 игр, помечаем обоих.
    by_key = {c["_key"]: c for c in cards if c["_key"][1]}
    keys = list(by_key)
    edge_stats: dict[tuple, tuple[int, int]] = {}
    for k in keys:
        prof = _profile_for(profiles, *k)
        for pw in (prof or {}).get("played_with") or []:
            ok_key = _pkey(pw.get("name", ""), pw.get("tag", ""))
            if ok_key == k or ok_key not in by_key:
                continue
            if int(pw.get("games") or 0) >= DUO_MIN_GAMES:
                other = by_key[ok_key]
                # Дуо = только одна команда (премайд). Если игроки в разных
                # командах (соперники, случайно встречавшиеся раньше) — это
                # не дуо, в панели такие связи не показываем.
                if by_key[k].get("team") != other.get("team"):
                    continue
                for a, b in ((by_key[k], other), (other, by_key[k])):
                    label = b["name"] or b["riot_id"]
                    if label and label not in a["duo_with"]:
                        a["duo_with"].append(label)
                pair = tuple(sorted((k, ok_key)))
                g, w = int(pw.get("games") or 0), int(pw.get("wins") or 0)
                prev = edge_stats.get(pair)
                # у двух профилей счётчик может отличаться — берём больший
                if prev is None or g > prev[0]:
                    edge_stats[pair] = (g, w)
    duo_pairs = []
    for (ka, kb), (g, w) in edge_stats.items():
        a, b = by_key.get(ka), by_key.get(kb)
        if a and b:
            duo_pairs.append({"a": a["riot_id"], "b": b["riot_id"],
                              "games": g, "wins": w})
    for c in cards:
        if c["duo_with"]:
            _flag_add(c, "дуо: " + ", ".join(c["duo_with"][:2]))

    def order(team: str) -> list[dict]:
        rows = [c for c in cards if c["team"] == team]
        # Забаненные лично — всегда наверху своей команды, чтобы метку
        # было видно с первого взгляда.
        rows.sort(key=lambda c: (not c.get("blocked"), c["score"] is None,
                                 -(c["score"] or 0.0),
                                 c["recent_wins"] - c["recent_games"]))
        return rows

    allies, enemies = order("ally"), order("enemy")

    def brief(c: dict) -> str:
        bits = [c["champion"] or "?"]
        if c["rank_short"]:
            bits.append(c["rank_short"])
        if c["recent_text"]:
            bits.append(c["recent_text"])
        return f"{c['name']} ({', '.join(bits)})"

    lines: list[str] = []
    blocked_cards = [c for c in cards if c.get("blocked")]
    if blocked_cards:
        lines.append("В лобби забаненный тобой: " + "; ".join(
            f"{c['name']} ({c['champion'] or '?'}) — {c['block_label']}"
            for c in blocked_cards))
    reliable = [c for c in allies if c["score"] is not None
                and c["score"] >= 45 and not c["cold"]
                and not c["autofilled"]][:2]
    if reliable:
        lines.append("Опираться: " + "; ".join(brief(c) for c in reliable))

    risky = []
    for c in reversed(allies):
        if c["score"] is None:
            risky.append(c)
        elif c["score"] < 42 or c["cold"] or c["autofilled"]:
            risky.append(c)
        if len(risky) >= 2:
            break
    if risky:
        why = []
        for c in risky:
            reason = [f for f in c["flags"] if f != "смурф?"][:2]
            if not reason and c["score"] is not None:
                reason = [f"оценка {c['score']:.0f}"]
            why.append(f"{c['name']} ({', '.join(reason) or 'слабая форма'})")
        lines.append("Осторожно в своей команде: " + "; ".join(why))

    threats = sorted([c for c in enemies if c["score"] is not None],
                     key=lambda c: -(c["score"] or 0.0))[:2]
    if threats:
        lines.append("Угроза у врага: " + "; ".join(brief(c) for c in threats))

    duos = []
    seen_duo = set()
    for c in cards:
        if c["duo_with"]:
            pair = tuple(sorted([c["name"], c["duo_with"][0]]))
            if pair not in seen_duo:
                seen_duo.add(pair)
                duos.append(" + ".join(pair))
    if duos:
        lines.append("Дуо в лобби: " + "; ".join(duos))
    if not any(c["score"] is not None for c in cards):
        # Профили вообще не загрузились — не пугаем «рисками» без данных.
        lines = ([ln for ln in lines if "забаненный" in ln] +
                 ["Данных мало — профили не загрузились (сеть/прокси?). "
                  "Играй от своего темпа и смотри на игру после первых минут."])
    elif not lines:
        lines.append("Данных мало — играй от своего темпа и смотри на форму после первых минут.")

    for c in cards:
        c.pop("_key", None)

    return {
        "ok": True,
        "cards": allies + enemies,
        "plan": {
            "reliable": [c["riot_id"] for c in reliable],
            "risky": [c["riot_id"] for c in risky],
            "threats": [c["riot_id"] for c in threats],
            "duos": duos,
            "duo_pairs": duo_pairs,
            "lines": lines,
        },
    }


# ------------------------------------------------------------- сервис
class ScoutService:
    """Кэш + параллельная загрузка профилей + сборка скаута."""

    def __init__(self, cache: ScoutCache | None = None,
                 max_workers: int = 8, timeout: float = PROFILE_TIMEOUT,
                 blacklist: Blacklist | None = None):
        self.cache = cache or ScoutCache()
        self.blacklist = blacklist if blacklist is not None else Blacklist()
        self.max_workers = max(1, int(max_workers))
        self.timeout = timeout

    def profile(self, region: str, name: str, tag: str,
                refresh: bool = False) -> dict:
        if not refresh:
            cached = self.cache.get(region, name, tag)
            if cached is not None:
                return cached
        prof = fetch_profile(region, name, tag, timeout=self.timeout)
        if prof.get("ok"):
            self.cache.put(region, name, tag, prof)
        return prof

    def profiles(self, region: str, players: list[dict],
                 refresh: bool = False) -> dict:
        """Профили всех игроков: из кэша сразу, остальные — параллельно."""
        out: dict = {}
        todo: list[tuple[str, str]] = []
        seen: set = set()
        for p in players or []:
            name = str(p.get("name") or "").strip()
            tag = str(p.get("tag") or "").strip()
            key = _pkey(name, tag)
            if not (name and tag) or key in seen or p.get("is_bot"):
                continue
            seen.add(key)
            if not refresh:
                cached = self.cache.get(region, name, tag)
                if cached is not None:
                    out[key] = cached
                    continue
            todo.append((name, tag))
        if todo:
            workers = min(self.max_workers, len(todo))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(fetch_profile, region, n, t, self.timeout):
                        (n, t) for n, t in todo}
                for fut in as_completed(futs):
                    n, t = futs[fut]
                    try:
                        prof = fut.result()
                    except Exception as e:            # noqa: BLE001
                        prof = {"ok": False, "error": str(e)}
                    if prof.get("ok"):
                        # кладём и под запрошенным ником, и под каноническим
                        self.cache.put(region, n, t, prof)
                        if (prof.get("name"), prof.get("tag")) != (n, t):
                            self.cache.put(region, prof.get("name") or n,
                                           prof.get("tag") or t, prof)
                        out[_pkey(prof.get("name") or n,
                                  prof.get("tag") or t)] = prof
                        out[_pkey(n, t)] = prof
        return out

    def scout_live(self, players: list[dict] | None = None, *,
                   allies_meta: dict | None = None,
                   name_to_id: dict | None = None,
                   region: str = "ru", data: dict | None = None,
                   refresh: bool = False) -> dict:
        if players is None:
            data = live_allgamedata() if data is None else data
            players = live_players(data)
        if not players:
            return {"ok": False, "error": "игра сейчас не идёт (нет live-клиента)",
                    "cards": [], "plan": {"lines": []}}
        profs = self.profiles(region, players, refresh=refresh)
        res = build_scout(players, profs, allies_meta=allies_meta,
                          name_to_id=name_to_id,
                          blacklist=self.blacklist.keys(),
                          block_label=self.blacklist.label)
        res["region"] = norm_region(region)
        res["loaded"] = sum(1 for c in res["cards"]
                            if c["score"] is not None)
        return res


# ------------------------------------------------------------- отчёт
def report_text(res: dict) -> str:
    """Текстовый отчёт для консоли (--scout) и логов."""
    if not res or not res.get("ok"):
        return "Скаут: " + str((res or {}).get("error") or "нет данных")
    cards = res.get("cards") or []
    plan = res.get("plan") or {}
    out = [f"Скаут лобби ({res.get('region', '')}), "
           f"профилей загружено: {res.get('loaded', 0)}/{len(cards)}"]
    for line in plan.get("lines") or []:
        out.append("  " + line)
    for team, title in (("ally", "СОЮЗНИКИ"), ("enemy", "ВРАГИ")):
        rows = [c for c in cards if c.get("team") == team]
        if not rows:
            continue
        out.append(title + ":")
        for c in rows:
            bits = [c.get("champion") or "?", c.get("name") or "?",
                    c.get("rank_text") or "нет данных"]
            if c.get("level"):
                bits.append(f"ур.{c['level']}")
            if c.get("recent_text"):
                bits.append(c["recent_text"])
            if c.get("champ_games") is not None:
                bits.append(f"{c.get('champion')}: {c['champ_games']} игр")
            if c.get("score") is not None:
                bits.append(f"оценка {c['score']:.0f}")
            tail = ("  [" + ", ".join(c.get("flags") or []) + "]"
                    if c.get("flags") else "")
            out.append("  " + " | ".join(str(b) for b in bits) + tail)
    return "\n".join(out)
