/* SPDX-License-Identifier: Apache-2.0 */
import {badge, button, duration, el, linkTo, notice} from "./dom.js";
import {copyButton, icon} from "./icons.js";
import {errors, searchCard, sourceList} from "./turns.js";
import {render as markdown} from "../renderers/markdown.js";

export const modes = {
  auto: ["Auto", "zap", "自動で調べてよい", "今は明示の @ だけ（自動の委任は準備中）。添付の送信確認を省きます"],
  manual: ["Manual", "at", "@ で指定したときだけ外へ送る", "添付や会話の要約を送るときは毎回確認します"],
  secret: ["Secret", "lock", "この機材の外へ何も送らない", "シークレットの会話はこの機材の中で処理します"],
};

const reasonLabels = {
  private_taint: "このチャットは「この機材の中だけ」の成果物を読んでいます。送る内容を確かめてください。",
  review_target: "Manual のため、直前の回答を送る前に確認します。",
  attachments: "Manual のため、添付を送る前に確認します。",
  context_brief: "Manual のため、会話の要約を送る前に確認します。",
  screen_review: "送信前の検査で確認が必要な箇所が見つかりました。",
  budget: "今日の委任の利用枠に達しました。",
};
const partLabels = {profile: "共有プロファイル", instruction: "指示", query: "検索語",
  review_target: "直前の回答", context_brief: "会話の要約"};

function highlightedText(text, matches) {
  const chars = Array.from(text);
  const nodes = [];
  let cursor = 0;
  for (const match of matches) {
    const start = Math.max(cursor, match.start);
    if (match.end <= start) continue;
    if (start > cursor) nodes.push(chars.slice(cursor, start).join(""));
    nodes.push(el("mark", {}, chars.slice(start, match.end).join("")));
    cursor = match.end;
  }
  nodes.push(chars.slice(cursor).join(""));
  return nodes;
}

export function approvalCard(data, tool, decide) {
  const review = el("details", {open: data.preview_open, class: "egress-preview"},
    el("summary", {}, "送信する本文"), el("pre", {}, ...highlightedText(data.preview ?? "", data.highlights ?? [])));
  const heading = data.kind === "delegation_budget" ? "委任の利用枠" : "外部へ送る内容の確認";
  const name = tool?.models.find(item => item.id === data.model)?.label ?? data.model;
  return el("section", {class: "surface stack delegation-card", "data-egress-approval": data.approval_id},
    el("strong", {}, heading), el("div", {}, `@${data.tool} · ${name}（${tool?.provider ?? data.provider}）`),
    el("ul", {}, ...data.reasons.map(reason => el("li", {}, reasonLabels[reason] ?? reason))),
    el("div", {class: "muted"}, data.parts.map(part => {
      const label = part.label ?? partLabels[part.part] ?? part.part;
      return `${label} ${part.chars.toLocaleString("ja-JP")} 字${part.truncated ? "（切り詰め）" : ""}`;
    }).join(" · ")),
    el("small", {}, `合計 ${data.total_chars.toLocaleString("ja-JP")} 字 · ${new Date(data.expires_at * 1000)
      .toLocaleTimeString("ja-JP", {hour: "2-digit", minute: "2-digit"})} まで`),
    review, el("div", {class: "actions"},
      button(data.reasons.includes("budget") ? "1 回だけ許可" : "送信する", () => decide("approve"), {class: "primary"}),
      button("編集する", () => decide("edit")), button("やめる", () => decide("reject"), {class: "text-button"})));
}

export function delegationCards(result, tool, {turn, open, use, stop, trace, running}) {
  const {run_id: run, state, sources = [], content, primary} = result;
  const cards = [];
  const toolName = tool?.models.find(item => item.id === result.model)?.label ?? result.model ?? tool?.model_label;
  const model = (tool?.provider === "Anthropic" ? "Claude " : "") + (toolName ?? "");
  if (result.tool === "search") {
    if (state === "succeeded" && result.query) {
      return [searchCard({id: run, state, query: result.query, sources, usage: result.usage}, {turn})];
    }
    if (running && state !== "failed" && state !== "cancelled") {
      return [searchCard({id: run, state, query: result.query ?? "", started_at: result.created_at, model_label: toolName}, {turn, stop})];
    }
    return [];
  }
  const traceBody = el("div", {class: "stack trace-body"});
  const card = el("details", {class: "surface delegation-card", "data-call": `delegation-${turn}`},
    el("summary", {class: "actions"}, icon(tool?.icon ?? "at"), `@${result.tool} · ${model}`, badge(state),
      result.created_at ? el("small", {}, duration((result.finished_at ?? Date.now() / 1000) - result.created_at)) : null),
    traceBody);
  card.addEventListener("toggle", () => {
    if (!card.open || traceBody.hasChildNodes()) return;
    trace(run).then(view => traceBody.replaceChildren(view)).catch(error => traceBody.append(notice(error.message, true)));
  });
  traceBody.addEventListener("click", event => event.stopPropagation());
  const buttons = el("div", {class: "actions"}, linkTo("runs", run, "ランの詳細"),
    running ? button("停止", stop) : null);
  card.append(buttons);
  cards.push(card);
  if (state === "succeeded" && primary && content != null) {
    const action = () => open(primary.artifact_id);
    let preview;
    let resultBadges = [];
    if (result.tool === "review") {
      const review = JSON.parse(content);
      resultBadges = [el("span", {class: "badge"}, review.verdict === "ok" ? "問題なし" : "要修正"),
        el("span", {class: "badge"}, `指摘 ${review.issues.length} 件`)];
      preview = el("ul", {}, review.issues.map(issue => el("li", {}, el("strong", {}, issue.location),
        ` ${issue.problem} · ${issue.suggestion}`)));
    } else {
      const lines = content.split("\n");
      preview = el("div", {}, markdown(lines.slice(0, 16).join("\n")));
      if (lines.length > 16) {
        const more = button("続きを表示", () => preview.replaceChildren(markdown(content)), {class: "text-button"});
        preview.append(more);
      }
      if (result.tool === "codex") resultBadges = [el("span", {class: "badge"}, `出典 ${sources?.length ?? 0} 件`)];
    }
    cards.push(el("section", {class: "surface stack delegation-card"},
      el("strong", {}, `@${result.tool} の結果 · ${model}`),
      el("div", {class: "actions"}, ...resultBadges), preview,
      sources?.length ? sourceList(sources, `delegation-${turn}`) : null,
      button([icon("file-text"), primary.type], action, {class: "tool-tag"}),
      el("div", {class: "actions"}, button("キャンバスで開く", action, {class: "primary"}),
        copyButton(content, "結果をコピー"), button("参照として使う", () => use(primary)))));
  } else if (state === "failed") {
    const code = result.error ?? "failed";
    cards.push(notice(result.rules?.length ? `送信前の検査で止めました（${result.rules.join("、")}）`
      : errors[code] ?? "委任に失敗しました。", true));
  }
  return cards;
}
