/* SPDX-License-Identifier: Apache-2.0 */
import {el} from "../lib/dom.js";

export const id = "usage";
export const match = () => true;

export function render(root, {run}) {
  const entries = run.usage.map(row => {
    const tokens = row.in_tok != null || row.out_tok != null ? ` · 入力 ${row.in_tok ?? "—"} / 出力 ${row.out_tok ?? "—"} トークン` : "";
    const time = row.wall_ms == null ? "" : ` · ${(row.wall_ms / 1000).toFixed(2)} 秒`;
    return el("li", {class: "node"}, el("strong", {}, row.node_id),
      el("div", {class: "muted"}, `試行 ${row.attempt} · ${row.pool ?? row.kind} ${row.calls} 回${tokens}${time}`));
  });
  root.replaceChildren(el("h2", {}, "ノード別の使用量"), entries.length
    ? el("ul", {class: "list"}, entries) : el("p", {class: "muted"}, "使用量の記録はありません。"));
}
