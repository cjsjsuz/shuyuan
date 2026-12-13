#!/usr/bin/env python3
"""把 upstream/日期/ 下的上游包合成一个去重池。

去重口径：
  1) 严格键 url|name —— 同名同址只留一条（同一条书源被多个包收录）
  2) 宽松键 url —— 同址不同名，保留但标记 dup_addr，供人看
输出 data/pool.json，结构与 fetch.py 一致（含 _src / _norm）。
"""
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from lib.fetch import normalize_source  # noqa: E402


def main():
    day = sys.argv[1] if len(sys.argv) > 1 else "2026-12-13"
    src_dir = os.path.join(ROOT, "upstream", day)
    files = sorted(glob.glob(os.path.join(src_dir, "*.json")))
    files = [f for f in files if not f.endswith("manifest.json")]
    if not files:
        print("没有找到上游文件:", src_dir)
        return

    seen_norm = {}
    seen_url = {}
    pool = []
    raw_total = 0
    per_pack = []

    for path in files:
        origin = os.path.basename(path)[:-5]
        try:
            data = json.load(open(path, encoding="utf-8"))
        except Exception as e:
            print(f"[跳过] {origin}: {e}")
            continue
        if isinstance(data, dict):
            for k in ("sources", "bookSources", "data", "items"):
                if isinstance(data.get(k), list):
                    data = data[k]
                    break
        if not isinstance(data, list):
            print(f"[跳过] {origin}: 不是数组")
            continue
        kept = dup = bad = 0
        for src in data:
            raw_total += 1
            s = normalize_source(src, origin=origin)
            if not s:
                bad += 1
                continue
            key = s["_norm"]
            if key in seen_norm:
                dup += 1
                continue
            seen_norm[key] = s
            u = s["bookSourceUrl"]
            if u in seen_url:
                s["_dup_addr_of"] = seen_url[u]["bookSourceName"]
            else:
                seen_url[u] = s
            pool.append(s)
            kept += 1
        per_pack.append({"pack": origin, "raw": len(data), "kept": kept,
                         "dup": dup, "invalid": bad})
        print(f"{origin:22s} 原始 {len(data):>5}  去重后 {kept:>5}  重复 {dup:>4}  无效 {bad:>3}")

    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    out = os.path.join(ROOT, "data", "pool.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"date": day, "count": len(pool), "raw_total": raw_total,
                   "packs": per_pack, "booksources": pool},
                  f, ensure_ascii=False, indent=1)
    print(f"\n原始 {raw_total} 条 → 去重池 {len(pool)} 条（唯一地址 {len(seen_url)}）")
    print("写出:", out)


if __name__ == "__main__":
    main()
