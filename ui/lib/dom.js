/* SPDX-License-Identifier: Apache-2.0 */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null && value !== false) {
      node.setAttribute(name, value === true ? "" : value);
    }
  }
  node.append(...children.flat().filter(child => child !== undefined && child !== null));
  return node;
}

export function button(label, onClick, attrs = {}) {
  const node = el("button", {type: "button", ...attrs}, label);
  node.addEventListener("click", onClick);
  return node;
}

export function choose(label, options) {
  return el("select", {"aria-label": label},
    options.map(([value, name]) => el("option", {value}, name)));
}

const states = {
  queued: "待機列", pending: "未着手", ready: "準備完了", running: "実行中",
  waiting: "待機中", waiting_approval: "承認待ち", waiting_for_human: "人の作業待ち", escalation_wait: "格上げ承認待ち",
  quota_wait: "利用枠待ち", succeeded: "完了", failed: "失敗", cancelled: "取消済み",
  skipped: "スキップ", blocked: "依存先で停止", interrupted: "中断",
};

export const stateName = state => states[state] ?? state;
export const badge = state => el("span", {class: "badge", "data-state": state}, stateName(state));

export function duration(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(total / 60);
  return `${minutes}:${String(total % 60).padStart(2, "0")}`;
}

export function notice(message, error = false) {
  return el("p", {class: error ? "notice error" : "notice", role: error ? "alert" : "status"}, message);
}

export function layout(root, heading, sidebar, content) {
  root.replaceChildren(el("h1", {class: "heading"}, heading), el("div", {class: "layout"}, sidebar, content));
}

export function routeHash(page, id) {
  const path = page === "chat" ? (id ? "c" : "") : page;
  return `#/${path}${id ? `/${encodeURIComponent(id)}` : ""}`;
}

export function linkTo(page, id, label, attrs = {}) {
  return el("a", {href: routeHash(page, id), ...attrs}, label);
}

export function routeTo(page, id) {
  location.hash = routeHash(page, id);
}

export function blockingList(blocking) {
  const nodes = new Map();
  for (const {node_id, kind} of blocking) {
    if (!nodes.has(node_id)) nodes.set(node_id, []);
    nodes.get(node_id).push(kind);
  }
  return el("ul", {}, [...nodes].map(([id, kinds]) =>
    el("li", {}, el("strong", {}, id), ` — クラウドが必要（${kinds.join("、")}）`)));
}

export function runList(items, page, selected) {
  return el("ul", {class: "list"}, items.map(run => el("li", {}, linkTo(page, run.id, [
    el("strong", {}, `${run.mode === "secret" ? "🔒 " : ""}${run.template_id}`),
    el("small", {}, new Date(run.created_at * 1000).toLocaleString("ja-JP"),
      ` · ${duration((run.finished_at ?? Date.now() / 1000) - run.created_at)}`),
    el("span", {class: "actions"}, badge(run.state),
      run.wait_reason ? el("small", {}, stateName(run.wait_reason)) : null),
  ], {"aria-current": run.id === selected ? "true" : null, "data-run": run.id}))));
}
