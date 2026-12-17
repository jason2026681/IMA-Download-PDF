#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号文章 -> PDF（走原文页重建）。

链路:
    get_media_info(media_id) -> mp.weixin.qq.com 原文链接
    -> 带 UA 抓原始 HTML
    -> 提取 #js_content 正文 / #activity-name 标题 / #js_name 作者 / var ct 时间
    -> 配图带 Referer 本地化（mmbiz.qpic.cn 有防盗链）
    -> 注入打印 CSS，Chrome/Edge 无头 --print-to-pdf

为什么不导出快照: ima 里公众号条目存的是网页快照，缺图严重（实测多篇 <image> 为 0），
且要靠 id 属性猜结构。原文页保真度更高：真实版式 + 全量配图。

快照解析（article_to_pdf.py）保留为兜底：它能把表格/公式从 alt 里重建成可选中的
真表格/真文字，遇到原文页取不到时仍可用。

单独调试:
    python wechat_article.py --media-id <media_id> --out /tmp/a.pdf
    python wechat_article.py --url https://mp.weixin.qq.com/s/xxxx --out /tmp/a.pdf
"""
import argparse
import hashlib
import html as htmllib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from article_to_pdf import CSS, find_browser          # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 正文兜底样式：覆盖微信原样式里的宽度/字号限制，保证 A4 排版整齐
EXTRA_CSS = """
body { width: auto !important; margin: 0 !important; padding: 0 !important;
       font-family: "Microsoft YaHei","微软雅黑","PingFang SC",sans-serif !important;
       font-size: 10.8pt !important; line-height: 1.72 !important; color: #1f2328 !important;
       -webkit-print-color-adjust: exact; }
#js_content, .rich_media_content { width: auto !important; max-width: 100% !important;
       overflow: visible !important; font-size: 10.8pt !important; line-height: 1.72 !important;
       color: #1f2328 !important; }
#js_content p, #js_content section, #js_content span, #js_content div {
       font-size: 10.8pt !important; line-height: 1.72 !important; color: #1f2328 !important; }
#js_content img, #js_content .js_img_loading { max-width: 100% !important; height: auto !important;
       display: block; margin: 9px auto 4px; }
#js_content table { border-collapse: collapse; width: 100%; margin: 10px 0; font-size: 9.3pt; }
#js_content th, #js_content td { border: 1px solid #c8d4e4; padding: 5px 8px; }
#js_content h1, #js_content h2, #js_content h3 { page-break-after: avoid; }
#js_content blockquote { margin: 10px 0; padding: 8px 12px; background: #f6f8fb;
       border-left: 3px solid #2f6fdb; color: #3d4653; }
img { page-break-inside: avoid; }
"""


class WechatArticleError(RuntimeError):
    """原文页链路失败（正文为空 / 打印失败 / 无原文链接）。调用方据此回退。"""


# --------------------------------------------------------------------------
# ima 接口
# --------------------------------------------------------------------------

def _api(endpoint, body):
    """延迟导入 export_kb_batch，避免它与本模块循环导入。"""
    import export_kb_batch as E
    return E.call_api(endpoint, body)


def get_article_url(media_id):
    """取公众号原文链接。返回 (url, err)。"""
    resp = _api("get_media_info", {"media_id": media_id})
    if resp.get("code") != 0:
        return None, resp.get("msg", "get_media_info failed")
    info = (resp.get("data") or {}).get("url_info") or {}
    url = info.get("url") or ""
    if not url:
        return None, "get_media_info 未返回 url_info"
    return url, ""


# --------------------------------------------------------------------------
# 抓取与解析
# --------------------------------------------------------------------------

def fetch_html(url, retries=3):
    """带 UA 抓原文。微信偶发限流/验证页，重试即可恢复。"""
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "zh-CN,zh;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=45) as r:
                raw = r.read()
            for enc in ("utf-8", "gb18030"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", "replace")
        except Exception as e:                       # noqa: BLE001
            last = e
            if i < retries - 1:
                time.sleep(2 * (i + 1))
    raise WechatArticleError("抓取原文失败: %s" % last)


def _extract_div(html, marker):
    """取 marker 所在 div 的 inner HTML。必须做 div 配对扫描，
    因为正文里嵌套大量 div，用正则截取会提前断开。"""
    i = html.find(marker)
    if i < 0:
        return None
    start = html.find(">", i)
    if start < 0:
        return None
    pos = start + 1
    depth = 1
    pat = re.compile(r"<(/?)div\b", re.I)
    while depth > 0:
        m = pat.search(html, pos)
        if not m:
            return html[start + 1:]
        if m.group(1):
            depth -= 1
            if depth == 0:
                return html[start + 1:m.start()]
        else:
            depth += 1
        pos = m.end()
    return html[start + 1:]


def _text_of(html, pid):
    m = re.search(r'id="%s"[^>]*>(.*?)</' % pid, html, re.S)
    if not m:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip()


def extract(html):
    """-> {title, author, date, body, styles}"""
    title = _text_of(html, "activity-name")
    if not title:
        m = re.search(r'property="og:title"\s+content="([^"]*)"', html)
        title = htmllib.unescape(m.group(1)) if m else ""
    author = _text_of(html, "js_name")
    body = _extract_div(html, 'id="js_content"')

    date = ""
    for pat in (r'var\s+ct\s*=\s*"(\d{10})"', r'"publish_time"\s*:\s*"([^"]+)"',
                r'id="publish_time"[^>]*>([^<]*)<'):
        m = re.search(pat, html)
        if m:
            v = m.group(1).strip()
            date = time.strftime("%Y-%m-%d", time.localtime(int(v))) if v.isdigit() else v
            if date:
                break

    styles = "".join(
        m.group(0) for m in re.finditer(r"<style[^>]*>.*?</style>", html, re.S)
        if len(m.group(0)) < 40000
    )
    return {"title": title, "author": author, "date": date, "body": body, "styles": styles}


def text_len(body):
    """正文纯文本长度，用于识别纯视频推送这类无正文页面。"""
    t = re.sub(r"<script.*?</script>", "", body or "", flags=re.S)
    t = re.sub(r"<style.*?</style>", "", t, flags=re.S)
    t = re.sub(r"<[^>]+>", " ", t)
    return len(re.sub(r"\s+", "", t))


# 付费文章的预览截断标记：正文到这儿就没了，后续内容在微信内付费解锁
PAYWALL_MARKERS = ("mp-pay-preview-filter", "js_pay_preview_filter", "pay_preview_filter")


def is_paywalled(html):
    """是否为付费文章（网页只给前几段预览）。"""
    return any(k in html for k in PAYWALL_MARKERS)


# --------------------------------------------------------------------------
# 配图本地化
# --------------------------------------------------------------------------

IMG_ATTR = re.compile(r"<img\b[^>]*>", re.I)


def _drop(tag):
    """取不到图的 img 标记为丢弃，渲染时 display:none，避免出现空图位。"""
    return re.sub(r"<img\b", '<img data-drop="1"', tag)


def localize_images(body, asset_dir):
    """mmbiz.qpic.cn 有防盗链，必须带 Referer 下载到本地，否则 PDF 里全是破图。
    返回 (new_body, {"ok": n, "fail": m})"""
    os.makedirs(asset_dir, exist_ok=True)
    stats = {"ok": 0, "fail": 0}
    idx = [0]

    def repl(m):
        tag = m.group(0)
        src = ""
        for attr in ("data-src", "src", "data-original"):
            mm = re.search(r'%s="([^"]+)"' % attr, tag)
            if mm and mm.group(1).startswith("http"):
                src = mm.group(1)
                break
        if not src:
            return _drop(tag)
        idx[0] += 1
        ext = ".png"
        me = re.search(r"wx_fmt=(\w+)", src)
        if me:
            e = me.group(1).lower()
            ext = ".jpg" if e in ("jpeg", "jpg") else "." + e
            if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
                ext = ".png"
        fname = "img%02d%s" % (idx[0], ext)
        fpath = os.path.join(asset_dir, fname)
        try:
            req = urllib.request.Request(src, headers={
                "User-Agent": UA, "Referer": "https://mp.weixin.qq.com/"})
            with urllib.request.urlopen(req, timeout=45) as r:
                data = r.read()
            if len(data) < 512:
                raise ValueError("image too small")
            with open(fpath, "wb") as f:
                f.write(data)
            stats["ok"] += 1
            alt = re.search(r'alt="([^"]*)"', tag)
            return '<img src="%s" alt="%s">' % (
                htmllib.escape(fname), htmllib.escape(alt.group(1) if alt else ""))
        except Exception:                            # noqa: BLE001
            stats["fail"] += 1
            return _drop(tag)

    return IMG_ATTR.sub(repl, body), stats


# --------------------------------------------------------------------------
# 渲染与打印
# --------------------------------------------------------------------------

def build_html(info, body, styles, base_href="", note=""):
    """base_href 必须指向图片目录 —— 漏了它 Chrome 按相对路径找不到图，静默丢图。"""
    meta_line = " · ".join(x for x in (info.get("author"), info.get("date")) if x)
    head = ('<div class="doc-head"><h1 class="doc-title">%s</h1>%s</div>'
            % (htmllib.escape(info.get("title") or "公众号文章"),
               '<div class="doc-meta">%s</div>' % htmllib.escape(meta_line) if meta_line else ""))
    note_html = ('<div class="note" style="color:#b45309;border-top-color:#fcd34d;">%s</div>'
                 % htmllib.escape(note)) if note else ""
    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><base href="%s"><title>%s</title>
<style>%s</style>
<style>%s</style>
<style>[data-drop="1"]{display:none !important}</style>
</head><body>
%s
%s
%s
<div class="note">本文由 ima 知识库导出，原文链接：%s</div>
</body></html>""" % (base_href, htmllib.escape(info.get("title") or "article"),
                    CSS, EXTRA_CSS + "\n" + styles, head, body, note_html,
                    htmllib.escape(info.get("url", "")))


def html_to_pdf(html_path, pdf_path):
    exe = find_browser()
    if not exe:
        raise WechatArticleError("未找到 Chrome/Edge，无法打印 PDF")
    if os.path.exists(pdf_path):
        os.remove(pdf_path)          # 避免把上一次的陈旧文件当成这次成功
    url = "file:///" + os.path.abspath(html_path).replace("\\", "/")
    proc = subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-sandbox",
                           "--no-pdf-header-footer", "--print-to-pdf-no-header",
                           "--virtual-time-budget=10000",
                           "--print-to-pdf=" + os.path.abspath(pdf_path), url],
                          capture_output=True, text=True, timeout=180)
    if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 5000:
        return os.path.getsize(pdf_path)
    raise WechatArticleError("打印失败 rc=%s %s" % (proc.returncode, (proc.stderr or "")[:200]))


def wechat_article_to_pdf(media_id, out_pdf, title_fallback="", workdir=None,
                          url=None, keep_html=False):
    """主链路。成功返回 {images_ok, images_fail, size, url, title, video_only}。"""
    if not url:
        url, err = get_article_url(media_id)
        if not url:
            raise WechatArticleError("取原文链接失败: %s" % err)

    html = fetch_html(url)
    info = extract(html)
    info["url"] = url
    if not info.get("title"):
        info["title"] = title_fallback
    body = info.get("body") or ""
    if len(body) < 200 or text_len(body) < 40:
        raise WechatArticleError("正文为空（可能是纯视频推送或已删除）")

    stem = os.path.splitext(os.path.basename(out_pdf))[0]
    work = workdir or os.path.join(os.path.dirname(os.path.abspath(out_pdf)), ".assets")
    safe = re.sub(r"[^A-Za-z0-9]+", "_", stem)[:30].strip("_") or "art"
    safe = "%s_%s" % (safe, hashlib.md5(stem.encode("utf-8")).hexdigest()[:6])
    os.makedirs(work, exist_ok=True)

    body, stats = localize_images(body, os.path.join(work, safe + "_assets"))
    paywalled = is_paywalled(html)
    note = ("本文为付费文章，网页仅提供预览部分，其余内容需在微信内付费阅读；"
            "此处按可见内容原样导出。") if paywalled else ""
    doc = build_html(info, body, info.get("styles", ""), base_href=safe + "_assets/", note=note)
    html_path = os.path.join(work, safe + ".html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(doc)

    size = html_to_pdf(html_path, out_pdf)
    if not keep_html:
        try:
            os.remove(html_path)
        except OSError:
            pass
    return {"images_ok": stats["ok"], "images_fail": stats["fail"],
            "size": size, "url": url, "title": info.get("title", ""),
            "paywalled": paywalled}


# --------------------------------------------------------------------------
# CLI（单独调试用）
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="公众号原文 -> PDF")
    ap.add_argument("--media-id", help="ima media_id（走 get_media_info 取链接）")
    ap.add_argument("--url", help="直接给 mp.weixin.qq.com 链接")
    ap.add_argument("--title", default="", help="标题兜底")
    ap.add_argument("--out", required=True, help="输出 PDF 路径")
    ap.add_argument("--keep-html", action="store_true", help="保留中间 HTML 便于查版式")
    a = ap.parse_args()
    if not a.media_id and not a.url:
        ap.error("需要 --media-id 或 --url")
    try:
        r = wechat_article_to_pdf(a.media_id or "", a.out, a.title, keep_html=a.keep_html,
                                  url=a.url)
    except WechatArticleError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps({"ok": True, "out": a.out, "size_kb": round(r["size"] / 1024),
                      "images_ok": r["images_ok"], "images_fail": r["images_fail"]},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
