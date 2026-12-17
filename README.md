# MUSE2API（Windows 本地版）

将 **[muse.ai](https://muse.ai/)** 网页端的多模态能力封装为 **OpenAI 兼容的本地 RESTful API**，针对 **Windows 本地直接运行**改造，无需 Docker、无需云服务器。

基于本地已安装的 Chrome / Microsoft Edge 与无头 CDP 协议，原生支持：
- 💬 **多模态对话**：`/v1/chat/completions` 与 `/v1/responses`（`muse-spark`，支持 SSE 流式输出及图片/视频/音频/文档输入）
- 🎨 **文生图 / 图生图编辑**：`/v1/images/generations`、`/v1/images/edits`、`/v1/images/tasks`（`muse-image-2.0` / `muse-image` 自动对齐 2.0 能力：1–4 张生成一轮全部在 `data[]` 返回、16 像素对齐精确尺寸、WebP/PNG/JPEG 输出、ICO/50MB 参考图）
- 🎬 **文生视频 / 图生视频**：`/v1/videos` 异步任务生成与进度轮询（`muse-video-2.0` / `muse-video` 自动对齐 2.0 能力：720p、6 种比例、4–30 整数秒及 20 图/5 视频/5 音频参考）
- 🔄 **异步提交轮询解耦与断点续传**：异步生图/视频任务建联上游会话（`thread_url`）后立即释放并发与账号锁，多任务可交错推进；即使网关中途关闭重启，未超时且已建联的任务也会在下次启动时自动恢复轮询并落盘结果
- ✍️ **原始提示词透传**：生图/生视频严格保留客户端原始 `prompt`，仅在末尾追加请求参数行，不强加多余模板指令
- 🎛️ **后台热配置与分页管理**：支持在设置面板直接热修改排队与各类生成超时并写回 `.env`（无需重启），任务记录/媒体库均支持后端分页与多图预览
- 📦 **账号池与文档批量导入**：支持单条 Cookie 粘贴添加，以及 `.txt` / `.json` / `.csv` / `cookies.txt` 文档批量导入
- 🌐 **账号独立代理与保活**：支持每账号独立 HTTP / SOCKS5 代理、定时会话检测与 VM 唤醒

> 完整对外接口参数与示例请查阅：[API.md](API.md)

---

## 💻 运行环境要求（Windows）

- **操作系统**：Windows 10 / Windows 11
- **Python**：Python 3.10 或更高版本（需勾选 `Add Python to PATH`）
- **浏览器**：本机已安装 Google Chrome 或 Microsoft Edge（程序会自动探测安装路径，也可在 `.env` 手动指定 `MUSE2API_CHROMIUM`）
- **FFmpeg（可选）**：仅用于在管理面板媒体库生成视频缩略图；未安装时媒体库会显示播放占位，不影响对话、生图和视频生成主功能

---

## 🚀 快速启动（Windows 本地运行）

### 方式一：一键脚本启动（推荐）

直接双击根目录下的 **`start.bat`**（或在 PowerShell 中执行 `./start.ps1`）：

1. 自动检查本机 Python 环境
2. 首次运行自动创建 `.venv` 虚拟环境并安装 `requirements.txt` 依赖
3. 若不存在 `.env`，自动从 `.env.example` 生成配置文件
4. 自动检测端口占用并接管本机残留 `muse2api` 进程（避免 Windows 双击闪退或 `WinError 10048`）
5. 启动本地服务（默认监听 `http://127.0.0.1:18610`）

首次启动后，控制台会打印自动生成的 `MUSE2API_KEY`（以 `m2a_` 开头），同时自动写入项目根目录的 `.env` 文件。

### 方式二：命令行手动启动

```powershell
# 1. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. 安装依赖
pip install -r requirements.txt

# 3. 初始化配置文件（可选，首次启动也会自动生成密钥）
copy .env.example .env

# 4. 启动服务
python app.py
```

启动成功后，在浏览器打开管理控制台：

```text
http://127.0.0.1:18610/admin
```

在右上角输入框粘贴 `.env` 中的 `MUSE2API_KEY` 并点击 **「保存」** 即可使用。

---

## 🧩 添加 Muse 账号（Cookie 添加 / 文档批量导入）

本版本聚焦本地运维，支持两种方式添加 Muse 账号：

### 方式一：通过 Cookie 粘贴添加

1. 在电脑浏览器中打开并登录 [muse.ai](https://muse.ai/)（进入聊天界面）。
2. 按 `F12` 打开开发者工具 → 切换到 **Network（网络）** 面板 → 按 `F5` 刷新。
3. 点击任意一条发往 `muse.ai` 的请求，在 **Request Headers（请求标头）** 中复制 `cookie:` 整行内容（核心必需 Cookie 为 `hatch_sess`，`hatch_vml` 为可选工作区令牌）。
4. 打开管理面板 **「账号池 → 添加 Muse 账号」**，填写可选标签并粘贴 Cookie 字符串，点击 **「导入 Cookie」**。
   - 粘贴区同样支持多行批量文本，每行格式支持：`标签 | cookie串`、`标签----cookie串` 或纯 `cookie串`。

### 方式二：通过文档批量导入

在管理面板 **「账号池 → 文档批量导入」** 中直接点击选择或拖拽文件上传，也可以通过接口 `POST /admin/accounts/import` 导入。面板内提供 **TXT / CSV / JSON 模板下载**。

支持以下文档格式（自动兼容 UTF-8 / UTF-8-BOM / GBK 编码）：

1. **TXT 文本（`.txt`）**：每行一条记录，支持以下写法（`#` 开头为空注释）：
   ```text
   muse-01 | hatch_sess=xxx; hatch_vml=yyy
   muse-02----hatch_sess=xxx; hatch_vml=yyy
   hatch_sess=xxx; hatch_vml=yyy
   ```
2. **Netscape `cookies.txt`**：自动筛选 `muse.ai` 域名下的 Cookie 并合并为 1 个账号导入。
3. **JSON 文档（`.json`）**：
   - 账号数组：`[{"label": "muse-01", "cookies": {"hatch_sess": "..."}}, {"label": "muse-02", "cookie_header": "hatch_sess=..."}]`
   - 导出备份结构：`data/accounts.json` 或 `{"accounts": [...]}`
   - 浏览器 Cookie 插件导出的 JSON 数组：`[{"name": "hatch_sess", "value": "...", "domain": ".muse.ai", "expirationDate": ...}]`
4. **CSV 表格（`.csv`）**：支持带 `label,cookie` 表头或无表头两列/单列格式。

> 导入成功后，建议在账号列表点击 **「测试」** 验证浏览器会话与额度状态。

---

## ⚙️ 环境变量配置（`.env`）

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `MUSE2API_KEY` | 自动生成 | 管理后台与对外 API 鉴权密钥（`m2a_` 开头） |
| `MUSE2API_HOST` | `127.0.0.1` | 监听地址；如需局域网其他设备调用可改为 `0.0.0.0` |
| `MUSE2API_PORT` | `18610` | HTTP 服务端口 |
| `MUSE2API_PUBLIC_BASE` | 空 | 对外返回媒体 URL 时的前缀（如 `http://192.168.1.10:18610`），留空则页面自动识别或返回相对路径 |
| `MUSE2API_CHROMIUM` | 自动探测 | Chrome / Edge / Chromium 可执行文件路径 |
| `MUSE2API_CDP_PORT` | `19210` | 本地浏览器 CDP 调试端口 |
| `MUSE2API_CONCURRENCY` | `2`（代码未配置时为 `8`） | 最大并发生成任务数；建议不超过可用健康账号数 |
| `MUSE2API_IMAGE_TIMEOUT` | `240` | 生图生成超时上限（秒）；亦可在后台设置面板热保存立即生效 |
| `MUSE2API_VIDEO_TIMEOUT` | `600` | 生视频生成超时上限（秒）；亦可在后台设置面板热保存立即生效 |
| `MUSE2API_CHAT_TIMEOUT` | `300` | 对话生成超时上限（秒）；亦可在后台设置面板热保存立即生效 |
| `MUSE2API_SUBMIT_WAIT` | `8` | 异步提交拿到上游会话链接后最少停留秒数；未出片则立即释放账号锁进入轻巡检 |
| `MUSE2API_IMAGE_POLL_DELAY` | `25` | 异步生图释放锁后等待多少秒发起**首次**轻巡检（按约 50s 出图设值；`0` 则直接用轮询间隔） |
| `MUSE2API_IMAGE_POLL_INTERVAL` | `10` | 异步生图后续每次轻巡检的间隔秒数 |
| `MUSE2API_VIDEO_POLL_DELAY` | `60` | 异步生视频释放锁后等待多少秒发起**首次**轻巡检（按约 100s 出片设值；`0` 则直接用轮询间隔） |
| `MUSE2API_VIDEO_POLL_INTERVAL` | `15` | 异步生视频后续每次轻巡检的间隔秒数 |
| `MUSE2API_POLL_REFRESH_EVERY` | `3` | 轻巡检每连续未出片多少轮后触发一次页面软刷新（设为 `0` 关闭） |
| `MUSE2API_POLL_MAX_ERRORS` | `8` | 轻巡检连续瞬时异常容错次数上限 |
| `MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS` | `0` | 是否对后台禁用账号执行静默保活（`0` 关闭，`1` 开启） |
| `MUSE2API_REF_IMAGE_LOCAL_FILES` | `0` | 是否允许参考素材读取本机文件路径（`0` 禁止，`1` 允许） |
| `MUSE2API_REF_IMAGE_PRIVATE_FETCH` | `0` | 是否允许参考素材请求内网 / `127.0.0.1` 地址（`0` 禁止，`1` 允许） |
| `MUSE2API_ESTIMATE_USAGE` | `0` | 对话接口 `usage` 是否按字符粗估（`0` 保持全 `0`，`1` 估算并附加响应头 `X-Muse2api-Usage: estimated`） |
| `MUSE2API_BUSY_RETRIES` | `3` | 上游服务过载/503 时的自动重试次数 |
| `MUSE2API_BUSY_RETRY_DELAY` | `20` | 上述重试前的等待秒数 |
| `MUSE2API_VIDEO_HEDGE` | `1` | 上游近期过载时是否启用双账号并行生成视频（`1` 开启，`0` 关闭） |

> **超时生效优先级**：单次请求体传参 `timeout` > 管理后台设置面板保存 / 系统环境变量 > `.env` 文件（手动直接修改 `.env` 需重启服务，在后台「设置 → 排队与生成时限」保存可立即热更新并写回 `.env`）。

---

## 📁 目录说明

```text
muse2api/
├── app.py                  # FastAPI 主服务与全部 API 路由（支持 python app.py 直接运行）
├── config.py               # 环境变量加载与 Windows/跨平台浏览器自动探测
├── engine.py               # 无头浏览器 CDP 自动化引擎与多图轮次提取
├── store.py                # 账号池与任务状态 JSON 持久化（含后端分页）
├── proxy.py                # 账号级 HTTP / SOCKS5 代理中继
├── thumbnails.py           # 基于 FFmpeg 的视频封面按需生成
├── generation_timing.py    # 排队时限与耗时统计
├── tools/ensure_port.py    # Windows 启动端口检查与残留进程接管
├── admin.html              # 本地 Web 管理控制台
├── start.bat / start.ps1   # Windows 一键启动脚本
├── API.md                  # 对外 API 详细参考文档
├── data/                   # 运行时数据目录（accounts.json、tasks.json、media/、profiles/）
└── tests/                  # 离线与浏览器回归测试
```

---

## 🧪 运行离线测试

在项目根目录激活虚拟环境后，可运行不消耗真实账号额度的回归测试：

```powershell
.\.venv\Scripts\python.exe tests/test_models_2_0_and_multi_image.py
.\.venv\Scripts\python.exe tests/test_chat_multimodal.py
.\.venv\Scripts\python.exe tests/test_reference_media.py
.\.venv\Scripts\python.exe tests/test_reference_limits.py
.\.venv\Scripts\python.exe tests/test_admin_pagination.py
.\.venv\Scripts\python.exe tests/test_ensure_port.py
```

---

## 🔒 隐私与声明

- 所有账号 Cookie、代理密码、任务记录与生成媒体均保存在本地 `data/` 目录中，不会上传至任何第三方服务。
- 本项目仅限本地学习与自动化测试研究使用，请遵守目标平台服务条款与当地法律法规。
