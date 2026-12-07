<p align="center">
  <img src="assets/brand/app-icon.png" width="96" height="96" alt="Cosmorin のアプリアイコン（青いチップから 4 本の線が伸びるピクセルアート）">
</p>

<h1 align="center">Cosmorin</h1>

<p align="center">
  <b>Personal AI Workbench</b><br>
  Workflows, Not Conversations · Artifacts, Not Just Answers · Bring Your Own Brain
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <a href="#ライセンス"><img alt="Brand assets: separate license" src="https://img.shields.io/badge/brand%20assets-separate%20license-lightgrey"></a>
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
> Outbound traffic is checked before it leaves, and a Secret mode keeps a chat
> entirely on your machine. The UI and docs are in Japanese.
> Code is Apache-2.0; brand assets are licensed separately (see [License](#ライセンス)).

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

### スマートフォン（PWA）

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
      PWA として開けます。<br>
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

### 4. 外へ出るものを止めるしくみ

- **シークレットモード**: そのチャットでは、外部への送信を伴う機能がすべて止まります。頭脳はローカルの推論サーバーに固定され、「Web で調べる」や他の AI への依頼も使えません。クラウドの頭脳から黙ってローカルに切り替えることはしません。→ [docs/secret-mode.md](docs/secret-mode.md)
- **送信前の検査**: CLI 型の頭脳、「Web で調べる」、他の AI への依頼、ワークフローのクラウドの工程に送る内容に、メールアドレス、ホームディレクトリのパス、認証情報らしい文字列などが含まれていると、送信を止めます。※ API 型の頭脳とのチャットは、この検査の対象外です。
- **非公開の成果物**を参照したチャットは、それ以降ローカルの頭脳だけで回答します。
- サーバーは `127.0.0.1` だけで待ち受け、インターネットには公開しません。

> **どこまでが手元で完結するか**: 頭脳にローカルの推論サーバーだけを使うとき（シークレットモードを含む）は、会話はこのコンピューターの外に出ません。**CLI 型・API 型の頭脳を使うときは、会話の内容がその頭脳の会社や API に送られます。** 頭脳ごとに何が送られるかは [docs/brains.md の 7](docs/brains.md#7-外に送られるもの) にまとめてあります。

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
git clone <公開リポジトリの URL> cosmorin
cd cosmorin

# 1. 設定ファイルを作る（config/local.toml は自分用。リポジトリには含めない）
cp config/orch.toml config/local.toml

# 2. ログイン用のトークンを作り、config/local.toml の [auth] token に書く
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

# 3. 起動して、状態を確かめる
docker compose up --build -d
docker compose exec cosmorin orch doctor
```

```toml
# config/local.toml
[auth]
token = "…"   # 2. で表示された文字列に置き換える
```

ブラウザで `http://127.0.0.1:8000/` を開き、トークンでログインします。続けて **設定 → 頭脳** で頭脳を 1 つ用意してください（CLI のログイン、API キー、ローカルの推論サーバーのどれか）。

- 詳しい手順、Linux に直接入れる方法、頭脳の設定、`orch doctor` の読み方 → **[docs/setup.md](docs/setup.md)**
- スマートフォンから使う（Tailscale）、離れたサーバーに SSH でつなぐ → **[docs/remote-access.md](docs/remote-access.md)**

ポートは `127.0.0.1` にだけ出します。`0.0.0.0` に出す設定には変えないでください。

---

## 同梱のワークフロー: ブログ記事作成

テーマを 1〜3 文で渡すと、**調査 → 構成 → 執筆 → 検査 → 仕上げ（表・サムネイル）** までを行い、ブログに載せられる記事を作ります。ワークフローは 1 つで、どの工程にどの頭脳を使うかが違う 3 つの構成から選びます。

| | ベーシック | 推奨 | 上級 |
|---|---|---|---|
| 向いている人 | 頭脳を 1 つだけ用意した人。まず試したい人 | Codex CLI と Claude Code CLI の両方を使える人 | 時間と利用枠をかけて、いちばん丁寧に作りたい人 |
| 頭脳 | 選んだ 1 つを全工程に | 調査 = Codex CLI、執筆 = Claude Code CLI（既定の執筆の頭脳） | 推奨に加え、構成にローカルの頭脳、表に Claude Code · Sonnet |
| 調査 | 頭脳が検索できれば Web、できなければ自分の資料 | Web（自分の資料の方式も選べる） | Web（最大 3 枠を並行＋追加調査） |
| 検査 | 標準 | 標準 | 詳細（主張の裏付けの追加調査） |

- 起動画面の「自動」は、推奨の準備ができていれば推奨、そうでなければベーシックを選びます。
- **Web で調べられない頭脳でも記事は作れます。** そのときは、あなたが渡した資料だけをもとに書き、記事の末尾に「Web での調査・事実の確認はしていない」旨の決まった文が必ず入ります。調べていない内容を、調べたかのように書くことはありません。
- 工程の一部（字数の計算、表の画像化、検査など）は、ネットワークのない隔離された場所（L1、`bubblewrap`）で動く補助プログラムが行います。

→ **[docs/workflows/blog-article.md](docs/workflows/blog-article.md)**

---

## 状況（何を確かめたか）

正直に書きます。確かめていない環境で「動く」とは言いません。

| 区分 | 内容 |
|---|---|
| **確認済み** | **Linux 上の Docker** での起動・ログイン・チャット・ワークフローの画面表示（上のスクリーンショットはこの環境で撮影） |
| **実験的** | Linux への直接の導入（Python + systemd）、WSL2、Docker Desktop（Windows・macOS）。手順は文書にありますが、公開版としての動作は確かめていません |
| **環境しだい** | ブログ記事ワークフローの L1（`bubblewrap`）。ユーザー名前空間を作れない環境では `E_CAP_L1_PROBE_FAILED` になります。必ず `orch doctor` の `exec.l1` を確かめてください |
| **対象外** | Windows に直接入れる版、macOS のネイティブ版でのブログ記事ワークフロー（「Docker 版で利用可」と表示して止まります） |

### ロードマップ（予定であり、約束ではありません）

- 実行環境ごとの動作確認を増やし、上の表を更新する
- ワークフローの専門工程（調査・執筆など）への Antigravity CLI の割当て（現在は、チャットの頭脳としての利用と、チャットから起動したワークフローの汎用工程（構成など）を選んだ頭脳で動かすことに対応）
- 資料として受け付ける形式の追加（現在は貼り付け・`.md`・`.txt`）
- macOS のネイティブ版での隔離のしくみ（需要を確かめてから判断）

変更点は [CHANGELOG.md](CHANGELOG.md) に書きます。

---

## ライセンス

- **コード・設定・文書・プロンプト**: [Apache License 2.0](LICENSE)
- **ブランド素材**（`assets/brand/` のアプリアイコン、kuma の三面解説図など）: **Apache-2.0 の対象外**です。条件は [ASSETS.md](ASSETS.md) と [NOTICE](NOTICE) を見てください。
  - kuma の三面解説図は、CC BY で公開されている kuma の 3D モデルの派生です。**CC BY（上流のモデル）と、Cosmorin のブランド素材の条件（`LicenseRef-Cosmorin-Brand-Assets`）の 2 層**の条件に従います。
  - Cosmorin のブランド素材の条件が掛かるのは、Cosmorin で加えた部分（三面の構成・描き起こし・説明）と、「Cosmorin」の名前・公式のキャラクターとしての名乗りだけです。kuma のモデル・造形そのものは、上流から CC BY の条件で誰でも使えます。この条件は、CC BY が与える権利を制限しません。
  - フォークする場合は、ブランド素材を差し替えることをおすすめします。

---

## クレジット

### kuma

既定のキャラクター「kuma」は、CC BY で公開されている 3D モデルをもとにしています。

<!-- 帰属表示の行: 正本は assets/brand/ATTRIBUTION.txt。下の行は正本と一字違わず一致させること（公開前の検査 L-7）。<作品名>・<作者の表示名>・<版> は上流のページの表示を写して確定する。 -->
```
kuma 3D model "character_rig_v02" by @wangoroge333 / Slop Press (https://sloppress-hub.pages.dev/creators#bear-model), licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Adapted by Cosmorin into a three-view character sheet and icons.
```

（日本語）kuma の 3D モデル「character_rig_v02」（作者: @wangoroge333 / Slop Press、https://sloppress-hub.pages.dev/creators#bear-model）は CC BY 4.0 で公開されています。Cosmorin では、このモデルをもとに三面解説図を描き起こし、説明を加えました。

<p align="center">
  <img src="assets/brand/kuma-three-view.png" width="560" alt="kuma の三面解説図。白い体、頭のリング、翼を持つ、脚のない浮遊するくまのキャラクターを正面・側面・背面から描いたもの">
</p>

### 推論エンジンについて

Cosmorin には推論エンジンは含まれていません。開発元の手元で使っている推論の環境（Strata）も、**このリポジトリには含まれていません**。ローカルの頭脳には、OpenAI 互換の `/v1/chat/completions` を持つ推論サーバーなら何でも使えます（設定の項目名 `strata_url`・`strata_model` は名前が残っているだけで、特定のエンジンを前提にしていません）。

### 名前について

Claude Code、Codex、Antigravity、Tailscale などの名前は、それぞれの権利者のものです。Cosmorin はこれらの製品の公式のものではなく、提携・推薦を受けているものでもありません。各社の CLI・サービスの利用規約は、各自で確かめて守ってください。
