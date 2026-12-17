# MUSE2API 对外接口文档

本文档说明 `muse2api` 提供的全部对外业务 API（OpenAI 兼容接口）与账号管理接口，以及不同模型（`muse-spark`、`muse-image-2.0`、`muse-video-2.0` 及兼容别名 `muse-image` / `muse-video`）的多模态输入支持、输出参数与限制。

- **默认服务地址**：`http://127.0.0.1:18610`
- **API 前缀**：`http://127.0.0.1:18610/v1`

---

## 1. 鉴权方式

除健康检查与媒体静态下载接口（`/healthz`、`/readyz`、`/v1/media/*`）外，其余所有接口均需在 HTTP 请求头中携带 Bearer Token：

```http
Authorization: Bearer <MUSE2API_KEY>
```

`MUSE2API_KEY` 保存在项目根目录 `.env` 文件中（首次启动自动生成，格式为 `m2a_...`）。鉴权失败返回 `HTTP 401`。

---

## 2. 各模型能力与多模态支持总览

> `muse.ai` 网页端为自动路由的统一工作区模型；**`muse-image`（含 `dall-e-3` / `gpt-image-1` 等别名）已自动路由并对齐至 `muse-image-2.0`**，**`muse-video`（含 `sora` / `sora-2` / `veo-3` 等别名）已自动路由并对齐至 `muse-video-2.0`**。无论下游是否修改模型名，均直接享有 2.0 的全量能力与参数规格。

| 模型 ID | 适用接口 | 支持输入类型 | 支持输出类型 | 多模态文件传入方式 | 关键限制 |
|---|---|---|---|---|---|
| **`muse-spark`** | `POST /v1/chat/completions`<br>`POST /v1/responses` | **文本** + **图片 / 视频 / 音频 / 文档** | 文本（支持 SSE 流式 / 同步） | 1. OpenAI 标准 `messages[].content`（或 Responses `input`）内联块：`image_url` / `input_image`、`input_audio` / `audio_url`、`video_url` / `input_video`、`file` / `input_file`<br>2. 请求体顶层数组：`images`、`videos`、`audios`、`files` | • 单次最多 **10 个**文件（内联与顶层合计）<br>• 单个 **≤ 40 MiB**，总计 **≤ 100 MiB**<br>• 参考视频 **≤ 120 秒**<br>• **不支持结构化 `tool_calls`** |
| **`muse-image-2.0`**<br>*(含 `muse-image`)* | `POST /v1/images/generations`<br>`POST /v1/images/edits`<br>`POST /v1/images/tasks` | **文本** + **可选参考图片**（编辑/合成） | **1–4 张图片**（WebP 默认 / PNG / JPEG；支持 `url` 或 `b64_json`，**一轮生成多张时全部在 `data[]` 返回**） | 1. JSON 字段：`images`（或 `image` / `reference_image`）<br>2. `/v1/images/edits` `multipart/form-data`：`image` / `image[]` | • 参考图最多 **10 张**，格式 **JPEG / PNG / GIF / WebP / ICO**<br>• 单张上限 **50,000,000 字节**（约 **47.7 MiB**）<br>• 输出数量 `n`：**1–4**（默认 `1`）<br>• 比例 **1:4–4:1**；精确像素总计 **262,144–4,608,000**（每边向上取整到 16 倍数）<br>• 异步队列上限 **8 个**未完成任务 |
| **`muse-video-2.0`**<br>*(含 `muse-video`)* | `POST /v1/videos`<br>`POST /v1/videos/generations`<br>`GET /v1/videos/{task_id}` | **文本** + **可选参考图片 / 视频 / 音频** | **1 段 720p MP4 视频**（异步轮询） | JSON 字段：`images`、`videos`、`audios`（或单图 `image` / `image_url` / `reference_image`） | • 参考图片 **≤ 20 张**，参考视频 **≤ 5 段**（单段 ≤ 120 秒），参考音频 **≤ 5 段**（不支持文档）<br>• 时长 **4–30 秒整数秒**<br>• 分辨率仅 **720p**<br>• 比例 6 种：`16:9`（默认 `1280×720`）、`9:16`、`4:3`、`3:4`、`1:1`、`21:9` |

---

## 3. 基础与模型接口

### 3.1 健康检查

- `GET /healthz`（免鉴权）：返回服务存活状态 `{"status": "ok", "time": ...}`
- `GET /readyz`（免鉴权）：返回可用账号数与浏览器运行状态 `{"status": "ready"|"no_account", "accounts": ..., "browser_running": ...}`

### 3.2 获取可用模型列表

- `GET /v1/models`：返回 `muse-spark`、`muse-image`、`muse-image-2.0`、`muse-video`、`muse-video-2.0` 模型对象。

---

## 4. 对话接口（`muse-spark`，支持多模态输入）

### 4.1 Chat Completions（`POST /v1/chat/completions`）

兼容 OpenAI Chat Completions 协议，支持纯文本与多模态文件理解（图片识图、视频理解、音频听写/理解、PDF/Word 文档解读），支持同步返回与 SSE 流式打字机输出。

**主要请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `model` | string | 否 | `"muse-spark"` | 模型名称 |
| `messages` | array | 是（或传 `prompt`/媒体） | `[]` | 消息数组；`content` 可为字符串，或包含文本与多模态块的数组 |
| `images` / `videos` / `audios` / `files` | array | 否 | `null` | 请求体顶层附加的参考素材数组（与 `messages` 中内联媒体按顺序合并计算总数） |
| `stream` | boolean | 否 | `false` | `true` 时返回标准 `text/event-stream`（`data: {...}` / `data: [DONE]`） |
| `stream_options` | object | 否 | `null` | 支持 `{"include_usage": true}`，流结束前补发 `usage` 分片 |
| `timeout` | integer | 否 | `MUSE2API_CHAT_TIMEOUT` (300) | 单次对话超时秒数 |

**`messages[].content` 支持的多模态内容块格式：**

- 文本：`{"type": "text", "text": "..."}`（或 `input_text`）
- 图片：`{"type": "image_url", "image_url": {"url": "https://... 或 data:image/png;base64,..."}}`（或 `input_image`）
- 视频：`{"type": "video_url", "video_url": {"url": "https://... 或 data:video/mp4;base64,..."}}`（或 `input_video`）
- 音频：`{"type": "input_audio", "input_audio": {"data": "<base64>", "format": "mp3|wav|m4a|ogg|flac|aac|opus"}}` 或 `{"type": "audio_url", "audio_url": {"url": "..."}}`
- 文档：`{"type": "file", "file": {"file_url": "https://..."}}` 或 `{"type": "file", "file": {"file_data": "data:application/pdf;base64,..."}}`（或 `input_file`）

> **关于 `usage` 与 `tools` 的限制**：
> - muse.ai 网页不返回真实 token 计数，默认 `usage` 全为 `0`；设置 `MUSE2API_ESTIMATE_USAGE=1` 后按字符粗估并附加响应头 `X-Muse2api-Usage: estimated`。
> - muse.ai 网页助手不支持结构化 `tool_calls`（Agent 自动调工具）；请求传入 `tools` 字段不会报错，默认忽略工具声明按普通问答返回。

**Python 示例（OpenAI SDK 多模态识图 + 流式对话）：**

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18610/v1", api_key="m2a_your_key")

resp = client.chat.completions.create(
    model="muse-spark",
    messages=[
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "请描述这张图片的内容并分析构图风格"},
                {"type": "image_url", "image_url": {"url": "https://example.com/photo.jpg"}},
            ],
        }
    ],
    stream=False,
)
print(resp.choices[0].message.content)
```

**音频 / 视频 / 文档多模态对话示例（JSON）：**

```json
{
  "model": "muse-spark",
  "messages": [
    {
      "role": "user",
      "content": [
        {"type": "text", "text": "总结这段视频的画面变化，并结合音频内容给出配音评价"},
        {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}},
        {"type": "audio_url", "audio_url": {"url": "https://example.com/voice.mp3"}}
      ]
    }
  ]
}
```

### 4.2 Responses API（`POST /v1/responses`）

兼容新版 OpenAI Responses 协议，同样支持纯文本及多模态参考素材输入。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | string | 否 | 默认 `"muse-spark"` |
| `input` | string / array | 是 | 文本字符串，或包含消息/多模态块（`input_text`、`input_image`、`input_audio`、`video_url`、`input_file`）的列表 |
| `instructions` | string | 否 | 等效系统指令 |
| `images` / `videos` / `audios` / `files` | array | 否 | 顶层附加参考素材列表 |
| `stream` | boolean | 否 | `true` 时输出 `response.created`、`response.output_text.delta`、`response.completed` 等 SSE 事件 |
| `timeout` | integer | 否 | 超时秒数 |

---

## 5. 图像生成与编辑接口（`muse-image-2.0` / `muse-image`）

> - **`muse-image` 与 `muse-image-2.0` 能力完全对齐**：下游沿用 `model="muse-image"`（或 `dall-e-3`、`gpt-image-1`、`flux`、`midjourney`）时直接享有 2.0 全部规格。
> - **一轮多图全部返回**：无论指定 `n=2..4` 还是模型单轮自主产出多张图片，网关都会等待当前对话轮次完整结束，将本轮生成的所有图片落盘并**全部放入 `data[]` 数组返回**（含原图分辨率提取）。
> - **提示词原样透传**：网关不添加多余前缀或改写客户 `prompt`；仅当指定了数量(`n>1`)、比例、像素尺寸、格式或 `extra` 时，在末尾追加 `参数：...`（未传任何额外参数时完全原样发送）。

### 5.1 同步 / 异步文生图（`POST /v1/images/generations`）

**主要请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `prompt` | string | 是 | — | 原始画面描述提示词（网关原样透传，保留 `@图片1`、`[图1]` 等写法） |
| `model` | string | 否 | `"muse-image"` | 支持 `"muse-image-2.0"` / `"muse-image"`（等效别名如 `muse-image-2`、`dall-e-3`、`gpt-image-1`） |
| `n` | integer | 否 | `1` | 输出数量，支持 **`1`–`4`** |
| `aspect_ratio` | string | 否 | `null` | 支持 **`1:4` 到 `4:1`** 任意比例（兼容全角冒号如 `"9：16"`、`"16:9"`、`"3:4"`） |
| `size` | string | 否 | `"auto"` | `"auto"`（约 2.6MP 以内）或精确像素 `"宽x高"`（如 `"1024x1024"`、`"1080x1920"`）；总像素 **`262,144–4,608,000`**，校验时每边自动**向上取整到 16 的倍数**（如 `1080x1920` 对齐为 `1088x1920`） |
| `output_format` / `format` | string | 否 | `"webp"` | 输出格式：**`"webp"`**（默认）、**`"png"`**、**`"jpeg"`**（支持 `"jpg"`） |
| `response_format` | string | 否 | `"url"` | `"url"` 返回媒体地址；`"b64_json"` 返回 Base64 编码 |
| `images` | array | 否 | `null` | 有序参考图片数组（最多 **10 张**，限 JPEG/PNG/GIF/WebP/ICO，单张 ≤ **50,000,000 字节**；不支持视频/音频/文档） |
| `async` | boolean | 否 | `false` | 设为 `true` 时直接创建异步任务并返回 HTTP `202` |
| `timeout` | integer | 否 | `MUSE2API_IMAGE_TIMEOUT` | 单次请求生成时限（`1`~`86400` 秒；优先级高于 `.env` 与后台全局配置） |

**成功响应示例（单轮产出多图、`response_format="url"`）：**

```json
{
  "created": 1790148495,
  "output_format": "webp",
  "data": [
    {
      "revised_prompt": "一只戴宇航头盔的柴犬",
      "url": "/v1/media/img_abc123_1.webp",
      "size": "1024x1024",
      "kind": "image",
      "bytes": 54210,
      "output_format": "webp",
      "width": 1024,
      "height": 1024
    },
    {
      "revised_prompt": "一只戴宇航头盔的柴犬",
      "url": "/v1/media/img_abc123_2.webp",
      "size": "1024x1024",
      "kind": "image",
      "bytes": 56840,
      "output_format": "webp",
      "width": 1024,
      "height": 1024
    }
  ]
}
```
> 若配置了 `MUSE2API_PUBLIC_BASE`，`url` 将自动拼接完整绝对地址；未配置时返回 `/v1/media/...` 相对路径。

### 5.2 异步生图任务（推荐长任务/多图使用）

- **创建任务**：`POST /v1/images/tasks`
  - 请求体与 `/v1/images/generations` 相同；支持可选请求头 `Idempotency-Key` 防止重复提交（同键同参数返回已有任务，同键不同参数返回 `409`；排队上限 **8 个**未结束图片任务，超出返回 `429`）。
  - 返回 `HTTP 202`：`{"id": "task_xxx", "task_id": "task_xxx", "object": "image.task", "status": "queued", "progress": 0, "created_at": ...}`
- **轮询结果**：`GET /v1/images/tasks/{task_id}`
  - `status` 取值：`queued` → `processing` → `completed` / `failed`。
  - 完成后会在任务顶层返回完整 `data[]`（含本轮全部图片）、`url`（首图地址）及 `urls`（全部地址列表）。

### 5.3 图像编辑 / 图生图（`POST /v1/images/edits`）

支持 `multipart/form-data`（可重复提交同名 `image` 字段，最多 10 张）和 `application/json` 两种方式，同样支持 `model="muse-image-2.0"`、`n`（1–4）、`size`、`aspect_ratio`、`output_format` 与多图返回：

```powershell
curl.exe -X POST "http://127.0.0.1:18610/v1/images/edits" `
  -H "Authorization: Bearer m2a_your_key" `
  -F "prompt=保留主体，把背景改为霓虹夜景" `
  -F "image=@subject.png" `
  -F "image=@style.png"
```

---

## 6. 视频生成接口（`muse-video-2.0` / `muse-video`，异步）

> - **`muse-video` 与 `muse-video-2.0` 能力完全对齐**：下游沿用 `model="muse-video"`（或 `sora`、`sora-2`、`veo`、`veo-3`、`kling`、`runway`）均直接享有 2.0 全量多模态参考上限、时长、分辨率与 6 种画幅比例支持。
> - **提示词原样透传**：网关原样保留调用方的 `prompt`（例如 `参考图@图片1 生成一段时尚VLOG视频，OOTD风格`），**不会自动加入"第一帧参考图""严禁历史图片"等多余约束话术**，仅在末尾附加规范化的 `参数：比例 ...，时长 ... 秒，分辨率 720p`。

### 6.1 创建视频任务（`POST /v1/videos` 或 `POST /v1/videos/generations`）

**请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `prompt` | string | 是 | — | 视频内容与运镜原始提示词（支持 `@图片1`、`[图1]`、`[视频1]`、`[音频1]` 等写法，原样透传） |
| `model` | string | 否 | `"muse-video"` | 支持 `"muse-video-2.0"` / `"muse-video"`（等效别名如 `muse-video-2`、`sora-2`、`veo-3`） |
| `n` | integer | 否 | `1` | 输出数量，固定为 **`1`**（传入其他值返回 `HTTP 400`） |
| `duration` / `seconds` | integer / string | 否 | `6` | 期望时长，支持 **`4`–`30` 整数秒**（兼容数字及 `"20s"`、`"20秒"` 字符串） |
| `aspect_ratio` / `size` | string | 否 | `"16:9"` | 仅支持 6 种画幅：**`"16:9"`** (`1280x720`，默认)、**`"9:16"`** (`720x1280`，兼容 `"9：16"`)、**`"4:3"`** (`960x720`)、**`"3:4"`** (`720x960`)、**`"1:1"`** (`720x720`)、**`"21:9"`** (`1680x720`) |
| `resolution` | string | 否 | `"720p"` | 仅支持 **`"720p"`** |
| `images` | array | 否 | `null` | 参考图片，最多 **20 张** |
| `videos` | array | 否 | `null` | 参考视频，最多 **5 段**（单段时长 ≤ 120 秒） |
| `audios` | array | 否 | `null` | 参考音频，最多 **5 段** |
| `timeout` | integer | 否 | `MUSE2API_VIDEO_TIMEOUT` | 单次请求生成时限（秒；优先级高于 `.env` 与后台全局配置） |

**返回示例：**

```json
{"id": "task_xyz789", "task_id": "task_xyz789", "object": "video.task", "status": "queued", "progress": 10, "created_at": 1790148495}
```

### 6.2 查询视频任务状态（`GET /v1/videos/{task_id}`）

**完成返回示例：**

```json
{
  "id": "task_xyz789",
  "object": "task",
  "kind": "video",
  "status": "completed",
  "progress": 100,
  "url": "/v1/media/vid_xyz789.mp4",
  "video": {"url": "/v1/media/vid_xyz789.mp4"},
  "result": {
    "url": "/v1/media/vid_xyz789.mp4",
    "filename": "vid_xyz789.mp4",
    "bytes": 3241890,
    "kind": "video"
  }
}
```

---

## 7. 参考文件输入通用规范与限制

所有多模态模型接口按模型维度执行以下附件校验与安全策略：

1. **数量与大小上限**：
   - `muse-spark`（对话理解）：单次最多 **10 个**文件；单个 **≤ 40 MiB**，总计 **≤ 100 MiB**（支持图片/视频/音频/文档）。
   - `muse-image-2.0` / `muse-image`：最多 **10 张**参考图片，仅限 **JPEG / PNG / GIF / WebP / ICO**，单张上限 **50,000,000 字节**（约 47.7 MiB）。
   - `muse-video-2.0` / `muse-video`：参考图片最多 **20 张**、参考视频最多 **5 段**、参考音频最多 **5 段**（合计 ≤ 30 个），单文件 **≤ 40 MiB**（参考视频时长 **≤ 120 秒**；不支持文档）。
2. **支持格式**：
   - **图片**：`jpg` / `jpeg` / `png` / `gif` / `webp` / `ico`（`muse-image-2.0` / `muse-image` 严格限定这 5 种；`muse-spark` 与 `muse-video` 另支持 `heic` / `heif` / `avif`）
   - **视频**：`mp4` / `mov` / `webm` / `3gp`（**时长必须 ≤ 120 秒**，且需含可解析的正数时长元数据）
   - **音频**：`mp3` / `wav` / `m4a` / `ogg` / `flac` / `aac` / `opus`
   - **文档**：`pdf` / `doc` / `docx`（仅 `muse-spark` 支持）
3. **传入形式与安全策略**：
   - 支持公网 `http://` / `https://` URL、Data URL（`data:<mime>;base64,...`）、原始 Base64 字符串，或对象形式（`{"url": "..."}`、`{"image_url": "..."}`、`{"video_url": "..."}`、`{"audio_url": "..."}`、`{"file_url": "..."}`）。
   - **默认安全限制**：出于防 SSRF 与本地文件泄露考虑，默认禁止传递本机磁盘路径和内网/回环地址（如 `http://127.0.0.1:18610/v1/media/...`）。仅在完全可信的本地单人环境中，才可在 `.env` 中显式设置 `MUSE2API_REF_IMAGE_LOCAL_FILES=1` 或 `MUSE2API_REF_IMAGE_PRIVATE_FETCH=1`。
   - 对策略拒绝、格式不符、超限、视频超时长或下载失败的情况，均在任务入队前直接返回 **`HTTP 400`**。

---

## 8. 媒体资源接口

- `GET /v1/media/{name}`（免鉴权）：下载或流式读取已落盘的生成图片/视频文件
- `GET /v1/media/{name}/thumbnail`（免鉴权）：获取视频文件的首帧 JPEG 缩略图（需本机安装 `ffmpeg`）

---

## 9. 账号与运维管理接口（需 Bearer 鉴权）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/admin/status` | 获取服务版本、账号池统计、队列设置、浏览器状态 |
| `GET` | `/admin/accounts` | 获取账号列表（不含 Cookie 明文与代理密码） |
| `POST` | `/admin/accounts` | 通过 Cookie 添加账号（支持 `cookies`、`cookie_header` 或 `batch` 多行文本，可选 `proxy`） |
| `POST` | `/admin/accounts/import` | 通过上传文档批量导入账号（`multipart/form-data`，字段 `file`，可选 `default_label`、`proxy`） |
| `GET` | `/admin/accounts/import-template` | 下载批量导入模板（`?fmt=txt` / `csv` / `json`） |
| `PATCH` | `/admin/accounts/{id}` | 修改账号 `label`、`enabled` 或 `proxy` |
| `DELETE` | `/admin/accounts/{id}` | 删除指定账号 |
| `POST` | `/admin/accounts/{id}/cookies` | 覆盖更新指定账号的 Cookie |
| `POST` | `/admin/accounts/{id}/test` | 启动浏览器真实检测账号会话并尝试刷新额度 |
| `POST` | `/admin/accounts/{id}/quota` | 查询账号剩余额度 |
| `POST` | `/admin/accounts/{id}/proxy/test` | 测试账号独立 HTTP/SOCKS5 代理连通性与会话 |
| `POST` | `/admin/accounts/{id}/keepalive` | 对单个账号执行静默会话保活 |
| `POST` | `/admin/accounts/keepalive` | 触发全账号池保活 |
| `GET` | `/admin/generation-queue` | 获取排队时限配置 |
| `PUT` | `/admin/generation-queue` | 更新排队时限（`{"queue_timeout": 3600}`，0 为不限） |
| `GET` / `PUT` | `/admin/timeouts` | 查询 / 热更新排队与各模型生成超时（立即生效并持久化写回 `.env`） |
| `GET` | `/admin/tasks` | 查询生成任务列表（支持分页 `?page=1&page_size=20&status=all|completed|processing|failed`） |
| `DELETE` | `/admin/tasks/{tid}` | 删除单条任务记录 |
| `POST` | `/admin/tasks/clear` | 清理历史任务记录（`{"keep": 0}`） |
| `GET` | `/admin/media` | 列出媒体库文件（支持分页 `?page=1&page_size=15&kind=all|image|video`） |
| `POST` | `/admin/media/delete` | 批量删除媒体文件（`{"names": [...]}`） |
| `DELETE` | `/admin/media/{name}` | 删除单个媒体文件 |
| `GET` | `/admin/apikey` | 查看当前 API Key 与接入 URL |
| `POST` | `/admin/apikey/rotate` | 重新生成并立即切换新 API Key（写回 `.env`） |

### 9.1 超时配置优先级与热更新

- **参数生效优先级（从高到低）**：
  1. **单次 API 请求体中的 `timeout` 字段**（优先级最高）
  2. **管理后台热更新 / 进程环境变量**（`PUT /admin/timeouts` 会同步更新运行中进程与 `.env`）
  3. **`.env` 配置文件**（仅在服务启动时读取一次，手动编辑 `.env` 后需重启服务生效）
  4. **代码内置默认值**（生图 `240` 秒、生视频 `600` 秒、对话 `300` 秒、排队 `3600` 秒）
- **`PUT /admin/timeouts` 请求体示例（字段均可选）：**
  ```json
  {"queue_timeout": 3600, "video_timeout": 1800, "image_timeout": 300, "chat_timeout": 300}
  ```

### 9.2 异步提交轮询解耦、轻巡检参数与重启断点恢复

- **提交与轮询解耦**：对于 `/v1/images/tasks`、`async=true` 的 `/v1/images/edits` 与 `/v1/videos`（含 `/v1/videos/generations`）等异步生成任务，网关在上游建立新会话并跳转到 `https://muse.ai/thread/<uuid>` 后立即持久化 `thread_url` 与 `deadline_ts`（同步释放并发槽位与账号锁），随后在后台按可配置周期轻量化巡检该会话页面直至媒体卡片落地，避免多任务串行阻塞与长生成误判。
- **支持同一账号连续提交多任务**：账号锁（`AccountPoolManager`）与并发槽仅在"浏览器提交打开页面~获取 `thread_url`"和"单轮 1~2 秒巡检 DOM"时短时持有；一旦任务 A 提交完成并释放锁，**同一个账号即可继续接收任务 B/C 的提交**（多账号池优先轮转其它空闲号，单账号或高并发时直接复用同一账号，各任务按各自 `thread_url` 独立追踪；实际同时生成上限以 `muse.ai` 上游单号并发与 `MUSE2API_CONCURRENCY` 为准）。
- **`.env` 可配轻巡检参数**（修改 `.env` 后重启生效，当前生效值可在 `GET /admin/status` 的 `config` 字段查看）：
  - `MUSE2API_SUBMIT_WAIT=8`（提交拿链后最短原地等待秒数）
  - `MUSE2API_IMAGE_POLL_DELAY=25`、`MUSE2API_IMAGE_POLL_INTERVAL=10`（按生图约 50s 完成：约 `8s` 提交释放，等 `25s` 首查后每 `10s` 巡检）
  - `MUSE2API_VIDEO_POLL_DELAY=60`、`MUSE2API_VIDEO_POLL_INTERVAL=15`（按视频约 100s 完成：约 `8s` 提交释放，等 `60s` 首查后每 `15s` 巡检）
  - `MUSE2API_POLL_REFRESH_EVERY=3`（每未出片 3 轮触发一次页面刷新，设 `0` 关闭）、`MUSE2API_POLL_MAX_ERRORS=8`（轻巡检连续容错次数）
- **网关重启自动断点续传**：若网关在任务生成中途重启，下次启动 `_startup()` 会扫描 `data/tasks.json` 中尚未结束、已记录 `thread_url` 且尚未超过 `deadline_ts` 的任务（对应账号仍处于启用状态），自动在后台恢复对该会话页面的轮询并拉取最终结果；未及创建上游会话或已超过超时期限的历史任务则会按失败收尾。
- **状态详情字段**：在 `GET /admin/tasks` 与后台「任务记录 → 详情弹窗」中，已建联的异步任务会附带 `thread_url` 链接，方便直接核对上游网页端生成结果。
