/* SPDX-License-Identifier: Apache-2.0 */
import * as markdown from "./markdown.js";
import * as json from "./json.js";
import * as text from "./text.js";

export const renderers = new Map([markdown, json, text].map(renderer => [renderer.base, renderer]));

import {el} from "../lib/dom.js";

export const types = new Map([
  ["outline", data => el("div", {class: "stack"},
    data.title_candidates?.length ? el("ul", {class: "list"}, data.title_candidates.map(title => el("li", {}, title))) : null,
    el("ol", {class: "outline stack"}, data.sections.map(section =>
      el("li", {}, el("strong", {}, section.heading), el("p", {}, section.claim),
        el("small", {}, [section.role, `目安 ${section.length_chars} 字`, `出典 ${section.sources.length}`].filter(Boolean).join(" · "))))))],
  ["qa_report", data => el("section", {class: "stack"}, qaBadge(data),
    data.issues.length ? el("ul", {}, ...data.issues.map(issue => el("li", {},
      typeof issue === "string" ? issue : Object.values(issue).join(" · ")))) : el("p", {}, "指摘はありません"))],
  ["findings", data => el("div", {class: "findings stack"}, ...data.claims.map(claim => {
    const href = externalURL(claim.url ?? claim.source_url);
    return el("article", {class: "stack"}, el("p", {}, claim.claim),
      href ? el("a", {href, target: "_blank", rel: "noopener noreferrer"}, new URL(href).hostname) : null,
      el("small", {}, [claim.accessed_on && `取得 ${claim.accessed_on}`, claim.confidence].filter(Boolean).join(" · ")));
  }))],
]);

export function externalURL(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch { return null; }
}

export function qaBadge(data) {
  return el("span", {class: "badge", "data-state": data.pass ? "succeeded" : "waiting"},
    data.pass ? "QA 合格" : `要確認 ${data.issues.length} 件`);
}

export function rendererFor(type, base) {
  const fallback = renderers.get(base) ?? renderers.get("text");
  if (!types.has(type)) return fallback;
  return {...fallback, render(raw) {
    try { return types.get(type)(JSON.parse(raw)); }
    catch { return fallback.render(raw); }
  }};
}
