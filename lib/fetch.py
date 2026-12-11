"""书源池拉取与合并 —— 从多个公开仓库拉书源 JSON，规范化、清洗、去重。

输入：sources.txt（每行 `名称<TAB>地址[<TAB>分组]`，# 开头为注释）
输出：pool.json（去重后的书源数组，每条附 `_src` `_norm` 两个内部字段）

清洗规则（照抄社区通行做法，只删不改）：
  1. bookSourceUrl 去掉尾部作者标记，如 `##@遇知`、`#妍希`、`已整理`
  2. 地址不是网址的（写成书名、表情、空串）整条丢弃
  3. searchUrl 与 exploreUrl 同时为空的丢弃（既不能搜也不能发现，装上没用）
  4. bookSourceName 为空、bookSourceUrl 为空的丢弃
  5. 去重键 = 规范化地址 + 名字（同一站点挂多个源是常态，名字不同的都留）

单独运行：
  python3 lib/fetch.py --out data/pool.json            # 按 sources.txt 全量拉
  python3 lib/fetch.py --only aoaostar-xiu2 --print    # 只拉一个源并打印
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = ("Mozilla/5.0 (Linux; Android 13; MI 11) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_SOURCES = os.path.join(ROOT, "sources.txt")

# ---------------------------------------------------------------- 清洗

_TAIL_MARKS = re.compile(r"(##@|#@|##|§).*$")
_DOMAIN_OK = re.compile(r"^[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")


def norm_url(url: str) -> str:
    """规范化 bookSourceUrl：补协议、去尾部标记与 fragment、去尾斜杠、小写主机名。"""
    u = (url or "").strip()
    if not u:
        return ""
    u = _TAIL_MARKS.sub("", u).strip()
    u = re.sub(r"\s+", "", u)
    # 书源地址里的 `#` 从来不是路由用的，后面挂的全是作者标记、emoji、版本号
    u = u.split("#", 1)[0]
    if u.startswith("//"):
        u = "https:" + u
    if not re.match(r"^https?://", u, re.I):
        if _DOMAIN_OK.match(u):
            u = "https://" + u
        else:
            return ""
    u = u.rstrip("/") if u.count("/") > 3 else u
    m = re.match(r"^(https?://)([^/]+)(.*)$", u, re.I)
    if not m:
        return ""
    host = m.group(2).lower()
    if "." not in host:
        return ""
    return m.group(1).lower() + host + m.group(3)


def normalize_source(src: dict, origin: str = "") -> dict | None:
    """把一条原始书源清洗成标准条目；不合格返回 None。"""
    if not isinstance(src, dict):
        return None
    name = (src.get("bookSourceName") or "").strip()
    url = norm_url(src.get("bookSourceUrl") or "")
    if not name or not url:
        return None
    if not (src.get("searchUrl") or "").strip() and not (src.get("exploreUrl") or "").strip():
        return None
    out = dict(src)
    out["bookSourceUrl"] = url
    out["bookSourceName"] = name
    out.pop("_src", None)
    out.pop("_norm", None)
    out["_src"] = origin
    out["_norm"] = url + "|" + name
    return out


# ---------------------------------------------------------------- 拉取

def _decode_payload(raw: bytes):
    """支持三种形态：JSON 数组、base64(JSON)、每行一个订阅地址的纯文本。"""
    text = raw.decode("utf-8", "replace").lstrip("\ufeff \r\n\t")
    # 1) 直接 JSON
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            return obj, "json"
        if isinstance(obj, dict) and "bookSourceUrl" in obj:
            return [obj], "json"
    except Exception:
        pass
    # 2) base64(JSON)
    try:
        dec = base64.b64decode(re.sub(r"\s+", "", text), validate=False)
        obj = json.loads(dec.decode("utf-8", "replace"))
        if isinstance(obj, list):
            return obj, "base64"
        if isinstance(obj, dict) and "bookSourceUrl" in obj:
            return [obj], "base64"
    except Exception:
        pass
    # 3) 纯文本里塞了一堆书源地址（老式 shuyuan 文件可能是这种）
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    urls = [ln for ln in lines if ln.startswith("http")]
    if urls:
        return urls, "url-list"
    return None, "unknown"


def fetch_one(name: str, url: str, timeout: int = 60):
    """拉一个源文件，返回 (name, items, kind, error)"""
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA,
            "Accept": "application/json,text/plain,*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except Exception as e:
        return name, [], "error", f"{type(e).__name__}: {str(e)[:100]}"
    items, kind = _decode_payload(raw)
    dt = time.time() - t0
    if items is None:
        return name, [], "unknown", f"无法识别格式（{len(raw)}B, {dt:.1f}s）"
    return name, items, kind, f"{len(items)} 条 / {len(raw)/1024:.0f}KB / {dt:.1f}s"


def read_sources(path: str) -> list[tuple[str, str]]:
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                parts = line.split()
            if len(parts) < 2:
                continue
            out.append((parts[0].strip(), parts[1].strip()))
    return out


def build_pool(sources: list[tuple[str, str]], workers: int = 6,
               only: str = "", verbose: bool = True):
    """并发拉全部源，返回 (pool, 源统计)"""
    if only:
        sources = [s for s in sources if s[0] == only]
    stats = []
    collected: dict[str, dict] = {}

    def work(pair):
        return fetch_one(*pair)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for name, items, kind, info in ex.map(work, sources):
            stats.append({"name": name, "kind": kind, "info": info,
                          "raw": len(items)})
            if verbose:
                flag = "OK " if items else "ERR"
                print(f"  [{flag}] {name:22s} {kind:9s} {info}", flush=True)
            for it in items:
                if isinstance(it, str):
                    continue  # url-list 形态暂不二次展开
                n = normalize_source(it, origin=name)
                if n and n["_norm"] not in collected:
                    collected[n["_norm"]] = n
    return list(collected.values()), stats


def dedup_key_ablation(pool: list[dict]):
    """给出「只按地址去重」与「地址+名字去重」的差值，方便看重复有多严重。"""
    by_url = {p["bookSourceUrl"] for p in pool}
    return {"唯一地址": len(by_url), "唯一地址+名字": len(pool)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default=DEFAULT_SOURCES)
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "pool.json"))
    ap.add_argument("--only", default="")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--print", dest="show", action="store_true")
    a = ap.parse_args()

    print("== 拉取书源 ==")
    srcs = read_sources(a.sources)
    print(f"源清单 {len(srcs)} 个文件")
    pool, stats = build_pool(srcs, workers=a.workers, only=a.only)

    print("\n== 去重结果 ==")
    print("  ", dedup_key_ablation(pool))
    print(f"   合计可用条目 {len(pool)}")

    if a.show:
        for p in pool[:10]:
            print("   -", p["bookSourceName"], "|", p["bookSourceUrl"])
        return

    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    payload = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "sources": stats, "count": len(pool), "booksources": pool}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print(f"\n写入 {a.out}（{os.path.getsize(a.out)/1024/1024:.1f} MB）")


if __name__ == "__main__":
    sys.exit(main())
