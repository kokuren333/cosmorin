/* SPDX-License-Identifier: Apache-2.0 */
import {duration, el, notice} from "./dom.js";
import {api, request} from "./api.js";

export function eventSequence(data, id) {
  if (data.v === undefined) return /^\d+$/.test(id ?? "") ? id : "";
  if (data.v !== 1 || !Number.isInteger(data.seq) || data.seq < 0 ||
      !/^\d+$/.test(id ?? "") || Number(id) !== data.seq || !Number.isFinite(data.ts)) {
    throw new Error("イベントの形式が一致しません。");
  }
  return id;
}

export function traceSections({decisions, spans, refs = []}) {
  const list = lines => el("ul", {class: "list"}, lines.map(line => el("li", {}, line)));
  const counts = new Intl.NumberFormat("ja-JP");
  const token = n => n == null ? null : counts.format(n);
  const execution = spans.map(span => {
    const {usage, egress, style} = span;
    const line = [span.node_id && `${span.node_id} · 試行 ${span.attempt}`, span.kind, span.model, span.outcome,
      usage?.calls != null && `${usage.calls} 回`,
      usage?.in_tok != null && `入力 ${token(usage.in_tok)} トークン`,
      usage?.out_tok != null && `出力 ${token(usage.out_tok)} トークン`,
      usage?.cached_tok != null && `キャッシュ ${token(usage.cached_tok)} トークン`,
      usage?.total_tok != null && `合計 ${token(usage.total_tok)} トークン`,
      usage?.wall_ms != null && duration(usage.wall_ms / 1000),
      egress?.refused ? "送信前に停止" : egress?.cloud ? `↗ 外部 ${egress.provider ?? span.provider ?? ""}` : "ローカル",
      style && `${style.pack} v${style.version}`,
      style?.excluded?.length ? `除外 ${style.excluded.join("、")}` : null,
      span.query && `検索「${span.query}」· 出典 ${span.source_count} 件`,
    ].filter(Boolean).join(" · ");
    return egress?.preview ? el("div", {}, line, el("details", {class: "egress-preview"},
      el("summary", {}, "送った本文"), el("pre", {}, egress.preview))) : line;
  });
  for (const ref of refs) {
    execution.push(`参照 ${ref.label} · ${counts.format(ref.chars_included)} 字${ref.truncated ? " · 切り詰めあり" : ""}`);
  }
  return el("div", {class: "stack"}, el("h3", {}, "判断"),
    decisions.length ? list(decisions.map(item => item.text)) : el("small", {}, "判断の記録はありません"),
    el("h3", {}, "実行"), execution.length ? list(execution) : el("small", {}, "試行の記録はありません"));
}

export function reasoningSection(records, signal) {
  return el("section", {class: "stack reasoning-trace"},
    el("h3", {}, "モデルの推論（デバッグ・この機材の中だけ）"),
    el("small", {}, "推論の文は監査の根拠ではありません。"),
    records.map(({art_id, chars, truncated}) => {
      const body = el("div", {class: "stack"});
      const details = el("details", {}, el("summary", {},
        `推論 ${chars.toLocaleString("ja-JP")} 字を表示${truncated ? "（切り詰めあり）" : ""}`), body);
      let loading = false;
      details.addEventListener("toggle", async () => {
        if (!details.open || loading || body.querySelector("pre")) return;
        loading = true;
        body.replaceChildren(notice("読み込んでいます…"));
        try {
          const response = await request(`/api/artifacts/${art_id}/content`, {signal});
          const text = await response.text();
          if (!signal.aborted && details.isConnected) body.replaceChildren(el("pre", {}, text));
        } catch (error) {
          if (!signal.aborted && details.isConnected) body.replaceChildren(notice(error.message, true));
        } finally { loading = false; }
      });
      return details;
    }));
}

export function runTrace(id, signal) {
  const body = el("div", {class: "trace-body stack"});
  const details = el("details", {class: "thinking-trace"},
    el("summary", {}, "思考の過程"), body);
  let busy = false;
  let loaded;
  async function refresh() {
    if (!details.open || busy || loaded === details.dataset.seq) return;
    const target = details.dataset.seq;
    busy = true;
    if (!body.hasChildNodes()) body.replaceChildren(notice("読み込んでいます…"));
    try {
      const trace = await api(`/api/runs/${id}/trace`, {signal});
      if (!signal.aborted) {
        body.replaceChildren(traceSections(trace));
        loaded = target;
      }
    } catch (error) {
      if (!signal.aborted) body.replaceChildren(notice(error.message, true));
    } finally {
      busy = false;
    }
    if (!signal.aborted && target !== details.dataset.seq) refresh();
  }
  details.addEventListener("toggle", refresh);
  return {details, update(seq) { details.dataset.seq = String(seq); refresh(); }};
}
