/* SPDX-License-Identifier: Apache-2.0 */
import {api, follow, newKey, readEvents, request} from "../lib/api.js";
import {button, duration, el, notice, routeTo} from "../lib/dom.js";
import {approvalState, terminal} from "../lib/config.js";
import {chip} from "../lib/chips.js";
import {copyButton, icon, iconButton} from "../lib/icons.js";
import {chatRuns, stored} from "../lib/links.js";
import {progressCard} from "../lib/run-card.js";
import {answerStats, applyEvent, errors, searchCard, sourceList} from "../lib/turns.js";
import {
  askInputs, blockedReason, draftInputs, lengthRequest, missingInputs, parameterForm, primaryInput, validateWorkflow, workflowPayload,
} from "../lib/workflows.js";
import {decisionRecord, gate} from "../panels/approval.js";
import {render as markdown} from "../renderers/markdown.js";
import {traceSections, eventSequence, reasoningSection} from "../lib/trace.js";
import {approvalCard, delegationCards, modes} from "../lib/delegation.js";
import {externalURL} from "../renderers/registry.js";

const secretSearch = "シークレットモードでは使えません（クラウド）";
const reduced = matchMedia("(prefers-reduced-motion: reduce)");
const touch = matchMedia("(pointer: coarse)");
const narrow = matchMedia("(max-width: 767px)");
const dot = () => el("span", {class: "thinking-dot", "aria-label": "回答を作成中"});

function sessionValue(key) {
  try { return sessionStorage.getItem(key) ?? ""; } catch { return ""; }
}

function setSession(key, value) {
  try {
    if (value) sessionStorage.setItem(key, value);
    else sessionStorage.removeItem(key);
  } catch {}
}

export async function mount(root, context) {
  const {signal, controller, seed, defaultMode, setChatMode, delegationConfig, report, toast, ensureRoute, refreshChats,
    refreshQuota, refreshWaiting, openPanel, ask, templates, setChatTitle, openReasoningSettings} = context;
  let captureReasoning = context.captureReasoning;
  let id = context.id;
  let chatMode = seed?.mode ?? defaultMode;
  let mode = chatMode === "secret" ? "secret" : "normal";
  const toolsById = new Map(delegationConfig.tools.map(item => [item.id, item]));
  const toolRef = () => refs.find(ref => ref.type === "tool");
  let toolOptions;
  let chat = {messages: [], turns: [], tool_calls: [], runs: [],
    provider_id: seed?.providerId ?? (chatMode === "secret" && !id ? "local" : null)};
  let hydrated = !id;
  let workflow = seed?.template;
  let refs = [];
  let mentionRequest;
  const labels = new Map();
  const traces = new Map();
  let searching = false;
  let active;
  let posting = false;
  let creating;
  let lastTurn;
  let lastRegeneration;
  let queuedInput;
  let draftTimer;
  let watchFrame;
  let names;
  let selected = -1;
  let mentionKey;
  let suppressed;
  let composing = false;
  let anchor;
  let matchedMessage = context.matchedMessage;
  let highlighted;
  let highlightTimer;
  const entries = new Map();
  const runs = new Map();
  const openGates = new Map();
  const records = new Map();
  const visibleRuns = new Set();
  const visibleGates = new Set();
  const waitClosed = new Set();
  const loading = el("div", {class: "skeleton column", hidden: true}, el("span"), el("span"), el("span"));
  const welcome = el("section", {class: "welcome column"});
  const timeline = el("div", {class: "timeline column", "aria-label": "会話"});
  const gateTail = el("div", {class: "gate-tail column"});
  const blank = el("div", {class: "scroll-spacer", "aria-hidden": "true"});
  const scroller = el("div", {class: "chat-scroll", tabindex: "0", "aria-label": "会話のスクロール領域"},
    loading, timeline, gateTail, blank);
  const srStatus = el("div", {class: "sr-only", role: "status"});
  const input = el("textarea", {id: "message", rows: 1, "aria-label": "メッセージ", "aria-controls": "workflow-picker",
    "aria-expanded": "false", "aria-autocomplete": "list", role: "combobox"});
  input.value = seed?.text ?? sessionValue(draftKey());
  const picker = el("div", {id: "workflow-picker", class: "popover picker", role: "listbox", "aria-label": "ワークフロー・ラン・成果物", hidden: true});
  const toolBackdrop = el("div", {class: "tool-scrim", hidden: true});
  const tools = el("div", {class: "popover tool-menu stack", hidden: true, role: "menu"});
  const tags = el("div", {class: "tool-tags"});
  const plus = iconButton("plus", "ツール", toggleTools, {"aria-haspopup": "menu", "aria-expanded": "false"});
  const send = el("button", {type: "submit", class: "send", "aria-label": "送信"});
  const form = el("form", {class: "composer"}, picker, tools, input,
    el("div", {class: "composer-actions"}, plus, tags, send));
  const down = button(icon("down", 18), () => {
    const gates = [...openGates.values()].filter(item => !visibleGates.has(item.root));
    if (gates.length) goToGate(gates[0].run);
    else {
      anchor = undefined;
      resizeSpacer();
      scroller.scrollTo({top: scroller.scrollHeight, behavior: reduced.matches ? "instant" : "smooth"});
    }
  }, {class: "jump-button", hidden: true, "aria-label": "一番下へ"});
  const footnote = el("small", {class: "composer-note"});
  const recording = button([el("span", {"aria-hidden": "true"}, "●"), " 推論を記録中"],
    openReasoningSettings, {class: "recording-indicator"});
  const footer = el("div", {class: "chat-footer column"}, down, form, footnote);
  const view = el("div", {class: "chat-view"}, srStatus, welcome, scroller, footer, toolBackdrop);
  root.replaceChildren(view);
  const observer = new IntersectionObserver(changes => {
    for (const entry of changes) {
      const isGate = entry.target.hasAttribute("data-gate");
      const collection = isGate ? visibleGates : visibleRuns;
      if (entry.isIntersecting) collection.add(entry.target);
      else collection.delete(entry.target);
    }
    manageStreams();
    updateJump();
  }, {root: scroller});
  const layout = new ResizeObserver(() => { resizeSpacer(); updateJump(); fitPicker(); });
  layout.observe(scroller);
  layout.observe(view);
  layout.observe(footer);
  layout.observe(timeline);
  layout.observe(gateTail);

  function draftKey() { return `orch.draft.${id ?? (mode === "secret" ? "new-secret" : "new")}`; }

  function saveDraft() {
    clearTimeout(draftTimer);
    setSession(draftKey(), input.value);
  }

  function resized() {
    input.style.height = "24px";
    input.style.height = `${Math.min(narrow.matches ? 144 : 216, input.scrollHeight)}px`;
  }

  function empty() {
    return !id || (!chat.messages.length && !entries.size);
  }

  function drawWelcome() {
    view.classList.toggle("chat-empty", empty());
    welcome.hidden = !empty();
    if (!empty()) return;
    welcome.replaceChildren(chip(mode === "secret" ? "lock" : "app-icon", mode === "secret" ? 64 : 48),
      el("h1", {}, mode === "secret" ? "シークレットチャット" : "Cosmorin ワークスペース"),
      el("p", {}, mode === "secret" ? "この機材の外へは何も送りません。" : "チャットで相談し、@ でワークフローを実行できます。"),
      el("div", {class: "welcome-actions actions"},
        button([icon("bolt", 16), "ワークフローを選ぶ"], insertMention),
        mode === "normal" ? button([icon("globe", 16), "Web で調べる"], () => {
          if (!workflow && !restrictedRefs()) selectSearch();
        }, {disabled: Boolean(workflow || restrictedRefs())}) : null));
  }

  function updateComposer() {
    const stop = Boolean(active && !workflow);
    const optionalInstruction = ["review", "search"].includes(toolRef()?.id);
    send.disabled = !hydrated || posting || (!stop && !input.value.trim() && !workflow && !optionalInstruction);
    send.setAttribute("aria-label", stop ? "回答を停止" : "送信");
    send.replaceChildren(stop ? el("span", {class: "stop-square", "aria-hidden": "true"}) : icon("up"));
    input.placeholder = workflow ? `${primaryInput(workflow)?.[1].label ?? "メモ"}を入力` : "メッセージを入力（@ でツール）";
    tags.replaceChildren(...[
      searching && toolTag("検索", "globe", () => { searching = false; updateComposer(); }),
      workflow && toolTag(workflow.title, "bolt", () => selectWorkflow(undefined)),
      ...refs.map(ref => ref.type === "tool" ? delegationTag(ref) : toolTag(ref.label, refIcon(ref), () => {
        refs = refs.filter(item => item !== ref);
        updateComposer();
      })),
    ].filter(Boolean));
    const ref = toolRef();
    const hints = delegationConfig.deictic_hints ?? [];
    const advice = ref && ref.id !== "search" && !ref.context_brief && refs.length === 1 &&
      hints.some(value => input.value.includes(value));
    const localOnly = mode === "secret" || chat.private_taint;
    const brainId = chat.provider_id ?? (localOnly ? "local" : context.defaultProvider());
    footnote.replaceChildren(modes[chatMode][0], ...(captureReasoning && brainId === "local" ? [" · ", recording] : []),
      ` · ${modes[chatMode][2]}${advice
        ? " · 委任先に会話の要約を送るには「会話の要約を添える」をオンにしてください。" : ""}`);
    resized();
  }

  function toolTag(label, name, remove) {
    return el("span", {class: "tool-tag", title: label}, icon(name, 16), el("span", {}, label),
      iconButton("close", `${label}を外す`, () => { remove(); input.focus(); }));
  }

  const restrictedRefs = () => refs.some(ref => ["private", "secret"].includes(ref.sensitivity));
  const refIcon = ref => ref.type === "tool" ? toolsById.get(ref.id)?.icon ?? "at"
    : ({workflow: "bolt", artifact: "file", run: "clock"})[ref.type];
  const outgoing = refs => refs.map(({type, id, model, context_brief}) => type === "tool"
    ? {type, id, ...(model ? {model} : {}), ...(context_brief ? {context_brief} : {})} : {type, id});

  function selectSearch() {
    const item = toolsById.get("search");
    if (item?.available === false) { toast(item.sublabel); return; }
    if (!item) searching = !searching;
    else if (toolRef()?.id === "search") refs = refs.filter(ref => ref.type !== "tool");
    else refs = [...refs.filter(ref => ref.type !== "tool"), {type: "tool", id: item.id, label: item.label}];
    toolOptions = undefined;
    updateComposer();
    input.focus();
  }

  function delegationTag(ref) {
    const tool = toolsById.get(ref.id) ?? ref;
    const label = tool.models?.find(item => item.id === ref.model)?.label ?? tool.model_label;
    const title = `@${ref.id}${label ? ` · ${label}` : ""}`;
    const brief = el("input", {type: "checkbox", checked: ref.context_brief});
    brief.addEventListener("change", () => { ref.context_brief = brief.checked; updateComposer(); });
    const menu = el("div", {class: "popover tool-menu delegation-options stack", hidden: toolOptions !== ref.id},
      ...((ref.id === "write" || tool.models?.length > 1) ? (tool.models ?? []).map(item =>
        button([item.label, item.hint ? el("small", {}, item.hint) : null], () => {
          ref.model = item.id;
          toolOptions = undefined;
          updateComposer();
        }, {"aria-pressed": String((ref.model ?? tool.model) === item.id)})) : []),
      ref.id !== "search" ? el("label", {class: "check"}, brief, "会話の要約を添える") : null,
      ref.id === "review" ? el("small", {}, refs.some(item => item.type !== "tool") ? "対象: 付けた成果物" : "対象: 直前の回答") : null);
    return el("span", {class: "tool-tag"}, icon(refIcon(ref), 16),
      button(title, () => { toolOptions = toolOptions === ref.id ? undefined : ref.id; updateComposer(); },
        {class: "text-button", "aria-expanded": String(toolOptions === ref.id)}),
      iconButton("close", `${title}を外す`, () => {
        refs = refs.filter(item => item !== ref);
        toolOptions = undefined;
        updateComposer();
        input.focus();
      }), menu);
  }

  function toggleTools(force) {
    const opening = typeof force === "boolean" ? force : tools.hidden;
    tools.hidden = !opening;
    toolBackdrop.hidden = !opening || !narrow.matches;
    plus.setAttribute("aria-expanded", String(opening));
    if (!opening) return;
    closePicker();
    const unavailable = mode === "secret" ? secretSearch : workflow ? "ワークフローの実行と同時には使えません"
      : restrictedRefs() ? "この機材の外へ出せない成果物を参照しています" : "";
    tools.replaceChildren(
      button([icon("globe"), el("span", {}, "Web 検索", el("small", {id: "search-reason"}, unavailable || toolsById.get("search")?.sublabel || "検索語を外部へ送ります")),
        searching || toolRef()?.id === "search" ? icon("check", 14) : null], () => {
        if (unavailable) { toast(unavailable); return; }
        toggleTools(false);
        selectSearch();
      }, {role: "menuitem", "aria-disabled": String(Boolean(unavailable)), "aria-describedby": "search-reason"}),
      button([icon("bolt"), el("span", {}, "ワークフローを実行", el("small", {}, "@ でも呼べます"))],
        () => { toggleTools(false); insertMention(); }, {role: "menuitem"}));
    tools.querySelector("button")?.focus();
  }

  function insertMention() {
    input.setRangeText("@", 0, 0, "end");
    suppressed = undefined;
    input.focus();
    changed();
  }

  function closePicker() {
    if (mentionKey) suppressed = mentionKey;
    mentionRequest?.abort();
    picker.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function fitPicker() {
    if (picker.hidden) return;
    // The chat page clips anything that extends under the header or secret banner.
    const room = form.getBoundingClientRect().top - root.getBoundingClientRect().top;
    picker.style.setProperty("--picker-room", `${room}px`);
  }

  function matchMention() {
    const end = input.selectionStart;
    if (input.selectionEnd !== end) return null;
    const match = /(?:^|\s)([@＠][^\s@＠]*)$/.exec(input.value.slice(0, end));
    return match ? {start: end - match[1].length, end, query: match[1].slice(1), raw: match[1]} : null;
  }

  function selectWorkflow(template, token) {
    if (template && mode === "secret" && template.secret === "infeasible") return;
    if (template && toolRef()) {
      toast("ツールとワークフローは同時に使えません。");
      return;
    }
    if (template) searching = false;
    workflow = template;
    if (token) input.setRangeText("", token.start, token.end, "end");
    closePicker();
    input.focus();
    drawWelcome();
    changed();
  }

  function highlight(index, reveal = false) {
    selected = index;
    for (const [position, option] of [...picker.querySelectorAll('[role="option"]')].entries()) {
      option.setAttribute("aria-selected", String(position === selected));
    }
    if (index < 0) input.removeAttribute("aria-activedescendant");
    else input.setAttribute("aria-activedescendant", `workflow-option-${index}`);
    const item = reveal && picker.querySelector('[aria-selected="true"]');
    if (!item) return;
    const bottom = item.offsetTop + item.offsetHeight;
    if (item.offsetTop < picker.scrollTop) picker.scrollTop = item.offsetTop;
    else if (bottom > picker.scrollTop + picker.clientHeight) picker.scrollTop = bottom - picker.clientHeight;
  }

  async function selectMention(ref, token) {
    if (!token || ref.disabled_reason) return;
    if (ref.type === "workflow") {
      try {
        const list = await templates();
        const fromCache = list.find(item => item.id === ref.id && item.version === ref.version);
        const template = fromCache ?? await api(`/api/workflows/${ref.id}/versions/${ref.version}`, {signal});
        if (signal.aborted || input.value.slice(token.start, token.end) !== token.raw) return;
        selectWorkflow(template, token);
      } catch (error) { if (!signal.aborted) report(error); }
      return;
    }
    if (refs.some(item => item.type === ref.type && item.id === ref.id)) return;
    if (ref.type === "tool") {
      if (workflow || restrictedRefs() || toolRef()) {
        toast("ツールはワークフローや非公開の参照と併用できません。1 件だけ追加できます。");
        return;
      }
      searching = false;
    } else {
      if (toolRef() && ["private", "secret"].includes(ref.sensitivity)) {
        toast("この機材の外へ出せない成果物はツールと併用できません。");
        return;
      }
      if (refs.filter(item => item.type !== "tool").length >= 5) {
        toast("ランと成果物の参照は 5 件までです。");
        return;
      }
    }
    refs = [...refs, ref.type === "tool" ? {type: "tool", id: ref.id, label: ref.label} : {...ref}];
    labels.set(`${ref.type}:${ref.id}`, Promise.resolve(ref.label));
    if (restrictedRefs()) searching = false;
    input.setRangeText("", token.start, token.end, "end");
    closePicker();
    input.focus();
    changed();
  }

  async function drawPicker() {
    if (composing) return;
    const token = matchMention();
    if (!token) { closePicker(); mentionKey = suppressed = undefined; return; }
    const key = `${mode}:${token.start}:${token.query}`;
    if (key === suppressed || key === mentionKey && !picker.hidden) return;
    mentionRequest?.abort();
    const pending = new AbortController();
    mentionRequest = pending;
    const requestSignal = AbortSignal.any([signal, pending.signal]);
    mentionKey = key;
    names = [];
    selected = -1;
    picker.hidden = false;
    fitPicker();
    input.setAttribute("aria-expanded", "true");
    input.removeAttribute("aria-activedescendant");
    picker.replaceChildren(el("small", {class: "picker-label"}, "候補を検索中…"));
    try {
      const query = new URLSearchParams({q: token.query, mode, limit: 20, ...(id ? {chat_id: id} : {})});
      const found = await api(`/api/mentions?${query}`, {signal: requestSignal});
      if (requestSignal.aborted) return;
      names = found;
      const templatesById = new Map((await templates()).map(template => [template.id, template]));
      if (requestSignal.aborted) return;
      const groups = {tool: "ツール", workflow: "ワークフロー", run: "ラン", artifact: "成果物"};
      let previous;
      picker.replaceChildren(...names.flatMap((ref, index) => {
        const blocked = Boolean(ref.disabled_reason);
        const template = templatesById.get(ref.id);
        const hint = blocked && template ? blockedReason(template) : ref.sublabel;
        const heading = previous !== ref.type ? el("div", {class: "picker-label"}, groups[ref.type]) : null;
        previous = ref.type;
        const option = button([icon(refIcon(ref), 18), el("span", {}, ref.label,
          el("small", {id: `workflow-option-${index}-hint`}, hint)),
          blocked && ref.type !== "tool" ? el("span", {class: "badge"}, "シークレット不可") : null], () => {
          if (!blocked) selectMention(ref, token);
          else { toast(hint); input.focus(); }
        }, {id: `workflow-option-${index}`, role: "option", tabindex: "-1",
          "data-template": ref.type === "workflow" ? ref.id : null, "data-tool": ref.type === "tool" ? ref.id : null,
          "aria-disabled": String(blocked),
          "aria-describedby": `workflow-option-${index}-hint`});
        option.addEventListener("mousedown", event => event.preventDefault());
        option.addEventListener("pointerenter", () => { if (!blocked) highlight(index); });
        return [heading, option].filter(Boolean);
      }));
      if (!names.length) picker.append(el("small", {class: "picker-label"}, "一致する候補はありません"));
      picker.scrollTop = 0;
      highlight(names.findIndex(ref => !ref.disabled_reason));
    } catch (error) {
      if (!requestSignal.aborted) picker.replaceChildren(notice(error.message, true));
    }
  }

  function changed() {
    updateComposer();
    drawPicker();
    clearTimeout(draftTimer);
    draftTimer = setTimeout(saveDraft, 500);
  }

  controller.setBrain = async provider_id => {
    if (posting || active || !hydrated) {
      toast("頭脳を切り替えるには回答の完了を待ってください。");
      return false;
    }
    try {
      if (id) {
        const value = await api(`/api/chats/${id}`, {method: "PATCH", body: {provider_id}, signal});
        chat = {...chat, ...value};
        refreshChats().catch(report);
      } else {
        chat = {...chat, provider_id};
      }
      setChatMode(chatMode, chat);
      updateComposer();
      return true;
    } catch (error) {
      if (!signal.aborted) report(error);
      return false;
    }
  };

  controller.setMode = async next => {
    if (posting) return;
    if (id) {
      try {
        const data = await api(`/api/chats/${id}`, {method: "PATCH", body: {chat_mode: next}, signal});
        chat = {...chat, ...data};
        next = data.effective_chat_mode;
        refreshChats().catch(report);
      } catch (error) { if (!signal.aborted) report(error); return; }
    } else {
      if (next === "secret" && (chat.provider_id ?? context.defaultProvider()) !== "local") return;
      clearTimeout(draftTimer);
      setSession(draftKey(), "");
    }
    chatMode = next;
    mode = next === "secret" ? "secret" : "normal";
    if (mode === "secret") {
      searching = false;
      refs = refs.filter(ref => ref.type !== "tool");
      if (workflow?.secret === "infeasible") workflow = undefined;
    }
    setChatMode(chatMode, chat);
    saveDraft();
    drawWelcome();
    updateComposer();
    drawPicker();
  };

  function resizeSpacer() {
    if (anchor?.isConnected) {
      const occupied = blank.getBoundingClientRect().top - anchor.getBoundingClientRect().top;
      blank.style.height = `${Math.max(0, scroller.clientHeight - occupied - 16)}px`;
    } else blank.style.height = "0px";
  }

  function scrollTo(element, smooth = false) {
    scroller.scrollTo({top: scroller.scrollTop + element.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 16,
      behavior: smooth && !reduced.matches ? "smooth" : "instant"});
  }

  function anchorTo(element) {
    anchor = element;
    requestAnimationFrame(() => {
      if (signal.aborted || anchor !== element) return;
      resizeSpacer();
      scrollTo(element, true);
      updateJump();
    });
  }

  function showMessage(message) {
    matchedMessage = message;
    if (!message || !hydrated) return;
    const element = timeline.querySelector(`[data-message-id="${CSS.escape(message)}"]`);
    if (!element) return;
    matchedMessage = null;
    anchor = undefined;
    resizeSpacer();
    scrollTo(element);
    clearTimeout(highlightTimer);
    highlighted?.classList.remove("search-highlight");
    highlighted = element;
    element.classList.add("search-highlight");
    highlightTimer = setTimeout(() => element.classList.remove("search-highlight"), 2000);
  }
  controller.showMessage = showMessage;
  signal.addEventListener("abort", () => clearTimeout(highlightTimer), {once: true});

  function updateJump() {
    const count = [...openGates.values()].filter(item => !visibleGates.has(item.root)).length;
    down.hidden = empty() || (!count && scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 80);
    down.classList.toggle("gate-jump", Boolean(count));
    down.replaceChildren(count ? `確認待ち ${count} 件` : icon("down", 18));
    down.setAttribute("aria-label", count ? `確認待ち ${count} 件` : "一番下へ");
  }

  function goToGate(runId) {
    const item = [...openGates.values()].find(item => item.run === runId);
    if (!item) return;
    scrollTo(item.root, true);
    item.root.focus({preventScroll: true});
    item.root.animate(reduced.matches ? [] : [{outline: "2px solid var(--accent-bright)"}, {outline: "2px solid transparent"}], 600);
  }

  function manageStreams() {
    const cards = [...runs.values()];
    const front = cards.filter(card => visibleRuns.has(card.root) && !terminal(card.root.dataset.state))
      .sort((a, b) => a.root.getBoundingClientRect().top - b.root.getBoundingClientRect().top).slice(0, 2);
    for (const card of cards) if (!front.includes(card)) { card.setStreaming(false); card.visible(false); }
    for (const card of front) { card.setStreaming(true); card.visible(true); }
  }

  function drawTimeline() {
    const ordered = [...entries.values(), ...records.values()].sort((a, b) => a.at - b.at);
    let position = timeline.firstChild;
    for (const item of ordered) {
      if (item.root === position) position = position.nextSibling;
      else timeline.insertBefore(item.root, position);
    }
    drawWelcome();
    resizeSpacer();
  }

  function userBubble(text, references = []) {
    const chips = references.map(ref => {
      const action = ref.type === "artifact" ? () => openPanel("artifact", ref.id)
        : ref.type === "run" ? () => routeTo("runs", ref.id) : null;
      const label = el("span", {}, ref.label ?? (ref.type === "tool" ? `@${ref.id}` : ref.id));
      const chip = action ? button([icon(refIcon(ref), 16), label], action, {class: "tool-tag"})
        : el("span", {class: "tool-tag"}, icon(refIcon(ref), 16), label);
      if (!ref.label && ref.type !== "tool") {
        const key = `${ref.type}:${ref.id}`;
        const path = {artifact: "artifacts", run: "runs", workflow: "workflows"}[ref.type];
        if (!labels.has(key)) labels.set(key, api(`/api/${path}/${encodeURIComponent(ref.id)}`, {signal})
          .then(data => ref.type === "artifact" ? `${data.label} v${data.version}` : data.title)
          .catch(() => null));
        labels.get(key).then(name => {
          if (name) label.textContent = name;
          else { chip.title = "見つかりません"; chip.setAttribute("aria-disabled", "true"); }
        });
      }
      return chip;
    });
    return el("article", {class: "message user-message"}, el("div", {class: "user-bubble"},
      chips.length ? el("div", {class: "actions"}, chips) : null, text ? el("p", {}, text) : null),
    el("div", {class: "message-actions actions"}, text ? copyButton(text, "発言をコピー") : null,
      text ? iconButton("bolt", "ワークフローで使う", () => { input.value = text; insertMention(); }) : null));
  }

  function setGateCards(run, watch, title) {
    const current = new Set();
    for (const name of run.node_order) {
      if (!approvalState(run.nodes[name].state)) continue;
      const key = `${run.id}:${name}`;
      current.add(key);
      if (openGates.has(key)) continue;
      const node = gate(run, name, {signal, update: watch.refresh, openPanel, title});
      openGates.set(key, {run: run.id, root: node});
      gateTail.append(node);
      observer.observe(node);
    }
    for (const [key, item] of openGates) {
      if (item.run !== run.id || current.has(key)) continue;
      observer.unobserve(item.root);
      visibleGates.delete(item.root);
      item.root.remove();
      openGates.delete(key);
    }
    for (const row of run.approvals) {
      const key = `${run.id}:${row.node_id}:${row.ts}`;
      if (!records.has(key)) records.set(key, {at: row.ts, root: decisionRecord(row)});
    }
    if (current.size && !waitClosed.has(run.id)) {
      waitClosed.add(run.id);
      refreshWaiting().catch(report);
    }
    if (!current.size && waitClosed.delete(run.id)) refreshWaiting().catch(report);
    manageStreams();
    drawTimeline();
    updateJump();
  }

  function mountProgress(item, region) {
    const card = progressCard(item, {signal, openPanel, report, ask, goToGate,
      rerun: async next => { await snapshot(); if (!runs.has(next.run_id)) mountProgress(next, region); },
      updated: run => setGateCards(run, card, item.title)});
    runs.set(item.run_id, card);
    region.append(card.element);
    observer.observe(card.root);
  }

  function launchEntry(key, text, references, at) {
    if (entries.has(key)) return entries.get(key);
    const user = userBubble(text, references);
    const region = el("div", {class: "stack"});
    const entry = {at, user, region, root: el("section", {class: "timeline-entry stack"}, user, region)};
    entries.set(key, entry);
    return entry;
  }

  function linkEntry(item) {
    if (runs.has(item.run_id)) return;
    const anchor = entries.get(item.anchor_message_id);
    const entry = anchor ?? launchEntry(`run:${item.run_id}`, item.text,
      [{type: "workflow", id: item.workflow_id ?? item.template, label: item.title}], item.created_at);
    mountProgress(item, entry.region);
  }

  function addTurn(turn, content, at, references) {
    if (entries.has(turn)) return entries.get(turn);
    const user = content == null ? null : userBubble(content, references);
    const reply = el("article", {class: "message assistant-message stack", hidden: true});
    const entry = {at, root: el("section", {class: "timeline-entry stack"}, user, reply), user, reply};
    entries.set(turn, entry);
    return entry;
  }

  function drawReply(turn, live) {
    const entry = entries.get(turn);
    if (!entry) return;
    const record = chat.turns.find(item => item.id === turn);
    const {userMessage: user, answer: response, source = turn} = entry;
    const result = chat.delegations?.find(item => item.turn_id === turn);
    const delegation = result ?? live?.delegation;
    const approval = record?.approval ?? live?.approval;
    const retry = () => {
      if (!user) return;
      input.value = user.content;
      refs = user.refs.map(ref => ({...ref, label: ref.label ?? toolsById.get(ref.id)?.label ?? ref.id}));
      changed();
      input.focus();
    };
    const calls = new Map(chat.tool_calls.filter(call => call.turn_id === source).map(call => [call.id, call]));
    if (live) for (const [key, call] of live.calls) calls.set(key, {...calls.get(key), ...call});
    const sources = result?.tool === "search" ? (result.sources ?? [])
      : [...calls.values()].flatMap(call => call.sources ?? []);
    const known = new Map(sources.flatMap(source => {
      const href = externalURL(source.url);
      return href ? [[source.id, {...source, href}]] : [];
    }));
    const text = response?.content ?? live?.text ?? "";
    const running = active?.id === turn && !live?.finished && !response;
    const error = live?.error ?? record?.error?.class ?? (["cancelled", "failed"].includes(record?.state) ? record.state : null);
    const refused = live?.rule ?? record?.rules?.join("、");
    const revealed = new Set([...entry.reply.querySelectorAll("details[open]")].map(node => node.dataset.call));
    const showSources = el("details", {"data-call": "sources", open: revealed.has("sources")},
      el("summary", {}, `出典 ${sources.length}`), sourceList(sources, turn));
    const cards = source === turn ? [...calls.values()].map(call => searchCard({...call, model_label: toolsById.get("search")?.model_label}, {
      makeDecision, turn, active: running, stop: cancelTurn,
      retry: user && mode === "normal" ? () => { input.value = user.content; searching = true; changed(); input.focus(); } : null,
    })) : [];
    if (delegation && !record?.regenerates && !calls.has(delegation.run_id)) {
      const config = toolsById.get(delegation.tool);
      cards.push(...delegationCards(delegation, config, {turn, running,
        open: artifact => openPanel("artifact", artifact), stop: cancelTurn,
        use: primary => {
          if (refs.some(ref => ref.id === primary.artifact_id)) return;
          if (refs.filter(ref => ref.type !== "tool").length >= 5) { toast("ランと成果物の参照は 5 件までです。"); return; }
          refs = [...refs, {type: "artifact", id: primary.artifact_id, label: primary.type}];
          updateComposer();
          input.focus();
        },
        trace: async run => traceSections(await api(`/api/runs/${run}/trace?include=egress`, {signal})),
      }));
    }
    if (approval) cards.push(approvalCard(approval, toolsById.get(approval.tool), async decision => {
      try {
        await api(approval.decide_via, {body: {decision, target_hash: approval.target_hash}, signal});
        if (decision === "edit") retry();
        await snapshot();
        refreshWaiting().catch(report);
      } catch (error) { if (!signal.aborted) { report(error); await snapshot().catch(report); } }
    }));
    const citation = value => {
      const source = known.get(value.slice(1, -1));
      return source ? el("sup", {}, el("a", {class: "citation", href: source.href, target: "_blank",
        rel: "noopener noreferrer", title: [source.title, source.retrieved_at, source.confidence].filter(Boolean).join(" · "),
        "aria-label": `出典 ${source.id.slice(1)}`}, source.site || source.id)) : value;
    };
    let status = null;
    if (running && !approval && live?.phase === "query_gen") {
      status = el("small", {class: "shimmer"}, "検索語を考えています");
    } else if (running && !approval && captureReasoning && live?.reasoningChars && !text) {
      status = el("small", {class: "shimmer"}, `考えています · ${live.reasoningChars.toLocaleString("ja-JP")} 字`);
    } else if (running && !approval && !cards.some(card => card.textContent.includes("検索中"))) {
      status = dot();
    }
    const operations = !running && (text || error) ? el("div", {class: "message-actions actions"},
      text ? copyButton(text, "回答をコピー") : null,
      response && record?.state === "succeeded" && chat.turns.at(-1)?.id === turn &&
        (!record.delegation_tool || result?.state === "succeeded" && result.present?.followup !== "none") ?
        iconButton("refresh", "再生成", () => regenerate(turn)) : null,
      error && user && active?.id !== turn ? button("再送信", record?.delegation_tool ? retry : () => sendTurn(user.content, record?.search ?? live?.search ?? "off", false, user.refs),
        {class: "text-button"}) : null) : null;
    const thought = !running && record?.finished_at != null &&
      (record.search !== "off" || user?.refs?.length || record.tool_interceptions || captureReasoning && record.has_reasoning)
      ? thinking(turn, record, live, revealed) : null;
    const stats = answerStats(response?.stats ?? live?.stats,
      {streaming: running && Boolean(text), rate: live?.rate, rateEstimate: live?.rateEstimate});
    entry.reply.hidden = !(cards.length || thought || text || stats || error || status);
    if (response) entry.reply.dataset.messageId = response.id;
    const contents = [
      ...cards, thought, text ? markdown(text, {links: false, citation, streaming: running}) : null,
      stats, status, error ? notice(refused ? `送信前の検査で止めました（${refused}）` : errors[error] ?? (error === "failed" ? "回答に失敗しました。" : error), true) : null,
      operations, !running && sources.length ? showSources : null,
    ].filter(Boolean);
    entry.reply.replaceChildren(...(response?.superseded_by ? [
      el("details", {"data-call": "previous", open: revealed.has("previous")},
        el("summary", {}, "前の回答（再生成済み）· 表示"), el("div", {class: "stack"}, contents)),
    ] : contents));
    for (const item of entry.reply.querySelectorAll("details[data-call]")) {
      if (item.dataset.call !== "trace") item.open = revealed.has(item.dataset.call);
    }
    resizeSpacer();
    updateJump();
  }

  function thinking(turn, record, live, revealed) {
    const elapsed = Math.max(0, Math.floor((live?.firstDelta ?? record.first_delta_at ?? record.finished_at) - record.started_at));
    const details = el("details", {class: "thinking-trace", "data-call": "trace",
      open: revealed.has("trace") || stored("orch.thinking.open") === "true"},
    el("summary", {}, `思考の過程 · ${duration(elapsed)}`));
    const body = el("div", {class: "trace-body stack"});
    details.append(body);
    const load = async () => {
      if (!details.open || body.hasChildNodes()) return;
      body.append(notice("読み込んでいます…"));
      const include = captureReasoning ? "&include=reasoning" : "";
      if (!traces.has(turn)) traces.set(turn, api(`${turnPath(turn)}/trace?include=egress${include}`, {signal}));
      const pending = traces.get(turn);
      try {
        const trace = await pending;
        if (signal.aborted || !details.isConnected || traces.get(turn) !== pending) return;
        const sections = traceSections(trace);
        if (captureReasoning && trace.reasoning?.length) sections.append(reasoningSection(trace.reasoning, signal));
        body.replaceChildren(sections);
      }
      catch (error) {
        if (traces.get(turn) === pending) traces.delete(turn);
        if (!signal.aborted) body.replaceChildren(notice(error.message, true));
      }
    };
    details.addEventListener("toggle", load);
    load();
    return details;
  }

  async function snapshot() {
    if (!id) return;
    const result = await api(`/api/chats/${id}`, {signal});
    if (signal.aborted) return;
    chat = result;
    chatMode = chat.effective_chat_mode ?? (chat.mode === "secret" ? "secret" : "manual");
    mode = chatMode === "secret" ? "secret" : "normal";
    hydrated = true;
    setChatMode(chatMode, chat);
    setChatTitle(chat.title);
    const users = new Map();
    const answers = new Map();
    for (const message of chat.messages) {
      if (message.role === "user" && !message.launch) {
        users.set(message.turn_id, message);
        answers.delete(message.turn_id);
      }
      if (message.role === "assistant") answers.set(message.turn_id, message);
    }
    for (const message of chat.messages) {
      if (message.launch) {
        launchEntry(message.id, message.content, message.refs, message.created_at).user.dataset.messageId = message.id;
      } else if (users.get(message.turn_id) === message) {
        const entry = addTurn(message.turn_id, message.content, message.created_at, message.refs);
        entry.user.dataset.messageId = message.id;
        entry.userMessage = message;
      } else if ((message.role === "user" || message.role === "assistant") &&
                 answers.get(message.turn_id) !== message && !entries.has(message.id)) {
        // The legacy messages-list API can save imported history within the first turn.
        const root = message.role === "user" ? userBubble(message.content, message.refs)
          : el("article", {class: "message assistant-message"}, markdown(message.content, {links: false}));
        root.dataset.messageId = message.id;
        entries.set(message.id, {at: message.created_at, root});
      }
    }
    for (const turn of chat.turns) {
      const entry = turn.regenerates ? addTurn(turn.id, null, turn.started_at) : entries.get(turn.id);
      if (!entry) continue;
      entry.source = entries.get(turn.regenerates)?.source ?? turn.id;
      entry.answer = answers.get(turn.id);
      drawReply(turn.id, active?.id === turn.id ? active : null);
    }
    for (const item of chat.runs.filter(item => item.origin_kind !== "delegation")) linkEntry(item);
    for (const item of chatRuns(id)) linkEntry(item);
    drawTimeline();
    updateComposer();
    if (matchedMessage) showMessage(matchedMessage);
  }

  async function ensureChat(title) {
    if (id) return id;
    if (!creating) creating = api("/api/chats", {body: {chat_mode: chatMode, ...(chat.provider_id ? {provider_id: chat.provider_id} : {}),
      ...(title ? {title: [...title].slice(0, 72).join("")} : {})}, signal})
      .then(({chat_id}) => {
        if (signal.aborted) return;
        setSession(draftKey(), "");
        id = chat_id;
        ensureRoute(id);
        saveDraft();
        refreshChats().catch(report);
        return id;
      }).finally(() => { creating = undefined; });
    return creating;
  }

  function clearComposer(content) {
    if (input.value.trim() === content) input.value = "";
    searching = false;
    workflow = undefined;
    refs = [];
    saveDraft();
    updateComposer();
  }

  const turnPath = turn => `/api/chats/${id}/turns/${turn}`;

  async function cancelTurn() {
    if (!active) return;
    try { await api(`${turnPath(active.id)}/cancel`, {body: {}, signal}); }
    catch (error) { if (!signal.aborted) report(error); }
  }

  async function makeDecision(turn, call, decision) {
    try {
      await api(`${turnPath(turn)}/calls/${call}/decision`, {body: {decision}, signal});
      const tool = active?.calls.get(call);
      if (tool) tool.state = decision === "skip" ? "skipped" : "running";
      if (!signal.aborted) drawReply(turn, active);
    } catch (error) { if (!signal.aborted) report(error); }
  }

  async function regenerate(turn) {
    if (posting || active) return;
    posting = true;
    updateComposer();
    const key = lastRegeneration?.turn === turn ? lastRegeneration.key : newKey();
    lastRegeneration = {turn, key};
    try {
      const {turn_id: next} = await api(`${turnPath(turn)}/regenerate`, {body: {}, signal,
        headers: {"Idempotency-Key": key}});
      await snapshot();
      if (signal.aborted) return;
      lastRegeneration = undefined;
      const entry = entries.get(turn);
      if (entry) anchorTo(entry.reply);
      watch(next, null, chat.turns.find(item => item.id === next)?.search);
    } catch (error) { if (!signal.aborted) report(error); }
    finally {
      posting = false;
      if (!signal.aborted) updateComposer();
    }
  }

  async function watch(turn, response, search) {
    const provider = chat.turns.find(item => item.id === turn)?.provider_id;
    const live = {id: turn, text: "", calls: new Map(), cursor: "", finished: false, search,
      providerId: provider === "local" ? undefined : provider};
    active = live;
    srStatus.textContent = "回答を作成中";
    const receive = (type, data, seq) => {
      const sequence = eventSequence(data, seq);
      if (type === "reset") {
        live.text = "";
        live.rate = undefined;
        live.rateEstimate = undefined;
        live.streamedBytes = 0;
        live.firstDelta = undefined;
        live.reasoningChars = undefined;
        live.calls.clear();
        live.cursor = sequence;
        snapshot().then(() => {
          const record = chat.turns.find(item => item.id === turn);
          if (record?.finished_at != null) live.finished = true;
        }).catch(report);
        return;
      }
      if (sequence && BigInt(sequence) <= BigInt(live.cursor || "0")) return;
      applyEvent(live, type, data);
      if (type === "delegation_state") {
        live.delegation = data;
        if (terminal(data.state)) snapshot().catch(report);
      }
      if (type === "egress_approval") {
        live.approval = undefined;
        snapshot().catch(report);
      }
      if (type === "tool_error" && data.rule) live.rule = data.rule;
      if (sequence) live.cursor = sequence;
      if (type === "tool_call_started") srStatus.textContent = "検索中";
      if (type === "turn_done") srStatus.textContent = "回答が完了しました";
      if (!watchFrame && !signal.aborted) watchFrame = requestAnimationFrame(() => {
        watchFrame = undefined;
        if (!signal.aborted) drawReply(turn, live);
      });
    };
    const retry = () => { srStatus.textContent = "回答に再接続しています…"; };
    const ticker = setInterval(() => {
      if (!signal.aborted && [...live.calls.values()].some(call => call.state === "running")) drawReply(turn, live);
    }, 5000);
    updateComposer();
    drawReply(turn, live);
    try {
      if (response) {
        try { await readEvents(response, receive); }
        catch { if (!signal.aborted) retry(); }
      }
      if (!signal.aborted && !live.finished) await follow(`${turnPath(turn)}/events`, {
        signal, cursor: live.cursor, receive, finished: () => live.finished, onRetry: retry,
      });
      if (!signal.aborted) {
        await snapshot();
        refreshChats().catch(report);
        refreshQuota().catch(() => {});
      }
    } catch (error) { if (!signal.aborted) report(error); }
    finally {
      clearInterval(ticker);
      if (active === live) active = undefined;
      if (!signal.aborted) { updateComposer(); drawReply(turn, live); }
    }
  }

  async function sendTurn(content, search, clear = true, references = refs) {
    if (posting || active || (!content && !references.some(ref => ref.type === "tool" && ["review", "search"].includes(ref.id)))) return;
    posting = true;
    updateComposer();
    const fingerprint = JSON.stringify([content, search, outgoing(references)]);
    const key = lastTurn?.fingerprint === fingerprint ? lastTurn.key : newKey();
    lastTurn = {fingerprint, key};
    try {
      await ensureChat();
      if (signal.aborted) return;
      const response = await request("/api/chat", {body: {chat_id: id, content, search, refs: outgoing(references)}, signal,
        headers: {"Idempotency-Key": key, Accept: "text/event-stream"}});
      const turn = response.headers.get("X-Turn-ID");
      if (!turn) throw new Error("回答の識別子を取得できませんでした。");
      lastTurn = undefined;
      if (clear) clearComposer(content);
      const entry = addTurn(turn, content, Date.now() / 1000, references);
      drawTimeline();
      posting = false;
      anchorTo(entry.user);
      watch(turn, response, search);
    } catch (error) {
      if (!signal.aborted) {
        report(error);
        if (error.details?.error === "turn_in_progress") {
          await snapshot().catch(report);
          const turn = chat.turns.find(turn => turn.finished_at == null);
          if (turn && !signal.aborted) { posting = false; watch(turn.id, null, turn.search); }
        }
      }
    } finally {
      posting = false;
      if (!signal.aborted) updateComposer();
    }
  }

  async function launchWorkflow(template, text) {
    const timestamp = Date.now() / 1000;
    const references = [{type: "workflow", id: template.id, label: template.title}, ...refs];
    const length = lengthRequest(template, text);
    let values;
    const base = workflowPayload(template, mode, {});
    const fingerprint = JSON.stringify([base, text, outgoing(references)]);
    const pending = queuedInput?.fingerprint === fingerprint ? queuedInput
      : {fingerprint, messageKey: newKey()};
    const tempId = pending.messageKey;
    const entry = launchEntry(tempId, text, references, timestamp);
    const {user, region} = entry;

    async function submit(inputs) {
      const body = workflowPayload(template, mode, inputs);
      const signature = JSON.stringify(body);
      if (pending.last?.signature !== signature) pending.last = {signature, key: newKey()};
      queuedInput = pending;
      const result = await validateWorkflow(body, signal, id);
      if (!result.ok) return result;
      if (!pending.messageId) {
        const message = await api(`/api/chats/${id}/messages`, {
          body: {content: text || template.title, launch: true, refs: outgoing(references)},
          signal, headers: {"Idempotency-Key": pending.messageKey},
        });
        pending.messageId = message.message_id;
      }
      body.origin = {chat_id: id, after_message_id: pending.messageId};
      const {run_id} = await api("/api/runs", {body, signal, headers: {"Idempotency-Key": pending.last.key}});
      if (signal.aborted) return;
      if (queuedInput === pending) queuedInput = undefined;
      entries.delete(tempId);
      entries.set(pending.messageId, entry);
      region.replaceChildren();
      if (!runs.has(run_id)) mountProgress({run_id, title: template.title}, region);
      refreshChats().catch(report);
      return null;
    }
    function showForm(validation) {
      region.replaceChildren(parameterForm({template, mode, values, lengthNote: length.note, validation, signal, chatId: id,
        defaultsChanged: context.refreshTemplates, report: error => toast(`既定値を保存できませんでした · ${error.message}`),
        async start(inputs) {
          const result = await submit(inputs);
          if (result && !signal.aborted) throw Object.assign(new Error("入力を確認してください。"), {details: result});
        }, cancel() {
          if (queuedInput === pending) queuedInput = undefined;
          region.replaceChildren(el("small", {}, "キャンセルしました"));
        }}));
    }

    posting = true;
    updateComposer();
    try {
      if (askInputs(template).length) {
        const rows = await api("/api/templates", {signal});
        template = rows.find(row => row.id === template.id && row.version === template.version) ?? template;
      }
      values = draftInputs(template, text, mode === "secret", refs);
      if (length.value !== undefined) values.length_chars = length.value;
      await ensureChat(`${template.title}${text ? ` · ${text}` : ""}`);
      if (signal.aborted) return;
      entries.set(tempId, entry);
      if (text && !primaryInput(template)) region.append(el("small", {}, "このワークフローは本文を使いません"));
      drawTimeline();
      anchorTo(user);
      if (missingInputs(template, values).length || askInputs(template).length) showForm();
      else {
        region.append(notice("起動中…"));
        const result = await submit(values);
        if (result && !signal.aborted) showForm(result);
      }
      if (!signal.aborted) clearComposer(text);
    } catch (error) {
      if (!signal.aborted) {
        report(error);
        if (error.details?.blocking && id) { showForm(error.details); clearComposer(text); }
        else {
          entries.delete(tempId);
          entry.root.remove();
          drawTimeline();
        }
      }
    } finally {
      posting = false;
      if (!signal.aborted) updateComposer();
    }
  }

  input.addEventListener("input", changed);
  input.addEventListener("click", drawPicker);
  input.addEventListener("compositionstart", () => { composing = true; closePicker(); });
  input.addEventListener("compositionend", () => { composing = false; suppressed = undefined; changed(); });
  input.addEventListener("keydown", event => {
    if (event.isComposing || event.keyCode === 229 || composing) return;
    const sendShortcut = event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.shiftKey && !event.altKey;
    if (!sendShortcut && !picker.hidden && ["ArrowDown", "ArrowUp", "Enter", "Tab", "Escape"].includes(event.key)) {
      event.preventDefault();
      if (event.key === "Escape") closePicker();
      else if (event.key === "Enter" || event.key === "Tab") {
        if (selected >= 0) selectMention(names[selected], matchMention());
      } else {
        const indices = names.flatMap((item, index) => !item.disabled_reason ? [index] : []);
        if (indices.length) {
          const next = indices.indexOf(selected) + (event.key === "ArrowDown" ? 1 : -1);
          highlight(indices[(next + indices.length) % indices.length], true);
        }
      }
      return;
    }
    if (event.key === "Backspace" && !input.value) {
      if (workflow) selectWorkflow(undefined);
      else if (refs.length) { refs = refs.slice(0, -1); updateComposer(); }
      else if (searching) { searching = false; updateComposer(); }
    }
    if (event.key === "Enter" && (sendShortcut || (!event.shiftKey && !touch.matches && !narrow.matches))) {
      event.preventDefault();
      if (active && !workflow) toast("回答の完了を待つか、停止してください。");
      else form.requestSubmit();
    }
    if (event.key === "Escape" && !tools.hidden) { event.preventDefault(); toggleTools(false); }
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (!hydrated || posting) return;
    toggleTools(false);
    closePicker();
    const text = input.value.trim();
    if (workflow) launchWorkflow(workflow, text);
    else if (active) cancelTurn();
    else sendTurn(text, searching && mode === "normal" ? "once" : "off");
  });
  toolBackdrop.addEventListener("click", () => { toggleTools(false); plus.focus(); });
  document.addEventListener("pointerdown", event => {
    if (!form.contains(event.target)) {
      closePicker();
      toggleTools(false);
      if (toolOptions) { toolOptions = undefined; updateComposer(); }
    }
  }, {signal});
  tools.addEventListener("keydown", event => {
    if (event.key === "Escape") { event.preventDefault(); toggleTools(false); plus.focus(); }
  });
  narrow.addEventListener("change", resized, {signal});
  scroller.addEventListener("scroll", updateJump, {passive: true, signal});
  addEventListener("pagehide", saveDraft, {signal});
  addEventListener("orch-reasoning-settings", ({detail}) => {
    captureReasoning = detail.enabled;
    traces.clear();
    if (detail.purged) {
      for (const turn of chat.turns) turn.has_reasoning = false;
    }
    updateComposer();
    for (const turn of chat.turns) drawReply(turn.id, active?.id === turn.id ? active : null);
  }, {signal});
  signal.addEventListener("abort", () => {
    saveDraft();
    observer.disconnect();
    layout.disconnect();
    cancelAnimationFrame(watchFrame);
  }, {once: true});
  controller.refresh = () => Promise.all([...runs.values()].map(card => card.refresh()));

  setChatMode(chatMode, chat);
  drawWelcome();
  updateComposer();
  refreshQuota().catch(() => {});
  if (!id) {
    if (mode === "secret" && workflow?.secret === "infeasible") workflow = undefined;
    if (seed?.focus) input.focus();
    return;
  }
  const shimmer = setTimeout(() => { loading.hidden = false; }, 300);
  try {
    await snapshot();
    if (!signal.aborted) {
      if (!highlighted) scroller.scrollTop = scroller.scrollHeight;
      const turn = chat.turns.find(turn => turn.finished_at == null);
      if (turn) watch(turn.id, null, turn.search);
    }
  } finally {
    clearTimeout(shimmer);
    loading.hidden = true;
  }
}
