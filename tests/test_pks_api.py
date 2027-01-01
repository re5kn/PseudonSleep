"""tools/pks_api.py のテスト。サイトには接続せず、ページの形をまねた小さな HTML で確かめる。

python3 -m unittest discover -s tests
"""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import pks_api

GAME = {
    "Achievement": {},
    "PokemonName": {"1": "テストA", "2": "テストB"},
    "PokemonPattern": {"1": "いつもの", "102": "こだましゅ"},
    "PokemonType": {"4": "でんき"},
    "SleepType": {"1": "すやすや"},
    "Specialty": {"1": "きのみ", "2": "食材", "3": "スキル", "9": "オール"},
    "Berry": {"4": "ウブのみ"},
    "Food": {"Name": {"5": "りんご", "11": "しょうが", "3": "たまご"}},
    "MainSkill": {"Name": {"1": "チャージS (#)", "5": "チャージS (#1 ~ #2)"}},
}


def food(id_, qty, code):
    return {"id": id_, "qty": qty, "codeName": code, "probabilityAtLevel": 1}


def entry(id_, dex, form="1", specialty="berry", skill=1, known=True):
    a, b, c = food(5, 1, "A"), food(11, 2, "B"), food(3, 3, "C")
    return {
        "id": id_, "pokedexId": dex, "currentPattern": {"i18nId": form}, "type": 4, "sleepType": 1,
        "stats": {"maxCarry": 17}, "berry": 4, "evolution": {"stage": 2, "stageToFinal": 1},
        "patterns": [{}, {}] if form != "1" else [{}],
        "serverSideData": {
            "baseBerryCount": 2, "helpFrequencyBaseSec": 2200, "mainSkillId": skill, "specialty": specialty,
            "ingredients": {"1": [a], "30": [a, b], "60": [a, b, c]} if known else {"1": [], "30": [], "60": []},
        },
        "ingredientInfoMap": {lv: {"5": {"codeName": "A"}} for lv in ("1", "30", "60")},
    }


ENTRIES = [entry("1", 1), entry("2", 2, specialty="skill", skill=5), entry("2-2", 2, form="102", known=False)]


def page(*objects):
    text = "".join(f"{i}:{json.dumps(o, ensure_ascii=False, separators=(',', ':'))}\n" for i, o in enumerate(objects))
    # 実際のページと同じく、途中で切れた文字列に分けて埋め込む
    half = len(text) // 2
    return "".join(f"<script>self.__next_f.push({json.dumps([1, t])})</script>" for t in (text[:half], text[half:]))


def fake_fetch(path):
    if path == "/ja/pokedex":
        return page({"Game": GAME}, {"pokedexData": ENTRIES})
    id_ = path.rsplit("/", 1)[1]
    return page({"Game": GAME}, {
        "pokemon": next(e for e in ENTRIES if e["id"] == id_),
        "pokemonProducingParams": {"pokemonId": id_, "dataCount": 255, "ingredientSplit": 0.207,
                                   "skillPercent": 2.1, "settled": True},
    })


class PksApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = []

        def fetch(path):
            self.paths.append(path)
            return fake_fetch(path)

        self.client = pks_api.Client(cache_dir=tmp.name, fetch=fetch)

    def test_values(self):
        p = self.client.get("1")
        self.assertEqual((p["name"], p["base_help_sec"], p["ingredient_prob"], p["skill_prob"], p["max_carry"]),
                         ("テストA", 2200, 0.207, 0.021, 17))
        self.assertEqual(p["berry"], {"id": 4, "name": "ウブのみ", "amount": 2})
        self.assertEqual([len(s["candidates"]) for s in p["ingredients"]], [1, 2, 3])
        self.assertEqual(p["main_skill"]["name"], "チャージS")

    def test_skill_ceiling(self):
        self.assertEqual(self.client.get("1")["skill_ceiling"], 78)
        self.assertEqual(self.client.get("2")["skill_ceiling"], 65)  # 142000 / 2200 を切り上げ

    def test_resolve(self):
        self.assertEqual(self.client.resolve("てすとB"), "2")
        self.assertEqual(self.client.resolve("テストB（こだましゅ）"), "2-2")
        with self.assertRaisesRegex(pks_api.NotFound, "テストA"):
            self.client.resolve("テスト")
        for bad in ("999", "../api"):
            with self.assertRaises(pks_api.NotFound):
                self.client.get(bad)
        self.assertEqual(self.paths, ["/ja/pokedex"])

    def test_cache(self):
        self.client.get("1")
        self.client.get("1")
        self.assertEqual(self.paths, ["/ja/pokedex", "/ja/pokedex/1"])

    def test_app_params(self):
        d = pks_api.app_params(self.client.get("1"), "abc")
        self.assertEqual([i["amount"] for i in d["ingredients"]], [1, 2, 3])
        self.assertEqual((d["berries_per_help"], d["max_carry"]), (2, 22))  # 1回進化したので 17+5
        with self.assertRaises(pks_api.BadRequest):
            pks_api.app_params(self.client.get("1"), "CCC")

    def test_unknown_amount(self):
        p = self.client.get("2-2")
        self.assertIsNone(p["ingredients"][0]["candidates"][0]["amount"])
        self.assertNotIn("ingredients", pks_api.app_params(p))

    def test_unnamed_skill(self):
        self.assertIsNone(pks_api.skill_name(None))

    def test_changed_page(self):
        with self.assertRaises(pks_api.UpstreamError):
            pks_api.parse_pokemon("<html></html>", "1")

    def test_http(self):
        server = pks_api.make_server(self.client, "127.0.0.1", 0)
        server.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}/pokemon"
        with opener.open(f"{base}/{quote('テストA')}/app-params?pattern=AAB") as res:
            self.assertEqual(res.headers["Access-Control-Allow-Origin"], "*")
            self.assertEqual(json.load(res)["ingredients"][2]["name"], "しょうが")
        with opener.open(base) as res:
            self.assertEqual(len(json.load(res)), 3)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            opener.open(f"{base}/none")
        self.assertEqual(cm.exception.code, 404)
        cm.exception.close()


if __name__ == "__main__":
    unittest.main()
