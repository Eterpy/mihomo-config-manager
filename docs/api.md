# 接口说明

[返回 README](../README.md)。管理 API 与管理页共用同一套认证；公开订阅端只提供只读下载。

## 认证与通用要求

所有管理页面、静态资源、`/openapi.json` 和 `/api/*` 都要求：

- `Host` 与 `ADMIN_HOSTNAME` 完全一致，否则返回 400。
- 请求头 `Cf-Access-Jwt-Assertion` 携带有效的 Cloudflare Access JWT。服务端独立校验 RS256 签名、issuer、audience、有效期和非空的 `sub`，不信任邮箱等身份头。公钥只从 `CF_ACCESS_TEAM_DOMAIN` 获取。

写请求（POST、PUT、PATCH、DELETE）另外要求：

- `Origin` 等于 `https://ADMIN_HOSTNAME`。
- 请求头 `X-CSRF-Token` 携带与当前身份绑定的签名凭据，有效期 12 小时。每个标签页可独立使用。管理端重启或凭据过期后，收到 403 且 `code=csrf` 时调用 `GET /api/csrf` 更新凭据，再重试一次。Origin 校验失败需修正请求来源。

本项目只在浏览器登录场景下验证过。用 Access 服务令牌等非交互方式调用时，需自行确认签发的 JWT 带有非空的 `sub`，否则会被拒绝。

其他限制：

- 上传请求体上限为 `MAX_UPLOAD_MIB` 加 64 KiB，其他请求为 64 KiB。
- 同一时间只处理一个上传，并发上传返回 429，并带 `Retry-After: 2`。
- 备份快照阶段的写请求返回 503。列表、详情、订阅链接、当前及历史预览可并发读取。当前预览读文件失败时会核对版本号，若已更新则重读一次新版本，若配置已删除则返回 404。文件仍不可用或校验失败时返回 503。按版本号预览只读取指定版本。
- 所有响应带 `Cache-Control: private, no-store` 和严格的 CSP；不提供 `/docs`、`/redoc` 交互文档。

## 管理端点

| 方法 | 路径 | 请求 | 成功响应 |
|---|---|---|---|
| GET | `/api/csrf` | — | `{"csrf_token": "..."}` |
| GET | `/api/status` | — | `ready`、`max_upload_bytes`、`history_versions`、`snapshotting`、`edge_revocation`（见下文） |
| GET | `/api/configs` | — | 配置列表 |
| POST | `/api/configs` | multipart：`file`（必填，`.yaml`/`.yml`），可选 `name`（≤100 字符，默认取去除空白的文件主名前 100 字符）、`description`（≤2000 字符） | 201，配置对象 |
| GET | `/api/configs/{id}` | — | 配置对象 |
| POST | `/api/configs/{id}/subscription-link` | Origin 和 CSRF | `{"subscription_url": "..."}`；快照期间可读 |
| GET | `/api/configs/{id}/preview` | — | 当前版本原始内容，`text/plain` |
| PUT | `/api/configs/{id}/content` | multipart 只接受 `file`；必填查询参数 `expected_current_version` 为正整数 | 新版本的配置对象，沿用原订阅 URL；传入版本与当前版本不符时返回 409；内容相同且当前私有文件完整时，先检查并修复已启用的公开副本，再返回 409、`code=unchanged`，不生成新版本 |
| PATCH | `/api/configs/{id}` | JSON：必填 `expected_updated_at`，仅提交有改动的 `name`、`description` | 配置对象 |
| POST | `/api/configs/{id}/enable` | 查询参数 `expected_updated_at` | 配置对象；当前私有文件缺失或损坏时返回 409、`code=current_invalid`，不提交修改 |
| POST | `/api/configs/{id}/disable` | 查询参数 `expected_updated_at` | 配置对象 |
| POST | `/api/configs/{id}/rotate-token` | 查询参数 `expected_updated_at` | 配置对象；通过链接接口领取新 URL。已启用配置的当前私有文件缺失或损坏时返回 409、`code=current_invalid`，Token 保持不变 |
| DELETE | `/api/configs/{id}` | 查询参数 `expected_updated_at` | 204，同时删除历史版本 |
| GET | `/api/configs/{id}/versions` | — | 版本列表，新版本在前 |
| GET | `/api/configs/{id}/versions/{version}/preview` | — | 该版本原始内容 |
| POST | `/api/configs/{id}/versions/{version}/rollback` | JSON：`{"expected_current_version": 2}` | 配置对象；当前版本已变化或目标就是当前版本时返回 409；目标版本内容与当前版本相同且当前私有文件完整时返回 409、`code=unchanged` |
| GET | `/api/backups` | — | `items`、`used_bytes`、`quota_bytes`、`max_bytes`。归档目录无法完整扫描时返回 503，已有任务保留上次状态 |
| POST | `/api/backups` | JSON：`{"password": "16–256 个字符的单行密码"}` | 202，备份任务对象；绑定存储离线或不匹配时返回 503，保留原任务记录 |
| GET | `/api/backups/{id}` | — | 备份任务对象 |
| GET / HEAD | `/api/backups/{id}/download` | 可选 `Range`、`If-Range` | 完整文件 200，单段范围 206，无法满足范围 416；HEAD 仅返回响应头。归档未完成、缺失或 SHA-256 不符时返回 409 |
| DELETE | `/api/backups/{id}` | — | 204，已在核验过的原备份存储上清理归档和明文暂存；任务进行中返回 409，存储离线、标识不符或清理失败时返回 503 并保留记录供重试 |

配置和备份任务的 `{id}` 为 UUID。未登记归档使用列表给出的 `file-…` ID，仅供手动删除。`{version}` 的范围为 1 到 2⁶³−1。不要把真实备份密码写进 shell 历史或脚本。备份 ID 不是下载凭据，下载同样需要登录。

备份下载支持 `bytes=start-end`、`bytes=start-` 和 `bytes=-suffix`。首次下载先校验完整归档。同一管理进程内，GET、HEAD 和并发分段请求共享成功的校验结果；文件被替换、大小或时间戳改变，或管理端重启后会重新计算 SHA-256。成功响应带 `Accept-Ranges: bytes` 和由 SHA-256 构成的强 ETag。206 返回所选区间的 `Content-Range` 与长度；416 返回 `Content-Range: bytes */总长度`。多段请求或 `If-Range` 不匹配时返回完整文件。

状态为 `failed`、错误码为 `archive_missing` 或 `archive_corrupt` 的任务，若原备份盘上有同名普通文件、实际大小与创建记录一致且原摘要有效，列表项会包含只读字段 `can_reverify: true`。GET、HEAD 或单段 Range 下载该任务时，服务检查完整文件的大小与 SHA-256，通过后将任务恢复为 `ready` 并清除错误码。完整性校验失败返回 409 并登记 `archive_corrupt`；临时读取故障返回 503，可恢复权限后重试。列表刷新只读取文件元数据。

上传和回滚都先检查版本前置条件。若当前私有文件损坏且需要保留为历史，服务依次校验本次提交的内容、已启用配置的公开副本、同配置同摘要的历史版本。公开副本不可读时继续查找历史。找到大小和 SHA-256 均匹配的普通文件后，服务隔离损坏条目，修复旧版本并生成新版本。候选均缺失或不匹配时返回 409、`code=current_invalid`。若因权限或读取故障无法核验候选，提交前返回 503，可修正权限后直接重试或补传原文。若新版本已提交而发布失败，按待恢复提示修正权限并重启管理端。

`HISTORY_VERSIONS=0` 时，补传匹配的原文也会先修复当前文件并保存损坏条目。若新版本写盘后、数据库提交前中断，重启可以继续使用已修复的原版本。上传不同内容时可直接更新，新版本提交后清理过期文件，过期的异常目录和符号链接移入隔离区。

上传、回滚、启用和重置 Token 需要可安全打开的私有版本目录。目录缺失、类型或权限异常时返回 503，并提示检查挂载或离线恢复。目录正常的已停用配置即使当前文件损坏也可以重置 Token。

### 返回对象

**配置对象**：`id`、`name`、`description`、`filename`、`size`、`sha256`、`version`、`enabled`、`status`（`ready` / `pending` / `deleting`）、`created_at`、`updated_at`。订阅凭据只在按需读取链接时返回。

**版本对象**：`config_id`、`version`、`filename`、`size`、`sha256`、`created_at`、`source_version`（由回滚生成时为来源版本，否则为空）、`is_current`。

**备份任务对象**：`id`、`status`（`queued` / `snapshotting` / `encrypting` / `ready` / `failed` / `unregistered`）、`created_at`、`size`、`sha256`、`error_code`。

## 错误

API 错误返回 `detail`。文件名按解码后的字符数计，最长 255 字符；相关错误码为 `filename_invalid`、`filename_too_long` 或 `name_invalid`。上传和改名的说明最多 2000 个字符，允许换行、回车和制表符，其他控制字符或超长说明返回 422 和 `description_invalid`。对已有配置执行修改时，使用上次读取的版本号或原样传回 `updated_at`（查询参数需 URL 编码）；过期返回 409、`code=stale` 和 `current` 配置对象。重新读取、核对后再提交。

| 状态码 | 含义 |
|---|---|
| 400 | 请求格式错误或管理域名不匹配 |
| 401 | 缺少或无效的 Access JWT |
| 403 | Origin 或 CSRF 校验失败 |
| 404 | 资源不存在 |
| 409 | 名称冲突、版本已变化（`code=stale`）、内容相同（`code=unchanged`）、启用或重置已启用配置的 Token 时当前文件损坏、更新时缺失应保留的原文（后两种为 `code=current_invalid`）、任务状态不允许 |
| 413 | 超过大小限制 |
| 422 | 参数或 YAML 校验失败 |
| 428 | 仅缺少版本或修改时间前置条件。配置 ID 等字段同时不合法时返回 422 |
| 429 | 已有上传或备份任务在执行 |
| 503 | 认证公钥暂不可用、存储需要恢复或正在创建快照 |

`GET /api/status` 的 `edge_revocation` 对象包含 `enabled`、待同步数量 `pending`、是否已有条目等待超过两分钟 `overdue`、本次运行最近成功时间 `last_success_at` 和不含凭据的 `last_error`。只有配置的签名推送端点会收到摘要。

## OpenAPI 与健康检查

- `GET /openapi.json`：需要 JWT，标注了各端点的认证与 CSRF 要求。
- `GET /healthz`：只接受来自容器内回环地址的请求，供 Compose 健康检查使用，外部访问返回 404。

## 公开订阅端

订阅域名只提供：

```text
GET|HEAD /s/<64 位小写十六进制 Token>/profile.yaml
```

对有效订阅，普通 GET 返回 200 和完整的原始 YAML 字节，HEAD 返回对应的响应头。响应带 `Cache-Control: private, no-store, max-age=0`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`。Nginx 禁用 ETag、按修改时间返回的 304 和分段下载。带 `If-None-Match: *` 的请求返回 304 和空正文，`If-Unmodified-Since` 早于文件修改时间时返回 412。其他路径、查询参数、编码变体和方法一律返回 404。停用、重置 Token 或删除后，旧路径同样返回 404。
