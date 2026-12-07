# Changelog

## v1 (2026-12-07)

最初の公開版。

- ワークフロー基盤（DAG 実行、工程単位の部分再実行、フィードバックと
  バージョン管理、方針承認ゲート）
- 成果物レジストリと成果物ビューア（記事・表画像・サムネイル）
- 頭脳セレクタ：ローカル（OpenAI 互換）、API 型、CLI 型
  （Codex / Claude Code / Antigravity、本人のログインで公式 CLI を駆動）
- チャット（Auto / Manual / Secret モード、@search、過去セッション検索）
- egress 制御とシークレットモード（ローカル頭脳の構成でのみ選択可）
- 同梱ワークフロー「ブログ記事作成」（ベーシック／推奨／上級の3構成、
  資料モードと開示文つき）
- `orch doctor`、`orch preview`、利用枠表示
- Docker 配布（Linux で検証済み）
