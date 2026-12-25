"""Start a user-authorized Vitalis login page without printing its URL."""
import re
import sys
from urllib.parse import urlsplit
import webbrowser

import qrcode

from vitalis import api_client
from vitalis.entrypoints.zepp_origin import phone_origin


def connect_zepp(*, qr: bool, sync_days: int | None, device: bool = False) -> int:
    if qr and not sys.stdout.isatty():
        print("请在私人交互式终端显示二维码，不要重定向或记录输出。", file=sys.stderr)
        return 1
    if sync_days is not None and not 1 <= sync_days <= 730:
        print("同步天数应为 1 到 730。", file=sys.stderr)
        return 1
    try:
        origin = api_client.api_origin()
        result = api_client.request(
            "POST", "connect/zepp/device-invites" if device else "connect/zepp/pair",
            api_client.access_token(), body={},
            params={"sync_days": sync_days} if sync_days is not None else None,
        )
    except api_client.ClientError as error:
        if error.http_status in (401, 403) or error.code == "invalid_access_token":
            print("请使用本人有 manage 权限的 Vitalis 令牌文件。", file=sys.stderr)
        elif device and error.http_status == 503:
            print("暂时无法创建设备邀请，请检查服务和 VITALIS_PUBLIC_URL。", file=sys.stderr)
        else:
            print("无法创建连接，请检查 VITALIS_API_BASE_URL 和服务状态。", file=sys.stderr)
        return 1

    if not isinstance(result, dict):
        print("未收到有效的连接会话。", file=sys.stderr)
        return 1
    configured = result.get("login_origin")
    target = phone_origin(configured)
    # Only a local management connection can hand off to a different origin.
    local = urlsplit(origin).hostname in {"127.0.0.1", "::1", "localhost"}
    if configured and (not target or (target != origin and not local)):
        print("登录地址与当前服务不一致，请核对配置。", file=sys.stderr)
        return 1
    if device and not target:
        print("请先配置手机可访问的 VITALIS_PUBLIC_URL。", file=sys.stderr)
        return 1
    if qr and not target:
        print("请先配置手机可访问的 VITALIS_PUBLIC_URL，或在本机去掉 --qr。", file=sys.stderr)
        return 1
    if device:
        path = result.get("invite_url")
        if not isinstance(path, str) or not re.fullmatch(r"/zepp#invite=[a-zA-Z0-9_-]{43}", path):
            print("未收到有效的设备邀请。", file=sys.stderr)
            return 1
    else:
        code = result.get("pairing_code")
        if not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{32}", code):
            print("未收到有效的连接会话。", file=sys.stderr)
            return 1
        path = "/api/connect/zepp/login?code=" + code
    url = (target or origin) + path
    if qr:
        image = qrcode.QRCode(border=4)
        image.add_data(url)
        print("用手机相机扫码，在系统浏览器认领此设备。仅限本人，请勿转发或截图。" if device
              else "用手机相机扫码打开 Vitalis，按页面提示登录。仅限本人，请勿转发或截图。")
        image.print_ascii(tty=True)
        return 0
    try:
        if webbrowser.open(url):
            print("已打开设备认领页。确认后可收藏 /zepp。" if device
                  else "已打开 Vitalis 连接页。完成登录后，页面会显示同步进度。")
            return 0
    except (OSError, webbrowser.Error):
        pass
    flag = " --device" if device else ""
    print(f"无法打开浏览器。远程终端请使用 vitalis connect-zepp{flag} --qr。", file=sys.stderr)
    return 1
