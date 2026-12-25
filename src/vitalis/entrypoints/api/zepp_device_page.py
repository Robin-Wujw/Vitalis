"""The permanent, bookmarkable entry point does not carry the device credential."""
from __future__ import annotations

import html
from string import Template

from .zepp_login_page import _FORM, _STYLE


def device_page(nonce: str, reset_url: str, *, mock: bool) -> str:
    return _SHELL.substitute(nonce=nonce, style=_STYLE, form=_FORM.substitute(
        reset=html.escape(reset_url, quote=True)),
        script=_SCRIPT, demo="true" if mock else "false")


_SHELL = Template("""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="theme-color" content="#f1f6f3">
<title>Vitalis · 我的 Zepp 连接</title>
<style nonce="$nonce">$style
body{padding:24px 16px;background:radial-gradient(ellipse at 50% 0%,#ddf0e6,transparent 65%),#f3f7f5}
main{width:min(460px,100%);margin:auto;border:1px solid #dae5df;border-radius:23px;box-shadow:0 18px 60px #163d3010}
header{padding:22px 28px}
header small{font-size:13px;margin:0}
section{padding:28px}
h1{font-size:26px;line-height:1.35}
p{line-height:1.75}
#mark{display:grid;place-items:center;width:50px;height:50px;border-radius:16px;margin-bottom:20px;
  color:var(--brand);background:#e4f4eb}
#mark svg{width:26px;height:26px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
#mark.warn{background:#fff4dc;color:#88500a}
#sync-panel{margin-top:20px;padding:18px;border-radius:14px;background:#f3f8f5;border:1px solid var(--line)}
#sync-title{display:block;font-size:16px}
#sync-body{margin-top:5px}
#notice{background:#fff5e3;border-radius:12px;color:#784300;padding:14px;margin-top:18px}
#notice.good{background:#e4f4eb;color:#155d45}
#claim,#retry{margin-top:20px}
#device-meta{display:flex;gap:16px;align-items:center;justify-content:space-between;background:#f8faf9;
  border-top:1px solid var(--line);padding:14px 28px}
#device-meta small{font-size:12px;margin:0}
#forget{flex:none;min-height:44px;padding:4px 0}
#retry{min-height:44px;background:white;color:var(--brand);border:1px solid #8cb6aa}
#hint{font-size:13px;margin-top:18px}
#retry:hover{background:#edf7f1}
@media(max-width:520px){body{padding:20px 12px}header,section{padding:21px}#device-meta{padding:12px 21px}}
</style></head>
<body data-demo="$demo">
<main><header>
  <div class="brand">
    <svg viewBox="0 0 36 36" aria-hidden="true"><rect width="36" height="36" rx="11" fill="#116451"/><path d="M6 18h6l4-9 5 18 4-9h5" stroke="#d7fae9" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round" fill="none"/></svg>
    Vitalis
  </div>
  <small>Zepp 账号</small>
</header>
<section>
  <div id="mark" aria-hidden="true"><svg viewBox="0 0 24 24">
    <path id="icon" d="M9 15l6-6M10 6l2-2a5 5 0 0 1 7 7l-2 2M14 18l-2 2a5 5 0 0 1-7-7l2-2"/>
  </svg></div>
  <div aria-live="polite">
    <h1 id="title">正在检查连接</h1>
    <p id="intro">请稍候。</p>
    <div id="sync-panel" hidden>
      <strong id="sync-title"></strong>
      <p id="sync-body"></p>
      <progress id="bar" aria-label="同步进度" hidden></progress>
    </div>
  </div>
  <noscript>请用启用 JavaScript 的系统浏览器打开此页。</noscript>
  <button type="button" id="claim" class="primary" hidden>认领这台设备</button>
  <div id="login"></div>
  <div id="notice" role="status" hidden></div>
  <button type="button" id="retry" class="primary" hidden>刷新连接状态</button>
  <p id="hint" hidden></p>
</section>
<footer id="device-meta" hidden>
  <small id="expiry"></small>
  <button type="button" id="forget">移除此设备</button>
</footer>
</main>
<template id="fields-template">$form</template>
<script nonce="$nonce">$script</script>
</body></html>""")

_SCRIPT = r"""
(() => {
  "use strict";
  const el = id => document.getElementById(id);
  const path = "/api/connect/zepp/device/";
  let code = null, pending = false, timer, countdown, version = 0;
  const linkIcon = el("icon").getAttribute("d");
  function view(title, intro, hint = "", state = "") {
    el("title").textContent = title;
    el("intro").textContent = intro;
    el("hint").textContent = hint;
    el("hint").hidden = !hint;
    el("mark").className = state;
    el("icon").setAttribute("d", state === "ok" ? "M4.5 12.5l5 5 10-11" :
      state === "warn" ? "M12 7v6m0 4v.01M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0" : linkIcon);
    el("sync-panel").hidden = el("claim").hidden = el("retry").hidden = true;
    el("device-meta").hidden = true;
  }
  function notice(text = "", good = false) {
    el("notice").textContent = text;
    el("notice").hidden = !text;
    el("notice").className = good ? "good" : "";
  }
  function dropForm() {
    clearInterval(countdown);
    countdown = null;
    if (el("password")) el("password").value = "";
    el("login").replaceChildren();
  }
  function unclaimed(note = "", success = false) {
    dropForm();
    view("在此设备上连接 Zepp", "首次使用，请用这台设备打开自己的 Vitalis 专属链接。",
         "已认领过？请使用原来的浏览器。更换浏览器、清除网站数据或到期后，需要重新认领。");
    notice(note, success);
    el("retry").hidden = false;
  }
  async function request(route, body) {
    const abort = new AbortController();
    const deadline = setTimeout(() => abort.abort(), route === "login" ? 55000 : 12000);
    try {
      return await fetch(path + route, {
        method: body ? "POST" : "GET", credentials: "same-origin", redirect: "error",
        headers: {"Content-Type":"application/json", Accept:"application/json"},
        body, signal: abort.signal, cache:"no-store"
      });
    } finally {clearTimeout(deadline);}
  }
  function schedule(delay) {
    clearTimeout(timer);
    if (!document.hidden && !code) timer = setTimeout(() => refresh(), delay);
  }
  function localTime(t) {
    return t ? new Date(t).toLocaleString("zh-CN", {month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"}) : "";
  }
  function showSync(sync) {
    const state = sync?.status;
    const [title, body] = ({
      queued:["等待同步","任务已排队。可以先关闭页面。"],
      running:["正在同步","关闭此页后，后台会继续同步。"],
      retry_wait:["正在等待重试", sync?.next_retry_at ? "下次重试 " + localTime(sync.next_retry_at) : "稍后会自动重试。"],
      succeeded:["最近一次同步成功", sync?.finished_at ? "完成于 " + localTime(sync.finished_at) : "已完成本次任务。"],
      partial:["部分数据已同步","仍有数据未同步，无需重复登录。"],
      failed:["本次同步未完成","请稍后查看同步结果，无需重新输入密码。"],
      cancelled:["本次同步已取消","连接仍然保留。"]
    })[state] || ["尚无同步结果", "后台会按服务的时间安排同步。"];
    el("sync-panel").hidden = false;
    el("sync-title").textContent = title;
    const progress = ["queued","running","retry_wait"].includes(state);
    const measured = progress && sync.total > 0 && Number.isInteger(sync.completed)
                         && sync.completed >= 0 && sync.completed <= sync.total;
    el("sync-body").textContent = measured ? "已处理 " + sync.completed + " / " + sync.total + " 个任务。" + body : body;
    el("bar").hidden = !measured;
    if (measured) {el("bar").max = sync.total; el("bar").value = sync.completed;}
    if (progress) schedule(state === "retry_wait" ? 15000 : 5000);
  }
  function present(data) {
    if (data.state === "processing") {
      dropForm();
      view("正在验证账号", "请稍候，无需再次提交。");
      schedule(2500);
    } else if (data.state === "connected") {
      dropForm();
      view("Zepp 已连接", "Vitalis 会自动同步，无需保持页面打开。", "收藏此页，下次可直接查看连接状态。", "ok");
      showSync(data.sync);
      el("retry").hidden = false;
    } else if (["not_connected","needs_reauth"].includes(data.state)) {
      const again = data.state === "needs_reauth";
      view(again ? "重新连接 Zepp" : "连接 Zepp",
           again ? "请使用原绑定账号登录。Vitalis 会从上次完整同步处补齐数据。" :
                   "登录后将自动同步最近 180 天的可用记录。");
      showForm();
    } else {throw Error();}
    el("expiry").textContent = "本机访问至 " + localTime(data.expires_at);
    el("device-meta").hidden = false;
  }
  async function refresh(note = "", justClaimed = false) {
    if (pending || code) return;
    clearTimeout(timer);
    const v = ++version;
    el("retry").disabled = true;
    try {
      const r = await request("status");
      if (v !== version) return;
      if (r.status === 401) {
        unclaimed(justClaimed ? "无法记住此设备。请允许本站使用 Cookie，并在系统浏览器中重新认领。" : note);
        return;
      }
      if (!r.ok) throw Error();
      const data = await r.json();
      if (v !== version) return;
      present(data);
      notice(note);
    } catch {
      if (v !== version) return;
      dropForm();
      view("暂时无法查看连接", "请检查手机能否访问 Vitalis，再刷新状态。", "", "warn");
      notice(note);
      el("retry").hidden = false;
      schedule(15000);
    } finally {if (v === version) el("retry").disabled = false;}
  }
  async function change(action, body) {
    if (pending) return;
    pending = true;
    ++version;
    clearTimeout(timer);
    el("forget").disabled = el("claim").disabled = el("retry").disabled = true;
    if (el("fields")) el("fields").disabled = true;
    notice(action === "login" ? "正在验证账号，请稍候。" : "正在处理…", true);
    let result;
    try {result = await request(action, body);}
    catch {
      pending = false;
      if (action === "claim") code = null;
      await refresh("连接中断，已重新查询状态。请先核对结果。");
      return;
    } finally {
      pending = false;
      el("forget").disabled = el("claim").disabled = el("retry").disabled = false;
    }
    if (action === "claim") {
      if (result.ok) {code = null; await refresh("", true);}
      else if (result.status === 409) {code = null; await refresh("这台设备已认领。要更换账号，请先移除本机访问，再打开新链接。");}
      else if ([404,410,422].includes(result.status)) {code = null; unclaimed("专属链接已使用或已过期，请获取新链接。");}
      else notice("暂时无法认领，请核对服务地址和网络后再试。");
      return;
    }
    if (action === "forget") {
      if (result.ok) unclaimed("本机访问已移除。云端连接和同步不受影响。", true);
      else await refresh("暂未确认移除，请核对当前状态。");
      return;
    }
    const failure = result.headers.get("X-Login-Failure") || "";
    if (result.ok || (result.status === 409 && failure !== "identity_conflict" && failure !== "mock_only")) {
      await refresh();
      return;
    }
    if (result.status === 401 && !failure) {await refresh("请核对设备和账号的登录状态。"); return;}
    el("fields").disabled = false;
    if (result.status === 429) {
      const deadline = Date.now() + 1000 * Math.max(1,Number(result.headers.get("Retry-After")) || 60);
      const tick = () => {
        const left = Math.ceil((deadline - Date.now()) / 1000);
        el("fields").disabled = left > 0;
        el("submit").textContent = left > 0 ? left + " 秒后重试" : "登录并连接";
        if (left <= 0) {clearInterval(countdown); countdown = null;}
      };
      countdown = setInterval(tick, 1000);
      tick();
      notice("操作频繁，请稍后重试。");
    } else if (failure === "identity_conflict") notice("账号不匹配，请使用原绑定的 Zepp 账号。");
    else if (failure === "captcha_required") notice("Zepp 要求额外验证。请在 Zepp 账号页面完成后再试。");
    else if (result.status === 401 || result.status === 422 || failure.startsWith("invalid_"))
      notice("请核对账号、注册地区和密码。");
    else if (result.status === 403) notice("请在系统浏览器里打开原来的 Vitalis 地址。");
    else notice("暂时无法完成验证，请稍后再试。");
  }
  function showForm() {
    if (el("login-form")) {el("fields").disabled = !!countdown; return;}
    if (document.body.dataset.demo === "true") {
      el("intro").textContent = "合成演示环境，请勿提交真实账号。";
      return;
    }
    el("login").append(el("fields-template").content.cloneNode(true));
    el("fields").disabled = false;
    const pw = el("password");
    function visible(show) {
      pw.type = show ? "text" : "password";
      el("toggle").textContent = show ? "隐藏" : "显示";
      el("toggle").setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
      el("toggle").setAttribute("aria-pressed", String(show));
    }
    el("toggle").onclick = () => visible(pw.type === "password");
    el("country").onchange = () => {
      const other = !el("country").value;
      el("custom").hidden = el("region").disabled = !other;
      el("region").required = other;
      if (other) el("region").focus();
    };
    el("login-form").onsubmit = event => {
      event.preventDefault();
      if (pending || el("fields").disabled) return;
      const body = JSON.stringify({account:el("account").value.trim(),password:pw.value,
        country_code:el("country").value || el("region").value.toUpperCase()});
      pw.value = "";
      visible(false);
      change("login",body);
    };
  }
  el("claim").onclick = () => {if (code) change("claim", JSON.stringify({invite:code}));};
  el("retry").onclick = () => refresh();
  el("forget").onclick = () => {
    if (confirm("移除此设备的访问权限？云端账号和同步会保留。")) change("forget","{}");
  };
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) clearTimeout(timer);
    else if (!code && !pending) refresh();
  });
  window.addEventListener("pageshow", event => {if (event.persisted && !code) refresh();});
  function openPage() {
    const link = location.hash || location.search;
    const invite = /^#invite=([a-zA-Z0-9_-]{43})$/.exec(location.hash);
    if (link) history.replaceState(null, "", "/zepp");
    if (pending) return;
    ++version;
    clearTimeout(timer);
    dropForm();
    notice();
    el("retry").disabled = false;
    code = invite ? invite[1] : null;
    if (code) {
      view("在这台设备上使用 Vitalis", "确认后，当前浏览器可在 30 天内查看 Zepp 连接状态，或在失效时重新登录。",
           "仅认领你本人发起的邀请。请勿在共用设备上使用。");
      el("claim").hidden = false;
    } else if (link) unclaimed("链接不完整，请重新打开专属链接。");
    else refresh();
  }
  window.addEventListener("hashchange", openPage);
  openPage();
})();
"""
