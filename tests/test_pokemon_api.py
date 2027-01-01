"""tools/pokemon_api.py とマスタデータ data/pokemon_master.json のテスト。

python3 -m unittest discover -s tests
"""

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import pokemon_api as api

MASTER = api.Master()
RAW = json.loads(api.MASTER_PATH.read_text("utf-8"))


def rewards(pokemon, style, field):
    styles = MASTER.sleep_styles(pokemon, field)["sleep_styles"]
    r = next(s for s in styles if s["name"] == style)["rewards"][0]
    return r["research_exp"], r["dream_shards"], r["candy"]


class MasterDataTest(unittest.TestCase):
    """マスタを手で直したときの書きまちがいを見つける"""

    def test_unique(self):
        for rows in (RAW["pokemon"], RAW["fields"]):
            for key in ("id", "name"):
                values = [r[key] for r in rows]
                self.assertEqual(len(values), len(set(values)))

    def test_field_names(self):
        self.assertEqual([(f["id"], f["name"]) for f in MASTER.fields], [
            (1, "ワカクサ本島"), (2, "シアンの砂浜"), (3, "トープ洞窟"), (4, "ウノハナ雪原"),
            (5, "ラピスラズリ湖畔"), (6, "ゴールド旧発電所"), (7, "アンバー渓谷"),
            (10001, "ワカクサ本島 EX"), (10002, "シアンの砂浜 EX")])

    def test_pokemon(self):
        for p in RAW["pokemon"]:
            with self.subTest(p["name"]):
                self.assertIn(p["specialty"], ("きのみ", "食材", "スキル", "オール"))
                self.assertGreater(p["base_help_sec"], 0)
                for k in ("ingredient_prob", "skill_prob"):
                    self.assertTrue(0 < p[k] < 1)
                self.assertTrue(p["main_skill"])
                self.assertEqual([s["level"] for s in p["ingredients"]], list(api.SLOT_LEVELS))
                api.app_params(MASTER.get(p["id"]))

    def test_sleep_styles(self):
        fields = {f["id"]: f for f in RAW["fields"]}
        for p in RAW["pokemon"]:
            self.assertTrue(p["sleep_styles"], p["name"])
            for s in p["sleep_styles"]:
                with self.subTest(p["name"], style=s["name"]):
                    ids = [f for g in s["rewards"] for f in g["fields"]]
                    self.assertEqual(len(ids), len(set(ids)))
                    plain = [g for g in s["rewards"] if not any(fields[f]["ex"] for f in g["fields"])]
                    self.assertLessEqual(len(plain), 1)  # 通常フィールドの報酬はどこでも同じ
                    for g in s["rewards"]:
                        for k in api.REWARD_KEYS:
                            if g[k] is None:
                                self.assertTrue(g.get("estimated"))
                            elif plain:
                                self.assertGreaterEqual(g[k], plain[0][k])  # EX で減ることはない


class ApiTest(unittest.TestCase):
    def test_same_as_app_default(self):
        """アプリの初期値（ベアビヲ9）はサンダースの AAA と同じ"""
        d = api.app_params(MASTER.get("サンダース"))
        self.assertEqual([d[k] for k in ("base_help_sec", "ingredient_prob", "skill_prob", "skill_ceiling",
                                         "max_carry", "berries_per_help")], [2200, 0.151, 0.039, 65, 22, 1])
        self.assertEqual([i["amount"] for i in d["ingredients"]], [1, 2, 4])

    def test_skill_ceiling(self):
        self.assertEqual(MASTER.get("ピカチュウ")["skill_ceiling"], 78)

    def test_rewards_by_field(self):
        self.assertEqual(rewards("ピカチュウ", "まるまり寝", "ワカクサ本島"), (11, 27, 5))
        self.assertEqual(rewards("ピカチュウ", "まるまり寝", "ワカクサ本島EX"), (354, 869, 5))

    def test_all_fields(self):
        s = MASTER.sleep_styles("25")["sleep_styles"][0]
        self.assertEqual([r["field_id"] for r in s["rewards"]], [1, 2, 6, 10001])
        self.assertEqual([r["ex"] for r in s["rewards"]], [False, False, False, True])

    def test_event_only_style(self):
        r = MASTER.sleep_styles("ダークライ")["sleep_styles"][0]["rewards"]
        self.assertEqual([x["field"] for x in r], [None])

    def test_find(self):
        self.assertEqual(MASTER.get("ぴかちゅう")["id"], "25")
        self.assertEqual(MASTER.get("バケッチャ（こだましゅ）")["id"], "710-2")
        with self.assertRaisesRegex(api.NotFound, "ピカチュウ"):
            MASTER.get("ピカ")
        with self.assertRaises(api.NotFound):
            MASTER.sleep_styles("25", "ない島")
        with self.assertRaises(api.BadRequest):
            api.app_params(MASTER.get("25"), "CCC")

    def test_unknown_amount(self):
        self.assertNotIn("ingredients", api.app_params(MASTER.get("ミュウ")))

    def test_http(self):
        server = api.make_server(MASTER, "127.0.0.1", 0)
        server.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        with opener.open(f"{base}/pokemon/{quote('ピカチュウ')}/sleep-styles?field=10001") as res:
            self.assertEqual(res.headers["Access-Control-Allow-Origin"], "*")
            self.assertEqual(json.load(res)["sleep_styles"][0]["rewards"][0]["research_exp"], 354)
        with opener.open(f"{base}/pokemon/135/app-params?pattern=ABC") as res:
            self.assertEqual(len(json.load(res)["ingredients"]), 3)
        with opener.open(f"{base}/fields") as res:
            self.assertEqual(len(json.load(res)), len(RAW["fields"]))
        with self.assertRaises(urllib.error.HTTPError) as cm:
            opener.open(f"{base}/pokemon/none")
        self.assertEqual(cm.exception.code, 404)
        cm.exception.close()


if __name__ == "__main__":
    unittest.main()
