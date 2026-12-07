/* SPDX-License-Identifier: Apache-2.0 */
export class ApiError extends Error {
  constructor(status, details) {
    const names = {
      invalid_image: "PNG 画像は8 MiB以下、縦横64〜4,096ピクセルです。",
      invalid_token: "アクセストークンを確認してください。",
      authentication_required: "ログインしてください。",
      auth_required: "ログインしてください。",
      idempotency_conflict: "送信内容が前回の操作と一致しません。",
      secret_mode_infeasible: "この入力ではシークレットで起動できません。",
      secret_artifact_export_refused: "シークレットの成果物は書き出せません。",
      production_storage_unavailable: "制作ストレージを利用できません。",
      artifact_not_exported: "先に成果物を書き出してください。",
      turn_in_progress: "回答を処理中です。",
      provider_in_use: "既定の頭脳またはチャットで使用中のプロファイルです。",
      provider_unavailable: "選択した頭脳に接続できません。",
      provider_credential_unavailable: "設定した API キーを読み取れません。",
      provider_key_file_permissions: "API キーファイルは実行ユーザーが所有する 0600 の通常ファイルを指定してください。",
      secret_requires_local_provider: "シークレットではローカルの頭脳を選んでください。",
      private_chat_requires_local_provider: "非公開の資料があるチャットではローカルの頭脳を選んでください。",
      engine_power_in_progress: "別の端末がエンジンを操作中です。",
      engine_power_profile_changed: "ローカルエンジンのプロファイルが変わりました。",
      engine_power_owner_setup: "エンジン操作には管理者による初回設定が必要です。",
      engine_power_state_changed: "エンジンの状態が変わりました。表示を確認してください。",
      engine_power_confirmation_required: "実行中の処理があります。停止を確認してください。",
      engine_power_engine_busy: "エンジンの評価が実行中です。終了後に操作してください。",
      engine_power_failed: "エンジンを操作できませんでした。GPU や他のサービスの状態を確認してください。",
      engine_power_command_failed: "エンジン操作コマンドが失敗しました。設定と推論サーバーのログを確認してください。",
      engine_power_unverified: "制限時間内にエンジンの状態変更を確認できませんでした。",
      regenerate_not_last: "最後の回答だけ再生成できます。",
      regenerate_failed_turn: "失敗したターンは再送信してください。",
    };
    super(details.message ?? names[details.error] ?? details.error ?? `HTTP ${status}`);
    this.status = status;
    this.details = details;
  }
}

let authRequired = () => {};
export const onAuthRequired = handler => { authRequired = handler; };

export async function request(path, {body, binary, headers, ...options} = {}) {
  const response = await fetch(path, {
    method: body === undefined && binary === undefined ? "GET" : "POST",
    ...options,
    headers: binary !== undefined ? {"Content-Type": "application/octet-stream", ...headers}
      : body === undefined ? headers : {"Content-Type": "application/json", ...headers},
    body: body === undefined ? binary : JSON.stringify(body),
    cache: "no-store",
  });
  if (!response.ok) {
    const details = await response.json().catch(() => ({}));
    if (response.status === 401 && path !== "/api/login") authRequired();
    throw new ApiError(response.status, details);
  }
  return response;
}

export async function api(path, options) {
  const response = await request(path, options);
  if (response.status !== 204) return response.json();
}

export function newKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

export async function readEvents(response, receive) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) return;
      buffer += value;
      while (true) {
        const separator = /\r?\n\r?\n/.exec(buffer);
        if (!separator) break;
        const fields = {};
        for (const line of buffer.slice(0, separator.index).split(/\r?\n/)) {
          const colon = line.indexOf(":");
          if (colon <= 0) continue;
          const name = line.slice(0, colon);
          const value = line.slice(colon + 1).replace(/^ /, "");
          fields[name] = name === "data" && fields.data !== undefined ? `${fields.data}\n${value}` : value;
        }
        buffer = buffer.slice(separator.index + separator[0].length);
        if (fields.data !== undefined) receive(fields.event, JSON.parse(fields.data), fields.id);
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function follow(path, {signal, cursor = "", receive, finished, onRetry = () => {}}) {
  if (signal.aborted) return;
  do {
    try {
      const response = await request(path, {signal, headers: cursor ? {"Last-Event-ID": cursor} : {}});
      await readEvents(response, (type, data, id) => {
        receive(type, data, id);
        if (id) cursor = id;
      });
      if (finished() || signal.aborted) return;
      onRetry();
    } catch (error) {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.status < 500) throw error;
      onRetry();
    }
    await new Promise(resolve => setTimeout(resolve, 800));
  } while (!signal.aborted && !finished());
}
