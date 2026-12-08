# 文体パックの作り方

文体パックは、文章の組み立て方や語り口を、指示と短い手本で伝える Markdown ファイルの組み合わせです。Cosmorin のブログ記事作成ワークフローでは、パックの本文が「執筆」工程のプロンプトに入ります。公開版に同梱されている `starter` を元に、自分の文体を作れます。

## 同梱の starter を元に作る

公開版の設定では、Cosmorin のルートにある `styles/` が文体パックの置き場所です。ローダーが認識する名前は `starter` と互換用の `note` です。自作の文体には、同梱の `starter` に新しい版を追加する方法が手軽です。

```text
styles/
└── starter/
    └── v1/
        ├── pack.yaml
        ├── style.md
        └── exemplars/
            └── 01-opening.md
```

同梱の [`pack.yaml`](../styles/starter/v1/pack.yaml) は次の内容です。

```yaml
active: true
version: 1
budget_chars: 3000
files: [style.md, exemplars/01-opening.md]
```

| 項目 | 書き方 |
|---|---|
| `active` | パック名を `starter` のように版番号なしで指定したときに使う版には、YAML の真偽値 `true` を書きます。版番号なしで選ぶ場合、`true` はパック内でちょうど一つにします。 |
| `version` | 版番号を正の整数で書きます。`v1/` なら `1`、`v2/` なら `2` です。 |
| `budget_chars` | パック全体の文字数の上限を正の整数で書きます。 |
| `files` | `starter` では、版ディレクトリからの相対パスを文字列のリストで書きます。同じパスは一度だけ書きます。`style.md` は必須で、`thinking.md` と `exemplars/` 直下の `.md` ファイルを追加できます。版の直下と `exemplars/` 直下にある `.md` ファイルは、すべてこの一覧と一致させます。 |

### パック直下に pack.yaml がある形式

ローダーは `styles/starter/pack.yaml` があると、こちらの形式を優先します。パック直下の `pack.yaml` に、有効な版番号を正の整数で `active: 1` のように書き、全版共通の `budget_chars` を置きます。ファイルの一覧は各版の `v1/meta.yaml` などに `files` として書きます。Markdown の置き場所は同じです。新しく作る場合は、版ごとの設定を一か所で管理でき、同梱例と同じ `v<N>/pack.yaml` 形式を使ってください。

## 文体の指示と手本を書く

- [`style.md`](../styles/starter/v1/style.md) に、執筆時に守ってほしい方針を書きます。同梱例では、冒頭で読者の問いを示す、専門用語は最初に短く説明する、といった具体的な指示を書いています。
- `exemplars/` には、その方針を文章にした短い手本を置きます。同梱の [`01-opening.md`](../styles/starter/v1/exemplars/01-opening.md) は導入の手本です。導入と締めのように役割を分けると、手本にする箇所が伝わりやすくなります。

ファイルは UTF-8 で保存します。執筆の頭脳に渡す本文は、`style.md`、`thinking.md`（あれば）、ファイル名順の手本を、二つの改行で連結したものです。`budget_chars` は連結後の文字数に適用され、ファイル内の改行と連結に使う改行も数えます。上限を超えると読み込みエラーになるので、指示や手本を短くするか、意図した上限に変更してください。

## 版を追加して記事で使う

1. `styles/starter/v1/` を `styles/starter/v2/` に複製し、文体と手本を編集します。`v2/pack.yaml` の `version` を `2` にして、`files` を実際の Markdown ファイルに合わせます。
2. 読み込む公開プロファイル（既定は `profiles/public.profile.toml`）の既存の `[defaults]` で、`"article.style_pack" = "starter@2"` に変更し、Cosmorin を再起動します。同梱の設定は `starter@1` に固定されています。`starter@2` は `active` の値にかかわらず `v2/` を選びます。`starter` とだけ指定して版を切り替える場合は、使う版だけを `active: true` にします。
3. ブログ記事作成の起動画面で **文体パックを使う** を有効にします。ベーシックと推奨では任意で、初期値はオフです。上級では常に有効です。起動画面の設定で切り替えるのは有効・無効で、使う版は手順 2 の公開プロファイルで指定します。

標準の [Docker Compose 構成](docker.md) では、ホストの `config/` がコンテナにマウントされます。イメージを作り直さず試すには、ホストの `config/styles/starter/` に使う版を置き、`config/local.toml` の既存の `[paths]` で `styles = "styles"` に変更します。公開プロファイルは `config/profiles/public.profile.toml` に複製して手順 2 の版指定を変更し、サービスを再起動します。

## ファイルの本文が送られる先

**執筆にクラウドの頭脳を使うと、パックの本文は執筆プロンプトの一部としてこのコンピューターの外に送られます。** `starter` の `files` はファイル名だけを受け付け、一覧のすべてのファイルがクラウド向けの本文に含まれます。`starter` にファイル単位の送信除外はありません。本文を手元だけで使うには、ベーシックでローカルの頭脳を選んでください。

同じローダーが扱う互換用の `note` は、公開版には同梱されていません。`note` の形式では、たとえば `files: {style.md: cloud, thinking.md: local}` と書けます。`local` のファイル本文はローカルの執筆プロンプトに入り、クラウドの執筆プロンプトからは除外されます。文字数の上限には `local` の本文も含まれます。
