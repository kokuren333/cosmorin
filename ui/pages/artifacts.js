/* SPDX-License-Identifier: Apache-2.0 */
import {api, newKey, request} from "../lib/api.js";
import {button, el, linkTo, notice} from "../lib/dom.js";
import {approvalState} from "../lib/config.js";
import {copyButton, iconButton} from "../lib/icons.js";
import {rendererFor} from "../renderers/registry.js";

export function artifacts(run) {
  return run.node_order.flatMap(node => Object.entries(run.nodes[node].outputs ?? {})
    .map(([name, output]) => ({node, name, ...output})));
}

export function mainArtifact(run) {
  const items = artifacts(run);
  const primary = run.outputs?.find(output => output.role === "primary");
  const item = items.find(item => `$${item.node}.${item.name}` === primary?.from);
  if (item) return {...item, label: primary.label};
  return items.findLast(item => run.artifact_bases[item.type] === "markdown"
    && run.nodes[item.node].state !== "skipped") ?? items.findLast(item => run.artifact_bases[item.type] === "markdown")
    ?? items.at(-1);
}

function download(bytes, mime, name) {
  const url = URL.createObjectURL(new Blob([bytes], {type: mime}));
  el("a", {href: url, download: name}).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function artifactURL(item) {
  const path = item.artifact_id ? `${item.artifact_id}/content` : item.sha256;
  return `/api/artifacts/${path}`;
}

function artifactHash(identity) {
  const params = new URLSearchParams({artifact: identity});
  return `${location.hash.split("?")[0]}?${params}`;
}

function outputRef(item) {
  return `$${item.node}.${item.name}`;
}

function artifactLabel(item, run) {
  if (item.type === "note-thumbnail") return "ブログ用サムネイル";
  return run?.outputs?.find(output => output.from === outputRef(item))?.label;
}

function articleImageFile(item, run) {
  if (item.type === "article-table-image") return `${item.node.replace("_", "-")}.png`;
  if (item.type === "article-image" && run?.artifact_bases[item.type] === "png") return `${item.name}.png`;
  return null;
}

function articlePreview(raw, renderer, run, items, cover) {
  const images = new Map();
  for (const item of items) {
    const file = articleImageFile(item, run);
    if (file) images.set(file, item);
  }
  const linkedImage = (item, alt, dimensions = {}) => el("a", {
    class: "article-preview-image", href: artifactHash(item.artifact_id ?? `${run.id}:${item.node}:${item.name}`),
  }, el("img", {src: artifactURL(item), alt, ...dimensions}));
  const article = renderer.render(raw, {image: (file, alt) => {
    const item = images.get(file);
    return item && linkedImage(item, alt || artifactLabel(item, run) || "記事画像");
  }});
  article.classList.add("article-preview");
  if (cover) {
    const headerImage = linkedImage(cover, "ブログ用サムネイル", {width: 1280, height: 670});
    const heading = article.querySelector(":scope > h1");
    if (heading) heading.after(headerImage);
    else article.prepend(headerImage);
  }
  return article;
}

export async function loadArtifact(item, run, signal) {
  const url = artifactURL(item);
  const response = await request(url, {signal});
  const bytes = await response.arrayBuffer();
  const mime = response.headers.get("Content-Type");
  if (mime === "image/png") return {bytes, mime, image: url};
  const raw = new TextDecoder("utf-8", {ignoreBOM: true}).decode(bytes);
  return {bytes, raw, mime, renderer: rendererFor(item.type, run?.artifact_bases[item.type] ?? mimeBase(mime))};
}

function mimeBase(mime) {
  if (mime?.startsWith("application/json")) return "json";
  if (mime?.startsWith("text/markdown")) return "markdown";
  return "text";
}

export async function mount(root, {kind, target, tab, signal, close, setSecret, refresh, productionStorage}) {
  const record = kind === "artifact" && target.length === 1
    ? await api(`/api/artifacts/${target[0]}`, {signal}) : null;
  const [id, node, output] = record ? [record.source_run_id, record.source_node_id, record.output_name] : target;
  const run = id ? await api(`/api/runs/${id}`, {signal}) : null;
  if (signal.aborted) return;
  const secret = run?.mode === "secret" || record?.sensitivity === "secret";
  setSecret(secret);
  const body = el("div", {class: "canvas-body"});
  const title = el("h2", {id: "canvas-title"});
  const subtitle = el("small", {}, run?.title ?? "成果物");
  const actions = el("div", {class: "actions canvas-actions"});
  const provenance = el("div", {class: "artifact-provenance", hidden: true});
  const closeButton = iconButton("close", "閉じる", close);
  const header = el("header", {class: "canvas-header"}, closeButton,
    el("div", {class: "canvas-label"}, title, subtitle), actions);
  const tabs = el("div", {class: "canvas-tabs", "aria-label": "成果物の表示"});
  root.setAttribute("aria-labelledby", title.id);
  root.replaceChildren(...[header, secret ? el("div", {class: "canvas-secret"},
    "シークレット — この機材の外へは何も送りません") : null, provenance, tabs, body].filter(Boolean));
  closeButton.focus();
  if (kind === "edit") {
    await editor(run, node, {title, subtitle, tabs, body, root, close, refresh, signal});
    return;
  }

  const items = run ? artifacts(run) : [];
  const selected = record ? {
    artifact_id: record.id, sha256: record.content_sha, type: record.type, node, name: output ?? record.label,
  } : kind === "preview" ? run.nodes[node]?.approval_inputs?.[output] :
    items.find(item => item.node === node && item.name === output);
  title.textContent = (selected && artifactLabel(selected, run)) ?? record?.label ?? output;
  if (!selected) {
    body.append(notice("成果物が見つかりません。", true));
    return;
  }
  const byRole = role => {
    const declared = run?.outputs?.find(output => output.role === role);
    return items.find(item => outputRef(item) === declared?.from);
  };
  const article = run?.workflow_id === "research-article-ja" ? byRole("primary") : null;
  const cover = article ? byRole("thumbnail") : null;
  const qa = byRole("report") ?? items.findLast(item => item.type === "qa_report");
  const findings = byRole("sources") ?? items.findLast(item => item.type === "findings");
  const other = items.filter(item => item.artifact_id
    ? item.artifact_id !== selected.artifact_id : item.sha256 !== selected.sha256 || item.name !== output);
  const cached = new Map();
  let contentVersion = 0;
  let rawView = false;
  let current;
  let currentTab = tab === "qa" && qa ? "QA" : "本文";
  let main = {...selected, name: selected.name ?? output};

  async function show(name, item) {
    const version = ++contentVersion;
    for (const control of tabs.children) control.setAttribute("aria-pressed", String(control.textContent === name));
    currentTab = name;
    current = item;
    actions.replaceChildren();
    provenance.hidden = true;
    body.replaceChildren();
    if (!item) {
      body.append(el("ul", {class: "list"}, ...other.map(entry => el("li", {},
        button(artifactLabel(entry, run) ?? `${entry.name} · ${entry.node}`,
          () => { main = entry; title.textContent = artifactLabel(entry, run) ?? entry.name; rawView = false; show("本文", entry); })))),
      ...(id ? [linkTo("runs", id, "ランの詳細を開く")] : []));
      return;
    }
    body.replaceChildren(notice("成果物を読み込んでいます…"));
    try {
      const metadata = item.artifact_id
        ? (item.artifact_id === record?.id ? record : await api(`/api/artifacts/${item.artifact_id}`, {signal})) : null;
      if (signal.aborted || contentVersion !== version) return;
      if (metadata) {
        provenance.hidden = false;
        const sensitivity = {normal: "通常", secret: "シークレット", private: "機材内限定"}[metadata.sensitivity];
        provenance.replaceChildren(el("small", {title: metadata.lineage_id},
          `${sensitivity} · 系列 ${metadata.lineage_id} · v${metadata.version}`),
        ...metadata.versions.filter(entry => entry.id !== metadata.id).map(entry =>
          el("a", {class: "button", href: artifactHash(entry.id)}, `v${entry.version} を開く`)),
        ...metadata.parent_ids.map(parent => el("a", {class: "button", href: artifactHash(parent)}, "親成果物")));
        if (productionStorage && metadata.exported && !secret) {
          const file = el("input", {type: "file", hidden: true, "aria-label": "編集済みファイル"});
          const status = el("small", {role: "status"});
          const upload = button("編集済みファイルを登録", () => file.click());
          file.addEventListener("change", async () => {
            const binary = file.files[0];
            if (!binary) return;
            upload.disabled = true;
            try {
              const imported = await api(`/api/artifacts/${metadata.id}/import`,
                {binary, headers: {"Idempotency-Key": newKey()}, signal});
              if (!signal.aborted) location.hash = artifactHash(imported.id);
            } catch (error) {
              if (!signal.aborted) status.textContent = error.message;
            } finally {
              file.value = "";
              upload.disabled = false;
            }
          });
          provenance.append(upload, file, status);
        }
      }
      const key = item.artifact_id ?? `${item.sha256}:${item.type}`;
      if (!cached.has(key)) cached.set(key, loadArtifact(item, run, signal).catch(error => { cached.delete(key); throw error; }));
      const {raw, renderer, image} = await cached.get(key);
      if (signal.aborted || contentVersion !== version) return;
      if (!secret && metadata?.sensitivity !== "secret") {
        if (!image) actions.append(copyButton(raw, "原文をコピー"));
        if (metadata && productionStorage) actions.append(iconButton("download", "ダウンロード", async () => {
          try {
            const {download: path} = await api(`/api/artifacts/${metadata.id}/export`, {body: {}, signal});
            const response = await request(path, {signal});
            download(await response.arrayBuffer(), response.headers.get("Content-Type"),
              (image && articleImageFile(item, run)) || `${item.name}.${image ? "png" : renderer.extension}`);
            if (contentVersion === version) {
              if (metadata === record) record.exported = true;
              await show(name, item);
            }
          } catch (error) {
            if (!signal.aborted && contentVersion === version) body.prepend(notice(error.message, true));
          }
        }));
      }
      if (image) {
        const thumbnail = item.type === "note-thumbnail";
        const label = artifactLabel(item, run) ?? metadata?.label ?? item.name;
        const attrs = thumbnail ? {class: "note-thumbnail-preview", width: 1280, height: 670}
          : {class: item.type === "article-table-image" || item.type === "article-image" ? "blog-artifact-image" : "artifact-image"};
        body.replaceChildren(el("img", {src: image, alt: label, ...attrs}));
        return;
      }
      actions.append(iconButton("file", rawView ? "プレビューを表示" : "原文を表示", () => {
          rawView = !rawView;
          show(currentTab, current);
        }));
      const preview = article && outputRef(article) === outputRef(item) && renderer.base === "markdown";
      body.replaceChildren(rawView ? el("pre", {}, raw) : preview
        ? articlePreview(raw, renderer, run, items, cover) : renderer.render(raw));
    } catch (error) {
      if (!signal.aborted && version === contentVersion) body.replaceChildren(notice(error.message, true));
    }
  }

  for (const name of ["本文", ...(qa ? ["QA"] : []), ...(findings ? ["出典"] : []), ...(other.length ? [`その他（${other.length}）`] : [])]) {
    tabs.append(button(name, () => {
      rawView = false;
      show(name, {"本文": main, QA: qa, "出典": findings}[name]);
    }));
  }
  await show(currentTab, currentTab === "QA" ? qa : main);
}

async function editor(run, node, {title, subtitle, tabs, body, root, close, refresh, signal}) {
  const gate = run.nodes[node];
  const entries = Object.entries(gate?.approval_inputs ?? {});
  title.textContent = entries.length === 1 ? `${entries[0][0]} を編集` : "構成を編集";
  subtitle.textContent = `${node} · 承認するとこの版で続きを実行します`;
  if (!approvalState(gate?.state) || !entries.length) {
    body.replaceChildren(notice("すでに決定されています"));
    return;
  }
  const editors = new Map(await Promise.all(entries.map(async ([name, item]) => {
    const {raw, renderer} = await loadArtifact(item, run, signal);
    const json = run.artifact_bases[item.type] === "json";
    const original = json ? JSON.stringify(JSON.parse(raw), null, 2) : raw;
    const field = el("textarea", {spellcheck: "false", "aria-label": name, class: "artifact-editor"});
    field.value = original;
    const meta = gate.state === "waiting_for_human" && run.mode !== "secret" && item.artifact_id
      ? await api(`/api/artifacts/${item.artifact_id}`, {signal}) : null;
    const descendants = meta?.versions.filter(version => version.imported_from === meta.id) ?? [];
    const imported = descendants.length ? el("select", {"aria-label": `${name} に使う成果物`},
      el("option", {value: ""}, "ここで編集する"),
      ...descendants.map(version => el("option", {value: version.id}, `登録済みの v${version.version} を使う`))) : null;
    return [name, {field, original, json, renderer, imported}];
  })));
  if (signal.aborted) return;
  let selected = entries[0][0];
  let preview = false;
  let busy = false;
  let decided = false;
  const feedback = el("small", {class: "inline-error", role: "status"});
  const save = button("保存して承認", submit, {class: "primary"});
  const footer = el("footer", {class: "actions canvas-footer"}, feedback, button("キャンセル", close), save);
  root.append(footer);

  function edits() {
    return Object.fromEntries([...editors].flatMap(([name, {field, original, json, imported}]) =>
      imported?.value || field.value === original ? [] : [[name, json ? JSON.parse(field.value) : field.value]]));
  }
  function verify() {
    try {
      edits();
      feedback.textContent = decided ? "すでに決定されています" : "";
      save.disabled = busy || decided;
    } catch {
      feedback.textContent = "JSON の形式を確認してください";
      save.disabled = true;
    }
  }
  function draw() {
    const {field, renderer, json, imported} = editors.get(selected);
    if (imported?.value) {
      body.replaceChildren(imported);
      verify();
      return;
    }
    let content = field;
    if (preview) {
      try {
        if (json) JSON.parse(field.value);
        content = renderer.render(field.value);
      } catch {
        content = notice("JSON の形式を確認してください", true);
      }
    }
    body.replaceChildren(...[imported, content].filter(Boolean));
    verify();
  }
  async function submit() {
    if (busy || decided) return;
    const edited = edits();
    const imported = Object.fromEntries([...editors].filter(([, item]) => item.imported?.value)
      .map(([name, item]) => [name, item.imported.value]));
    busy = true;
    verify();
    try {
      await api(`/api/runs/${run.id}/nodes/${node}/decision`,
        {body: {decision: "approve", ...(Object.keys(edited).length ? {edited} : {}),
          ...(Object.keys(imported).length ? {imported} : {})}, signal});
      await refresh();
      if (!signal.aborted) close();
    } catch (error) {
      if (!signal.aborted) { busy = false; verify(); feedback.textContent = error.message; }
    }
  }
  if (editors.size > 1) for (const name of editors.keys()) tabs.append(button(name, () => { selected = name; draw(); }));
  tabs.append(button("編集", () => { preview = false; draw(); }),
    button("プレビュー", () => { preview = true; draw(); }));
  for (const {field, imported} of editors.values()) {
    field.addEventListener("input", verify);
    imported?.addEventListener("change", draw);
  }
  const interval = setInterval(async () => {
    if (busy) return;
    try {
      const current = await api(`/api/runs/${run.id}`, {signal});
      if (!approvalState(current.nodes[node]?.state)) {
        decided = true;
        clearInterval(interval);
        verify();
      }
    } catch { /* The decision endpoint still verifies the gate state. */ }
  }, 3000);
  signal.addEventListener("abort", () => clearInterval(interval), {once: true});
  draw();
}
