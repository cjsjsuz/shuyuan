#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""书源周更主程序：拉源 → 去重 → 测活 → 出四件产物。

产物（默认 out/）：
  legado-ok.json   活源包，直接导入「阅读」App（legado 3.x 的本地导入格式）
  health.json      全量测活明细，一条书源一行
  summary.json     机器读的汇总（给邮件、徽章、下轮对比用）
  report.md        人读报告

缓存：data/health-cache.jsonl，一条测完就落盘，随时 Ctrl-C 再 --resume 续跑。
CI 上单次跑不完（约 3400 条 × 2s）就分片跑，最后 --merge-only 出产物。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))

from check import check_source, DEFAULT_KEYWORDS          # noqa: E402
from fetch import build_pool, read_sources, dedup_key_ablation  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
POOL = os.path.join(HERE, "data", "pool.json")
CACHE = os.path.join(HERE, "data", "health-cache.jsonl")
OUT = os.path.join(HERE, "out")

STATUS_ORDER = {"ok": 0, "weak": 1, "blocked": 2, "dead": 3, "invalid": 4}


# ------------------------------------------------------------------ 缓存
def load_cache(path: str) -> dict[str, dict]:
    """key = bookSourceUrl + '\t' + bookSourceName（同名同址才算同一源）。"""
    got: dict[str, dict] = {}
    if not os.path.exists(path):
        return got
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            got[cache_key(r)] = r
    return got


def cache_key(r: dict) -> str:
    return (r.get("url") or "") + "\t" + (r.get("name") or "")


def drop_cache_status(path: str, statuses: set[str], backup: bool = True) -> int:
    """把指定状态的记录从缓存里剔掉，下一轮会重测它们。返回剔除条数。"""
    if not os.path.exists(path) or not statuses:
        return 0
    if backup:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
        with open(path + ".bak", "w", encoding="utf-8") as f:
            f.write(raw)
        lines = raw.splitlines()
    else:
        lines = open(path, encoding="utf-8").read().splitlines()
    keep, drop = [], 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            st = json.loads(line).get("status")
        except json.JSONDecodeError:
            continue
        if st in statuses:
            drop += 1
        else:
            keep.append(line)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(keep) + ("\n" if keep else ""))
    return drop


class CacheWriter:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")
        self.lock = threading.Lock()

    def add(self, rec: dict):
        with self.lock:
            self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.f.flush()

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


# ------------------------------------------------------------------ 测活
def run_checks(pool: list[dict], cache: dict, workers: int, timeout: int,
               keywords, skip_t3: bool, limit: int, offset: int,
               sample: int = 0, seed: int = 0, cache_path: str = CACHE,
               max_age_days: float = 0) -> list[dict]:
    def stale(s):
        k = cache_key({"url": s.get("bookSourceUrl", ""),
                       "name": (s.get("bookSourceName") or "").strip()})
        r = cache.get(k)
        if r is None:
            return True
        if not max_age_days:
            return False
        try:
            t = time.mktime(time.strptime(r.get("checked_at") or "", "%Y-%m-%d %H:%M:%S"))
        except Exception:
            return True
        return (time.time() - t) / 86400.0 > max_age_days

    todo = [s for s in pool if stale(s)]
    print(f"池 {len(pool)} 条，命中缓存 {len(pool) - len(todo)} 条，待测 {len(todo)} 条", flush=True)
    if offset:
        todo = todo[offset:]
    if limit:
        todo = todo[:limit]
    if sample:
        random.seed(seed or int(time.time()))
        todo = random.sample(todo, min(sample, len(todo)))
    if not todo:
        print("没有待测条目", flush=True)
        return []

    print(f"本轮测 {len(todo)} 条，并发 {workers}，超时 {timeout}s", flush=True)
    cw = CacheWriter(cache_path)
    results: list[dict] = []
    lock = threading.Lock()
    t0 = time.time()
    done = [0]

    def work(src):
        try:
            r = check_source(src, keywords, timeout, skip_t3)
        except Exception as e:                                    # 单条炸掉不拖累全场
            r = {"name": (src.get("bookSourceName") or "").strip(),
                 "url": (src.get("bookSourceUrl") or "").strip(),
                 "type": src.get("bookSourceType", 0),
                 "group": src.get("bookSourceGroup", "") or "",
                 "origin": src.get("_src", ""), "status": "invalid",
                 "reason": f"{type(e).__name__}: {e}", "hit_keyword": "",
                 "count": None, "latency": None,
                 "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        r["_key"] = cache_key(r)
        cw.add(r)
        with lock:
            done[0] += 1
            results.append(r)
            i = done[0]
            if i % 50 == 0 or i == len(todo):
                el = time.time() - t0
                rate = i / el if el else 0
                c = Counter(x["status"] for x in results)
                print(f"  {i:5d}/{len(todo)}  {el:6.0f}s  {rate:5.1f}条/s  "
                      f"ok={c['ok']} weak={c['weak']} blocked={c['blocked']} dead={c['dead']}",
                      flush=True)
        return r

    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(work, todo))
    except KeyboardInterrupt:
        print("\n中断，已测结果都已落盘，下次加 --resume 续跑", flush=True)
    finally:
        cw.close()
    print(f"耗时 {time.time() - t0:.0f}s", flush=True)
    return results


# ------------------------------------------------------------------ 产物
def build_outputs(pool: list[dict], cache: dict, out_dir: str,
                  prev_summary: dict | None = None, top_n: int = 0) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    by_key_src = {cache_key({"url": s.get("bookSourceUrl", ""),
                             "name": (s.get("bookSourceName") or "").strip()}): s for s in pool}

    live, dead, allrec = [], [], []
    for k, rec in cache.items():
        allrec.append(rec)
        if rec["status"] in ("ok", "weak"):
            src = by_key_src.get(k)
            if not src:
                continue                                  # 池里已经没有这条，就不导出
            s = dict(src)
            s.pop("_norm", None)
            if rec.get("latency"):
                s["respondTime"] = int(rec["latency"] * 1000)
            s["_health"] = {"status": rec["status"], "latency": rec["latency"],
                            "count": rec.get("count"), "checked_at": rec.get("checked_at")}
            if rec["status"] == "ok":
                live.append(s)
            else:
                dead.append(s)
        else:
            pass

    # 排序：活的按「命中条数多 + 响应快」排，弱的垫后
    live.sort(key=lambda s: (-(s["_health"].get("count") or 0), s["_health"].get("latency") or 99))
    dead.sort(key=lambda s: s["_health"].get("latency") or 99)
    exported = [dict(x) for x in (live + dead)]
    if top_n:
        exported = exported[:top_n]
    for s in exported:                     # _health 只是本轮统计，导出前拿掉，避免 legado 解析告警
        s.pop("_health", None)

    p_legado = os.path.join(out_dir, "legado-ok.json")
    with open(p_legado, "w", encoding="utf-8") as f:
        json.dump(exported, f, ensure_ascii=False, indent=1)

    # 精品包：真的搜出东西的 ok 源，按命中数×速度排，手机导入不卡
    best = [dict(s) for s in live if (s["_health"].get("count") or 0) > 0]
    best.sort(key=lambda s: (-(s["_health"]["count"]), s["_health"]["latency"] or 99))
    for s in best:
        s.pop("_health", None)
    p_best = os.path.join(out_dir, "legado-best.json")
    with open(p_best, "w", encoding="utf-8") as f:
        json.dump(best, f, ensure_ascii=False, indent=1)

    p_health = os.path.join(out_dir, "health.json")
    allrec.sort(key=lambda r: (STATUS_ORDER.get(r["status"], 9), r.get("latency") or 99))
    with open(p_health, "w", encoding="utf-8") as f:
        json.dump(allrec, f, ensure_ascii=False, indent=1)

    # 汇总
    c = Counter(r["status"] for r in allrec)
    by_origin = defaultdict(lambda: Counter())
    for r in allrec:
        by_origin[r.get("origin") or "?"][r["status"]] += 1

    lat = sorted(r["latency"] for r in allrec
                 if r["status"] in ("ok", "weak") and r.get("latency"))
    def pct(x):
        return lat[min(len(lat) - 1, int(len(lat) * x))] if lat else None

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "pool": len(pool),
        "checked": len(allrec),
        "status": dict(c),
        "live_exported": len(exported),
        "best": len(best),
        "latency_p50": pct(0.5), "latency_p90": pct(0.9),
        "by_origin": {k: dict(v) for k, v in sorted(by_origin.items())},
        "pool_dedup": dedup_key_ablation(pool),
    }
    if prev_summary and prev_summary.get("checked", 0) >= 0.8 * max(1, len(pool)):
        prev = prev_summary.get("status", {})
        summary["delta"] = {k: c.get(k, 0) - prev.get(k, 0) for k in ("ok", "weak", "blocked", "dead")}

    p_sum = os.path.join(out_dir, "summary.json")
    with open(p_sum, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)

    p_rep = os.path.join(out_dir, "report.md")
    with open(p_rep, "w", encoding="utf-8") as f:
        f.write(render_report(summary, allrec, exported))
    print(f"产物：{p_legado}\n      {p_health}\n      {p_sum}\n      {p_rep}", flush=True)
    return summary


def render_report(summary: dict, allrec: list[dict], exported: list[dict]) -> str:
    c = summary["status"]
    tot = summary["checked"] or 1
    L = []
    L.append(f"# 书源周报 {summary['generated_at']}")
    L.append("")
    L.append(f"池内 {summary['pool']} 条，本轮测了 {summary['checked']} 条，"
             f"导出 **{summary['live_exported']}** 条可导入。")
    L.append("")
    L.append("| 状态 | 条数 | 占比 |")
    L.append("|---|---:|---:|")
    for k in ("ok", "weak", "blocked", "dead", "invalid"):
        if c.get(k):
            L.append(f"| {k} | {c[k]} | {c[k] / tot * 100:.1f}% |")
    L.append("")
    if summary.get("latency_p50"):
        L.append(f"活源响应：p50 {summary['latency_p50']}s，p90 {summary['latency_p90']}s。")
        L.append("")
    d = summary.get("delta")
    if d:
        L.append("与上一轮比：" + "，".join(f"{k} {'+' if v > 0 else ''}{v}" for k, v in d.items()))
        L.append("")
    L.append("## 各来源存活")
    L.append("")
    L.append("| 来源 | 拉到 | ok | weak | dead | 存活率 |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for name, v in summary["by_origin"].items():
        n = sum(v.values())
        alive = v.get("ok", 0) + v.get("weak", 0)
        L.append(f"| {name} | {n} | {v.get('ok', 0)} | {v.get('weak', 0)} | {v.get('dead', 0)} | {alive / n * 100:.0f}% |")
    L.append("")
    L.append("## 最快 20 条活源")
    L.append("")
    L.append("| # | 名称 | 延迟 | 命中 |")
    L.append("|---:|---|---:|---:|")
    ok = [r for r in allrec if r["status"] == "ok"][:20]
    for i, r in enumerate(ok, 1):
        L.append(f"| {i} | {(r['name'] or '')[:28]} | {r.get('latency')}s | {r.get('count')} |")
    L.append("")
    reasons = Counter((r["reason"] or "").split("（")[0][:40] for r in allrec if r["status"] == "dead")
    L.append("## 死源原因前 10")
    L.append("")
    for why, n in reasons.most_common(10):
        L.append(f"- {n} 条：{why or '无说明'}")
    L.append("")
    L.append(f"导入件：`out/legado-best.json`（{summary.get('best', 0)} 条，精品，命中过关键词的）／"
             f"`out/legado-ok.json`（{summary['live_exported']} 条，全量活源）。")
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", default=POOL)
    ap.add_argument("--cache", default=CACHE)
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--sources", default="", help="非空则先按 sources.txt 重拉池")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--keywords", default=",".join(DEFAULT_KEYWORDS))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--sample", type=int, default=0, help="随机抽 N 条测（冒烟用）")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--skip-t3", action="store_true", help="只测连通不测搜索")
    ap.add_argument("--top", type=int, default=0, help="导出上限，0=不限")
    ap.add_argument("--resume", action="store_true", help="沿用缓存（默认就是沿用，留作显式意图）")
    ap.add_argument("--merge-only", action="store_true", help="不测，只按缓存出产物")
    ap.add_argument("--retest", default="", help="先剔掉这些状态的缓存再测，如 dead,blocked")
    ap.add_argument("--max-age-days", type=float, default=0,
                    help="缓存超过这么多天就重测（CI 里设 21，相当于每月轮到一次全量）")
    a = ap.parse_args()

    os.makedirs(OUT, exist_ok=True)

    if a.sources:
        srcs = read_sources(a.sources)
        print(f"重拉 {len(srcs)} 个源的清单", flush=True)
        pool, stats = build_pool(srcs, workers=6)
        os.makedirs(os.path.dirname(a.pool), exist_ok=True)
        with open(a.pool, "w", encoding="utf-8") as f:
            json.dump({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                       "sources": stats, "count": len(pool), "booksources": pool},
                      f, ensure_ascii=False, indent=1)
        print(f"池写入 {a.pool}：{len(pool)} 条", flush=True)

    with open(a.pool, encoding="utf-8") as f:
        pool = json.load(f)["booksources"]

    cache = load_cache(a.cache)
    print(f"缓存 {len(cache)} 条", flush=True)

    if a.retest:
        want = {x.strip() for x in a.retest.split(",") if x.strip()}
        n = drop_cache_status(a.cache, want)
        print(f"剔除缓存 {n} 条（状态 {'/'.join(sorted(want))}），本轮重测", flush=True)
        cache = load_cache(a.cache)

    if not a.merge_only:
        kws = tuple(k.strip() for k in a.keywords.split(",") if k.strip())
        run_checks(pool, cache, a.workers, a.timeout, kws, a.skip_t3,
                   a.limit, a.offset, a.sample, a.seed, a.cache, a.max_age_days)
        cache = load_cache(a.cache)

    prev = None
    p_sum = os.path.join(a.out, "summary.json")
    if os.path.exists(p_sum):
        try:
            prev = json.load(open(p_sum, encoding="utf-8"))
        except Exception:
            prev = None
    summary = build_outputs(pool, cache, a.out, prev, a.top)
    print(json.dumps(summary["status"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
