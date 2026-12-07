# セットアップ

Cosmorin を自分のコンピューターに入れて、最初のチャットをするまでの手順です。
初めての方は、上から順に進めてください。

- [1. 先に知っておくこと](#1-先に知っておくこと)
- [2. Docker で入れる（おすすめ）](#2-docker-で入れるおすすめ)
- [3. Linux に直接入れる](#3-linux-に直接入れる)
- [4. 初回の頭脳の設定](#4-初回の頭脳の設定)
- [5. 診断コマンド `orch doctor`](#5-診断コマンド-orch-doctor)
- [6. うまくいかないとき](#6-うまくいかないとき)

---

## 1. 先に知っておくこと

### Cosmorin は「自分の機材で動く」アプリです

Cosmorin は、あなたのコンピューター（自宅のサーバーや PC）で動く Web アプリです。
画面はブラウザで開きます。ホストに公開するポートはループバック（`127.0.0.1`）だけです。
外のネットワークには直接公開しません。スマートフォンから使う方法は
[remote-access.md](remote-access.md) にあります。

### 「頭脳」が 1 つ以上必要です

Cosmorin 自身は文章を作りません。回答や記事を作るのは、あなたが用意した **頭脳**（AI モデル）です。
頭脳には次の 3 種類があり、どれか 1 つあれば始められます。GPU は必須ではありません。

| 種類 | 例 | 必要なもの |
|---|---|---|
| CLI 型 | Claude Code、Codex、Antigravity | その CLI を入れて、**あなた本人のアカウントでログイン**しておくこと |
| API 型 | Anthropic API、OpenAI API、その他 OpenAI 互換の API | API キー |
| ローカル | 自分の機材で動かす推論サーバー（OpenAI 互換） | 推論サーバーと、それを動かせる機材 |

詳しい違いは [brains.md](brains.md) を見てください。

### 対応している環境

| 環境 | 入れ方 |
|---|---|
| Linux | Docker とネイティブのどちらでも WASI の補助プログラムを使えます |
| Windows | WSL2 の中の Linux に入れるか、Docker Desktop（WSL2 バックエンド）を使います。Windows に直接入れる版はありません |
| macOS | Docker とネイティブのどちらでも WASI の補助プログラムを使えます |

---

## 2. Docker で入れる（おすすめ）

Docker（Linux の Docker Engine か、Docker Desktop）と、Docker Compose v2 が入っていることが前提です。

Ubuntu のパッケージで入れる場合は、`docker.io` と `docker-compose-v2` をインストールします。

```sh
sudo apt update
sudo apt install docker.io docker-compose-v2
docker compose version
```

### 2.1 起動まで

```sh
# このリポジトリをダウンロードまたは clone し、そのルートで実行
(umask 077; cp -n config/orch.toml config/local.toml)
```

次に、ログイン用のトークン（合言葉）を作ります。

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

表示された文字列を、`config/local.toml` の `[auth]` の `token` に書きます。

```toml
[auth]
token = "…"   # … を、いま表示された文字列に置き換える
```

そして起動します。

```sh
export COSMORIN_UID="$(id -u)" COSMORIN_GID="$(id -g)"
docker compose up --build -d
```

### 2.2 最初のチャット

1. ブラウザで `http://127.0.0.1:8000/` を開きます。
2. ログイン画面で、さきほどのトークンを入れます。
3. 画面左上の「新しいチャット」から、何か話しかけてみてください。

まだ頭脳を設定していない場合は、回答の代わりにエラーが出ます。[4. 初回の頭脳の設定](#4-初回の頭脳の設定) に進んでください。

### 2.3 Docker 版で知っておくこと

- **固定版 Wasmtime と WASI 資産は Docker イメージに同梱されています。** 同梱のブログ記事ワークフローで使う補助プログラムの準備状況は、コンテナ内の `orch doctor` で `exec.l1` を確認してください。
- **ポートは `127.0.0.1` にだけ出します。** 同じ LAN の他の機器からは見えません。スマートフォンから使うときは [remote-access.md](remote-access.md) の Tailscale の方法を使ってください。ポートを `0.0.0.0` に出す設定に変えないでください。
- **データはボリュームに保存されます。** `docker compose down` でコンテナを消しても、チャットの履歴や成果物は残ります。
- **CLI のログインはホストで行います。** 対応する [Docker オーバーレイ](docker.md#use-your-cli-login) を指定して起動し、CLI の認証ファイルを読み取り専用で共有します。
- 停止は `docker compose stop`、ログの確認は `docker compose logs -f` です。

---

## 3. Linux に直接入れる

Docker を使わない方法です。Linux（WSL2 を含む）で使えます。

### 3.1 必要なもの

| もの | 用途 |
|---|---|
| Python 3.11 以上 | Cosmorin 本体 |
| `git` | 入手 |
| Wasmtime と同梱の WASI 資産 | ワークフローの補助プログラムを隔離して実行する |

Debian / Ubuntu 系なら、次で揃います。

```sh
sudo apt install python3 python3-venv git
```

### 3.2 起動まで

ホストに直接入れる場合は、固定版 Wasmtime をインストールし、同梱の WASI 資産を展開して検証します。

```sh
# このリポジトリをダウンロードまたは clone し、そのルートで実行
python3 -m venv .venv
. .venv/bin/activate
pip install "PyYAML>=6,<7"
pip install --require-hashes -r third_party/wasm/requirements.txt
python3 -I scripts/fetch_wasi_runtime.py
python3 -I scripts/fetch_wasi_runtime.py --verify
(umask 077; cp -n config/orch.toml config/local.toml)
```

`config/local.toml` を開いて、2 か所を直します。

1. `[auth]` の `token` に、トークンを書きます（作り方は [2.1](#21-起動まで) と同じです）。
2. `[server]` の `port` を、使うポート番号にします（例: `8000`）。初期値の `0` のままだと、起動のたびに空いている番号が選ばれます。スマートフォンから使う予定があるなら、番号を決めておいてください。

```toml
[server]
host = "127.0.0.1"   # ここは変えられません
port = 8000
```

起動します。

```sh
./orchd --profile public --config config/local.toml
```

`orchd listening on 127.0.0.1:8000` と表示されたら、ブラウザで `http://127.0.0.1:8000/` を開き、トークンでログインします。

チャットの履歴などのデータは、設定ファイルから見て `../data`（つまり `cosmorin/data/`）に保存されます。場所は `[paths]` の `data` で変えられます。

### 3.3 常駐させる（任意）

ログアウトしても動かし続けたいときは、systemd のユーザーのユニットにします。
`~/.config/systemd/user/cosmorin.service` を作ります（`<cosmorin の場所>` は、clone したディレクトリの絶対パスに置き換えます）。

```ini
[Unit]
Description=Cosmorin

[Service]
WorkingDirectory=<cosmorin の場所>
ExecStart=<cosmorin の場所>/.venv/bin/python <cosmorin の場所>/orchd --profile public --config <cosmorin の場所>/config/local.toml
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now cosmorin.service
loginctl enable-linger "$USER"   # ログアウト中も動かす場合
```

状態とログは `systemctl --user status cosmorin.service` と `journalctl --user -u cosmorin.service -f` で見られます。

---

## 4. 初回の頭脳の設定

頭脳の設定は、画面の **設定 → 頭脳** で行います。設定は `config/local.toml` の `[providers]` に保存されます。

### 4.1 入っている CLI は自動で見つかります

Cosmorin は起動のたびに、次の CLI が入っているかを調べます。

| CLI | 自動で用意されるプリセット |
|---|---|
| Claude Code（`claude`） | Claude Code · Haiku |
| Codex（`codex`） | Codex · Luna |
| Antigravity（`agy`） | Antigravity · Hydrogen |

見つかった CLI は、設定 → 頭脳 の一覧に出ます。既定の頭脳が「自動」（`cli:auto`）のときは、見つかった CLI のうち上の表の順で最初のものが既定になります。どれも見つからなければ、ローカルの頭脳が既定になります。

注意:

- CLI を探す場所は `config/local.toml` の `[adapter_env]` の `path` です。初期値は `~/.local/bin:/usr/local/bin:/usr/bin:/bin` です。nvm などで別の場所に入れた CLI は、その場所を `path` に足さないと見つかりません。
- 「見つかった」は「入っている」という意味だけです。ログインが済んでいるかは、公式 CLI でログインし、設定 → 頭脳から接続をテストします。`orch doctor` は一部 CLI のログイン状態も確認します（[5](#5-診断コマンド-orch-doctor)）。
- 一覧には、プリセットを出すための低コストのモデルが入っています。モデルや推論の強さを変えたいときは「CLI プロファイルを追加」で自分のプロファイルを作ります。

### 4.2 CLI 型の頭脳を使えるようにする

CLI 型の頭脳は、**その CLI の公式の版を、あなた本人のログインのまま**呼び出します。Cosmorin は CLI のログイン情報を読んだり、複写したり、別の用途に使ったりしません。そのため、ログインはあなた自身が、Cosmorin が動くコンピューターの上で行います。

1. 各社の公式の手順で CLI を入れます。
2. Cosmorin が動くコンピューターで、Cosmorin と同じユーザーのまま、CLI にログインします。
   - Codex: `codex login`（ブラウザのない機材では `codex login --device-auth`）
   - Claude Code: `claude` を起動して、画面の案内に従ってログイン
   - Antigravity: `agy` を起動して、画面の案内に従ってログイン
   - Docker 版でもログインはホストで行います。その後、対応するオーバーレイでコンテナを起動します。 [Docker の CLI 設定](docker.md#use-your-cli-login)
3. 設定 → 頭脳 で、その頭脳の「接続をテスト」を押します。「接続できました」と出れば使えます。

サーバーが離れた場所にあるときは、SSH でつないでログインします（[remote-access.md の SSH の節](remote-access.md#4-ssh-の基本)）。

各社の利用規約は、各自で確認して守ってください。Cosmorin の考え方は [brains.md の「CLI 型と本人のログイン」](brains.md#5-cli-型と本人のログイン) にあります。

### 4.3 API キーを登録する

設定 → 頭脳 →「API プロファイルを追加」で、次を入れます。

| 項目 | 内容 |
|---|---|
| プロファイル ID | 英小文字で始まる短い名前（例: `anthropic-sonnet`） |
| 表示名 | 画面に出る名前 |
| API ベース URL | 例: `https://api.openai.com/v1`。OpenAI 互換の `/chat/completions` を持つ URL |
| モデル ID | 例: その API のモデル名 |
| API キーの環境変数名 | 例: `OPENAI_API_KEY`。Cosmorin を起動するときに、この環境変数にキーを入れておく |
| またはキーのファイルパス | キーだけを書いたファイル。**権限は `0600`、持ち主は Cosmorin を動かすユーザー**。相対パスは設定ファイルのあるディレクトリから数える |
| 回答をストリーミング | 回答を少しずつ表示するか。API が対応していなければ自動で外す |

キーは、環境変数かファイルのどちらか一方で渡します。キー本体は `config/local.toml` に書きません。Docker では、読み取り権限を絞ったキーファイルをマウント済みの `config/` に置くか、利用者の Compose 設定でその環境変数名を明示的にコンテナへ渡します。ホストのシェルにエクスポートしただけではコンテナに届きません。

キーのファイルの作り方の例:

```sh
cd cosmorin/config
umask 077
printf '%s' 'ここにキーを貼る' > openai.key
chmod 600 openai.key
```

この場合、「キーのファイルパス」には `openai.key` と入れます。保存したら「接続をテスト」で確かめます。

### 4.4 ローカルの頭脳（OpenAI 互換の推論サーバー）

自分の機材で推論サーバーを動かしている場合は、`config/local.toml` の `[server]` で指定します。

```toml
[server]
strata_url = "http://127.0.0.1:8080/v1"   # 推論サーバーの URL（このコンピューターの中だけ）
strata_model = "local"                     # 推論サーバーに渡すモデル名
```

- 推論サーバーは OpenAI 互換の `/v1/chat/completions` を持つものなら使えます（llama.cpp の `llama-server` など）。
- ネイティブ起動では `127.0.0.1` を指定します。Docker ではホストで動くモデルに `host.docker.internal` を使えます。 [Docker のホストモデル設定](docker.md#use-a-local-model-running-on-the-host)
- トップバーからエンジンの電源を操作する場合は、所有者の `config/local.toml` に `[engine_power]` を設定します。 [設定例](brains.md#8-ローカルエンジンの電源操作)
- 画面に出すモデル名は `[ui]` の `model_label` で変えられます。
- **シークレットモード**（[secret-mode.md](secret-mode.md)）で使える頭脳は、ここで設定したローカルの頭脳だけです。

設定を変えたら Cosmorin を再起動します。

### 4.5 既定の頭脳を決める

設定 → 頭脳 の「既定の頭脳」で、新しいチャットが使う頭脳を選びます。チャットごとに別の頭脳を選ぶこともできます（[brains.md](brains.md#3-チャットごとに頭脳を変える)）。

---

## 5. 診断コマンド `orch doctor`

「動かない」「どこまで準備できているか分からない」ときに、環境と設定をまとめて調べるコマンドです。

```sh
# Linux に直接入れた場合
./orch --profile public --config config/local.toml doctor

# Docker 版
docker compose exec cosmorin orch doctor
```

`orch doctor` は、設定と環境を読んで調べるだけです。設定を書き換えたり、何かをインストールしたりはしません。

### 5.1 調べること

| 区分 | 内容 |
|---|---|
| 環境（経路） | どの環境で動いているか: `linux`、`wsl2`、`docker`、`macos-native` |
| 設定 | 設定ファイルが読めるか、トークンが入っているか、待ち受けのポート |
| データ | データの置き場所に書き込めるか |
| 頭脳 | 頭脳ごとに: CLI が見つかるか・バージョン照会・確認できる範囲でのログイン状態（CLI 型。Antigravity のログイン状態は接続テストで確認）、キーの環境変数やファイルが読めるか・ファイルの権限が `0600` か（API 型）、推論サーバーに届くか（ローカル） |
| 能力 | ワークフローが必要とする能力ごとの状態（下の表） |
| ワークフロー | 同梱のブログ記事ワークフローが、どの実行構成（ベーシック／推奨／上級）なら今すぐ動くか |

能力の一覧:

| 能力 | 意味 | 満たす条件 |
|---|---|---|
| `llm.cloud` | クラウドの頭脳で文章を作れる | 執筆に使う頭脳（既定は Claude Code）が使える |
| `llm.local` | ローカルの頭脳で文章を作れる | [4.4](#44-ローカルの頭脳openai-互換の推論サーバー) の推論サーバーに届く |
| `web.search` | Web を検索できる | Codex CLI が入っていてログイン済み |
| `image.generate` | 画像を作れる | 画像の生成に使える CLI（Codex）がある |
| `exec.l1` | 補助プログラムを隔離して動かせる（L1） | 固定版 Wasmtime、資産の SHA-256、試験用プログラムの起動、AOT キャッシュを確認 |

### 5.2 結果の読み方

各項目は、次の 4 つの状態のどれかで出ます。

| 状態 | 画面の表示 | 意味 | すること |
|---|---|---|---|
| `ok` | （なし） | 使える | なし |
| `needs_setup` | 準備が必要 | この環境で準備すれば使える | 表示される「準備」の手順に従う |
| `unavailable_here` | この環境では使えない | この配布の形では使えない | 表示される別の環境（例: Docker 版）を使う |
| `optional_missing` | 一部の機能なし | 任意の機能が足りないだけ | 必要なければそのままでよい |

状態が `ok` でない項目には、**理由**（理由コードつき）と**代わりの道**が一緒に出ます。代わりの道には次の種類があります。

| 種類 | 例 |
|---|---|
| 準備（setup） | 「CLI を入れて本人でログインする」「WASI の資産を検証する」 |
| 頭脳の切替え（brain） | 「執筆の頭脳を Codex に切り替える」 |
| 構成の切替え（configuration） | 「ベーシックなら今すぐ使えます」 |
| 調査の方式（research_mode） | 「自分の資料を使う方式に切り替える」 |

Cosmorin は「隔離をやめて動かす」「制限を緩める」という代わりの道を出しません。そういう設定もありません。

よく出る理由コード:

| 理由コード | 意味 | 直し方 |
|---|---|---|
| `E_CAP_WRITER_NOT_READY` | 執筆の頭脳の CLI がない、またはログインしていない | [4.2](#42-cli-型の頭脳を使えるようにする)。または執筆の頭脳を切り替える（[brains.md](brains.md)） |
| `E_CAP_LLM_LOCAL_MISSING` | ローカルの頭脳が未設定か、推論サーバーに届かない | [4.4](#44-ローカルの頭脳openai-互換の推論サーバー) |
| `E_CAP_L1_PROBE_FAILED` | WASI の試験に失敗した | ホストに直接入れた場合は [3.2](#32-起動まで) の手順で固定版 Wasmtime と WASI 資産を確認する。Docker 版は `docker compose exec cosmorin orch doctor` の `exec.l1` に出る詳細を確認する |
| `E_RESEARCH_NO_WEB` | 「Web で調べる」を選んだが、選んだ頭脳では検索できない | 資料の方式にする、推奨の構成にする、Codex CLI を用意する（[workflows/blog-article.md](workflows/blog-article.md)） |
| `E_RESEARCH_NEEDS_MATERIALS` | 資料の方式なのに資料が 0 件 | 資料を添える（[workflows/blog-article.md](workflows/blog-article.md)） |
| `E_ROUTE_UNSUPPORTED_OS` | Windows に直接、または WSL1 で起動した | WSL2 か Docker Desktop を使う |

ワークフローの欄は、構成ごとに出ます。たとえば「ベーシック: ok／推奨: 準備が必要」なら、ベーシックで今すぐ記事を作れます。推奨を使うには、表示された準備（例: Codex CLI のログイン）をします。

---

## 6. うまくいかないとき

| 症状 | 確かめること |
|---|---|
| 起動しない（`auth.token is required`） | `[auth]` の `token` が空です |
| 起動しない（`server.host: expected 127.0.0.1`） | `[server]` の `host` は `127.0.0.1` 以外にできません |
| ログインできない | トークンの前後に空白や改行が入っていないか |
| 回答の代わりに `local_unavailable` | 既定の頭脳がローカルなのに、推論サーバーに届きません。CLI か API の頭脳を設定するか、推論サーバーを起動します |
| `cli_authentication_required` | その CLI にログインしていません（[4.2](#42-cli-型の頭脳を使えるようにする)） |
| `provider_credential_unavailable` | API キーの環境変数が空、またはキーのファイルが読めません |
| `provider_key_file_permissions` | キーのファイルの権限が `0600` でないか、持ち主が違います |
| CLI が一覧に出ない | `[adapter_env]` の `path` に CLI の場所が入っているか |

それでも分からないときは、`orch doctor` の結果を添えて issue を立ててください。結果にトークンや API キーは含まれませんが、貼る前に念のため確かめてください。
