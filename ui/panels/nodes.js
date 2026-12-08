/* SPDX-License-Identifier: Apache-2.0 */
import {badge, button, duration, el} from "../lib/dom.js";
import {cloud} from "../lib/config.js";

export const id = "nodes";
export const match = ({run}) => run.node_order.length > 0;

export function render(root, {run, terminal, rerun, selectLog, openArtifact}) {
  const opened = new Set([...root.querySelectorAll("details[open]")].map(item => item.dataset.node));
  const focused = root.contains(document.activeElement) && document.activeElement.closest("[data-node]")?.dataset.node;
  root.replaceChildren(el("h2", {}, "ステップ"), ...run.node_order.map(name => {
    const node = run.nodes[name];
    const style = node.params.style_pack;
    const jobStatus = node.kind === "job" && node.state === "running" && node.error_msg;
    return el("details", {class: "node", "data-node": name, "data-node-state": node.state, open: opened.has(name)},
      el("summary", {}, el("strong", {}, name), badge(node.state),
        el("small", {}, [node.kind, node.model, `試行 ${node.attempt} 回`, jobStatus,
          run.mode !== "secret" && cloud(node.kind) && "↗ 外部",
          node.started_at && node.finished_at && duration(node.finished_at - node.started_at)].filter(Boolean).join(" · "))),
      el("div", {class: "stack"},
        !jobStatus && (node.error_msg || node.error_class) ? el("p", {class: node.error_class ? "inline-error" : ""},
          [node.error_class, node.error_msg].filter(Boolean).join(" · ")) : null,
        node.reused_from ? el("small", {}, "前の実行の成果物を再利用") : null,
        style ? el("small", {}, `文体 ${style} ${node.params.style_sha?.slice(0, 8) ?? ""}`) : null,
        node.params.style_excluded?.length ? el("small", {}, "thinking.md は外部へ送らないため除外しました") : null,
        el("div", {class: "actions"}, ...Object.keys(node.outputs ?? {}).map(output =>
          button(output, () => openArtifact(name, output), {"data-artifact": `${name}/${output}`}))),
        el("div", {class: "actions"}, button("ログを見る", () => selectLog(name)),
          terminal && run.rerun_available !== false ? button("このノードから再実行", () => rerun(name)) : null)));
  }));
  if (focused) [...root.querySelectorAll("[data-node]")].find(item => item.dataset.node === focused)
    ?.querySelector("summary").focus({preventScroll: true});
}
