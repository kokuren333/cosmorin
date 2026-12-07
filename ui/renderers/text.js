/* SPDX-License-Identifier: Apache-2.0 */
import {el} from "../lib/dom.js";

export const base = "text";
export const extension = "txt";

export function render(text) {
  return el("pre", {}, text);
}
