# 快速开始

[项目首页](../README.md) · [文档中心](README.md) · [报告与渠道](reports.md) · [运维](operations.md)

只想浏览排版，可以直接看[合成日报](examples/reports/daily.md)或按[首页演示](../README.md#在本机生成这六份示例)生成 HTML。下面从一个新数据库开始，通过本地 API 导出第一份 Markdown 报告。整个演示使用合成数据，无需真实账号，不会发送通知。

## 生成本地报告

准备 Python 3.11–3.13。在仓库根目录打开两个 PowerShell 终端。假设本机端口 `18000` 空闲，`.tmp/vitalis-demo` 为新目录。重复演示时请在两个终端中使用同一个新目录名。

**终端 A · 建库、签发只读令牌并启动 API**

首次使用时安装 uv 0.12.9。已有这个版本可以跳过第一行。

```powershell
python -m pip install 'uv==0.12.9'
uv sync --locked --extra dev
```

在同一终端执行以下命令。每一步成功后再继续。令牌只供本次演示使用，保存在 Git 忽略的演示目录中。

```powershell
New-Item -ItemType Directory -Path .tmp/vitalis-demo
$env:VITALIS_ENV = 'test'
$env:ZEPP_MOCK = 'true'
$env:DATABASE_URL = 'sqlite:///./.tmp/vitalis-demo/demo.db'
$env:HOST = '127.0.0.1'
$env:PORT = '18000'
uv run --locked --extra dev vitalis demo --database .tmp/vitalis-demo/demo.db --day 2026-10-07
uv run --locked --extra dev vitalis token issue --user demo --scope read --expires-days 1 --output .tmp/vitalis-demo/read.token
uv run --locked --extra dev vitalis serve
```

`demo` 输出的 JSON 包含 `dataset=synthetic_demo` 和 `analysis_run_id`。等服务启动后保持终端 A 运行。这份基础演示只生成一名用户的记录，首页六份预览还包含额外的分段训练、目标和数据缺失案例。

## 读取 API 快照

**终端 B · 检查就绪状态并导出日报**

同样从仓库根目录运行。客户端只需服务地址和只读令牌文件，签发与读取分开，令牌内容不会出现在命令参数中。

```powershell
$env:VITALIS_API_BASE_URL = 'http://127.0.0.1:18000'
$env:VITALIS_ACCESS_TOKEN_FILE = (Resolve-Path .tmp/vitalis-demo/read.token).Path
Invoke-RestMethod "$env:VITALIS_API_BASE_URL/ready"
uv run --locked --extra dev vitalis api report daily --day 2026-10-07 --format markdown --output .tmp/vitalis-demo/daily.md
Get-Content .tmp/vitalis-demo/daily.md -Encoding utf8
```

就绪检查应返回 `ready`。最后一行显示可读的日报。想查看分析快照的 JSON，可在终端 B 运行 `uv run --locked --extra dev vitalis api report daily --day 2026-10-07`。演示结束后在终端 A 按 Ctrl+C 停止服务，关闭两个终端即可清除本次会话的环境变量。

- `GET /api/reports/{kind}` 读取已有快照。没有指定日期快照时返回 404，读取不会自动分析。客户端用 Bearer 令牌鉴权，`X-User-Id` 不能代替令牌。
- `GET /api/reports/daily/export` 导出排版正文。可把 `daily` 替换为 `morning`、`evening`、`weekly` 或 `monthly`，每次指定新的输出文件名。`--format html` 导出的是 HTML 片段。
- 已生成的演示报告不依赖 worker。真实数据的同步、重算和定时推送需要独立运行 `vitalis worker`。完整 API 字段见运行服务的 `/openapi.json`。

## 真实 Zepp 连接

使用独立环境和全新的数据库，保留演示库的合成标记。先按[运维指南](operations.md)配置 `ZEPP_MOCK=false`、`VITALIS_TOKEN_ENCRYPTION_KEY` 和 Zepp 参数，再运行 `vitalis db init`、`vitalis user create --id <用户>`。

按[网页登录步骤](zepp.md#网页登录主入口)使用绑定本人且具有 `manage` 权限的令牌进行配对，随后查看回填和首次分析进度。演示令牌只有读取权限。手动调用 `POST /api/sync-jobs` 时需要提供新的 `Idempotency-Key`，并用 `GET /api/jobs/{job_id}` 确认任务结果。

## 常见失败

| 现象 | 处理 |
| --- | --- |
| `demo` 拒绝路径 | 使用全新的 `.db` 或 `.sqlite` 文件名，检查终端 A 中两处数据库路径是否一致。 |
| API 无法启动或就绪检查失败 | 确认端口空闲，终端 A 仍在运行，两个终端使用相同的地址与端口。 |
| `report` 拒绝输出 | 选择新文件名，导出不会覆盖已有文件。 |
| `404` 报告快照 | 检查查询日期和数据库。真实环境需确认分析任务已成功。 |
| `401` 或 `403` | 检查令牌文件、有效期、绑定用户和权限。 |
| `doctor` 显示 `not_seen` | 只跑上述演示时属于预期。真实环境需检查 worker。 |
