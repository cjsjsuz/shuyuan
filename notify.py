#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把周报发到邮箱。零依赖，两种通道按环境变量自动选：

  RESEND    RESEND_KEY + MAIL_FROM + MAIL_TO
            走 https://api.resend.com/emails，发件域须在 Resend 验过（puluo.de5.net 已验）
  SMTP      SMTP_HOST + SMTP_PORT + SMTP_USER + SMTP_PASS + MAIL_TO
            直连 SMTP，Gmail 用应用专用密码

用法：
  python3 notify.py                 # 发 out/report.md 与 out/summary.json
  python3 notify.py --dry-run       # 只打印不发
"""
from __future__ import annotations

import argparse
import json
import os
import smtplib
import ssl
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, formatdate

HERE = os.path.dirname(os.path.abspath(__file__))


def env(*names, default=""):
    for n in names:
        v = os.environ.get(n)
        if v:
            return v.strip()
    return default


def read(path, fallback=""):
    p = path if os.path.isabs(path) else os.path.join(HERE, path)
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return fallback


def md_to_html(md: str) -> str:
    """够用的极简转换：标题、表格、列表、粗体、行内代码。"""
    import html as _h
    out, in_table, in_list = [], False, False
    for line in md.splitlines():
        s = line.rstrip()
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            tag = "th" if not in_table else "td"
            if not in_table:
                out.append('<table cellspacing="0" cellpadding="6" '
                           'style="border-collapse:collapse;font-size:13px">')
                in_table = True
            out.append("<tr>" + "".join(
                f'<{tag} style="border:1px solid #ddd">{_inline(c)}</{tag}>' for c in cells) + "</tr>")
            continue
        if in_table:
            out.append("</table>")
            in_table = False
        if s.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(s[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if s.startswith("#"):
            n = len(s) - len(s.lstrip("#"))
            out.append(f"<h{min(n + 1, 6)}>{_inline(s.lstrip('#').strip())}</h{min(n + 1, 6)}>")
        elif s:
            out.append(f"<p>{_inline(s)}</p>")
    if in_table:
        out.append("</table>")
    if in_list:
        out.append("</ul>")
    body = "\n".join(out)
    return ("<div style=\"font-family:-apple-system,'Noto Sans SC',sans-serif;"
            "max-width:760px;margin:0 auto;line-height:1.7;color:#222\">" + body + "</div>")


def _inline(t: str) -> str:
    import html as _h
    import re
    t = _h.escape(t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"`(.+?)`", r"<code style='background:#f3f3f3;padding:1px 4px'>\1</code>", t)
    return t


def build_message(subject: str, md: str, to: str, frm: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = frm
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(md)
    msg.add_alternative(md_to_html(md), subtype="html")
    return msg


def send_resend(key: str, frm: str, to: str, subject: str, md: str) -> tuple[bool, str]:
    payload = {"from": frm, "to": [x.strip() for x in to.split(",") if x.strip()],
               "subject": subject, "text": md, "html": md_to_html(md)}
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                 "User-Agent": "shuyuan-weekly/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return True, r.read().decode()[:200]
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read().decode()[:300]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def send_smtp(host: str, port: int, user: str, pwd: str, frm: str, to: str,
              subject: str, md: str) -> tuple[bool, str]:
    msg = build_message(subject, md, to, frm or user)
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=30, context=ctx) as s:
                s.login(user, pwd)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.ehlo()
                s.starttls(context=ctx)
                s.login(user, pwd)
                s.send_message(msg)
        return True, "smtp ok"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default="out/report.md")
    ap.add_argument("--summary", default="out/summary.json")
    ap.add_argument("--subject", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    report = read(a.report)
    if not report:
        print(f"没有 {a.report}，先跑 main.py", file=sys.stderr)
        return 2
    try:
        s = json.loads(read(a.summary, "{}"))
    except json.JSONDecodeError:
        s = {}

    subject = a.subject or (
        f"书源周报 {s.get('generated_at', '')[:10]}："
        f"活 {(s.get('status', {}).get('ok', 0) + s.get('status', {}).get('weak', 0))} 条 / "
        f"测 {s.get('checked', 0)} 条")

    to = env("MAIL_TO", "REPORT_TO")
    if not to:
        print("缺 MAIL_TO", file=sys.stderr)
        return 2

    lines = [report, "", "---", ""]
    if s:
        lines.append(f"链接：{env('REPORT_BASE_URL', default='')}".rstrip("："))
        lines.append("")
        lines.append(f"精品包 {s.get('best', 0)} 条，全量包 {s.get('live_exported', 0)} 条。")
    md = "\n".join(lines)

    if a.dry_run:
        print(f"To: {to}\nSubject: {subject}\n\n{md[:1200]}")
        return 0

    key = env("RESEND_KEY", "RESEND_API_KEY")
    frm = env("MAIL_FROM", default="书源周报 <report@puluo.de5.net>")
    if key:
        ok, info = send_resend(key, frm, to, subject, md)
        print(("RESEND ok: " if ok else "RESEND fail: ") + info)
        return 0 if ok else 1

    host = env("SMTP_HOST")
    if host:
        ok, info = send_smtp(host, int(env("SMTP_PORT", default="465")),
                             env("SMTP_USER"), env("SMTP_PASS"),
                             frm, to, subject, md)
        print(("SMTP ok: " if ok else "SMTP fail: ") + info)
        return 0 if ok else 1

    print("没有 RESEND_KEY 也没有 SMTP_HOST，邮件没发", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
