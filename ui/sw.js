/* SPDX-License-Identifier: Apache-2.0 */
const CACHE = "orch-shell-v20";
const ASSETS = new Set([
  "/",
  "/app.js",
  "/styles.css",
  "/manifest.webmanifest",
  "/icon.png",
  "/icon-192.png",
  "/icon-maskable.png",
  "/lib/api.js",
  "/lib/brains.js",
  "/lib/dom.js",
  "/lib/chips.js",
  "/lib/config.js",
  "/lib/icons.js",
  "/lib/links.js",
  "/lib/delegation.js",
  "/lib/turns.js",
  "/lib/workflows.js",
  "/lib/run-card.js",
  "/lib/trace.js",
  "/pages/chat.js",
  "/pages/launch.js",
  "/pages/runs.js",
  "/pages/artifacts.js",
  "/panels/manifest.json",
  "/panels/approval.js",
  "/panels/nodes.js",
  "/panels/log.js",
  "/panels/usage.js",
  "/renderers/registry.js",
  "/renderers/markdown.js",
  "/renderers/json.js",
  "/renderers/text.js",
]);

self.addEventListener("install", event => {
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll([...ASSETS])));
});

self.addEventListener("activate", event => {
  event.waitUntil(caches.keys().then(keys => Promise.all(keys
    .filter(name => name.startsWith("orch-shell-") && name !== CACHE).map(name => caches.delete(name)))));
});

self.addEventListener("message", event => {
  if (event.data !== "logout") return;
  event.waitUntil(caches.keys().then(names => Promise.all(names.map(async name => {
    const cache = await caches.open(name);
    const requests = await cache.keys();
    await Promise.all(requests.filter(request => {
      const url = new URL(request.url);
      return url.origin === self.location.origin && url.pathname.startsWith("/api/");
    }).map(request => cache.delete(request)));
  }))));
});

self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || !ASSETS.has(url.pathname)) return;
  event.respondWith(fetch(event.request).catch(async () => {
    const cache = await caches.open(CACHE);
    return cache.match(url.pathname);
  }));
});
