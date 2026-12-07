/* SPDX-License-Identifier: Apache-2.0 */
import {el} from "../lib/dom.js";

export const base = "json";
export const extension = "json";

export function render(text) {
  return el("pre", {}, JSON.stringify(JSON.parse(text), null, 2));
}
