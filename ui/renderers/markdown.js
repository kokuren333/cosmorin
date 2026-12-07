/* SPDX-License-Identifier: Apache-2.0 */
import {el} from "../lib/dom.js";
import {copyButton} from "../lib/icons.js";

export const base = "markdown";
export const extension = "md";

const tokens = /(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*|_[^_]+_|~~[^~]+~~|\[[^\]]+\]\(https?:\/\/[^\s)]+\)|\[S[0-9]+\])/g;
const imageAlt = String.raw`(?:[^\]\\]|\\.)*`;
const imagePath = String.raw`[^\s)]+`;
const imagePattern = new RegExp(String.raw`^!\[(${imageAlt})\]\((${imagePath})\)$`);
const imageTokens = new RegExp(String.raw`(!\[${imageAlt}\]\(${imagePath}\)|${tokens.source.slice(1, -1)})`, "g");

function inline(text, {links = true, citation = value => value, image}) {
  return text.split(image ? imageTokens : tokens).map(part => {
    for (const [mark, tag] of [["`", "code"], ["**", "strong"], ["*", "em"], ["_", "em"], ["~~", "del"]]) {
      if (part.startsWith(mark) && part.endsWith(mark) && part.length > mark.length * 2) {
        return el(tag, {}, part.slice(mark.length, -mark.length));
      }
    }
    const embed = image && imagePattern.exec(part);
    if (embed) {
      const alt = embed[1].replace(/\\([\\\[\]])/g, "$1");
      return image(embed[2], alt) ?? alt;
    }
    if (/^\[S[0-9]+\]$/.test(part)) return citation(part);
    if (!links) return part;
    const match = /^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/.exec(part);
    if (!match) return part;
    try {
      const url = new URL(match[2]);
      if (url.username || url.password) return part;
      return el("a", {href: url.href, target: "_blank", rel: "noopener noreferrer"}, match[1]);
    } catch { return part; }
  });
}

function cells(line) {
  return line.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/)
    .map(cell => cell.trim().replaceAll("\\|", "|"));
}

function tableStart(title, delimiter) {
  if (!title.includes("|") || !delimiter?.includes("|")) return false;
  const columns = cells(delimiter);
  return columns.length === cells(title).length && columns.every(column => /^:?-{3,}:?$/.test(column));
}

export function render(text, options = {}) {
  const format = text => inline(text, options);
  const root = el("div", {class: "markdown stack"});
  const lines = text.split(/\r?\n/);
  let block;
  let fence;
  let listIndent = 0;
  let sublist;

  function codeBlock(closed) {
    const source = fence.lines.join("\n");
    return el("div", {class: "code-block"}, closed ? el("div", {class: "code-header"},
      el("span", {}, fence.language || "text"), copyButton(source, "コードをコピー")) : null,
    el("pre", {}, el("code", {}, source)));
  }

  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (fence) {
      const closing = /^\s*(`{3,})\s*$/.exec(line);
      if (closing?.[1].length >= fence.length) {
        root.append(codeBlock(true));
        fence = undefined;
      } else fence.lines.push(line);
      continue;
    }

    const opening = /^\s*(`{3,})\s*([^\s`]*)/.exec(line);
    const heading = /^\s*(#{1,6})\s+(.+)$/.exec(line);
    const item = /^(\s*)([-+*]|\d+\.)\s+(.+)$/.exec(line);
    const quote = /^\s*>\s?(.*)$/.exec(line);
    if (opening) {
      fence = {lines: [], length: opening[1].length, language: opening[2]};
      block = undefined;
    } else if (heading) {
      root.append(el(`h${Math.min(4, heading[1].length)}`, {}, format(heading[2])));
      block = undefined;
    } else if (/^\s*-{3,}\s*$/.test(line)) {
      root.append(el("hr"));
      block = undefined;
    } else if (tableStart(line, lines[index + 1])) {
      const titles = cells(line);
      const head = el("thead", {}, el("tr", {}, ...titles.map(title => el("th", {scope: "col"}, format(title)))));
      const body = el("tbody");
      index++;
      while (lines[index + 1]?.includes("|") && lines[index + 1].trim()) {
        const values = cells(lines[++index]);
        body.append(el("tr", {}, ...titles.map((_, column) => el("td", {}, format(values[column] ?? "")))));
      }
      root.append(el("div", {class: "markdown-table", tabindex: "0"}, el("table", {}, head, body)));
      block = undefined;
    } else if (item) {
      const indent = item[1].replaceAll("\t", "    ").length;
      const tag = item[2].endsWith(".") ? "ol" : "ul";
      const attrs = tag === "ol" ? {start: Number.parseInt(item[2], 10)} : {};
      const li = el("li", {}, format(item[3]));
      if (["ol", "ul"].includes(block?.localName) && indent >= listIndent + 2) {
        if (!sublist || sublist.localName !== tag) {
          sublist = el(tag, attrs);
          block.lastElementChild.append(sublist);
        }
        sublist.append(li);
      } else {
        if (block?.localName !== tag || indent !== listIndent) {
          block = el(tag, attrs);
          listIndent = indent;
          root.append(block);
        }
        sublist = undefined;
        block.append(li);
      }
    } else if (quote) {
      if (block?.localName !== "blockquote") {
        block = el("blockquote");
        root.append(block);
      }
      block.append(el("p", {}, format(quote[1])));
    } else if (!line.trim()) {
      block = undefined;
    } else {
      if (block?.localName !== "p") {
        block = el("p");
        root.append(block);
      } else block.append(el("br"));
      block.append(...format(line));
    }
  }
  if (fence) root.append(codeBlock(!options.streaming));
  return root;
}
