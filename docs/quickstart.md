# 快速开始

[文档中心](README.md) · [查看合成日报](examples/reports/daily.md)

只想看六份 HTML 示例，运行[首页的两条命令](../README.md#在本机生成这六份示例)。下面演示如何用 API 导出一份合成日报，全程无需真实账号，不发送通知。

## 终端 A · 建库并启动 API

在仓库根目录打开两个 PowerShell 终端。使用 Python 3.11–3.13，确保端口 `18000` 空闲，目录 `.tmp/vitalis-demo` 尚不存在。已安装 uv 0.12.9 可跳过第一行。

```powershell
python -m pip install 'uv==0.12.9'
uv sync --locked --extra dev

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

看到 `dataset=synthetic_demo`、`analysis_run_id` 和服务启动信息后，保持终端 A 运行。演示令牌只有读取权限，有效期一天。

## 终端 B · 导出日报

```powershell
$env:VITALIS_API_BASE_URL = 'http://127.0.0.1:18000'
$env:VITALIS_ACCESS_TOKEN_FILE = (Resolve-Path .tmp/vitalis-demo/read.token).Path
Invoke-RestMethod "$env:VITALIS_API_BASE_URL/ready"
uv run --locked --extra dev vitalis api report daily --day 2026-10-07 --format markdown --output .tmp/vitalis-demo/daily.md
Get-Content .tmp/vitalis-demo/daily.md -Encoding utf8
```

`/ready` 应返回 `ready`。最后一行会显示日报正文。只需要 JSON 时，运行 `uv run --locked --extra dev vitalis api report daily --day 2026-10-07`。客户端自动携带 Bearer 令牌。

- `GET /api/reports/daily/export` 只导出已有报告。可将 `daily` 换为 `morning`、`evening`、`weekly` 或 `monthly`，另选新文件名。
- 端口被占用时同时修改两个终端的端口。库或导出文件已存在时换新目录，两个终端保持一致。认证失败或报告缺失，见[故障定位](operations.md#常见故障)。
- 结束时在终端 A 按 Ctrl+C，再关闭两个终端。演示不启动 worker，`doctor` 显示 `not_seen` 属于预期。

## 接入真实账号

保留演示库的合成标记。按[运行指南](operations.md#初始化与进程)准备独立的真实环境、新库和 worker，再按[Zepp 连接](zepp.md#网页登录主入口)完成配对。
