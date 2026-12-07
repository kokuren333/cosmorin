/* SPDX-License-Identifier: Apache-2.0 */
import {button, duration, el, notice} from "./dom.js";
import {externalURL} from "../renderers/registry.js";

export const errors = {
  timeout: "時間切れ", refused: "送信前の検査で停止", provider_limit: "利用枠の上限",
  egress_refused: "送信前の検査で止めました。",
  local_generation_limit: "ローカルモデルの生成上限に達しました。",
  provider_generation_limit: "頭脳の生成上限に達しました。",
  provider_unavailable: "選択した頭脳に接続できません。",
  secret_requires_local_provider: "シークレットではローカルの頭脳を選んでください。",
  private_chat_requires_local_provider: "非公開の資料があるチャットではローカルの頭脳を選んでください。",
  cancelled: "停止しました", local_unavailable: "ローカルモデルに接続できません", transient: "一時的なエラー",
  cli_timeout: "CLI の応答が時間切れになりました。",
  cli_authentication_required: "CLI 側でログインしてください。",
  cli_start_failed: "CLI を起動できませんでした。",
  cli_provider_limit: "CLI の利用枠の上限に達しました。",
  cli_transport_error: "CLI から接続先に到達できませんでした。",
  cli_rejected_request: "CLI がリクエストを受け付けませんでした。",
  cli_failed: "CLI で回答を作成できませんでした。",
  cli_invalid_response: "CLI の回答を読み取れませんでした。",
};

const utf8 = new TextEncoder();

export function sourceList(sources, turn) {
  if (!sources.length) return null;
  return el("ol", {class: "sources"}, sources.map(source => {
    const href = externalURL(source.url);
    const label = source.title || source.site || source.id;
    return el("li", {id: `source-${turn}-${source.id}`},
      href ? el("a", {href, target: "_blank", rel: "noopener noreferrer"}, label) : label,
      el("small", {}, [source.site, source.retrieved_at ? `取得 ${source.retrieved_at}` : null,
        source.confidence ? `確度 ${source.confidence}` : null].filter(Boolean).map(item => ` · ${item}`).join("")));
  }));
}

export function searchCard(call, {makeDecision, retry, turn, active, stop}) {
  const {id, state, query, sources = [], error_class: error, usage, model_label: label} = call;
  if (state === "succeeded") {
    const detail = usage?.wall_ms != null ? ` · ${duration(usage.wall_ms / 1000)} · codex ${usage.calls} 回` : "";
    return el("details", {"data-call": id}, el("summary", {}, `「${query}」 · 出典 ${sources.length} 件${detail}`),
      sources.length ? el("ul", {class: "sources"}, sources.map(source =>
        el("li", {}, `${source.title || source.site || source.id} · ${source.confidence}`))) : null);
  }
  if (state === "failed") {
    return el("div", {class: "stack"}, notice(`検索できませんでした（${errors[error] ?? error}）。`),
      !active && retry ? button("もう一度検索", retry) : null);
  }
  if (state === "quota_wait") {
    return el("div", {class: "stack"}, notice("Codex の利用枠に達しました。"), el("div", {class: "actions"},
      button("1 回だけ許可", () => makeDecision(turn, id, "allow_once")),
      button("検索せずに答える", () => makeDecision(turn, id, "skip"))));
  }
  if (state === "skipped") return notice("検索を省略しました。");
  const elapsed = duration((Date.now() / 1000) - (call.started_at ?? Date.now() / 1000));
  return el("div", {class: "actions"}, el("small", {class: "shimmer"},
    `${label ? `${label} で` : ""}検索中 — 「${query ?? ""}」 ${elapsed}`), button("検索を止める", stop, {class: "text-button"}));
}

export function applyEvent(live, type, data) {
  if (type === "turn_started") live.providerId = data.provider_id;
  if (type === "phase") live.phase = data.phase;
  if (type === "reasoning_progress") live.reasoningChars = data.chars;
  if (type === "delta") {
    live.text += data.text;
    live.rate = data.tokens_per_second ?? live.rate;
    if (live.firstDelta == null) {
      live.firstDelta = data.ts;
    } else if (live.rate == null && !live.providerId) {
      // Some engines only send token counters on completion. Estimate from
      // four UTF-8 bytes per token and the server timestamps of visible deltas.
      live.streamedBytes = (live.streamedBytes ?? 0) + utf8.encode(data.text).length;
      const elapsed = data.ts - live.firstDelta;
      if (elapsed >= 0.05) live.rateEstimate = live.streamedBytes / (4 * elapsed);
    }
  }
  if (type === "turn_done") live.stats = data.usage?.provider ?? data.usage?.local;
  if (type === "turn_error") live.error = data.class;
  if (type === "turn_done" || type === "turn_error") live.finished = true;
  if (!data.call_id) return;
  const call = live.calls.get(data.call_id) ?? {id: data.call_id};
  if (type === "tool_call_started") {
    Object.assign(call, {state: "running", query: data.query, started_at: Date.now() / 1000});
  } else if (type === "tool_result") {
    Object.assign(call, {state: "succeeded", query: data.query ?? call.query, sources: data.sources, usage: data.usage});
  } else if (type === "tool_quota_wait") {
    Object.assign(call, {state: "quota_wait", quota: data});
  } else if (type === "tool_error") {
    Object.assign(call, {state: "failed", error_class: data.class});
  }
  live.calls.set(call.id, call);
}

export function answerStats(stats, {streaming = false, rate, rateEstimate} = {}) {
  if (streaming) {
    const label = Number.isFinite(rate) ? `生成中 ${rate.toFixed(1)} tok/s`
      : Number.isFinite(rateEstimate) ? `生成中 約 ${Math.round(rateEstimate)} tok/s` : "生成速度を計測中";
    return el("small", {class: "muted answer-stats", "data-streaming": true},
      label);
  }
  if (!stats || !Object.values(stats).some(value => value != null)) return null;
  const count = value => value == null ? "—" : value.toLocaleString("ja-JP");
  const occupancy = stats.context_limit && stats.in_tok != null ? (100 * stats.in_tok / stats.context_limit).toFixed(2) : null;
  const input = `入力 ${count(stats.in_tok)}${stats.cached_tok != null ? `（キャッシュ ${count(stats.cached_tok)}）` : ""}`;
  const output = `出力 ${count(stats.out_tok)}${stats.reasoning_tok != null ? `（推論 ${count(stats.reasoning_tok)}）` : ""}`;
  const speed = Number.isFinite(stats.tokens_per_second) ? stats.tokens_per_second.toFixed(1) : "—";
  return el("small", {class: "muted answer-stats"},
    `${input} / ${output}${stats.total_tok == null ? "" : ` / 合計 ${count(stats.total_tok)}`} トークン · ${speed} tok/s · コンテキスト ${occupancy == null ? "—" : `${occupancy}%`}`);
}
