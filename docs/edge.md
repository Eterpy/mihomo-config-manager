# Cloudflare 边缘撤销名单

0.5.0 的公开目录和 Token 见证保护只换回 `data/` 的情形。如果 VPS 可能整机回退，可以额外把重置或删除的旧 Token 摘要同步到 Cloudflare。Worker 在订阅请求抵达 Tunnel 前查询 SQLite Durable Object，已登记的链接返回 404。此选项默认关闭。

## 部署

1. 在 Cloudflare 核对该账号的 Workers 请求、Durable Objects 请求和存储额度。每次规范订阅 GET 或 HEAD 都触发一次边缘查询。SQLite Durable Objects 支持 Workers Free 和 Paid，配额按账号套餐计算。[Durable Objects 价格与额度](https://developers.cloudflare.com/durable-objects/platform/pricing/) · [Workers 限制](https://developers.cloudflare.com/workers/platform/limits/)
2. 保留现有订阅域名的代理 DNS、Tunnel 路由和 Bypass cache 规则。Worker 使用同一域名的 **Route**；校验通过后 `fetch(request)` 继续送往该域名原来的源站。同一订阅不能另有可直达源站的公开入口。管理域名继续使用原有的 Access 配置。[Workers Routes](https://developers.cloudflare.com/workers/configuration/routing/routes/)
3. 在自己的电脑安装受 Wrangler 支持的 Node.js，在源码目录运行以下命令。在新文件中取消 `routes` 的注释，用实际订阅主机名和区域名替换占位符。保留同一个 Worker 名称、Durable Object 绑定和迁移历史，重新部署时沿用已有名单。

   ```sh
   cd edge
   cp wrangler.toml.example wrangler.toml
   npx wrangler login
   npx wrangler deploy
   npx wrangler secret put REVOCATION_SECRET
   ```

4. 使用密码管理器生成至少 32 个随机字节，例如用 `openssl rand -hex 32` 生成后安全保存。在 Wrangler 的隐藏提示中填入密钥，并在服务器权限为 0600 的 `.env` 中设置 `EDGE_REVOCATION_SECRET` 为同一字符串，`EDGE_REVOCATION_URL` 为 `https://实际订阅域名/__mcm/revocations`。两项须一起填写或一起留空。切勿把密钥放进 Wrangler 配置、命令参数、工单或版本库。
5. 在服务器执行 `docker compose up -d --wait --force-recreate admin` 使容器重新读取环境，再执行 `docker compose exec admin python -m app.edge_check`。自检对随机摘要发起签名查询，并输出本机待同步条数。用测试配置重置链接后，待同步条数应回到零。保持源站和边缘流量日志关闭，避免订阅路径进入日志或跟踪系统。

## 同步和可用性

- 开启后，重置和删除先在源站撤下旧文件，将 Token 的 SHA-256 写入 `state/edge-revocations.json`，再完成数据库操作。队列只含摘要及入队时间，不进入数据库或加密备份。停用允许重新启用，因此停用不入队。
- 后台每批发送最多 500 条，对原始 JSON 字节使用 HMAC-SHA256 签名。两端需校时，容许误差 300 秒。成功响应的 `accepted` 表示确认的批次长度，`added` 表示实际新增条数，`total` 为名单总数。重复推送只确认已有记录。网络或确认失败时，从 5 秒逐步退避至 5 分钟。管理页显示同步状态，超过 2 分钟仍待同步时提示数量。只有边缘确认成功的撤销才能跨整机回退生效。
- 查询异常或超过 1.5 秒，默认 `FAIL_MODE = "open"`，请求继续访问源站。若需要查询失败时也拒绝访问，设为 `"closed"` 并重新部署；故障期间正常订阅也会返回 404。Worker 与 Durable Object 都不缓存或记录原始 Token。
- 开启之前的撤销没有历史摘要可补录。整机回退仍可能恢复已停用的链接和旧配置内容。加密归档恢复会在源站重新生成所有 Token。仅因同机恢复而失效的旧链接不会自动登记到边缘；若整机回退到恢复前，这些链接可能恢复访问。迁移并验证新服务器后，如需永久封禁旧服务器当前全部 Token，在旧服务器停止配置变更，确认它使用同一边缘名单，然后执行 `docker compose exec admin python -m app.edge_revoke_all` 并按提示输入 `REVOKE ALL`。部分批次中断后可重复运行。
- 清空服务器两个环境变量并重建 admin 即可停用新推送。已同步记录继续由同一路由拦截。完全移除边缘检查时移除 Worker 路由；删除 Durable Object 存储会丢失名单。轮换共享密钥时同步更新 Worker secret 和服务器环境，失败期间保留的队列会重试。
