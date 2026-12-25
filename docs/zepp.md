# 连接 Zepp

[文档中心](README.md) · [本地演示](quickstart.md) · [数据源与协议](reference/zepp-data.md)

已连接且同步正常时，无需重新登录。新用户先按[运行指南](operations.md#初始化与进程)准备真实环境。合成环境拒绝提交真实登录。

## 网页登录（主入口）

**已有专属链接**　用自己的手机或电脑打开，直接从第 2 步开始。手机需能访问这台 Vitalis 服务，私网部署需先接入同一网络。

### 1. 发起连接

在装有 Vitalis 的电脑或服务器上配置 `VITALIS_API_BASE_URL` 和 `VITALIS_ACCESS_TOKEN_FILE`，令牌文件使用绝对路径，绑定本人并拥有 `manage` 权限。管理请求只走回环地址或 HTTPS。

| 使用场景 | 在仓库根目录运行 |
| --- | --- |
| 有浏览器的电脑 | `uv run --locked --extra dev vitalis connect-zepp` |
| 私人 SSH 终端 | `uv run --locked --extra dev vitalis connect-zepp --qr` |

电脑页面可展开“改用手机扫码登录”。用手机相机扫码，核对 Vitalis 地址。二维码只用于打开本次连接页，不能免密授权。不要截图、转发或记录链接。若没有二维码，检查[手机访问地址](operations.md#zepp-网页登录与重新登录)。

### 2. 登录并查看进度

用 Zepp 手机号或邮箱、注册地区和密码登录。密码经自己的 Vitalis 服务转交 Zepp 验证，服务只加密保存登录令牌。没有密码时可在 [Zepp 账号页](https://console.zepp.com/)尝试“忘记密码”。验证码只在 Zepp 页面输入。

电脑端保持二维码展开，就能跟随手机更新。连接成功后可关闭页面，在链接有效期内重新打开能继续查看进度。

| 页面提示 | 如何处理 |
| --- | --- |
| 正在验证或网络中断 | 先查原会话，页面不会自动重发密码 |
| 等待重试或尝试过多 | 等待后台重试或按钮倒计时结束 |
| 部分同步或失败 | 查看实际任务状态和数据覆盖，无需仅因缺项重登 |
| 账号不匹配 | 使用原绑定账号，避免混合记录 |
| 链接已失效 | 如仍需登录，重新发起连接。已启动的同步不受影响 |

### 3. 确认第一份报告

执行 `uv run --locked --extra dev vitalis api query connection-progress`，需要 `read` 权限。先看 `backfill` 的实际窗口，再查 `coverage`、`warmup` 和 `first_report.ready`。同步成功不保证每天都有观测，报告生成也不代表已推送。

## 同步与任务

- **首次连接**　默认回填 180 天，随后排队分析。指定范围可加 `--sync-days 90`，支持 1～730 天。
- **重连与续期**　从最近 100 次成功同步中查找同账号、同时区的最后完整窗口，跳过探测、指定流、训练专项和原始请求。重读窗口末日至本次截止日，跨午夜链接预留重叠，最少 2 天、最多 730 天。无可靠参照时按首次窗口处理。
- **凭据失效**　worker 尝试使用已保存的登录令牌续期。临时故障留待重试，确需重连时使用新链接。自然失效后的真实续期能力[待验证](plan/zepp-web-login.md)。

| 操作 | 接口与权限 |
| --- | --- |
| 创建链接 | `POST /api/connect/zepp/pair`，`manage`，可选 `sync_days`。返回 `login_origin` 和相对路径 `login_url` |
| 读取本次配对 | `GET /api/connect/zepp/pair/{pairing_id}`，短期配对码只提供本次状态与任务计数。完整进度需 `read` |
| 查看账户进度 | `GET /api/connect/zepp/progress`、`GET /api/data-status`，`read` |
| 手动同步 | `POST /api/sync-jobs`，`sync` 和 `Idempotency-Key`。按本地日期指定 `from`、`to`，或传 `{"source":"zepp","days":7}` |
| 查询与取消 | `GET /api/jobs/{job_id}` 需 `read`，`POST /api/jobs/{job_id}/cancel` 需 `sync` |
| 撤销连接 | `POST /api/sources/zepp/revoke`，`manage`。保留本地事实，阻止旧任务回写 |

[浏览器扩展](../clients/browser_extension/README.md)仍是备用入口。已有扩展配对页也可打开网页登录，两种方式共用一次连接机会。
