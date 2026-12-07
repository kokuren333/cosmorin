/* SPDX-License-Identifier: Apache-2.0 */
import {api} from "../lib/api.js";
import {choose, el, notice} from "../lib/dom.js";

export const id = "log";
export const match = ({run}) => run.node_order.length > 0;

export function render(root, {run, logNode, selectLog, signal}) {
  const selector = choose("ログのノード", run.node_order.map(name => [name, name]));
  selector.value = logNode;
  selector.addEventListener("change", () => selectLog(selector.value));
  const output = el("div");
  root.replaceChildren(el("h2", {}, "ログ末尾"), el("label", {}, "ノード", selector), output);
  api(`/api/runs/${run.id}/nodes/${encodeURIComponent(logNode)}/log`, {signal}).then(({tail, attempt}) => {
    output.replaceChildren(el("small", {}, `試行 ${attempt} 回目 · 標準エラー`),
      el("pre", {class: "log-tail", tabindex: "0"}, tail || "ログはありません。"));
  }).catch(error => {
    if (!signal.aborted) output.replaceChildren(notice(error.message, true));
  });
}
