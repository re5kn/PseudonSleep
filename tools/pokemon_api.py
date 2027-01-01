#!/usr/bin/env python3
"""ポケモンのおてつだいパラメータと、寝顔ごとの報酬を返す API。

data/pokemon_master.json（手元のマスタデータ）だけを読み、外部のサイトには接続しない。
Python 3.9 以降の標準ライブラリだけで動く。

  python3 tools/pokemon_api.py get ピカチュウ                            # 1匹分を表示
  python3 tools/pokemon_api.py sleep ピカチュウ --field "ワカクサ本島 EX"  # 寝顔の報酬
  python3 tools/pokemon_api.py list                                      # 一覧
  python3 tools/pokemon_api.py serve --port 8000                         # HTTP API として起動
"""

import argparse
import json
import math
import re
import sys
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

MASTER_PATH = Path(__file__).resolve().parent.parent / "data" / "pokemon_master.json"
SLOT_LEVELS = (1, 30, 60)
DEFAULT_PATTERN = "AAA"
REWARD_KEYS = ("research_exp", "dream_shards", "candy")
# スキル天井: スキル得意・オールは 142000秒 ÷ 基準おてつだい時間（切り上げ）、ほかは 78回
CEILING_SEC = 142000
CEILING_DEFAULT = 78
# 進化前から育てると、進化1回につき最大所持数が 5 増える
CARRY_PER_EVOLUTION = 5


class ApiError(Exception):
    status = 500


class BadRequest(ApiError):
    status = 400


class NotFound(ApiError):
    status = 404


def _normalize(name):
    """全角・半角の括弧や空白、ひらがな・カタカナの違いを無視して比べる"""
    s = re.sub(r"\s+", "", unicodedata.normalize("NFKC", name)).lower()
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in s)


def _find(rows, key, what):
    """番号か名前で1件探す。なければ、名前の一部が合うものを候補として添えて NotFound にする"""
    key = key.strip()
    if not key:
        raise BadRequest(f"{what}の名前か番号を指定してください")
    for r in rows:
        if str(r["id"]) == key:
            return r
    want = _normalize(key)
    for r in rows:
        if _normalize(r["name"]) == want:
            return r
    near = [f"{r['name']}({r['id']})" for r in rows if want in _normalize(r["name"])]
    hint = "。候補: " + "、".join(near[:10]) if near else ""
    raise NotFound(f"{what}「{key}」は見つかりません{hint}")


class Master:
    def __init__(self, path=MASTER_PATH):
        data = json.loads(Path(path).read_text("utf-8"))
        self.source = data["source"]
        self.fields = data["fields"]
        self._pokemon = data["pokemon"]

    def list(self):
        """全ポケモンの番号・名前・とくいなもの"""
        return [{k: p[k] for k in ("id", "name", "specialty")} for p in self._pokemon]

    def get(self, key):
        """番号（"25"、"710-2"）か名前（"ピカチュウ"）で、1匹分のパラメータと寝顔の報酬を返す"""
        p = _find(self._pokemon, key, "ポケモン")
        ceiling = CEILING_DEFAULT
        if p["specialty"] in ("スキル", "オール"):
            ceiling = math.ceil(CEILING_SEC / p["base_help_sec"])
        return {
            **p,
            "skill_ceiling": ceiling,
            "max_carry_evolved": p["max_carry"] + CARRY_PER_EVOLUTION * (p["evolution_stage"] - 1),
            "sleep_styles": self._sleep_styles(p),
            "source": self.source,
        }

    def sleep_styles(self, key, field=None):
        """寝顔ごとの報酬。field（番号か名前）を指定すると、そのフィールドに出る寝顔だけを返す"""
        p = _find(self._pokemon, key, "ポケモン")
        styles = self._sleep_styles(p)
        if field is not None:
            field_id = _find(self.fields, field, "フィールド")["id"]
            styles = [{**s, "rewards": [r for r in s["rewards"] if r["field_id"] == field_id]} for s in styles]
            styles = [s for s in styles if s["rewards"]]
        return {"id": p["id"], "name": p["name"], "sleep_styles": styles, "source": self.source}

    def _sleep_styles(self, pokemon):
        """マスタでは同じ報酬のフィールドがまとめてあるので、1フィールド1件に開く"""
        out = []
        for s in pokemon["sleep_styles"]:
            rewards = []
            for group in s["rewards"]:
                values = {**{k: group[k] for k in REWARD_KEYS}, "estimated": group.get("estimated", False)}
                by_id = {f["id"]: f for f in self.fields}
                # fields が空なのは、特定のイベント期間だけに出る寝顔
                for f in [by_id[i] for i in group["fields"]] or [{"id": None, "name": None, "ex": False}]:
                    rewards.append({"field_id": f["id"], "field": f["name"], "ex": f["ex"], **values})
            rewards.sort(key=lambda r: r["field_id"] or 0)
            out.append({"id": s["id"], "name": s["name"], "rarity": s["rarity"], "rewards": rewards})
        return out


def app_params(pokemon, pattern=DEFAULT_PATTERN):
    """Master.get() の値を、パチモンスリープの Params.apply_dict() にそのまま渡せる形にする。

    pattern は Lv.1・30・60 の食材の組（AAA、ABC など）。最大所持数は、いちばん下の進化段階から育てた値。
    """
    pattern = pattern.upper()
    if not re.fullmatch(r"A[AB][ABC]", pattern):
        raise BadRequest("pattern は AAA・ABC のように、Lv.1・30・60 の食材を A/B/C で指定してください")
    out = {
        "pseudon_name": pokemon["name"],
        **{k: pokemon[k] for k in ("base_help_sec", "ingredient_prob", "skill_prob", "skill_ceiling",
                                   "evolutions_left")},
        "max_carry": pokemon["max_carry_evolved"],
        "berries_per_help": pokemon["berry"]["amount"],
    }
    if any(c["amount"] is None for slot in pokemon["ingredients"] for c in slot["candidates"]):
        return out  # 食材の数が決まらないポケモンは ingredients を入れない
    ingredients = []
    for i, code in enumerate(pattern):
        found = [c for c in pokemon["ingredients"][i]["candidates"] if c["code"] == code]
        if not found:
            raise BadRequest(f"{pokemon['name']} の Lv.{SLOT_LEVELS[i]} に食材 {code} はありません")
        ingredients.append({"id": "ing_" + "abc"[i], "name": found[0]["name"], "amount": found[0]["amount"]})
    return {**out, "ingredients": ingredients}


# --- HTTP API -----------------------------------------------------------------


def handle(master, url):
    """GET の URL を処理して (ステータス, 返す値) を返す"""
    parts = urlsplit(url)
    path = [unquote(p) for p in parts.path.split("/") if p]
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    try:
        if path == ["fields"]:
            return 200, master.fields
        if path == ["pokemon"]:
            return 200, master.list()
        if len(path) == 2 and path[0] == "pokemon":
            return 200, master.get(path[1])
        if len(path) == 3 and path[0] == "pokemon" and path[2] == "sleep-styles":
            return 200, master.sleep_styles(path[1], query.get("field"))
        if len(path) == 3 and path[0] == "pokemon" and path[2] == "app-params":
            return 200, app_params(master.get(path[1]), query.get("pattern", DEFAULT_PATTERN))
        raise NotFound("使えるのは /fields、/pokemon、/pokemon/{名前か番号}、"
                       "/pokemon/{名前か番号}/sleep-styles、/pokemon/{名前か番号}/app-params です")
    except ApiError as e:
        return e.status, {"error": str(e)}


def make_server(master, host, port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, data = handle(master, self.path)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # Web 版のアプリ（別のオリジン）からも読めるようにする
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((host, port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description="ポケモンのおてつだいパラメータと寝顔の報酬を返す")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="ポケモンの一覧")
    sub.add_parser("fields", help="フィールドの一覧")
    p = sub.add_parser("get", help="1匹分のパラメータと寝顔の報酬")
    p.add_argument("pokemon", help="名前か図鑑の番号")
    p.add_argument("--app", action="store_true", help="パチモンスリープの設定の形で出す")
    p.add_argument("--pattern", default=DEFAULT_PATTERN, help="--app のときの食材の組（初期値 AAA）")
    p = sub.add_parser("sleep", help="寝顔ごとの報酬")
    p.add_argument("pokemon", help="名前か図鑑の番号")
    p.add_argument("--field", help="フィールドの名前か番号（省略するとすべて）")
    p = sub.add_parser("serve", help="HTTP API として起動")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    master = Master()
    if args.command == "serve":
        server = make_server(master, args.host, args.port)
        print(f"http://{args.host}:{server.server_port}/pokemon で待ち受けています（Ctrl+C で終了）", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    try:
        if args.command == "list":
            data = master.list()
        elif args.command == "fields":
            data = master.fields
        elif args.command == "sleep":
            data = master.sleep_styles(args.pokemon, args.field)
        else:
            data = master.get(args.pokemon)
            if args.app:
                data = app_params(data, args.pattern)
    except ApiError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
