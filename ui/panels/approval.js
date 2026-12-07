/* SPDX-License-Identifier: Apache-2.0 */
import {api} from "../lib/api.js";
import {approvalState} from "../lib/config.js";
import {button, el, notice} from "../lib/dom.js";
import {loadArtifact} from "../pages/artifacts.js";

export const id = "approval";
const gates = run => run.node_order.filter(name => approvalState(run.nodes[name].state) || run.nodes[name].reconciliation);
export const match = ({run}) => gates(run).length > 0;

function reconciliationGate(run, name, {signal, update}, reconciliation) {
  const status = el("div", {"aria-live": "polite"});
  const field = el("textarea", {"aria-label": "成果物 JSON", rows: 5});
  let pending = false;
  async function decide(decision) {
    if (pending) return;
    pending = true;
    try {
      const body = {decision};
      if (decision === "register") body.outputs = JSON.parse(field.value);
      await api(`/api/runs/${run.id}/nodes/${name}/reconcile`, {body, signal});
      await update();
    } catch (error) {
      if (!signal.aborted) status.replaceChildren(notice(error.message, true));
    } finally {
      pending = false;
    }
  }
  return el("section", {class: "approval-card stack", "data-gate": name, tabindex: "-1"},
    el("h3", {}, "実行結果の照合"),
    el("p", {}, `${name} の結果を実行ノードで確認してください。`),
    el("div", {class: "actions"}, button("失敗として確定", () => decide("fail")),
      reconciliation.cancelled ? null : button("副作用がないことを確認して再実行", () => decide("retry"))),
    el("details", {}, el("summary", {}, "既存の出力を登録"),
      el("label", {class: "stack"}, "成果物 JSON", field),
      button("成果物を登録", () => decide("register"))), status);
}

export function gate(run, name, {signal, update, openPanel, title = run.template_id}) {
  const node = run.nodes[name];
  if (node.reconciliation) return reconciliationGate(run, name, {signal, update}, node.reconciliation);
  const escalation = node.state === "escalation_wait";
  const humanWait = node.state === "waiting_for_human";
  const entries = Object.entries(node.approval_inputs ?? {});
  const status = el("div", {"aria-live": "polite"});
  const actions = el("div", {class: "actions"});
  const confirm = el("div", {class: "stack", hidden: true});
  let pending = false;
  async function decide(decision) {
    if (pending) return;
    pending = true;
    status.replaceChildren();
    for (const control of section.querySelectorAll("button")) control.disabled = true;
    try {
      await api(`/api/runs/${run.id}/nodes/${name}/decision`, {body: {decision}, signal});
      await update();
    } catch (error) {
      if (!signal.aborted) status.replaceChildren(notice(error.message, true));
    } finally {
      for (const control of section.querySelectorAll("button")) control.disabled = false;
      pending = false;
    }
  }
  const previews = entries.map(([output, item]) => {
    const preview = el("div", {class: "gate-preview stack"}, notice("読み込んでいます…"));
    loadArtifact(item, run, signal).then(({raw, renderer}) => {
      if (!signal.aborted) preview.replaceChildren(renderer.render(raw));
    }).catch(error => { if (!signal.aborted) preview.replaceChildren(notice(error.message, true)); });
    return el("div", {class: "stack"}, preview,
      button(`全体を表示 · ${output}`, () => openPanel("preview", `${run.id}:${name}:${output}`),
        {class: "text-button"}));
  });
  function rejectView(open) {
    actions.hidden = open;
    confirm.hidden = !open;
    (open ? confirm : actions).querySelector("button")?.focus();
  }
  actions.append(...[button(humanWait ? "作業完了・再開" : "承認して続行", () => decide("approve"), {class: "primary"}),
    !escalation && entries.length ? button("編集", () => openPanel("edit", `${run.id}:${name}`)) : null,
    button("却下", () => rejectView(true), {class: "danger text-button"})].filter(Boolean));
  confirm.append(el("p", {}, "却下するとこのランは止まり、後のステップは実行されません。"),
    el("div", {class: "actions"}, button("戻る", () => rejectView(false)),
      button("却下する", () => decide("reject"), {class: "danger"})));
  const section = el("section", {class: "approval-card stack", "data-gate": name, tabindex: "-1"},
    el("header", {class: "card-header"}, el("h3", {}, escalation ? "クラウドへの格上げの確認" : humanWait ? "人の作業待ち" : "確認が必要です"),
      el("small", {}, title)),
    el("p", {}, escalation ? `${name} が失敗しました。クラウドでやり直すには承認が必要です。`
      : humanWait && !entries.length ? `${name} の作業が完了したら再開してください。`
      : `${name} · ${entries.map(([output]) => output).join("・")} を確認してください。承認すると続きを自動で実行します。`),
    previews, actions, confirm, status);
  return section;
}

export function render(root, ctx) {
  const {run} = ctx;
  const names = gates(run);
  const signature = JSON.stringify(names.map(name => [name, run.nodes[name].state, run.nodes[name].approval_inputs, run.nodes[name].reconciliation]));
  if (root.dataset.signature === signature) return;
  root.dataset.signature = signature;
  root.replaceChildren(...names.map(name => gate(run, name, ctx)));
}

export function decisionRecord(row) {
  const label = row.decision === "reject" ? "却下しました" : row.edited_json ? "編集して承認しました" : "承認しました";
  return el("p", {class: "decision-record"}, `${label} · ${new Date(row.ts * 1000).toLocaleTimeString("ja-JP",
    {hour: "2-digit", minute: "2-digit"})}`);
}
