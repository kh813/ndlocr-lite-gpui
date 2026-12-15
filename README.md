<p align="center">
  <img src="./assets/icon-1024.png" width="112" alt="NDLOCR-Lite Alt Icon" />
</p>

# NDLOCR-Lite Alt

本家 [ndl-lab/ndlocr-lite](https://github.com/ndl-lab/ndlocr-lite) の Python OCR 実装を無改変のまま利用し、GUI 層と **MCP（Model Context Protocol）サーバー** を **Rust + GPUI** で提供する**非公式サードパーティ製**ネイティブフロントエンドです。

> **免責・非公式の明記**: 本プロジェクト（`NDLOCR-Lite Alt`）は独立した個人開発の OSS であり、国立国会図書館（NDL）による公式アプリケーションではありません。また、本リポジトリのソースコードおよび専用アイコンはすべてオリジナル（Apache-2.0）であり、本家 `ndlocr-lite` の公式アイコンや配布バイナリは同梱していません。

## サポート対象 OS

| OS | サポート区分 | 配布物・位置づけ |
|---|---|---|
| **macOS**（Apple Silicon / 最新 macOS） | **メインサポート（Primary）** | ビルド済み `ndlocr-lite-alt.app`（`.tar.gz`）をリリース配布。本家 Flet 版が起動できない最新 macOS 環境向けの代替。 |
| **Windows**（x64） | **サブサポート（Secondary）** | GitHub Actions でビルド済み `ndlocr-lite-alt.exe`（`.zip`）をリリース配布。軽量・高速起動や MCP サーバー用途向け。 |
| **Linux** | **Best-effort** | ソースからビルド可能。 |

## 特長

- **最新 macOS（macOS 27 / Apple Silicon）対応**: Flet / Flutter ランタイムを使わず、Rust + GPUI のネイティブアプリとして起動します。
- **ダブルクリック自動セットアップ**: 初回起動時にプログレスバー付きで `uv`・Python 3.12 `venv`・本家 `ndlocr-lite`（`flet` 除外）・ONNX モデルを自動構築します。
- **スマート PDF 処理 & 統合出力（v0.2.x〜）**: ページ単位で自動判定し、Word 等のテキスト埋め込み PDF は OCR せず即時抽出、ハイブリッドページは画像領域のみ OCR して統合、スキャン PDF は先頭から一時ファイルへ逐次追記します。複数ページ時は `<出力先>/<元ファイル名>/` に統合済み最終ファイル（**Word `.docx` / Markdown `.md` / テキスト `.txt`**）を出力し、ページ単位の途中成果物・可視化画像等は `<出力先>/<元ファイル名>/pages/` サブフォルダへ自動整理します。
- **表構造再現 & ヘッダー・フッター・ページ番号の自動分離（v0.2.3〜v0.2.4）**: 登記簿や帳票などの `rowspan`/`colspan` を含む結合セル表を Word（`.docx`）のネイティブ表および Markdown 表として本文中に再現します。さらに DEIMv2 の `柱`・`ノンブル` および上下余白の繰り返しヘッダー・フッター・ページ番号を本文から自動分離し、Word ではネイティブのヘッダー／フッター＋自動ページ番号フィールド（`PAGE` / `NUMPAGES`）、Markdown では YAML フロントマター＋ページコメントとして構造化します（設定で ON/OFF 切替可能）。
- **MCP サーバー内蔵（`--mcp`）**: 同じバイナリを Gemini CLI / Claude Code / Claude Desktop / Cursor / Antigravity 等の MCP クライアントに登録し、AI エージェントからローカル日本語 OCR・スマート PDF 抽出を直接操作できます。
- **本家 Python 実装を 100% 維持**: DEIMv2 / PARSeq / TableCenterNet / 読み順整序 / TXT・JSON・XML・TEI・Markdown・HTML・透明テキスト付 PDF・Text DAISY 出力はすべて本家パッケージを直接呼び出します。
- **ワンクリック自己アップデート（macOS / Windows）**: 新バージョン検知時にバナー通知を表示し、アプリ内から GUI 本体（macOS は自動 quarantine 除去・AppTranslocation 時は `~/Applications` へ恒久配置、Windows は `venv` を保持して差し替え）および本家 OCR エンジンの両方を自動更新できます。

## 使い方（GUI）

### macOS（Apple Silicon）
1. [Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) から `ndlocr-lite-alt-v*-macos-arm64.tar.gz` をダウンロードして展開します。
2. `ndlocr-lite-alt.app` をダブルクリックして起動します（初回のみ自動で `venv/` と ONNX モデルが構成されます）。
   - 未署名アプリの警告が出る場合は、「システム設定」→「プライバシーとセキュリティ」から許可するか、`xattr -dr com.apple.quarantine ndlocr-lite-alt.app` を実行してください。

### Windows（x64）
1. [Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) から `ndlocr-lite-alt-v*-windows-x64.zip` をダウンロードして展開します。
2. 展開先フォルダの `ndlocr-lite-alt.exe` をダブルクリックして起動します（初回のみ同列に `venv\` が自動構成されます）。

## 使い方（MCP サーバー：Gemini / Claude Code / Claude Desktop / Cursor 等）

GUI アプリを一度起動して `venv` を構築したあと、同じ実行ファイルに `--mcp` を渡して AI エージェントの MCP クライアントへ登録します。

### Claude Code への登録例
```bash
# macOS
claude mcp add ndlocr-lite-alt -- /path/to/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt --mcp

# Windows (PowerShell)
claude mcp add ndlocr-lite-alt -- C:\path\to\ndlocr-lite-alt\ndlocr-lite-alt.exe --mcp
```

### Gemini CLI への登録例
```bash
# macOS
gemini mcp add ndlocr-lite-alt /path/to/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt --mcp

# Windows (PowerShell)
gemini mcp add ndlocr-lite-alt C:\path\to\ndlocr-lite-alt\ndlocr-lite-alt.exe --mcp
```

### JSON 設定例（Claude Desktop / Cursor / Antigravity 等）
```json
{
  "mcpServers": {
    "ndlocr-lite-alt": {
      "command": "/path/to/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt",
      "args": ["--mcp"]
    }
  }
}
```
Windows の場合は `"command": "C:\\path\\to\\ndlocr-lite-alt\\ndlocr-lite-alt.exe"` を指定してください。

### 提供する MCP ツール（全 9 ツール）

| ツール名 | 概要 |
|---|---|
| `get_ocr_status` | NDLOCR-Lite / Alt バージョン、Python `venv` パス、対応拡張子、モデル読込状態を取得 |
| `get_config` | 現在の設定（`userconf.yaml`）および動的設定スキーマを取得 |
| `update_config` | 出力形式・PDF 読み込み方式（`pdf_input_mode`）・PDF 解像度・出力先・言語・表構造・異体字包摂などの設定を更新・保存 |
| `ocr_image` | 単一の画像ファイルまたは PDF を OCR し、Markdown / プレーンテキストを返却（`output_dir` 指定時は各種形式のファイルも保存） |
| `ocr_pdf` | 単一・複数ページ PDF をスマート判定（`smart` / `ocr_only` / `text_only`）＋ページ範囲指定（`pages`）で高速テキスト抽出・ハイブリッド統合・スキャン OCR |
| `ocr_directory` | フォルダ内の画像・PDF を再帰的に一括処理して `output_dir` へ出力 |
| `ocr_crop` | 画像の矩形領域（`x`, `y`, `width`, `height`）を切り抜いて OCR |
| `ocr_screen_capture` | 現在の画面（全体または指定矩形）をキャプチャして OCR 実行 |
| `check_updates` | GUI 本体（GitHub Releases）および本家 OCR（PyPI）の最新バージョンを確認 |

## アップデート方法（GUI 本体 & 本家 OCR 本体）

ヘッダーの **「更新を確認」**（新バージョン検知時は **「↑ 更新あり」**）ボタンから、GUI 本体と本家 `ndlocr-lite` の両方を更新できます。

## 開発者向けビルド & テスト

```bash
# 1. flet 除外の Python 3.12 venv を構築
./scripts/setup_venv.sh ndlocr-lite ./venv

# 2. リリースビルド & バンドル作成（macOS / Linux）
./scripts/build_bundle.sh

# 3. 回帰テスト実行（Rust ユニット/MCP テスト + Python JSON-RPC / MCP バイナリ E2E）
./scripts/run_tests.sh

# 4. 実 ONNX モデル推論を含むフル E2E テスト（MCP ocr_image / ocr_crop 含む）
NDLOCR_RUN_MODEL_TESTS=1 ./scripts/run_tests.sh
```

## ライセンス

本リポジトリ（Rust + GPUI フロントエンド、MCP サーバー、Python ブリッジ、および専用オリジナルアイコン）は GPUI のライセンスを継承し、**Apache License, Version 2.0** の下で公開します。詳細は [LICENSE](./LICENSE) を参照してください。

なお、実行時に利用する本家 [ndl-lab/ndlocr-lite](https://github.com/ndl-lab/ndlocr-lite) および学習済みモデルには本家ライセンス（CC BY 4.0、DINOv3 ライセンス、DEIMv2 Apache-2.0 等）が適用されます。

## 設計仕様書

詳細なアーキテクチャ・IPC プロトコル・機能仕様は [docs/gpui-frontend-spec.md](./docs/gpui-frontend-spec.md) を参照してください。
