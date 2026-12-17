---
name: ima知识库文件批量下载
version: V1.2.0
description: 一键整包下载 ima 知识库中指定文件夹（含所有子文件夹）的全部文件；公众号文章自动重排为 PDF，其余条目按原格式下载。当用户说"下载知识库里的 XX 文件夹""把 XX 文件夹打包下载""导出知识库文件夹""批量下载某个文件夹""把文章存成 PDF"等意图时触发。支持按名称定位自己的知识库，也支持公开分享链接的知识库。不适用于：单个文件下载、整个知识库全量导出（用 kb-downloader）、只需要下载某个单文件。
---

# ima 知识库文件批量下载

## 你的工作方式

用户想从 ima 知识库中**一次性下载某个文件夹（含所有子文件夹）的全部文件**。你的任务是：定位知识库 → 定位文件夹 → 自动递归下载并打包 → 直接返回下载链接。中间**不再展示清单、不再要求用户勾选确认**。

**为什么这样做？** ima 客户端没有"整包下载文件夹"的能力，只能逐文件导出。用户说"把 XX 文件夹打包下载"时，希望一键拿到整个文件夹，不需要逐个勾选。

**公众号文章有专门的落盘方式**：`media_type=6` 的条目在 ima 里存的是网页快照，直接导出得到的是没有排版的 HTML 片段。因此默认把这类条目**重排成 PDF**（公式、表格、配图都会还原），其余条目照旧按原格式下载。不需要用户额外说明——他要的是"能看能存的文章"，不是一堆 html 片段。

## 关键事实（为什么有这些规则）

- **沙箱与用户本地电脑物理隔离**，无法直接写入用户桌面。唯一交付路径：下载到 workspace → 打包 zip → `provide_file` 生成下载链接（约 90 天有效）→ 用户自行下载。要向用户说清这一点。
- **导出主接口是 `get_media_info`**（官方 api.md §10）：文件类型返回带签名的 CDN 直链（PDF/Word/PPT/Excel 实测均可直接落盘），公众号文章返回 `mp.weixin.qq.com` 原文链接。**不要用** `export_media_for_ima_sandbox`（当前账号返回 `220030 无权限`），也不存在 `get_media_content` / `get_knowledge_content`（HTTP 404），这两个只在旧代码里作为 fallback 保留。
- **文件夹不能整体导出**：对 media_type=99 的文件夹调导出会报"当前内容已被删除"，必须逐文件递归导出。脚本已处理。
- **接口有频率限制**（错误码 200001 / "请求频率超限" / 偶发 SSL 错误）：脚本内置指数退避 + curl 重试 + 断点续跑。若个别文件失败，重跑同一命令即可补齐。
- **公众号原文链接有独立的风控额度**：同一时段连续取几十篇后，`get_media_info` 对 media_type=6 会集中返回 `220030 该文件获取失败`（此时 PDF/Word 等类型仍然正常，所以不是全局限流）。实测一次连续取 78 篇后，该类型接口**持续 1 小时以上未恢复**，按天配额来理解更稳妥。所以：**大批量文章建议分次跑**（单批几十篇一段），篇间留 0.8–1s 间隔；已下好的文件会自动跳过，失败的直接重跑补齐，不要当成"文件损坏"反复重试刷屏。
- **极简提示**：下载前统计文件总数，告诉用户"共 N 个文件，即将下载"，然后直接开始，**不等待确认**。
- **kb_id 可能以 `-` 开头**：命令行参数 `--kb-id` 的值若以 `-` 开头，argparse 会误当成选项。脚本用法统一写为 `--kb-id=<值>`（等号连接）。
- **公众号转 PDF 需要本机有浏览器**：依赖 Chrome 或 Edge 的无头打印，没有时退化尝试 weasyprint；两者都没有则**自动回退为原格式导出**，不会中断整批下载。

## 前置：开放平台凭证

脚本走的是 ima OpenAPI，需要两组凭证（**不是** MCP 连接器那套授权）：

| 凭证 | 含义 | 保密性 |
|---|---|---|
| Client ID | 应用标识 | 可公开 |
| API Key | 接口密钥 | 必须保密，泄露立即重置 |

- **获取**：登录 ima → `https://ima.qq.com/agent-interface` → 生成，**密钥只显示一次**。
- **存放**（二选一，脚本按此顺序读取）：
  1. 环境变量 `IMA_OPENAPI_CLIENTID` / `IMA_OPENAPI_APIKEY`
  2. 配置文件 `~/.config/ima/client_id` 与 `~/.config/ima/api_key`
- **报错识别**：`{"error":"clientID or apiKey is empty","code":200002}` = 凭证缺失，按上面两条配置后重试，不要反复重试刷屏。
- **没有凭证时的替代路径**：本会话若已连接 `ima-mcp` 连接器，可用 `get_knowledge_base_list` / `get_knowledge_list` / `fetch_media_content` 取条目和正文。公众号条目拿到正文后可直接交给 `scripts/article_to_pdf.py` 转 PDF；若手上有 `mp.weixin.qq.com` 链接，`scripts/wechat_article.py --url` 也能直接用，不依赖任何 ima 凭证。功能等价，只是少了原格式二进制导出。

## 工作流程

脚本目录：`<技能目录>/scripts/`，主脚本 `export_kb_batch.py`（下文用 `$SCRIPT` 代指），公众号原文页转换 `wechat_article.py`，快照兜底解析 `article_to_pdf.py`。

### 第 1 步：定位知识库

**场景 A：用户自己的知识库（按名称）**

```bash
python3 $SCRIPT find --query "图形化编程素材"
```

**场景 B：公开分享链接**（形如 `https://ima.qq.com/wiki/?shareId=xxx`）

从链接提取 `shareId`，在广场中搜索：

```bash
python3 $SCRIPT find --query "<shareId>" --square
```

若广场搜不到，再用 shareId 跑一次不带 `--square` 的搜索。

命令返回 JSON（`matches` 数组含 kb_id / kb_name / content_count）。若匹配多个，把候选列给用户选；若一个都没有，向用户确认名称或链接是否正确，**不要瞎猜**。

分享链接场景还需要加入知识库才能导出：

```bash
python3 $SCRIPT join --kb-id=<kb_id>
```

### 第 2 步：一键下载指定文件夹

```bash
python3 $SCRIPT download \
  --kb-id=<kb_id> \
  --kb-name="图形化编程素材" \
  --folder="新版scratch3.0编程素材"
```

参数说明：
- `--kb-id`：知识库 ID（注意等号连接，避免以 `-` 开头的 id 被 argparse 误识别）
- `--kb-name`：知识库名称（用于接口校验）
- `--folder`：要下载的文件夹名称；**不传则下载整个知识库根目录**（不少库的条目直接堆在根下，没有子文件夹）
- `--folder-id`：若已知道文件夹的 `media_id`，可直接指定，更稳妥
- `--out`：输出目录（默认 `/sandbox/workspace/downloads/<文件夹名>`；本地无沙箱时退到 `./downloads`）
- `--no-zip`：只下载不打包（用户说"先导出来看看"时用）
- `--keep-empty`：保留空文件夹结构（默认清理）
- `--keep-assets`：保留下载目录旁的临时资产（中间 HTML、配图），排查版式问题时用
- `--article-format`：公众号文章落盘格式。`pdf`（默认）重排为 PDF；`original` 抓原文页 HTML 原样落盘（用户明确要"原始 html/原文"时用）

脚本会自动：
1. 按名称定位文件夹（或使用 `--folder-id`）
2. 递归统计文件总数，打印 `"文件夹「XX」共 N 个文件，即将下载..."`
3. 逐文件递归下载，保持层级结构；**公众号文章走转 PDF 分支**，其余按原格式
4. 清理空目录（除非 `--keep-empty`）
5. 打包 zip；超过 500MB 自动分卷
6. 输出 `请用 provide_file 上传: <zip路径>`

### 第 3 步：用 provide_file 返回下载链接

脚本执行完后，用 `provide_file` 上传生成的 zip 文件，把返回的 `download_url` 以 Markdown 链接给用户，并附结果摘要。

## 公众号文章转 PDF 的完整过程

`media_type=6` 的条目。**主路径是抓原文页重建**（`scripts/wechat_article.py`），ima 快照解析（`scripts/article_to_pdf.py`）只作兜底。

为什么要换路：ima 里文章存的是**网页快照**，导出得到的是带 `<h>` `<p>` `<image>` 的类 XML 片段，不是排版文件；更要紧的是快照**缺图严重**——实测一整批 78 篇里有 15 篇 `<image>` 为 0。原文页则是微信真实版式 + 全量配图（同批 78 篇无一篇缺图，单篇最多 84 张）。

| | 原文页（主路径） | ima 快照（兜底） |
|---|---|---|
| 图片完整性 | 全量 | 可能为 0 |
| 版式 | 微信原始版式，内联样式齐全 | 需按 id 线索重建 |
| 表格/公式 | 保持微信原样（多为图片） | 能重建成可选中的真文字 |
| 依赖 | `mp.weixin.qq.com` 直连，有风控额度 | ima 接口 |

两条路都要求本机有 Chrome 或 Edge 做无头打印。

### 主路径：原文页重建（wechat_article.py）

#### ① 取原文链接

`get_media_info(media_id)` → `data.url_info.url`，对 media_type=6 就是 `mp.weixin.qq.com/s/xxx`。
同一接口对**文件类型**返回签名 CDN 直链，这也是 `export_kb_batch.py` 导出 PDF/Word/PPT 的主路径。

#### ② 抓原始 HTML

带桌面 UA 直接抓（实测 200，正文一两万字、二十多张图，无验证墙）。微信偶发返回限流页，抓完发现正文为空就重试 2–3 次。

#### ③ 提取正文：必须用 div 配对扫描

`#js_content` 里嵌套大量 `div`，用 `.*?` 正则截取会在第一个 `</div>` 就断开，正文只剩开头一小段。正确做法是从标签起始位置向后扫 `<div` / `</div>` 做深度计数，深度归零处才是正文结尾。

标题取 `#activity-name`（取不到退 `og:title`），作者 `#js_name`，时间从 JS 变量 `var ct = "..."` 解析成 `YYYY-MM-DD`。

#### ④ 配图本地化（不做这步 PDF 全是破图）

图床 `mmbiz.qpic.cn` 有防盗链。必须带 `User-Agent` + `Referer: https://mp.weixin.qq.com/` 下载到本地，正文改相对路径。地址优先取 `data-src`（懒加载），回退 `src` / `data-original`；扩展名从 `wx_fmt=` 推断。下载失败不中断，只计数。

**`<base href>` 必须指向图片目录**——漏了这一步 Chrome 按相对路径找不到图，而且不报错，直接静默丢图。

#### ⑤ 提取为空怎么办

纯视频推送的页面没有文字正文（只有标题 + 话题标签 + 一堆 UI 按钮文字）。`text_len(body) < 40` 视为无正文，抛 `WechatArticleError` 交给上层依次退快照、退原格式导出。这类条目别反复重试——按实际情况生成一页说明（标题/作者/时间/原文链接）即可。

### 兜底：ima 快照解析（article_to_pdf.py）

整批下载时如果原文链接取不到（见「关键事实」里的风控额度），就退到快照解析。

快照的 `id` 字段残留着原始 CSS 选择器，这是最可靠的结构信号，比按文字猜准得多：

| id 特征 | 含义 | 处理 |
|---|---|---|
| `#activity-name` | 文章标题 | 文档大标题 |
| `#js_name` | 作者 | 元信息行 |
| `#publish_time` / `#js_ip_wording` | 发布时间 / 地点 | 元信息行 |
| `* > h3:nth-child(n)` | 小标题 | 转 `<h3>` |
| `* > li:nth-child(n)` | 列表项 | 连续项合并成 `<ul>` |
| `* > center:nth-child(n)` | 图注 | 居中图注 |
| 其余 `<p>` | 正文段落 | `<p>` |

标题层级再按文字二次校正：`01 xxx` → 二级标题，`1.1 xxx` → 三级标题；`图二` 这种极短且形如「图+数字」的，判定为图注而不是标题。

#### 重建被压成图片的表格

公众号里的表格是图片，但 `<image>` 的 `alt` 里保留了 `<table><tr><td>` 结构（HTML 实体转义）。做法：

- `html.unescape(alt)` → 正则取 `tr` / `td`
- 交给 **真表格** 渲染，**丢掉那张图片**（避免重复）
- 单元格里的 `$...$` 先剥掉定界符再转公式

收益：PDF 里这些表格**可选中、可搜索、可复制**，不是截图。这是转 PDF 相对截图的最大价值。

#### 重建公式

公式同样是图片，`alt` 里是 `$$ ... $$` 的 LaTeX。`latex_to_html()` 负责转换，覆盖文章里真实出现的写法：

- `\frac{A}{B}` → `(A) / (B)`，**必须用花括号配对扫描**，因为分子分母里还嵌着 `V_{CC}` 这类花括号（用 `[^{}]*` 的正则会转不动）
- `\text{}` / `\mathrm{}` 去壳
- `\Omega \mu \times \approx \le \ge \cdot \pm` → 对应 Unicode
- `_{x}` / `^{x}` → `<sub>` / `<sup>`

#### 快照路径的配图

图床 `mmbiz.qpic.cn` 有防盗链，PDF 里直接引外链会渲染成破图。必须带 `User-Agent` + `Referer: https://mp.weixin.qq.com/` 下载到临时目录，正文改相对路径，再由 `<base href>` 指到该目录。扩展名从 `wx_fmt=` 参数推断。下载失败不中断，只计数并在结束时报警。

### 排版与打印（两条路共用）

HTML 用内联 CSS 固定版式，再由浏览器无头打印：

```
@page { size: A4; margin: 15mm 15mm 14mm 15mm; }
body  { font-size: 10.5pt; line-height: 1.62; 中文字体栈 }
img   { max-width: 100%; max-height: 72mm; page-break-inside: avoid; }
h2/h3 { page-break-after: avoid; }
```

```bash
chrome --headless=new --disable-gpu --no-sandbox \
       --no-pdf-header-footer --print-to-pdf-no-header \
       --virtual-time-budget=8000 --print-to-pdf=out.pdf file:///.../a.html
```

- `--no-pdf-header-footer` 去掉页眉里的本地文件路径和日期
- `--virtual-time-budget=8000` 等图片解码，不加会打印出空白图位
- 转换前**先删旧 PDF**，否则会把上次的陈旧文件当成这次成功

#### 分页留白必须调

纯 CSS 无法让图片"适应剩余空间"，图稍大就整块跳页，前一页留出三四成空白。实测把 `img max-height` 收到 72mm 后，6 页压回 5 页。判断方法：用 pymupdf 逐页取文字/图片的 `y1`，末行位置明显小于页高就是留白过多。

#### 交付前要验

```
pymupdf 逐页 get_pixmap() 出图 → 肉眼看
确认：标题在、公式可读、表格没截断、图没破、中文没豆腐块
```

### 单独调试

不想跑整批下载时，两条路各有入口。

原文页（主路径）——最常用，验一张就够：

```bash
# 用 media_id（内部自动走 get_media_info 取链接）
python3 scripts/wechat_article.py --media-id <media_id> --out /tmp/a.pdf
# 或直接给链接，跳过 ima 接口（接口被风控时用这个继续干活）
python3 scripts/wechat_article.py --url "https://mp.weixin.qq.com/s/xxxx" --out /tmp/a.pdf
```

加 `--keep-html` 把中间 HTML 留在 PDF 旁边，方便查版式；返回 JSON 里有 `images_ok` / `images_fail`，用来判断有没有静默丢图。

快照（兜底）——喂一个快照文件验排版：

```bash
python3 scripts/article_to_pdf.py --in scripts/testdata/sample_article.xml --out /tmp/a.pdf --keep-html
```

`scripts/testdata/sample_article.xml` 是内置样本（含标题/作者/小标题/列表/图注/表格型图片/公式型图片/真实配图七种情形），改完解析逻辑先拿它回归一遍。

### 踩过的坑（改代码时别再踩）

- **`<base href>` 漏了会静默丢图**：图片下载到子目录、`img src` 只写文件名，没有 `<base href="xxx_assets/">` 时 Chrome 找不到文件**且不报错**，PDF 里只剩空白图位。首版就踩了这个，眼睁睁看着统计说"图 2 张"、页面上却一张没有。
- **正文提取必须做 div 配对**：`id="js_content"` 里 div 层层嵌套，用懒匹配正则截取会在第一个 `</div>` 断开，只能拿到开头一小段。写代码时先用一篇长文验证提取长度。
- **纯视频推送没有正文**：页面里 `#js_content` 结构在，但只有标题和话题标签，`text_len` 低于 40 就该判定无正文，别把 UI 按钮文字（"更多""赠予作者""最低确定"）当成文章内容。
- **付费文章只给预览，别当成提取失败**：正文里出现 `<p class="js_pay_preview_filter"><mp-pay-preview-filter data-offset="4">` 就是付费墙，网页只给前几段（ima 快照同样只有这几段）。表现为提取"正常"但文章突然停在冒号/引言处、只有 1 页且 0 图。`wechat_article.py` 已用 `is_paywalled()` 识别，PDF 末尾加橙色注记说明"仅预览部分"，日志打 `付费文章仅预览`。
- **容器标签会吞掉整段**：`<body>` 被正则整体匹配后，内部元素一个都解析不到。解析前先剥掉 `body/html/section/center` 这类纯容器。
- **`src` 为空的 image 不能直接丢**：表格和公式的 alt 里有全部内容，`src` 空照样要渲染。
- **表格单元格会残留 `$`**：`$I_{\text{F}}$` 不剥定界符就变成 `$I_F$` 原样输出。
- **「图二」会被当成小标题**：快照里它的 id 是 `h3:`，必须靠「图+数字」的文字特征拦下来转图注。

## 回复用户时的要点

- 说明"无法直接写入你的桌面，所以打包成 zip 给你下载链接"
- 给出文件数、子文件夹数、总大小等摘要
- 提醒：链接约 90 天有效，建议下载后在本地留副本
- 若发现某些子文件夹为空（知识库里无有效文件），简要说明原因即可

## 注意事项

- **media_id 必须原样使用**：API 返回的 ID 禁止去前缀、截取、改格式
- **kb_id 与目标知识库一致**：导出前确认 `kb_id` 就是用户要的知识库
- **文件名特殊字符**（`<>:"/\|?*`）自动替换为下划线，超 200 字符截断；扩展名根据 media_type 或原文件名自动补全
- **同目录重名文件**自动加序号（`文件_1.png`），不会互相覆盖
- **文章转 PDF 失败不报错中断**：主路径（原文页）失败自动退快照，再失败退原格式；stderr 打 `[WARN]`，汇总行单独统计"其中公众号转 PDF N"。成功行会标注来源：`(原文→PDF)` 或 `(快照→PDF)`，扫一眼就知道哪条路在干活。
- **PDF 里的文字是真文字**：原文页路径下标题、正文、表格都是网页原样，可搜索可复制；快照路径下表格/公式由 alt 重建，同样是真文字。原理图、Excel 截图这类本来就是图片的内容仍是图片。
- 本技能只做"读"操作，不涉及知识库内容的增删改

## 示例

### 示例 1：自己的知识库，按文件夹名下载

用户："帮我把民乐团知识库里的 2025乐团材料 整个文件夹打包下载"

```bash
python3 $SCRIPT find --query "民乐团"
# 确认知识库「民乐团（共享）」kb_id
python3 $SCRIPT download --kb-id=<kb_id> --kb-name="民乐团（共享）" --folder="2025乐团材料"
```

脚本完成后，用 `provide_file` 上传 zip，返回链接。

### 示例 2：公开分享链接的文件夹打包下载

用户："https://ima.qq.com/wiki/?shareId=abc123 这个知识库，把里面的教案文件夹打包下载"

```bash
python3 $SCRIPT find --query "abc123" --square
python3 $SCRIPT join --kb-id=<kb_id>
python3 $SCRIPT download --kb-id=<kb_id> --kb-name="<知识库名>" --folder="教案"
```

再用 `provide_file` 返回 zip 链接。

### 示例 3：含公众号文章的库（默认自动转 PDF）

用户："把 TEMP 知识库里的文件都下下来，文章要 PDF 的"

```bash
python3 $SCRIPT find --query "TEMP"
# 得到 kb_id=ima_kb_ZQc0eI95（共享库）
python3 $SCRIPT download --kb-id=ima_kb_ZQc0eI95 --kb-name="TEMP" --folder="TEMP"
```

这条命令里：公众号条目抓原文页转成 PDF（日志里标 `(原文→PDF)`），库中 PDF/Word/Excel 等条目则按原格式落盘（日志里标 `get_media_info`）；全部完成后打包 zip。

用户明确要"原始文章/原始 html"时，加 `--article-format original`，公众号条目改为抓原文页 HTML 原样落盘、不做重排。

```bash
python3 $SCRIPT download --kb-id=ima_kb_ZQc0eI95 --kb-name="TEMP" \
  --folder="TEMP" --article-format original
```

### 示例 4：条目直接堆在根目录

用户："把 TEMP 知识库里的公众号文章下载"

```bash
python3 $SCRIPT find --query "TEMP"
# kb_id=ima_kb_ZQc0eI95，15 条全在根目录
python3 $SCRIPT download --kb-id=ima_kb_ZQc0eI95 --kb-name="TEMP"
```

省略 `--folder` 就是下根目录（含递归子文件夹）。输出目录默认 `<库名>-根目录`。

### 示例 5：只补某几篇（接口被风控时）

公众号原文链接有独立额度，整批跑到一半可能集中报 `220030 该文件获取失败`。已下好的文件会自动跳过，直接重跑同一命令即可补齐：

```bash
python3 $SCRIPT download --kb-id=<kb_id> --kb-name="结构" --folder="热设计"
```

只想验某一篇、不碰 ima 接口时，直接给链接最省事：

```bash
python3 scripts/wechat_article.py --url "https://mp.weixin.qq.com/s/xxxx" --out /tmp/one.pdf --keep-html
```
