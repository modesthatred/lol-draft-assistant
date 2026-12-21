"""Кэш данных драфта в SQLite.

Логика: во время драфта сеть не трогаем — всё считается из локальной базы,
поэтому отклик ограничен только скоростью LCU (десятки миллисекунд).
Обновление — раз в сутки, отдельной командой или при запуске, если база пустая.

Таблицы:
  champions — справочник id -> имя/иконка (на случай если сеть лежит)
  matchups  — (main, opponent, win_rate, pick_rate, ban_rate)
  synergy   — (main, partner, win_rate, games, role)
  meta      — время последнего обновления по каждому мейну
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS matchups (
    main_id INTEGER NOT NULL,
    opp_id  INTEGER NOT NULL,
    win_rate REAL,
    pick_rate REAL,
    ban_rate REAL,
    PRIMARY KEY (main_id, opp_id)
);
CREATE TABLE IF NOT EXISTS synergy (
    main_id INTEGER NOT NULL,
    partner_id INTEGER NOT NULL,
    win_rate REAL NOT NULL,
    games INTEGER,
    role TEXT NOT NULL,
    PRIMARY KEY (main_id, partner_id, role)
);
CREATE TABLE IF NOT EXISTS meta (
    main_id INTEGER PRIMARY KEY,
    updated_at REAL NOT NULL,
    role TEXT
);
CREATE TABLE IF NOT EXISTS champions (
    cid INTEGER PRIMARY KEY,
    name TEXT,
    icon TEXT,
    tags TEXT,
    damage TEXT
);
CREATE TABLE IF NOT EXISTS champ_meta (
    cid INTEGER NOT NULL,
    role TEXT NOT NULL,
    win_rate REAL,
    pick_rate REAL,
    ban_rate REAL,
    PRIMARY KEY (cid, role)
);
CREATE TABLE IF NOT EXISTS slugs (
    cid INTEGER PRIMARY KEY,
    slug TEXT,
    counter_role TEXT
);
CREATE TABLE IF NOT EXISTS item_builds (
    cid INTEGER NOT NULL,
    role TEXT NOT NULL,
    slot INTEGER NOT NULL,          -- 0 = ботинки, 1..n = порядок покупок
    item_id INTEGER NOT NULL,
    name TEXT DEFAULT '',
    win_rate REAL DEFAULT 0,
    pick_rate REAL DEFAULT 0,
    games REAL DEFAULT 0,
    patch TEXT DEFAULT '',
    updated_at REAL,
    PRIMARY KEY (cid, role, slot)
);
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS player_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    region TEXT NOT NULL,
    name TEXT NOT NULL,
    tag TEXT NOT NULL,
    url TEXT DEFAULT '',
    checked_ok INTEGER DEFAULT 0,
    last_error TEXT DEFAULT '',
    games INTEGER DEFAULT 0,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS player_matchup (
    acc_key TEXT NOT NULL,
    my_champ INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL,
    opp_id INTEGER NOT NULL,
    games INTEGER NOT NULL,
    losses INTEGER NOT NULL,
    PRIMARY KEY (acc_key, my_champ, role, opp_id)
);
CREATE TABLE IF NOT EXISTS player_items (
    cid INTEGER NOT NULL,
    role TEXT NOT NULL,
    item_id INTEGER NOT NULL,
    cnt INTEGER NOT NULL,
    games INTEGER DEFAULT 0,        -- матчей с предметом (для винрейта)
    wins INTEGER DEFAULT 0,         -- из них побед
    PRIMARY KEY (cid, role, item_id)
);
CREATE TABLE IF NOT EXISTS item_names (
    item_id INTEGER PRIMARY KEY,
    name TEXT DEFAULT '',
    patch TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS personal_match_rows (
    acc_key TEXT NOT NULL,
    match_id TEXT NOT NULL,
    row_json TEXT NOT NULL,         -- строка матча (или {"_skip":1} для нерейтинговых)
    PRIMARY KEY (acc_key, match_id)
);
CREATE TABLE IF NOT EXISTS lolog_match_rows (
    acc_key TEXT NOT NULL,
    game_id TEXT NOT NULL,          -- числовой Riot gameId строкой
    row_json TEXT NOT NULL,         -- нормализованная строка матча (+ queueId/remake)
    PRIMARY KEY (acc_key, game_id)
);
CREATE TABLE IF NOT EXISTS player_champ (
    acc_key TEXT NOT NULL,
    cid INTEGER NOT NULL,
    games INTEGER DEFAULT 0,
    wins INTEGER DEFAULT 0,
    PRIMARY KEY (acc_key, cid)
);
CREATE TABLE IF NOT EXISTS runes (
    cid INTEGER NOT NULL,
    role TEXT NOT NULL,
    rune_id INTEGER NOT NULL,
    name TEXT DEFAULT '',
    url TEXT DEFAULT '',
    source TEXT DEFAULT '',
    updated_at REAL,
    win_rate REAL,                  -- винрейт руны в % (0..100), если есть
    pick_rate REAL,                 -- популярность руны в % (0..100)
    games INTEGER DEFAULT 0,
    extra_json TEXT DEFAULT '',     -- малые руны страницы (JSON)
    PRIMARY KEY (cid, role)
);
CREATE TABLE IF NOT EXISTS player_runes (
    acc_key TEXT NOT NULL,
    cid INTEGER NOT NULL,
    role TEXT NOT NULL,
    rune_id INTEGER NOT NULL,
    name TEXT DEFAULT '',
    games INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (acc_key, cid, role, rune_id)
);
"""


def _acc_key(region: str, name: str, tag: str) -> str:
    """Ключ аккаунта для персональных таблиц (регистр не важен)."""
    return f"{region.strip().lower()}|{name.strip().lower()}|{tag.strip().lstrip('#').lower()}"


class Cache:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # автосинк пишет из фонового потока, а UI читает из главного:
        # WAL даёт параллельные читатели, лок сериализует записи
        self._lock = threading.RLock()
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
        except sqlite3.Error:
            pass
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Если таблица slugs создана старой версией (slug NOT NULL),
        пересоздаём её — иначе частичная вставка роли падает."""
        try:
            info = {r["name"]: r for r in
                    self.conn.execute("PRAGMA table_info(slugs)")}
            if info.get("slug") and info["slug"]["notnull"]:
                self.conn.execute("ALTER TABLE slugs RENAME TO slugs_old")
                self.conn.execute(
                    "CREATE TABLE slugs (cid INTEGER PRIMARY KEY, "
                    "slug TEXT, counter_role TEXT)")
                self.conn.execute(
                    "INSERT INTO slugs (cid, slug, counter_role) "
                    "SELECT cid, slug, NULL FROM slugs_old")
                self.conn.execute("DROP TABLE slugs_old")
        except sqlite3.Error:
            pass
        # 1.3.4: player_matchup стал по-чемпионским (my_champ). Старые базы
        # без колонки переживут миграцию: миграция добавляет столбец с
        # дефолтом 0, старые строки продолжают работать в агрегате по роли.
        try:
            info = {r["name"] for r in
                    self.conn.execute("PRAGMA table_info(player_matchup)")}
            if info and "my_champ" not in info:
                self.conn.execute(
                    "ALTER TABLE player_matchup "
                    "ADD COLUMN my_champ INTEGER NOT NULL DEFAULT 0")
        except sqlite3.Error:
            pass

        # 1.3.6: player_champ стал по-аккаунтным (acc_key) — иначе повторный
        # синк одного аккаунта складывал его же игры второй раз. Старые базы
        # миграцией пересобираем: строки без acc_key переносим в «_legacy».
        try:
            info = {r["name"] for r in
                    self.conn.execute("PRAGMA table_info(player_champ)")}
            if info and "acc_key" not in info:
                self.conn.execute(
                    "ALTER TABLE player_champ RENAME TO player_champ_old")
                self.conn.execute(
                    "CREATE TABLE player_champ (acc_key TEXT NOT NULL, "
                    "cid INTEGER NOT NULL, games INTEGER DEFAULT 0, "
                    "wins INTEGER DEFAULT 0, PRIMARY KEY (acc_key, cid))")
                self.conn.execute(
                    "INSERT OR IGNORE INTO player_champ "
                    "(acc_key, cid, games, wins) "
                    "SELECT '_legacy', cid, games, wins FROM player_champ_old")
                self.conn.execute("DROP TABLE player_champ_old")
        except sqlite3.Error:
            pass

        # 1.3.6: у личных предметов появились игры/победы для винрейта
        try:
            info = {r["name"] for r in
                    self.conn.execute("PRAGMA table_info(player_items)")}
            if info and "games" not in info:
                self.conn.execute(
                    "ALTER TABLE player_items ADD COLUMN games INTEGER DEFAULT 0")
            if info and "wins" not in info:
                self.conn.execute(
                    "ALTER TABLE player_items ADD COLUMN wins INTEGER DEFAULT 0")
        except sqlite3.Error:
            pass

        # 1.3.8: у рун появились винрейт/пикрейт/игры (OP.GG) — старые базы
        # без этих колонок переживают миграцию.
        try:
            info = {r["name"] for r in
                    self.conn.execute("PRAGMA table_info(runes)")}
            if info:
                for col, ddl in (("win_rate", "REAL"), ("pick_rate", "REAL"),
                                 ("games", "INTEGER DEFAULT 0"),
                                 ("extra_json", "TEXT DEFAULT ''")):
                    if col not in info:
                        self.conn.execute(
                            f"ALTER TABLE runes ADD COLUMN {col} {ddl}")
        except sqlite3.Error:
            pass
        try:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS player_runes ("
                "acc_key TEXT NOT NULL, cid INTEGER NOT NULL, "
                "role TEXT NOT NULL, rune_id INTEGER NOT NULL, "
                "name TEXT DEFAULT '', games INTEGER NOT NULL DEFAULT 0, "
                "wins INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (acc_key, cid, role, rune_id))")
        except sqlite3.Error:
            pass

        # 1.3.6: раньше save_account каждый синк добавлял новую строку —
        # чистим дубликаты, оставляя самую свежую запись на аккаунт.
        try:
            self.conn.execute(
                "DELETE FROM player_accounts WHERE id NOT IN ("
                "SELECT MAX(id) FROM player_accounts "
                "GROUP BY lower(region), lower(name), lower(tag))")
            self.conn.commit()
        except sqlite3.Error:
            pass

    # ---------- чемпионы ----------
    def save_champions(self, champs: dict) -> None:
        rows = [(c.cid, c.name, c.icon, ",".join(c.tags), c.damage)
                for c in champs.values()]
        with self._lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO champions VALUES (?,?,?,?,?)", rows)
            self.conn.commit()

    def champion(self, cid: int) -> dict | None:
        r = self.conn.execute("SELECT * FROM champions WHERE cid=?",
                              (cid,)).fetchone()
        return dict(r) if r else None

    def champion_by_name(self, name: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM champions WHERE name=? COLLATE NOCASE",
                              (name,)).fetchone()
        return dict(r) if r else None

    # ---------- матчапы ----------
    def save_matchups(self, main_id: int, data: dict[int, dict]) -> int:
        rows = [(main_id, opp, d.get("win_rate"), d.get("pick_rate"),
                 d.get("ban_rate")) for opp, d in data.items()]
        with self._lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO matchups VALUES (?,?,?,?,?)", rows)
            self.conn.commit()
        return len(rows)

    def matchups(self, main_id: int) -> dict[int, dict]:
        out = {}
        for r in self.conn.execute(
                "SELECT opp_id, win_rate, pick_rate, ban_rate FROM matchups "
                "WHERE main_id=?", (main_id,)):
            out[r["opp_id"]] = {"win_rate": r["win_rate"],
                                "pick_rate": r["pick_rate"],
                                "ban_rate": r["ban_rate"]}
        return out

    def save_champ_meta(self, cid: int, role: str, meta: dict) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO champ_meta VALUES (?,?,?,?,?)",
                (cid, role, meta.get("win_rate"), meta.get("pick_rate"),
                 meta.get("ban_rate")))
            self.conn.commit()

    def champ_meta(self, cid: int, role: str) -> dict:
        # Роль/ид иногда приходят не тем типом (из живого драфта my_role
        # может оказаться не строкой) — sqlite падает InterfaceError и
        # роняет весь refresh. Страхуем приводиением: пусто лучше падения.
        if not isinstance(cid, int) or not isinstance(role, str) or not role:
            return {}
        r = self.conn.execute(
            "SELECT win_rate, pick_rate, ban_rate FROM champ_meta "
            "WHERE cid=? AND role=?", (cid, role)).fetchone()
        return dict(r) if r else {}

    def set_slug(self, cid: int, slug: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO slugs (cid, slug) VALUES (?,?) "
                "ON CONFLICT(cid) DO UPDATE SET slug=excluded.slug",
                (cid, slug))
            self.conn.commit()

    def set_counter_role(self, cid: int, role: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO slugs (cid, counter_role) VALUES (?,?) "
                "ON CONFLICT(cid) DO UPDATE SET counter_role=excluded.counter_role",
                (cid, role))
            self.conn.commit()

    def counter_role(self, cid: int) -> str | None:
        r = self.conn.execute("SELECT counter_role FROM slugs WHERE cid=?",
                              (cid,)).fetchone()
        return r["counter_role"] if r else None

    def item_roles(self, cid: int) -> list[str]:
        """Роли, для которых у чемпиона есть собранный билд.

        Нужна, когда роль из конфига не совпала с ролью пика: пул собран под
        одну роль, а в драфте встретился чемпион с другой. Молчать тут нельзя —
        билд есть, просто лежит в соседней роли.
        """
        return [r["role"] for r in self.conn.execute(
            "SELECT DISTINCT role FROM item_builds WHERE cid=? ORDER BY role",
            (cid,))]

    def get_slug(self, cid: int) -> str | None:
        r = self.conn.execute("SELECT slug FROM slugs WHERE cid=?",
                              (cid,)).fetchone()
        return r["slug"] if r else None

    def opponent_ban_rates(self) -> dict[int, float]:
        """Сводный бан-рейт по всем мейнам — по нему оцениваем риск бана."""
        out: dict[int, float] = {}
        for r in self.conn.execute(
                "SELECT opp_id, AVG(ban_rate) b FROM matchups "
                "WHERE ban_rate IS NOT NULL GROUP BY opp_id"):
            out[r["opp_id"]] = r["b"] or 0.0
        return out

    # ---------- предметы ----------
    def save_items(self, cid: int, role: str, path: list[dict],
                   boots: list[dict], patch: str = "") -> int:
        """Кладёт порядок покупок и ботинки. slot=0 — ботинки."""
        now = time.time()
        rows = []
        for b in (boots[:1] if boots else []):
            rows.append((cid, role, 0, b.get("item_id", 0),
                         b.get("name", ""), b.get("win_rate", 0.0),
                         b.get("pick_rate", 0.0), 0.0, patch, now))
        for slot, item in enumerate(path, 1):
            rows.append((cid, role, slot, item.get("item_id", 0),
                         item.get("name", ""), item.get("win_rate", 0.0),
                         item.get("pick_rate", 0.0),
                         item.get("games", 0.0), patch, now))
        with self._lock:
            # чистим целиком: новый билд может оказаться короче старого, и
            # без этого старые слоты остались бы в базе навсегда — вместе с
            # протухшим патчем, из-за которого items_stale() врал
            self.conn.execute("DELETE FROM item_builds WHERE cid=? AND role=?",
                              (cid, role))
            self.conn.executemany(
                "INSERT OR REPLACE INTO item_builds "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            self.conn.commit()
        return len(rows)

    def items(self, cid: int, role: str, limit: int = 3) -> list[dict]:
        out = []
        for r in self.conn.execute(
                "SELECT slot, item_id, name, win_rate, pick_rate, games, "
                "patch FROM item_builds WHERE cid=? AND role=? AND slot>0 "
                "ORDER BY slot LIMIT ?", (cid, role, limit)):
            out.append(dict(r))
        return out

    def boots(self, cid: int, role: str) -> dict | None:
        r = self.conn.execute(
            "SELECT item_id, name, win_rate, pick_rate, patch "
            "FROM item_builds WHERE cid=? AND role=? AND slot=0",
            (cid, role)).fetchone()
        return dict(r) if r else None

    def items_patch(self, cid: int, role: str) -> str | None:
        r = self.conn.execute(
            "SELECT patch FROM item_builds WHERE cid=? AND role=? LIMIT 1",
            (cid, role)).fetchone()
        return r["patch"] if r else None

    def save_item_dictionary(self, names: dict, patch: str = "") -> None:
        """Полный справочник id -> название предмета (Data Dragon, текущий
        патч). Нужен для личных предметов из матчей: их id может не совпасть
        с id из билдов op.gg, и без справочника имя было пустым."""
        rows = []
        for k, v in (names or {}).items():
            try:
                iid = int(k)
            except (TypeError, ValueError):
                continue
            nm = str(v or "").strip()
            if iid and nm:
                rows.append((iid, nm, patch))
        if not rows:
            return
        with self._lock:
            self.conn.execute("DELETE FROM item_names")
            self.conn.executemany(
                "INSERT OR REPLACE INTO item_names (item_id, name, patch) "
                "VALUES (?,?,?)", rows)
            self.conn.commit()

    def item_names(self) -> dict[int, str]:
        """Справочник id -> название предмета: Data Dragon + собранные билды."""
        out: dict[int, str] = {}
        for r in self.conn.execute(
                "SELECT item_id, name FROM item_names WHERE name != ''"):
            out[r["item_id"]] = r["name"]
        for r in self.conn.execute(
                "SELECT DISTINCT item_id, name FROM item_builds "
                "WHERE name IS NOT NULL AND name != ''"):
            if r["item_id"] not in out:
                out[r["item_id"]] = r["name"]
        return out

    def has_items(self, cid: int, role: str) -> bool:
        return bool(self.items(cid, role, limit=1))

    def items_stale(self, cid: int, role: str, max_age_h: float,
                    patch: str = "") -> bool:
        """Протурели ли предметы: по времени или из-за смены патча."""
        r = self.conn.execute(
            "SELECT updated_at, patch FROM item_builds "
            "WHERE cid=? AND role=? LIMIT 1", (cid, role)).fetchone()
        if r is None:
            return True
        if (time.time() - (r["updated_at"] or 0)) > max_age_h * 3600:
            return True
        # патч сменился, а предметы из старого — обязаны обновиться
        return bool(patch) and bool(r["patch"]) and r["patch"] != patch

    # ---------- персональные данные игрока (u.gg) ----------
    # Советы «что банить против моих мейнов» и «какие предметы брать мне»
    # строятся по истории самого игрока: до трёх аккаунтов (мейн + смурфы
    # на других серверах), их матчи складываются в один агрегат по ролям.
    def save_account(self, acc: dict) -> None:
        """Строка аккаунта — одна на Riot ID: повторный синк обновляет её,
        а не плодит дубликаты (раньше их набегало по числу синков)."""
        region, name = acc.get("region", ""), acc.get("name", "")
        tag = acc.get("tag", "")
        vals = (acc.get("url", ""), 1 if acc.get("ok") else 0,
                acc.get("error", ""), acc.get("games", 0))
        with self._lock:
            rows = self.conn.execute(
                "SELECT id FROM player_accounts WHERE lower(region)=lower(?) "
                "AND lower(name)=lower(?) AND lower(tag)=lower(?) "
                "ORDER BY id DESC", (region, name, tag)).fetchall()
            if rows:
                keep = rows[0]["id"]
                self.conn.execute(
                    "UPDATE player_accounts SET region=?, name=?, tag=?, "
                    "url=?, checked_ok=?, last_error=?, games=?, updated_at=? "
                    "WHERE id=?", (region, name, tag, *vals, time.time(), keep))
                if len(rows) > 1:
                    self.conn.executemany(
                        "DELETE FROM player_accounts WHERE id=?",
                        [(r["id"],) for r in rows[1:]])
            else:
                self.conn.execute(
                    "INSERT INTO player_accounts (region, name, tag, url, "
                    "checked_ok, last_error, games, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (region, name, tag, *vals, time.time()))
            self.conn.commit()

    def accounts(self) -> list[dict]:
        out = []
        for r in self.conn.execute(
                "SELECT id, region, name, tag, url, checked_ok, "
                "last_error, games, updated_at FROM player_accounts "
                "ORDER BY id"):
            d = dict(r)
            d["ok"] = bool(r["checked_ok"])
            out.append(d)
        return out

    def delete_account(self, acc_id: int) -> None:
        acc = next((a for a in self.accounts() if a["id"] == acc_id), None)
        with self._lock:
            if acc:
                key = _acc_key(acc["region"], acc["name"], acc["tag"])
                self.conn.execute(
                    "DELETE FROM player_matchup WHERE acc_key=?", (key,))
                try:
                    self.conn.execute(
                        "DELETE FROM lolog_match_rows WHERE acc_key=?", (key,))
                    self.conn.execute(
                        "DELETE FROM personal_match_rows WHERE acc_key=?",
                        (key,))
                except sqlite3.Error:
                    pass
            self.conn.execute("DELETE FROM player_accounts WHERE id=?",
                              (acc_id,))
            self.conn.commit()

    def save_player_matches(self, acc: dict, rows: list) -> None:
        """Агрегирует матчи аккаунта в личные проигрыши (по чемпиону и роли)."""
        from . import ugg
        key = _acc_key(acc["region"], acc["name"], acc["tag"])
        agg = ugg.aggregate_losses(rows)
        with self._lock:
            self.conn.execute("DELETE FROM player_matchup WHERE acc_key=?",
                              (key,))
            for (my_champ, ugg_role, opp_id), v in agg.items():
                self.conn.execute(
                    "INSERT OR REPLACE INTO player_matchup "
                    "(acc_key, my_champ, role, opp_id, games, losses) "
                    "VALUES (?,?,?,?,?,?)",
                    (key, my_champ,
                     ugg.UGG_TO_ROLE.get(ugg_role, "any"),
                     opp_id, v["games"], v["losses"]))
            self.conn.execute(
                "UPDATE player_accounts SET games=?, updated_at=? "
                "WHERE region=? AND name=? AND tag=?",
                (len(rows), time.time(), acc.get("region", ""),
                 acc.get("name", ""), acc.get("tag", "")))
            self.conn.commit()

    def personal_match_rows(self, acc: dict) -> dict:
        """Кэш разобранных матчей аккаунта: {match_id: строка или {"_skip":1}}.

        Нужен, чтобы повторный синк не тянул заново по 100 деталей матчей
        (Blitz отдаёт каждую отдельным запросом) — докачиваются только новые.
        """
        key = _acc_key(acc.get("region", ""), acc.get("name", ""),
                       acc.get("tag", ""))
        out: dict = {}
        for r in self.conn.execute(
                "SELECT match_id, row_json FROM personal_match_rows "
                "WHERE acc_key=?", (key,)):
            try:
                out[r["match_id"]] = json.loads(r["row_json"])
            except (TypeError, ValueError):
                continue
        return out

    def save_personal_match_rows(self, acc: dict, rows: dict) -> None:
        key = _acc_key(acc.get("region", ""), acc.get("name", ""),
                       acc.get("tag", ""))
        with self._lock:
            self.conn.execute(
                "DELETE FROM personal_match_rows WHERE acc_key=?", (key,))
            self.conn.executemany(
                "INSERT INTO personal_match_rows (acc_key, match_id, row_json) "
                "VALUES (?,?,?)",
                [(key, str(mid), json.dumps(row, ensure_ascii=False))
                 for mid, row in rows.items()])
            self.conn.commit()

    # --- полная история LeagueOfGraphs (см. draft/lolog_personal.py) ---
    def lolog_rows(self, acc: dict) -> dict:
        """Кэш разобранных матчей LeagueOfGraphs: {game_id: строка}."""
        key = _acc_key(acc.get("region", ""), acc.get("name", ""),
                       acc.get("tag", ""))
        out: dict = {}
        for r in self.conn.execute(
                "SELECT game_id, row_json FROM lolog_match_rows "
                "WHERE acc_key=?", (key,)):
            try:
                out[r["game_id"]] = json.loads(r["row_json"])
            except (TypeError, ValueError):
                continue
        return out

    def save_lolog_rows(self, acc: dict, rows: dict) -> None:
        key = _acc_key(acc.get("region", ""), acc.get("name", ""),
                       acc.get("tag", ""))
        with self._lock:
            self.conn.execute(
                "DELETE FROM lolog_match_rows WHERE acc_key=?", (key,))
            self.conn.executemany(
                "INSERT INTO lolog_match_rows (acc_key, game_id, row_json) "
                "VALUES (?,?,?)",
                [(key, str(gid), json.dumps(row, ensure_ascii=False))
                 for gid, row in rows.items()])
            self.conn.commit()

    def player_losses(self, role: str = "",
                      cid: int = 0) -> list[dict]:
        """Кто чаще всего бьёт игрока: [{opp_id, games, losses}].

        role — роль моей линии; cid — если нужна картинка «с кем я проигрываю
        на конкретном чемпионе» (до драфта, по каждому мейну). Без cid —
        агрегат по всем моим чемпионам роли.
        """
        sql = ("SELECT opp_id, SUM(games) g, SUM(losses) l FROM player_matchup")
        cond, args = [], []
        if cid:
            cond.append("my_champ=?")
            args.append(cid)
        if role:
            cond.append("role IN (?,?)")
            args.extend([role, "any"])
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += (" GROUP BY opp_id HAVING l > 0 "
                "ORDER BY l DESC, g DESC")
        out = []
        for r in self.conn.execute(sql, args).fetchall():
            out.append({"opp_id": r["opp_id"], "games": r["g"],
                        "losses": r["l"],
                        "loss_rate": (r["l"] / r["g"]) if r["g"] else 0.0})
        return out

    # --- большие предметы и ботинки ---
    # «Большой предмет» — завершённый (legendary/mythic): id от 2400 и выше.
    # Тринкеты (3340-3365), расходники и ботинки исключаем: ботинки —
    # отдельная строка в сводке, а не один из трёх «больших».
    TRINKET_IDS = range(3340, 3366)
    BOOTS_IDS = {3001, 3006, 3009, 3020, 3047, 3111, 3158, 3117, 3001,
                 2422, 3170}

    @classmethod
    def is_big_item(cls, item_id: int) -> bool:
        return bool(item_id) and 2400 <= item_id <= 9999 \
            and item_id not in cls.TRINKET_IDS \
            and item_id not in cls.BOOTS_IDS

    @classmethod
    def is_boots(cls, item_id: int) -> bool:
        return item_id in cls.BOOTS_IDS

    def player_items(self, cid: int, role: str, limit: int = 3,
                     big_only: bool = False) -> list[dict]:
        """Мои предметы по чемпиону и роли.

        big_only — только завершённые предметы (без зелий/вардов/тринкетов):
        ровно те «большие», которые просили в сводке.
        """
        rows = self.conn.execute(
            "SELECT item_id, cnt, games, wins FROM player_items "
            "WHERE cid=? AND role IN (?,?) "
            "ORDER BY cnt DESC LIMIT 60", (cid, role, "any")).fetchall()
        out = []
        for r in rows:
            if big_only and not self.is_big_item(r["item_id"]):
                continue
            out.append({"item_id": r["item_id"], "cnt": r["cnt"],
                        "games": r["games"] or 0, "wins": r["wins"] or 0})
            if len(out) >= limit:
                break
        return out

    def player_boots(self, cid: int, role: str) -> dict | None:
        row = self.conn.execute(
            "SELECT item_id, SUM(cnt) n, SUM(games) g, SUM(wins) w "
            "FROM player_items "
            "WHERE cid=? AND role IN (?,?) GROUP BY item_id "
            "ORDER BY n DESC LIMIT 12", (cid, role, "any")).fetchall()
        for r in row:
            if self.is_boots(r["item_id"]):
                return {"item_id": r["item_id"], "cnt": r["n"],
                        "games": int(r["g"] or 0), "wins": int(r["w"] or 0)}
        return None

    def rival_items(self, cid: int, role: str, limit: int = 3
                    ) -> list[dict]:
        """Общие (мета) предметы чемпиона на роли, отсортированные по
        винрейту: отвечают на вопрос «что оптимально», а не «что я ношу»."""
        rows = self.conn.execute(
            "SELECT slot, item_id, name, win_rate, games FROM item_builds "
            "WHERE cid=? AND role=? AND slot>0 ORDER BY slot",
            (cid, role)).fetchall()
        out = [dict(r) for r in rows]
        if not out:
            for alt in self.item_roles(cid):
                rows = self.conn.execute(
                    "SELECT slot, item_id, name, win_rate, games "
                    "FROM item_builds WHERE cid=? AND role=? AND slot>0 "
                    "ORDER BY slot", (cid, alt)).fetchall()
                if rows:
                    out = [dict(r) for r in rows]
                    break
        meta = self.meta_items(cid, role, limit=limit)
        ids = {r["item_id"] for r in out}
        for m in meta:
            if m["item_id"] not in ids:
                out.append({"item_id": m["item_id"], "name": m.get("name"),
                            "win_rate": 0.0, "games": 0.0})
        # мету, у которой нет винрейта (lolalytics), валит в конец
        out = [r for r in out if self.is_big_item(r.get("item_id", 0))]
        out.sort(key=lambda r: -(r.get("win_rate") or 0))
        return out[:limit]

    def rival_boots(self, cid: int, role: str) -> dict | None:
        return self.boots(cid, role)

    # ---------- руны ----------
    def save_rune(self, cid: int, role: str, rune: dict,
                  source: str = "lolalytics") -> None:
        extra = rune.get("extra") or {}
        extra_txt = json.dumps(extra, ensure_ascii=False) if extra else ""
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO runes (cid, role, rune_id, name, "
                "url, source, updated_at, win_rate, pick_rate, games, "
                "extra_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (cid, role, rune.get("rune_id", 0), rune.get("name", ""),
                 rune.get("url", ""), rune.get("source") or source,
                 time.time(), rune.get("win_rate"), rune.get("pick_rate"),
                 int(rune.get("games") or 0), extra_txt))
            self.conn.commit()

    def rune(self, cid: int, role: str) -> dict | None:
        r = self.conn.execute(
            "SELECT rune_id, name, url, source, win_rate, pick_rate, games, "
            "extra_json, updated_at FROM runes WHERE cid=? AND role=?",
            (cid, role)).fetchone()
        if r:
            d = dict(r)
            try:
                d["extra"] = json.loads(d.get("extra_json") or "{}") or {}
            except (TypeError, ValueError):
                d["extra"] = {}
            d.pop("extra_json", None)
            return d
        # Руну с чужой роли не подсовываем: Grasp для лесного Шена — бред.
        # Нет руны для этой роли — пусть лучше будет «нет данных».
        return None

    # ---------- личные руны (по аккаунтам, из истории матчей) ----------
    def save_player_runes(self, acc: dict, rows: list) -> None:
        """Пересобирает личные руны аккаунта из его отобранных матчей."""
        from . import ugg
        key = _acc_key(acc["region"], acc["name"], acc["tag"])
        packs = ugg.personal_runes(rows)
        flat = []
        for (cid, ugg_role), runes in packs.items():
            role = ugg.UGG_TO_ROLE.get(ugg_role, "any")
            for r in runes:
                flat.append((key, int(cid), role, int(r["rune_id"]),
                             r.get("name") or "", int(r["games"]),
                             int(r["wins"])))
        with self._lock:
            self.conn.execute("DELETE FROM player_runes WHERE acc_key=?",
                              (key,))
            if flat:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO player_runes "
                    "(acc_key, cid, role, rune_id, name, games, wins) "
                    "VALUES (?,?,?,?,?,?,?)", flat)
            self.conn.commit()
        # если таблицы ещё нет (старая база без миграции) — создаём и пробуем
        # ещё раз; ошибки не роняют синк личной истории

    def player_runes(self, cid: int, role: str) -> list[dict]:
        """Мои главные руны на чемпионе и роли: [{rune_id, name, games, wins}]."""
        rows = self.conn.execute(
            "SELECT rune_id, MAX(name) name, SUM(games) games, "
            "SUM(wins) wins FROM player_runes "
            "WHERE cid=? AND role IN (?,?) "
            "GROUP BY rune_id ORDER BY games DESC, wins DESC, rune_id",
            (cid, role, "any")).fetchall()
        return [{"rune_id": r["rune_id"], "name": r["name"] or "",
                 "games": int(r["games"] or 0), "wins": int(r["wins"] or 0)}
                for r in rows]

    def player_champ_games(self, cid: int, role: str) -> int:
        """Сколько моих матчей на чемпионе и роли посчитано в профиле.

        Сумма игр по всем рунам = числу матчей (в каждом матче ровно одна
        главная руна), агрегируется по всем аккаунтам. Используется в
        подписи «профиль (N игр)» в сводке и «мои (N игр)» в билде пика."""
        r = self.conn.execute(
            "SELECT COALESCE(SUM(games), 0) g FROM player_runes "
            "WHERE cid=? AND role IN (?,?)",
            (cid, role, "any")).fetchone()
        return int(r["g"] or 0) if r else 0

    def save_player_items(self, cid: int, role: str, items: list) -> None:
        with self._lock:
            self.conn.execute(
                "DELETE FROM player_items WHERE cid=? AND role=?", (cid, role))
            self.conn.executemany(
                "INSERT INTO player_items "
                "(cid, role, item_id, cnt, games, wins) VALUES (?,?,?,?,?,?)",
                [(cid, role, i["item_id"], i["cnt"],
                  int(i.get("games") or 0), int(i.get("wins") or 0))
                 for i in items])
            self.conn.commit()

    def save_player_champ(self, acc: dict, stats: list) -> None:
        """Сводка игрока по чемпионам: игры и победы ЗАМЕНЯЮТ прошлые цифры
        этого аккаунта, но складываются с другими аккаунтами (мейн + смурф).
        Иначе каждый новый синк одного профиля удваивал бы его же счёт.
        """
        key = _acc_key(acc.get("region", ""), acc.get("name", ""),
                       acc.get("tag", ""))
        agg: dict[int, dict] = {}
        for row in stats:
            cid = row.get("championId")
            if not cid:
                continue
            slot = agg.setdefault(cid, {"games": 0, "wins": 0})
            slot["games"] += int(row.get("totalMatches") or 0)
            slot["wins"] += int(row.get("wins") or 0)
        with self._lock:
            self.conn.execute("DELETE FROM player_champ WHERE acc_key=?",
                              (key,))
            for cid, v in agg.items():
                self.conn.execute(
                    "INSERT INTO player_champ (acc_key, cid, games, wins) "
                    "VALUES (?,?,?,?)", (key, cid, v["games"], v["wins"]))
            self.conn.commit()

    def player_champ(self) -> dict[int, dict]:
        out: dict[int, dict] = {}
        for r in self.conn.execute(
                "SELECT cid, SUM(games) g, SUM(wins) w FROM player_champ "
                "GROUP BY cid"):
            out[r["cid"]] = {"games": r["g"], "wins": r["w"]}
        return out

    def player_data_stale(self, max_age_h: float = 12.0) -> bool:
        """Персональные данные перечитываем не чаще раза в max_age_h часов."""
        r = self.conn.execute(
            "SELECT MAX(updated_at) t FROM player_accounts").fetchone()
        return not r or not r["t"] or \
            (time.time() - r["t"]) > max_age_h * 3600

    # ---------- общее состояние (номер патча и пр.) ----------    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO app_state (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))
            self.conn.commit()

    def get_state(self, key: str) -> str | None:
        r = self.conn.execute("SELECT value FROM app_state WHERE key=?",
                              (key,)).fetchone()
        return r["value"] if r else None

    # ---------- расширенный набор чемпионов роли ----------
    # Контрпики всех чемпионов роли уходят в matchups так же, как у мейнов
    # пула, но их «свежесть» держится отдельным маркером: разово качать и
    # перекачивать 100+ страниц вместе с пулом нельзя — сам запуск приложения
    # уходил бы в сеть на десяток минут. Роль-маркер обновляется раз в
    # all_champions_ttl_hours (по умолчанию неделю).
    _ALL_META_PREFIX = "all_meta:"

    # ---------- мета-предметы lolalytics (второй источник) ----------
    def save_meta_items(self, cid: int, role: str, core: list[dict],
                        patch: str = "") -> None:
        """Ядро сборки с lolalytics. slot<0 — второй источник, чтобы не
        перемешивать с основным билдом op.gg (slot>0)."""
        now = time.time()
        rows = [(cid, role, -(i + 1), it.get("item_id", 0),
                 it.get("name", ""), 0.0, 0.0, 0.0, patch, now)
                for i, it in enumerate(core or [])]
        with self._lock:
            self.conn.execute(
                "DELETE FROM item_builds WHERE cid=? AND role=? AND slot<0",
                (cid, role))
            if rows:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO item_builds "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            self.conn.commit()

    def meta_items(self, cid: int, role: str, limit: int = 3) -> list[dict]:
        out = []
        for r in self.conn.execute(
                "SELECT item_id, name, patch FROM item_builds "
                "WHERE cid=? AND role=? AND slot<0 ORDER BY slot LIMIT ?",
                (cid, role, limit)):
            out.append(dict(r))
        return out

    def meta_items_stale(self, cid: int, role: str, max_age_h: float,
                         patch: str = "") -> bool:
        r = self.conn.execute(
            "SELECT updated_at, patch FROM item_builds "
            "WHERE cid=? AND role=? AND slot<0 LIMIT 1",
            (cid, role)).fetchone()
        if r is None:
            return True
        if (time.time() - (r["updated_at"] or 0)) > max_age_h * 3600:
            return True
        # «16.24» и «16.24.1» — один и тот же патч: lolalytics отдаёт
        # укороченную версию, Data Dragon — полную.
        if patch and r["patch"]:
            a, b = str(r["patch"]), str(patch)
            if a != b and not a.startswith(b + ".") \
                    and not b.startswith(a + "."):
                return True
        return False

    # ---------- 1.3: пре-драфт сводка по пулу ----------
    def pool_common_items(self, cids, role: str, limit: int = 3) -> list[dict]:
        """Самые частые предметы билдов пула — «усреднённый» билд.

        До начала драфта показываем, что вообще собирать на мейнах: берём
        core-слоты всех чемпионов пула (роль primero, затем любые роли) и
        считаем, какой предмет встречается чаще. Это не персональная
        статистика, а мета по пулу — для любого драфта одинаковая.
        """
        ids = [c for c in cids]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT item_id, name, COUNT(*) n FROM item_builds "
            f"WHERE cid IN ({marks}) AND slot>0 AND role IN (?,?) "
            f"GROUP BY item_id ORDER BY n DESC LIMIT ?",
            (*ids, role, "any", limit)).fetchall()
        if not rows:
            rows = self.conn.execute(
                f"SELECT item_id, name, COUNT(*) n FROM item_builds "
                f"WHERE cid IN ({marks}) AND slot>0 "
                f"GROUP BY item_id ORDER BY n DESC LIMIT ?",
                (*ids, limit)).fetchall()
        return [{"item_id": r["item_id"], "name": r["name"],
                 "games": r["n"]} for r in rows]

    def pool_personal_items(self, cids, role: str,
                            limit: int = 3) -> list[dict]:
        """Мои личные предметы по пулу (из победных игр всех аккаунтов)."""
        ids = [c for c in cids]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT item_id, SUM(cnt) n FROM player_items "
            f"WHERE cid IN ({marks}) AND role IN (?,?) "
            f"GROUP BY item_id ORDER BY n DESC LIMIT ?",
            (*ids, role, "any", limit)).fetchall()
        if not rows:
            rows = self.conn.execute(
                f"SELECT item_id, SUM(cnt) n FROM player_items "
                f"WHERE cid IN ({marks}) "
                f"GROUP BY item_id ORDER BY n DESC LIMIT ?",
                (*ids, limit)).fetchall()
        return [{"item_id": r["item_id"], "games": r["n"]} for r in rows]

    # ---------- общее состояние (номер патча и пр.) ----------
    def set_state(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO app_state (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))
            self.conn.commit()

    def get_state(self, key: str) -> str | None:
        r = self.conn.execute("SELECT value FROM app_state WHERE key=?",
                              (key,)).fetchone()
        return r["value"] if r else None

    def mark_all_meta(self, role: str) -> None:
        self.set_state(self._ALL_META_PREFIX + role, str(time.time()))

    def all_meta_stale(self, role: str, max_age_h: float = 168.0) -> bool:
        raw = self.get_state(self._ALL_META_PREFIX + role)
        if raw is None:
            return True
        try:
            return time.time() - float(raw) > max_age_h * 3600
        except (TypeError, ValueError):
            return True

    # ---------- синергии ----------
    def save_synergies(self, main_id: int, role: str,
                       data: dict[int, dict]) -> int:
        rows = [(main_id, partner, d.get("win_rate"), d.get("games"), role)
                for partner, d in data.items()]
        with self._lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO synergy VALUES (?,?,?,?,?)", rows)
            self.conn.commit()
        return len(rows)

    def synergies(self, main_id: int, role: str) -> dict[int, dict]:
        out = {}
        for r in self.conn.execute(
                "SELECT partner_id, win_rate, games FROM synergy "
                "WHERE main_id=? AND role=?", (main_id, role)):
            out[r["partner_id"]] = {"win_rate": r["win_rate"],
                                    "games": r["games"]}
        return out

    def has_role(self, role: str) -> bool:
        return bool(self.conn.execute(
            "SELECT 1 FROM synergy WHERE role=? LIMIT 1", (role,)).fetchone())

    # ---------- метаданные обновления ----------
    def mark_updated(self, main_id: int, role: str | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO meta VALUES (?,?,?)",
                (main_id, time.time(), role))
            self.conn.commit()

    def last_update(self, main_id: int) -> float | None:
        r = self.conn.execute("SELECT updated_at FROM meta WHERE main_id=?",
                              (main_id,)).fetchone()
        return r["updated_at"] if r else None

    def is_stale(self, main_id: int, max_age_h: float = 24.0) -> bool:
        """Устарело, если нет свежей метки ИЛИ роль для контрпиков не подобрана:
        после синка только синергий роль может остаться пустой."""
        ts = self.last_update(main_id)
        if ts is None:
            return True
        if (time.time() - ts) > max_age_h * 3600:
            return True
        return not self.counter_role(main_id)

    def status(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT m.main_id, c.name, m.updated_at, m.role FROM meta m "
            "LEFT JOIN champions c ON c.cid=m.main_id ORDER BY c.name")]

    def clear(self) -> None:
        with self._lock:
            for t in ("matchups", "synergy", "meta"):
                self.conn.execute(f"DELETE FROM {t}")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()
