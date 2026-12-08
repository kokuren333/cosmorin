/* SPDX-License-Identifier: Apache-2.0 */
import {api} from "../lib/api.js";
import {button, el, linkTo, notice} from "../lib/dom.js";
import {chip} from "../lib/chips.js";
import {templateSummary} from "../lib/workflows.js";

const statuses = {feasible: "シークレット可", depends: "入力しだい", infeasible: "シークレット不可"};
const short = value => value?.slice(0, 12) ?? "不明";
const versionLink = (id, version, label) =>
  el("a", {href: `#/workflows/${id}/v/${version}`}, label);

async function showReadiness(target, signal) {
  try {
    const {configurations, selected} = await api("/api/workflows/research-article-ja/readiness", {signal});
    if (signal.aborted) return;
    const labels = {ok: "利用可", needs_setup: "準備が必要", unavailable_here: "この環境では利用不可"};
    const options = ["basic", "recommended", "advanced"].map(name => configurations[name]);
    target.replaceChildren(el("small", {}, `既定の選択 ${configurations[selected].label}`),
      el("ul", {class: "list"}, options.map(item => el("li", {},
        el("strong", {}, `${item.label} ${labels[item.state]}`),
        ...[...item.issues, ...item.inputs_needed].map(issue => el("div", {},
          el("small", {}, `${issue.message} ${issue.action}`), el("small", {}, ` ${issue.code}`)))))));
  } catch {
    if (!signal.aborted) target.replaceChildren(el("small", {}, "準備状況を確認できませんでした。"));
  }
}

export async function mount(root, context) {
  if (context.id) return details(root, context);
  const {signal, newChat, edition} = context;
  const load = archived => api(`/api/workflows?manage=1&archived=${Number(archived)}`, {signal});
  const section = el("section", {class: "column view-column stack"}, el("h1", {}, "ワークフロー"));
  const catalog = el("div", {class: "stack"});
  const manager = management(context, draw);
  section.append(manager.element, catalog);
  root.replaceChildren(section);

  async function draw() {
    const [installed, archived] = await Promise.all([load(false), load(true)]);
    if (signal.aborted) return;
    manager.draw([...installed, ...archived].filter(template => template.versions));
    const showArticleReadiness = edition === "public" && installed.some(
      template => !template.internal && template.id === "research-article-ja" && template.active_version);
    const readiness = showArticleReadiness
      ? el("div", {"aria-live": "polite"}, el("small", {}, "準備状況を確認しています…")) : null;
    const cards = installed.filter(template => !template.internal).map(template => el("div", {class: "stack"},
      template.active_version ? button([
        chip(Object.values(template.inputs).some(spec => spec.type === "worker") ? "worker" : "launch", 32),
        el("strong", {}, template.title), el("small", {}, template.description),
        el("small", {}, templateSummary(template)),
        el("span", {class: "badge", "data-state": template.secret === "feasible" ? "succeeded" : null}, statuses[template.secret]),
      ], () => newChat({template, focus: true}), {class: "workflow-tile", "data-template": template.id}) : null,
      template.id === "research-article-ja" ? readiness : null,
      linkTo("workflows", template.id, template.active_version ? `${template.title} の版と契約` : template.title)));
    const archivedLinks = archived.filter(template => !template.internal);
    catalog.replaceChildren(cards.length ? el("div", {class: "workflow-grid"}, cards)
      : el("div", {class: "empty-state"}, chip("launch", 64), el("p", {}, "利用できるワークフローはありません")));
    if (archivedLinks.length) catalog.append(el("details", {class: "surface"},
      el("summary", {}, "アーカイブ"),
      el("ul", {class: "list"}, archivedLinks.map(template => el("li", {},
        linkTo("workflows", template.id, template.title))))));
    if (readiness) await showReadiness(readiness, signal);
  }
  await draw();
}

function management({signal, ask, refreshTemplates, refreshWaiting}, reload) {
  const rows = el("ul", {class: "list"});
  const feedback = el("div");
  const picker = el("input", {type: "file", accept: ".yaml,.yml,.json", "aria-label": "テンプレートファイル"});
  const install = button("インストール", async () => {
    const file = picker.files[0];
    const format = file?.name.split(".").at(-1).toLowerCase();
    if (!["yaml", "yml", "json"].includes(format)) {
      feedback.replaceChildren(notice("YAML または JSON のテンプレートファイルを選択してください。", true));
      return;
    }
    await change(async () => {
      const result = await api(`/api/workflows?format=${format}`, {binary: file, signal});
      picker.value = "";
      return `${result.title} の v${result.active_version} をインストールして有効にしました。`;
    });
  }, {class: "primary", disabled: true});
  const element = el("details", {class: "surface workflow-manager"},
    el("summary", {}, "ワークフロー管理"),
    el("div", {class: "stack"}, el("div", {class: "actions"}, picker, install), feedback, rows));
  picker.addEventListener("change", () => { install.disabled = !picker.files.length; });

  let busy = false;
  async function change(operation) {
    if (busy) return;
    busy = true;
    picker.disabled = install.disabled = true;
    rows.querySelectorAll("button").forEach(action => { action.disabled = true; });
    feedback.replaceChildren();
    try {
      const message = await operation();
      if (signal.aborted) return;
      feedback.replaceChildren(notice(message));
      await Promise.all([reload(), refreshTemplates(), refreshWaiting()]);
    } catch (error) {
      if (!signal.aborted) feedback.append(notice(error.message, true));
    } finally {
      busy = false;
      picker.disabled = false;
      install.disabled = !picker.files.length;
      rows.querySelectorAll("button").forEach(action => { action.disabled = false; });
    }
  }

  function draw(workflows) {
    rows.replaceChildren(...workflows.map(({id, title, active_version: active, archived}) => {
      const base = `/api/workflows/${encodeURIComponent(id)}`;
      const status = archived ? "アーカイブ済み" : active ? "有効" : "無効";
      return el("li", {class: "surface workflow-version", "data-managed-workflow": id},
        el("div", {class: "stack"}, linkTo("workflows", id, title),
          el("small", {}, `${id} · 有効版 ${active ? `v${active}` : "なし"} · ${status}`)),
        el("div", {class: "actions"}, active && !archived ? button("無効にする", () => change(async () => {
          await api(`${base}/deactivate`, {method: "POST", signal});
          return `${title} を無効にしました。`;
        })) : linkTo("workflows", id, archived ? "アーカイブを解除…" : "有効にする…"),
        button("削除", async () => {
          if (!await ask("ワークフローを削除しますか？",
            `${title}（${id}）の登録済みの版をすべて削除します。過去の実行履歴と成果物は残ります。`, "削除")) return;
          if (signal.aborted) return;
          await change(async () => {
            await api(base, {method: "DELETE", signal});
            return `${title} を削除しました。`;
          });
        }, {class: "danger"})));
    }));
    if (!workflows.length) rows.append(el("li", {}, "インストール済みのワークフローはありません"));
  }
  return {element, draw};
}

function sourceDiff(diff) {
  const widening = el("ul", {class: "list"}, diff.widening.map(item => el("li", {}, `${item.kind} · ${item.detail}`)));
  return el("div", {class: "stack"}, diff.widening.length ? notice("権限または送信範囲の拡大があります。", true) : null,
    widening, el("pre", {class: "workflow-source"}, diff.unified || "原文の差分はありません"));
}

async function details(root, {id, version, signal, report, ask, newChat, refreshTemplates, refreshWaiting}) {
  const base = `/api/workflows/${id}`;
  const content = el("section", {class: "column view-column stack"});
  root.replaceChildren(content);
  let busy = false;
  let approvalId;

  async function change(operation) {
    if (busy) return;
    busy = true;
    content.setAttribute("aria-busy", "true");
    try {
      await operation();
      if (!signal.aborted) await draw();
    } catch (error) { if (!signal.aborted) report(error); }
    finally { busy = false; content.removeAttribute("aria-busy"); }
  }

  async function draw() {
    const [workflow, approvals] = await Promise.all([
      api(base, {signal}), api("/api/approvals?state=pending&limit=100", {signal}),
    ]);
    const selected = version ? Number(version) : workflow.active_version ?? workflow.versions[0]?.version;
    const entry = workflow.versions.find(item => item.version === selected);
    const request = approvalId ?? approvals.find(item => item.workflow_id === id)?.approval_id;
    const endpoint = `${base}/versions/${selected}`;
    const [contract, source, approval] = await Promise.all([
      entry ? api(endpoint, {signal}) : workflow,
      entry ? api(`${endpoint}/source`, {signal}) : null,
      request ? api(`/api/approvals/${request}`, {signal}) : null,
    ]);
    if (signal.aborted) return;
    const activate = entry && entry.version !== workflow.active_version && entry.state !== "archived";
    const actions = el("div", {class: "actions"},
      workflow.active_version && !workflow.archived ? button("チャットで実行", () => newChat({template: workflow, focus: true})) : null,
      activate ? button(entry.version < workflow.active_version ? "この版に戻す" : "有効にする", () => change(async () => {
        const result = await api(`${base}/activation-requests`, {body: {version: selected}, signal});
        approvalId = result.approval_id;
        await refreshWaiting();
      }), {class: "primary"}) : null,
      button(workflow.archived ? "アーカイブを解除" : "アーカイブ", () => change(async () => {
        await api(`${base}/archive`, {body: {archived: !workflow.archived}, signal});
        await refreshTemplates();
      })),
      entry && entry.version !== workflow.active_version
        ? button(entry.state === "archived" ? "この版のアーカイブを解除" : "この版をアーカイブ", () => change(async () => {
          await api(`${endpoint}/archive`, {body: {archived: entry.state !== "archived"}, signal});
        })) : null);
    const versions = el("ul", {class: "list"}, workflow.versions.map(row => el("li", {class: "surface workflow-version"},
      el("div", {class: "stack"}, versionLink(id, row.version, `v${row.version}`),
        el("small", {}, `定義 ${short(row.definition_sha)} · コミット ${short(row.source_commit)}${row.source_dirty ? " · 作業ツリー差分あり" : ""}`)),
      el("small", {}, `${row.version === workflow.active_version ? "有効" : row.state} · ${row.run_count} ラン`))));
    const history = el("details", {class: "surface"}, el("summary", {}, "有効化の履歴"),
      el("ul", {class: "list"}, workflow.active_history.map(row => el("li", {},
        `${new Date(row.ts * 1000).toLocaleString("ja-JP")} · ${row.from_version == null ? "" : `v${row.from_version} → `}v${row.to_version} · ${row.changed_by}`))));
    const contractView = entry ? el("section", {class: "surface stack"}, el("h2", {}, `v${selected} の契約`),
      el("p", {}, contract.description), el("small", {}, templateSummary(contract)),
      el("ul", {class: "list"}, contract.nodes.map(node => el("li", {},
        [node.label, node.kind ?? node.possible_kinds.join(" / "), node.cloud ? "外部送信" : null,
          node.human ? node.optional ? "任意の承認" : "承認" : null].filter(Boolean).join(" · ")))),
      el("small", {}, `実行能力 ${(contract.capabilities_effective ?? []).join("、") || "なし"}`),
      el("small", {}, `送信先 ${(contract.egress_effective ?? []).join("、") || "なし"}`)) : null;
    const original = source ? el("details", {class: "surface stack"}, el("summary", {}, "YAML と参照ファイル"),
      ...Object.entries(source.files).map(([path, text]) =>
        el("details", {open: path === source.main}, el("summary", {}, path), el("pre", {class: "workflow-source"}, text)))) : null;
    const comparison = entry && workflow.versions.length > 1 ? compare(workflow, entry) : null;
    content.replaceChildren(...[linkTo("workflows", null, "← ワークフロー"),
      el("h1", {}, workflow.title), actions,
      workflow.source_status !== "ok" ? notice(workflow.source_detail ?? workflow.source_status, true) : null,
      approval?.state === "pending" ? approvalCard(approval) : null,
      el("h2", {}, "版"), versions, history, contractView, original, comparison].filter(Boolean));
  }

  function compare(workflow, entry) {
    const candidates = workflow.versions.filter(row => row.version !== entry.version);
    const select = el("select", {"aria-label": "比較元の版"},
      candidates.map(row => el("option", {value: row.version}, `v${row.version}`)));
    if (workflow.active_version !== entry.version && workflow.active_version) select.value = workflow.active_version;
    const body = el("div", {class: "stack"});
    let revision = 0;
    async function load() {
      const current = ++revision;
      body.replaceChildren(notice("差分を読み込んでいます…"));
      try {
        const diff = await api(`${base}/diff?from=${select.value}&to=${entry.version}`, {signal});
        if (!signal.aborted && current === revision) body.replaceChildren(sourceDiff(diff));
      } catch (error) { if (!signal.aborted && current === revision) body.replaceChildren(notice(error.message, true)); }
    }
    select.addEventListener("change", load);
    const fold = el("details", {class: "surface stack"}, el("summary", {}, "版の差分"), select, body);
    fold.addEventListener("toggle", () => { if (fold.open && !body.hasChildNodes()) load(); });
    return fold;
  }

  function approvalCard(approval) {
    async function decide(decision) {
      await change(async () => {
        if (decision === "reject" && !await ask("有効化を却下しますか？", approval.title, "却下")) return;
        try {
          await api(`/api/approvals/${approval.approval_id}/decision`, {
            body: {decision, target_hash: approval.target_hash}, signal,
          });
        } catch (error) {
          if (![409, 410].includes(error.status)) throw error;
          report(error);
        }
        approvalId = undefined;
        await Promise.all([refreshTemplates(), refreshWaiting()]);
      });
    }
    return el("section", {class: "workflow-card stack", "data-policy-approval": approval.approval_id},
      el("h2", {}, `v${approval.version} の有効化を承認`),
      el("small", {title: approval.target_hash},
        `対象 ${short(approval.target_hash)} · 期限 ${new Date(approval.expires_at * 1000).toLocaleString("ja-JP")}`),
      sourceDiff(approval.diff),
      el("div", {class: "actions"}, button("却下", () => decide("reject"), {class: "danger"}),
        button("承認して有効にする", () => decide("approve"), {class: "primary"})));
  }
  await draw();
}
