# SCC_TT

轻量级 Webhook 接收与留存服务：Python + FastAPI + SQLite，无需安装独立数据库服务。

## 设计范围

本项目**只负责接收和持久化 Webhook**，不做推送、不做事件去重、不提供查询/统计/管理 API。

- 日志接收接口：`POST /scc_msoc/log`，默认监听 `0.0.0.0:8081`；另提供手机资产查询与 WAF 封禁统一入口。
- MSOC 接口只接收 UTF-8 JSON 对象，不限制键名、字段数量或 JSON 值类型。
- 按北京时间自然月自动分表：`webhook_YYYYMM`。
- 月表使用原始三列：`id`、`content`（完整请求正文）、`received_at`。旧表及历史记录保持不变。
- SQLite WAL、`synchronous=FULL`、busy timeout。
- 有界异步接收队列 + 批量事务写入，降低高流量下逐条提交的开销。
- **只有数据库批量事务提交成功后，才向发送方返回 HTTP 200**。队列满时施加背压，不丢弃内存队列中的请求；数据库故障返回 HTTP 503。

## MSOC 请求体、长文本和历史数据兼容

`POST /scc_msoc/log` 接收任意 JSON 对象（键值对），包括空对象 `{}`、`{"logdata":"..."}`、多字段对象或包含嵌套对象、数组、数字、布尔值及 null 的对象。没有必填业务字段。纯文本、无法解析的 JSON 返回 400；顶层数组、字符串、数字等非对象 JSON 返回 422。保留 Bearer 校验（已配置 Token 时）、最大请求体大小、非零字节及 UTF-8 检查。为兼容旧发送方，含未转义换行或制表符的可修复 JSON 仍会规范成合法 JSON。

SQLite 仍然按月写入 `webhook_YYYYMM`，`content` 保存完整正文，不新增业务字段列，不迁移历史数据。SCC_CVE 继续从 `content` 读取并处理日志。

## Linux 部署

支持 **Python 3.9**，不需要升级 Python。部署脚本会固定安装兼容 Python 3.9 的 FastAPI/Uvicorn 版本。

一键部署（自动克隆、创建虚拟环境、安装依赖、在服务器本地生成 Token、nohup 后台启动）：

```bash
curl -fsSL https://raw.githubusercontent.com/miaoyongsen/SCC_TT/main/deploy.sh -o deploy.sh && bash deploy.sh install
```

默认安装到 `~/SCC_TT`。SQLite 是 Python 标准库，无需安装数据库服务。

默认数据库：`data/webhook.db`；日志：`logs/nohup.log` 和 `logs/service.log`。

## 发送示例

```bash
curl -X POST http://127.0.0.1:8081/scc_msoc/log \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer your-secret' \
  -d '{"logdata":"告警详情：发现异常登录\n告警分析：疑似异常访问\n处置建议：检查来源"}'
```

成功响应只表示数据已经提交到 SQLite：

```json
{"ok":true,"received_at":"2026-11-10T16:00:00.000+08:00","persisted":true}
```

## 配置

见 `.env.example`：

- `PORT`：监听端口，默认 8081。
- `WEBHOOK_TOKEN`：部署时在服务器本地生成并写入 `.env`；不会从 GitHub 下载，也不会提交到仓库。
- `MAX_BODY_BYTES`：单个请求最大字节数，默认 50 MiB（52428800 字节）。超过返回 413；接收采用分块计数，避免无界读取。部署更新时把旧版默认的 10 MiB 升级到 50 MiB，但保留其他自定义限额。
- `QUEUE_MAX_SIZE`：内存队列上限，默认 5000。
- `BATCH_SIZE`：单次批量写入最大条数，默认 200。
- `BATCH_WAIT_MS`：批量等待窗口，默认 10 毫秒。
- `DATA_DIR`、`LOG_DIR`：数据和日志目录。

## 高流量与可靠性说明

- 使用**单 Uvicorn Worker**，由一个后台写入协程串行批量写 SQLite；不要直接增加 Worker 数量。
- 请求进入有界队列后等待批量事务提交，再返回成功。队列满时请求会等待，形成背压。
- SQLite 仍然是单写者数据库。批量事务能降低每条请求单独提交的开销，但吞吐量最终受磁盘 I/O 限制。
- 若进程在请求入队后、事务提交前崩溃，该请求不会收到成功响应；发送端应对非 2xx/超时进行重试。由于本项目不做去重，发送方重试可能形成重复记录，按需求原样保留。
- 建议使用稳定磁盘、定期备份数据库，并通过 HTTPS 反向代理接入公网。
- Public 仓库不要提交真实 Token、生产数据、数据库文件或日志。

## 一键部署与 nohup 常驻运行

在 Linux 服务器执行下面一条命令即可自动克隆仓库、创建虚拟环境、安装依赖、在服务器本地生成随机 Webhook Token，并通过 `nohup` 后台启动（默认安装到当前用户的 `~/SCC_TT`）：

```bash
curl -fsSL https://raw.githubusercontent.com/miaoyongsen/SCC_TT/main/deploy.sh -o deploy.sh && bash deploy.sh install
```

脚本支持：

```bash
bash ~/SCC_TT/deploy.sh status   # 查看状态
bash ~/SCC_TT/deploy.sh logs     # 实时查看日志
bash ~/SCC_TT/deploy.sh restart # 重启
bash ~/SCC_TT/deploy.sh stop    # 停止
bash ~/SCC_TT/deploy.sh update  # 拉取最新代码、更新依赖并重启
```

服务 PID 保存在 `run/uvicorn.pid`，nohup 日志保存在 `logs/nohup.log`。应用日志保存在 `logs/service.log`。部署脚本默认单 Worker，避免多个进程并发写同一个 SQLite 文件。脚本会在首次部署时仅在服务器本地生成随机 `WEBHOOK_TOKEN`，保存在权限为 600 的 `~/SCC_TT/.env` 中；更新代码时会保留现有 Token。


### 接收响应与异步入库

接口通过 Bearer Token 校验后，将请求放入有界内存队列，由后台线程批量写入 SQLite。**只有 SQLite 事务成功提交后，接口才返回 HTTP 200**（包含 `persisted=true`）。如果数据库写入失败，接口返回 HTTP 503，不会向发送方谎报持久化成功；队列满时会产生背压，等待队列空间。发送方应对超时或 503 进行重试，并使用事件标识处理可能发生的重复投递。日志中的 `webhook accepted` 表示进入队列，`SQLite batch committed` 表示事务提交完成。

## 手机资产查询和 WAF 封禁统一入口

统一使用 `/waf_ip/update`，旧地址 `/scc_asset/query` 已移除。GET 将参数放在 URL 中，POST 使用 JSON 正文，也可单独将 `route` 放在 URL 中。`route` 必填且只能出现一次，缺失、未知或混用两种业务的字段返回 422。两套外部密钥保持独立。建议使用 HTTPS 和 POST，避免在访问记录中留下密钥。

| route | 其他必填参数 | 操作 |
| --- | --- | --- |
| `asset` | `key`、`search` | 查询资产并推送至企业微信 |
| `waf` | `token`、`block_ip` | 提交 WAF 封禁申请 |

已有 WAF 调用需补充 `route=waf`。更新时执行 `bash deploy.sh update` 以重启服务。

### WAF 封禁

`route=waf` 时，`GET /waf_ip/update` 与 `POST /waf_ip/update`，两种方式均支持逗号分隔多个 IP/CIDR。
SCC_TT 只负责验证客户端 WAF Token、验证 IP/CIDR 格式、请求 SCC 8000 的
`POST /api/v1/waf/requests` 并将其 **JSON 响应和 HTTP 状态码** 直接返回调用方。
不改动 `/scc_msoc/log`，也不向 SCC_TT 的 SQLite 写 WAF 请求。

配置在 **8081 所在服务器** 的本地 `.env`（永远不要提交真实 Token 到 GitHub）：

```ini
WAF_TOKEN=由deploy.sh首次或更新时自动生成的公网侧Token
SCC_API_TOKEN=填写SCC_8000的backend/.env中的API_TOKEN
SCC_WAF_URL=http://127.0.0.1:8000/api/v1/waf/requests
```

如果 SCC 8000 不在同一台机器上，将 `SCC_WAF_URL` 改成可连通的
SCC **内网** 地址；确保该链路不经过公开不可信网络。部署后重启 8081 服务以加载新配置。

### GET（支持多个 IP）

```bash
curl -G 'https://你的8081域名/waf_ip/update' \\
  --data-urlencode 'route=waf' \\
  --data-urlencode 'block_ip=192.0.2.25/32,192.0.2.26/32' \\
  --data-urlencode 'token=你在8081配置的WAF_TOKEN'
```

### POST（一个或多个 IP）

```bash
curl -X POST 'https://你的8081域名/waf_ip/update' \\
  -H 'Content-Type: application/json' \\
  -d '{"route":"waf","block_ip":"192.0.2.25/32,192.0.2.26/32","token":"你在8081配置的WAF_TOKEN"}'
```

成功时返回 SCC 原始 JSON，例如 `{"code":0,"data":{"client_request_id":"scc_is_202611240001","status":"已提交，待回执", ...}}`。
其中「已提交，待回执」仅表示 SCC 已提交封禁申请，不表示 WAF 已完成封禁。

- 无效客户端 Token：401；缺少 Token / IP 或 IP 格式错误：422；未配置服务端 Token：503。
- SCC 返回业务错误：保留 SCC 的 HTTP 状态和 JSON 内容。
- SCC 无法连接：502；等待 SCC 超时：504（**结果可能未知**，禁止盲目自动重试，避免重复封禁单）。
- GET 会产生真实封禁动作，并且 Token 出现在 URL 中；请务必使用 HTTPS，注意负载均衡器和代理访问日志的 URL 脱敏，避免浏览器直接打开链接、自动预取或缓存。
- 8081 自身的 HTTP 请求日志不会记录 query string 或请求体；不会记录这两个 Token。
- 请限制 `/waf_ip/update` 的公网来源、调用频率，并保证 `SCC_API_TOKEN` 只能被服务器进程读取。

已移除 tcpdump 自动抓包及 NETWORK_DEBUG 配置。常规 HTTP 请求日志继续写入 `logs/http_requests.log`。8081 不再限制 IP 条目数为 100，但单次请求仍受 `block_ip` 20,000 字符校验和 HTTP URL/请求体实际长度限制；SCC 8000 也有相同的 20,000 字符字段限制。

## 在服务器排查 MSOC 告警

在安装目录执行以下命令。若自定义了 LOG_DIR，请替换日志路径。

```bash
tail -n 100 -F logs/msoc.log
grep -h '失败' logs/msoc.log | tail -n 50
grep -hF 'ticket=300-123 ' logs/msoc.log*
```

每次 POST /scc_msoc/log 先记录收到请求，随后记录入库结果和接收结果。用响应头 X-Request-ID 对照 request_id 可串起同一次请求。只有 SQLite 提交后才记入库成功，table 和 id 可定位原始记录。接收成功表示应用已生成 200 响应，无法确认对方收到响应或后续企业微信推送结果。

日志时间默认 UTC+8。bytes_read 是已读取字节数，提前拒绝时可能为 0。仅提取顶层 ticket_identifier 中符合数字-数字格式的工单号，不输出正文或认证头。单文件 20 MiB，保留 5 份备份。路径或方法错误查 logs/http_requests.log，HTTP 解析阶段错误查 logs/nohup.log。

## 手机端资产查询

先更新 SCC 8000 后端，再更新 SCC_TT。新版 deploy.sh 的 install 或 update 会在本机 .env 缺少 ASSET_TOKEN 时生成独立随机值。已有值会保留，显式设为空可禁用查询。修改 .env 后重启服务。

通过 HTTPS 访问 GET /waf_ip/update?route=asset&key=独立资产查询密钥&search=查询词。请对参数做 URL 编码。查询词与统一资产列表一致，匹配 1 至 10 条时将非空字段自动推送至 SCC「资产类型正则匹配规则」中配置的企业微信群机器人，手机仅显示推送回执。每次主动打开或刷新都会重新发送。无结果返回文字，超过 10 条整次不推送并返回 413，密钥错误返回 403，空查询返回 422。

内部转发使用已有 SCC_API_TOKEN，默认沿用 SCC_WAF_URL 的协议、主机和端口，未设置时使用 127.0.0.1:8000。需要分开部署时，可在 .env 单独设置 SCC_ASSET_URL，路径使用 /api/v1/mde/inventory/wecom/mobile。旧版 quick-export 配置会自动改用同一主机的推送接口。请避免在浏览器历史和反向代理日志中保留带密钥的链接。
