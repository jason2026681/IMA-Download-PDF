#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ima 知识库文件夹整包下载脚本 - 供「ima知识库文件批量下载」技能使用。

子命令:
    find      按名称搜索知识库（自己的 / 广场公开的），输出 JSON
    join      加入知识库（公开分享链接场景导出前必须）
    download  一键下载指定文件夹（含所有子文件夹）的全部文件并打包 zip

用法示例:
    # 1. 定位知识库（自己的）
    python3 export_kb_batch.py find --query "图形化编程素材"
    # 1b. 定位知识库（公开分享的，从链接提取 shareId 作为关键词）
    python3 export_kb_batch.py find --query "<shareId>" --square
    # 2. 加入知识库（公开分享链接场景必须）
    python3 export_kb_batch.py join --kb-id <kb_id>
    # 3. 一键下载文件夹
    python3 export_kb_batch.py download --kb-id <kb_id> --kb-name "图形化编程素材" \
        --folder "新版scratch3.0编程素材"

download 可选参数:
    --folder-id   直接指定文件夹 media_id（跳过按名称搜索，更稳妥）
    --out         输出目录（默认 /sandbox/workspace/downloads/<文件夹名>）
    --no-zip      只下载不打包
    --keep-empty  保留空文件夹结构

行为:
    - 递归下载文件夹（含所有子文件夹）的全部文件，保持层级结构
    - 下载前先统计文件总数，打印"共 N 个文件，即将下载"后直接开始（不等待确认）
    - 断点续跑：manifest 记录 media_id -> 本地路径，已存在且非空的文件自动跳过
    - 限流自动重试：指数退避，最多 10 次
    - 默认打包 zip；超过 500MB 自动分卷（需要系统 zip 命令）
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
ARTICLE_PDF_IMPORT_ERR = ""
try:
    from article_to_pdf import (
        ARTICLE_MEDIA_TYPE, ArticlePdfError, article_to_pdf as _article_to_pdf,
    )
    ARTICLE_PDF_AVAILABLE = True
except Exception as _e:                       # 模块缺失时退化为原格式导出
    ARTICLE_MEDIA_TYPE = 6
    ARTICLE_PDF_IMPORT_ERR = str(_e)
    ARTICLE_PDF_AVAILABLE = False

    class ArticlePdfError(RuntimeError):
        pass

# 公众号原文页链路（首选）。导入失败时退回快照解析，再退回原格式导出。
WECHAT_IMPORT_ERR = ""
try:
    from wechat_article import (
        WechatArticleError, fetch_html as _wa_fetch_html,
        get_article_url as _wa_get_url, wechat_article_to_pdf as _wechat_to_pdf,
    )
    WECHAT_AVAILABLE = True
except Exception as _e:                       # noqa: BLE001
    WECHAT_IMPORT_ERR = str(_e)
    WECHAT_AVAILABLE = False

    class WechatArticleError(RuntimeError):
        pass

API_BASE = os.environ.get("IMA_OPENAPI_DOMAIN", "https://ima.qq.com").rstrip("/") + "/openapi/wiki/v1"

# media_type -> 扩展名（拿不准的类型留给文件名推断）
EXT_BY_TYPE = {
    1: ".pdf", 2: ".html", 3: ".docx", 4: ".pptx", 5: ".xlsx",
    6: ".html",                                  # 公众号文章：原格式导出时通常是 html
    7: ".md", 11: ".md", 13: ".txt", 20: ".html", 21: ".epub", 14: ".xmind",
}
KNOWN_EXTS = [
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".md",
    ".txt", ".html", ".htm", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg",
    ".mp4", ".mov", ".avi", ".mp3", ".m4a", ".wav", ".epub", ".xmind",
    ".zip", ".rar", ".7z", ".csv", ".json", ".sb3", ".sb2", ".sprite3",
]


def _read_cred(file_name, env_key):
    """凭证取值：环境变量优先，其次官方约定的 ~/.config/ima/ 配置文件。"""
    v = os.environ.get(env_key, "").strip()
    if v:
        return v
    path = os.path.expanduser(os.path.join("~", ".config", "ima", file_name))
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return ""


def get_credentials():
    return (_read_cred("client_id", "IMA_OPENAPI_CLIENTID"),
            _read_cred("api_key", "IMA_OPENAPI_APIKEY"))


def call_api(endpoint, body, max_retries=10):
    """调用 openapi，返回解析后的 JSON dict。限流/网络错误时指数退避重试。

    404（接口不存在）和 401/403 直接返回，不进重试——否则每篇文章都要空等几分钟。
    """
    client_id, api_key = get_credentials()
    if not client_id or not api_key:
        print("[ERROR] 缺少 ima 开放平台凭证。请设置环境变量 IMA_OPENAPI_CLIENTID / "
              "IMA_OPENAPI_APIKEY，或写入 ~/.config/ima/client_id 与 ~/.config/ima/api_key。"
              "凭证在 https://ima.qq.com/agent-interface 生成。", file=sys.stderr)
    cmd = [
        "curl", "-s", "-m", "60", "-w", "\n%{http_code}",
        "--retry", "3", "--retry-delay", "2", "--retry-connrefused", "--retry-all-errors",
        "-X", "POST", f"{API_BASE}/{endpoint}",
        "-H", f"ima-openapi-clientid: {client_id}",
        "-H", f"ima-openapi-apikey: {api_key}",
        "-H", "Content-Type: application/json",
        "-d", json.dumps(body, ensure_ascii=False),
    ]
    delay = 2.0
    for attempt in range(max_retries):
        proc = subprocess.run(cmd, capture_output=True, text=True)
        out, http_code = proc.stdout or "", ""
        # curl -w 把状态码追加在末尾，拆出来
        if "\n" in out:
            head, tail = out.rsplit("\n", 1)
            if tail.strip().isdigit():
                out, http_code = head, tail.strip()
        if http_code in ("404", "401", "403", "405"):
            return {"code": 404 if http_code == "404" else int(http_code),
                    "msg": f"接口不可用（HTTP {http_code}）"}
        if proc.returncode != 0 or not out.strip():
            print(f"[RETRY net] {endpoint} curl rc={proc.returncode} http={http_code}，"
                  f"等待 {delay:.1f}s", file=sys.stderr)
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        try:
            resp = json.loads(out)
        except json.JSONDecodeError:
            print(f"[ERROR] 接口返回非 JSON: {out[:300]}", file=sys.stderr)
            return {"code": -1, "msg": "non-json response"}
        code = resp.get("code")
        if code == 0:
            return resp
        if code == 200001 or "频率" in resp.get("msg", "") or "limit" in resp.get("msg", "").lower():
            print(f"[RETRY {attempt + 1}] {endpoint} 限流，等待 {delay:.1f}s", file=sys.stderr)
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        return resp
    return {"code": -1, "msg": "rate limit exceeded"}


# 本次运行内探测到的不可用接口（404 / 无权限），避免每篇文件都重复撞墙
_DEAD_ENDPOINTS = set()


def get_media_info(media_id):
    """官方接口 get_media_info（api.md §10）：取媒体的访问信息。返回 (url, headers, err)。

    - 文件类型（PDF/Word/PPT/Excel/Markdown/XMind/EPUB…）：url 是带签名的 CDN 直链，
      必须带上返回的 headers 才能下载（实测 PDF/Word/PPT 均可直接落盘）。
    - 公众号文章：url 是 mp.weixin.qq.com 原文链接，正文需抓网页（见 wechat_article.py）。

    历史坑：本技能早期用的 export_media_for_ima_sandbox 在当前账号下返回
    「220030 无权限访问该接口」，get_media_content / get_knowledge_content 是 HTTP 404
    （接口不存在）。所以主路径改为本接口，旧接口降级为 fallback。
    """
    resp = call_api("get_media_info", {"media_id": media_id})
    if resp.get("code") != 0:
        return None, {}, resp.get("msg", "get_media_info failed")
    info = (resp.get("data") or {}).get("url_info") or {}
    url = info.get("url") or ""
    if not url:
        return None, {}, "未返回 url_info（可能无访问权限或文件已失效）"
    return url, info.get("headers") or {}, ""


# 这些类型 get_media_info 返回的是文件直链，可直接落盘
FILE_MEDIA_TYPES = {1, 3, 4, 5, 7, 9, 13, 14, 20, 21}


def sanitize(name):
    for ch in ['\\', '/', ':', '*', '?', '"', '<', '>', '|']:
        name = name.replace(ch, '_')
    name = name.strip()
    return (name or "unnamed")[:200]


def decide_filename(title, media_type):
    """根据标题与 media_type 确定落盘文件名（含扩展名）。"""
    base = sanitize(title)
    lower = base.lower()
    for ext in KNOWN_EXTS:
        if lower.endswith(ext):
            return base
    return base + EXT_BY_TYPE.get(media_type, ".bin")


def list_folder_items(kb_id, kb_name, folder_id="", max_items=5000):
    """翻页列出某文件夹下的全部条目。"""
    items, cursor = [], ""
    while len(items) < max_items:
        body = {"cursor": cursor, "limit": 50,
                "knowledge_base_id": kb_id, "knowledge_base_name": kb_name}
        if folder_id:
            body["folder_id"] = folder_id
        resp = call_api("get_knowledge_list", body)
        if resp.get("code") != 0:
            print(f"[ERROR] 列出文件夹失败: {resp.get('msg')}", file=sys.stderr)
            break
        data = resp.get("data", {})
        items.extend(data.get("knowledge_list", []))
        if data.get("is_end", True) or not data.get("next_cursor"):
            break
        cursor = data.get("next_cursor", "")
    return items[:max_items]


# ---------------- 子命令: find ----------------

def cmd_find(args):
    endpoint = "search_knowledge_base_in_square" if args.square else "search_knowledge_base"
    body = {"query": args.query, "cursor": "", "limit": 20}
    infos, cursor = [], ""
    for _ in range(5):
        body["cursor"] = cursor
        resp = call_api(endpoint, body)
        if resp.get("code") != 0:
            print(json.dumps({"error": resp.get("msg", "unknown"), "code": resp.get("code")},
                             ensure_ascii=False))
            sys.exit(1)
        data = resp.get("data", {})
        infos.extend(data.get("info_list", []))
        if data.get("is_end", True):
            break
        cursor = data.get("next_cursor", "")
        if not cursor:
            break
    result = {"endpoint": endpoint, "matches": []}
    for it in infos:
        result["matches"].append({
            "kb_id": it.get("kb_id"),
            "kb_name": it.get("kb_name"),
            "content_count": it.get("content_count"),
            "kb_desc": it.get("description", it.get("kb_desc", "")),
            "role": it.get("role_type", it.get("role", "")),
        })
    print(json.dumps(result, ensure_ascii=False, indent=2))


# ---------------- 子命令: join ----------------

def cmd_join(args):
    resp = call_api("join_knowledge", {"knowledge_base_id": args.kb_id})
    ok = resp.get("code") == 0
    print(json.dumps({"joined": ok, "kb_id": args.kb_id,
                      "code": resp.get("code"), "msg": resp.get("msg", "")},
                     ensure_ascii=False))
    sys.exit(0 if ok else 1)


# ---------------- 子命令: download ----------------

class Exporter:
    def __init__(self, out_dir, keep_empty, article_format="pdf", asset_root=None):
        self.out_dir = out_dir
        self.keep_empty = keep_empty
        self.article_format = article_format
        # 临时资产（中间 HTML、配图）目录，默认放在输出目录下的 .assets
        self.asset_root = asset_root or os.path.join(out_dir, ".assets")
        self.stats = {"ok": 0, "skip": 0, "fail": 0, "article": 0}
        self.failures = []
        self.manifest_path = os.path.join(out_dir, ".manifest.json")
        self.manifest = {}
        if os.path.exists(self.manifest_path):
            try:
                with open(self.manifest_path, "r", encoding="utf-8") as f:
                    self.manifest = json.load(f)
            except Exception:
                self.manifest = {}

    def save_manifest(self):
        with open(self.manifest_path, "w", encoding="utf-8") as f:
            json.dump(self.manifest, f, ensure_ascii=False, indent=2)

    def unique_path(self, rel_dir, fname, media_id):
        stem, ext = os.path.splitext(fname)
        fpath = os.path.join(self.out_dir, rel_dir, fname)
        seq = 0
        while os.path.exists(fpath):
            rel = os.path.relpath(fpath, self.out_dir).replace(os.sep, "/")
            if self.manifest.get(rel) == media_id:
                return fpath
            seq += 1
            fpath = os.path.join(self.out_dir, rel_dir, f"{stem}_{seq}{ext}")
        return fpath

    def fetch_article_content(self, media_id):
        """取文章正文快照（兜底路径）。

        ⚠️ 当前账号实测：get_media_content / get_knowledge_content 均返回 HTTP 404
        （接口不存在），export_media_for_ima_sandbox 返回 220030 无权限。所以这条路径
        通常取不到内容，仅保留给权限不同的账号使用。主路径见 wechat_article.py。
        """
        for ep in ("get_media_content", "get_knowledge_content"):
            if ep in _DEAD_ENDPOINTS:
                continue
            resp = call_api(ep, {"media_id": media_id})
            if resp.get("code") in (404, 401, 403, 220030):
                _DEAD_ENDPOINTS.add(ep)      # 探测一次就够，后续文章不再重试
                continue
            if resp.get("code") != 0:
                continue
            data = resp.get("data") or {}
            for key in ("content", "media_content", "html", "text", "body"):
                val = data.get(key)
                if isinstance(val, str) and len(val.strip()) > 20:
                    return val
        # 退回：导出链接里取到的文本
        if "export_media_for_ima_sandbox" in _DEAD_ENDPOINTS:
            return None
        resp = call_api("export_media_for_ima_sandbox", {"media_id": media_id})
        if resp.get("code") in (404, 401, 403, 220030):
            _DEAD_ENDPOINTS.add("export_media_for_ima_sandbox")
            return None
        if resp.get("code") == 0:
            info = resp.get("data", {}).get("media_content_url_info", {})
            url = info.get("url", "")
            if url:
                req = urllib.request.Request(url)
                for k, v in (info.get("headers") or {}).items():
                    req.add_header(k, v)
                with urllib.request.urlopen(req, timeout=120) as r:
                    raw = r.read()
                for enc in ("utf-8", "gb18030"):
                    try:
                        return raw.decode(enc)
                    except UnicodeDecodeError:
                        continue
        return None

    def export_article_as_pdf(self, media_id, title, rel_dir):
        """公众号文章 -> PDF。

        ① 主路径：抓 mp.weixin.qq.com 原文页重建（版式真，图片全）
        ② 兜底：ima 快照解析（能把表格/公式重建成可选中的真文字，但当前账号取不到正文）
        两步都失败则返回 False，由调用方回退原格式导出。
        """
        os.makedirs(os.path.join(self.out_dir, rel_dir), exist_ok=True)
        known = self.manifest.get(media_id)
        if known:
            p = os.path.normpath(os.path.join(self.out_dir, known))
            if os.path.exists(p) and os.path.getsize(p) > 0:
                self.stats["skip"] += 1
                return True

        fpath = self.unique_path(rel_dir, sanitize(title) + ".pdf", media_id)
        rel = os.path.relpath(fpath, self.out_dir).replace(os.sep, "/")

        # ① 原文页重建
        if WECHAT_AVAILABLE:
            try:
                info = _wechat_to_pdf(media_id, fpath, title_fallback=title,
                                      workdir=self.asset_root)
                self.manifest[media_id] = rel
                self.save_manifest()
                self.stats["ok"] += 1
                self.stats["article"] += 1
                print(f"[OK] {rel} (原文→PDF, {info['images_ok']} 图"
                      f"{', ' + str(info['images_fail']) + ' 图失败' if info['images_fail'] else ''}"
                      f"{', 付费文章仅预览' if info.get('paywalled') else ''})")
                return True
            except WechatArticleError as e:
                print(f"[WARN] {title}: 原文页取不到（{e}），转快照兜底", file=sys.stderr)
            except Exception as e:                   # noqa: BLE001
                print(f"[WARN] {title}: 原文页异常 {e}，转快照兜底", file=sys.stderr)
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except OSError:
                    pass
        else:
            print(f"[WARN] wechat_article 模块不可用({WECHAT_IMPORT_ERR})，走快照兜底",
                  file=sys.stderr)

        # ② 快照解析兜底
        try:
            content = self.fetch_article_content(media_id)
        except Exception as e:                       # noqa: BLE001
            print(f"[WARN] {title}: 取正文异常 {e}", file=sys.stderr)
            content = None
        if not content:
            return False
        try:
            info = _article_to_pdf(content, fpath, title_fallback=title)
        except ArticlePdfError as e:
            print(f"[WARN] {title}: 快照转 PDF 失败（{e}）", file=sys.stderr)
            if os.path.exists(fpath):
                os.remove(fpath)
            return False
        except Exception as e:                       # noqa: BLE001
            print(f"[WARN] {title}: 快照转 PDF 异常 {e}", file=sys.stderr)
            if os.path.exists(fpath):
                os.remove(fpath)
            return False

        self.manifest[media_id] = rel
        self.save_manifest()
        self.stats["ok"] += 1
        self.stats["article"] += 1
        print(f"[OK] {rel} (快照→PDF, {info['images_ok']} 图"
              f"{', ' + str(info['images_fail']) + ' 图失败' if info['images_fail'] else ''})")
        return True

    def export_and_download(self, media_id, title, media_type, rel_dir):
        os.makedirs(os.path.join(self.out_dir, rel_dir), exist_ok=True)

        # 公众号文章默认转 PDF；转失败自动回退原格式
        if media_type == ARTICLE_MEDIA_TYPE and self.article_format == "pdf":
            if not ARTICLE_PDF_AVAILABLE:
                print(f"[WARN] article_to_pdf 模块不可用({ARTICLE_PDF_IMPORT_ERR})，"
                      f"文章按原格式导出: {title}", file=sys.stderr)
            elif self.export_article_as_pdf(media_id, title, rel_dir):
                return True
            else:
                print(f"[WARN] {title}: 转 PDF 未成功，回退为原格式导出", file=sys.stderr)

        known = self.manifest.get(media_id)
        if known:
            p = os.path.normpath(os.path.join(self.out_dir, known))
            if os.path.exists(p) and os.path.getsize(p) > 0:
                self.stats["skip"] += 1
                return True
        fname = decide_filename(title, media_type)
        fpath = self.unique_path(rel_dir, fname, media_id)
        rel = os.path.relpath(fpath, self.out_dir).replace(os.sep, "/")

        # ① 主路径：get_media_info 拿签名直链（覆盖 PDF/Word/PPT/Excel 等文件类型）
        err = ""
        # 公众号 + 要求原始格式：直接抓原文页 HTML 落盘（旧导出接口无权限，这里才是真原始）
        if media_type == ARTICLE_MEDIA_TYPE and self.article_format == "original" and WECHAT_AVAILABLE:
            try:
                wurl, werr = _wa_get_url(media_id)
                if wurl:
                    html = _wa_fetch_html(wurl)
                    with open(fpath, "w", encoding="utf-8") as f:
                        f.write(html)
                    self.manifest[media_id] = rel
                    self.save_manifest()
                    self.stats["ok"] += 1
                    print(f"[OK] {rel} (原文 HTML, {len(html)} bytes)")
                    return True
                err = werr
            except Exception as e:                   # noqa: BLE001
                err = f"抓原文 HTML 失败: {e}"
            print(f"[WARN] {title}: 原文 HTML 未取到（{err}），试旧导出接口", file=sys.stderr)

        if media_type in FILE_MEDIA_TYPES:
            saved, err = self._save_from_media_info(media_id, fpath)
            if saved:
                self.manifest[media_id] = rel
                self.save_manifest()
                self.stats["ok"] += 1
                print(f"[OK] {rel} ({os.path.getsize(fpath)} bytes, get_media_info)")
                time.sleep(0.3)
                return True

        # ② 兜底：旧导出接口（当前账号无权限，保留给其他账号）
        saved, err2 = self._save_from_export_api(media_id, fpath)
        if saved:
            self.manifest[media_id] = rel
            self.save_manifest()
            self.stats["ok"] += 1
            print(f"[OK] {rel} ({os.path.getsize(fpath)} bytes, export api)")
            time.sleep(0.3)
            return True

        msg = err or err2 or "download failed"
        print(f"[FAIL] {title}: {msg}", file=sys.stderr)
        self.stats["fail"] += 1
        self.failures.append({"title": title, "media_id": media_id, "error": msg})
        return False

    def _save_from_media_info(self, media_id, fpath):
        """get_media_info -> 签名直链 -> 落盘。返回 (ok, err)。"""
        for attempt in range(3):
            url, headers, err = get_media_info(media_id)
            if not url:
                if "频率" in err or "limit" in err.lower():
                    time.sleep(2 * (attempt + 1))
                    continue
                return False, err
            try:
                req = urllib.request.Request(url)
                for k, v in headers.items():
                    req.add_header(k, v)
                with urllib.request.urlopen(req, timeout=120) as r:
                    content = r.read()
                if not content:
                    raise ValueError("empty content")
                with open(fpath, "wb") as f:
                    f.write(content)
                return True, ""
            except Exception as e:                   # noqa: BLE001
                print(f"[RETRY {attempt + 1}] media_info 下载异常: {e}", file=sys.stderr)
                time.sleep(2)
        return False, "media_info 下载失败"

    def _save_from_export_api(self, media_id, fpath):
        """旧导出接口 export_media_for_ima_sandbox。返回 (ok, err)。"""
        if "export_media_for_ima_sandbox" in _DEAD_ENDPOINTS:
            return False, "旧导出接口在本账号下不可用（已跳过）"
        for attempt in range(3):
            resp = call_api("export_media_for_ima_sandbox", {"media_id": media_id})
            if resp.get("code") in (404, 401, 403, 220030):
                _DEAD_ENDPOINTS.add("export_media_for_ima_sandbox")
                return False, f"code={resp.get('code')} {resp.get('msg', '')}"
            if resp.get("code") != 0:
                msg = resp.get("msg", "")
                if "频率" in msg or "limit" in msg.lower():
                    time.sleep(2 * (attempt + 1))
                    continue
                return False, f"code={resp.get('code')} {msg}"
            info = resp.get("data", {}).get("media_content_url_info", {})
            url = info.get("url", "")
            if not url:
                return False, "导出接口未返回 URL"
            try:
                req = urllib.request.Request(url)
                for k, v in (info.get("headers") or {}).items():
                    req.add_header(k, v)
                with urllib.request.urlopen(req, timeout=120) as r:
                    content = r.read()
                if not content:
                    raise ValueError("empty content")
                with open(fpath, "wb") as f:
                    f.write(content)
                return True, ""
            except Exception as e:                   # noqa: BLE001
                print(f"[RETRY {attempt + 1}] 导出接口下载异常: {e}", file=sys.stderr)
                time.sleep(2)
        return False, "导出接口下载失败"


def collect_files(kb_id, kb_name, folder_id, rel_dir, files):
    """递归收集文件夹下所有文件（含相对路径）。"""
    items = list_folder_items(kb_id, kb_name, folder_id)
    for it in items:
        mid, title, mtype = it.get("media_id"), it.get("title"), it.get("media_type")
        if mtype == 99:
            sub_rel = f"{rel_dir}/{sanitize(title)}" if rel_dir else sanitize(title)
            collect_files(kb_id, kb_name, mid, sub_rel, files)
        else:
            files.append({
                "media_id": mid, "title": title, "media_type": mtype, "rel_dir": rel_dir,
            })


def remove_empty_dirs(root):
    for dirpath, _, _ in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        if not os.listdir(dirpath):
            os.rmdir(dirpath)


def default_download_root():
    """默认输出根目录：沙箱走 /sandbox/workspace/downloads，本地退到 ./downloads。
    （原写法在 Windows 上会落到 C:/sandbox/...，容易误以为下载失败。）"""
    if os.path.isdir("/sandbox/workspace"):
        return "/sandbox/workspace/downloads"
    return os.path.join(os.getcwd(), "downloads")


def make_zip(src_dir, zip_path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(src_dir):
            dirs[:] = [d for d in dirs if d != ".assets"]   # 临时资产不进包
            for f in files:
                if f == ".manifest.json":
                    continue
                full = os.path.join(root, f)
                arc = os.path.relpath(full, src_dir)
                zf.write(full, arc)
    print(f"[ZIP] 打包完成: {zip_path}")


def split_zip_if_large(zip_path, threshold_mb=500):
    size_mb = os.path.getsize(zip_path) / 1024 / 1024
    if size_mb <= threshold_mb:
        return None
    if not shutil.which("zip"):
        print(f"[WARN] 压缩包 {size_mb:.0f}MB 超过 {threshold_mb}MB，且系统无 zip 命令无法分卷: "
              f"{zip_path}", file=sys.stderr)
        return None
    stem = zip_path[:-4] if zip_path.endswith(".zip") else zip_path
    part_base = stem + "_part.zip"
    r = subprocess.run(["zip", "-s", "400m", "--out", part_base, zip_path],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"[WARN] 分卷失败: {r.stderr}", file=sys.stderr)
        return None
    os.remove(zip_path)
    prefix = os.path.basename(stem) + "_part"
    parent = os.path.dirname(zip_path)
    parts = sorted(
        f for f in os.listdir(parent)
        if f.startswith(prefix) and os.path.isfile(os.path.join(parent, f))
    )
    print(f"[ZIP] 已分卷为 {len(parts)} 份: {parts}")
    return [os.path.join(parent, p) for p in parts]


def find_folder(kb_id, kb_name, folder_name):
    """按名称定位知识库中的文件夹，返回 (media_id, 实际标题)。"""
    resp = call_api("search_knowledge", {
        "query": folder_name, "knowledge_base_id": kb_id, "knowledge_base_name": kb_name,
    })
    if resp.get("code") == 0:
        for it in resp.get("data", {}).get("info_list", []):
            if it.get("media_type") == 99 and it.get("title") == folder_name:
                return it["media_id"], it["title"]
        for it in resp.get("data", {}).get("info_list", []):
            if it.get("media_type") == 99:
                return it["media_id"], it["title"]
    for it in list_folder_items(kb_id, kb_name):
        if it.get("media_type") == 99 and it.get("title") == folder_name:
            return it["media_id"], it["title"]
    return None, None


def cmd_download(args):
    kb_id, kb_name = args.kb_id, args.kb_name
    folder_id, folder_title = args.folder_id, args.folder

    if folder_id:
        folder_title = args.folder or folder_title or "指定文件夹"
    elif args.folder:
        fid, ftitle = find_folder(kb_id, kb_name, args.folder)
        if not fid:
            print(f"[ERROR] 未在知识库「{kb_name}」中找到文件夹「{args.folder}」", file=sys.stderr)
            print("[HINT] 若条目直接堆在知识库根目录，可省略 --folder 直接下载根目录。",
                  file=sys.stderr)
            sys.exit(1)
        folder_id, folder_title = fid, (ftitle or args.folder)
    else:
        # 不给 --folder：下载知识库根目录（很多库的条目直接堆在根下，没有子文件夹）
        folder_id, folder_title = "", f"{kb_name}-根目录"

    out_dir = args.out or os.path.join(default_download_root(), sanitize(folder_title))
    os.makedirs(out_dir, exist_ok=True)
    # 临时资产（中间 HTML、配图）放在输出目录外侧，绝不进 zip
    asset_root = out_dir.rstrip("/\\") + ".assets"
    ex = Exporter(out_dir, args.keep_empty, article_format=args.article_format,
                  asset_root=asset_root)

    # 1. 递归收集文件清单，统计数量
    files = []
    collect_files(kb_id, kb_name, folder_id, "", files)
    if not files:
        print(f"[DONE] 文件夹「{folder_title}」下没有可下载的文件", file=sys.stderr)
        sys.exit(1)
    print(f"文件夹「{folder_title}」共 {len(files)} 个文件，即将下载...")

    # 2. 逐个下载
    for fi in files:
        ex.export_and_download(fi["media_id"], fi["title"], fi["media_type"], fi["rel_dir"])

    # 3. 清理空目录
    if not args.keep_empty:
        remove_empty_dirs(out_dir)

    ex.save_manifest()
    print(f"\n完成。新增 {ex.stats['ok']}（其中公众号转 PDF {ex.stats['article']}），"
          f"跳过(已存在) {ex.stats['skip']}，失败 {ex.stats['fail']}。")
    if ex.failures:
        print(json.dumps({"failures": ex.failures}, ensure_ascii=False, indent=2))
        print("[WARN] 存在失败项，重新运行同一命令可补齐（已下载文件自动跳过）。", file=sys.stderr)

    def _cleanup_assets():
        # 中间 HTML / 配图只在转换期有用，交付后清掉（--keep-assets 可保留排查）
        if not args.keep_assets and os.path.isdir(asset_root):
            shutil.rmtree(asset_root, ignore_errors=True)

    # 4. 打包
    if args.no_zip:
        _cleanup_assets()
        print(f"[DONE] 文件已就绪: {out_dir}")
        return
    if ex.stats["ok"] + ex.stats["skip"] == 0:
        print("[WARN] 没有文件下载成功，不打包。", file=sys.stderr)
        sys.exit(1)
    zip_path = out_dir.rstrip("/") + ".zip"
    make_zip(out_dir, zip_path)
    _cleanup_assets()
    parts = split_zip_if_large(zip_path)
    if parts:
        print("[DONE] 请用 provide_file 逐份上传以下分卷:")
        for p in parts:
            print(f"  {p}")
    else:
        print(f"[DONE] 请用 provide_file 上传: {zip_path}")


def main():
    ap = argparse.ArgumentParser(description="ima 知识库文件夹整包下载工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_find = sub.add_parser("find", help="按名称搜索知识库")
    p_find.add_argument("--query", required=True, help="知识库名称 / shareId 关键词")
    p_find.add_argument("--square", action="store_true", help="在公开广场中搜索（分享链接场景）")
    p_find.set_defaults(func=cmd_find)

    p_join = sub.add_parser("join", help="加入知识库")
    p_join.add_argument("--kb-id", required=True)
    p_join.set_defaults(func=cmd_join)

    p_dl = sub.add_parser("download", help="一键下载指定文件夹（含子文件夹）")
    p_dl.add_argument("--kb-id", required=True)
    p_dl.add_argument("--kb-name", default="")
    p_dl.add_argument("--folder", help="要下载的文件夹名称；不传则下载知识库根目录")
    p_dl.add_argument("--folder-id", help="文件夹 media_id（优先于 --folder）")
    p_dl.add_argument("--out", help="输出目录（默认 /sandbox/workspace/downloads/<文件夹名>）")
    p_dl.add_argument("--no-zip", action="store_true", help="只下载不打包")
    p_dl.add_argument("--keep-empty", action="store_true", help="保留空文件夹")
    p_dl.add_argument("--article-format", choices=["pdf", "original"], default="pdf",
                      help="公众号文章的落盘格式：pdf=重排为 PDF（默认）；original=按原格式导出")
    p_dl.add_argument("--keep-assets", action="store_true",
                      help="保留下载目录旁的临时资产（中间 HTML / 配图），便于排查版式问题")
    p_dl.set_defaults(func=cmd_download)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
