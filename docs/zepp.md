# 连接 Zepp

[文档中心](README.md) · [本地演示](quickstart.md) · [数据源与协议](reference/zepp-data.md)

**在手机浏览器里收藏自己 Vitalis 服务的 `/zepp` 页面。** 只需首次认领。之后可以直接查状态或重新登录，不用安装插件、打开 Zepp App 或复制令牌。

## 网页登录（主入口）

### 首次使用

1. 在常用手机的系统浏览器打开自己的专属链接，或用手机相机扫描设备邀请。私网服务需先接入同一网络。核对 Vitalis 地址，点**认领这台设备**。只认领本人发起的邀请，勿转发、截图或在共用设备使用。
2. 已显示“Zepp 已连接”就可以跳过登录。首次绑定时选择注册地区，输入 Zepp 手机号或邮箱和密码。密码由自己的 Vitalis 服务转交 Zepp 验证，只加密保存登录令牌。忘记密码可前往 [Zepp 账号页](https://console.zepp.com/)，验证码只在 Zepp 页面输入。
3. 认领后收藏没有参数的 `/zepp`。本机访问有效期 30 天，关闭页面后同步会继续。若是在聊天软件里收到链接，请在**认领前**改用以后常用的浏览器打开。

### 再次打开

| 看到的提示 | 接下来怎么做 |
| --- | --- |
| 已连接 | 查看最近一次同步结果。无需再次登录 |
| 正在验证或网络中断 | 先刷新状态，页面不会自动重发密码 |
| 等待重试、部分同步或同步失败 | 查看实际任务状态，单次缺项无需重登 |
| 需要重新连接 | 使用原绑定账号。账号不匹配时不会覆盖旧连接 |
| 提示认领 | 检查是否为原来的浏览器。访问到期、清除网站数据或换机后需新邀请 |

点**移除此设备**只结束当前浏览器的访问。其他设备、Zepp 账号和后台同步不受影响。丢失设备时请管理员移除所有设备访问。

## 管理员如何发起连接

先按[运行指南](operations.md#初始化与进程)配置服务和手机可访问的 `VITALIS_PUBLIC_URL`。在装有 Vitalis 的电脑或服务器配置 `VITALIS_API_BASE_URL` 和 `VITALIS_ACCESS_TOKEN_FILE`。令牌文件使用绝对路径，绑定本人并拥有 `manage` 权限。管理请求只走回环地址或 HTTPS。

| 场景 | 在仓库根目录运行 |
| --- | --- |
| 在私人终端显示手机认领二维码 | `uv run --locked --extra dev vitalis connect-zepp --device --qr` |
| 在当前电脑浏览器认领 | `uv run --locked --extra dev vitalis connect-zepp --device` |
| 仅登录一次，不记住浏览器 | `uv run --locked --extra dev vitalis connect-zepp`，可加 `--qr` 在手机上登录 |

设备邀请最多有效 10 分钟，只能认领一次。二维码只是打开链接，不能替代 Zepp 登录。单次登录链接不能认领设备。

需要核对首份报告时，用 `read` 权限运行 `uv run --locked --extra dev vitalis api query connection-progress`。看 `backfill` 的实际窗口，再查 `coverage`、`warmup` 和 `first_report.ready`。报告已生成不代表已推送。

## 同步与任务

- **首次连接**　默认回填 180 天，随后排队分析。指定范围可加 `--sync-days 90`，支持 1～730 天。
- **重连与续期**　从最近 100 次成功同步中查找同账号、同时区的最后完整窗口，跳过探测、指定流、训练专项和原始请求。重读窗口末日至本次截止日，跨午夜链接预留重叠，最少 2 天、最多 730 天。无可靠参照时按首次窗口处理。
- **凭据失效**　worker 尝试使用已保存的登录令牌续期。临时故障留待重试，确需重连时使用新链接。自然失效后的真实续期能力[待验证](plan/zepp-web-login.md)。

| 操作 | 接口与权限 |
| --- | --- |
| 创建设备邀请 | `POST /api/connect/zepp/device-invites`，`manage`。返回 `login_origin` 与相对路径 `invite_url`，仅在本人可信设备上展示 |
| 移除所有设备访问 | `POST /api/connect/zepp/device-revocations`，`manage`。同步废止未使用的邀请，保留 Zepp 连接 |
| 创建单次登录链接 | `POST /api/connect/zepp/pair`，`manage`，可选 `sync_days`。返回 `login_origin` 和相对路径 `login_url` |
| 读取本次配对 | `GET /api/connect/zepp/pair/{pairing_id}`，短期配对码只提供本次状态与任务计数。完整进度需 `read` |
| 查看账户进度 | `GET /api/connect/zepp/progress`、`GET /api/data-status`，`read` |
| 手动同步 | `POST /api/sync-jobs`，`sync` 和 `Idempotency-Key`。按本地日期指定 `from`、`to`，或传 `{"source":"zepp","days":7}` |
| 查询与取消 | `GET /api/jobs/{job_id}` 需 `read`，`POST /api/jobs/{job_id}/cancel` 需 `sync` |
| 撤销连接 | `POST /api/sources/zepp/revoke`，`manage`。保留本地事实，阻止旧任务回写 |
