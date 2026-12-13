"""书源可用性测试 —— 三级判定，把「死」和「测不了」分开。

T1 结构：JSON 该有的字段在不在（名称、地址、搜索或发现规则至少一个）
T2 连通：GET bookSourceUrl 首页，看 DNS/TCP/TLS 有没有过、状态码是不是 2xx/3xx
T3 搜索：按 searchUrl 真发一次搜索（处理 {{key}}/{{page}}/POST 选项/headers/charset），
        再用 ruleSearch.bookList 去数结果节点

状态含义（就这五种，不再加）：
  ok       T2 过 + T3 搜索返回的列表能被规则解析出 ≥1 条  —— 装了能搜到书
  weak     T2 过 + T3 响应正常，但规则引擎判不了（@js:/{{}}/java.）或解析出 0 条
           —— 可能能用，也可能关键词不匹配，不下死手
  blocked  T2 过，T3 被反爬拦（Cloudflare 盾 / 人机验证 / 403）
  dead     DNS / 连接 / TLS / 超时 / 4xx 5xx，站点层面就不通
  invalid  T1 就没过（缺字段、searchUrl 与 exploreUrl 全空）

单独运行：
  python3 lib/check.py --url https://www.example.com            # 测一条现成地址
  python3 lib/check.py --pool data/pool.json --limit 50          # 池子里抽 50 条测
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import sys
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# 强制 IPv4：PRoot 与部分移动网络下 IPv6 直连返回 Errno 101（Network unreachable），
# 会把本来活着的书源误判成死。FORCE_IPV4=0 可关掉。
if os.environ.get("FORCE_IPV4", "1") != "0":
    _orig_gai = socket.getaddrinfo

    def _gai_v4(host, port, family=0, type=0, proto=0, flags=0):
        try:
            return _orig_gai(host, port, socket.AF_INET, type, proto, flags)
        except socket.gaierror:
            return _orig_gai(host, port, family, type, proto, flags)

    socket.getaddrinfo = _gai_v4


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.rules import (absolutize, extract_count, render_url,  # noqa: E402
                       split_options)

UA = ("Mozilla/5.0 (Linux; Android 13; MI 11) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")

# 默认关键词：一男频一女频，任一命中即算活
DEFAULT_KEYWORDS = ("剑来", "偷偷藏不住")

# 反爬特征：只在响应体足够小时才采信，避免正常页面里出现「验证码」三个字误杀
SHIELD_MARKS = (
    "just a moment", "cf-browser-verification", "challenge-platform",
    "attention required", "人机验证", "安全验证", "访问验证", "滑动验证",
    "百度安全验证", "captcha", "请开启javascript", "请开启 JavaScript",
)
SHIELD_MAX_BODY = 20000

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE  # 大量书源站证书过期/自签，验了反而全判死

# 同域限流：一个域名同时最多 N 个请求
_host_locks: dict[str, threading.Semaphore] = {}
_host_guard = threading.Lock()
HOST_CONCURRENCY = 2


def _host_sem(host: str, n: int = HOST_CONCURRENCY) -> threading.Semaphore:
    with _host_guard:
        s = _host_locks.get(host)
        if s is None:
            s = threading.Semaphore(n)
            _host_locks[host] = s
        return s


# ---------------------------------------------------------------- URL 处理
_DNS_CACHE: dict[str, tuple[bool, str]] = {}
_DNS_LOCK = threading.Lock()


def _encode_url(u: str) -> str:
    """把含中文/空格的 URL 洗成 urllib 能发的 ASCII 形式。"""
    u = "".join(ch for ch in (u or "") if ch.isprintable()).strip()
    u = u.replace("\u3000", "").replace(" ", "%20")
    if not u:
        return u
    try:
        parts = urllib.parse.urlsplit(u)
    except Exception:
        return u
    netloc = parts.netloc
    try:
        netloc.encode("ascii")
    except UnicodeEncodeError:
        try:
            netloc = netloc.encode("idna").decode("ascii")
        except Exception:
            pass
    path = urllib.parse.quote(parts.path, safe="/%:@&=+$,;~!*'()[]")
    query = urllib.parse.quote(parts.query, safe="=&%:@+,;~!*'()[]/?")
    return urllib.parse.urlunsplit((parts.scheme, netloc, path, query, parts.fragment))


def _dns_brief(host: str):
    """本地 DNS 预检：返回 (ok, msg)。命中缓存不再查。"""
    with _DNS_LOCK:
        hit = _DNS_CACHE.get(host)
    if hit is not None:
        return hit
    ok, msg = True, ""
    for attempt in range(2):
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
            ok, msg = True, ""
            break
        except socket.gaierror as e:
            ok, msg = False, f"DNS 解析失败：{e.strerror or e}"
            if attempt == 0:
                time.sleep(0.4)
        except Exception:
            break
    with _DNS_LOCK:
        _DNS_CACHE[host] = (ok, msg)
    return ok, msg


def http_get(url: str, headers: dict | None = None, timeout: int = 12,
             data: bytes | None = None, method: str = "GET"):
    """发一次请求，返回 (status, body_bytes, final_url, err_kind, err_msg)"""
    # 源里手抄的 URL 常带换行/中文/全角空格，urllib 会抛 InvalidURL 或 ascii 编码错，先洗一遍
    url = _encode_url(url)
    if not url:
        return 0, b"", url, "badurl", "URL 为空"
    host = urllib.parse.urlparse(url).netloc.split(":")[0]
    ok, dns_msg = _dns_brief(host)
    if not ok:
        return 0, b"", url, "dns", dns_msg
    h = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    if headers:
        for k, v in headers.items():
            if isinstance(v, str):
                h[k] = v
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    host = urllib.parse.urlparse(url).netloc.split(":")[0]
    sem = _host_sem(host)
    got = sem.acquire(timeout=timeout + 5)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as r:
            body = r.read(524288)  # 最多读 512KB，够解析列表了
            return r.status, body, r.geturl(), "", ""
    except urllib.error.HTTPError as e:
        try:
            body = e.read(65536)
        except Exception:
            body = b""
        return e.code, body, url, "http", f"HTTP {e.code}"
    except urllib.error.URLError as e:
        r = str(e.reason)
        if "timed out" in r.lower():
            return 0, b"", url, "timeout", "连接超时"
        if "Name or service not known" in r or "getaddrinfo" in r:
            return 0, b"", url, "dns", "DNS 解析失败"
        if "Connection refused" in r:
            return 0, b"", url, "refused", "连接被拒"
        if "certificate" in r.lower() or "ssl" in r.lower():
            return 0, b"", url, "ssl", "TLS 握手失败"
        return 0, b"", url, "neterr", r[:60]
    except TimeoutError:
        return 0, b"", url, "timeout", "读取超时"
    except Exception as e:
        return 0, b"", url, "neterr", f"{type(e).__name__}: {str(e)[:50]}"
    finally:
        got and sem.release()


def _decode(body: bytes, charset: str = "") -> str:
    if not body:
        return ""
    cands = []
    if charset:
        cands.append(charset)
    m = re.search(rb'charset=["\']?([\w\-]+)', body[:4096], re.I)
    if m:
        cands.append(m.group(1).decode("ascii", "ignore"))
    cands += ["utf-8", "gb18030"]
    for c in cands:
        c = (c or "").strip().lower()
        if c in ("gbk", "gb2312"):
            c = "gb18030"
        if not c:
            continue
        try:
            return body.decode(c)
        except Exception:
            continue
    return body.decode("utf-8", "replace")


def _is_shield(text: str) -> bool:
    if len(text) > SHIELD_MAX_BODY:
        return False
    low = text.lower()
    return any(m.lower() in low for m in SHIELD_MARKS)


def t1_structure(src: dict) -> str:
    if not (src.get("bookSourceUrl") or "").strip():
        return "缺 bookSourceUrl"
    if not (src.get("bookSourceName") or "").strip():
        return "缺 bookSourceName"
    if not (src.get("searchUrl") or "").strip() and not (src.get("exploreUrl") or "").strip():
        return "searchUrl 与 exploreUrl 全空"
    return ""


def t3_search(src: dict, keyword: str, timeout: int):
    """跑一次搜索。返回 dict(count, status, reason, latency)"""
    base = absolutize("", src.get("bookSourceUrl") or "")
    raw_su = (src.get("searchUrl") or "").strip()
    if not raw_su:
        return {"ok": False, "count": None, "reason": "无 searchUrl"}
    path, opts = split_options(raw_su)
    url = render_url(path, key=keyword, page=1, base_url=base)
    if not url:
        # searchUrl 里有 Python 侧渲染不了的 {{表达式}}（leetcode 之类复合模板）。
        # 这不是死源，是测不了——退化为首页连通测试，通得过就记 weak，等 legado 自己判。
        t0 = time.time()
        st, bd, _, err, emsg = http_get(base, headers=None, timeout=timeout)
        dt = time.time() - t0
        if st == 0:
            return {"ok": False, "count": None, "latency": dt, "net": err,
                    "reason": f"模板需 legado 渲染，首页不通：{emsg or err}"}
        if st >= 500:
            return {"ok": False, "count": None, "latency": dt,
                    "reason": f"模板需 legado 渲染，首页 HTTP {st}"}
        return {"ok": True, "count": None, "latency": dt,
                "reason": "模板需 legado 渲染，首页连通（记 weak）"}

    method = (opts.get("method") or "GET").upper()
    body = None
    headers = opts.get("headers") if isinstance(opts.get("headers"), dict) else None
    if method == "POST":
        raw_body = render_url(opts.get("body") or "", key=keyword, page=1, base_url=base)
        body = raw_body.encode("utf-8")

    t0 = time.time()
    status, resp, _, err, emsg = http_get(url, headers=headers, timeout=timeout,
                                          data=body, method=method)
    dt = time.time() - t0
    if status == 0:
        return {"ok": False, "count": None, "reason": emsg or err,
                "latency": dt, "net": err}
    text = _decode(resp, opts.get("charset") or "")
    if status >= 400:
        # 403/429 有可能是盾，也可能真没权限
        if status in (403, 429, 503) and _is_shield(text):
            return {"ok": False, "count": None, "reason": f"反爬 HTTP {status}",
                    "latency": dt, "shield": True}
        return {"ok": False, "count": None, "reason": f"HTTP {status}", "latency": dt}
    if _is_shield(text) and len(text) < 8000:
        return {"ok": False, "count": None, "reason": "被反爬盾拦截",
                "latency": dt, "shield": True}
    if len(text) < 200:
        return {"ok": False, "count": None, "reason": f"响应过短 {len(text)}B",
                "latency": dt}

    rule = ((src.get("ruleSearch") or {}) or {}).get("bookList") or ""
    count = extract_count(rule, text, url)
    if count is None:
        return {"ok": True, "count": None, "reason": "规则引擎不支持（判不了，记 weak）",
                "latency": dt}
    return {"ok": True, "count": count,
            "reason": (f"命中 {count} 条" if count else "规则跑通但 0 条"),
            "latency": dt}


def check_source(src: dict, keywords=DEFAULT_KEYWORDS, timeout: int = 12,
                 skip_t3: bool = False) -> dict:
    """测一条书源，返回结果 dict。"""
    name = (src.get("bookSourceName") or "").strip()
    url = (src.get("bookSourceUrl") or "").strip()
    res = {
        "name": name,
        "url": url,
        "type": src.get("bookSourceType", 0),
        "group": src.get("bookSourceGroup", "") or "",
        "origin": src.get("_src", ""),
        "status": "",
        "reason": "",
        "hit_keyword": "",
        "count": None,
        "latency": None,
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    bad = t1_structure(src)
    if bad:
        res["status"], res["reason"] = "invalid", bad
        return res

    # T2 首页
    base = absolutize("", url)
    t0 = time.time()
    status, body, _, err, emsg = http_get(base, timeout=timeout)
    res["latency"] = round(time.time() - t0, 2)
    if status == 0:
        res["status"], res["reason"] = "dead", emsg or err
        return res
    if status >= 500:
        res["status"], res["reason"] = "dead", f"首页 HTTP {status}"
        return res
    if status == 403 and _is_shield(_decode(body)):
        res["status"], res["reason"] = "blocked", "首页 403 + 盾"
        return res
    if status >= 400:
        # 首页 404 不一定是死——很多源 bookSourceUrl 就是个 API 前缀
        res["reason"] = f"首页 HTTP {status}（继续测搜索）"

    if skip_t3:
        res["status"] = res["status"] or "weak"
        res["reason"] = res["reason"] or "仅测连通"
        return res

    # T3 搜索：多关键词短路，第一个有结果就停
    best = None
    for kw in keywords:
        r = t3_search(src, kw, timeout)
        r["keyword"] = kw
        if r.get("count") and r["count"] > 0:
            best = r
            break
        if best is None or (best.get("count") is None and r.get("count") is None
                            and not best.get("shield") and not r.get("shield")):
            best = r
        elif best.get("shield") and not r.get("shield"):
            best = r
    best = best or {"ok": False, "count": None, "reason": "未执行搜索"}

    if best.get("count") and best["count"] > 0:
        res["status"] = "ok"
        res["reason"] = best["reason"]
        res["count"] = best["count"]
        res["hit_keyword"] = best.get("keyword", "")
    elif best.get("shield"):
        res["status"] = "blocked"
        res["reason"] = best["reason"]
    elif best.get("ok"):
        res["status"] = "weak"
        res["reason"] = best["reason"]
        res["count"] = best.get("count")
    else:
        res["status"] = "dead"
        res["reason"] = best.get("reason", "")
        if best.get("net") in ("timeout", "dns", "refused", "ssl"):
            res["reason"] = f"搜索请求失败：{best['reason']}"
    if best.get("latency"):
        res["latency"] = round(best["latency"], 2)
    return res


# ------------------------------------------------------------------ CLI

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", default="")
    ap.add_argument("--url", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--keywords", default=",".join(DEFAULT_KEYWORDS))
    ap.add_argument("--skip-t3", action="store_true")
    ap.add_argument("--json-out", default="")
    a = ap.parse_args()
    kws = tuple(k.strip() for k in a.keywords.split(",") if k.strip())

    if a.url:
        src = {"bookSourceUrl": a.url, "bookSourceName": "手工测试",
               "searchUrl": "/search?q={{key}}", "bookSourceType": 0}
        print(json.dumps(check_source(src, kws, a.timeout, a.skip_t3),
                         ensure_ascii=False, indent=2))
        return

    with open(a.pool, encoding="utf-8") as f:
        pool = json.load(f)["booksources"]
    if a.limit:
        pool = pool[a.offset:a.offset + a.limit]
    print(f"测试 {len(pool)} 条书源，并发 {a.workers}，超时 {a.timeout}s…", flush=True)
    t0 = time.time()
    results = []
    lock = threading.Lock()
    done = [0]

    def work(src):
        try:
            r = check_source(src, kws, a.timeout, a.skip_t3)
        except Exception as e:  # 单条书源异常不该拖垮整轮
            r = {"name": (src.get("bookSourceName") or "").strip(),
                 "url": (src.get("bookSourceUrl") or "").strip(),
                 "type": src.get("bookSourceType", 0),
                 "group": src.get("bookSourceGroup", "") or "",
                 "origin": src.get("_src", ""),
                 "status": "weak", "reason": f"检测异常：{type(e).__name__}",
                 "hit_keyword": "", "count": None, "latency": None,
                 "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        with lock:
            done[0] += 1
            results.append(r)
            i = done[0]
            if a.workers == 1 or i % 25 == 0 or i == len(pool):
                el = time.time() - t0
                print(f"  {i:5d}/{len(pool)}  {el:6.1f}s  "
                      f"ok={sum(1 for x in results if x['status']=='ok')} "
                      f"weak={sum(1 for x in results if x['status']=='weak')} "
                      f"dead={sum(1 for x in results if x['status']=='dead')}",
                      flush=True)
        return r

    if a.workers > 1:
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            list(ex.map(work, pool))
    else:
        for src in pool:
            work(src)

    print(f"\n耗时 {time.time()-t0:.1f}s")
    from collections import Counter
    c = Counter(r["status"] for r in results)
    print("结果：", dict(c))
    if a.json_out:
        with open(a.json_out, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
        print("写入", a.json_out)


if __name__ == "__main__":
    main()
