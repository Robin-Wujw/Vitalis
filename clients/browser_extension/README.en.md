# Zepp browser extension (optional)

[简体中文](README.md)

For the usual web sign-in, run `vitalis connect-zepp`. Use this self-contained extension if you need browser pairing.

## Pair a browser

1. Open `chrome://extensions` or `edge://extensions`, enable developer mode, choose **Load unpacked**, and select this directory.
2. Add the exact `chrome-extension://<extension ID>` origin to `VITALIS_PAIRING_ALLOWED_ORIGINS` and restart the API. Hosts other than localhost and 127.0.0.1 require browser-trusted HTTPS and site permission.
3. Call `POST /api/connect/zepp/pair` with a client authorized for `manage`. Open the returned `scan_url` path on your own Vitalis server to get the one-time code. Keep the page and code private.
4. Enter the Vitalis origin and pairing code in the popup and choose **登录并自动连接**. Enter your password or verification code only on the Zepp website. Check the popup after sign-in.

## Troubleshooting

Check the extension origin, site permission, and code expiry. The popup keeps both draft fields when closed. Starting a new pairing clears the previous browser-link token.

The extension checks only allowed domains and known sign-in fields. It does not store or log Zepp credentials. Local diagnostics show cookie counts, names, and domains without values and are cleared after pairing.
