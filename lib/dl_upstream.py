#!/usr/bin/env python3
# 按 sources.txt 把上游书源包全部下载到 upstream/日期/，并产出清单
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "sources.txt")
DEST = os.path.join(ROOT, "upstream", time.strftime("%Y-%m-%d"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def load_targets():
    out = []
    with open(SRC, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            out.append((parts[0].strip(), parts[1].strip(),
                        parts[2].strip() if len(parts) > 2 else ""))
    return out


def count_items(obj):
    if isinstance(obj, list):
        return len(obj)
    if isinstance(obj, dict):
        for key in ("sources", "bookSources", "data", "items"):
            if isinstance(obj.get(key), list):
                return len(obj[key])
    return -1


def main():
    os.makedirs(DEST, exist_ok=True)
    rows = []
    for name, url, note in load_targets():
        path = os.path.join(DEST, name + ".json")
        rec = {"name": name, "url": url, "note": note, "ok": False}
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=90) as r:
                    body = r.read()
                with open(path, "wb") as f:
                    f.write(body)
                try:
                    obj = json.loads(body)
                    rec["items"] = count_items(obj)
                except Exception:
                    rec["items"] = -1
                rec["bytes"] = len(body)
                rec["ok"] = True
                print(f"[OK]   {name:22s} {len(body):>9,} B  {rec['items']:>5} 条")
                break
            except Exception as e:
                rec["error"] = repr(e)[:120]
                print(f"[FAIL] {name:22s} {rec['error']}")
                time.sleep(3)
        rows.append(rec)
    with open(os.path.join(DEST, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "sources": rows}, f, ensure_ascii=False, indent=2)
    ok = sum(1 for r in rows if r["ok"])
    total = sum(r.get("items", 0) for r in rows if r.get("items", -1) > 0)
    print(f"\n完成：{ok}/{len(rows)} 下载成功，合计 {total} 条")


if __name__ == "__main__":
    main()
