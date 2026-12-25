"""Self-contained first-party pairing view. Never render account or provider fields."""
from __future__ import annotations

import html
import json
from string import Template

from vitalis.application.connection import PairingStatus
from vitalis.application.connection_progress import iso_utc


def login_page(status: PairingStatus, *, nonce: str, qr: str | None, reset_url: str,
               private_network: bool, mock: bool) -> str:
    handoff = ""
    if qr:
        note = "手机需接入同一私有网络。" if private_network else ""
        handoff = _HANDOFF.substitute(qr=qr, note=note)
    connected = status.status == "connected"
    form = "" if connected else _FORM.substitute(reset=html.escape(reset_url, quote=True))
    initial = json.dumps({
        "status": status.status, "sync": status.sync, "expires_at": iso_utc(status.expires_at),
        "server_time": iso_utc(status.server_time),
    }).replace("<", "\\u003c")
    return _PAGE.substitute(
        nonce=nonce, days=status.sync_days, form=form, handoff=handoff, style=_STYLE,
        notice="合成环境，请勿输入真实账号。" if mock else "从 Zepp 云端读取睡眠、心率和训练记录。",
        script=_SCRIPT.substitute(initial=initial), heading="连接进度" if connected else "连接 Zepp",
    )


def unavailable_page(nonce: str) -> str:
    return f"""<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Vitalis · 连接链接不可用</title><style nonce="{nonce}">{_STYLE}</style></head>
<body><main class="expired"><strong class="brand">Vitalis</strong><h1>链接已失效</h1>
<p>请在发起连接的设备上重新生成链接。若已经登录，关闭此页不会中断后台同步。</p>
</main></body></html>"""


_HANDOFF = Template("""
<details id="handoff">
  <summary>改用手机扫码登录</summary>
  <div class="code"><img src="data:image/png;base64,$qr" width="196" height="196" alt="本次 Vitalis 登录链接二维码"></div>
  <p>用手机相机扫码，在手机上完成登录。${note}本页会自动更新。</p>
  <p>仅限本人使用，勿截图或转发。</p>
</details>""")


_FORM = Template("""
<form id="login-form" method="post" autocomplete="on">
  <fieldset id="fields" disabled>
    <label for="account">手机号或邮箱</label>
    <input id="account" name="username" autocomplete="username" inputmode="email"
           autocapitalize="none" spellcheck="false" required maxlength="320" placeholder="Zepp App 中使用的账号">
    <div class="row"><label for="password">密码</label>
      <a href="$reset" target="_blank" rel="noopener noreferrer">忘记密码？</a></div>
    <div class="secret">
      <input id="password" name="password" type="password" autocomplete="current-password" required maxlength="256" placeholder="输入 Zepp 密码">
      <button id="toggle" type="button" aria-controls="password" aria-label="显示密码" aria-pressed="false">显示</button>
    </div>
    <label for="country">账号注册地区</label>
    <select id="country" name="country_code">
      <option value="CN">中国大陆</option><option value="HK">中国香港</option><option value="TW">中国台湾</option>
      <option value="US">美国</option><option value="GB">英国</option><option value="DE">德国</option><option value="JP">日本</option>
      <option value="">其他地区</option>
    </select>
    <div id="custom" hidden>
      <label for="region">两位地区代码</label>
      <input id="region" pattern="[A-Za-z]{2}" maxlength="2" autocapitalize="characters"
             placeholder="例如 SG" disabled>
    </div>
    <p class="privacy"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="10" width="16" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg>
       <span>你的 Vitalis 服务将此密码转交 Zepp 验证，只加密保存登录令牌，不保存密码。</span></p>
    <button id="submit" type="submit" class="primary">登录并连接</button>
  </fieldset>
</form>""")


_PAGE = Template("""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Vitalis · 连接 Zepp</title>
<style nonce="$nonce">$style</style>
</head>
<body>
<main>
  <header>
    <div class="brand">
      <svg viewBox="0 0 36 36" aria-hidden="true"><rect width="36" height="36" rx="11" fill="#116451"/><path d="M6 18h6l4-9 5 18 4-9h5" stroke="#d7fae9" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round" fill="none"/></svg>
      Vitalis
    </div>
    <span id="expiry"></span>
  </header>
  <div class="layout">
    <section>
      <h1 id="heading">$heading</h1>
      <p id="intro">$notice</p>
      <noscript>请用启用了 JavaScript 的浏览器打开本页。</noscript>
      $form
      <div id="feedback" role="status" aria-live="polite" hidden>
        <strong id="message"></strong><p id="detail"></p>
        <progress id="bar" aria-label="同步任务进度" hidden></progress>
        <div id="counter"></div>
        <button type="button" id="check" hidden>重新查看进度</button>
      </div>
    </section>
    <aside>
      <h2>连接步骤</h2>
      <ol id="steps">
        <li><span>1</span><div>验证账号<small>使用 Zepp 注册地区和密码</small></div></li>
        <li><span>2</span><div>保存连接<small>验证成功后可关闭页面</small></div></li>
        <li><span>3</span><div>同步近 $days 天<small>之后由 Vitalis 每天自动同步</small></div></li>
      </ol>
      $handoff
    </aside>
  </div>
</main>
<script nonce="$nonce">$script</script>
</body></html>""")


_STYLE = """
:root{color-scheme:light;--ink:#142e28;--muted:#526b64;--brand:#116451;--line:#dae5df;
  font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;min-height:100vh;min-height:100svh;display:grid;place-items:center;background:#f1f6f3;color:var(--ink);padding:32px 18px}
main{width:min(880px,100%);background:white;border-radius:24px;border:1px solid var(--line);overflow:hidden;box-shadow:0 18px 60px #163d3010}
header,.brand,.row{display:flex;align-items:center;justify-content:space-between;gap:10px}
header{padding:22px 40px;border-bottom:1px solid var(--line)}
.brand{font-size:23px;font-weight:750;letter-spacing:-.7px}
.brand svg{width:34px}
#expiry{font-size:13px;color:var(--muted);text-align:right}
.layout{display:grid;grid-template-columns:1.38fr 1fr}
section,aside,.expired{padding:36px 40px;min-width:0}
.expired{max-width:500px}
.expired h1{margin-top:24px}
aside{background:#f7faf8;border-left:1px solid var(--line)}
h1,h2,p,ol{margin:0}
h1{font-size:29px;line-height:1.3;letter-spacing:-.6px;margin-bottom:8px}
h2{font-size:16px}
p,small{font-size:14px;color:var(--muted)}
fieldset{min-width:0;border:0;padding:0;margin:0}
label,.row{display:flex;align-items:center;margin:18px 0 7px;font-size:14px;font-weight:650}
.row label{margin:0}
a,button,summary{color:var(--brand);cursor:pointer;font-weight:600}
a{text-underline-offset:3px;font-size:13px}
input,select,button{font:inherit;color:inherit}
input,select{width:100%;min-height:48px;padding:10px 14px;background:white;border:1px solid #becfc7;border-radius:10px}
input::placeholder{color:#788a82}
:focus-visible{outline:3px solid #8bcab8;outline-offset:2px}
.secret{position:relative}
.secret input{padding-right:70px}
button{border:0;background:transparent;color:var(--brand);font-size:14px;font-weight:650}
#toggle{position:absolute;inset:1px 3px 1px auto;padding:0 14px}
button.primary{min-height:50px;width:100%;border-radius:11px;color:white;background:var(--brand);font-size:16px}
button.primary:hover{background:#0d5141}
button:disabled,fieldset:disabled button{cursor:wait;opacity:.68}
.privacy{display:flex;align-items:flex-start;gap:8px;font-size:13px;margin:17px 0}
.privacy svg{flex:none;width:17px;stroke:var(--brand);stroke-width:1.7;fill:none;margin-top:1px}
ol{padding:0;list-style:none;margin-top:25px}
li{display:flex;gap:13px;position:relative;padding-bottom:24px;font-weight:650;font-size:15px}
li:not(:last-child)::before{content:"";position:absolute;top:32px;left:14px;bottom:4px;border-left:1px solid #c8dbd3}
li span{display:grid;place-items:center;color:#577169;border:1px solid #c8dbd3;width:29px;height:29px;border-radius:50%;font-size:14px;flex:none}
li.active,li.done{color:var(--brand)}
li.active span{background:var(--brand);border-color:var(--brand);color:white}
li.done span{background:#d9efe5;border-color:#d9efe5;color:var(--brand)}
small{display:block;margin-top:4px;font-size:13px;font-weight:400}
details{border-top:1px solid var(--line);padding-top:14px;font-size:14px}
summary{padding:8px 0}
.code{text-align:center;margin:8px auto}
img{display:block;margin:auto;max-width:100%;height:auto;border:1px solid var(--line);border-radius:8px}
details p{font-size:13px;margin-top:8px}
#feedback{margin-top:19px;background:#e8f6ef;padding:16px;border-radius:12px;color:var(--brand);overflow-wrap:anywhere}
#detail{margin-top:5px;color:inherit}
#feedback.warn{background:#fff5e3;color:#84500f}
#feedback.bad{background:#fff0ec;color:#923625}
#check{color:inherit;text-decoration:underline;padding:10px 0 0}
progress{display:block;width:100%;height:9px;border:0;border-radius:6px;overflow:hidden;accent-color:var(--brand);margin-top:16px}
progress::-webkit-progress-bar{background:#cadfd6}
progress::-webkit-progress-value{background:var(--brand)}
#counter{font-size:12px;margin-top:6px}
@media(max-width:720px){
  body{padding:0;display:block;background:white}
  main{border:0;border-radius:0;box-shadow:none}
  header{padding:17px 22px}
  .layout{display:flex;flex-direction:column}
  section,aside,.expired{padding:24px 22px}
  h1{font-size:26px}
  aside{border:0;border-top:1px solid var(--line)}
  aside h2,li small{display:none}
  ol{margin:0;display:flex;justify-content:space-between;gap:6px}
  li{display:grid;justify-items:center;text-align:center;font-size:13px;gap:7px;flex:1;padding-bottom:0}
  li:not(:last-child)::before{left:calc(50% + 20px);width:calc(100% - 34px);top:14px;bottom:auto;border-top:1px solid #c8dbd3}
  details{display:none}
}
"""

_SCRIPT = Template("""
(() => {
  const initial = $initial;
  const byId = id => document.getElementById(id);
  const form = byId("login-form"), secret = byId("password"), handoff = byId("handoff");
  const path = "/api/connect/zepp/pair/" + encodeURIComponent(new URL(location.href).searchParams.get("code"));
  const deadline = Date.now() + (Date.parse(initial.expires_at) - Date.parse(initial.server_time));
  let timer, clockTimer, busy = false, ended = false, connected = initial.status === "connected";
  let checking = false, retryAt = 0, errors = 0, generation = 0;
  function message(title, detail, tone = "", retry = false) {
    byId("message").textContent = title;
    byId("detail").textContent = detail;
    byId("feedback").className = tone;
    byId("feedback").hidden = !title;
    byId("check").hidden = !retry;
    byId("counter").textContent = "";
    byId("bar").hidden = true;
  }
  function step(index) {
    document.querySelectorAll("#steps li").forEach((el, i) => {
      el.className = i < index ? "done" : i === index ? "active" : "";
      if (i === index) el.setAttribute("aria-current", "step");
      else el.removeAttribute("aria-current");
      el.querySelector("span").textContent = i < index ? "✓" : String(i+1);
    });
  }
  function lock() {
    if (!form) return;
    byId("fields").disabled = ended || busy || connected || checking || retryAt > Date.now();
    if (ended || connected) {
      form.reset();
      form.hidden = true;
    }
    if (handoff && (ended || connected || busy)) handoff.open = false;
    if (handoff) handoff.hidden = ended || connected || busy;
    const wait = Math.ceil((retryAt - Date.now()) / 1000);
    byId("submit").textContent = busy ? "正在验证…" : wait > 0 ? wait + " 秒后重试" : "登录并连接";
  }
  function finish() {
    ended = true;
    clearTimeout(timer);
    clearInterval(clockTimer);
    byId("expiry").textContent = "";
    lock();
  }
  function expired() {
    if (ended) return;
    finish();
    if (connected) {
      byId("heading").textContent = "进度链接已失效";
      byId("intro").textContent = "当前页面无法继续查看进度。";
      message("无需重复提交", "关闭页面不会中断已启动的同步。", "warn");
      return;
    }
    byId("heading").textContent = "链接已失效";
    byId("intro").textContent = "请在发起连接的设备上重新生成链接。";
    message("此页面不能再用于登录", "已启动的同步不受影响，无需重复提交。", "warn");
  }
  function tick() {
    if (ended) return;
    const minutes = Math.ceil((deadline - Date.now()) / 60000);
    if (minutes <= 0 && !busy) { expired(); return; }
    byId("expiry").textContent = minutes > 0 ? "链接剩余 " + minutes + " 分钟" : "";
    if (retryAt) {
      if (Date.now() >= retryAt) retryAt = 0;
      lock();
    }
  }
  function schedule(delay) {
    clearTimeout(timer);
    if (!ended && !busy && !document.hidden && (checking || connected || handoff?.open))
      timer = setTimeout(poll, delay);
  }
  function update(data) {
    if (ended) return;
    if (data.status === "revoked" || data.status === "expired") { expired(); return; }
    if (data.status === "processing") {
      checking = true;
      lock();
      message("正在验证账号", "已收到登录请求，请稍候，无需再次提交。");
      schedule(2500);
      return;
    }
    if (data.status !== "connected") {
      if (connected) { expired(); return; }
      if (checking || data.status === "failed") {
        message("连接尚未完成", "没有确认本次登录。请检查网络及账号信息后重试。", "warn");
      }
      checking = false;
      lock();
      schedule(4500);
      return;
    }
    connected = true;
    checking = false;
    lock();
    byId("heading").textContent = "Zepp 已连接";
    byId("intro").textContent = "登录令牌已加密保存。";
    const sync = data.sync || {};
    const state = sync.status || data.sync_status;
    step(2);
    if (state === "succeeded") {
      step(3);
      message("本次同步完成", "后台会根据可用记录生成报告，之后每天自动同步。");
      finish();
    } else if (state === "partial") {
      message("部分数据已同步", "仍有项目未完成。请稍后查看同步状态，无需重复登录。", "warn");
      finish();
    } else if (state === "needs_reauth") {
      byId("heading").textContent = "需要重新登录";
      byId("intro").textContent = "Zepp 未接受当前登录状态。";
      message("同步已暂停", "请获取新的连接链接，使用原来的 Zepp 账号重新登录。", "warn");
      finish();
    } else if (state === "cancelled" || state === "failed") {
      message(state === "cancelled" ? "本次同步已取消" : "本次同步未完成", "请查看同步状态，按需重新发起同步。", "warn");
      finish();
    } else if (state === "queued" || state === "running" || state === "retry_wait") {
      if (state === "retry_wait") {
        const when = sync.next_retry_at && new Date(sync.next_retry_at);
        message("正在等待重试", when && Number.isFinite(+when)
          ? "下次重试时间为 " + when.toLocaleString("zh-CN") : "后台将稍后重试。", "warn");
      } else {
        message(state === "queued" ? "等待同步" : "正在同步", "可以先关闭页面，也可以留在这里查看进度。");
      }
      if (Number.isInteger(sync.completed) && sync.total > 0 && sync.completed >= 0 && sync.completed <= sync.total) {
        const bar = byId("bar");
        bar.max = sync.total;
        bar.value = sync.completed;
        bar.hidden = false;
        byId("counter").textContent = "已处理 " + sync.completed + " / " + sync.total + " 个同步任务";
      }
      schedule(state === "retry_wait" ? 15000 : 5000);
    } else {
      message("暂未查到同步任务", "请稍后重新查看进度。", "warn", true);
    }
  }
  async function fetchTimed(url, options, timeout) {
    const abort = new AbortController();
    const id = setTimeout(() => abort.abort(), timeout);
    try {
      return await fetch(url, {...options, signal: abort.signal, cache: "no-store", redirect: "error"});
    } finally { clearTimeout(id); }
  }
  async function poll() {
    if (busy || ended || document.hidden) return;
    clearTimeout(timer);
    const current = ++generation;
    try {
      const response = await fetchTimed(path, {headers: {Accept: "application/json"}}, 12000);
      if (current !== generation || ended) return;
      if (response.status === 404 || response.status === 410) { expired(); return; }
      if (!response.ok) throw Error();
      const data = await response.json();
      if (current !== generation || ended) return;
      if (errors) message("", "");
      errors = 0;
      update(data);
    } catch {
      if (current !== generation || ended) return;
      errors++;
      message("暂时无法查看进度", checking ? "登录结果还未确认。请恢复连接后查看进度，无需重复提交。" :
              "请检查设备能否访问 Vitalis。", "warn", true);
      schedule(Math.min(30000, 3000 * Math.pow(2, errors - 1)));
    }
  }
  function reveal(show) {
    secret.type = show ? "text" : "password";
    byId("toggle").textContent = show ? "隐藏" : "显示";
    byId("toggle").setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
    byId("toggle").setAttribute("aria-pressed", String(show));
  }
  byId("toggle")?.addEventListener("click", () => reveal(secret.type === "password"));
  byId("country")?.addEventListener("change", event => {
    const custom = !event.target.value;
    byId("custom").hidden = !custom;
    byId("region").disabled = !custom;
    byId("region").required = custom;
    if (custom) byId("region").focus();
  });
  form?.addEventListener("submit", async event => {
    event.preventDefault();
    if (byId("fields").disabled || ended || connected || busy) return;
    if (Date.now() >= deadline) { expired(); return; }
    ++generation;
    clearTimeout(timer);
    busy = true;
    const request = JSON.stringify({account: byId("account").value.trim(), password: secret.value,
                                    country_code: byId("country").value || byId("region").value.toUpperCase()});
    secret.value = "";
    reveal(false);
    lock();
    message("正在验证账号", "请稍候，无需再次提交。");
    let response;
    try {
      response = await fetchTimed(path + "/login", {
        method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json"},
        body: request
      }, 55000);
    } catch {
      busy = false;
      checking = true;
      lock();
      message("正在确认登录结果", "连接中断，先查询本次进度。", "warn", true);
      schedule(1500);
      return;
    }
    busy = false;
    const failure = response.headers.get("X-Login-Failure") || "";
    if (failure === "mock_only") {
      finish();
      message("当前为演示环境", "请在真实数据环境中重新发起连接。", "warn");
      return;
    }
    if (response.ok || (response.status === 409 && failure !== "identity_conflict")) {
      checking = true;
      lock();
      message("正在确认连接状态", "请稍候，无需再次提交。");
      await poll();
      return;
    }
    if (response.status === 410 || response.status === 404) { expired(); return; }
    if (response.status === 429) {
      retryAt = Date.now() + 1000 * Math.max(1, Number(response.headers.get("Retry-After")) || 60);
      message("尝试次数较多", "请等待按钮倒计时结束后再试。", "warn");
    } else if (failure === "identity_conflict") {
      message("账号不匹配", "请使用与当前 Vitalis 用户绑定的 Zepp 账号。", "bad");
    } else if (failure === "captcha_required") {
      message("Zepp 要求额外验证", "请先在 Zepp 页面完成验证，再回到这里重试。", "warn");
    } else if (failure === "invalid_country_code") {
      message("请核对注册地区", "选择创建账号时使用的地区。", "bad");
    } else if (response.status === 403) {
      message("登录来源不匹配", "请在浏览器中打开原始链接，再提交登录。", "warn");
    } else if (response.status === 401 || failure.startsWith("invalid_") || response.status === 422) {
      message("未能验证账号", "请检查手机号或邮箱、密码和注册地区。", "bad");
    } else {
      message("服务暂时不可用", "请稍后重试，无需重设密码。", "warn");
    }
    lock();
  });
  byId("check").addEventListener("click", poll);
  handoff?.addEventListener("toggle", () => { if (handoff.open) poll(); });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) clearTimeout(timer);
    else { tick(); poll(); }
  });
  window.addEventListener("pageshow", event => { if (event.persisted) poll(); });
  step(0);
  update(initial);
  tick();
  if (!ended) clockTimer = setInterval(tick, 1000);
})();
""")
