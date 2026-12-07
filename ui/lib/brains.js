/* SPDX-License-Identifier: Apache-2.0 */
import {api} from "./api.js";
import {button, choose, el} from "./dom.js";
import {errors} from "./turns.js";

const counterNames = {in_tok: "入力", out_tok: "出力", cached_tok: "キャッシュ", total_tok: "合計",
  context_limit: "コンテキスト上限"};
const unitNames = {requests: "リクエスト", tokens: "トークン"};
const agyBucketNames = {"gemini-weekly": "Gemini · 週次", "gemini-5h": "Gemini · 5時間",
  "3p-weekly": "Claude / GPT · 週次", "3p-5h": "Claude / GPT · 5時間"};
const number = value => value.toLocaleString("ja-JP", {maximumFractionDigits: 2});

function timeLabel(label, seconds) {
  const date = new Date(seconds * 1000);
  return el("time", {class: "brain-usage-time", datetime: date.toISOString()}, `${label} ${date.toLocaleString("ja-JP")}`);
}

function usageContent(profile, reading) {
  if (reading === undefined || reading?.loading) return [el("small", {}, "利用枠を確認中…")];
  if (reading === null) return [el("small", {}, "利用枠を取得できませんでした")];
  if (reading.status === "unauthenticated") {
    return [el("small", {}, "未認証（確認時点） · ", timeLabel("最終確認", reading.observed_at))];
  }
  if (profile.id === "local") {
    const counts = Object.entries(counterNames).flatMap(([key, label]) => {
      const value = reading.counters?.[key];
      return value == null ? [] : [`${label} ${number(value)}`];
    });
    return [counts.length ? el("small", {}, `ローカルトークン · ${counts.join(" · ")} · `,
      timeLabel("最終確認", reading.observed_at)) : el("small", {}, "ローカルトークンの記録なし")];
  }
  const windows = Object.entries(reading.windows ?? {});
  if (reading.status === "authenticated" && !windows.length) {
    return [el("small", {}, "ログイン済み（枠情報は未取得） · ", timeLabel("最終確認", reading.observed_at))];
  }
  if (!windows.length) return [el("small", {}, profile.type === "cli"
    ? "枠情報なし（CLI の公開データを未取得）" : "枠情報なし（API の公開データを未取得）")];
  return windows.map(([window, item]) => {
    const remaining = item.remaining_fraction != null ? `残り ${number(item.remaining_fraction * 100)}%`
      : item.used_percent != null ? `残り ${number(Math.max(0, 100 - item.used_percent))}%`
      : item.remaining != null ? `残り ${number(item.remaining)}` : null;
    const parts = [unitNames[window] ?? agyBucketNames[window] ?? window, remaining,
      item.limit != null ? `上限 ${number(item.limit)}` : null].filter(Boolean);
    const reset = item.resets_at != null ? timeLabel("リセット", item.resets_at) : "リセット時刻なし";
    const stale = item.resets_at != null && item.resets_at * 1000 <= Date.now();
    return el("small", {}, `${parts.join(" · ")} · `, reset, " · ",
      timeLabel("最終確認", item.observed_at ?? reading.observed_at), stale ? " · 更新待ち" : null);
  });
}

async function loadBrainUsage(signal, show, attempt = 0) {
  try {
    const readings = await api("/api/brain-usage", {signal});
    if (signal.aborted) return;
    // The Codex cache reads its local session files in the background.
    const loading = Object.values(readings).filter(row => row.loading);
    if (attempt < 2 && loading.length) {
      setTimeout(() => {
        if (!signal.aborted) loadBrainUsage(signal, show, attempt + 1);
      }, 500);
    } else {
      for (const row of loading) row.loading = false;
    }
    show(readings);
  } catch {
    if (!signal.aborted) show(null);
  }
}

function replaceUsage(slot, profile, readings) {
  const reading = readings && (readings[profile.id] ?? {});
  slot.replaceChildren(...usageContent(profile, reading));
}

export function agyQuota(signal) {
  const slot = el("div", {class: "stack"}, el("small", {}, "利用枠を確認中…"));
  api("/api/providers", {signal}).then(({providers}) => {
    if (signal.aborted) return;
    const profile = providers.find(row => row.type === "cli" && row.cli === "agy");
    if (profile) {
      loadBrainUsage(signal, readings => replaceUsage(slot, profile, readings));
    } else {
      slot.replaceChildren(el("small", {}, "Antigravity が設定されていません"));
    }
  }).catch(() => {
    if (!signal.aborted) slot.replaceChildren(el("small", {}, "利用枠を取得できませんでした"));
  });
  return el("section", {class: "stack"}, el("h3", {}, "Antigravity の利用枠"), slot);
}

export function pickerUsage(profiles, signal) {
  const slots = profiles.map(profile => [profile, el("div", {class: "stack"}, usageContent(profile))]);
  loadBrainUsage(signal, readings => {
    for (const [profile, slot] of slots) replaceUsage(slot, profile, readings);
  });
  return el("ul", {class: "list brain-usage-list", "aria-label": "頭脳の利用枠"},
    slots.map(([profile, slot]) => el("li", {class: "stack"}, el("strong", {}, profile.display_name), slot)));
}

function editor(profile, type, save, cancel) {
  const subscription = type === "cli";
  const field = (name, value, required = false, type = "text") =>
    el("input", {name, value: value ?? "", required, type, autocomplete: "off"});
  const id = field("id", profile?.id, true);
  id.pattern = "[a-z][a-z0-9_\\-]{0,63}";
  id.disabled = Boolean(profile);
  const name = field("display_name", profile?.display_name, true);
  const endpoint = field("base_url", profile?.base_url, true, "url");
  const model = field("model", profile?.model, !subscription);
  const cli = choose("CLI", [["codex", "Codex"], ["claude", "Claude Code"], ["agy", "Antigravity"]]);
  cli.value = profile?.cli || "codex";
  const effort = field("effort", profile?.effort);
  const env = field("credential_env", profile?.credential_env);
  const keyFile = field("credential_file", profile?.credential_file);
  const streaming = el("input", {type: "checkbox"});
  streaming.checked = profile?.stream !== false;
  const submit = el("button", {type: "submit", class: "primary"}, "保存");
  const status = el("small", {role: "status"});
  const label = (title, control) => el("label", {class: "stack"}, title, control);
  const options = subscription ? [
    label("CLI", cli), label("モデル ID（任意）", model), label("推論強度（任意）", effort),
  ] : [
    label("API ベース URL", endpoint), label("モデル ID", model), label("API キーの環境変数名", env),
    label("またはキーのファイルパス（0600）", keyFile),
    el("label", {class: "check"}, streaming, "回答をストリーミング"),
  ];
  const form = el("form", {class: "stack provider-form"},
    label("プロファイル ID", id), label("表示名", name), ...options,
    el("div", {class: "actions"}, submit, button("キャンセル", cancel)), status);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const body = {display_name: name.value.trim(), model: model.value.trim() || null};
    Object.assign(body, subscription ? {cli: cli.value, effort: effort.value.trim() || null} : {
      base_url: endpoint.value.trim(), credential_env: env.value.trim() || null,
      credential_file: keyFile.value.trim() || null, stream: streaming.checked,
    });
    if (body.credential_env && body.credential_file) {
      status.textContent = "環境変数名かファイルパスのどちらかを指定してください。";
      return;
    }
    submit.disabled = true;
    try {
      if (!profile) {
        for (const key of Object.keys(body)) if (body[key] === null) delete body[key];
        Object.assign(body, {id: id.value.trim(), type});
      }
      await save(profile, body);
    } catch (error) { status.textContent = error.message; }
    finally { submit.disabled = false; }
  });
  return form;
}

export function brainSettings({signal, changed, usageReaders}) {
  const state = el("div", {class: "stack"});
  const formSlot = el("div");
  const status = el("small", {role: "status"});
  const root = el("section", {class: "stack"}, state, formSlot, status);
  let setting;
  async function load() {
    setting = await api("/api/providers", {signal});
    if (signal.aborted) return;
    const {providers, default_provider_id: defaultId} = setting;
    const defaultChoice = choose("既定の頭脳",
      providers.filter(row => row.available).map(row => [row.id, row.display_name]));
    defaultChoice.value = defaultId;
    defaultChoice.addEventListener("change", async () => {
      defaultChoice.disabled = true;
      try {
        await api("/api/providers", {method: "PATCH", body: {default_provider_id: defaultChoice.value}, signal});
        setting.default_provider_id = defaultChoice.value;
        status.textContent = "既定の頭脳を保存しました。";
        await changed();
      } catch (error) {
        defaultChoice.value = setting.default_provider_id;
        status.textContent = error.message;
      } finally { defaultChoice.disabled = false; }
    });
    const slots = [];
    const refreshUsage = () => loadBrainUsage(signal, readings => {
      for (const [profile, slot] of slots) replaceUsage(slot, profile, readings);
    });
    const agyButtons = [];
    const refreshAgy = async () => {
      for (const control of agyButtons) control.disabled = true;
      status.textContent = "Antigravity の利用枠を確認中…";
      try {
        const reading = await api("/api/brain-usage/agy", {body: {}, signal});
        if (!signal.aborted) {
          for (const [profile, slot] of slots) {
            if (profile.cli === "agy") slot.replaceChildren(...usageContent(profile, reading));
          }
          status.textContent = "";
        }
      } catch (error) {
        if (!signal.aborted) status.textContent = error.details?.error === "agy_usage_unavailable"
          ? "Antigravity の利用枠を取得できませんでした。" : error.message;
      } finally {
        for (const control of agyButtons) control.disabled = false;
      }
    };
    const rows = providers.map(row => {
      const usage = usageReaders.length ? el("div", {class: "stack"}, usageContent(row)) : null;
      if (usage) slots.push([row, usage]);
      const test = button("接続をテスト", async () => {
        test.disabled = true;
        status.textContent = `${row.display_name} に接続中…`;
        try {
          const result = await api(`/api/providers/${row.id}/test`, {body: {}, signal});
          status.textContent = `${row.display_name} に接続できました（${result.latency_ms} ms）。`;
        } catch (error) { status.textContent = errors[error.details?.error] || error.message; }
        finally { test.disabled = false; if (!signal.aborted && slots.length) refreshUsage(); }
      }, {disabled: !row.available});
      const actions = el("div", {class: "actions"}, test);
      const remove = button("削除", () => {
        const cancel = button("キャンセル", () => { actions.replaceChildren(test, editButton, remove); });
        const confirm = button("削除する", async () => {
          confirm.disabled = true;
          try {
            await api(`/api/providers/${row.id}`, {method: "DELETE", signal});
            await load();
            await changed();
            status.textContent = "プロファイルを削除しました。";
          } catch (error) { status.textContent = error.message; }
          finally { confirm.disabled = false; }
        }, {class: "danger"});
        actions.replaceChildren(el("small", {}, "このプロファイルを削除しますか？"), confirm, cancel);
        confirm.focus();
      }, {class: "danger"});
      const editButton = button("編集", () => edit(row));
      if (row.editable) actions.append(editButton);
      if (row.editable && !row.preset) actions.append(remove);
      if (row.type === "cli" && row.cli === "agy" && row.available && usageReaders.includes("agy")) {
        const refresh = button("利用枠を更新", refreshAgy);
        agyButtons.push(refresh);
        actions.append(refresh);
      }
      return el("li", {}, el("strong", {}, row.display_name),
        el("small", {}, [row.id, row.cli, row.model, row.effort, row.base_url].filter(Boolean).join(" · ")),
        usage, actions);
    });
    state.replaceChildren(el("label", {class: "stack"}, "既定の頭脳", defaultChoice),
      el("small", {}, "ローカルモデルがなくても、契約済み CLI の低コストプリセットでチャットを使えます。"),
      el("div", {class: "actions"}, button("API プロファイルを追加", () => edit()),
        button("CLI プロファイルを追加", () => edit(null, "cli"))),
      el("ul", {class: "list"}, rows));
    if (slots.length) refreshUsage();
  }
  function edit(profile, type = profile?.type ?? "api") {
    status.textContent = "";
    formSlot.replaceChildren(editor(profile, type, async (original, body) => {
      const path = original ? `/api/providers/${original.id}` : "/api/providers";
      await api(path, {method: original ? "PATCH" : "POST", body, signal});
      formSlot.replaceChildren();
      await load();
      await changed();
      status.textContent = "プロファイルを保存しました。";
    }, () => formSlot.replaceChildren()));
    formSlot.querySelector("input:enabled")?.focus();
  }
  load().catch(error => { status.textContent = error.message; });
  return root;
}
