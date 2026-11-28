# 运维指南

[返回 README](../README.md)。以下命令在已配置好的 Linux 部署目录执行；修改数据权限需要 root。备份、恢复与迁移见 [备份与恢复](backup-restore.md)。

## 日常检查

```sh
docker compose ps                                  # admin 与 public 应为 healthy
docker compose logs --tail=100 admin
docker stats --no-stream $(docker compose ps -q)
```

管理页顶部的「运行状态」显示「运行正常」时可以正常写入；显示「需要恢复」说明存储存在未完成操作，按下一节处理。

## 一致性与失败恢复

SQLite 只由管理容器访问，开启 WAL、FULL 同步、外键和 5 秒 busy timeout；整个数据目录持有进程级独占锁，不能启动第二个写入实例。API 写操作另有进程内串行锁。

发布先写同目录临时文件，`fsync` 后 `os.replace`，随后同步目录。数据库与文件系统不具备共同事务，因此先提交操作意图，再修改发布文件，最后标记完成。重置 Token 先撤销旧文件，再发布新文件；已撤销的旧 Token 不会在重启恢复中重新启用。删除先撤下发布文件，再删除私有文件及元数据。

首次建库会写入 `data/db/.initialized`，旧部署在启动时补写。数据库缺失或版本为零且已有标记、私有配置、发布文件或备份时，启动会停止。保留整个数据目录，核实挂载并从加密备份恢复。有效数据库中的未知私有目录移入 `data/quarantine/`，运维人员可人工核查。运行期间修复当前文件时，仍存在的损坏条目也会移入隔离区，保留原有字节或符号链接。当前私有版本损坏仍会阻止管理端启动。

若启动日志提示“配置 <ID> 的当前版本 <N> 文件缺失或校验失败”，可按以下步骤修复这一份文件：

1. 停止 admin 并保存整个 `data` 目录的副本，保留 SQLite 的 WAL 文件和损坏文件供核查。
2. 在部署目录以只读方式打开 `sqlite3 -readonly data/db/manager.sqlite3`，运行 `SELECT version, size, sha256 FROM versions WHERE config_id='<ID>' AND version=<N>;`，将占位符换成日志中的配置 ID 和版本号。
3. 从保留的历史版本或已验证的加密备份中取回候选文件。用 `sha256sum` 和 `wc -c` 核对候选文件与上一步的摘要和字节数。只有完全匹配的原始文件才能用于单文件修复；找不到匹配文件时，使用完整备份恢复流程。
4. 确认 `data/private/<ID>/versions` 及其父目录都是真实目录。将核对过的文件以 UID/GID `10001:10001`、权限 `0600` 写入该目录中的新临时文件，再重命名为 `<N>.yaml`。复核目标文件的 SHA-256，运行 `docker compose up -d --wait admin` 并检查健康状态。

请勿手工换回旧的 `manager.sqlite3`。需要恢复旧状态时，使用加密备份恢复流程，它会更换全部订阅 Token。

启动先核对当前版本与历史表的版本号、大小和摘要，再检查磁盘版本和发布凭据。发现非删除状态的配置缺少版本目录、跨越当前版本的更新文件，或数据库及待重放操作均未登记的 Token 发布文件时，管理端停止启动，保留这些文件供核查。仅多出下一版本文件符合提交前中断的情况，该文件移入 `data/quarantine/`。检查通过后才重放未完成操作、校验当前私有文件、修复发布副本并清理历史及临时文件。0.5.0 还会核对外部 Token 见证。重置、删除和启停状态的整体回退会阻止启动；仅版本内容回退不改变指纹。恢复失败则拒绝启动；运行中存储失败后暂停写入，界面提示需恢复，健康检查失败。修正磁盘或权限问题后：

```sh
docker compose restart admin
docker compose ps
```

单独的公开容器仍会服务已存在的发布文件。**未返回成功的撤销操作不能视为已经完成**；管理端在撤销前崩溃时，旧文件可能在恢复前仍可读取。需要紧急阻止读取且无法恢复时，先 `docker compose stop public`，修复后先恢复 admin，再启动 public。

成功保证适用于操作完成后发起的新请求；已经开始的下载及用户已下载的副本无法撤回。Nginx 禁用打开文件缓存、ETag 和按修改时间返回的 304，避免同秒更新误用旧内容。

## 外部 Token 见证

`state/token-witness.json` 保存配置 ID、Token 和启停状态的整体指纹，权限为 0600。提交数据库之前先落盘候选指纹，提交后将它记为正式指纹。重启时程序核对数据库并自动收敛中断的提交。首次部署或从旧版升级时按当前数据库建立见证，日志事件为 `token_witness_initialized`。把 `state/` 放在 `data/` 的回滚范围之外。单独丢失见证后会重新信任当前数据库。

出现“与最近一次 Token 变更记录不一致”时，优先恢复正确的近期数据，或用加密归档恢复。只有在人工核实当前数据库并明确接受其中全部链接（包括可能曾撤销的链接）后，才可重建信任：停止 admin 和 public，保存 `data/`、`published/`、`state/` 的受限副本，移走 `state/token-witness.json`，将旧的外部发布目录移到受保护的位置并创建空发布目录。运行 `sudo sh scripts/init-data.sh` 后先启动 admin，确认配置和发布结果再启动 public。保留本机边缘待同步队列。

## 升级与回退

升级前：

1. 在管理页创建并下载一份加密备份，见 [备份与恢复](backup-restore.md)。
2. 保留当前源代码、Compose 文件和镜像。每个版本使用自己的应用镜像标签（见 `compose.yaml` 中 admin 的 `image`），不要把不同版本覆盖成同一个标签，以便回退。
3. 已有部署首次升级到默认项目名为 `yaml-config-manager` 的版本时，运行 `docker compose ls --all`，按部署目录核对现有项目的 `NAME`。在原部署目录的 `.env` 中将 `COMPOSE_PROJECT_NAME` 设为这个值，继续使用原目录和 `data` 挂载。这样下次 `up` 会更新原有容器，恢复脚本也会操作同一项目。

升级：

```sh
git fetch --tags
git checkout v新版本
sudo sh scripts/check-compose-project.sh
docker compose build admin
docker compose stop public admin
sudo sh scripts/init-data.sh
docker compose up -d --wait
docker compose ps
```

从 0.4.x 升级到 0.5.0 时，`init-data.sh` 创建与 `data/` 同级的 `published/` 和 `state/`。首次启动会从私有版本重建发布文件并清理旧 `data/published/`。迁移若遇到待完成的 Token 重置或删除，会先从两个发布目录撤下对应旧文件并落盘，再完成数据库操作。此时中断可直接重启 admin 续作。nginx 只挂载外部公开目录。升级前先用原版本完成仍在进行的恢复。

回退到 0.4.x 前停止两个服务，切回旧代码和 Compose 文件，运行旧版 `init-data.sh` 创建 `data/published/`，再启动 admin 和 public。外部目录可保留。若回退期间改动了配置集合、Token 或启停状态，再次升级前请按上一节的人工核实步骤移走旧见证并重建公开副本。边缘已登记的旧链接仍会被 Worker 拦截。

部署完成后，请刷新所有已打开的管理页，再复制订阅链接或修改配置。0.3.x 的旧标签页可能从新版响应复制出字面值 `undefined`；遇到这种情况，刷新页面后重新点击「复制订阅链接」。

数据库 schema 当前为 2；从 schema 1 启动时会在事务中自动迁移。旧程序不能打开新 schema，程序也会拒绝未知 schema。0.4.0 沿用 schema 2 和加密归档格式 v1，已用 0.3.1 生成的归档实测恢复。因此回退时使用保存的旧版本代码、Compose 和旧镜像并保持相同 data 挂载；若新版本发生过不兼容的 schema 迁移，必须按发布说明恢复升级前的备份，不能强行让旧程序打开新数据。

依赖与基础镜像的更新方法见 [贡献指南](../CONTRIBUTING.md)。

## 排障

| 现象 | 检查方向 |
|---|---|
| admin 启动失败 | 环境变量、data UID/权限、磁盘空间、第二个写入实例、数据库版本或文件校验 |
| 管理端 401 | Access 应用 AUD、Team Domain、允许策略、用 `timedatectl status` 或 `chronyc tracking` 核对系统时间（JWT 时钟容差 60 秒）、JWT 是否传到源站 |
| 管理端 403 | Origin 与域名是否一致、CSRF 刷新是否成功；多标签页可同时使用 |
| 管理端 409 / 428 | 刷新配置，核对最新修改后再提交；自建客户端需提供对应的前置条件 |
| 管理端 503 | JWKS 连通性（缓存过期后需重新获取公钥）、磁盘/权限导致的待恢复操作，或正在创建备份快照；不要绕过认证 |
| 上传 413/422 | 大小、UTF-8、YAML mapping、语法或解析资源限制 |
| 上传 429 | 等当前上传完成后重试 |
| 订阅 404 | 链接是否完整/大小写正确、配置是否启用、Token 是否已重置、文件是否存在及可读 |
| 源站可读，客户端失败 | 订阅域名是否被 Access、WAF/Bot Challenge、缓存规则或 Worker 覆盖 |
| 更新后仍旧内容 | 客户端刷新、Cloudflare Bypass、响应不应为 HIT、是否用了旧链接 |
| 备份失败或恢复报错 | 见 [备份与恢复](backup-restore.md) 的「中断、续作与故障对照」 |

## 日志与遥测

公开服务故意不记录包含 URL 的访问/错误日志；管理端关闭访问日志，FastAPI 的请求遥测也明确禁用，避免外部 telemetry 配置收集内容或身份。使用健康检查、`nginx -t` 和请求状态码排障，不要为了排障打开请求日志，也不要把真实订阅链接写进 shell 历史或公开日志。
