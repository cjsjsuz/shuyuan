/**
 * 书源 Release 的境内反代。
 * github.com/releases 在国内直连 60 秒超时，Worker 出口不受影响，中间加一层。
 *
 * 路由：
 *   /best      → legado-best.json（精品包，推荐订阅这个）
 *   /ok        → legado-ok.json（全量）
 *   /report    → report.md
 *   /health    → health.json
 *   /summary   → summary.json
 *   /           → 索引页（给浏览器看）
 */

const UP = "https://github.com/cjsjsuz/shuyuan/releases/latest/download/";
const MAP = {
  "/best": "legado-best.json",
  "/ok": "legado-ok.json",
  "/report": "report.md",
  "/health": "health.json",
  "/summary": "summary.json",
};
const TTL = 300;

export default {
  async fetch(req, env) {
    const u = new URL(req.url);
    const path = u.pathname.replace(/\/+$/, "") || "/";

    if (path === "/") {
      const rows = Object.entries(MAP)
        .map(([k, v]) => `<li><a href="${k}">${k}</a> → ${v}</li>`)
        .join("");
      return new Response(
        `<!doctype html><meta charset="utf-8"><title>书源订阅</title>
<style>body{font:15px/1.7 -apple-system,"Noto Sans SC",sans-serif;max-width:640px;margin:40px auto;padding:0 16px}
a{color:#0b5}code{background:#f3f3f3;padding:1px 5px;border-radius:4px}</style>
<h2>书源订阅</h2>
<p>在「阅读」里加网络导入，填：</p>
<p><code>${u.origin}/best</code></p>
<ul>${rows}</ul>
<p style="color:#888;font-size:13px">上游：GitHub Release，缓存 ${TTL} 秒，每次请求回源。</p>`,
        { headers: { "content-type": "text/html;charset=utf-8", "cache-control": "public,max-age=60" } }
      );
    }

    const file = MAP[path];
    if (!file) return new Response("没有这个路径，可用：/best /ok /report /health /summary", { status: 404 });

    const up = await fetch(UP + file, { cf: { cacheTtl: TTL, cacheEverything: true } });
    if (!up.ok) {
      return new Response(`上游 ${up.status}：${UP + file}`, { status: 502 });
    }
    const h = new Headers();
    h.set("content-type", file.endsWith(".json")
      ? "application/json;charset=utf-8" : "text/markdown;charset=utf-8");
    h.set("cache-control", `public, max-age=${TTL}`);
    h.set("access-control-allow-origin", "*");
    if (up.headers.get("content-length")) h.set("content-length", up.headers.get("content-length"));
    return new Response(up.body, { status: 200, headers: h });
  },
};
