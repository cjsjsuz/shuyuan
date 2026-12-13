"""书源规则简化引擎 —— 只解决一个问题：搜索结果能不能被解析出来。

与 Legado 完整规则引擎的差距是刻意的：不执行 JS（`@js:`）、不算 `{{ }}` 模板、
不调用 `java.` 对象、不跑正则规则。遇到这三类返回 None 表示「无法判定」，
由上层记为 weak 而不是判成死。

支持的规则形态（按社区书源实际写法统计，覆盖绝大多数 bookList）：
  1. JSONPath 极简子集：`$.data[*]`、`$.data.list`、`$..books`
  2. XPath：`//div[@class="x"]`、`.(...)`
  3. JSOUP/CSS：`.col-md-6@dl`、`class.grid@tag.tr!0`、`#id .item`、
     `.txt-list-row5@li:not(:first-child)`、纯 CSS `.col-md-6 dl`

会剥掉 Legado 的取值后缀：`!0`、`!1`、`!-1`（取单项不影响计数）。
遇到 `@href` / `@text` 一类取值段即停止——数节点只要选择器那部分。

依赖：lxml（必需，取 HTML）、cssselect（可选，CSS 选择器走它；没装则用内置
简化 XPath 转换，支持 .class / #id / tag 与后代组合，不支持 :not 等伪类）。

独立自测：python3 lib/rules.py
"""
from __future__ import annotations

import json
import re
from urllib.parse import quote, urljoin

try:
    from lxml import html as lxml_html
    HAS_LXML = True
except Exception:  # pragma: no cover
    HAS_LXML = False

try:
    from lxml.cssselect import CSSSelector as _CSSSelector
    HAS_CSSSELECT = True
except Exception:  # pragma: no cover
    _CSSSelector = None
    HAS_CSSSELECT = False


# ---------------------------------------------------------------- URL 处理

OPT_SPLIT_RE = re.compile(r',\s*(\{.*\})\s*$', re.S)


def split_options(search_url: str):
    """拆出 Legado 的 `url,{"method":"POST",...}` 尾缀选项。"""
    if not search_url:
        return "", {}
    m = OPT_SPLIT_RE.search(search_url)
    if not m:
        return search_url.strip(), {}
    try:
        opts = json.loads(m.group(1))
        if not isinstance(opts, dict):
            return search_url.strip(), {}
    except Exception:
        return search_url.strip(), {}
    return search_url[: m.start()].strip(), opts


def render_url(template: str, key: str = "", page: int = 1,
               base_url: str = "", encode_key: bool = True) -> str:
    """把 `{{key}}` / `{{page}}` / `{{baseUrl}}` 换成真值，并补成绝对地址。

    含其余不可渲染的 `{{ }}` 模板时返回空串（上层据此判 dead，不误判成活）。
    """
    if not template or not isinstance(template, str):
        return ""
    out = template
    out = out.replace("{{baseUrl}}", base_url.rstrip("/"))
    out = out.replace("{{page}}", str(page))
    out = out.replace("{{key}}", quote(key, safe="") if encode_key else key)
    if "{{" in out:
        return ""
    if out.startswith("http://") or out.startswith("https://"):
        return out
    if not base_url:
        return out
    return urljoin(base_url.rstrip("/") + "/", out.lstrip("/"))


def absolutize(base_url: str, maybe_relative: str) -> str:
    """bookSourceUrl 可能不带协议，补成 https。"""
    u = (maybe_relative or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        return u
    if u.startswith("//"):
        return "https:" + u
    return "https://" + u.lstrip("/")


# ------------------------------------------------------- 不支持的规则形态

def _unsupported(rule: str) -> bool:
    low = rule.lower()
    return ("@js:" in low) or ("java." in low) or ("{{" in rule)


_VALUE_PARTS = {
    "text", "textnodes", "owntext", "html", "all", "href", "src", "content",
    "title", "value", "alt", "abs:href", "abs:src", "data-original",
}
_INDEX_SUFFIX = re.compile(r"!-?\d+$")


# -------------------------------------------------------- JSOUP -> CSS

def jsoup_to_css(rule: str) -> str | None:
    """把 Legado 的选择器规则翻成 CSS 选择器；翻不动返回 None。

    >>> jsoup_to_css('.col-md-6@dl')
    '.col-md-6 dl'
    >>> jsoup_to_css('class.grid@tag.tbody@tag.tr!0')
    '.grid tbody tr'
    """
    r = _INDEX_SUFFIX.sub("", rule.strip())
    if not r:
        return None
    parts = [p.strip() for p in r.split("@")]
    parts = [p for p in parts if p]
    if not parts:
        return None
    segs = []
    for p in parts:
        low = p.lower()
        if low in _VALUE_PARTS:
            break
        if low.startswith("class."):
            segs.append("." + p[6:])
        elif low.startswith("id."):
            segs.append("#" + p[3:])
        elif low.startswith("tag."):
            segs.append(p[4:])
        elif low.startswith("css."):
            segs.append(p[4:])
        elif low.startswith("children"):
            continue
        else:
            # 已经是 CSS 选择器：`.col-md-6`、`div.c_row`、`.sone`、`tbody`
            segs.append(p)
    if not segs:
        return None
    return " ".join(s for s in segs if s)


def _css_to_xpath_simple(css: str) -> str | None:
    """cssselect 缺席时的退化转换：只支持 tag / .class / #id 与后代组合。"""
    if any(ch in css for ch in ":[]()>"):
        return None
    steps = [s for s in css.split() if s]
    if not steps:
        return None
    parts = []
    for step in steps:
        m = re.fullmatch(r"([a-zA-Z][a-zA-Z0-9]*)?((?:[.#][\w\-]+)*)", step)
        if not m:
            return None
        tag = m.group(1) or "*"
        conds = ""
        for kind, name in re.findall(r"([.#])([\w\-]+)", m.group(2)):
            if kind == ".":
                conds += ("[contains(concat(' ',normalize-space(@class),' '),' %s ')]" % name)
            else:
                conds += "[@id=%s]" % json.dumps(name)
        parts.append(tag + conds)
    return "//" + "/descendant::".join(parts)


def css_count(css: str, doc):
    """用 CSS 选择器数节点。返回 int，判不了返回 None。"""
    if HAS_CSSSELECT:
        try:
            return len(_CSSSelector(css)(doc))
        except Exception:
            pass
    xp = _css_to_xpath_simple(css)
    if not xp:
        return None
    try:
        return len(doc.xpath(xp))
    except Exception:
        return None


# -------------------------------------------------------------- JSONPath

def jsonpath_count(rule: str, obj):
    """支持 `$.a.b`、`$.a[*]`、`$.a.b.*`、`$..key`，其余返回 None。"""
    r = rule.strip()
    if not r.startswith("$"):
        return None
    if "[?(" in r or "@" in r or "length()" in r:
        return None

    if r.startswith("$.."):
        target = r[3:].split(".")[0].split("[")[0]
        if not target:
            return None

        def walk(node):
            hits = []
            if isinstance(node, dict):
                for k, v in node.items():
                    if k == target:
                        hits.append(v)
                    hits.extend(walk(v))
            elif isinstance(node, list):
                for v in node:
                    hits.extend(walk(v))
            return hits

        found = walk(obj)
        if not found:
            return 0
        return sum(len(f) if isinstance(f, list) else 1 for f in found)

    cur = [obj]
    for seg in [s for s in r[1:].split(".") if s]:
        nxt = []
        if seg in ("*", "[*]"):
            for node in cur:
                if isinstance(node, list):
                    nxt.extend(node)
                elif isinstance(node, dict):
                    nxt.extend(node.values())
        elif seg.endswith("[*]"):
            name = seg[:-3]
            for node in cur:
                if isinstance(node, dict):
                    v = node.get(name)
                    if isinstance(v, list):
                        nxt.extend(v)
                    elif v is not None:
                        nxt.append(v)
        else:
            for node in cur:
                if isinstance(node, dict):
                    if seg in node:
                        nxt.append(node[seg])
                elif isinstance(node, list):
                    try:
                        nxt.append(node[int(seg)])
                    except Exception:
                        pass
        cur = nxt
        if not cur:
            return 0
    if not cur:
        return 0
    if len(cur) == 1:
        v = cur[0]
        if isinstance(v, (list, dict)):
            return len(v)
        return 1
    return len(cur)


# ---------------------------------------------------------------- 主入口

def extract_count(rule: str, body: str | bytes, base_url: str = "") -> int | None:
    """按规则数「列表项个数」。None = 本引擎判不了。"""
    if not body:
        return None
    if not rule or not rule.strip():
        return 0
    rule = _INDEX_SUFFIX.sub("", rule.strip())
    if _unsupported(rule):
        return None
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    stripped = text.lstrip()

    # 1) JSONPath
    if rule.startswith("$"):
        try:
            obj = json.loads(stripped)
        except Exception:
            return None  # 规则要 JSON、响应不是 JSON —— 判不了，不下死手
        return jsonpath_count(rule, obj)

    if not HAS_LXML:
        return None

    # 2) XPath
    if rule.startswith(("//", ".(", "/html", "id(")):
        try:
            return len(lxml_html.fromstring(text).xpath(rule))
        except Exception:
            return None

    # 3) JSOUP / CSS
    css = jsoup_to_css(rule)
    if not css:
        return None
    try:
        doc = lxml_html.fromstring(text)
    except Exception:
        return None
    return css_count(css, doc)


if __name__ == "__main__":
    html_body = '''<html><body>
      <div class="col-md-6"><dl><dt>一</dt></dl></div>
      <div class="col-md-6"><dl><dt>二</dt></dl></div>
      <table class="grid"><tbody><tr><td>a</td></tr><tr><td>b</td></tr><tr><td>c</td></tr></tbody></table>
      <ul class="txt-list-row5"><li>头</li><li>甲</li><li>乙</li></ul>
    </body></html>'''
    json_body = '{"data":{"list":[{"n":1},{"n":2},{"n":3}],"total":3}}'

    cases = [
        (".col-md-6@dl", html_body, 2),
        ("class.grid@tag.tbody@tag.tr!0", html_body, 3),
        ("tbody@tr!0", html_body, 3),
        ("class.txt-list-row5@li:not(:first-child)", html_body, 2),
        (".col-md-6 dl", html_body, 2),
        ("//div[@class='col-md-6']", html_body, 2),
        ("$.data.list", json_body, 3),
        ("$.data.list[*]", json_body, 3),
        ("$.data[*]", json_body, 2),
        ("$..n", json_body, 3),
        ("class.x@js:result", html_body, None),
        ("$.data.list", html_body, None),
    ]
    ok = True
    for rule, body, want in cases:
        got = extract_count(rule, body)
        if got != want:
            ok = False
        print(f"{'OK ' if got == want else 'BAD'} {rule:38s} -> {got!s:6s} (want {want})")

    print("\ncssselect:", HAS_CSSSELECT, "| lxml:", HAS_LXML)
    print("split_options:", split_options('/s?q={{key}}'))
    print("render_url   :", render_url('/s?q={{key}}&p={{page}}', key="剑 来", page=2,
                                       base_url="https://a.com"))
    print("ALL PASS" if ok else "HAS FAILURE")
