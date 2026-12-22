"""Тесты скаута лобби: разбор данных, флаги, блэклист, кэш, план.

Запуск:  python tests/test_scout.py
Сеть не нужна: ответы Blitz и Live Client API подменяются фикстурами.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:                                  # noqa: BLE001
        pass

from draft import scout  # noqa: E402

NAMES_TO_ID = {"Shen": 98, "Vi": 254, "Ahri": 103, "Jinx": 222,
               "Lulu": 117, "Yone": 777, "Aatrox": 266}


def _acc(level=730, tier="PLATINUM", rank="II", lp=89, wins=280, losses=278):
    return {"account": {"game_name": "Test", "tag_line": "RU1"},
            "summoner": {"summoner_level": level},
            "league_lol": [{"queue_type": "RANKED_SOLO_5x5", "tier": tier,
                            "rank": rank, "league_points": lp,
                            "wins": wins, "losses": losses}]}


def _play(total=20, wins=14, roles=None, champs=None, with_=None):
    return {"total_games": total, "wins": wins,
            "roles": roles or {"JUNGLE": total},
            "champion_counts": champs or {"98": 19, "254": 1},
            "recently_played_with": with_ or []}


def _player(team, name, tag, champ, bot=False):
    return {"team": team, "riot_id": f"{name}#{tag}", "name": name,
            "tag": tag, "champion": champ, "summoner": name, "is_bot": bot}


class HelperTests(unittest.TestCase):
    def test_parse_riot_id(self):
        self.assertEqual(scout.parse_riot_id("Глубокая гавань#RU1"),
                         ("Глубокая гавань", "RU1"))
        self.assertEqual(scout.parse_riot_id("Name#with#hash"),
                         ("Name#with", "hash"))
        self.assertEqual(scout.parse_riot_id("NoTag"), ("NoTag", ""))

    def test_norm_region(self):
        self.assertEqual(scout.norm_region("ru1"), "RU")
        self.assertEqual(scout.norm_region("euw1"), "EUW")
        self.assertEqual(scout.norm_region("EUN1"), "EUNE")
        self.assertEqual(scout.norm_region(""), "RU")

    def test_rank_text(self):
        self.assertEqual(scout.rank_text("PLATINUM", "2", 89),
                         "Платина 2 · 89 LP")
        self.assertEqual(scout.rank_text("MASTER", "I", 350),
                         "Мастер · 350 LP")
        self.assertEqual(scout.rank_text(None, None, None), "Без ранга")
        self.assertEqual(scout.rank_short("EMERALD", 4, 83), "E4 83LP")

    def test_champ_norm(self):
        self.assertEqual(scout.norm_champ("Kai'Sa"), scout.norm_champ("Kaisa"))
        self.assertEqual(scout.norm_champ("Dr. Mundo"), "drmundo")


class ProfileTests(unittest.TestCase):
    def test_normalize(self):
        p = scout.normalize_profile(
            "ru1", "test", "ru1", _acc(level=44, wins=30, losses=5),
            _play(10, 9, with_=[{"game_name": "S1r0", "tag_line": "1234",
                                 "games": 3, "wins": 2}]))
        self.assertTrue(p["ok"])
        self.assertEqual(p["region"], "RU")
        self.assertEqual(p["level"], 44)
        self.assertEqual(p["tier"], "PLATINUM")
        self.assertEqual(p["recent_games"], 10)
        self.assertEqual(p["played_with"][0]["tag"], "1234")
        self.assertTrue(p["has_play"])

    def test_fetch_profile(self):
        calls = []

        def fake(url, **kw):
            calls.append(url)
            if "riot_account" in url:
                return _acc()
            if "playstyles" in url:
                return _play()
            raise AssertionError(url)

        with mock.patch.object(scout.net, "get_json", fake):
            p = scout.fetch_profile("ru", "Глубокая гавань", "RU1")
        self.assertTrue(p["ok"])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("Глубокая гавань", calls[0])     # имя закодировано
        self.assertIn("/RU/", calls[0])

    def test_fetch_profile_both_fail(self):
        with mock.patch.object(scout.net, "get_json",
                               side_effect=scout.net.NetError("boom")):
            p = scout.fetch_profile("ru", "X", "RU1")
        self.assertFalse(p["ok"])
        self.assertIn("error", p)


class LiveTests(unittest.TestCase):
    DATA = {
        "activePlayer": {"riotId": "Me#RU1", "summonerName": "Me"},
        "allPlayers": [
            {"riotId": "Me#RU1", "summonerName": "Me", "championName": "Shen",
             "team": "CHAOS", "isBot": False, "position": "JUNGLE"},
            {"riotId": "Ally#RU1", "summonerName": "Ally",
             "championName": "Vi", "team": "CHAOS", "isBot": False},
            {"riotId": "Enemy#RU1", "summonerName": "Enemy",
             "championName": "Yone", "team": "ORDER", "isBot": False},
            {"riotId": "", "summonerName": "Bot", "championName": "Ahri",
             "team": "ORDER", "isBot": True},
        ],
    }

    def test_live_players_team_side(self):
        players = scout.live_players(self.DATA)
        self.assertEqual([p["team"] for p in players],
                         ["ally", "ally", "enemy", "enemy"])
        self.assertEqual(scout.active_riot_id(self.DATA), "Me#RU1")
        bot = players[-1]
        self.assertTrue(bot["is_bot"])
        self.assertEqual(bot["name"], "Bot")
        self.assertEqual(players[0]["tag"], "RU1")
        # 1.3.8: позиция из Live Client API доходит до карточки (роль для
        # блока предметов в игре)
        self.assertEqual(players[0]["position"], "JUNGLE")

    def test_region_for_active(self):
        accounts = [{"region": "euw1", "name": "Modesthate", "tag": "EUW"},
                    {"region": "ru", "name": "Глубокая гавань", "tag": "RU1"}]
        self.assertEqual(scout.region_for_active("Глубокая гавань#RU1",
                                                 accounts), "RU")
        self.assertEqual(scout.region_for_active("Modesthate#EUW",
                                                 accounts), "EUW")
        self.assertEqual(scout.region_for_active("Unknown#X", accounts), "RU")


class GameflowTests(unittest.TestCase):
    """Экран загрузки: состав из /lol-gameflow/v1/session (фаза GameStart)."""

    @staticmethod
    def _flow(one=(), two=(), sels=(), phase="GameStart"):
        return {
            "phase": phase,
            "gameData": {
                "gameId": 777,
                "teamOne": list(one),
                "teamTwo": list(two),
                "playerChampionSelections": list(sels),
            },
        }

    def test_role_from_position(self):
        self.assertEqual(scout.role_from_position("JUNGLE"), "jungle")
        self.assertEqual(scout.role_from_position("utility"), "support")
        self.assertEqual(scout.role_from_position("BOTTOM"), "adc")
        self.assertEqual(scout.role_from_position(""), "")
        self.assertEqual(scout.role_from_position("DUEL"), "")

    def test_players_from_gameflow(self):
        sels = [
            {"championId": 98, "puuid": "p-me", "team": 1},
            {"championId": 254, "puuid": "p-ally", "team": 1},
            {"championId": 103, "puuid": "p-enemy", "team": 2},
            {"championId": 0, "puuid": "p-empty"},
        ]
        flow = self._flow(["p-me", "p-ally"], ["p-enemy"], sels)
        me = {"puuid": "p-me", "gameName": "Me", "tagLine": "RU1"}
        names = {"p-ally": {"gameName": "Ally", "tagLine": "777"},
                 "p-enemy": {"displayName": "Enemy#EUW"}}
        champs = {98: ("Shen", "shen"), 254: ("Vi", "vi"),
                  103: ("Ahri", "ahri")}
        players = scout.players_from_gameflow(
            flow, me, champs, resolve_summoner=lambda p: names.get(p))
        self.assertEqual(len(players), 3)
        by_name = {p["name"]: p for p in players}
        self.assertEqual(by_name["Me"]["team"], "ally")
        self.assertEqual(by_name["Me"]["riot_id"], "Me#RU1")
        self.assertEqual(by_name["Ally"]["team"], "ally")
        self.assertEqual(by_name["Ally"]["tag"], "777")
        self.assertEqual(by_name["Ally"]["champion"], "Vi")
        self.assertEqual(by_name["Ally"]["champion_key"], "vi")
        self.assertEqual(by_name["Enemy"]["team"], "enemy")
        self.assertEqual(by_name["Enemy"]["riot_id"], "Enemy#EUW")
        self.assertEqual(by_name["Enemy"]["champion"], "Ahri")

    def test_players_from_gameflow_without_teams_and_names(self):
        # teamOne/teamTwo пусты — стороны берём из поля team; имени нет —
        # карточка всё равно остаётся с чемпионом.
        sels = [{"championId": 98, "puuid": "p1", "team": 100},
                {"championId": 103, "puuid": "p2", "team": 200}]
        flow = self._flow([], [], sels)
        me = {"puuid": "p1", "gameName": "Me", "tagLine": "RU1"}
        players = scout.players_from_gameflow(
            flow, me, {98: ("Shen", "shen"), 103: ("Ahri", "ahri")},
            resolve_summoner=lambda p: None)
        self.assertEqual([p["team"] for p in players], ["ally", "enemy"])
        self.assertEqual(players[0]["name"], "Me")
        self.assertEqual(players[1]["name"], "")
        self.assertEqual(players[1]["champion"], "Ahri")
        # без gameData или без выборки — пусто
        self.assertEqual(
            scout.players_from_gameflow({"phase": "Lobby"}, me, {}), [])
        self.assertEqual(scout.players_from_gameflow(self._flow(), me, {}), [])

    def test_players_from_gameflow_side_by_last_draft(self):
        # свой puuid не получили — сторону берём по чемпионам последнего драфта
        sels = [{"championId": 98, "puuid": "p1"},
                {"championId": 103, "puuid": "p2"}]
        flow = self._flow([], [], sels)
        players = scout.players_from_gameflow(
            flow, {}, {98: ("Shen", "shen"), 103: ("Ahri", "ahri")},
            resolve_summoner=lambda p: None,
            ally_cids={98}, enemy_cids={103})
        self.assertEqual([p["team"] for p in players], ["ally", "enemy"])

    def test_players_from_draft_fallback(self):
        class S:
            def __init__(self, cid, role=""):
                self.cid = cid
                self.role = role

        class D:
            ally_slots = [S(98, "jungle"), S(0)]
            enemy_slots = [S(103)]

        players = scout.players_from_draft(
            D(), {98: type("C", (), {"name": "Shen"})(),
                  103: type("C", (), {"name": "Ahri"})()})
        self.assertEqual([p["team"] for p in players], ["ally", "enemy"])
        self.assertEqual(players[0]["champion"], "Shen")
        self.assertEqual(players[0]["champion_key"], "shen")
        self.assertEqual(players[0]["position"], "jungle")
        self.assertEqual(players[1]["champion"], "Ahri")


class AnalyzeTests(unittest.TestCase):
    def test_smurf_score(self):
        self.assertEqual(scout.smurf_score(34, 20, 16, 45, 10), 2)
        self.assertEqual(scout.smurf_score(55, 20, 15, 100, 90), 1)  # не «?»
        self.assertEqual(scout.smurf_score(34, 20, 8, 20, 20), 1)
        self.assertEqual(scout.smurf_score(120, 20, 18, 150, 100), 0)
        self.assertEqual(scout.smurf_score(None, 20, 18, 10, 2), 0)

    def test_card_flags_and_score(self):
        prof = scout.normalize_profile("ru", "Smurf", "RU1",
                                       _acc(level=34, wins=40, losses=8),
                                       _play(20, 16, champs={"777": 12},
                                             with_=[]))
        card = scout.analyze_card(
            _player("enemy", "Smurf", "RU1", "Yone"),
            prof, name_to_id=NAMES_TO_ID,
            ally_meta={"is_autofilled": True, "position": "MIDDLE"})
        self.assertIn("смурф?", card["flags"])
        self.assertIn("автофилл", card["flags"])
        self.assertEqual(card["champ_games"], 12)
        self.assertEqual(card["position"], "мид")
        self.assertTrue(card["smurf"])
        self.assertGreater(card["score"], 55)

    def test_card_cold_no_champ_no_data(self):
        prof = scout.normalize_profile("ru", "Cold", "RU1", _acc(),
                                       _play(20, 5, champs={"98": 20}))
        card = scout.analyze_card(_player("ally", "Cold", "RU1", "Yone"),
                                  prof, name_to_id=NAMES_TO_ID)
        self.assertIn("нет игр на чемпионе", card["flags"])
        self.assertIn("холодный", card["flags"])
        self.assertTrue(card["cold"])
        self.assertLess(card["score"], 40)
        nodata = scout.analyze_card(_player("ally", "Who", "RU1", "Yone"),
                                    None)
        self.assertEqual(nodata["flags"], ["нет данных"])
        self.assertIsNone(nodata["score"])
        self.assertEqual(nodata["rank_text"], "нет данных")


class BuildScoutTests(unittest.TestCase):
    def _lobby(self):
        players = [
            _player("ally", "Me", "RU1", "Shen"),
            _player("ally", "S1r0", "1234", "Jinx"),
            _player("ally", "Weak", "RU1", "Yone"),
            _player("ally", "SmurfMate", "RU1", "Vi"),
            _player("ally", "Random", "RU1", "Lulu"),
            _player("enemy", "Villain", "RU1", "Aatrox"),
            _player("enemy", "EnemySmurf", "RU1", "Yone"),
            _player("enemy", "E2", "RU1", "Ahri"),
            _player("enemy", "E3", "RU1", "Jinx"),
            _player("enemy", "E4", "RU1", "Lulu"),
        ]
        profiles = {
            ("me", "ru1"): scout.normalize_profile(
                "ru", "Me", "RU1", _acc(), _play(
                    20, 14, with_=[{"game_name": "S1r0", "tag_line": "1234",
                                    "games": 4, "wins": 3}])),
            ("s1r0", "1234"): scout.normalize_profile(
                "ru", "S1r0", "1234", _acc(tier="EMERALD", rank="III",
                                           lp=40, wins=90, losses=80),
                _play(20, 13, roles={"BOTTOM": 20}, champs={"222": 18})),
            ("weak", "ru1"): scout.normalize_profile(
                "ru", "Weak", "RU1", _acc(tier="GOLD", rank="IV", lp=10),
                _play(20, 5, champs={"777": 0})),
            ("smurfmate", "ru1"): scout.normalize_profile(
                "ru", "SmurfMate", "RU1", _acc(level=31, tier="EMERALD",
                                              rank="IV", lp=50, wins=25,
                                              losses=4),
                _play(20, 17, champs={"254": 15})),
            ("villain", "ru1"): scout.normalize_profile(
                "ru", "Villain", "RU1", _acc(tier="PLATINUM", rank="I",
                                            lp=60),
                _play(20, 11, champs={"266": 10})),
            ("enemysmurf", "ru1"): scout.normalize_profile(
                "ru", "EnemySmurf", "RU1", _acc(level=38, tier="EMERALD",
                                                rank="II", lp=20, wins=48,
                                                losses=9),
                _play(20, 16, champs={"777": 14})),
        }
        return players, profiles

    def test_plan_flags_duo_smurf_and_blocklist(self):
        players, profiles = self._lobby()
        res = scout.build_scout(
            players, profiles, name_to_id=NAMES_TO_ID,
            allies_meta={"Weak#RU1": {"is_autofilled": True}},
            blacklist=["EnemySmurf#RU1"], block_label="ХУЕСОС")
        by_name = {c["name"]: c for c in res["cards"]}
        # смурфы распознаны с обеих сторон
        self.assertIn("смурф?", by_name["EnemySmurf"]["flags"])
        self.assertIn("смурф?", by_name["SmurfMate"]["flags"])
        # дуо Me + S1r0 помечено у обоих
        self.assertEqual(by_name["Me"]["duo_with"], ["S1r0"])
        self.assertEqual(by_name["S1r0"]["duo_with"], ["Me"])
        self.assertIn("дуо: S1r0", by_name["Me"]["flags"])
        # 1.3.6: структурные пары дуо для стрелок на доске + cid/ключ чемпиона
        pairs = res["plan"]["duo_pairs"]
        self.assertEqual(len(pairs), 1)
        self.assertEqual({pairs[0]["a"], pairs[0]["b"]},
                         {"Me#RU1", "S1r0#1234"})
        self.assertEqual((pairs[0]["games"], pairs[0]["wins"]), (4, 3))
        self.assertEqual(by_name["Me"]["cid"], 98)
        self.assertEqual(by_name["Me"]["champion_key"], "shen")
        # автофилл и «нет игр на чемпионе» у слабого союзника
        self.assertIn("автофилл", by_name["Weak"]["flags"])
        self.assertIn("нет игр на чемпионе", by_name["Weak"]["flags"])
        # блэклист: метка и первая строка в своей команде
        self.assertTrue(by_name["EnemySmurf"]["blocked"])
        self.assertEqual(by_name["EnemySmurf"]["block_label"], "ХУЕСОС")
        enemies = [c for c in res["cards"] if c["team"] == "enemy"]
        self.assertEqual(enemies[0]["name"], "EnemySmurf")
        lines = res["plan"]["lines"]
        self.assertTrue(any("ХУЕСОС" in ln for ln in lines))
        self.assertTrue(any("Опираться" in ln for ln in lines))
        self.assertTrue(any("Дуо в лобби" in ln for ln in lines))
        self.assertTrue(any("Угроза" in ln for ln in lines))
        self.assertIn("EnemySmurf#RU1", res["plan"]["threats"])
        # союзники идут раньше врагов
        teams = [c["team"] for c in res["cards"]]
        self.assertEqual(teams, sorted(teams, key=lambda t: t != "ally"))

    def test_duo_only_same_team(self):
        """Дуо — только внутри одной команды; встреча с соперником не дуо."""
        players = [
            _player("ally", "Me", "RU1", "Shen"),
            _player("enemy", "OldFriend", "RU1", "Jinx"),
        ]
        profiles = {
            ("me", "ru1"): scout.normalize_profile(
                "ru", "Me", "RU1", _acc(), _play(
                    20, 12, with_=[{"game_name": "OldFriend",
                                    "tag_line": "RU1",
                                    "games": 9, "wins": 7}])),
            ("oldfriend", "ru1"): scout.normalize_profile(
                "ru", "OldFriend", "RU1", _acc(), _play(20, 10)),
        }
        res = scout.build_scout(players, profiles)
        by = {c["name"]: c for c in res["cards"]}
        self.assertEqual(by["Me"]["duo_with"], [])
        self.assertEqual(by["OldFriend"]["duo_with"], [])
        self.assertEqual(res["plan"]["duo_pairs"], [])

    def test_no_data_plan(self):
        res = scout.build_scout([_player("ally", "A", "RU1", "Shen")], {})
        self.assertEqual(res["cards"][0]["flags"], ["нет данных"])
        self.assertTrue(res["plan"]["lines"])
        self.assertIn("Данных мало", res["plan"]["lines"][0])


class CacheAndBlocklistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_cache_ttl_and_roundtrip(self):
        c = scout.ScoutCache(self.dir / "c.db", ttl_hours=12)
        p = scout.normalize_profile("ru", "A", "RU1", _acc(), _play())
        c.put("ru1", "A", "RU1", p)
        self.assertIsNotNone(c.get("RU", "a", "ru1"))
        self.assertIsNone(c.get("RU", "a", "ru1", max_age_s=0))
        c.clear()
        self.assertIsNone(c.get("RU", "a", "ru1"))
        c.close()

    def test_blacklist_persistence(self):
        path = self.dir / "blocklist.json"
        bl = scout.Blacklist(path)
        self.assertEqual(bl.label, "ХУЕСОС")
        self.assertEqual(bl.add("EnemySmurf#RU1"), "EnemySmurf#RU1")
        self.assertIsNone(bl.add("без тега"))
        self.assertTrue(bl.contains("enemysmurf", "ru1"))
        bl2 = scout.Blacklist(path)
        self.assertEqual(bl2.ids(), ["EnemySmurf#RU1"])
        self.assertTrue(bl2.remove("EnemySmurf#RU1"))
        self.assertEqual(scout.Blacklist(path).ids(), [])

    def test_extract_ids_from_lcu_payload(self):
        # формат реального ответа /lol-chat/v1/blocked-players: gameName + gameTag
        payload = [{"gameName": "A", "gameTag": "RU1", "puuid": "x"},
                   {"name": "B", "tag": "EUW"}, "C#RU2", {"x": 1}]
        ids = scout._extract_riot_ids(payload)
        self.assertEqual(sorted(ids), ["A#RU1", "B#EUW", "C#RU2"])

    def test_service_uses_cache_and_blacklist(self):
        players = [_player("ally", "Me", "RU1", "Shen"),
                   _player("enemy", "Bad", "RU1", "Yone")]
        calls = []

        def fake_fetch(region, name, tag, timeout=6.0):
            calls.append((name, tag))
            prof = scout.normalize_profile(
                region, name, tag, _acc(level=34, wins=45, losses=10),
                _play(20, 16, champs={"98": 5, "777": 5}))
            prof["name"], prof["tag"] = name, tag
            return prof

        cache = scout.ScoutCache(self.dir / "s.db", ttl_hours=12)
        bl = scout.Blacklist(self.dir / "b.json")
        bl.add("Bad#RU1")
        svc = scout.ScoutService(cache=cache, blacklist=bl)
        with mock.patch.object(scout, "fetch_profile", side_effect=fake_fetch):
            r1 = svc.scout_live(players, region="ru",
                                name_to_id=NAMES_TO_ID)
            r2 = svc.scout_live(players, region="ru",
                                name_to_id=NAMES_TO_ID)
        self.assertEqual(len(calls), 2)          # второй раз — из кэша
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["loaded"], 2)
        self.assertEqual(r2["loaded"], 2)
        bad = [c for c in r2["cards"] if c["name"] == "Bad"][0]
        self.assertTrue(bad["blocked"])
        self.assertIn("смурф?", bad["flags"])
        self.assertIn("ХУЕСОС", scout.report_text(r2))
        cache.close()

    def test_service_without_game(self):
        svc = scout.ScoutService(cache=scout.ScoutCache(self.dir / "x.db"),
                                 blacklist=scout.Blacklist(self.dir / "y.json"))
        res = svc.scout_live([], region="ru")
        self.assertFalse(res["ok"])
        self.assertIn("не идёт", res["error"])
        svc.cache.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
