/* SPDX-License-Identifier: Apache-2.0 */
import {api, ApiError, onAuthRequired} from "./lib/api.js";
import {badge, button, choose, el, linkTo, routeHash, routeTo} from "./lib/dom.js";
import {agyQuota, brainSettings, pickerUsage} from "./lib/brains.js";
import {templates, VERSION} from "./lib/config.js";
import {modes} from "./lib/delegation.js";
import {chip} from "./lib/chips.js";
import {icon, iconButton} from "./lib/icons.js";
import {workflowDefaultsForm} from "./lib/workflows.js";
import {linkedChat, removeLinks, save, stored} from "./lib/links.js";
import {mount as chat} from "./pages/chat.js";
import {mount as workflows} from "./pages/launch.js";
import {mount as runs} from "./pages/runs.js";
import {mount as canvas, mainArtifact} from "./pages/artifacts.js";

const shell = document.querySelector("#shell");
const sidebar = document.querySelector("#sidebar");
const workspace = document.querySelector("#workspace");
const topbar = document.querySelector("#topbar");
const scrim = document.querySelector("#drawer-scrim");
const panel = document.querySelector("#canvas");
const page = document.querySelector("#page");
const banner = document.querySelector("#secret-banner");
const login = document.querySelector("#login");
const form = login.querySelector("form");
const loginError = document.querySelector("#login-error");
const mobile = matchMedia("(max-width: 767px)");
const overlay = matchMedia("(max-width: 1023px)");
const validId = /^[a-z0-9_-]+$/;
const views = {chat, workflows, runs};
const toasts = document.querySelector("#toasts");
let config;
let active;
let panelView;
let route;
let drawer = false;
let collapsed = stored("orch.sidebar") === "rail";
let secret = false;
let panelSecret = false;
let currentMode = "manual";
let chatPolicy = {};
let chatTitle = "";
let draftSeed;
let chats = [];
let historySearch;
let catalog = [];
let waiting = [];
let quotaData;
let timer;
let engineTimer;
let enginePending = false;
let engineSample;
let currentDialog;
let panelTrigger;
let drawerTrigger;

document.querySelector("#login-mark").append(chip("app-icon", 96));

function toast(message, action) {
  if (!message) return;
  const item = el("div", {class: "toast", role: "status"}, message, action,
    iconButton("close", "通知を閉じる", () => item.remove()));
  toasts.append(item);
  setTimeout(() => item.remove(), action ? 10000 : 5000);
}

function report(problem) {
  if (problem) toast(problem instanceof TypeError ? "orchd に接続できません。再接続しています…" : problem.message);
}

function readRoute() {
  const [raw, query] = location.hash.slice(1).split("?");
  const aliases = {"chat": "/", "launch": "/workflows", "runs": "/runs", "artifacts": "/runs"};
  const [first, oldId] = raw.split("/");
  const legacyArtifact = first === "artifacts" && validId.test(oldId ?? "");
  const next = Object.hasOwn(aliases, first) ?
    aliases[first] + (validId.test(oldId ?? "") && first !== "launch" ? `${first === "chat" ? "c/" : "/"}${oldId}` : "") : raw;
  const parts = next.split("/");
  const [, section, id] = parts;
  const workflowVersion = parts.length === 5 && parts[3] === "v" && /^[1-9]\d*$/.test(parts[4]) ? parts[4] : null;
  const valid = parts[0] === "" &&
    ((!section && parts.length === 2) ||
      (section === "workflows" && (parts.length === 2 ||
        validId.test(id ?? "") && (parts.length === 3 || workflowVersion))) ||
      (section === "runs" && (parts.length === 2 || parts.length === 3 && validId.test(id ?? ""))) ||
      (section === "c" && parts.length === 3 && validId.test(id ?? "")));
  const path = valid ? next : "/";
  const params = new URLSearchParams(valid ? query : "");
  const hash = `#${path}${params.size ? `?${params}` : ""}`;
  if (location.hash !== hash) history.replaceState(null, "", hash);
  return {path, id: valid ? id : undefined, version: workflowVersion, name: path.startsWith("/runs") ? "runs" :
    (path.startsWith("/workflows") ? "workflows" : "chat"), params, legacyArtifact};
}

function repaintBanner() {
  banner.hidden = !(secret || panelSecret);
  const latch = banner.querySelector(".secret-latch");
  latch?.remove();
  if (secret && chatPolicy.secret_latched) {
    banner.append(el("small", {class: "secret-latch"}, "シークレットの床の間に使われたため、シークレットとして扱います。"));
  }
  shell.classList.toggle("secret", secret);
}

function setSecret(value) {
  secret = value;
  repaintBanner();
  drawTopbar();
}

function setChatMode(value, policy = {}) {
  currentMode = value;
  chatPolicy = policy;
  setSecret(value === "secret");
}

function newChat(seed = {}) {
  draftSeed = {...seed, mode: seed.mode ?? config?.default_chat_mode ?? "manual"};
  closeDrawer();
  if (route?.path === "/" && !location.hash.includes("?")) {
    active?.abort();
    active = undefined;
    render();
  } else routeTo("chat");
}

function updateDrawer() {
  shell.classList.toggle("rail", collapsed || (!panel.hidden && !overlay.matches));
  shell.classList.toggle("drawer-open", drawer);
  scrim.hidden = !drawer;
  workspace.inert = drawer || (!panel.hidden && overlay.matches);
  sidebar.inert = (!drawer && mobile.matches) || (!panel.hidden && overlay.matches);
  panel.inert = drawer;
  if (panel.hidden || !overlay.matches) panel.removeAttribute("aria-modal");
  else panel.setAttribute("aria-modal", "true");
  const hamburger = topbar.querySelector(".hamburger");
  hamburger?.setAttribute("aria-expanded", String(drawer));
}

function closeDrawer() {
  if (!drawer) return;
  drawer = false;
  updateDrawer();
  (drawerTrigger?.isConnected ? drawerTrigger : topbar.querySelector(".hamburger"))?.focus();
}

function toggleSidebar() {
  if (mobile.matches) {
    if (drawer) closeDrawer();
    else {
      drawerTrigger = topbar.querySelector(".hamburger");
      drawer = true;
      updateDrawer();
      sidebar.querySelector(".sidebar-toggle")?.focus();
    }
  } else {
    if (!panel.hidden && !overlay.matches) return;
    collapsed = !collapsed;
    save("orch.sidebar", collapsed ? "rail" : "open");
    updateDrawer();
    drawSidebar();
    sidebar.querySelector(".sidebar-toggle")?.focus();
  }
}

function dialog(title, contents, className = "") {
  currentDialog?.close();
  const previous = document.activeElement;
  const headline = el("h2", {id: "dialog-heading"}, title);
  const node = el("dialog", {class: `dialog ${className}`, "aria-labelledby": headline.id},
    el("header", {}, headline, iconButton("close", "閉じる", () => node.close())), contents);
  node.addEventListener("click", event => { if (event.target === node) node.close(); });
  node.addEventListener("close", () => {
    if (currentDialog === node) currentDialog = null;
    node.remove();
    if (!previous?.closest("[inert]")) previous?.focus();
  });
  document.body.append(node);
  currentDialog = node;
  node.showModal();
  return node;
}

function ask(title, detail, accept) {
  return new Promise(resolve => {
    const node = dialog(title, el("div", {class: "dialog-body stack"}, el("p", {}, detail),
      el("div", {class: "actions"},
        button("戻る", () => node.close(), {autofocus: true}),
        button(accept, () => { resolve(true); node.close(); }, {class: "danger"}))));
    node.addEventListener("close", () => resolve(false), {once: true});
  });
}

async function deleteChat(id) {
  if (!await ask("このチャットを削除しますか？", "保存したモデルの推論も削除されます。ランとその他の成果物は残ります。", "削除")) return;
  try {
    await api(`/api/chats/${id}`, {method: "DELETE"});
    removeLinks(id);
    if (route?.id === id) newChat();
    await refreshChats();
  } catch (error) { report(error); }
}

function renameChat(id, title, modal, body) {
  const input = el("input", {type: "text", "aria-label": "チャット名", required: true});
  input.value = title;
  const error = el("p", {class: "notice error", role: "alert", hidden: true});
  const save = el("button", {type: "submit"}, "保存");
  const editor = el("form", {class: "stack"}, input, error,
    el("div", {class: "actions"}, button("取消し", () => modal.close()), save));
  body.replaceChildren(editor);
  input.focus();
  input.select();
  editor.addEventListener("submit", async event => {
    event.preventDefault();
    save.disabled = true;
    error.hidden = true;
    try {
      const chat = await api(`/api/chats/${id}`, {method: "PATCH", body: {title: input.value}});
      modal.close();
      if (route?.id === id && route.name === "chat") setChatTitle(chat.title);
      await refreshChats();
    } catch (problem) {
      if (!modal.open) { report(problem); return; }
      error.textContent = problem.status === 422 ? "チャット名は制御文字なしで 1〜200 字にしてください。" : problem.message;
      error.hidden = false;
    } finally {
      save.disabled = false;
    }
  });
}

function searchSnippet({before, hit, after}) {
  return el("small", {class: "search-snippet"}, before, el("mark", {}, hit), after);
}

function chatMessageHash(chatId, messageId) {
  return `${routeHash("chat", chatId)}?${new URLSearchParams({message: messageId})}`;
}

function chatHistorySearch() {
  const input = el("input", {type: "search", placeholder: "チャット本文を検索", "aria-label": "チャット本文を検索",
    maxlength: 200, "data-focus-key": "history-search"});
  const field = el("div", {class: "history-search", role: "search"}, input,
    iconButton("search", "タイトルから検索", searchChats));
  const status = el("p", {class: "search-status", role: "status"});
  const items = el("ul", {class: "list search-results"});
  const results = el("div", {hidden: true}, status, items);
  const history = el("div");
  let debounce;
  let pending;

  async function search(q) {
    const request = new AbortController();
    pending = request;
    try {
      const hits = await api(`/api/chats/search?${new URLSearchParams({q})}`, {signal: request.signal});
      if (request.signal.aborted) return;
      items.replaceChildren(...hits.map(hit => {
        const date = new Date(hit.created_at * 1000);
        return el("li", {}, el("a", {href: chatMessageHash(hit.chat_id, hit.message_id)},
          el("strong", {class: "nav-label"}, hit.title || "新しいチャット"),
          el("time", {datetime: date.toISOString()}, date.toLocaleDateString("ja-JP")),
          searchSnippet(hit.snippet)));
      }));
      status.textContent = hits.length ? "" : "一致するメッセージはありません";
    } catch {
      if (!request.signal.aborted) status.textContent = "チャットを検索できませんでした";
    }
  }

  function update(event) {
    clearTimeout(debounce);
    pending?.abort();
    const q = input.value.trim();
    results.hidden = !q;
    history.hidden = Boolean(q);
    items.replaceChildren();
    status.textContent = q ? "検索中…" : "";
    if (q && !event?.isComposing) debounce = setTimeout(() => search(q), 200);
  }

  function clear() {
    input.value = "";
    update();
  }

  input.addEventListener("input", update);
  input.addEventListener("compositionend", update);
  items.addEventListener("click", event => {
    const link = event.target.closest("a");
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const hash = link.hash;
    clear();
    closeDrawer();
    if (hash === location.hash) active?.showMessage?.(route.params.get("message"));
    else location.hash = hash;
  });
  return {field, history, results, clear, refresh: update};
}

function searchChats() {
  closeDrawer();
  const input = el("input", {type: "search", placeholder: "タイトルや本文を検索", "aria-label": "チャットを検索", autofocus: true});
  const items = el("ul", {class: "list search-results"});
  const node = dialog("チャットを検索", el("div", {class: "dialog-body stack"}, input, items));
  let index = -1;
  let debounce;
  let pending;
  function draw(results) {
    index = -1;
    items.replaceChildren(...results.map(item => {
      const title = el("span", {class: "search-result-title"}, item.title || "新しいチャット");
      const link = linkTo("chat", item.id, title);
      if (item.match) {
        const {message_id: message, snippet} = item.match;
        link.append(searchSnippet(snippet));
        link.href = chatMessageHash(item.id, message);
      }
      return el("li", {}, link);
    }));
    if (!items.children.length) items.append(el("li", {}, "一致するチャットはありません"));
  }
  async function search() {
    const q = input.value.trim();
    if (!q) {
      draw(config.chat_mode_floor === "secret" ? [] : chats.filter(item => item.effective_chat_mode !== "secret"));
      return;
    }
    const request = new AbortController();
    pending = request;
    try {
      const results = await api(`/api/chats?${new URLSearchParams({q, limit: "1000"})}`,
        {signal: request.signal});
      if (node.open && !request.signal.aborted) draw(results);
    } catch (error) { if (!request.signal.aborted) report(error); }
  }
  input.addEventListener("input", () => {
    clearTimeout(debounce);
    pending?.abort();
    items.replaceChildren();
    debounce = setTimeout(search, 200);
  });
  node.addEventListener("keydown", event => {
    const links = [...items.querySelectorAll("a")];
    if (!links.length || !["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    if (index === -1 && event.key === "ArrowUp") index = 0;
    index = (index + (event.key === "ArrowDown" ? 1 : -1) + links.length) % links.length;
    links[index].focus();
  });
  items.addEventListener("click", event => {
    const link = event.target.closest("a");
    if (!link) return;
    node.close();
    if (link.hash === location.hash) active?.showMessage?.(route.params.get("message"));
  });
  node.addEventListener("close", () => {
    clearTimeout(debounce);
    pending?.abort();
  }, {once: true});
  search();
}

function quotaSummary(quota) {
  const windows = quota?.subscriptions?.codex?.windows;
  const readings = Object.entries(windows ?? {}).map(([window, reading]) => `${window} ${reading.used_percent}%`);
  return readings.length ? `Codex のサブスク使用率 · ${readings.join(" · ")}` : "サブスク使用率";
}

function quotaContent(quota) {
  if (!quota) return el("p", {}, "読み込み中…");
  const now = Date.now() / 1000;
  return el("div", {class: "stack"},
    ...[["codex", "Codex"], ["claude", "Claude"]].map(([key, name]) => {
      const provider = quota.subscriptions?.[key];
      return el("section", {class: "stack"}, el("h3", {}, `${name} のサブスク使用率`),
        ...["5h", "7d"].map(window => {
          const reading = provider?.windows[window];
          if (!reading) return el("small", {}, `${window} · ${provider?.loading ? "読み込み中…" : "未取得"}`);
          const age = Math.max(0, Math.floor((now - (reading.observed_at ?? provider.observed_at)) / 60));
          const freshness = age < 1 ? "1 分未満前" : age < 60 ? `${age} 分前` : `${Math.floor(age / 60)} 時間 ${age % 60} 分前`;
          const reset = reading.resets_at == null ? "リセット時刻は未取得"
            : `リセット ${new Date(reading.resets_at * 1000).toLocaleString("ja-JP")}`;
          return el("div", {class: "stack"},
            el("label", {}, `${window} · ${reading.used_percent}%`,
              el("progress", {value: Math.min(reading.used_percent, 100), max: 100})),
            el("small", {}, `${reset} · 取得 ${freshness}${reading.resets_at <= now && reading.resets_at != null ? " · 更新待ち" : ""}`));
        }));
    }));
}

function thinkingPreference() {
  const box = el("input", {type: "checkbox"});
  box.checked = stored("orch.thinking.open") === "true";
  box.addEventListener("change", () => save("orch.thinking.open", String(box.checked)));
  return el("label", {class: "check"}, box, "思考の過程を最初から開く");
}

async function logout(all = false) {
  if (all && !await ask("全ての端末からログアウトしますか？", "全ての端末で再ログインが必要になります。",
    "全ての端末からログアウト")) return;
  try {
    await api("/api/logout", {body: {all}});
  } catch (error) {
    if (error.status !== 401) { report(error); return; }
  }
  const serviceWorker = navigator.serviceWorker;
  if (serviceWorker?.controller) serviceWorker.controller.postMessage("logout");
  else serviceWorker?.getRegistration().then(registration => registration?.active?.postMessage("logout")).catch(() => {});
  showLogin();
}

function setReasoningSetting(value, {purged = false} = {}) {
  if (!config || (config.capture_reasoning === value && !purged)) return;
  config.capture_reasoning = value;
  window.dispatchEvent(new CustomEvent("orch-reasoning-settings", {detail: {enabled: value, purged}}));
}

function modelDisplay(data) {
  return data.display_model ?? data.model_id ?? data.model_label;
}

function component(name) {
  return config?.profile.components[name] === true;
}

async function loadUIConfig() {
  const [data, profile] = await Promise.all([api("/api/ui-config"), api("/api/profile")]);
  return {...data, profile};
}

async function refreshUIConfig() {
  const session = config;
  const data = await api("/api/ui-config");
  if (!config || config !== session) return;
  config.display_model = data.display_model;
  config.model_id = data.model_id;
  if (config.chat_mode_floor !== data.chat_mode_floor) {
    config.chat_mode_floor = data.chat_mode_floor;
    historySearch?.clear();
    if (currentDialog?.querySelector(".search-results")) currentDialog.close();
  }
  const changedDefault = config.default_provider_id !== data.default_provider_id;
  const changedChoices = JSON.stringify(config.provider_choices) !== JSON.stringify(data.provider_choices);
  config.default_provider_id = data.default_provider_id;
  config.provider_choices = data.provider_choices;
  const display = modelDisplay(config);
  for (const label of document.querySelectorAll("[data-display-model]")) {
    label.textContent = display;
    if (label.hasAttribute("title")) label.title = display;
  }
  for (const id of document.querySelectorAll("[data-model-id]")) id.textContent = config.model_id ?? config.model_label;
  setReasoningSetting(data.capture_reasoning);
  if (changedDefault || changedChoices) drawTopbar();
}

const engineStates = {
  on: ["ON", "エンジンを停止"],
  off: ["OFF", "エンジンを起動"],
  starting: ["起動中", "起動中のエンジンを停止"],
  stopping: ["停止中", "エンジンは停止中"],
  busy: ["GPU使用中", "別の処理が GPU を使用しています"],
  unknown: ["確認不可", "エンジンの状態を取得できません"],
};

function paintEnginePower(control) {
  const engine = config?.enginePower;
  if (!control || !engine?.control) return;
  const [label, action] = engineStates[engine.state];
  const state = engine.control.available ? action : (engine.control.profile === "local" ?
    "config/local.toml のエンジン操作コマンドを確認してください" : "エンジン操作には管理者による初回設定が必要です");
  const memory = engine.gpu_memory_mib == null ? "" : ` · GPU ${engine.gpu_memory_mib.toLocaleString("ja-JP")} MiB`;
  control.dataset.state = engine.state;
  control.lastElementChild.textContent = label;
  control.title = state + memory;
  control.setAttribute("aria-label", state + memory);
  control.disabled = enginePending || engine.in_progress || !engine.control.available ||
    !["on", "off", "starting"].includes(engine.state);
}

function updateEnginePower(session, data) {
  if (session !== config || !session) return;
  if (data.error && data.error !== session.enginePower?.error) report(new ApiError(503, data));
  const supported = Boolean(session.enginePower?.control);
  session.enginePower = data;
  if (supported !== Boolean(data?.control)) drawTopbar();
  else paintEnginePower(topbar.querySelector(".engine-power"));
}

async function refreshEnginePower() {
  const session = config;
  if (!session || document.hidden || enginePending || engineSample) return;
  const sample = new AbortController();
  engineSample = sample;
  try {
    const data = await api("/api/engine-power", {signal: sample.signal});
    if (!sample.signal.aborted) updateEnginePower(session, data);
  } catch {
    if (!sample.signal.aborted && session.enginePower?.control) {
      updateEnginePower(session, {...session.enginePower, state: "unknown", gpu_memory_mib: null});
    }
  } finally {
    if (engineSample === sample) engineSample = undefined;
  }
}

async function changeEnginePower() {
  if (enginePending) return;
  const session = config;
  const previous = session.enginePower;
  enginePending = true;
  engineSample?.abort();
  engineSample = undefined;
  paintEnginePower(topbar.querySelector(".engine-power"));
  try {
    const current = await api("/api/engine-power");
    updateEnginePower(session, current);
    if (config !== session || current.control?.profile !== previous.control.profile ||
        current.state !== previous.state || !current.control.available || current.in_progress) return;
    const stop = current.state !== "off";
    if (stop) {
      const {local_turns, workflow_runs} = current.activity;
      const activity = local_turns || workflow_runs ?
        `処理中のローカルチャット ${local_turns} 件、進行中のワークフロー ${workflow_runs} 件。
` : "";
      if (!await ask("ローカルエンジンを停止しますか？",
        activity + "ローカルエンジンを使用中の処理は失敗することがあります。", "停止する")) return;
    }
    if (config !== session) return;
    await api("/api/engine-power", {body: {profile: current.control.profile,
      action: stop ? "stop" : "start", confirmed: stop}});
  } catch (error) {
    report(error);
  } finally {
    enginePending = false;
    paintEnginePower(topbar.querySelector(".engine-power"));
    refreshEnginePower();
  }
}

function reasoningSettings(node, highlight) {
  const label = "モデルの推論を記録する（デバッグ）";
  const toggle = el("input", {id: "capture-reasoning", type: "checkbox", role: "switch", disabled: true});
  toggle.checked = Boolean(config.capture_reasoning);
  const retention = el("small");
  const status = el("small", {role: "status"});
  const purge = button("保存した推論を全て削除", async () => {
    const confirmed = await ask("保存した推論を全て削除しますか？", "元に戻せません。", "全て削除");
    if (confirmed) {
      try {
        await api("/api/reasoning", {method: "DELETE"});
        setReasoningSetting(config?.capture_reasoning, {purged: true});
        toast("保存した推論を全て削除しました。");
      } catch (error) { report(error); }
    }
    if (config && !currentDialog?.open) settings({highlight: true});
  }, {class: "danger", disabled: true});
  function show(data) {
    setReasoningSetting(data.capture_reasoning);
    toggle.checked = data.capture_reasoning;
    toggle.disabled = false;
    retention.textContent = `推論の記録は ${data.reasoning_retention_days} 日で自動で消えます。`;
    const count = data.reasoning_count.toLocaleString("ja-JP");
    const size = (data.reasoning_bytes / 1024).toLocaleString("ja-JP", {maximumFractionDigits: 1});
    purge.textContent = `保存した推論を全て削除（${count} 件・${size} KB）`;
    purge.disabled = !data.reasoning_count;
    status.textContent = "";
  }
  toggle.addEventListener("change", async () => {
    toggle.disabled = true;
    try {
      show(await api("/api/settings", {method: "PATCH", body: {capture_reasoning: toggle.checked}}));
    } catch (error) {
      toggle.checked = Boolean(config?.capture_reasoning);
      toggle.disabled = false;
      status.textContent = error.message;
    }
  });
  api("/api/settings").then(data => {
    if (!node.open || !toggle.isConnected) return;
    show(data);
    if (highlight) toggle.focus();
  }).catch(error => { status.textContent = error.message; });
  return el("section", {class: "stack"},
    el("label", {class: "check"}, toggle, label),
    el("small", {}, "オンにすると、ローカルモデルが考える過程を有効にし、その文をこの機材の中だけに保存します。回答が遅くなり、内容が変わることがあります。推論の文は監査の根拠ではありません。"),
    retention, el("div", {class: "actions"}, purge), status);
}

function settings({highlight = false} = {}) {
  closeDrawer();
  const tabs = el("div", {class: "settings-tabs"});
  const body = el("div", {class: "settings-content stack"});
  const subscriptions = el("div");
  const content = el("div", {class: "settings-layout"}, tabs, body);
  const node = dialog("設定", content, "settings-dialog");
  let tab = "";
  let tabController;
  function select(name) {
    tabController?.abort();
    tabController = new AbortController();
    const {signal} = tabController;
    tab = name;
    content.classList.add("selected");
    for (const control of tabs.querySelectorAll("button")) control.setAttribute("aria-pressed", String(control.dataset.tab === tab));
    body.replaceChildren(button("← 設定", () => content.classList.remove("selected"), {class: "settings-back"}),
      el("h3", {}, name));
    if (name === "利用枠") {
      subscriptions.replaceChildren(quotaContent(quotaData));
      body.append(chip("quota", 32), subscriptions);
      if (config.profile.components.usage_readers.includes("agy")) body.append(agyQuota(signal));
    }
    if (name === "一般") body.append(el("p", {}, `新しいチャットの既定のモード · ${modes[config.default_chat_mode ?? "manual"][0]}`),
      el("small", {}, "config/orch.toml の ui.default_chat_mode で変更します"),
      el("p", {}, "稼働中のモデル · ", el("strong", {"data-display-model": ""}, modelDisplay(config)),
        el("br"), el("small", {}, "モデル ID · ", el("code", {"data-model-id": ""}, config.model_id ?? config.model_label))),
      thinkingPreference(),
      reasoningSettings(node, highlight),
      el("h3", {}, "キーボードショートカット"),
      el("dl", {class: "shortcuts"}, ...[["新しいチャット", "Ctrl+Shift+O"], ["サイドバー", "Ctrl+Shift+S"],
        ["チャットを検索", "Ctrl+K"], ["入力欄へ", "Shift+Esc"], ["改行", "Shift+Enter"]]
        .flatMap(([label, keys]) => [el("dt", {}, label), el("dd", {}, keys)])),
      el("p", {}, "クラウドの頭脳では回答のために会話履歴を送信します。通常モードの Web 検索やワークフローのクラウドステップも外部送信を行います。シークレットモードの頭脳はローカルに固定されます。"));
    if (name === "頭脳") body.append(brainSettings({signal, changed: refreshUIConfig, usageReaders: config.profile.components.usage_readers}));
    if (name === "記事の既定") {
      api("/api/templates", {signal}).then(rows => {
        if (signal.aborted) return;
        const template = rows.find(row => row.id === "research-article-ja");
        if (!template) {
          body.append(el("p", {}, "有効な記事ワークフローがありません。"));
          return;
        }
        body.append(workflowDefaultsForm({template, signal, report, async changed() {
          catalog = await templates(true);
          drawSidebar();
          if (!signal.aborted) select(name);
        }}));
      }).catch(error => { if (!signal.aborted) report(error); });
    }
    if (name === "委任テンプレート") {
      api("/api/workflows?class=platform").then(rows => {
        if (tab !== name || !node.open) return;
        body.append(el("ul", {class: "list"}, rows.map(row =>
          el("li", {}, linkTo("workflows", row.id, row.title),
            el("small", {}, row.active_version ? `有効 v${row.active_version}` : "未承認の版")))));
      }).catch(report);
    }
    if (name === "外部送信の記録") {
      const log = el("div", {class: "stack"}, el("small", {}, "読み込んでいます…"));
      body.append(log);
      loadEgress(log).catch(error => log.replaceChildren(el("p", {}, error.message)));
    }
    if (name === "情報") body.append(el("p", {}, "Cosmorin"), el("p", {}, VERSION), el("p", {}, location.host),
      el("div", {class: "actions"}, button("ログアウト", () => logout()),
        button("全ての端末からログアウト", () => logout(true))));
  }
  const sections = ["一般", component("brain_selector") && "頭脳", component("workflows") && "記事の既定",
    "利用枠", component("egress_policy") && "外部送信の記録",
    config.profile.components.delegation.length > 0 && "委任テンプレート", "情報"];
  for (const name of sections.filter(Boolean)) tabs.append(button(name, () => select(name), {"data-tab": name}));
  if (highlight || !mobile.matches) select("一般");
  const update = () => api("/api/quota").then(data => {
    quotaData = data;
    if (node.open && tab === "利用枠") subscriptions.replaceChildren(quotaContent(quotaData));
  }).catch(report);
  update();
  const poll = setInterval(update, 10000);
  node.addEventListener("close", () => { tabController?.abort(); clearInterval(poll); }, {once: true});
}

async function loadEgress(target) {
  const parts = new Intl.DateTimeFormat("en-CA", {timeZone: "Asia/Tokyo", year: "numeric", month: "2-digit"})
    .formatToParts(new Date());
  const month = ["year", "month"].map(type => parts.find(part => part.type === type).value).join("-");
  const [rows, daily, recent] = await Promise.all([
    api("/api/egress?limit=100"), api(`/api/egress/daily?from=${month}-01`),
    api(`/api/egress?since=${Date.now() / 1000 - 30 * 86400}&limit=1000`),
  ]);
  const totals = new Map();
  for (const row of daily) {
    const total = totals.get(row.provider) ?? {calls: 0, in_tok: 0, out_tok: 0, cached_tok: 0};
    for (const key of Object.keys(total)) total[key] += row[key];
    totals.set(row.provider, total);
  }
  const counts = new Map();
  for (const row of recent) {
    for (const item of row.screening.filter(item => item.class === "review")) {
      counts.set(item.rule, (counts.get(item.rule) ?? 0) + 1);
    }
  }
  const results = {sent: "送信", refused: "拒否", failed: "失敗", cancelled: "取消"};
  target.replaceChildren(el("h4", {}, "今月の集計"), ...[...totals].map(([provider, value]) =>
    el("p", {}, `${provider} · ${value.calls} 回 · 入力 ${value.in_tok} / 出力 ${value.out_tok} / キャッシュ ${value.cached_tok}`)),
    counts.size ? el("div", {}, el("h4", {}, "確認の理由（直近 30 日）"),
      el("ul", {}, ...[...counts].map(([rule, count]) => el("li", {}, `${rule} · ${count} 件`)))) : null,
    rows.length ? el("div", {class: "egress-table"}, el("table", {},
      el("thead", {}, el("tr", {}, ...["時刻", "送り先", "ツール・ノード", "理由", "字数", "結果"].map(label => el("th", {}, label)))),
      el("tbody", {}, rows.map(row => el("tr", {},
        el("td", {}, new Date(row.ts * 1000).toLocaleString("ja-JP")),
        el("td", {}, `${row.provider} · ${row.model}`),
        el("td", {}, row.run_id ? linkTo("runs", row.run_id, row.tool ? `@${row.tool}` : row.node_id)
          : row.chat_id ? linkTo("chat", row.chat_id, `@${row.tool}`) : "—"),
        el("td", {}, row.reason), el("td", {}, row.payload_chars), el("td", {}, results[row.outcome] ?? row.outcome))))))
      : el("p", {}, "表示できる外部送信の記録はありません。"));
}

function historyGroup(seconds) {
  const then = new Date(seconds * 1000);
  const today = new Date();
  const day = date => Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86400000;
  const age = day(today) - day(then);
  if (age <= 0) return "今日";
  if (age === 1) return "昨日";
  if (age <= 7) return "過去 7 日間";
  if (age <= 30) return "過去 30 日間";
  return then.toLocaleDateString("ja-JP", {year: "numeric", month: "long"});
}

function drawSidebar() {
  historySearch ??= chatHistorySearch();
  const focus = sidebar.contains(document.activeElement) && document.activeElement.dataset.focusKey;
  const focusedResult = historySearch.results.contains(document.activeElement) && document.activeElement;
  const row = (image, label, fn, attrs = {}) => button([
    image, el("span", {class: "nav-label"}, label),
  ], fn, {class: "nav-row", title: label, "aria-label": label, "data-focus-key": label, ...attrs});
  const groups = Map.groupBy(chats, item => historyGroup(item.updated_at));
  const alerted = new Set(waiting.map(item => item.chat_id ?? linkedChat(item.run_id)?.[0]));
  const home = row(icon("new"), "新しいチャット", () => newChat({focus: true}));
  const runLink = row(chip("runs", 32), "ラン", () => { closeDrawer(); routeTo("runs"); },
    {"aria-current": route?.name === "runs" ? "page" : null});
  if (waiting.length) runLink.append(el("span", {class: "wait-count", "aria-label": `確認待ち ${waiting.length} 件`}, String(waiting.length)));
  const settingsRow = row(icon("settings"), "設定", settings);
  if (quotaData) settingsRow.querySelector(".nav-label").append(el("small", {}, quotaSummary(quotaData)));
  sidebar.replaceChildren(
    el("header", {class: "side-brand"},
      button([chip("app-icon", 24), icon("sidebar"), el("span", {class: "nav-label"}, "Cosmorin")], toggleSidebar,
        {class: "side-mark sidebar-toggle", "aria-label": collapsed ? "サイドバーを開く" : "サイドバーを閉じる",
          title: "サイドバー Ctrl+Shift+S", "data-focus-key": "sidebar"}),
      iconButton(mobile.matches ? "close" : "sidebar", "サイドバーを閉じる", toggleSidebar, {class: "sidebar-close icon-button"})),
    el("nav", {class: "side-actions", "aria-label": "メインメニュー"},
      component("chat") ? el("div", {class: "side-pair"}, home,
        component("secret_mode") ? iconButton("lock", "シークレットチャットを始める",
          () => newChat({mode: "secret", focus: true})) : null) : null,
      component("chat") ? row(icon("search"), "チャットを検索", searchChats, {class: "nav-row rail-search"}) : null,
      component("workflows") ? row(chip("launch", 32), "ワークフロー", () => { closeDrawer(); routeTo("workflows"); },
        {"aria-current": route?.name === "workflows" ? "page" : null}) : null,
      component("workflows") ? runLink : null),
    historySearch.field,
    el("div", {class: "side-scroll"}, historySearch.results, historySearch.history),
    el("footer", {}, settingsRow));
  historySearch.history.replaceChildren(
      catalog.length ? el("section", {}, el("h2", {}, "ワークフロー"),
        ...catalog.slice(0, 5).map(template => row(el("span", {class: "catalog-line", "aria-hidden": "true"}), template.title,
          () => newChat({template, focus: true}))),
        catalog.length > 5 ? linkTo("workflows", null, "すべて表示") : null) : null,
      ...[...groups].map(([name, items]) => el("section", {}, el("h2", {}, name), ...items.map(item => {
        const label = item.title || "新しいチャット";
        return el("div", {class: "side-pair history-row"}, linkTo("chat", item.id, [
          item.effective_chat_mode === "secret" ? icon("lock", 14) : item.effective_chat_mode === "auto" ? icon("zap", 12) : null, el("span", {class: "nav-label"}, label),
          alerted.has(item.id) ? el("span", {class: "wait-dot", "aria-label": "確認待ち"}) : null,
        ], {class: "nav-row", "aria-current": route?.name === "chat" && route.id === item.id ? "page" : null,
          title: label, "data-focus-key": item.id}),
        iconButton("more", `${label} の操作`, () => {
          closeDrawer();
          const body = el("div", {class: "dialog-body stack"},
            button("名前を変更", () => renameChat(item.id, item.title, modal, body)),
            button("削除", () => { modal.close(); deleteChat(item.id); }, {class: "danger"}));
          const modal = dialog(label, body);
        }));
      }))));
  if (focus) [...sidebar.querySelectorAll("[data-focus-key]")].find(item => item.dataset.focusKey === focus)?.focus();
  if (focusedResult) focusedResult.focus();
}

function drawTopbar() {
  if (!route) return;
  const hamburger = iconButton("menu", "メニューを開く", toggleSidebar,
    {class: "hamburger icon-button", "aria-controls": "sidebar", "aria-expanded": String(drawer)});
  const mobileNew = iconButton("new", "新しいチャット", () => newChat({focus: true}), {class: "mobile-new icon-button"});
  const current = modes[currentMode] ?? modes.manual;
  const choices = config.provider_choices ?? [];
  const defaultId = config.default_provider_id ?? "local";
  const selected = chatPolicy.provider_id ?? ((route.id && (secret || chatPolicy.private_taint))
    ? (chatPolicy.effective_provider_id ?? "local") : defaultId);
  const brain = choices.find(item => item.id === selected) ?? chatPolicy.brain;
  const local = selected === "local";
  const display = local ? modelDisplay(config) : (brain?.display_name ?? selected);
  const modelAttrs = local ? {"data-display-model": ""} : {};
  const title = route.name !== "chat" ? el("strong", {}, route.name === "runs" ? "ラン" : "ワークフロー")
    : button([icon(current[1], 16), el("span", {class: "model-and-mode"},
        el("strong", {...modelAttrs, title: display}, display), el("small", {}, current[0])),
      icon("chevron", 15)], () => {
      const floor = Object.keys(modes).indexOf(config?.chat_mode_floor ?? "auto");
      const picker = choose("このチャットの頭脳", [["", "既定の頭脳"],
        ...choices.map(item => [item.id, item.display_name])]);
      const localOnly = secret || chatPolicy.private_taint;
      const pickerValue = chatPolicy.provider_id ?? (localOnly && defaultId !== "local" ? selected : "");
      picker.value = pickerValue;
      for (const option of picker.options) {
        const item = choices.find(item => item.id === (option.value || defaultId));
        option.disabled = (localOnly && (option.value || defaultId) !== "local") || item?.available === false;
      }
      const modeOptions = Object.entries(modes).flatMap(([mode, [label, glyph, name, description]], rank) => {
        if ((mode === "secret" && !component("secret_mode")) || (mode === "auto" && !component("router"))) return [];
        const blockedByBrain = mode === "secret" && !local;
        const blocked = blockedByBrain || rank < floor;
        const fresh = route.id && (mode === "secret") !== (currentMode === "secret");
        return button([icon(glyph), el("span", {}, `${label} · ${name}`,
          el("small", {}, blockedByBrain ? "ローカルの頭脳で選べます" : blocked ? "プラットフォームの方針で選べません"
            : fresh ? "新しいチャットを作ります（今のチャットは変わりません）" : description))],
          () => {
            if (blocked) return;
            currentDialog?.close();
            if (fresh) newChat({mode, focus: true, providerId: mode === "secret" ? "local" : chatPolicy.provider_id});
            else active.setMode?.(mode);
          }, {class: "mode-option", "aria-disabled": String(blocked), "aria-pressed": String(mode === currentMode)});
      });
      const usageView = new AbortController();
      const modal = dialog("チャットのモード", el("div", {class: "dialog-body stack"},
        component("brain_selector") ? el("label", {class: "stack"}, "このチャットの頭脳", picker) : null,
        config.profile.components.usage_readers.length
          ? pickerUsage(localOnly ? choices.filter(item => item.id === "local") : choices, usageView.signal) : null,
        !local ? el("small", {}, "回答を作るために、選んだ頭脳へ会話履歴を送ります。") : null,
        ...modeOptions), "model-dialog");
      modal.addEventListener("close", () => usageView.abort(), {once: true});
      picker.addEventListener("change", async () => {
        picker.disabled = true;
        if (await active?.setBrain?.(picker.value || null)) modal.close();
        else {
          picker.value = pickerValue;
          picker.disabled = false;
        }
      });
    }, {class: "model-button", "aria-label": "チャットのモード"});
  const chatMenu = route.name === "chat" && route.id ? iconButton("more", "チャットの操作", () => {
    const id = route.id;
    const body = el("div", {class: "dialog-body stack"},
      button("名前を変更", () => renameChat(id, chatTitle, modal, body)),
      chatPolicy.private_taint ? el("small", {}, "この機材の中だけの資料を読んだチャット") : null,
      el("a", {href: `#/runs?chat=${id}`}, "このチャットのラン"),
      button("削除", () => { modal.close(); deleteChat(id); }, {class: "danger"}));
    const modal = dialog("チャットの操作", body);
    modal.addEventListener("click", event => { if (event.target.closest("a")) modal.close(); });
  }) : null;
  const parent = route.name === "runs" && route.id ? linkedChat(route.id)?.[0] : null;
  const back = route.name === "runs" && route.id ?
    (parent ? linkTo("chat", parent, "← チャットに戻る") : linkTo("runs", null, "← ラン")) : null;
  const chatLabel = route.name === "chat" && route.id && chatTitle ?
    el("strong", {class: "chat-title", title: chatTitle}, chatTitle) : null;
  const power = route.name === "chat" && local && config.enginePower?.control ?
    button([icon("power", 15), el("span")], changeEnginePower, {class: "engine-power"}) : null;
  paintEnginePower(power);
  topbar.replaceChildren(...[hamburger, back, title, power, chatLabel, el("span", {class: "spacer"}), chatMenu, mobileNew].filter(Boolean));
}

function setChatTitle(title) {
  if (chatTitle === title) return;
  chatTitle = title;
  drawTopbar();
}

async function refreshChats() {
  const data = await api("/api/chats?limit=200");
  if (config) {
    chats = data;
    drawSidebar();
    if (!historySearch.results.hidden) historySearch.refresh();
  }
}
async function refreshQuota(redraw = true) {
  const data = await api("/api/quota");
  if (config) {
    quotaData = data;
    if (redraw) drawSidebar();
  }
}
async function refreshWaiting() {
  const data = await api("/api/approvals?state=pending&limit=50");
  if (!config) return;
  const key = item => item.approval_id ?? `${item.run_id}:${item.node_id}`;
  const previous = new Set(waiting.map(key));
  waiting = data;
  for (const item of waiting) {
    const chat = item.chat_id ?? linkedChat(item.run_id)?.[0];
    if (previous.has(key(item)) || chat && route.name === "chat" && route.id === chat) continue;
    const name = chats.find(entry => entry.id === chat)?.title ?? item.title;
    const target = chat ? "chat" : item.workflow_id ? "workflows" : "runs";
    toast(`「${name}」で確認が必要です`, linkTo(target, chat ?? item.workflow_id ?? item.run_id, "開く"));
  }
  document.title = `${waiting.length ? `(${waiting.length}) ` : ""}Cosmorin ワークスペース`;
  drawSidebar();
}

function canvasHash(name, value, tab) {
  const params = new URLSearchParams(route.params);
  params.delete("artifact");
  params.delete("edit");
  params.delete("preview");
  params.delete("tab");
  if (value) params.set(name, value);
  if (tab) params.set("tab", tab);
  return `#${route.path}${params.size ? `?${params}` : ""}`;
}
function openPanel(name, value, tab) {
  if (panel.hidden) panelTrigger = document.activeElement;
  location.hash = canvasHash(name, value, tab);
}
function closePanel() {
  history.replaceState(null, "", canvasHash());
  render();
}

async function drawPanel() {
  const kind = ["edit", "preview", "artifact"].find(name => route.params.has(name));
  const target = kind && route.params.get(kind).split(":");
  const artifactId = kind === "artifact" && target.length === 1 && /^art_[a-f0-9]{32}$/.test(target[0]);
  const valid = artifactId || target?.every(value => validId.test(value)) && target.length === (kind === "edit" ? 2 : 3);
  const key = valid ? [kind, ...target, route.params.get("tab")].join(":") : null;
  if (panelView?.key === key) return;
  panelView?.abort();
  panelView = undefined;
  panelSecret = false;
  repaintBanner();
  if (!key) {
    panel.hidden = true;
    panel.replaceChildren();
    updateDrawer();
    if (panelTrigger?.isConnected) panelTrigger.focus();
    panelTrigger = undefined;
    return;
  }
  const view = new AbortController();
  view.key = key;
  panelView = view;
  closeDrawer();
  panel.hidden = false;
  panel.setAttribute("role", "dialog");
  panel.replaceChildren(el("header", {}, iconButton("close", "閉じる", closePanel), "読み込んでいます…"));
  updateDrawer();
  panel.querySelector("button")?.focus();
  try {
    await canvas(panel, {kind, target, tab: route.params.get("tab"), signal: view.signal, close: closePanel,
      productionStorage: component("production_storage"),
      setSecret(value) { panelSecret = value; repaintBanner(); },
      refresh() { return active?.refresh?.(); }});
  } catch (error) {
    if (!view.signal.aborted) panel.append(el("p", {class: "notice error", role: "alert"}, error.message));
  }
}

function ensureRoute(id) {
  history.replaceState(null, "", routeHash("chat", id));
  route = readRoute();
  active.key = route.path;
  drawTopbar();
  drawSidebar();
}

async function render() {
  if (!config) return;
  const previous = route;
  route = readRoute();
  closeDrawer();
  const key = route.name === "runs" && route.params.has("chat") ? `${route.path}?${route.params.get("chat")}` : route.path;
  if (active?.key === key && !route.legacyArtifact) {
    const message = route.params.get("message");
    if (message !== previous?.params.get("message")) active.showMessage?.(message);
    return drawPanel();
  }
  active?.abort();
  const view = new AbortController();
  view.key = key;
  active = view;
  chatTitle = "";
  setChatMode(config.default_chat_mode ?? "manual");
  drawSidebar();
  page.replaceChildren();
  const current = route;
  if (!component(current.name === "chat" ? "chat" : "workflows")) {
    if (current.name === "chat" && component("workflows")) routeTo("workflows");
    else if (current.name !== "chat" && component("chat")) routeTo("chat");
    return;
  }
  try {
    const opened = drawPanel();
    const seed = draftSeed;
    draftSeed = undefined;
    await views[current.name](page, {
      id: current.id, version: current.version, signal: view.signal, seed, controller: view, ensureRoute,
      edition: config.profile.edition,
      defaultMode: config.default_chat_mode ?? "manual", setSecret, setChatMode,
      defaultProvider: () => config.default_provider_id ?? "local",
      delegationConfig: config.delegation ?? {tools: []}, report, toast, refreshChats, refreshQuota, refreshWaiting,
      captureReasoning: config.capture_reasoning, openReasoningSettings: () => settings({highlight: true}),
      templates, newChat, ask, openPanel, quotaContent, quotaSummary, setChatTitle,
      matchedMessage: current.params.get("message"),
      refreshTemplates: async () => { catalog = await templates(true); if (config) drawSidebar(); },
      chatFilter: current.params.get("chat"), chats: () => chats,
    });
    await opened;
    if (current.legacyArtifact && !view.signal.aborted && current.id) {
      const run = await api(`/api/runs/${current.id}`, {signal: view.signal});
      const item = mainArtifact(run);
      if (item) openPanel("artifact", `${run.id}:${item.node}:${item.name}`);
    }
  } catch (error) { if (!view.signal.aborted) report(error); }
}

function showLogin(error) {
  config = undefined;
  active?.abort();
  active = undefined;
  panelView?.abort();
  panelView = undefined;
  currentDialog?.close();
  historySearch?.clear();
  historySearch = undefined;
  page.replaceChildren();
  sidebar.replaceChildren();
  topbar.replaceChildren();
  panel.replaceChildren();
  toasts.replaceChildren();
  chats = [];
  waiting = [];
  chatTitle = "";
  clearInterval(timer);
  clearInterval(engineTimer);
  engineSample?.abort();
  engineSample = undefined;
  shell.hidden = true;
  login.hidden = false;
  loginError.textContent = error?.message ?? "";
  loginError.hidden = !error;
}

function signedIn(data) {
  config = data;
  login.hidden = true;
  shell.hidden = false;
  form.reset();
  render();
  refreshEnginePower();
  engineTimer = setInterval(refreshEnginePower, 5000);
  if (component("workflows")) templates().then(data => { catalog = data; if (config) drawSidebar(); }).catch(report);
  if (component("chat")) refreshChats().catch(report);
  refreshQuota().catch(report);
  refreshWaiting().catch(report);
  let tick = 0;
  timer = setInterval(() => {
    refreshWaiting().catch(report);
    if (++tick % 4 === 0) {
      refreshQuota().catch(report);
      refreshUIConfig().catch(report);
    }
  }, 15000);
}

onAuthRequired(() => showLogin());
form.addEventListener("submit", async event => {
  event.preventDefault();
  const submit = form.querySelector("button");
  submit.disabled = true;
  submit.textContent = "確認中…";
  loginError.hidden = true;
  try {
    await api("/api/login", {body: {token: form.elements.token.value}});
    signedIn(await loadUIConfig());
  } catch (error) {
    showLogin(error);
  } finally {
    submit.disabled = false;
    submit.textContent = "続ける";
  }
});

scrim.addEventListener("click", closeDrawer);
mobile.addEventListener("change", () => { closeDrawer(); updateDrawer(); drawSidebar(); });
overlay.addEventListener("change", updateDrawer);
addEventListener("hashchange", render);
addEventListener("focus", () => {
  if (!config) return;
  refreshWaiting().catch(report);
  refreshUIConfig().catch(report);
  refreshEnginePower();
});
document.addEventListener("visibilitychange", refreshEnginePower);
addEventListener("keydown", event => {
  if (!config || currentDialog?.open) return;
  if (event.key === "Escape" && drawer) { event.preventDefault(); closeDrawer(); return; }
  if (event.key === "Escape" && !panel.hidden && !event.defaultPrevented) { closePanel(); return; }
  if (event.key === "Tab" && (drawer || (!panel.hidden && overlay.matches))) {
    const region = drawer ? sidebar : panel;
    const options = [...region.querySelectorAll("button:not(:disabled), a[href], input, textarea, select, summary")]
      .filter(control => control.getClientRects().length && control.tabIndex >= 0);
    if (options.length && (event.shiftKey ? document.activeElement === options[0] : document.activeElement === options.at(-1))) {
      event.preventDefault();
      (event.shiftKey ? options.at(-1) : options[0]).focus();
    }
  }
  const modifier = event.metaKey || event.ctrlKey;
  const key = event.key.toLowerCase();
  if (modifier && event.shiftKey && key === "s") { event.preventDefault(); toggleSidebar(); }
  if (modifier && event.shiftKey && key === "o") { event.preventDefault(); newChat({focus: true}); }
  if (modifier && key === "k") { event.preventDefault(); searchChats(); }
  if (event.shiftKey && key === "escape") document.querySelector("#message")?.focus();
});

loadUIConfig().then(signedIn).catch(error => showLogin(error.status === 401 ? null : error));
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
