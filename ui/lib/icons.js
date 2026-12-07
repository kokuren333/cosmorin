/* SPDX-License-Identifier: Apache-2.0 */
import {button, el} from "./dom.js";

const paths = {
  menu: "M4 6h16M4 12h16M4 18h16",
  sidebar: "M3 4h18v16H3zM9 4v16M16 9l-3 3 3 3",
  new: "M12 20H4V4h9m3 1 3 3m-8 5 1-4 6-6 3 3-6 6z",
  search: "M15.5 15.5 21 21M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0",
  plus: "M12 5v14M5 12h14",
  down: "M12 4v16m-6-6 6 6 6-6",
  up: "M12 20V4m-6 6 6-6 6 6",
  power: "M12 3v9m-5-7a8 8 0 1 0 10 0",
  stop: "M7 7h10v10H7z",
  close: "m6 6 12 12M18 6 6 18",
  lock: "M6 10h12v10H6zM9 10V7a3 3 0 1 1 6 0v3",
  bolt: "m13 2-9 12h7l-1 8 10-12h-7z",
  zap: "m13 2-9 12h7l-1 8 10-12h-7z",
  at: "M16 8v5a2 2 0 0 0 4 0v-1a8 8 0 1 0-3 6M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0",
  pencil: "m4 20 5-1 11-11-4-4L5 15zM14 6l4 4",
  "check-circle": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0m-13 0 3 3 5-5",
  "file-text": "M5 3h9l5 5v13H5zM14 3v6h5M8 13h8m-8 4h6",
  copy: "M8 8h12v12H8zM16 4H4v12",
  refresh: "M20 11a8 8 0 1 0-2 6m2-12v6h-6",
  download: "M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4",
  more: "M4 12h2m5 0h2m5 0h2",
  check: "m5 12 4 4L19 6",
  file: "M5 3h9l5 5v13H5zM14 3v6h5M8 13h8m-8 4h6",
  settings: "M4 6h16M4 12h16M4 18h16M8 3v6m8 0v6m-7 0v6",
  globe: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M3 12h18M12 3c-5 5-5 13 0 18 5-5 5-13 0-18",
  chevron: "m6 9 6 6 6-6",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 7v5l3 2",
  panel: "M3 4h18v16H3zM14 4v16",
};

export function icon(name, size = 20) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const attrs = {viewBox: "0 0 24 24", width: size, height: size, fill: "none",
    stroke: "currentColor", "stroke-width": "1.75", "stroke-linecap": "round",
    "stroke-linejoin": "round", "aria-hidden": "true"};
  for (const [key, value] of Object.entries(attrs)) svg.setAttribute(key, value);
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  return svg;
}

export const iconButton = (name, label, onClick, attrs = {}) => button(icon(name), onClick,
  {class: "icon-button", title: label, "aria-label": label, ...attrs});

export function copyButton(text, label = "コピー") {
  const status = el("span", {class: "copy-status", role: "status"});
  let timer;
  const control = iconButton("copy", label, async () => {
    try {
      await navigator.clipboard.writeText(text);
      status.textContent = "コピーしました";
    } catch {
      status.textContent = "コピーできませんでした";
    }
    clearTimeout(timer);
    timer = setTimeout(() => { status.textContent = ""; }, 2000);
  });
  return el("span", {class: "copy-control"}, control, status);
}
