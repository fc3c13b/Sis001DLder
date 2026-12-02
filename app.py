"""Sis001DLder v0.1.0 — キーワードでタイトルを検索し9件を1ページに表示するツール"""
import argparse
import asyncio
import re
import threading
import time
import random
import urllib.request
from html import escape, unescape
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import URLError
from urllib.parse import parse_qs, urljoin, urlsplit, urlencode, quote
from urllib.request import Request, urlopen

try:
    import nodriver as uc
    USE_NODRIVER = True
except ImportError:
    USE_NODRIVER = False
    print("Warning: nodriver not installed. Install with: pip install nodriver")

BASE = "https://www.sis001.com/bbs2/"
LABELS = ("影片名稱", "出演女優", "影片格式", "影片大小", "影片時間", "是否有碼")
ANCHOR = re.compile(r'<a\b([^>]*)>(.*?)</a\s*>', re.I | re.S)
ATTRIBUTE = re.compile(r'''([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))''')
FIELDS = re.compile(r"【\s*(" + "|".join(LABELS) + r")\s*】\s*[:：][^\S\r\n]*([^\r\n【]*)")

USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0',
]

Min_Delay = 1.0
Max_Delay = 2.5

# --- globals set at startup ---
proxy = None
headless = False   # non-headless by default; Cloudflare detects headless Chrome

# --- nodriver browser state ---
_browser = None
_nd_loop = None
_nd_thread = None
_nd_lock = threading.Lock()   # serialize browser navigations

# --- background search jobs ---
# key: (keyword, limit) -> {'done': bool, 'results': list, 'status': str, 'started': float}
_jobs: dict = {}
_jobs_lock = threading.Lock()


# ── nodriver helpers ───────────────────────────────────────────────────────────

def _nd_get_loop():
    global _nd_loop, _nd_thread
    if _nd_loop is None or _nd_thread is None or not _nd_thread.is_alive():
        _nd_loop = asyncio.new_event_loop()
        _nd_thread = threading.Thread(
            target=_nd_loop.run_forever, daemon=True, name="nodriver-loop"
        )
        _nd_thread.start()
    return _nd_loop


def _nd_run(coro, timeout=120):
    future = asyncio.run_coroutine_threadsafe(coro, _nd_get_loop())
    return future.result(timeout=timeout)


_CF_TITLES = ("Just a moment", "しばらくお待ちください")


async def _nd_wait_cloudflare(page, timeout=30):
    """Wait until Cloudflare challenge (English or Japanese) resolves."""
    for _ in range(timeout):
        try:
            title = await page.evaluate("document.title")
            if isinstance(title, str) and any(t in title for t in _CF_TITLES):
                print(f"CF待機: {title!r}", flush=True)
                await asyncio.sleep(1)
            else:
                return
        except Exception:
            await asyncio.sleep(1)
    print("Warning: Cloudflare チャレンジ タイムアウト", flush=True)


async def _nd_ensure_browser():
    global _browser
    if _browser is not None:
        return _browser
    browser_args = []
    if proxy:
        browser_args.append(f"--proxy-server={proxy}")
    if not headless:
        browser_args.append("--start-minimized")  # open Chrome minimized
    print("Chrome 起動中...", flush=True)
    _browser = await uc.start(headless=headless, browser_args=browser_args)
    for url in ("https://www.sis001.com/", BASE):
        page = await _browser.get(url)
        await _nd_wait_cloudflare(page)
        print(f"Warm-up OK: {url}", flush=True)
        await asyncio.sleep(random.uniform(2.0, 3.5))
    return _browser


async def _nd_fetch(url):
    browser = await _nd_ensure_browser()
    page = await browser.get(url)
    await _nd_wait_cloudflare(page)
    await asyncio.sleep(random.uniform(Min_Delay, Max_Delay))
    content = await page.get_content()
    print(f"fetch OK: {url[-55:]}  len={len(content)}  thread={'thread-' in content}", flush=True)
    return content


def fetch(url):
    if USE_NODRIVER:
        with _nd_lock:   # one navigation at a time
            try:
                return _nd_run(_nd_fetch(url), timeout=120)
            except Exception as e:
                print(f"fetch failed [{url}]: {e}", flush=True)
                raise URLError(str(e))
    # urllib fallback (no Cloudflare bypass)
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ja-JP,ja;q=0.9",
        "Referer": "https://www.sis001.com/",
    }
    req = Request(url, headers=headers)
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": proxy, "http": proxy})
        )
        response = opener.open(req, timeout=30)
    else:
        response = urlopen(req, timeout=30)
    data = response.read()
    charset = response.headers.get_content_charset()
    if not charset:
        m = re.search(rb'charset\s*=\s*["\']?([\w-]+)', data[:8192], re.I)
        charset = m[1].decode("ascii") if m else None
    for enc in (charset, "utf-8-sig", "gb18030"):
        if enc:
            try:
                return data.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
    return data.decode("gb18030", errors="replace")


# ── HTML parsing ───────────────────────────────────────────────────────────────

def attrs(markup):
    return {key.lower(): unescape(double or single or bare)
            for key, double, single, bare in ATTRIBUTE.findall(markup)}


def plain(markup):
    return unescape(re.sub(r"<[^>]*>", "", markup)).strip()


def links(markup):
    for attributes, body in ANCHOR.findall(markup):
        href = attrs(attributes).get("href", "")
        if href:
            yield urljoin(BASE, href), plain(body)


def details(markup):
    start = re.search(r'''<(?:td|div)\b[^>]*\bid=["']?postmessage_\d+''', markup, re.I)
    if start:
        markup = markup[start.start():]
        markup = re.split(r'''<(?:td|div)\b[^>]*\bid=["']?postmessage_\d+''',
                          markup[1:], maxsplit=1, flags=re.I)[0]
        markup = "<" + markup
    content = plain(re.sub(r"<(?:br\b[^>]*|/(?:p|div|tr))>", "\n", markup, flags=re.I))
    fields = {}
    for label, value in FIELDS.findall(content):
        fields.setdefault(label, value.strip())
    image = ""
    for tag in re.findall(r"<img\b[^>]*>", markup, re.I):
        props = attrs(tag)
        candidate = urljoin(BASE, props.get("file") or props.get("data-src") or props.get("src", ""))
        parts = urlsplit(candidate)
        if parts.scheme in ("https", "http") and (parts.hostname or "").endswith(".sis.la"):
            image = candidate
            break
    torrent = next(
        (u for u, _ in links(markup)
         if re.fullmatch(re.escape(BASE) + r"attachment\.php\?aid=\d+(?:&[^#]*)?", u)),
        ""
    )
    return fields, image, torrent


# ── search (runs in background thread) ────────────────────────────────────────

def _search_worker(key, keyword, limit):
    results, seen = [], set()
    try:
        for page in range(1, limit + 1):
            # update progress
            with _jobs_lock:
                if key in _jobs:
                    _jobs[key]['status'] = f"{page}/{limit} ページ目を検索中…"
            try:
                markup = fetch(f"{BASE}forumdisplay.php?fid=561&page={page}")
            except (URLError, OSError) as error:
                with _jobs_lock:
                    if key in _jobs:
                        _jobs[key].update(done=True, results=results,
                                          status=f"{page} ページ目で取得失敗（{error}）。")
                return
            if not markup:
                with _jobs_lock:
                    if key in _jobs:
                        _jobs[key].update(done=True, results=results,
                                          status=f"{page} ページ目: コンテンツ取得失敗。")
                return
            for url, title in links(markup):
                match = re.fullmatch(re.escape(BASE) + r"thread-(\d+)-1-\d+\.html", url)
                if not match or match[1] in seen or keyword.casefold() not in title.casefold():
                    continue
                seen.add(match[1])
                with _jobs_lock:
                    if key in _jobs:
                        _jobs[key]['status'] = (
                            f"{page}/{limit} ページ目 — 「{title[:30]}」を取得中…"
                        )
                try:
                    detail_html = fetch(url)
                    if detail_html:
                        f, image, torrent = details(detail_html)
                        warning = "" if f else "詳細情報を抽出できませんでした。"
                    else:
                        f, image, torrent = {}, "", ""
                        warning = "詳細ページをブロックされました。"
                except (URLError, OSError) as error:
                    f, image, torrent = {}, "", ""
                    warning = f"詳細ページ取得失敗（{error}）。"
                results.append((url, title, f, image, torrent, warning))
                if len(results) == 9:
                    with _jobs_lock:
                        if key in _jobs:
                            _jobs[key].update(done=True, results=results,
                                              status=f"{page} ページ目まで検索し、9件見つかりました。")
                    return
        with _jobs_lock:
            if key in _jobs:
                _jobs[key].update(done=True, results=results,
                                  status=f"{limit} ページを検索し、{len(results)}件見つかりました。")
    except Exception as e:
        print(f"search worker error: {e}", flush=True)
        with _jobs_lock:
            if key in _jobs:
                _jobs[key].update(done=True, results=results, status=f"エラー: {e}")


# ── rendering ─────────────────────────────────────────────────────────────────

_CSS = """
*{box-sizing:border-box}
body{margin:0;background:#f1f4f7;color:#182637;font:16px system-ui,sans-serif}
main{max-width:1320px;margin:auto;padding:32px 24px}
form{display:flex;align-items:end;gap:16px;flex-wrap:wrap;background:white;padding:20px;border-radius:12px}
label{display:grid;gap:6px}
label:first-child{flex:1 1 210px}
input,button{font:inherit;border:1px solid #8999aa;border-radius:6px;padding:10px}
button{background:#125b66;color:white;cursor:pointer;border-color:#125b66}
.status{margin:12px 0;color:#444;font-style:italic}
section{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:18px;margin-top:20px}
article{background:white;border-radius:12px;overflow:hidden;overflow-wrap:anywhere}
img,.placeholder{display:block;width:100%;aspect-ratio:16/10;object-fit:contain;background:#e0e8ed}
.placeholder{display:grid;place-items:center;color:#666}
.body{padding:16px}
h2{font-size:1rem;margin:0 0 8px}
a{color:#095965}
dl{display:grid;grid-template-columns:max-content 1fr;gap:4px 10px;font-size:.85rem}
dd{margin:0}
.warn{color:#c00;font-size:.8rem;margin-top:6px}
.spinner{display:inline-block;width:18px;height:18px;border:3px solid #ccc;
  border-top-color:#125b66;border-radius:50%;animation:spin .8s linear infinite;vertical-align:middle;margin-right:8px}
@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:900px){section{grid-template-columns:repeat(2,1fr)}}
@media(max-width:600px){section{grid-template-columns:1fr}}
"""

_FORM = """<form action="/" method="get">
<label>キーワード<input name="q" value="{kw}" required maxlength="200" placeholder="例: FC2"></label>
<label>検索ページ上限<input name="limit" type="number" min="1" max="200" value="{limit}" required></label>
<button>検索</button></form>"""


def _base_html(title, head_extra, body):
    return (
        f'<!doctype html><html lang="ja"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title}</title><style>{_CSS}</style>{head_extra}'
        f'<main><h1>Sis001 タイトル検索</h1>{body}</main></html>'
    )


def render_progress(keyword, limit, status):
    refresh = f'<meta http-equiv="refresh" content="4;url=/?{urlencode({"q": keyword, "limit": limit})}">'
    form = _FORM.format(kw=escape(keyword), limit=limit)
    body = (
        f'{form}<p class="status"><span class="spinner"></span>{escape(status)}</p>'
        f'<p style="color:#888;font-size:.85rem">結果が揃い次第、自動的にページが更新されます。</p>'
    )
    return _base_html("検索中… — Sis001", refresh, body)


def render_results(keyword, limit, results, status):
    cards = []
    for url, title, fields, image, torrent, warning in results:
        cover = (
            f'<img src="/img?u={quote(image, safe="")}" alt="トップ画像">'
            if image else '<div class="placeholder">トップ画像なし</div>'
        )
        metadata = "".join(
            f"<dt>{label}</dt><dd>{escape(fields.get(label) or '—')}</dd>"
            for label in LABELS
        )
        attachment = f'<a href="{escape(torrent)}">Torrent</a>' if torrent else "Torrentリンクなし"
        cards.append(
            f'<article>{cover}<div class="body"><h2><a href="{escape(url)}">'
            f'{escape(title)}</a></h2><dl>{metadata}</dl>{attachment}'
            f'<div class="warn">{escape(warning)}</div></div></article>'
        )
    form = _FORM.format(kw=escape(keyword), limit=limit)
    section = f'<section aria-label="検索結果">{"".join(cards)}</section>'
    body = f'{form}<p class="status">{escape(status)}</p>{section}'
    return _base_html("Sis001 タイトル検索", "", body)


# ── HTTP handler ──────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        code = args[1] if len(args) > 1 else ""
        if code not in ("404", "501"):
            super().log_message(fmt, *args)

    def do_GET(self):
        path = urlsplit(self.path)
        params = parse_qs(path.query)

        # ── image proxy ──────────────────────────────────────────────────────
        if path.path == "/img":
            img_url = params.get("u", [""])[0]
            if not re.match(r'https?://[a-z0-9.-]*\.sis\.la/', img_url):
                self.send_error(403, "Forbidden")
                return
            try:
                req = Request(img_url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                    "Referer": "https://www.sis001.com/",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                })
                with urlopen(req, timeout=15) as resp:
                    ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
                    data = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                self.send_error(502, f"Image fetch failed: {e}")
            return

        # ── main page ────────────────────────────────────────────────────────
        if path.path != "/":
            self.send_error(404)
            return
        keyword = params.get("q", [""])[0].strip()[:200]
        raw_limit = params.get("limit", ["30"])[0]
        limit = min(200, max(1, int(raw_limit))) if re.fullmatch(r"\d{1,3}", raw_limit) else 30

        if not keyword:
            html = render_results("", limit, [], "")
        else:
            key = (keyword, limit)
            with _jobs_lock:
                job = _jobs.get(key)
                if job is None:
                    _jobs[key] = {'done': False, 'results': [], 'status': '起動中…', 'started': time.time()}
                    t = threading.Thread(target=_search_worker, args=(key, keyword, limit), daemon=True)
                    t.start()
                    job = _jobs[key]
                done = job['done']
                status = job['status']
                results = job['results'][:]

            if done:
                html = render_results(keyword, limit, results, status)
                # keep job for a minute so back-navigation still shows results
                def _expire():
                    time.sleep(60)
                    with _jobs_lock:
                        _jobs.pop(key, None)
                threading.Thread(target=_expire, daemon=True).start()
            else:
                html = render_progress(keyword, limit, status)

        try:
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass  # client disconnected — harmless


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", type=str, default="127.0.0.1",
                        help="Bind address (use 0.0.0.0 to allow all interfaces)")
    parser.add_argument("--proxy", type=str, default=None,
                        help="Proxy URL e.g. http://127.0.0.1:8080")
    parser.add_argument("--no-headless", action="store_true",
                        help="(非推奨) Chrome を非表示で起動。Cloudflare に検知される可能性あり")
    parser.add_argument("--headless", action="store_true",
                        help="headless モードで Chrome を起動 (Cloudflare に検知される可能性あり)")
    args = parser.parse_args()
    proxy = args.proxy
    headless = args.headless or args.no_headless
    with HTTPServer((args.host, args.port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}/  を開いてください", flush=True)
        if proxy:
            print(f"Proxy: {proxy}", flush=True)
        mode = "headless" if headless else "通常表示 (最小化)"
        print(f"Chrome モード: {mode}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            if _browser is not None:
                try:
                    _nd_run(_browser.close(), timeout=5)
                except Exception:
                    pass
