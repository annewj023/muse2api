# MUSE2API 对外接口文档

本文档说明 `muse2api` 提供的全部对外业务 API（OpenAI 兼容接口）以及账号管理接口。

- **默认服务地址**：`http://127.0.0.1:18610`
- **API 前缀**：`http://127.0.0.1:18610/v1`

---

## 1. 鉴权方式

除健康检查与媒体静态下载接口（`/healthz`、`/readyz`、`/v1/media/*`）外，其余所有接口均需在 HTTP 请求头中携带 Bearer Token：

```http
Authorization: Bearer <MUSE2API_KEY>
```

`MUSE2API_KEY` 保存在项目根目录 `.env` 文件中（首次启动自动生成，格式为 `m2a_...`）。如果未配置或为空则跳过校验；鉴权失败返回 `HTTP 401`。

---

## 2. 基础与模型接口

### 2.1 健康检查

- `GET /healthz`（免鉴权）：返回服务存活状态
  ```json
  {"status": "ok", "time": 1790148495}
  ```
- `GET /readyz`（免鉴权）：返回可用账号数与浏览器运行状态
  ```json
  {"status": "ready", "accounts": 2, "browser_running": true}
  ```

### 2.2 获取可用模型列表

- `GET /v1/models`

返回已声明的 3 个核心模型：

| 模型 ID | 能力说明 | 适用接口 |
|---|---|---|
| `muse-spark` | 文本 / 代码对话（支持流式） | `/v1/chat/completions`、`/v1/responses` |
| `muse-image` | 文生图 / 图生图编辑 | `/v1/images/generations`、`/v1/images/edits`、`/v1/images/tasks` |
| `muse-video` | 文生视频 / 图生视频 | `/v1/videos` |

> **模型名兼容映射**：为方便各类 OpenAI / Anthropic 客户端直接接入，传入 `gpt-4o`、`gpt-5`、`claude-sonnet-4`、`deepseek-chat`、`gemini-2.5-pro`、`dall-e-3` 等常见模型名会自动映射或透传路由。

---

## 3. 对话接口

### 3.1 Chat Completions（`POST /v1/chat/completions`）

完全兼容 OpenAI Chat Completions 协议，支持同步返回与 SSE 流式打字机输出。

**主要请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `model` | string | 否 | `"muse-spark"` | 模型名称 |
| `messages` | array | 是（或传 `prompt`） | `[]` | 标准消息数组，支持 `system` / `developer` / `user` / `assistant` |
| `stream` | boolean | 否 | `false` | `true` 时返回标准 `text/event-stream`（`data: {...}` / `data: [DONE]`） |
| `stream_options` | object | 否 | `null` | 支持 `{"include_usage": true}`，结束前补发 `usage` 分片 |
| `timeout` | integer | 否 | `MUSE2API_CHAT_TIMEOUT` (300) | 单次对话超时秒数 |

> **关于 `usage` 与 `tools`**：
> - muse.ai 网页不返回真实 token 计数，默认 `usage` 全为 `0`；设置 `MUSE2API_ESTIMATE_USAGE=1` 后按字符粗估并附加响应头 `X-Muse2api-Usage: estimated`。
> - muse.ai 网页助手不支持结构化 `tool_calls`；请求传入 `tools` 字段不会报错，默认忽略工具声明按普通问答返回。

**Python 示例（OpenAI SDK）：**

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18610/v1", api_key="m2a_your_key")
resp = client.chat.completions.create(
    model="muse-spark",
    messages=[{"role": "user", "content": "写一个 Python 快速排序"}],
    stream=False,
)
print(resp.choices[0].message.content)
```

### 3.2 Responses API（`POST /v1/responses`）

兼容新版 OpenAI Responses 协议（纯文本输入/输出子集）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | string | 否 | 默认 `"muse-spark"` |
| `input` | string / array | 是 | 文本字符串或消息项列表 |
| `instructions` | string | 否 | 等效系统指令 |
| `stream` | boolean | 否 | `true` 时输出 `response.created`、`response.output_text.delta`、`response.completed` 等 SSE 事件 |
| `timeout` | integer | 否 | 超时秒数 |

---

## 4. 图像生成与编辑接口

### 4.1 同步 / 异步文生图（`POST /v1/images/generations`）

**主要请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `prompt` | string | 是 | — | 画面描述提示词 |
| `model` | string | 否 | `"muse-image"` | 模型名 |
| `size` / `aspect_ratio` | string | 否 | 自动 | 画幅比例，如 `"1:1"`、`"16:9"`、`"9:16"`、`"4:3"`、`"3:4"` |
| `response_format` | string | 否 | `"url"` | `"url"` 返回媒体地址；`"b64_json"` 返回 Base64 编码 |
| `images` | array | 否 | `null` | 有序参考素材数组（支持多张图片或混放音视频/文档，不可与旧版单图字段混用） |
| `videos` / `audios` / `files` | array | 否 | `null` | 附加参考视频 / 音频 / 文档列表 |
| `async` | boolean | 否 | `false` | 设为 `true` 时直接创建异步任务并返回 HTTP `202` |
| `timeout` | integer | 否 | `MUSE2API_IMAGE_TIMEOUT` (240) | 生成时限（1~600 秒） |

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

### 4.2 异步生图任务（推荐长任务使用）

- **创建任务**：`POST /v1/images/tasks`
  - 请求体与 `/v1/images/generations` 相同；支持可选请求头 `Idempotency-Key` 防止重复提交（同键同参数返回已有任务，同键不同参数返回 `409`；排队上限 8 个未结束图片任务，超出返回 `429`）。
  - 返回 `HTTP 202`：
    ```json
    {"id": "task_xxx", "task_id": "task_xxx", "object": "image.task", "status": "queued", "progress": 0, "created_at": 1790148495}
    ```
- **轮询结果**：`GET /v1/images/tasks/{task_id}`
  - `status` 取值：`queued` → `processing` → `completed` / `failed`。
  - `completed` 时返回包含 `data` 数组（格式同 `/v1/images/generations`）与 `url`。

### 4.3 图像编辑 / 图生图（`POST /v1/images/edits`）

支持 `multipart/form-data`（可重复提交同名 `image`、`video`、`audio`、`file` 文件字段）和 `application/json` 两种方式：

```powershell
curl.exe -X POST "http://127.0.0.1:18610/v1/images/edits" `
  -H "Authorization: Bearer m2a_your_key" `
  -F "prompt=保留主体，把背景改为霓虹夜景" `
  -F "image=@subject.png" `
  -F "image=@style.png"
```

---

## 5. 视频生成接口（异步）

### 5.1 创建视频任务（`POST /v1/videos` 或 `POST /v1/videos/generations`）

**请求参数（JSON）：**

| 字段 | 类型 | 必填 | 默认值 | 说明 |
|---|---|---|---|---|
| `prompt` | string | 是 | — | 视频内容与运镜描述 |
| `duration` | integer | 否 | `6` | 期望时长（秒），如 `5`、`6`、`8`、`10`（实际成片以 Muse 输出为准） |
| `size` / `aspect_ratio` | string | 否 | 自动 | `"16:9"`、`"9:16"`、`"1:1"` 等 |
| `resolution` | string | 否 | `null` | 附加画质描述 |
| `images` | array | 否 | `null` | 单张首帧图或多张参考图片（未混用其他媒体时第一张作为主要起始画面） |
| `videos` / `audios` / `files` | array | 否 | `null` | 参考视频 / 音频 / 文档 |
| `timeout` | integer | 否 | `MUSE2API_VIDEO_TIMEOUT` (600) | 生成时限（秒） |

**返回示例：**

```json
{"id": "task_xyz789", "task_id": "task_xyz789", "object": "video.task", "status": "queued", "progress": 10, "created_at": 1790148495}
```

### 5.2 查询视频任务状态（`GET /v1/videos/{task_id}`）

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

## 6. 参考素材规格限制

所有生图、图像编辑与生视频接口共用以下参考素材规范（与 muse.ai 网页端一致）：

- **总数量**：单次请求最多 **10 个**素材（`images` + `videos` + `audios` + `files` 合计）
- **体积上限**：单个文件不超过 **40 MiB**，总大小不超过 **100 MiB**
- **支持格式**：
  - 图片：`jpg` / `png` / `gif` / `webp` / `heic` / `heif` / `avif`
  - 视频：`mp4` / `mov` / `webm` / `3gp`（时长不超过 120 秒）
  - 音频：`mp3` / `wav` / `m4a` / `ogg` / `flac` / `aac` / `opus`
  - 文档：`pdf` / `doc` / `docx`
- **传入形式**：公网 URL、Data URL（`data:image/png;base64,...`）、Base64 字符串，或 `{"url": "..."}` / `{"image_url": "..."}` 对象。出于安全策略，默认禁止传递本机文件路径和内网/回环 URL（`127.0.0.1`），如需允许需在 `.env` 中显式设置 `MUSE2API_REF_IMAGE_LOCAL_FILES=1` 或 `MUSE2API_REF_IMAGE_PRIVATE_FETCH=1`。

---

## 7. 媒体资源接口

- `GET /v1/media/{name}`（免鉴权）：下载或流式读取已落盘的生成图片/视频文件
- `GET /v1/media/{name}/thumbnail`（免鉴权）：获取视频文件的首帧 JPEG 缩略图（需本机安装 `ffmpeg`）

---

## 8. 账号与运维管理接口（需 Bearer 鉴权）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/admin/status` | 获取服务版本、账号池统计、队列设置、浏览器状态 |
| `GET` | `/admin/accounts` | 获取账号列表（不含 Cookie 明文与代理密码） |
| `POST` | `/admin/accounts` | 通过 Cookie 添加账号（支持 `cookies`、`cookie_header` 或 `batch` 多行文本） |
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

### 8.1 通过接口批量上传文档导入账号示例

```powershell
curl.exe -X POST "http://127.0.0.1:18610/admin/accounts/import" `
  -H "Authorization: Bearer m2a_your_key" `
  -F "default_label=batch" `
  -F "file=@accounts.txt"
```

成功返回示例：

```json
{
  "added": [
    {"id": "a1b2c3d4e5f6", "label": "muse-01", "cookie_count": 4, "expires_at": 1790312800}
  ],
  "count": 1,
  "essential_missing": [],
  "warning": ""
}
```
