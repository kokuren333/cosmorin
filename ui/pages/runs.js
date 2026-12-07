/* SPDX-License-Identifier: Apache-2.0 */
import {api} from "../lib/api.js";
import {approvalState, terminal} from "../lib/config.js";
import {badge, button, duration, el, linkTo, notice, routeTo, stateName} from "../lib/dom.js";
import {chip} from "../lib/chips.js";
import {icon} from "../lib/icons.js";
import {chatRuns, linkedChat, removeRunLink} from "../lib/links.js";
import {observeRun, reworkCard} from "../lib/run-card.js";
import {runTrace} from "../lib/trace.js";
import {mainArtifact} from "./artifacts.js";

const filters = new Map([
  ["すべて", run => run.origin_kind !== "delegation"], ["委任", run => run.origin_kind === "delegation"], ["実行中", run => ["running", "queued"].includes(run.state)],
  ["確認待ち", run => approvalState(run.wait_reason)], ["完了", run => run.state === "succeeded"],
  ["失敗", run => run.state === "failed"],
]);

async function listView(root, {signal, report, chatFilter, chats, templates, newChat, quotaContent, quotaSummary}) {
  const results = el("div", {class: "stack"});
  const approvals = el("div", {class: "stack"});
  const quota = el("details", {class: "surface quota-summary"});
  const executors = el("details", {class: "surface", hidden: true});
  const tabs = el("div", {class: "actions run-filters"});
  const parent = chats().find(item => item.id === chatFilter);
  const restricted = chatFilter ? el("p", {class: "actions"}, `${parent?.title ?? "このチャット"} のラン`,
    linkTo("runs", null, "絞り込みを解除")) : null;
  const section = el("section", {class: "view-column column stack"}, el("h1", {}, "ラン"), quota, executors, approvals, restricted, tabs, results);
  root.replaceChildren(section);
  let filter = "すべて";
  let data = [];
  let loading = true;
  let titles = new Map();

  function draw() {
    if (loading) return;
    const list = data.filter(run => filter === "委任" ? filters.get(filter)(run)
      : run.origin_kind !== "delegation" && filters.get(filter)(run));
    results.replaceChildren(list.length ? el("ul", {class: "list run-list"}, ...list.map(run => {
      const status = run.wait_reason ?? run.state;
      const chat = run.chat_id ?? linkedChat(run.id)?.[0];
      const name = chats().find(entry => entry.id === chat)?.title;
      return el("li", {}, linkTo("runs", run.id, [
        el("div", {class: "run-list-title"},
          run.mode === "secret" ? icon("lock", 16) : null, el("strong", {}, run.title ?? titles.get(run.template_id) ?? run.template_id),
          badge(status)),
        el("small", {}, [new Date(run.created_at * 1000).toLocaleString("ja-JP"),
          duration((run.finished_at ?? Date.now() / 1000) - run.created_at),
          run.workflow_version && `v${run.workflow_version}`, run.wait_reason && stateName(run.wait_reason), name].filter(Boolean).join(" · ")),
      ], {"data-run": run.id}));
    })) : el("div", {class: "empty-state stack"}, chip("runs", 64),
      el("h2", {}, "ランはまだありません"),
      filter === "すべて" ? button("新しいチャット", () => newChat({focus: true}), {class: "primary"}) : null));
  }
  for (const name of filters.keys()) tabs.append(button(name, () => {
    filter = name;
    for (const item of tabs.children) item.setAttribute("aria-pressed", String(item.textContent === filter));
    draw();
  }, {"aria-pressed": String(name === filter)}));
  async function update() {
    try {
      const legacy = chatFilter ? new Set(chatRuns(chatFilter).map(item => item.run_id)) : new Set();
      const query = chatFilter && !legacy.size ? `&chat_id=${encodeURIComponent(chatFilter)}` : "";
      const [runs, quotaData, pending, nodes] = await Promise.all([
        api(`/api/runs?limit=200&origin_kind=all${query}`, {signal}), api("/api/quota", {signal}),
        chatFilter ? [] : api("/api/approvals?state=pending&limit=50", {signal}),
        chatFilter ? [] : api("/api/nodes", {signal}),
      ]);
      if (signal.aborted) return;
      data = chatFilter ? runs.filter(run => run.chat_id === chatFilter || !run.chat_id && legacy.has(run.id)) : runs;
      approvals.replaceChildren(...pending.filter(item => item.kind === "workflow_activation").map(item =>
        linkTo("workflows", item.workflow_id, `${item.title} の有効化を確認`, {class: "surface"})));
      executors.hidden = !nodes.length;
      executors.replaceChildren(el("summary", {}, "実行ノード"), el("ul", {class: "list"},
        ...nodes.map(node => el("li", {}, el("strong", {}, node.name),
          el("small", {}, [node.online ? "オンライン" : "オフライン", node.scope,
            `実行中 ${node.active_jobs} 件`, ...node.capabilities.map(name => node.unavailable_capabilities?.[name]
              ? `${name}（利用不可）` : name)].join(" · "))))));
      loading = false;
      quota.replaceChildren(el("summary", {}, quotaSummary(quotaData) || "利用枠"), quotaContent(quotaData));
      draw();
    } catch (error) { if (!signal.aborted) report(error); }
  }
  templates().then(items => { titles = new Map(items.map(item => [item.id, item.title])); draw(); }).catch(report);
  const timer = setInterval(update, 5000);
  signal.addEventListener("abort", () => clearInterval(timer), {once: true});
  await update();
}

export async function mount(root, context) {
  const {id, signal, setSecret, report, controller, openPanel, ask, templates, refreshWaiting} = context;
  if (!id) return listView(root, context);
  const endpoint = `/api/runs/${id}`;
  const overview = el("header", {class: "run-overview stack"});
  const trace = runTrace(id, signal);
  trace.details.classList.add("surface");
  const detail = el("section", {class: "view-column column stack"}, overview, trace.details);
  const loading = el("div", {class: "skeleton", hidden: true}, el("span"), el("span"), el("span"));
  root.replaceChildren(detail);
  detail.append(loading);
  const shimmer = setTimeout(() => { loading.hidden = false; }, 300);
  signal.addEventListener("abort", () => clearTimeout(shimmer), {once: true});
  let actionPending = false;
  let run;
  let title;
  let logNode;
  let gatesWereOpen = false;

  const manifest = await fetch("/panels/manifest.json", {signal}).then(response => response.json());
  const panels = await Promise.all(manifest.map(name => import(`../panels/${name}.js`)));
  if (signal.aborted) return;
  const regions = new Map(panels.map(panel => {
    const folded = ["log", "usage"].includes(panel.id);
    const region = el("section", {class: panel.id === "approval" ? "stack" : "surface stack", "data-panel": panel.id, hidden: true});
    if (folded) {
      const fold = el("details", {class: "surface", "data-panel-fold": panel.id},
        el("summary", {}, panel.id === "log" ? "ログ" : "使用量"), region);
      detail.append(fold);
      fold.addEventListener("toggle", () => { if (fold.open && run) renderPanel(panel, region); });
    } else detail.append(region);
    return [panel.id, region];
  }));

  function openArtifact(node, output) {
    openPanel("artifact", run.nodes[node]?.outputs[output]?.artifact_id ?? `${id}:${node}:${output}`);
  }

  function selectLog(name) {
    logNode = name;
    const panel = panels.find(panel => panel.id === "log");
    const region = regions.get("log");
    region.parentElement.open = true;
    renderPanel(panel, region);
    region.scrollIntoView({block: "nearest"});
  }

  function renderPanel(panel, region) {
    const ctx = {run, title, terminal: terminal(run.state), signal, logNode, selectLog,
      update: watch.refresh, rerun: from_node => action("rerun", {from_node, overrides: {}}),
      openPanel, openArtifact, openEditor: node => openPanel("edit", `${id}:${node}`)};
    region.hidden = !panel.match(ctx);
    if (region.hidden) {
      region.replaceChildren();
      delete region.dataset.signature;
    } else if (!region.parentElement.matches("details:not([open])")) panel.render(region, ctx);
  }

  function draw(data) {
    run = data;
    clearTimeout(shimmer);
    loading.remove();
    setSecret(run.mode === "secret");
    logNode ??= run.node_order[0];
    const order = run.node_order;
    const waiting = order.find(name => approvalState(run.nodes[name].state));
    const artifact = mainArtifact(run);
    const status = terminal(run.state);
    const parent = run.origin?.chat_id;
    trace.update(run.last_seq);
    overview.replaceChildren(...[el("h1", {}, run.title ?? title ?? run.template_id), el("div", {class: "actions"},
      badge(waiting ? run.nodes[waiting].state : run.state),
      run.mode === "secret" ? el("span", {class: "tool-tag"}, icon("lock", 16), "シークレット") : null,
      el("small", {}, `経過 ${duration((run.finished_at ?? Date.now() / 1000) - run.created_at)} · ${new Date(run.created_at * 1000).toLocaleString("ja-JP")}`)),
    el("div", {class: "actions"},
      parent ? linkTo("chat", parent, "← チャットに戻る") : null,
      run.workflow_version ? el("a", {href: `#/workflows/${run.workflow_id}/v/${run.workflow_version}`},
        `v${run.workflow_version}`) : el("small", {}, "台帳導入前のラン"),
      run.definition_sha ? el("small", {title: run.definition_sha}, `定義 ${run.definition_sha.slice(0, 12)}`) : null,
      artifact ? button("成果物を開く", () => openArtifact(artifact.node, artifact.name)) : null,
      run.state === "interrupted" ? button("再開", () => action("resume"), {class: "primary"}) : null,
      ["succeeded", "failed", "cancelled"].includes(run.state)
        ? button("ランを削除", () => action("delete"), {class: "danger text-button"}) : null,
      (!status || run.state === "interrupted") ? button("停止", () => action("cancel"), {class: "danger text-button"}) : null),
    run.snapshot ? el("details", {class: "surface"}, el("summary", {}, "実行開始時のスナップショット"),
      el("pre", {class: "workflow-source"}, JSON.stringify(run.snapshot, null, 2))) : null,
    run.rerun_from && typeof run.inputs?.feedback === "string" ?
      el("details", {class: "surface", "data-rework-feedback": true}, el("summary", {}, "フィードバック"),
        el("pre", {class: "workflow-source"}, run.inputs.feedback)) : null,
    reworkCard(run, {signal, launched: result => routeTo("runs", result.run_id)}),
    run.error_class ? notice(run.error_class, true) : null].filter(Boolean));
    for (const panel of panels) renderPanel(panel, regions.get(panel.id));
    if (Boolean(waiting) !== gatesWereOpen) {
      gatesWereOpen = Boolean(waiting);
      refreshWaiting().catch(report);
    }
  }

  async function action(name, body = {}) {
    if (actionPending) return;
    actionPending = true;
    try {
      if (name === "delete") {
        if (!await ask("このランを削除しますか？", "このランだけの成果物も削除し、共有中または親として参照されている成果物は残します。", "削除")) return;
        await api(endpoint, {method: "DELETE", signal});
        removeRunLink(id);
        if (!signal.aborted) routeTo("runs");
        return;
      }
      if (name === "cancel" && !await ask("このランを停止しますか？", "実行中のステップは中断されます。", "停止")) return;
      if (name === "rerun" && !await ask(`${body.from_node} から再実行しますか？`, "上流の成果物は再利用されます。", "再実行")) return;
      const result = await api(`${endpoint}/${name}`, {body, signal});
      if (signal.aborted) return;
      if (result?.run_id) routeTo("runs", result.run_id);
      else await watch.refresh();
    } catch (error) {
      if (!signal.aborted) report(error);
    } finally { actionPending = false; }
  }

  const watch = observeRun(id, {signal, draw, report});
  controller.refresh = watch.refresh;
  watch.setStreaming(true);
  await watch.refresh();
  templates().then(items => {
    if (signal.aborted || !run) return;
    title = items.find(item => item.id === run.template_id)?.title;
    if (title && !run.title) overview.querySelector("h1").textContent = title;
  }).catch(report);
}
