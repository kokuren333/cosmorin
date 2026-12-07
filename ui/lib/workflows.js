/* SPDX-License-Identifier: Apache-2.0 */
import {api, newKey} from "./api.js";
import {blockingList, button, choose, el, notice} from "./dom.js";
import {icon} from "./icons.js";

async function imagePng(file) {
  const image = await createImageBitmap(file);
  try {
    const scale = Math.min(1, 1024 / Math.max(image.width, image.height));
    const canvas = el("canvas", {width: Math.round(image.width * scale), height: Math.round(image.height * scale)});
    if (Math.min(canvas.width, canvas.height) < 64) throw new Error("画像は縦横とも64ピクセル以上にしてください。");
    canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
    return await new Promise((resolve, reject) => canvas.toBlob(blob =>
      blob ? resolve(blob) : reject(new Error("PNG に変換できませんでした。")), "image/png"));
  } finally { image.close(); }
}

function imageField(definition, value, {chatId, signal} = {}) {
  const label = definition.label;
  let current = value;
  let upload = false;
  let disabled = false;
  const input = el("input", {type: "file", accept: "image/png,image/jpeg,image/webp"});
  const preview = el("img", {height: 64, alt: label, decoding: "async", class: "workflow-character"});
  const status = el("small", {"aria-live": "polite"});
  const reset = button("既定に戻す", () => {
    current = definition.template_default ?? definition.default;
    draw();
  });
  const wrapper = el("fieldset", {class: "workflow-image"}, el("legend", {}, label), preview,
    el("label", {}, "画像を変更", input), reset, status,
    el("small", {}, "サムネイルの生成時にキャラクター画像を OpenAI に送信します。"));

  function draw() {
    const id = current?.artifact_id ?? (typeof current === "string" ? current : undefined);
    const sha = current?.sha256;
    preview.hidden = !id && !sha;
    if (id || sha) preview.src = id ? `/api/artifacts/${id}/content` : `/api/artifacts/${sha}`;
    else preview.removeAttribute("src");
    input.disabled = reset.disabled = disabled || upload;
    wrapper.dispatchEvent(new Event("input", {bubbles: true}));
  }

  input.addEventListener("change", async () => {
    const file = input.files[0];
    if (!file || upload || disabled) return;
    upload = true;
    status.textContent = "画像を登録しています…";
    draw();
    try {
      const png = await imagePng(file);
      const query = new URLSearchParams({type: definition.artifact_type});
      if (chatId) query.set("chat_id", chatId);
      const result = await api(`/api/uploads?${query}`, {binary: png, signal,
        headers: {"Content-Type": "image/png", "Idempotency-Key": newKey(), "X-Upload-Label": encodeURIComponent(file.name)}});
      current = result.id;
      status.textContent = "画像を登録しました。";
    } catch (error) {
      if (!signal?.aborted) status.textContent = error.message;
    } finally {
      input.value = "";
      upload = false;
      draw();
    }
  });
  draw();
  return {wrapper, read: () => current ?? undefined, busy: () => upload,
    setDisabled(value) {
      disabled = Boolean(value);
      input.disabled = reset.disabled = disabled || upload;
    }};
}

function materialsField(label, value = []) {
  const typed = el("textarea", {rows: 4, placeholder: "資料の文章を貼り付け"});
  const input = el("input", {type: "file", accept: ".md,.txt,text/plain,text/markdown", multiple: true});
  const status = el("small", {"aria-live": "polite"});
  let files = value;
  let reading = false;
  input.addEventListener("change", async () => {
    reading = true;
    files = [];
    try {
      const selected = [...input.files];
      if (selected.length > 19 || selected.some(file => file.size > 32768)) {
        throw new Error("テキストファイルは19件まで、1件32 KiBまでです。");
      }
      files = await Promise.all(selected.map(async file => ({title: file.name, text: await file.text()})));
      if (files.some(file => !file.text.trim())) throw new Error("空のファイルは資料に使えません。");
      input.setCustomValidity("");
      status.textContent = files.map(file => file.title).join("・");
    } catch (error) {
      files = [];
      input.setCustomValidity(error.message);
      status.textContent = error.message;
    } finally {
      reading = false;
      input.dispatchEvent(new Event("input", {bubbles: true}));
    }
  });
  return {
    wrapper: el("fieldset", {}, el("legend", {}, label), typed, input, status),
    busy: () => reading,
    read: () => [...(typed.value.trim() ? [{title: "貼り付けた資料", text: typed.value}] : []), ...files],
  };
}

export function fieldFor(name, definition, value, secret, approval, context) {
  if (definition.type === "materials") return materialsField(definition.label ?? name, value);
  if (definition.upload === "image") return imageField(definition, value, context);
  const label = approval ? "途中で確認する" : definition.label ?? name;
  const attrs = {name, id: `input-${name}`, required: definition.required && !("default" in definition)};
  let control;
  let read;
  if (definition.type === "enum" && definition.value_labels && definition.values.length <= 3) {
    const options = definition.values.map(option => {
      const radio = el("input", {type: "radio", name, value: option, required: attrs.required});
      radio.checked = option === value;
      return radio;
    });
    const wrapper = el("fieldset", {}, el("legend", {}, label),
      options.map(radio => el("label", {class: "check"}, radio, definition.value_labels[radio.value])));
    return {wrapper, read: () => options.find(radio => radio.checked)?.value};
  }
  if (definition.type === "worker") {
    const workers = definition.allowed.filter(worker => !secret || !worker.cloud);
    control = choose(label, []);
    for (const [cloud, title] of [[false, "ローカル"], [true, "クラウド（外部へ送信）"]]) {
      const options = workers.flatMap((worker, index) => Boolean(worker.cloud) === cloud ?
        [el("option", {value: index}, worker.model ? `${worker.model} · ${worker.kind}` : worker.kind)] : []);
      if (options.length) control.append(el("optgroup", {label: title}, options));
    }
    const index = workers.findIndex(worker => worker.kind === value?.kind && worker.model === value?.model);
    if (!workers.length || (index < 0 && !attrs.required && value == null)) {
      control.prepend(el("option", {value: ""}, workers.length ? "選択してください" : "利用できるローカルモデルなし"));
    }
    control.value = index < 0 ? (workers.length && (attrs.required || value != null) ? "0" : "") : String(index);
    control.disabled = !workers.length;
    read = () => {
      if (control.value === "") return undefined;
      const {kind, model} = workers[Number(control.value)];
      return {kind, model};
    };
  } else if (definition.type === "enum" || (definition.type === "int" && definition.values)) {
    control = choose(label, [["", "選択してください"], ...definition.values.map((option, index) => [index, definition.value_labels?.[option] ?? option])]);
    const index = definition.values.indexOf(value);
    control.value = index < 0 ? "" : String(index);
    read = () => control.value === "" ? undefined : definition.values[Number(control.value)];
  } else if (definition.type === "bool") {
    control = el("input", {type: "checkbox"});
    control.checked = value === true;
    delete attrs.required;
    read = () => control.checked;
  } else if (definition.type === "int") {
    control = el("input", {type: "number", step: 1, min: definition.min, max: definition.max});
    control.value = value ?? "";
    read = () => control.value === "" ? undefined : control.valueAsNumber;
  } else if (definition.type === "artifact") {
    control = el("input", {type: "text", pattern: "art_[a-f0-9]{32}|[a-f0-9]{64}", placeholder: "成果物 ID または SHA-256", spellcheck: "false"});
    control.value = value?.artifact_id ?? value?.sha256 ?? (typeof value === "string" ? value : "");
    read = () => control.value ? (control.value.startsWith("art_") ? control.value
      : {type: definition.artifact_type, sha256: control.value}) : undefined;
  } else {
    control = definition.pattern
      ? el("input", {type: "text", pattern: definition.pattern})
      : el("textarea", {rows: 2});
    control.value = value ?? "";
    if (definition.max_length) {
      const validateLength = () => control.setCustomValidity(
        Array.from(control.value).length > definition.max_length ? `${definition.max_length} 文字まで入力できます。` : "");
      control.addEventListener("input", validateLength);
      validateLength();
    }
    read = () => control.value || ("default" in definition ? "" : undefined);
  }
  for (const [key, attr] of Object.entries(attrs)) {
    if (attr) control.setAttribute(key, attr === true ? "" : attr);
  }
  const wrapper = el("label", {class: definition.type === "bool" ? "check" : null},
    definition.type === "bool" ? [control, label] : [label, control]);
  return {wrapper, read, setValue: definition.type === "bool" ? current => { control.checked = current === true; } : undefined};
}

function showNotes(notes) {
  return notes.map(note => {
    const [code, node] = note.split(":");
    return el("small", {}, code === "escalate_disabled" ? `${node} のクラウドへの格上げは無効です。` : note);
  });
}

const optionalGate = (template, name) => template.approval_toggles?.some(toggle => toggle.input === name);

export function primaryInput(template) {
  const name = template.primary_input;
  return name && template.inputs[name]?.type === "text" ? [name, template.inputs[name]] : undefined;
}

export function draftInputs(template, text, secret, refs = []) {
  const primary = primaryInput(template)?.[0];
  return Object.fromEntries(Object.entries(template.inputs).flatMap(([name, spec]) => {
    if (name === primary && text) return [[name, text]];
    if (optionalGate(template, name) && !spec.remember) return [[name, false]];
    if (spec.type === "artifact") {
      const matching = refs.filter(ref => ref.type === "artifact" && ref.sublabel === spec.artifact_type);
      if (matching.length === 1) return [[name, matching[0].id]];
    }
    if (spec.type === "worker" && secret) {
      const worker = spec.allowed.find(worker => !worker.cloud);
      return worker ? [[name, {kind: worker.kind, model: worker.model}]] : [];
    }
    return "default" in spec ? [[name, spec.default]] : [];
  }));
}

export const askInputs = template => Object.entries(template.inputs).filter(([, spec]) => spec.ask);

export function lengthRequest(template, text) {
  const spec = template.inputs.length_chars;
  if (template.id !== "research-article-ja" || !spec?.ask || !text) return {};
  const match = /([1-9])\s*万\s*(?:字|文字)|([0-9]{1,2},[0-9]{3}|(?<![0-9,])[0-9]{3,5})\s*(?:字|文字)/.exec(text);
  if (!match) return {};
  const requested = match[1] ? Number(match[1]) * 10000 : Number(match[2].replace(",", ""));
  const value = Math.min(spec.max, Math.max(spec.min, requested));
  const above = value === spec.max && /^\s*超え/.test(text.slice(match.index + match[0].length));
  return {value, note: value === requested && !above ? undefined : `${value === spec.max ? "上限" : "下限"}の ${value} 字に合わせました`};
}

const defaultsPath = id => `/api/workflow-defaults/${encodeURIComponent(id)}`;
export const saveWorkflowDefaults = (id, values, signal) =>
  api(defaultsPath(id), {method: "PUT", body: {values}, signal});

function rememberedInputs(template, inputs) {
  return Object.fromEntries(Object.entries(inputs).filter(([name]) => template.inputs[name].remember));
}

export function workflowDefaultsForm({template, changed, report, signal}) {
  const fields = Object.entries(template.inputs).filter(([, spec]) => spec.remember)
    .map(([name, spec]) => [name, fieldFor(name, spec, spec.default, false, false, {signal})]);
  if (!fields.length) return el("p", {}, "有効な記事ワークフローに保存できる設定はありません。");
  const save = el("button", {type: "submit", class: "primary"}, "保存");
  const reset = button("すべて既定に戻す", () => update(() => api(defaultsPath(template.id), {method: "DELETE", signal})));
  const form = el("form", {class: "fields"}, fields.map(([, field]) => field.wrapper),
    el("div", {class: "actions"}, save, reset));
  async function update(action) {
    save.disabled = reset.disabled = true;
    try {
      await action();
      await changed();
    } catch (error) {
      if (!signal?.aborted) report(error);
    } finally {
      save.disabled = reset.disabled = false;
    }
  }
  form.addEventListener("input", () => { save.disabled = fields.some(([, field]) => field.busy?.()); });
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (save.disabled) return;
    const values = Object.fromEntries(fields.map(([name, field]) => [name, field.read()])
      .filter(([, value]) => value !== undefined));
    update(() => saveWorkflowDefaults(template.id, values, signal));
  });
  return form;
}

export function missingInputs(template, values) {
  return Object.entries(template.inputs).filter(([name, spec]) => spec.required && !Object.hasOwn(values, name));
}

export const workflowPayload = (template, mode, inputs) => ({
  template: template.id, mode, inputs,
  ...(template.version != null ? {version: template.version} : {}),
});
export const validateWorkflow = (body, signal, chatId) => api("/api/runs/validate", {
  body: chatId ? {...body, origin: {chat_id: chatId}} : body,
  signal,
});

export function templateSummary(template) {
  const names = Object.entries(template.inputs).filter(([, spec]) => spec.required).map(([name, spec]) => spec.label ?? name);
  for (const [name, spec] of askInputs(template)) {
    if (spec.default == null) continue;
    const label = spec.label ?? name;
    if (name === "length_chars") names.push(`${spec.default.toLocaleString("ja-JP")}字（変更可）`);
    else if (spec.upload === "image") names.push(`${label}（変更可）`);
    else if (spec.type === "bool") names.push(`${label} ${spec.default ? "オン" : "オフ"}`);
    else names.push(`${label} ${spec.value_labels?.[spec.default] ?? spec.default}`);
  }
  const optional = template.approval_toggles?.length;
  return [names.length ? `入力: ${names.join("・")}` : "入力なし",
    optional ? `任意の確認: ${optional} 回` : null].filter(Boolean).join(" · ");
}

export function blockedReason(template) {
  return [...new Set(template.blocking.map(({node_id, kind}) => `${node_id}（${kind === "codex-search" ? "Luna の Web 調査" : "クラウドが必要"}）`))].join(" · ");
}

export function parameterForm({template, mode, values, lengthNote, validation, signal, start, cancel, defaultsChanged, report, chatId}) {
  const missing = new Set(missingInputs(template, values).map(([name]) => name));
  const fields = Object.entries(template.inputs).map(([name, spec]) =>
    [name, fieldFor(name, spec, values[name], mode === "secret", optionalGate(template, name), {chatId, signal})]);
  const asks = askInputs(template);
  const required = fields.filter(([name]) => missing.has(name) || asks.length && template.primary_input === name);
  const optional = fields.filter(([name]) => !template.inputs[name].ask && !required.some(([key]) => key === name));
  const askedFields = fields.filter(([name]) => template.inputs[name].ask && !required.some(([key]) => key === name));
  const remember = defaultsChanged && Object.values(template.inputs).some(spec => spec.remember)
    ? el("input", {type: "checkbox"}) : null;
  const feedback = el("div", {class: "stack", "aria-live": "polite"});
  const egress = el("small");
  const submit = el("button", {class: "primary", disabled: true}, "実行");
  const dismiss = button("キャンセル", cancel);
  const status = el("small", {}, asks.length ? "入力を確認してください" : "入力が必要です");
  const form = el("form", {class: "workflow-card stack", "data-parameter-form": true},
    el("header", {class: "card-header"}, icon("bolt", 18), el("h3", {}, template.title), status),
    el("div", {class: "fields", "data-required-fields": true}, required.map(([, field]) => field.wrapper)),
    askedFields.length ? el("div", {class: "fields"}, el("h4", {}, "記事の設定"),
      askedFields.flatMap(([name, field]) => name === "length_chars" && lengthNote
        ? [field.wrapper, el("small", {}, lengthNote)] : [field.wrapper])) : null,
    optional.length ? el("details", {}, el("summary", {}, `${asks.length ? "詳細" : "オプション"}（${optional.length}）`),
      el("div", {class: "fields"}, optional.map(([, field]) => field.wrapper))) : null,
    remember ? el("label", {class: "check"}, remember, "この設定を次回からの既定にする") : null,
    mode === "normal" ? egress : null, feedback, el("div", {class: "actions end"}, dismiss, submit));
  let timer;
  let revision = 0;
  let pending = false;
  const order = new Set(Object.values(template.configurations ?? {}).flatMap(tier => Object.keys(tier.module_defaults)));
  const edited = new Set();
  const selection = name => fields.find(([key]) => key === name)?.[1];
  const selectedTier = () => {
    const value = selection("configuration")?.read();
    return value === "auto" ? (mode === "secret" ? "basic" : "recommended") : value;
  };
  const inputs = () => Object.fromEntries(fields.map(([name, field]) => [name, field.read()])
    .filter(([name, value]) => value !== undefined && (!template.configurations
      || !(selectedTier() === "basic" ? name === "writer" : name === "brain")
      && (!order.has(name) || edited.has(name) || template.inputs[name].remembered))));
  for (const [name, field] of fields) {
    if (order.has(name)) field.wrapper.addEventListener("input", () => edited.add(name));
  }
  function renderValidation(result, error) {
    const blockers = result?.blocking ?? error?.details?.blocking ?? [];
    feedback.replaceChildren(...[error ? notice(error.message, true) : null,
      blockers.length ? blockingList(blockers) : null, ...showNotes(result?.notes ?? [])].filter(Boolean));
  }
  function check() {
    clearTimeout(timer);
    const current = ++revision;
    submit.disabled = true;
    const selected = inputs();
    if (template.configurations) {
      const tier = selectedTier();
      for (const name of order) {
        if (!edited.has(name) && !template.inputs[name].remembered) {
          selection(name).setValue?.(template.configurations[tier]?.module_defaults[name] ?? template.inputs[name].default);
        }
      }
      selection("writer").wrapper.hidden = tier === "basic";
      selection("brain").wrapper.hidden = tier !== "basic";
    }
    const outbound = Object.entries(template.inputs).flatMap(([name, spec]) => spec.type === "worker"
      && spec.allowed.some(worker => worker.cloud && worker.kind === selected[name]?.kind && worker.model === selected[name]?.model)
      ? [`${spec.label ?? name}（${selected[name].model ?? selected[name].kind}）`] : []);
    egress.textContent = outbound.length ? `外部への送信を伴う選択: ${outbound.join("・")}` : "";
    for (const [, field] of fields) field.setDisabled?.(selection("thumbnail")?.read() === false);
    if (pending || fields.some(([, field]) => field.busy?.()) || !form.checkValidity()) return;
    timer = setTimeout(async () => {
      try {
        const result = await validateWorkflow(workflowPayload(template, mode, inputs()), signal, chatId);
        if (signal.aborted || current !== revision || !form.isConnected) return;
        renderValidation(result);
        submit.disabled = !result.ok;
      } catch (error) {
        if (!signal.aborted && current === revision) renderValidation(null, error);
      }
    }, 250);
  }
  form.addEventListener("input", check);
  if (asks.length) form.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.isComposing || event.altKey || event.shiftKey ||
        (!event.ctrlKey && event.target.matches("button, select, textarea, input[type=file]"))) return;
    event.preventDefault();
    if (!submit.disabled) form.requestSubmit(submit);
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (pending || submit.disabled) return;
    pending = true;
    submit.disabled = dismiss.disabled = true;
    status.textContent = "起動中…";
    try {
      const values = inputs();
      if (remember?.checked) {
        try {
          await saveWorkflowDefaults(template.id, rememberedInputs(template, values), signal);
          await defaultsChanged();
        } catch (error) { if (!signal.aborted) report(error); }
      }
      if (!signal.aborted) await start(values);
    }
    catch (error) {
      if (!signal.aborted) renderValidation(null, error);
    } finally {
      pending = false;
      dismiss.disabled = false;
      submit.disabled = false;
      status.textContent = "入力を確認してください";
    }
  });
  signal.addEventListener("abort", () => clearTimeout(timer), {once: true});
  if (validation) renderValidation(validation);
  check();
  return form;
}
