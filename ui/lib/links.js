/* SPDX-License-Identifier: Apache-2.0 */
const storageKey = "orch.chat-runs.v1";

export function stored(key, fallback = null) {
  try { return localStorage.getItem(key) ?? fallback; } catch { return fallback; }
}

export function save(key, value) {
  try {
    if (value == null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
    return true;
  } catch { return false; }
}

function readLinks() {
  try { return JSON.parse(stored(storageKey, "{}")) ?? {}; } catch { return {}; }
}

export const chatRuns = chat => readLinks()[chat] ?? [];
export function linkedChat(run) {
  return Object.entries(readLinks()).find(([, links]) => links.some(item => item.run_id === run));
}
export function removeLinks(chat) {
  const links = readLinks();
  delete links[chat];
  save(storageKey, JSON.stringify(links));
}

export function removeRunLink(run) {
  const links = readLinks();
  for (const chat of Object.keys(links)) links[chat] = links[chat].filter(item => item.run_id !== run);
  save(storageKey, JSON.stringify(links));
}
