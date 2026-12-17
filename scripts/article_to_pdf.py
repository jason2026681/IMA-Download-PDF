#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号文章正文 -> 排版 HTML -> PDF。

ima 里的公众号文章（media_type=6）存的是网页快照，导出的是带 <h>/<p>/<image> 的类 XML
片段，不是真正的排版文件。本模块把它重建为可打印的 HTML，再调 Chrome/Edge 无头打印成 PDF。

关键处理（都是在真实文章上踩出来的）：
  1. 快照的 id 属性里藏着结构线索：`#activity-name` 是标题、`#js_name` 是作者、
     `* > h3:` 是小标题、`* > li:` 是列表项、`* > center:` 是图注 —— 据此还原层级。
  2. 原文的表格在公众号里是图片，但 <image> 的 alt 里保留了 <table> 结构，
     据此重建为真表格（PDF 里的文字可选中、可搜索、可复制）。
  3. 公式同样是图片，alt 里是 $$...$$ 的 LaTeX，提取后转成可读 HTML。
  4. 图床带防盗链，必须带 UA/Referer 下载到本地，否则 PDF 里是破图。
  5. 配图限高可显著减少分页留白（纯 CSS 无法自适应"剩余空间"）。

CLI 用法（不依赖 ima 接口，便于单独验证）：
    python article_to_pdf.py --in article.xml --out article.pdf [--keep-html]
"""
import argparse
import html as htmllib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

# ima media_type：公众号文章
ARTICLE_MEDIA_TYPE = 6

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

GREEK = {
    r"\Omega": "Ω", r"\mu": "μ", r"\times": "×", r"\approx": "≈",
    r"\le": "≤", r"\ge": "≥", r"\lt": "&lt;", r"\gt": "&gt;",
    r"\cdot": "·", r"\pm": "±", r"\div": "÷", r"\infty": "∞",
}


class ArticlePdfError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# LaTeX -> HTML（只覆盖公众号文章里真实出现的简单记号）
# --------------------------------------------------------------------------

def _match_brace(s, i):
    depth = 0
    for j in range(i, len(s)):
        if s[j] == "{":
            depth += 1
        elif s[j] == "}":
            depth -= 1
            if depth == 0:
                return j
    return len(s) - 1


def _frac_to_text(s):
    while "\\frac" in s:
        i = s.index("\\frac")
        try:
            j = s.index("{", i + 5)
        except ValueError:
            break
        a_end = _match_brace(s, j)
        a = s[j + 1:a_end]
        b = a_end + 1
        while b < len(s) and s[b] in " \t":
            b += 1
        if b >= len(s) or s[b] != "{":
            break
        b_end = _match_brace(s, b)
        b_val = s[b + 1:b_end]
        s = s[:i] + "(" + a + ") / (" + b_val + ")" + s[b_end + 1:]
    return s


def latex_to_html(tex):
    s = tex.strip()
    s = re.sub(r"\\text\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\mathrm\{([^{}]*)\}", r"\1", s)
    s = _frac_to_text(s)
    for k, v in GREEK.items():
        s = s.replace(k, v)
    for _ in range(3):
        s = re.sub(r"_\{([^{}]*)\}", r"<sub>\1</sub>", s)
        s = re.sub(r"\^\{([^{}]*)\}", r"<sup>\1</sup>", s)
    s = re.sub(r"_([A-Za-z0-9])", r"<sub>\1</sub>", s)
    s = re.sub(r"\^([A-Za-z0-9])", r"<sup>\1</sup>", s)
    s = s.replace("\\\\", "<br>").replace("\\", "")
    return s.strip()


# --------------------------------------------------------------------------
# 快照解析
# --------------------------------------------------------------------------

ELEM_RE = re.compile(r"<(\w+)([^>]*?)(?:/>|>(.*?)</\1\s*>)", re.S)
ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*"([^"]*)"', re.S)
TAG_RE = re.compile(r"<[^>]+>")
CAPTION_NOISE = re.compile(r"^\s*(公众号|公众号·.*|\s*)$")


def _attrs(raw):
    return {k.lower(): htmllib.unescape(v) for k, v in ATTR_RE.findall(raw)}


def _plain(s):
    s = TAG_RE.sub("\n", s)
    s = htmllib.unescape(s)
    s = re.sub(r"[ \t\u00a0]+", " ", s)
    return "\n".join(ln.strip() for ln in s.splitlines() if ln.strip())


def _heading_level(text, elem_id=""):
    if "activity-name" in elem_id:
        return 0
    if "h1:" in elem_id:
        return 1
    if "h3:" in elem_id or re.match(r"^\d+\.\d+", text):
        return 3
    if re.match(r"^\d{2}[\s、.]", text) or re.match(r"^[一二三四五六七八九十]+、", text):
        return 2
    return 2


def _cell_html(text):
    """表格单元格：去掉行内公式的 $ 定界符后再按 LaTeX 转。"""
    return latex_to_html(text.replace("$", ""))


def _table_from_alt(alt):
    """alt 里若含 <table> 结构，解析成 (表头列表, 行列表) 。"""
    if "<table" not in alt.lower():
        return None
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", alt, re.S | re.I)
    if not rows:
        return None
    out = []
    for r in rows:
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S | re.I)
        out.append([_plain(c) for c in cells])
    if len(out) < 2:
        return None
    return out[0], out[1:]


def _strip_containers(content):
    """去掉纯容器层，避免整段被一次匹配吃掉（body/section/center 在快照里无结构语义）。"""
    c = re.sub(r"<\?xml.*?\?>", "", content, flags=re.S | re.I)
    c = re.sub(r"</?(body|html|head|meta|center)[^>]*>", "", c, flags=re.I)
    # <section> 是微信排版用的包裹层；仅当它不含子元素时才有文本意义
    c = re.sub(r"</?section[^>]*>", "\n", c, flags=re.I)
    return c


def _looks_like_xml(body):
    """是否带成对的 <p>/<h>/<section> 结构（决定走 XML 解析还是文本解析）。"""
    return bool(re.search(r"<(p|h|section)\b[^>]*>.+?</\1\s*>", body, re.S | re.I))


HTML_IMG_RE = re.compile(r"<(image|img)\b([^>]*?)/?>", re.I)
MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)")

BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
CODE_RE = re.compile(r"`([^`]+)`")


def _inline_md(text):
    """纯文本/Markdown 段落里的行内标记 -> HTML（先转义再替换）。"""
    t = htmllib.escape(text)
    t = BOLD_RE.sub(r"<strong>\1</strong>", t)
    t = CODE_RE.sub(r"<code>\1</code>", t)
    return t


def _parse_text_snapshot(content):
    """兜底：正文是 Markdown / 纯文本（标题用 # 标注、图片用 <img> 或 ![]()）。

    这类文章在 ima 里没有 <p>/<h> 结构，按 XML 解析会一个块都取不到。
    """
    meta = {"title": "", "author": "", "time": "", "place": ""}
    blocks = []
    table_buf = []

    def flush_table():
        if len(table_buf) >= 2:
            rows = []
            for r in table_buf:
                cells = [c.strip() for c in r.strip().strip("|").split("|")]
                if cells and all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    continue
                rows.append([htmllib.unescape(c) for c in cells])
            if rows:
                blocks.append(("table", (rows[0], rows[1:])))
        table_buf.clear()

    # 把页面里的 <img> 抽成独立 token，其余按行解析
    tokens, pos = [], 0
    for m in HTML_IMG_RE.finditer(content):
        tokens.append(("text", content[pos:m.start()]))
        attr = _attrs(m.group(2) or "")
        tokens.append(("img", {"src": attr.get("src", ""), "alt": attr.get("alt", "")}))
        pos = m.end()
    tokens.append(("text", content[pos:]))

    for kind, payload in tokens:
        if kind == "img":
            if payload["src"] or re.search(r"\$\$.+?\$\$", payload["alt"], re.S):
                blocks.append(("img", payload))
            continue

        for raw in payload.splitlines():
            s = raw.strip()
            if not s:
                flush_table()
                continue
            if re.fullmatch(r"-{3,}|\*{3,}|```.*", s):
                flush_table()
                continue
            if s.startswith("|") and s.count("|") >= 2:
                table_buf.append(s)
                continue
            flush_table()

            m = re.match(r"^(#{1,6})\s+(.+)$", s)
            if m:
                lvl, txt = len(m.group(1)), m.group(2).strip()
                if lvl == 1 and not meta["title"]:
                    meta["title"] = txt
                    continue
                blocks.append(("h2" if lvl <= 2 else "h3", txt))
                continue

            mi = MD_IMG_RE.search(s)
            if mi and s.startswith("!["):
                blocks.append(("img", {"src": mi.group(2), "alt": mi.group(1)}))
                continue

            if re.match(r"^公众号", s):          # 文末水印行
                continue
            if re.fullmatch(r"图\s*[0-9一二三四五六七八九十]+", s):
                blocks.append(("cap", s))
                continue
            if re.match(r"^([-*+]|\d+[.、)])\s+", s):
                blocks.append(("li", re.sub(r"^([-*+]|\d+[.、)])\s+", "", s)))
                continue
            blocks.append(("p", s))
        flush_table()

    return meta, blocks


def parse_snapshot(content):
    """把正文解析成块序列。块: (kind, payload)。"""
    blocks = []
    meta = {"title": "", "author": "", "time": "", "place": ""}
    seen_title = False

    body = _strip_containers(content)
    if not _looks_like_xml(body):
        return _parse_text_snapshot(content)

    for m in ELEM_RE.finditer(body):
        tag = m.group(1).lower()
        attr = _attrs(m.group(2) or "")
        inner = m.group(3) or ""
        elem_id = attr.get("id", "")
        if tag in ("body", "xml", "?xml"):
            continue

        if tag == "image" or tag == "img":
            src = attr.get("src", "")
            alt = attr.get("alt", "")
            plain_alt = htmllib.unescape(alt)
            # 没有 src 但 alt 携带表格/公式时也要保留，否则会丢内容
            if src or "<table" in plain_alt.lower() or "$$" in plain_alt:
                blocks.append(("img", {"src": src, "alt": alt}))
            continue

        text = _plain(inner)
        if not text:
            continue

        # 形如「图二」「图 3」的短标题实际是图注
        if re.fullmatch(r"图\s*[0-9一二三四五六七八九十]+", text):
            blocks.append(("cap", text))
            continue

        if tag in ("h", "h1", "h2", "h3", "h4") or "h3:" in elem_id or "h2:" in elem_id:
            lvl = _heading_level(text, elem_id)
            if lvl == 0:
                if not seen_title:
                    meta["title"] = text
                    seen_title = True
                continue
            blocks.append((f"h{lvl}", text))
            continue

        if "js_name" in elem_id:
            meta["author"] = re.sub(r"^作者[:：]\s*", "", text)
            continue
        if "publish_time" in elem_id:
            meta["time"] = re.sub(r"^发布时间[:：]\s*", "", text)
            continue
        if "js_ip_wording" in elem_id:
            meta["place"] = re.sub(r"^发布地点[:：]\s*", "", text)
            continue
        if "author" in elem_id or "nickname" in elem_id:
            continue

        if "> li:" in elem_id or "li:" in elem_id:
            blocks.append(("li", text))
            continue
        if "center:" in elem_id or "caption" in elem_id:
            blocks.append(("cap", text))
            continue

        blocks.append(("p", text))

    return meta, blocks


# --------------------------------------------------------------------------
# 图片下载
# --------------------------------------------------------------------------

def download_image(url, dest_dir, idx, referer="https://mp.weixin.qq.com/"):
    os.makedirs(dest_dir, exist_ok=True)
    ext = ".png"
    m = re.search(r"wx_fmt=(\w+)", url)
    if m:
        e = m.group(1).lower()
        ext = "." + ("jpg" if e in ("jpeg", "jpg") else e)
    name = "img%02d%s" % (idx, ext if ext in (".png", ".jpg", ".gif", ".webp", ".jpeg") else ".png")
    path = os.path.join(dest_dir, name)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=45) as r:
        data = r.read()
    if len(data) < 512:
        raise ValueError("image too small (%d bytes)" % len(data))
    with open(path, "wb") as f:
        f.write(data)
    return path


# --------------------------------------------------------------------------
# HTML 渲染
# --------------------------------------------------------------------------

CSS = """
@page { size: A4; margin: 15mm 15mm 14mm 15mm; }
* { box-sizing: border-box; }
body {
  font-family: "Microsoft YaHei", "微软雅黑", "PingFang SC", "Source Han Sans SC",
               "Noto Sans CJK SC", "WenQuanYi Zen Hei", sans-serif;
  font-size: 10.5pt; line-height: 1.62; color: #1f2328; margin: 0;
  -webkit-print-color-adjust: exact;
}
.doc-head { border-left: 4px solid #2f6fdb; padding: 2px 0 2px 12px; margin: 0 0 16px; }
h1.doc-title { font-size: 19pt; line-height: 1.35; margin: 0 0 7px; color: #10305c; font-weight: 700; }
.doc-meta { font-size: 9pt; color: #6b7280; line-height: 1.7; }
h2 { font-size: 13.5pt; color: #10305c; margin: 18px 0 9px; padding-bottom: 5px;
     border-bottom: 1px solid #d8e2f0; font-weight: 700; page-break-after: avoid; }
h3 { font-size: 11.6pt; color: #1d4c8f; margin: 13px 0 7px; font-weight: 700; page-break-after: avoid; }
p { margin: 7px 0; text-align: justify; }
ul { margin: 7px 0 7px 6px; padding-left: 18px; }
li { margin: 4px 0; text-align: justify; }
strong { color: #0f3057; }
table { border-collapse: collapse; width: 100%; margin: 10px 0; font-size: 9.3pt; page-break-inside: avoid; }
th, td { border: 1px solid #c8d4e4; padding: 5px 8px; text-align: left; }
th { background: #eaf1fa; font-weight: 700; color: #10305c; }
tr:nth-child(even) td { background: #fafbfd; }
img { max-width: 100%; max-height: 72mm; width: auto; height: auto;
      display: block; margin: 8px auto 3px; border: 1px solid #e3e8ef;
      border-radius: 3px; page-break-inside: avoid; }
.cap { text-align: center; color: #6b7280; font-size: 9.4pt; margin: 2px 0 10px; }
.math { font-family: "Cambria Math", "Times New Roman", Georgia, serif; font-style: italic; white-space: nowrap; }
.math.block { display: block; text-align: center; font-size: 11.5pt; margin: 10px 0; white-space: normal; }
.math sub, .math sup { font-style: normal; font-size: 72%; }
.note { font-size: 8.6pt; color: #9aa4b2; margin-top: 18px; border-top: 1px solid #dde4ee; padding-top: 6px; }
"""

HTML_TPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><base href="{base}">
<title>{title}</title><style>{css}</style></head><body>
{body}
</body></html>"""


def render_html(meta, blocks, asset_dir, base_href, title_fallback="", image_stats=None):
    """块序列 -> 完整 HTML 字符串。"""
    image_stats = image_stats if image_stats is not None else {"ok": 0, "fail": 0}
    title = meta.get("title") or title_fallback or "公众号文章"
    parts = []
    meta_line = " · ".join(x for x in (meta.get("author"), meta.get("time"), meta.get("place")) if x)
    parts.append('<div class="doc-head"><h1 class="doc-title">%s</h1>%s</div>' % (
        htmllib.escape(title),
        '<div class="doc-meta">%s</div>' % htmllib.escape(meta_line) if meta_line else ""))

    pending_img = None
    li_buf = []
    img_idx = 0

    def flush_li():
        if li_buf:
            parts.append("<ul>%s</ul>" % "".join("<li>%s</li>" % x for x in li_buf))
            li_buf.clear()

    for kind, payload in blocks:
        if kind != "li":
            flush_li()

        if kind in ("h2", "h3"):
            parts.append("<%s>%s</%s>" % (kind, htmllib.escape(payload), kind))

        elif kind == "p":
            parts.append("<p>%s</p>" % _inline_md(payload))

        elif kind == "li":
            li_buf.append(_inline_md(payload))

        elif kind == "table":
            head, rows = payload
            th = "".join("<th>%s</th>" % _cell_html(c) for c in head)
            trs = "".join(
                "<tr>%s</tr>" % "".join("<td>%s</td>" % _cell_html(c) for c in r)
                for r in rows)
            parts.append("<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (th, trs))

        elif kind == "cap":
            if CAPTION_NOISE.match(payload):
                continue
            parts.append('<div class="cap">%s</div>' % htmllib.escape(payload))

        elif kind == "img":
            alt = payload.get("alt", "")
            src = payload.get("src", "")

            table = _table_from_alt(htmllib.unescape(alt))
            if table:
                head, rows = table
                th = "".join("<th>%s</th>" % _cell_html(c) for c in head)
                trs = "".join(
                    "<tr>%s</tr>" % "".join("<td>%s</td>" % _cell_html(c) for c in r)
                    for r in rows)
                parts.append("<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (th, trs))
                continue

            if re.search(r"\$\$.+?\$\$", alt, re.S):
                for f in re.findall(r"\$\$(.+?)\$\$", alt, re.S):
                    parts.append('<div class="math block">%s</div>' % latex_to_html(f))
                continue

            img_idx += 1
            try:
                path = download_image(src, asset_dir, img_idx)
                rel = os.path.relpath(path, asset_dir).replace(os.sep, "/")
                parts.append('<img src="%s" alt="">' % rel)
                image_stats["ok"] += 1
            except Exception as e:
                image_stats["fail"] += 1
                print("[WARN] 配图下载失败 %s: %s" % (src[:70], e), file=sys.stderr)

    flush_li()
    parts.append('<div class="note">本文由 ima 知识库导出并重排，原文为公众号文章。</div>')
    body = "\n".join(parts)
    return HTML_TPL.format(css=CSS, base=base_href, title=htmllib.escape(title), body=body)


# --------------------------------------------------------------------------
# HTML -> PDF
# --------------------------------------------------------------------------

def find_browser():
    cands = []
    if sys.platform.startswith("win"):
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if not base:
                continue
            cands += [
                os.path.join(base, r"Google\Chrome\Application\chrome.exe"),
                os.path.join(base, r"Microsoft\Edge\Application\msedge.exe"),
            ]
    elif sys.platform == "darwin":
        cands += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        for n in ("google-chrome", "google-chrome-stable", "chromium",
                  "chromium-browser", "microsoft-edge"):
            p = shutil.which(n)
            if p:
                cands.append(p)
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


def html_to_pdf(html_path, pdf_path):
    """返回使用的引擎名；失败抛 ArticlePdfError。"""
    if os.path.exists(pdf_path):
        os.remove(pdf_path)          # 避免把陈旧文件误判为成功

    exe = find_browser()
    if exe:
        url = "file:///" + os.path.abspath(html_path).replace("\\", "/")
        cmd = [exe, "--headless=new", "--disable-gpu", "--no-sandbox",
               "--no-pdf-header-footer", "--print-to-pdf-no-header",
               "--virtual-time-budget=8000",
               "--print-to-pdf=" + os.path.abspath(pdf_path), url]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 5000:
            return os.path.basename(exe)
        print("[WARN] 浏览器打印失败 rc=%s %s" % (proc.returncode, (proc.stderr or "")[:300]),
              file=sys.stderr)

    try:
        from weasyprint import HTML          # 备选引擎
        HTML(filename=html_path).write_pdf(pdf_path)
        if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 5000:
            return "weasyprint"
    except Exception as e:
        print("[WARN] weasyprint 不可用: %s" % e, file=sys.stderr)

    raise ArticlePdfError("找不到可用的 HTML->PDF 引擎（需 Chrome/Edge 或 weasyprint）")


# --------------------------------------------------------------------------
# 对外主函数
# --------------------------------------------------------------------------

def article_to_pdf(content, out_pdf, title_fallback="", workdir=None, keep_html=False):
    """公众号快照文本 -> PDF。返回统计 dict。"""
    if not content or not content.strip():
        raise ArticlePdfError("正文为空")

    tmp = workdir or tempfile.mkdtemp(prefix="ima_article_")
    asset_dir = os.path.join(tmp, "images")
    os.makedirs(asset_dir, exist_ok=True)

    meta, blocks = parse_snapshot(content)
    if not blocks:
        raise ArticlePdfError("未能从快照中解析出正文块")

    base = "file:///" + os.path.abspath(asset_dir).replace("\\", "/") + "/"
    stats = {"ok": 0, "fail": 0}
    html_str = render_html(meta, blocks, asset_dir, base, title_fallback, stats)

    html_path = os.path.join(tmp, os.path.splitext(os.path.basename(out_pdf))[0] + ".html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_str)

    engine = html_to_pdf(html_path, out_pdf)

    if keep_html:
        try:
            shutil.copy(html_path, os.path.splitext(out_pdf)[0] + ".html")
        except Exception:
            pass
    elif not workdir:
        shutil.rmtree(tmp, ignore_errors=True)

    return {
        "pdf": out_pdf,
        "engine": engine,
        "images_ok": stats["ok"],
        "images_fail": stats["fail"],
        "title": meta.get("title") or title_fallback,
        "blocks": len(blocks),
    }


def main():
    ap = argparse.ArgumentParser(description="公众号文章快照 -> PDF")
    ap.add_argument("--in", dest="inp", required=True, help="快照文本文件（选出的 XML/HTML）")
    ap.add_argument("--out", dest="out", required=True, help="输出 PDF 路径")
    ap.add_argument("--title", default="", help="标题兜底（快照里没有时使用）")
    ap.add_argument("--keep-html", action="store_true", help="保留中间 HTML，便于排查排版")
    a = ap.parse_args()
    with open(a.inp, encoding="utf-8") as f:
        content = f.read()
    try:
        info = article_to_pdf(content, a.out, a.title, keep_html=a.keep_html)
    except ArticlePdfError as e:
        print("[FAIL] %s" % e, file=sys.stderr)
        sys.exit(1)
    print("[OK] %s | 引擎=%s | 配图 %d 成功 / %d 失败 | 块数 %d"
          % (info["pdf"], info["engine"], info["images_ok"], info["images_fail"], info["blocks"]))


if __name__ == "__main__":
    main()
