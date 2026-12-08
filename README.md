<p align="center">
  <img src="assets/brand/app-icon.png" width="120" alt="Cosmorin のアプリアイコン">
</p>

<h1 align="center">Cosmorin</h1>

<p align="center">
  <b>Personal AI Workbench</b><br>
  Workflows, Not Conversations · Artifacts, Not Just Answers · Bring Your Own Brain
</p>

<p align="center">
  <a href="LICENSE">Apache-2.0</a>
</p>

Cosmorin は、自分のコンピューターで動かす **個人用の AI ワークベンチ** です。

- チャットだけで終わらせず、調査 → 構成 → 執筆 → 検査のような **ワークフロー** で仕事を進めます。
- 結果は会話の中に流さず、記事・表・画像などの **成果物** として保存し、あとから開いて直して、途中の工程からやり直せます。
- 回答を作る **頭脳** は自分で選びます。本人のログインで動く公式の CLI、API キー、自分の機材の推論サーバー（OpenAI 互換）のどれでも使えます。

> **English summary** — Cosmorin is a self-hosted *Personal AI Workbench*.
> It runs multi-step **workflows** instead of one-off chats, keeps every result as a saved
> **artifact** you can reopen, edit and partially re-run, and lets you
> **bring your own brain**: official CLIs (Claude Code, Codex, Antigravity) under
> your own login, any OpenAI-compatible API, or a local OpenAI-compatible server.
> Manual and Secret are the public chat modes. Secret restricts chat to your
> configured local inference server. Egress screening helps catch accidental sends
> on covered paths. See [Security](SECURITY.md) for the boundaries. The UI and docs
> are in Japanese.

---

## スクリーンショット

### PC のブラウザ

<table>
  <tr>
    <td colspan="2" align="center">
      <img src="docs/images/pc-article.png" width="840" alt="完了したブログ記事ワークフローの実行結果と、記事本文のプレビュー画面">
      <br><sub>成果物 ― ワークフローで作った記事を、実行結果と並べて開く</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/images/pc-chat.png" width="410" alt="サンプルのチャット画面。架空の図書館で本の題名を忘れたときの相談に kuma が答えている">
      <br><sub>チャット ― 頭脳はチャットごとに選べる</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/images/pc-workflows.png" width="410" alt="ワークフローの一覧と、ブログ記事作成の起動画面。構成ごとの準備状況が表示されている">
      <br><sub>ワークフロー ― 使える構成と、足りない準備を起動前に表示</sub>
    </td>
  </tr>
</table>

### スマートフォン

<table>
  <tr>
    <td align="center">
      <img src="docs/images/pwa-chat.png" width="260" alt="スマートフォンの PWA で開いたサンプルのチャット画面">
      <br><sub>チャット</sub>
    </td>
    <td align="center">
      <img src="docs/images/pwa-article.png" width="260" alt="スマートフォンの PWA で開いた記事本文のプレビュー画面">
      <br><sub>記事のプレビュー</sub>
    </td>
    <td valign="middle">
      ホームのサーバーで動かしたまま、<br>
      スマートフォンからは Tailscale 経由で<br>
      ブラウザで開けます。<br>
      インターネットには公開しません。<br>
      → <a href="docs/remote-access.md">remote-access.md</a>
    </td>
  </tr>
</table>

<sub>画面のチャットと記事は、架空の「こもれび図書館」を題材にしたサンプルです。チャットの回答は撮影用の固定データです。</sub>

---

## なぜ Cosmorin か

### 1. 成果物が中心（Artifacts, Not Just Answers）

ワークフローが作った記事・表の画像・サムネイルは、会話の流れの中ではなく **成果物** として保存されます。成果物の画面からいつでも開けて、直接編集もできます。成果物を作った実行と工程の記録も一緒に残ります。

### 2. 工程単位のやり直し（Workflows, Not Conversations）

記事が思いどおりでなければ、最初からやり直す必要はありません。**フィードバックを書いて、再開する工程を選ぶ**と、それより前の成果物はそのまま使い、選んだ工程から後だけを作り直します。表だけ、サムネイルだけを直せば、そのぶん頭脳の利用枠を節約できます。失敗した工程からの再実行もできます。
→ [docs/workflows/blog-article.md の 6](docs/workflows/blog-article.md#6-直して再実行するフィードバックと部分的なやり直し)

### 3. 頭脳を自分で選ぶ（Bring Your Own Brain）

| 種類 | 例 | 必要なもの |
|---|---|---|
| CLI 型 | Claude Code、Codex、Antigravity | その公式の CLI と、**あなた本人のログイン** |
| API 型 | Anthropic、OpenAI、その他 OpenAI 互換の API | API キー |
| ローカル | llama.cpp の `llama-server` など、OpenAI 互換の推論サーバー | 推論サーバーと、それを動かせる機材 |

- CLI 型は、**各社が配っている公式の CLI を改造せずに**、あなた本人のログインのまま呼び出します。Cosmorin は CLI のログイン情報を読んだり、複写したり、別の用途に使ったりしません。
- 入っている CLI は自動で見つかり、既定の頭脳にも、チャットごとの頭脳にも選べます。
- GPU は必須ではありません。CLI か API の頭脳が 1 つあれば始められます。
- 既定の執筆の頭脳（ワークフロー用）は Claude Code CLI（Sonnet）で、設定の 1 か所で別の頭脳に変えられます。

→ [docs/brains.md](docs/brains.md)

### 4. 外部への送信を制御するしくみ

公開版のチャットには **マニュアル（既定）** と **シークレット** があります。
マニュアルでは、利用者が Web 検索や委任を選びます。開発版の Auto ルーターは公開版で無効です。
頭脳の既定値 `cli:auto` は、インストール済み CLI を優先順に選ぶ別の設定です。

- **シークレットモード**: 頭脳は設定済みのローカル推論サーバーに固定され、Cosmorin の Web 検索・委任・クラウド工程を拒否します。→ [docs/secret-mode.md](docs/secret-mode.md)
- **送信前の検査**: CLI 型の頭脳、「Web で調べる」、他の AI への依頼、ワークフローのクラウドの工程に送る内容に、メールアドレス、ホームディレクトリのパス、認証情報らしい文字列など、登録済みのパターンに当たる送信を止めます。対象経路の誤送信を減らすベストエフォートの対策です。API 型の頭脳との通常チャットは検査対象外です。
- **非公開の成果物**を参照したチャットは、それ以降ローカルの頭脳だけで回答します。
- サーバーは `127.0.0.1` だけで待ち受け、インターネットには公開しません。

ローカルの頭脳は、信頼できる推論サーバーを自分の機材で動かして使います。
**CLI 型・API 型の頭脳を使うと、回答に必要な会話が提供元へ送られます。** [送信先と送信内容](docs/brains.md#7-外に送られるもの)

### 5. CLI の認証情報は自分で管理する

CLI 型の頭脳は本人が公式 CLI にログインして使います。Cosmorin 本体は CLI の
認証情報を読み取り・複写・更新せず、各 CLI が自分の認証情報を扱います。
Docker では使用する CLI のログインファイルを読み取り専用で共有します。
設定ディレクトリはパスワードと同様に扱い、権限を緩めないでください。
Cosmorin 本体はテレメトリを送信しません。各 CLI と API の送信先での処理は提供元の設定と規約に従います。
[セキュリティ上の境界と運用](SECURITY.md)

---

## クイックスタート（Docker）

前提: Docker（Linux の Docker Engine か Docker Desktop）と **Docker Compose v2**。

> **Compose について**: コマンドは `docker compose`（空白区切り、v2 のプラグイン）です。古い `docker-compose` コマンドではありません。Ubuntu のパッケージで入れる場合は `docker.io` と一緒に **`docker-compose-v2`** を入れてください。
>
> ```sh
> sudo apt install docker.io docker-compose-v2
> docker compose version
> ```

```sh
# このリポジトリをダウンロードまたは clone し、そのルートで実行

# 1. 設定ファイルを作る（config/local.toml は自分用。リポジトリには含めない）
(umask 077; cp -n config/orch.toml config/local.toml)

# 2. ログイン用のトークンを作り、config/local.toml の [auth] token に書く
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

# 3. ホストの一般ユーザーの UID・GID で起動する
export COSMORIN_UID="$(id -u)" COSMORIN_GID="$(id -g)"
docker compose up --build -d
docker compose exec cosmorin orch doctor
```

```toml
# config/local.toml
[auth]
token = "…"   # 2. で表示された文字列に置き換える
```

ブラウザで `http://127.0.0.1:8000/` を開き、トークンでログインします。続けて **設定 → 頭脳** で頭脳を 1 つ用意してください。CLI を選ぶなら、先にホストでログインし、対応する [Docker オーバーレイ](docs/docker.md#use-your-cli-login) を付けて起動します。API キーまたはローカルの推論サーバーでも使えます。

- ローカルの頭脳を選択中に、推論サーバーの起動・停止をトップバーから操作できます。 [エンジン電源の設定](docs/brains.md#8-ローカルエンジンの電源操作)
- 詳しい手順、Linux に直接入れる方法、頭脳の設定、`orch doctor` の読み方 → **[docs/setup.md](docs/setup.md)**
- スマートフォンから使う（Tailscale）、離れたサーバーに SSH でつなぐ → **[docs/remote-access.md](docs/remote-access.md)**

ポートは `127.0.0.1` にだけ出します。`0.0.0.0` に出す設定には変えないでください。

---

## 同梱のワークフロー: ブログ記事作成

テーマを 1〜3 文で渡すと、**調査 → 構成 → 執筆 → 検査 → 仕上げ（表・サムネイル）** までを行い、ブログに載せられる記事を作ります。ワークフローは 1 つで、どの工程にどの頭脳を使うかが違う 3 つの構成から選びます。

| | ベーシック | 推奨 | 上級 |
|---|---|---|---|
| 向いている人 | 頭脳を 1 つだけ用意した人。まず試したい人 | Codex CLI と Claude Code CLI の両方を使える人 | 時間と利用枠をかけて、いちばん丁寧に作りたい人 |
| 頭脳 | 選んだ 1 つを全工程に | 調査 = Codex CLI、執筆 = Claude Code CLI（既定の執筆の頭脳） | 推奨に加え、構成にローカルの頭脳（執筆の頭脳に切替可）、表に Claude Code · Sonnet |
| 調査 | 頭脳が検索できれば Web、できなければ自分の資料 | Web（自分の資料の方式も選べる） | Web（最大 3 枠＋用語・主張の追加調査） |
| 検査 | 標準 | 標準 | 詳細（主張の裏付けの追加調査） |

- 起動画面の「自動」は、推奨の準備ができていれば推奨、そうでなければベーシックを選びます。
- **Web で調べられない頭脳でも記事は作れます。** そのときは、あなたが渡した資料だけをもとに書き、記事の末尾に「Web での調査・事実の確認はしていない」旨の決まった文が必ず入ります。調べていない内容を、調べたかのように書くことはありません。
- 工程の一部（字数の計算、表の画像化、検査など）は、Wasmtime の WASI 隔離で動く補助プログラムが行います。補助プログラムはファイルとフォントの読み書きを権限で制限し、ネットワークに接続しません。

→ **[docs/workflows/blog-article.md](docs/workflows/blog-article.md)**

文体を自分で作る場合は [文体パックの作り方](docs/style-packs.md) を参照してください。

---

## 状況（何を確かめたか）

正直に書きます。確かめていない環境で「動く」とは言いません。

| 区分 | 内容 |
|---|---|
| **確認済み** | Linux の Docker Engine で公開プロファイルの起動・トークンログイン・頭脳一覧と `orch doctor`。スクリーンショットは Linux の隔離された公開版プレビューで撮影 |
| **確認済み** | Linux に直接入れた公開スナップショットでローカル頭脳のチャットとエンジン電源操作（検証用 HTTP 推論サーバー） |
| **確認済み** | 同梱のブログ記事ワークフローを、Linux に直接入れた公開版と Linux の Docker Engine の両方で最後まで実行。固定したモデル応答を使った E2E 試験で、それぞれ23個のプログラムノードが完了 |
| **未検証** | WSL2、Windows・macOS の Docker Desktop、Linux 常駐用の systemd ユーザーユニット |
| **環境しだい** | Docker イメージには固定版 Wasmtime と WASI 資産が同梱されています。ホストに直接入れる場合は、[セットアップ手順](docs/setup.md#32-起動まで)に沿って固定版 Wasmtime を入れ、`python3 -I scripts/fetch_wasi_runtime.py` で同梱の WASI 資産を展開し、`orch doctor` で `exec.l1` を確かめてください |
| **対象外** | Windows に直接入れる版 |

### ロードマップ（予定であり、約束ではありません）

- 実行環境ごとの動作確認を増やし、上の表を更新する
- パック管理と署名済みの記事パック。この配布では記事テンプレートを直接同梱しています
- ワークフローの頭脳としての Antigravity CLI への対応（現在はチャットの頭脳としてのみ）
- 資料として受け付ける形式の追加（現在は貼り付け・`.md`・`.txt`）
- macOS のネイティブ版での隔離のしくみ（需要を確かめてから判断）

変更点は [CHANGELOG.md](CHANGELOG.md) に書きます。

---

## ライセンス

- **コード・設定・文書・プロンプト**: [Apache License 2.0](LICENSE)
- このスナップショットの既定の話者名は **kuma** です。ブランド画像を配布する場合は、素材に付属する個別の利用条件と帰属表示に従ってください。

---

## クレジット

### 推論エンジンについて

Cosmorin には推論エンジンは含まれていません。開発元の手元で使っている推論の環境（Strata）も、**このリポジトリには含まれていません**。ローカルの頭脳には、OpenAI 互換の `/v1/chat/completions` を持つ推論サーバーなら何でも使えます（設定の項目名 `strata_url`・`strata_model` は名前が残っているだけで、特定のエンジンを前提にしていません）。

### 名前について

Claude Code、Codex、Antigravity、Tailscale などの名前は、それぞれの権利者のものです。Cosmorin はこれらの製品の公式のものではなく、提携・推薦を受けているものでもありません。各社の CLI・サービスの利用規約は、各自で確かめて守ってください。
