#!/usr/bin/env python3
"""从全量检测结果里挑出精选 200 条。

挑法（优先级从高到低）：
  1) 搜索真的能跑出 ≥1 条结果（status=ok）
  2) 有发现页 exploreUrl（能浏览分类，不只是搜索）
  3) 同域名只留一条，避免 200 条全是同一站的镜像
  4) 搜索结果条数多、延迟低
  5) 原名不与其它条重复，且不是「同址不同名」的副本

输出：
  data/selected-200.json   直接导入 Legado 的数组
  data/selected-200.csv    人工复核表
"""
import json
import os
import sys
from collections import Counter, OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def strip_internal(src):
    out = dict(src)
    for k in ("_src", "_norm", "_dup_addr_of"):
        out.pop(k, None)
    return out


def score(item):
    r, s = item["check"], item["src"]
    v = 0
    v += 1000 if r.get("status") == "ok" else 0
    v += 300 if (s.get("exploreUrl") or "").strip() else 0
    v += 120 if (s.get("searchUrl") or "").strip() else 0
    v += min(r.get("count") or 0, 30) * 4
    lat = r.get("latency") or 9
    v -= min(lat, 9) * 3
    if s.get("_dup_addr_of"):
        v -= 200
    g = (s.get("bookSourceGroup") or "")
    if "正文" in g:
        v += 40
    if "发现" in g or "分类" in g:
        v += 30
    return v


def main():
    pool = load(os.path.join(ROOT, "data", "pool.json"))["booksources"]
    full = load(os.path.join(ROOT, "data", "check_full.json"))
    if isinstance(full, dict):
        full = full.get("results", [])
    by_norm = {s["_norm"]: s for s in pool if "_norm" in s}

    items = []
    for r in full:
        key = r.get("url", "") + "|" + r.get("name", "")
        src = by_norm.get(key)
        if not src:
            continue
        items.append({"src": src, "check": r, "score": score({"src": src, "check": r})})

    stat = Counter(r["status"] for r in full)
    print("全量检测结果:", dict(stat))

    text_only = [x for x in items if str(x["src"].get("bookSourceType", 0)) == "0"]
    alive = [x for x in text_only if x["check"]["status"] == "ok"]
    if len(alive) < 200:  # 文本源不够才放宽到其它类型
        alive = [x for x in items if x["check"]["status"] == "ok"]
    alive.sort(key=lambda x: -x["score"])

    picked, seen_host, seen_name = [], set(), set()
    from urllib.parse import urlparse

    # 第一轮：同域名一条
    for x in alive:
        host = urlparse(x["src"]["bookSourceUrl"]).netloc.lower()
        name = x["src"]["bookSourceName"]
        if host in seen_host or name in seen_name:
            continue
        seen_host.add(host)
        seen_name.add(name)
        picked.append(x)
        if len(picked) >= 200:
            break

    # 第二轮：不够 200 就放宽带宽，允许同域名第二条
    if len(picked) < 200:
        for x in alive:
            if x in picked:
                continue
            name = x["src"]["bookSourceName"]
            if name in seen_name:
                continue
            seen_name.add(name)
            picked.append(x)
            if len(picked) >= 200:
                break

    print(f"精选 {len(picked)} 条，覆盖域名 {len({urlparse(x['src']['bookSourceUrl']).netloc for x in picked})} 个")

    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    out_json = os.path.join(ROOT, "data", "selected-200.json")
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump([strip_internal(x["src"]) for x in picked], f,
                  ensure_ascii=False, indent=1)

    out_csv = os.path.join(ROOT, "data", "selected-200.csv")
    with open(out_csv, "w", encoding="utf-8") as f:
        f.write("序号,名称,地址,搜索条数,延迟s,有发现页,来源包,分组\n")
        for i, x in enumerate(picked, 1):
            s, r = x["src"], x["check"]
            f.write(",".join([
                str(i),
                '"' + s["bookSourceName"].replace('"', "'") + '"',
                s["bookSourceUrl"],
                str(r.get("count") if r.get("count") is not None else ""),
                str(r.get("latency") or ""),
                "是" if (s.get("exploreUrl") or "").strip() else "否",
                s.get("_src", ""),
                '"' + (s.get("bookSourceGroup") or "").replace('"', "'") + '"',
            ]) + "\n")

    print("写出:", out_json)
    print("写出:", out_csv)
    print("\n前 10 条:")
    for x in picked[:10]:
        s, r = x["src"], x["check"]
        print(f"  {s['bookSourceName'][:22]:24s} {r.get('count')}条 "
              f"{r.get('latency')}s {s['bookSourceUrl'][:44]}")


if __name__ == "__main__":
    main()
