/* SPDX-License-Identifier: Apache-2.0 */
import {api, follow, newKey} from "./api.js";
import {approvalState, cloud, terminal} from "./config.js";
import {badge, button, duration, el, linkTo, notice} from "./dom.js";
import {copyButton, icon} from "./icons.js";
import {save, stored} from "./links.js";
import {artifacts, mainArtifact} from "../pages/artifacts.js";
import {eventSequence, runTrace} from "./trace.js";
import {qaBadge} from "../renderers/registry.js";

export function observeRun(id, {signal, draw, report}) {
  const endpoint = `/api/runs/${id}`;
  const cursorKey = `orch.run-cursor.${id}`;
  let run;
  let timer;
  let inFlight;
  let needsRefresh = false;
  let redraw = false;
  let stream;
  let wantStream = false;

  async function subscribe() {
    if (signal.aborted || stream || !wantStream || !run || terminal(run.state)) return;
    stream = new AbortController();
    const current = stream;
    const streamSignal = AbortSignal.any([signal, current.signal]);
    const cursor = stored(cursorKey, "");
    try {
      await follow(`${endpoint}/events`, {
        signal: streamSignal, cursor: /^\d+$/.test(cursor) ? cursor : "",
        finished: () => terminal(run?.state),
        receive(type, payload, seq) {
          const sequence = eventSequence(payload, seq);
          if (sequence) save(cursorKey, sequence);
          if (type === "reset") { refresh(true).catch(reportActive); return; }
          if (!timer) timer = setTimeout(() => {
            timer = undefined;
            refresh().catch(reportActive);
          }, 250);
        },
        onRetry() { refresh().catch(reportActive); },
      });
    } catch (error) {
      if (!streamSignal.aborted) reportActive(error);
    } finally {
      if (stream === current) stream = undefined;
    }
  }

  function reportActive(error) {
    if (!signal.aborted) report(error);
  }

  function refresh(force = false) {
    needsRefresh = true;
    redraw ||= force;
    if (inFlight) return inFlight;
    inFlight = (async () => {
      do {
        needsRefresh = false;
        const data = await api(endpoint, {signal});
        if (signal.aborted) return;
        const last = run;
        run = data;
        if (terminal(run.state)) {
          save(cursorKey, null);
          stream?.abort();
        }
        if (redraw || !last || last.last_seq !== run.last_seq || run.state !== last.state) draw(run);
        redraw = false;
        subscribe();
      } while (needsRefresh);
    })().finally(() => { inFlight = null; });
    return inFlight;
  }

  function setStreaming(value) {
    wantStream = value;
    if (!value) stream?.abort();
    else subscribe();
  }

  const polling = setInterval(() => {
    if (!terminal(run?.state) && (!wantStream || !stream)) refresh().catch(reportActive);
  }, 5000);
  signal.addEventListener("abort", () => {
    stream?.abort();
    clearTimeout(timer);
    clearInterval(polling);
  }, {once: true});
  return {refresh, setStreaming};
}

export function reworkCard(run, {signal, launched, initialNode}) {
  if (!run.rework) return null;
  const {choices, default_node} = run.rework;
  const restart = el("select", {},
    choices.map(choice => el("option", {value: choice.node_id}, choice.label)));
  restart.value = choices.some(choice => choice.node_id === initialNode) ? initialNode : default_node;
  const feedback = el("textarea", {required: true, rows: 3});
  const reused = el("div", {class: "stack", "aria-live": "polite"});
  const status = el("div");
  const submit = el("button", {type: "submit", class: "primary", disabled: true}, "再実行する");
  const form = el("form", {class: "stack"},
    el("label", {}, "フィードバック", feedback),
    el("label", {}, "再開するステップ", restart),
    reused, status, el("div", {class: "actions"}, submit));
  const card = el("details", {class: "workflow-card rework-card"},
    el("summary", {}, "直して再実行"), form);
  let requestKey;
  let lastBody;

  function updateSubmit() {
    const choice = choices.find(choice => choice.node_id === restart.value);
    feedback.required = !choice.feedback_optional;
    submit.disabled = feedback.disabled || feedback.required && !feedback.value.trim();
  }

  function showUpstream() {
    const {upstream} = choices.find(choice => choice.node_id === restart.value);
    feedback.placeholder = restart.value === "tables" ? "残したい表・消したい表を書いてください" : "";
    updateSubmit();
    reused.replaceChildren(...(upstream.length ? [
      el("strong", {}, "再利用する成果物"),
      el("ul", {class: "list"}, upstream.map(item =>
        el("li", {}, `${item.node_label} · ${item.name}`))),
    ] : [el("small", {}, "再利用する上流の成果物はありません。")]));
  }

  restart.addEventListener("change", showUpstream);
  feedback.addEventListener("input", updateSubmit);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const body = {from_node: restart.value, feedback: feedback.value};
    const serialized = JSON.stringify(body);
    if (serialized !== lastBody) requestKey = newKey();
    lastBody = serialized;
    submit.disabled = feedback.disabled = restart.disabled = true;
    status.replaceChildren();
    try {
      const result = await api(`/api/runs/${run.id}/rework`, {
        body, signal, headers: {"Idempotency-Key": requestKey},
      });
      if (signal.aborted) return;
      await launched(result);
      feedback.value = "";
      requestKey = lastBody = undefined;
      card.open = false;
    } catch (error) {
      if (!signal.aborted) status.replaceChildren(notice(error.message, true));
    } finally {
      feedback.disabled = restart.disabled = false;
      updateSubmit();
    }
  });
  showUpstream();
  return card;
}

export function progressCard(item, ctx) {
  const {signal, openPanel, report, ask, goToGate} = ctx;
  const bar = el("div", {class: "progress-bar", role: "progressbar", "aria-label": "実行の進み具合"});
  const state = el("span");
  const info = el("small");
  const detail = el("details", {class: "progress-detail"}, el("summary", {}, "詳細"));
  const nodes = el("div", {class: "stack"});
  const result = el("section", {class: "workflow-card result-card", hidden: true});
  const failure = el("section", {class: "workflow-card run-error stack", hidden: true});
  const trace = runTrace(item.run_id, signal);
  const extra = el("div", {class: "actions"});
  const panelLink = linkTo("runs", item.run_id, "ランボードで開く →");
  const menu = el("details", {class: "run-menu"}, el("summary", {"aria-label": "ランの操作"}, icon("more", 18)));
  const stop = button("停止", () => act("cancel"), {class: "danger"});
  menu.append(el("div", {class: "stack popover"},
    linkTo("runs", item.run_id, "ランの詳細を開く"), copyButton(item.run_id, "ラン ID をコピー"), stop));
  detail.append(nodes, trace.details, panelLink);
  const mark = el("span", {class: "workflow-mark"}, icon("bolt", 18));
  const root = el("section", {class: "workflow-card progress-card stack", "data-run": item.run_id},
    el("header", {class: "card-header"}, mark, el("h3", {}, item.title), state, menu),
    info, bar, extra, detail);
  const element = el("div", {class: "stack"}, root, result, failure);
  info.textContent = "ランを読み込んでいます…";
  let run;
  let resultSequence;
  let visible = false;
  let busy = false;
  const detailKey = `orch.run-detail.${item.run_id}`;
  try { detail.open = sessionStorage.getItem(detailKey) === "open"; } catch {}
  detail.addEventListener("toggle", () => {
    try { sessionStorage.setItem(detailKey, detail.open ? "open" : "closed"); } catch {}
  });

  function currentStep() {
    const current = run.node_order.find(name => ["running", "waiting_approval", "waiting_for_human", "escalation_wait", "quota_wait"].includes(run.nodes[name].state));
    const counts = run.node_order.reduce((acc, name) => {
      const {state} = run.nodes[name];
      if (state !== "skipped") acc.total++;
      if (["succeeded", "running", "waiting_approval", "waiting_for_human", "escalation_wait", "quota_wait"].includes(state)) acc.started++;
      return acc;
    }, {total: 0, started: 0});
    return {current, ...counts};
  }

  function refreshInfo() {
    if (!run) return;
    const {current, started, total} = currentStep();
    const elapsed = duration((run.finished_at ?? Date.now() / 1000) - run.created_at);
    const failed = run.node_order.find(name => run.nodes[name].state === "failed");
    const usage = Object.entries(run.usage.reduce((counts, entry) => {
      if (entry.pool && entry.pool !== "local") counts[entry.pool] = (counts[entry.pool] ?? 0) + entry.calls;
      return counts;
    }, {})).map(([pool, calls]) => `${pool} ${calls} 回`);
    const texts = {
      succeeded: [`${total} ステップ`, elapsed, ...usage].join(" · "),
      cancelled: "停止しました",
      interrupted: "orchd の再起動で中断しました",
      failed: `${failed ?? "ラン"} で失敗しました（${run.nodes[failed]?.error_class ?? run.error_class ?? "failed"}）`,
    };
    const waiting = current && approvalState(run.nodes[current].state);
    const text = texts[run.state] ?? (waiting ? `${current} で確認を待っています`
      : run.nodes[current]?.state === "quota_wait" ? "利用枠の空きを待っています"
        : [`ステップ ${started}/${total}`, current && `${current} を実行中`, elapsed].filter(Boolean).join(" · "));
    if (info.textContent !== text) info.textContent = text;
  }

  function draw(data) {
    run = data;
    root.dataset.state = run.state;
    root.classList.toggle("secret-run", run.mode === "secret");
    mark.replaceChildren(icon(run.mode === "secret" ? "lock" : "bolt", 18));
    const {started, total, current} = currentStep();
    state.replaceChildren(badge(run.nodes[current]?.state ?? run.state));
    trace.update(run.last_seq);
    bar.hidden = terminal(run.state);
    info.hidden = terminal(run.state);
    stop.hidden = terminal(run.state);
    refreshInfo();
    bar.setAttribute("aria-valuenow", started);
    bar.setAttribute("aria-valuemax", Math.max(1, total));
    const phases = run.presentation?.phases ?? [];
    const grouped = new Set(phases.flatMap(phase => phase.nodes));
    const sections = [...phases, ...run.node_order.filter(name => !grouped.has(name))
      .map(name => ({label: name, nodes: [name]}))];
    bar.replaceChildren(...sections.map(({label, nodes: names}) => {
      const states = names.map(name => run.nodes[name].state);
      const status = states.find(state => ["running", "waiting_approval", "waiting_for_human", "escalation_wait", "quota_wait", "failed"].includes(state))
        ?? (states.every(state => state === "skipped") ? "skipped"
          : states.every(state => ["succeeded", "skipped"].includes(state)) ? "succeeded" : states[0]);
      return el("span", {"data-state": status, title: `${label} · ${status}`});
    }));
    nodes.replaceChildren(...run.node_order.map(name => {
      const node = run.nodes[name];
      return el("div", {class: "step-row"}, badge(node.state), el("strong", {}, run.presentation?.node_labels?.[name] ?? name),
        el("small", {}, [node.kind, node.model, node.reused_from && "再利用",
          run.mode !== "secret" && cloud(node.kind) && "↗ 外部",
          node.started_at && node.finished_at && duration(node.finished_at - node.started_at)].filter(Boolean).join(" · ")));
    }));
    extra.replaceChildren(...(approvalState(run.nodes[current]?.state)
      ? [button("確認する", () => goToGate(item.run_id), {class: "text-button"})] : []));
    result.hidden = run.state !== "succeeded";
    if (!result.hidden) drawResult(run);
    else { result.replaceChildren(); resultSequence = undefined; }
    failure.hidden = !["failed", "interrupted", "cancelled"].includes(run.state);
    if (!failure.hidden) {
      const failed = run.node_order.find(name => run.nodes[name].state === "failed");
      failure.replaceChildren(notice(info.textContent, run.state === "failed"),
        el("div", {class: "actions"},
          run.state === "interrupted" ? button("再開", () => act("resume")) : null,
          failed && run.rerun_available !== false ? button("失敗したステップから再実行", () => rerun(failed)) : null,
          linkTo("runs", item.run_id, "ランボードで確認")));
    }
    ctx.updated(run);
  }

  function drawResult(run) {
    if (resultSequence === run.last_seq) return;
    resultSequence = run.last_seq;
    result.replaceChildren();
    const artifact = mainArtifact(run);
    const thumbnailFailure = run.notes?.find(note => /^optional_failed:(?:character_ref|thumb_prompt|thumbnail|thumb_fit):/.test(note));
    const retryThumbnail = thumbnailFailure && run.rework?.choices?.some(choice => choice.node_id === "thumbnail")
      && run.nodes.character_ref?.state === "succeeded"
      && (!run.nodes.thumb_prompt || run.nodes.thumb_prompt.state === "succeeded");
    const rework = reworkCard(run, {signal, launched: ctx.rerun, initialNode: retryThumbnail ? "thumbnail" : undefined});
    if (!artifact) {
      result.append(notice("成果物はありません"));
      if (rework) result.append(rework);
      return;
    }
    const open = tab => openPanel("artifact", artifact.artifact_id ?? `${run.id}:${artifact.node}:${artifact.name}`, tab);
    const image = run.artifact_bases[artifact.type] === "png" && artifact.artifact_id
      ? el("img", {class: "artifact-image", src: `/api/artifacts/${artifact.artifact_id}/content`,
        alt: artifact.label ?? "ドット絵", decoding: "async"}) : null;
    result.classList.toggle("image-result", Boolean(image));
    if (image) result.append(image);
    result.append(button([
      el("span", {class: "file-mark"}, icon("file")),
      el("span", {class: "file-label"}, el("strong", {}, artifact.name),
        el("small", {}, artifact.label ?? run.artifact_bases[artifact.type])),
      icon("panel", 18),
    ], () => open(), {class: "artifact-tile", "data-artifact": `${artifact.node}/${artifact.name}`}));
    const items = artifacts(run);
    const thumb = run.outputs?.find(output => output.role === "thumbnail");
    const preview = thumb && items.find(item => `$${item.node}.${item.name}` === thumb.from);
    if (preview?.artifact_id) {
      const path = `/api/artifacts/${preview.artifact_id}/content`;
      result.append(el("figure", {class: "stack"},
        button(el("img", {class: "artifact-image", width: 320, src: path, alt: thumb.label, decoding: "async"}),
          () => openPanel("artifact", preview.artifact_id), {class: "text-button"}),
        el("figcaption", {}, el("a", {href: path, download: "blog-thumbnail.png"}, "サムネイルをダウンロード"))));
    } else if (thumbnailFailure) {
      result.append(el("small", {}, `サムネイル: 作れませんでした（${thumbnailFailure.split(":")[2]}）`));
      if (rework && retryThumbnail) {
        result.append(button("サムネイルだけ作り直す", () => {
          rework.open = true;
          rework.querySelector("textarea")?.focus();
        }));
      }
    }
    const badges = run.presentation?.result?.badges ?? [];
    const mappings = badges.length ? badges : items.filter(item => item.type === "qa_report").slice(-1)
      .map(item => ({from: `$${item.node}.${item.name}`}));
    for (const mapping of mappings) {
      const output = items.find(item => `$${item.node}.${item.name}` === mapping.from);
      if (!output) continue;
      const path = output.artifact_id ? `${output.artifact_id}/content` : output.sha256;
      const slot = el("span");
      result.append(slot);
      api(`/api/artifacts/${path}`, {signal}).then(data => {
        if (signal.aborted || !slot.isConnected) return;
        const pass = data[mapping.field];
        if (mapping.field && pass === undefined) return;
        if (mapping.kind === "ratio" && Number.isFinite(pass) && Number.isFinite(data[mapping.of])) {
          slot.append(el("span", {class: "badge"}, `${mapping.label} ${pass.toLocaleString("ja-JP")} / ${data[mapping.of].toLocaleString("ja-JP")} 字`));
          return;
        }
        if (mapping.kind === "count" && (Number.isFinite(pass) || Array.isArray(pass))) {
          const count = Array.isArray(pass) ? pass.length : pass;
          slot.append(el("span", {class: "badge"}, `${mapping.label} ${count.toLocaleString("ja-JP")}`));
          return;
        }
        const label = mapping.field && typeof pass === "boolean"
          ? el("span", {class: "badge", "data-state": pass ? "succeeded" : "failed"},
            pass ? mapping.true_label : [mapping.false_label,
              mapping.count_field && Array.isArray(data[mapping.count_field]) ? ` (${data[mapping.count_field].length})` : ""].join(""))
          : qaBadge(data);
        slot.append(button(label, () => open("qa"), {class: "text-button"}));
      }).catch(error => { if (!signal.aborted) report(error); });
    }
    if (rework) result.append(rework);
  }

  async function rerun(from_node) {
    if (busy) return;
    busy = true;
    try {
      if (!await ask(`${from_node} から再実行しますか？`, "上流の成果物は再利用されます。", "再実行")) return;
      const next = await api(`/api/runs/${item.run_id}/rerun`, {body: {from_node, overrides: {}}, signal});
      if (!signal.aborted) await ctx.rerun({...item, run_id: next.run_id});
    } catch (error) { if (!signal.aborted) report(error); }
    finally { busy = false; }
  }

  async function act(name) {
    if (busy || (name === "cancel" && !await ask("このランを停止しますか？", "実行中のステップは中断されます。", "停止"))) return;
    busy = true;
    try {
      await api(`/api/runs/${item.run_id}/${name}`, {body: {}, signal});
      await watch.refresh();
    } catch (error) { if (!signal.aborted) report(error); }
    finally { busy = false; }
  }
  const watch = observeRun(item.run_id, {signal, draw, report});
  watch.refresh().catch(error => {
    if (!signal.aborted) root.append(notice(error.message, true));
  });
  const interval = setInterval(() => { if (visible && !terminal(run?.state)) refreshInfo(); }, 1000);
  signal.addEventListener("abort", () => clearInterval(interval), {once: true});
  return {root, element, ...watch, visible(value) { visible = value; }};
}
