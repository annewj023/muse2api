# MUSE2API 对外接口文档

本文档说明 `muse2api` 提供的全部对外业务 API（OpenAI 兼容接口）与账号管理接口，以及不同模型（`muse-spark`、`muse-image`、`muse-video`）的多模态输入支持与限制。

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

> `muse.ai` 网页端为自动路由的统一工作区模型，以下三个模型 ID 分别对应其三类核心能力（常用别名如 `gpt-4o`、`gpt-5`、`claude-sonnet-4`、`dall-e-3` 会自动映射或透传）。

| 模型 ID | 适用接口 | 支持输入类型 | 支持输出类型 | 多模态文件传入方式 | 关键限制 |
|---|---|---|---|---|---|
| **`muse-spark`** | `POST /v1/chat/completions`<br>`POST /v1/responses` | **文本** + **图片 / 视频 / 音频 / 文档** | 文本（支持 SSE 流式 / 同步） | 1. OpenAI 标准 `messages[].content`（或 Responses `input`）内联块：`image_url` / `input_image`、`input_audio` / `audio_url`、`video_url` / `input_video`、`file` / `input_file`<br>2. 请求体顶层数组：`images`、`videos`、`audios`、`files` | • 单次最多 **10 个**文件（内联与顶层合计）<br>• 单个 **≤ 40 MiB**，总计 **≤ 100 MiB**<br>• 参考视频 **≤ 120 秒**<br>• **不支持结构化 `tool_calls`** |
| **`muse-image`** | `POST /v1/images/generations`<br>`POST /v1/images/edits`<br>`POST /v1/images/tasks` | **文本** + **图片 / 视频 / 音频 / 文档** | 图片（`url` 或 `b64_json`） | 1. JSON 字段：`images`、`videos`、`audios`、`files`（或单图 `image` / `reference_image`，不可与 `images` 混用）<br>2. `/v1/images/edits` 的 `multipart/form-data`：`image`、`video`、`audio`、`file` 字段 | • 单次最多 **10 个**文件（全部字段合计）<br>• 单个 **≤ 40 MiB**，总计 **≤ 100 MiB**<br>• 参考视频 **≤ 120 秒**<br>• 异步队列上限 **8 个**未完成图片任务 |
| **`muse-video`** | `POST /v1/videos`<br>`POST /v1/videos/generations`<br>`GET /v1/videos/{task_id}` | **文本** + **图片 / 视频 / 音频 / 文档** | 视频（异步任务，返回 MP4 地址） | JSON 字段：`images`、`videos`、`audios`、`files`（或单图 `image` / `image_url` / `reference_image`，不可与 `images` 混用） | • 单次最多 **10 个**文件（全部字段合计）<br>• 单个 **≤ 40 MiB**，总计 **≤ 100 MiB**<br>• 参考视频 **≤ 120 秒**<br>• 仅支持异步创建 + 轮询结果 |

---

## 3. 基础与模型接口

### 3.1 健康检查

- `GET /healthz`（免鉴权）：返回服务存活状态 `{"status": "ok", "time": ...}`
- `GET /readyz`（免鉴权）：返回可用账号数与浏览器运行状态 `{"status": "ready"|"no_account", "accounts": ..., "browser_running": ...}`

### 3.2 获取可用模型列表

- `GET /v1/models`：返回 `muse-spark`、`muse-image`、`muse-video` 三个模型对象。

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

## 5. 图像生成与编辑接口（`muse-image`）

### 5.1 同步 / 异步文生图（`POST /v1/images/generations`）

**主要请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `prompt` | string | 是 | — | 画面描述提示词（多图时可用 `[图1]`、`[图2]` 指代顺序） |
| `model` | string | 否 | `"muse-image"` | 模型名 |
| `size` / `aspect_ratio` | string | 否 | 自动 | 画幅比例，如 `"1:1"`、`"16:9"`、`"9:16"`、`"4:3"`、`"3:4"` |
| `response_format` | string | 否 | `"url"` | `"url"` 返回媒体地址；`"b64_json"` 返回 Base64 编码 |
| `images` | array | 否 | `null` | 有序参考素材数组（不可与 `image` / `reference_image` 混用） |
| `videos` / `audios` / `files` | array | 否 | `null` | 附加参考视频 / 音频 / 文档列表 |
| `async` | boolean | 否 | `false` | 设为 `true` 时直接创建异步任务并返回 HTTP `202` |
| `timeout` | integer | 否 | `MUSE2API_IMAGE_TIMEOUT` (240) | 生成时限（`1`~`600` 秒） |

**成功响应示例（`response_format="url"`）：**

```json
{
  "created": 1790148495,
  "data": [
    {
      "revised_prompt": "一只戴宇航头盔的柴犬",
      "url": "/v1/media/img_abc123.webp",
      "size": "1:1",
      "kind": "image",
      "bytes": 54210
    }
  ]
}
```
> 若配置了 `MUSE2API_PUBLIC_BASE`，`url` 将自动拼接完整绝对地址；未配置时返回 `/v1/media/...` 相对路径。

### 5.2 异步生图任务（推荐长任务使用）

- **创建任务**：`POST /v1/images/tasks`
  - 请求体与 `/v1/images/generations` 相同；支持可选请求头 `Idempotency-Key` 防止重复提交（同键同参数返回已有任务，同键不同参数返回 `409`；排队上限 **8 个**未结束图片任务，超出返回 `429`）。
  - 返回 `HTTP 202`：`{"id": "task_xxx", "task_id": "task_xxx", "object": "image.task", "status": "queued", "progress": 0, "created_at": ...}`
- **轮询结果**：`GET /v1/images/tasks/{task_id}`
  - `status` 取值：`queued` → `processing` → `completed` / `failed`。

### 5.3 图像编辑 / 图生图（`POST /v1/images/edits`）

支持 `multipart/form-data`（可重复提交同名 `image`、`video`、`audio`、`file` 字段，最多 10 个文件、20 个表单字段）和 `application/json` 两种方式：

```powershell
curl.exe -X POST "http://127.0.0.1:18610/v1/images/edits" `
  -H "Authorization: Bearer m2a_your_key" `
  -F "prompt=保留主体，把背景改为霓虹夜景" `
  -F "image=@subject.png" `
  -F "image=@style.png"
```

---

## 6. 视频生成接口（`muse-video`，异步）

### 6.1 创建视频任务（`POST /v1/videos` 或 `POST /v1/videos/generations`）

**请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `prompt` | string | 是 | — | 视频内容与运镜描述（混放多类型参考时支持 `[图N]`、`[视频N]`、`[音频N]`、`[文档N]`） |
| `duration` | integer | 否 | `6` | 期望时长（秒），如 `5`、`6`、`8`、`10`（实际成片以 Muse 输出为准） |
| `size` / `aspect_ratio` | string | 否 | 自动 | `"16:9"`、`"9:16"`、`"1:1"` 等 |
| `resolution` | string | 否 | `null` | 附加画质描述 |
| `images` | array | 否 | `null` | 单张首帧图或多张参考素材（全为图片时第一张作主要起始画面；不可与 `image`/`image_url`/`reference_image` 混用） |
| `videos` / `audios` / `files` | array | 否 | `null` | 参考视频 / 音频 / 文档 |
| `timeout` | integer | 否 | `MUSE2API_VIDEO_TIMEOUT` (600) | 生成时限（秒） |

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

所有多模态模型接口（`muse-spark` 对话、`muse-image` 生图/编辑、`muse-video` 生视频）共用以下附件校验与安全策略：

1. **数量上限**：单次请求最多 **10 个**参考文件（对话中 `messages`/`input` 内联块与顶层 `images`/`videos`/`audios`/`files` 合计；生图/视频所有字段合计），超出返回 `HTTP 400`。
2. **大小上限**：单个文件不超过 **40 MiB**，全部文件合计不超过 **100 MiB**，超出返回 `HTTP 400`。
3. **支持格式**：
   - **图片**：`jpg` / `jpeg` / `png` / `gif` / `webp` / `heic` / `heif` / `avif`
   - **视频**：`mp4` / `mov` / `webm` / `3gp`（**时长必须 ≤ 120 秒**，且需含可解析的正数时长元数据）
   - **音频**：`mp3` / `wav` / `m4a` / `ogg` / `flac` / `aac` / `opus`
   - **文档**：`pdf` / `doc` / `docx`
4. **传入形式与安全策略**：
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
| `GET` | `/admin/tasks` | 查询最近生成任务列表 |
| `DELETE` | `/admin/tasks/{tid}` | 删除单条任务记录 |
| `POST` | `/admin/tasks/clear` | 清理历史任务记录（`{"keep": 0}`） |
| `GET` | `/admin/media` | 列出媒体库所有文件 |
| `POST` | `/admin/media/delete` | 批量删除媒体文件（`{"names": [...]}`） |
| `DELETE` | `/admin/media/{name}` | 删除单个媒体文件 |
| `GET` | `/admin/apikey` | 查看当前 API Key 与接入 URL |
| `POST` | `/admin/apikey/rotate` | 重新生成并立即切换新 API Key（写回 `.env`） |
