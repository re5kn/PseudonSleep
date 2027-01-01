#!/usr/bin/env python3
"""ポケモンのおてつだいパラメータを取得する API。

RaenonX ポケスリ攻略ツール (https://pks.raenonx.cc/ja) の図鑑ページに埋め込まれたデータを読み、
JSON にして返す。Python 3.9 以降の標準ライブラリだけで動く。

  python3 tools/pks_api.py get ピカチュウ          # 1匹分を表示
  python3 tools/pks_api.py list                    # 一覧を表示
  python3 tools/pks_api.py serve --port 8000       # HTTP API として起動

サイトの負荷を抑えるため、取得したページの内容は24時間キャッシュする。
サイトに公式の API はなく、ページの作りが変わると読めなくなる（そのときは UpstreamError になる）。
"""

import argparse
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

SITE = "https://pks.raenonx.cc"
USER_AGENT = "pks-api/1.0"
CACHE_SEC = 24 * 60 * 60
CACHE_VERSION = 1
SLOT_LEVELS = ("1", "30", "60")
DEFAULT_PATTERN = "AAA"
SPECIALTY_KEYS = {"berry": "1", "ingredient": "2", "skill": "3", "all": "9"}
# スキル天井: スキル得意・オールは 142000秒 ÷ 基準おてつだい時間（切り上げ）、ほかは 78回（サイトの計算式と同じ）
CEILING_SEC = 142000
CEILING_DEFAULT = 78
# 進化前から育てると、進化1回につき最大所持数が 5 増える（サイトの計算式と同じ）
CARRY_PER_EVOLUTION = 5


class ApiError(Exception):
    status = 500


class BadRequest(ApiError):
    status = 400


class NotFound(ApiError):
    status = 404


class UpstreamError(ApiError):
    """サイトに接続できない、またはページから値を読み取れない"""

    status = 502


# --- ページの読み取り ---------------------------------------------------------


def flight_text(html):
    """Next.js がページに埋め込んだデータ（self.__next_f.push の文字列）をつなげる"""
    decoder = json.JSONDecoder()
    parts = []
    for m in re.finditer(r"self\.__next_f\.push\(", html):
        try:
            chunk, _ = decoder.raw_decode(html, m.end())
        except ValueError:
            continue
        if len(chunk) > 1 and isinstance(chunk[1], str):
            parts.append(chunk[1])
    return "".join(parts)


def json_after(text, prefix, value_start):
    """prefix + value_start が最初に出る位置から、value_start で始まる JSON の値を1つ読む"""
    i = text.find(prefix + value_start)
    if i < 0:
        raise UpstreamError(f"ページの中に {prefix} が見つかりません（サイトの作りが変わった可能性があります）")
    try:
        return json.JSONDecoder().raw_decode(text, i + len(prefix))[0]
    except ValueError as e:
        raise UpstreamError(f"{prefix} を読み取れません: {e}") from e


def skill_name(raw):
    """サイトの表示用の「#」（効果量が入る所）を名前から外す。サイトに名前がない新しいスキルは None"""
    return raw and raw.replace("(#1 ~ #2)", "(ランダム)").replace("(#)", "").strip()


def full_name(entry, names):
    """ポケモン名。同じ名前で姿が分かれるものは「バケッチャ (こだましゅ)」のように姿を添える"""
    name = names["PokemonName"][str(entry["pokedexId"])]
    if len(entry["patterns"]) <= 1:
        return name
    return f"{name} ({names['PokemonPattern'][entry['currentPattern']['i18nId']]})"


def parse_list(html):
    text = flight_text(html)
    names = json_after(text, '"Game":', '{"Achievement"')
    data = json_after(text, '"pokedexData":', "[")
    try:
        return [
            {
                "id": e["id"],
                "name": full_name(e, names),
                "specialty": names["Specialty"][SPECIALTY_KEYS[e["serverSideData"]["specialty"]]],
            }
            for e in data
        ]
    except (KeyError, TypeError) as e:
        raise UpstreamError(f"図鑑の一覧を読み取れません: {e!r}") from e


def parse_pokemon(html, pokemon_id):
    text = flight_text(html)
    key = json.dumps(pokemon_id)
    names = json_after(text, '"Game":', '{"Achievement"')
    entry = json_after(text, '"pokemon":', '{"id":' + key + ",")
    producing = json_after(text, '"pokemonProducingParams":', '{"pokemonId":' + key + ",")
    try:
        server = entry["serverSideData"]
        help_sec = server["helpFrequencyBaseSec"]
        specialty = server["specialty"]
        skill_id = server["mainSkillId"]
        carry = entry["stats"]["maxCarry"]
        ceiling = math.ceil(CEILING_SEC / help_sec) if specialty in ("skill", "all") else CEILING_DEFAULT
        return {
            "id": entry["id"],
            "name": full_name(entry, names),
            "type": names["PokemonType"][str(entry["type"])],
            "sleep_type": names["SleepType"][str(entry["sleepType"])],
            "specialty": names["Specialty"][SPECIALTY_KEYS[specialty]],
            "base_help_sec": help_sec,
            # 0.021 のような値が 2.1/100 の誤差で崩れないように丸める
            "ingredient_prob": round(producing["ingredientSplit"], 6),
            "skill_prob": round(producing["skillPercent"] / 100, 6),
            "skill_ceiling": ceiling,
            "max_carry": carry,
            "max_carry_evolved": carry + CARRY_PER_EVOLUTION * (entry["evolution"]["stage"] - 1),
            "berry": {
                "id": entry["berry"],
                "name": names["Berry"][str(entry["berry"])],
                "amount": server["baseBerryCount"],
            },
            "ingredients": [
                {"level": int(lv), "candidates": _candidates(entry, lv, names["Food"]["Name"])}
                for lv in SLOT_LEVELS
            ],
            "main_skill": {"id": skill_id, "name": skill_name(names["MainSkill"]["Name"].get(str(skill_id)))},
            "evolutions_left": entry["evolution"]["stageToFinal"],
            # 食材確率とスキル確率は利用者の記録からの推定値。settled が false のうちは変わりやすい
            "estimate": {"data_count": producing["dataCount"], "settled": producing["settled"]},
            "source": f"{SITE}/ja/pokedex/{pokemon_id}",
        }
    except (KeyError, TypeError, AttributeError, ZeroDivisionError) as e:
        raise UpstreamError(f"{pokemon_id} のデータを読み取れません: {e!r}") from e


def _candidates(entry, level, food):
    """その食材枠に入りうる食材。数がサイトに載っていないもの（ミュウなど）は amount が None"""
    slot = entry["serverSideData"]["ingredients"][level]
    if not slot:
        slot = [{"id": int(i), **v} for i, v in entry["ingredientInfoMap"][level].items()]
    return [
        {"code": c["codeName"], "id": c["id"], "name": food[str(c["id"])], "amount": c.get("qty")}
        for c in slot
    ]


def app_params(pokemon, pattern=DEFAULT_PATTERN):
    """パチモンスリープの Params.apply_dict() にそのまま渡せる形にする。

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


# --- 取得 ---------------------------------------------------------------------


def _normalize(name):
    """全角・半角の括弧や空白、ひらがな・カタカナの違いを無視して比べる"""
    s = re.sub(r"\s+", "", unicodedata.normalize("NFKC", name)).lower()
    return "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in s)


def _fetch(path):
    req = urllib.request.Request(SITE + path, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:  # URLError・HTTPError・タイムアウトも OSError
        raise UpstreamError(f"{SITE}{path} を取得できません: {e}") from e


class Client:
    def __init__(self, cache_dir=None, cache_sec=CACHE_SEC, fetch=_fetch):
        base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
        self.cache_dir = Path(cache_dir) if cache_dir else Path(base) / "pks_api"
        self.cache_sec = cache_sec
        self._fetch = fetch
        self._lock = threading.Lock()

    def list(self):
        """全ポケモンの id・名前・とくいなもの"""
        return self._cached("list", "/ja/pokedex", parse_list)

    def get(self, key):
        """図鑑の id（"25"、"710-2"）か名前（"ピカチュウ"）で1匹分のパラメータを返す"""
        pokemon_id = self.resolve(key)
        return self._cached(f"pokemon-{pokemon_id}", f"/ja/pokedex/{pokemon_id}",
                            lambda html: parse_pokemon(html, pokemon_id))

    def resolve(self, key):
        key = key.strip()
        if not key:
            raise BadRequest("ポケモンの名前か番号を指定してください")
        entries = self.list()
        for e in entries:
            if e["id"] == key:
                return key
        want = _normalize(key)
        for e in entries:
            if _normalize(e["name"]) == want:
                return e["id"]
        near = [f"{e['name']}({e['id']})" for e in entries if want in _normalize(e["name"])]
        hint = "。候補: " + "、".join(near[:10]) if near else ""
        raise NotFound(f"「{key}」は見つかりません{hint}")

    def _cached(self, name, path, parse):
        file = self.cache_dir / f"v{CACHE_VERSION}-{name}.json"
        with self._lock:  # 同時に来た要求で同じページを何度も取りにいかない
            try:
                if time.time() - file.stat().st_mtime < self.cache_sec:
                    return json.loads(file.read_text("utf-8"))
            except (OSError, ValueError):
                pass
            data = parse(self._fetch(path))
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=self.cache_dir, suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, file)
            except OSError as e:
                print(f"キャッシュを保存できません: {e}", file=sys.stderr)
            return data


# --- HTTP API -----------------------------------------------------------------


def handle(client, url):
    """GET の URL を処理して (ステータス, 返す値) を返す"""
    parts = urlsplit(url)
    path = [unquote(p) for p in parts.path.split("/") if p]
    query = parse_qs(parts.query)
    try:
        if path == ["pokemon"]:
            return 200, client.list()
        if len(path) == 2 and path[0] == "pokemon":
            return 200, client.get(path[1])
        if len(path) == 3 and path[0] == "pokemon" and path[2] == "app-params":
            return 200, app_params(client.get(path[1]), query.get("pattern", [DEFAULT_PATTERN])[0])
        raise NotFound("使えるのは /pokemon、/pokemon/{名前か番号}、/pokemon/{名前か番号}/app-params です")
    except ApiError as e:
        return e.status, {"error": str(e)}


def make_server(client, host, port):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, data = handle(client, self.path)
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
    parser = argparse.ArgumentParser(description="ポケモンのおてつだいパラメータを取得する")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="ポケモンの一覧")
    p = sub.add_parser("get", help="1匹分のパラメータ")
    p.add_argument("pokemon", help="名前か図鑑の番号")
    p.add_argument("--app", action="store_true", help="パチモンスリープの設定の形で出す")
    p.add_argument("--pattern", default=DEFAULT_PATTERN, help="--app のときの食材の組（初期値 AAA）")
    p = sub.add_parser("serve", help="HTTP API として起動")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    client = Client()
    if args.command == "serve":
        server = make_server(client, args.host, args.port)
        print(f"http://{args.host}:{server.server_port}/pokemon で待ち受けています（Ctrl+C で終了）", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    try:
        if args.command == "list":
            data = client.list()
        else:
            data = client.get(args.pokemon)
            if args.app:
                data = app_params(data, args.pattern)
    except ApiError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
