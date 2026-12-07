/* SPDX-License-Identifier: Apache-2.0 */
import {api} from "./api.js";

export const VERSION = "orch-shell-v3";
let cached;
let expires = 0;
export function templates(force = false) {
  if (force || Date.now() >= expires) {
    expires = Date.now() + 60000;
    cached = api("/api/templates").catch(error => {
      expires = 0;
      throw error;
    });
  }
  return cached;
}
export const terminal = state => ["succeeded", "failed", "cancelled", "interrupted"].includes(state);
export const approvalState = state => ["waiting_approval", "waiting_for_human", "escalation_wait"].includes(state);
export const cloud = kind => ["codex-exec", "codex-search", "codex-image", "claude-write", "claude-sprite"].includes(kind);
