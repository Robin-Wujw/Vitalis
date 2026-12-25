# Zepp 浏览器扩展（备用）

[English](README.en.md)

通常可用 `vitalis connect-zepp` 直接打开网页登录。本页仅适用于需要保留浏览器配对的场景。扩展目录可以独立打包。

## 安装与配对

1. 在 `chrome://extensions` 或 `edge://extensions` 开启开发者模式，选择**加载已解压的扩展程序**，选中本目录。
2. 将浏览器显示的准确来源 `chrome-extension://<扩展 ID>` 加入服务端 `VITALIS_PAIRING_ALLOWED_ORIGINS`，重启 API。除 localhost 和 127.0.0.1 外，服务地址须用浏览器信任的 HTTPS，并授予扩展该站点的访问权限。
3. 用有 `manage` 权限的客户端调用 `POST /api/connect/zepp/pair`。在自己的 Vitalis 服务打开返回的相对路径 `scan_url`，取得一次性配对码。不要分享页面或配对码。
4. 在扩展弹窗填写 Vitalis 源地址和配对码，选**登录并自动连接**。仅在 Zepp 官方页面填写密码和验证码。登录后回到弹窗核对状态。

## 无法连接时

先核对扩展来源、站点权限和配对码有效期。关闭弹窗后保留两项草稿，新配对会清除旧浏览器链接令牌。

扩展只检查许可域名和指定登录字段。Zepp 凭据不写入扩展存储或日志。本地诊断只显示 Cookie 数量、名称和域名，不显示值，配对后清除。
