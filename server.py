#!/usr/bin/env python3
# 家族の献立管理アプリ用ローカルサーバー（Python標準ライブラリのみで動作）
# 起動: python3 server.py  →  http://localhost:3000
# 家族のスマホからは同じWi-Fi内で http://<このPCのIPアドレス>:3000
import json
import os
import re
import sys
import threading
from html.parser import HTMLParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "data.json")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
_lock = threading.Lock()

FETCH_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
MAX_FETCH_BYTES = 3 * 1024 * 1024
MAX_IMG_BYTES = 5 * 1024 * 1024
_img_cache = {}  # url -> (content_type, bytes)。レシピ写真のホットリンク対策で自前配信
_IMG_CACHE_MAX = 120


def load_data():
    with _lock:
        if not os.path.exists(DATA_FILE):
            return {}
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}


def save_data(data):
    with _lock:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, DATA_FILE)


def _decode_html(raw, content_type):
    for source in (content_type or "",):
        m = re.search(r"charset=([\w-]+)", source, re.I)
        if m:
            try:
                return raw.decode(m.group(1), errors="replace")
            except LookupError:
                pass
    head = raw[:4096].decode("ascii", errors="ignore")
    m = re.search(r'charset=["\']?([\w-]+)', head, re.I)
    if m:
        try:
            return raw.decode(m.group(1), errors="replace")
        except LookupError:
            pass
    return raw.decode("utf-8", errors="replace")


def _find_meta(html_text, prop):
    # <meta property="og:image" content="..."> — 属性の順序どちらにも対応
    patterns = [
        r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]*?content=["\']([^"\']+)["\']' % re.escape(prop),
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*?(?:property|name)=["\']%s["\']' % re.escape(prop),
    ]
    for p in patterns:
        m = re.search(p, html_text, re.I)
        if m:
            return _unescape(m.group(1))
    return None


def _unescape(s):
    import html as html_mod

    return html_mod.unescape(s).strip()


def _walk_jsonld(node, found):
    if isinstance(node, list):
        for item in node:
            _walk_jsonld(item, found)
    elif isinstance(node, dict):
        node_type = node.get("@type", "")
        types = node_type if isinstance(node_type, list) else [node_type]
        if "Recipe" in types:
            found.append(node)
        for key in ("@graph", "mainEntity", "mainEntityOfPage"):
            if key in node:
                _walk_jsonld(node[key], found)


def _jsonld_image(img):
    if isinstance(img, str):
        return img
    if isinstance(img, list) and img:
        return _jsonld_image(img[0])
    if isinstance(img, dict):
        return img.get("url") or img.get("contentUrl")
    return None


# ---------- 汎用サイト向け: 軽量DOMパーサで材料リストを推定抽出 ----------

class _El:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = attrs
        self.children = []


class _TreeBuilder(HTMLParser):
    _VOID = {"br", "img", "input", "meta", "link", "hr", "source", "area",
             "base", "col", "embed", "track", "wbr"}
    _SKIP_TEXT = {"script", "style", "noscript", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _El("root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        el = _El(tag, dict(attrs))
        self.stack[-1].children.append(el)
        if tag not in self._VOID:
            self.stack.append(el)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self.stack[-1].tag in self._SKIP_TEXT:
            return
        if data.strip():
            self.stack[-1].children.append(data)


def _parse_dom(html_text):
    tb = _TreeBuilder()
    try:
        tb.feed(html_text)
    except Exception:
        pass
    return tb.root


def _el_text(el):
    if isinstance(el, str):
        return el.strip()
    parts = (_el_text(c) for c in el.children)
    return " ".join(p for p in parts if p)


def _own_text(el):
    return " ".join(c.strip() for c in el.children if isinstance(c, str) and c.strip())


def _iter_els(el):
    yield el
    for c in el.children:
        if not isinstance(c, str):
            yield from _iter_els(c)


_ZEN = str.maketrans("０１２３４５６７８９", "0123456789")
_ING_NOISE = re.compile(
    r"作り方|手順|下ごしらえ|カロリー|栄養|保存方法|広告|レビュー|コメント|"
    r"お気に入り|クリップ|関連レシピ|人気|ランキング|検索|ログイン|会員|アプリ|買い物リスト|印刷"
)
_AMOUNT_HINT = re.compile(r"[0-9０-９]|適量|少々|お好み|ひとつまみ|各")
_ING_CLASS = re.compile(r"ingredient|material|zairyo|recipe[-_]?mat", re.I)
_HEADING_BREAK = re.compile(r"作り方|手順|つくり方|レシピ動画|コメント|関連")


def _clean_lines(lines):
    out, seen = [], set()
    for ln in lines:
        s = re.sub(r"[…‥]+", " ", ln)
        s = re.sub(r"\s+", " ", s).strip(" ・:：▶●○◎☆★")
        if not s or len(s) > 50:
            continue
        if _ING_NOISE.search(s):
            continue
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out[:40]


def _plausible(lines):
    if len(lines) < 2:
        return False
    hits = sum(1 for l in lines if _AMOUNT_HINT.search(l))
    return hits >= max(1, len(lines) // 3)


def _rows_from(container):
    els = list(_iter_els(container))
    lis = [n for n in els if n.tag == "li"]
    if lis:
        return [_el_text(n) for n in lis]
    trs = [n for n in els if n.tag == "tr"]
    if trs:
        return [_el_text(n) for n in trs]
    # dt(食材名)/dd(分量) ペア
    lines, name = [], None
    for n in els:
        if n.tag == "dt":
            name = _el_text(n)
        elif n.tag == "dd":
            lines.append(((name + " ") if name else "") + _el_text(n))
            name = None
    if lines:
        return lines
    # 直下の子要素を1行ずつ
    return [_el_text(c) for c in container.children if not isinstance(c, str)]


_STEP_HEAD = re.compile(r"作り方|手順|つくり方")


def _flatten_instructions(node, out):
    """JSON-LDのrecipeInstructions（文字列/HowToStep/HowToSectionの混在）を手順の文字列リストに"""
    if isinstance(node, str):
        s = re.sub(r"\s+", " ", _unescape(node)).strip()
        if s:
            out.append(s)
    elif isinstance(node, list):
        for item in node:
            _flatten_instructions(item, out)
    elif isinstance(node, dict):
        if "itemListElement" in node:  # HowToSection
            _flatten_instructions(node["itemListElement"], out)
        else:
            txt = node.get("text") or node.get("name")
            if txt:
                s = re.sub(r"\s+", " ", _unescape(str(txt))).strip()
                if s:
                    out.append(s)


_STEP_CLASS = re.compile(r"step|howto|instruction|procedure|process|making", re.I)
_STEP_NOISE = re.compile(
    r"レシピ一覧|カテゴリ|ランキング|お問い合わせ|プライバシー|利用規約|会員|ログイン|"
    r"検索|特集|連載|アプリ|シェア|ツイート|保存可能|関連レシピ|おかず$|レシピ$"
)


def _step_ok(s):
    """ナビゲーション等のゴミを弾き、調理手順らしい行だけ通す"""
    if not (10 <= len(s) <= 400):
        return False
    if _STEP_NOISE.search(s):
        return False
    return ("。" in s) or ("、" in s) or len(s) >= 25


def _collect_step_lines(container):
    els = list(_iter_els(container))

    def clean(nodes):
        out = []
        for n in nodes:
            s = re.sub(r"\s+", " ", _el_text(n)).strip(" ・")
            if _step_ok(s) and s not in out:
                out.append(s)
        return out

    # liが本文を持たない（写真だけ等）サイトはp段落から拾う
    lines = clean([n for n in els if n.tag == "li"])
    if not lines:
        lines = clean([n for n in els if n.tag == "p"])
    return lines


def _steps_from_dom(flat):
    """作り方の手順を抽出: class名(step/howto等) → 「作り方」見出しの後 の順で探す"""
    # 1) class/idに step/howto 等を含むコンテナ（複数ブロックに分かれるサイトもあるため集約）
    agg = []
    for n in flat:
        ident = (n.attrs.get("class", "") or "") + " " + (n.attrs.get("id", "") or "")
        if n.tag in ("ol", "ul", "div", "section") and _STEP_CLASS.search(ident):
            for s in _collect_step_lines(n):
                if s not in agg:
                    agg.append(s)
    if len(agg) >= 2:
        return agg[:30]

    # 2) 「作り方」見出しの後に続く li / p
    for i, n in enumerate(flat):
        t = _own_text(n)
        if not (t and _STEP_HEAD.search(t) and len(t) <= 20):
            continue
        steps = []
        for n2 in flat[i + 1:]:
            t2 = _own_text(n2)
            if n2.tag in ("h1", "h2", "h3", "h4") and t2 and not _STEP_HEAD.search(t2):
                break
            if n2.tag in ("li", "p"):
                s = re.sub(r"\s+", " ", _el_text(n2)).strip(" ・")
                if _step_ok(s) and s not in steps:
                    steps.append(s)
            if len(steps) >= 30:
                break
        if len(steps) >= 2:
            return steps
    return []


def _parse_servings(text):
    m = re.search(r"([0-9０-９]+)\s*[〜~－-]?\s*[0-9０-９]*\s*人\s*[分前]", text or "")
    if m:
        try:
            return int(m.group(1).translate(_ZEN))
        except ValueError:
            pass
    return None


def _extract_from_dom(html_text):
    """JSON-LDのないサイト向け: 材料(itemprop → class名 → 「材料」見出し)と作り方を推定抽出"""
    root = _parse_dom(html_text)
    flat = list(_iter_els(root))
    servings = None
    steps = _steps_from_dom(flat)

    # 「材料（2人分）」のような見出しから人数を拾う（材料抽出に失敗しても人数は使う）
    heading_idx = None
    for i, n in enumerate(flat):
        t = _own_text(n)
        if t and "材料" in t and len(t) <= 30:
            heading_idx = i
            servings = servings or _parse_servings(t)
            break

    # 1) microdata: itemprop="recipeIngredient"
    nodes = [n for n in flat if n.attrs.get("itemprop") in ("recipeIngredient", "ingredients")]
    lines = _clean_lines([_el_text(n) for n in nodes])
    if _plausible(lines):
        return lines, servings, steps

    # 2) class/idに ingredient / material / zairyo を含むコンテナ
    for n in flat:
        ident = (n.attrs.get("class", "") or "") + " " + (n.attrs.get("id", "") or "")
        if n.tag in ("ul", "ol", "table", "dl", "div", "section") and _ING_CLASS.search(ident):
            lines = _clean_lines(_rows_from(n))
            if _plausible(lines):
                return lines, servings, steps

    # 3) 「材料」見出しの後に続くリスト項目
    if heading_idx is not None:
        collected = []
        for n in flat[heading_idx + 1:]:
            t = _own_text(n)
            if n.tag in ("h1", "h2", "h3", "h4") or (t and _HEADING_BREAK.search(t) and len(t) < 20):
                break
            if n.tag in ("li", "tr"):
                collected.append(_el_text(n))
            if len(collected) >= 60:
                break
        lines = _clean_lines(collected)
        if _plausible(lines):
            return lines, servings, steps

    return [], servings, steps


def fetch_recipe(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return {"error": "http/https のURLのみ対応しています"}
    req = Request(url, headers={"User-Agent": FETCH_UA, "Accept-Language": "ja,en;q=0.8"})
    with urlopen(req, timeout=15) as res:
        raw = res.read(MAX_FETCH_BYTES)
        html_text = _decode_html(raw, res.headers.get("Content-Type"))

    result = {
        "title": None,
        "image": None,
        "description": None,
        "siteName": _find_meta(html_text, "og:site_name"),
        "ingredients": [],
        "servings": None,
        "steps": [],
    }

    # JSON-LD の Recipe 構造化データ（クックパッド・クラシル・デリッシュキッチン等が対応）
    recipes = []
    for block in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        re.S | re.I,
    ):
        try:
            _walk_jsonld(json.loads(block.strip()), recipes)
        except json.JSONDecodeError:
            continue
    if recipes:
        r = recipes[0]
        result["title"] = _unescape(str(r.get("name", ""))) or None
        result["image"] = _jsonld_image(r.get("image"))
        if r.get("description"):
            result["description"] = _unescape(str(r["description"]))
        ingredients = r.get("recipeIngredient") or r.get("ingredients") or []
        if isinstance(ingredients, list):
            result["ingredients"] = [_unescape(str(i)) for i in ingredients if str(i).strip()]
        recipe_yield = r.get("recipeYield")
        if isinstance(recipe_yield, list) and recipe_yield:
            recipe_yield = recipe_yield[0]
        if recipe_yield:
            m = re.search(r"\d+", str(recipe_yield).translate(_ZEN))
            result["servings"] = _parse_servings(str(recipe_yield)) or (int(m.group()) if m else None)
        steps = []
        _flatten_instructions(r.get("recipeInstructions"), steps)
        result["steps"] = steps[:30]

    # JSON-LDに情報がなければ、HTML構造から推定抽出（一般サイト対応）
    if not result["ingredients"] or result["servings"] is None or not result["steps"]:
        dom_ings, dom_servings, dom_steps = _extract_from_dom(html_text)
        if not result["ingredients"]:
            result["ingredients"] = dom_ings
        if result["servings"] is None:
            result["servings"] = dom_servings
        if not result["steps"]:
            result["steps"] = dom_steps

    # OGP でフォールバック
    result["title"] = result["title"] or _find_meta(html_text, "og:title")
    result["image"] = result["image"] or _find_meta(html_text, "og:image")
    result["description"] = result["description"] or _find_meta(html_text, "og:description")
    if not result["title"]:
        m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
        if m:
            result["title"] = _unescape(m.group(1))
    return result


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_image(self, url):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            self.send_error(400)
            return
        cached = _img_cache.get(url)
        if cached is None:
            req = Request(url, headers={"User-Agent": FETCH_UA, "Accept": "image/*,*/*;q=0.8"})
            with urlopen(req, timeout=15) as res:
                ctype = res.headers.get("Content-Type", "image/jpeg").split(";")[0]
                body = res.read(MAX_IMG_BYTES)
            if not ctype.startswith("image/"):
                self.send_error(502)
                return
            if len(_img_cache) >= _IMG_CACHE_MAX:
                _img_cache.pop(next(iter(_img_cache)))
            cached = _img_cache[url] = (ctype, body)
        ctype, body = cached
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/data":
            self._send_json(load_data())
        elif parsed.path == "/api/img":
            url = (parse_qs(parsed.query).get("u") or [""])[0]
            try:
                self._serve_image(url)
            except Exception:
                self.send_error(502)
        elif parsed.path == "/api/fetch-recipe":
            qs = parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0]
            if not url:
                self._send_json({"error": "url パラメータが必要です"}, 400)
                return
            try:
                self._send_json(fetch_recipe(url))
            except Exception as e:
                self._send_json({"error": "取得に失敗しました: %s" % e}, 502)
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/data":
            try:
                length = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("object expected")
                save_data(data)
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"error": str(e)}, 400)
        else:
            self.send_error(404)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("献立アプリ起動: http://localhost:%d (家族の端末からは http://<このPCのIP>:%d)" % (PORT, PORT))
    server.serve_forever()
