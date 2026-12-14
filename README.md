# NDLOCR-Lite GPUI Frontend

本家 [ndl-lab/ndlocr-lite](https://github.com/ndl-lab/ndlocr-lite) の Python OCR 実装を無改変のまま利用し、GUI 層だけを **Rust + GPUI** で代替するネイティブ・フロントエンドです。

## サポート対象 OS

| OS | サポート区分 | 位置づけ・備考 |
|---|---|---|
| **macOS**（Apple Silicon / 最新 macOS） | **メインサポート（Primary）** | 本家 Flet 版が起動できない最新 macOS 環境向けの公式代替として、ビルド済み `.app` の配布および動作確認を行います。 |
| **Windows / Linux** | **サブサポート（Best-effort / Experimental）** | 本家公式版が正常に動作するため、軽量・高速起動を求める方向けにソースビルド可能な構成を維持しています（ビルド済みバイナリ配布や実機検証は対象外・ベストエフォート対応）。 |

## 特長

- **最新 macOS（macOS 27 / Apple Silicon）対応**: Flet / Flutter ランタイムを使わず、Rust + GPUI のネイティブアプリとして起動します。
- **本家 Python 実装を 100% 維持**: レイアウト認識（DEIMv2）、文字認識（PARSeq）、表構造推定（TableCenterNet）、読み順整序、TXT / JSON / XML / TEI / Markdown / HTML / 透明テキスト付 PDF / Text DAISY 出力はすべて本家パッケージを直接呼び出します。
- **本家アップデート時に Rust バイナリ改変不要**: バージョン・日英翻訳・出力設定フォーム定義（`settings_schema`）を Python バックエンドから動的取得して描画するため、本家更新時は同列の `venv/` 内を更新するだけで追従できます。
- **同列 `venv/` 構成**: `ndlocr-lite.app`（macOS） / `ndlocr-lite.exe`（Windows） / `ndlocr-lite`（Linux）と同列に `venv/` を配置します。

## 使い方（macOS `.app` ダブルクリック起動）

コマンドライン操作は不要です。`ndlocr-lite.app` をダブルクリックして起動すると、初回のみ自動でセットアップ画面が開き、プログレスバーを表示しながら以下を自動構成します。

1. `uv` の検出（未導入の場合は自動取得）
2. `.app` と同列に Python 3.12 仮想環境（`venv/`）を作成（書き込み不可環境では `~/Library/Application Support/ndlocr-lite-gpui/venv` へ自動フォールバック）
3. 本家 `ndlocr-lite`（`flet` 除外）と `ndlocr-gpui-bridge` をインストール
4. メイン画面へ自動遷移し、初回のみ ONNX モデルを自動ダウンロード

## 開発者向けセットアップ & ビルド（macOS / Linux）

前提: `uv` および Rust ツールチェーン（`cargo`）がインストールされていること。

```bash
# 1. flet を除外した Python 3.12 venv を構築（PyPI またはローカルの本家クローンを指定）
./scripts/setup_venv.sh ../ndlocr-lite ./venv
# PyPI から導入する場合:
# ./scripts/setup_venv.sh ndlocr-lite ./venv

# 2. Rust + GPUI アプリをビルドして同列に ndlocr-lite.app（Linux は ndlocr-lite）を作成
./scripts/build_bundle.sh

# 3. 起動（macOS）
open ./ndlocr-lite.app
```

## アップデート方法（GUI 本体 & 本家 OCR 本体）

ヘッダーの **「更新を確認」**（新バージョン検知時は **「↑ 更新あり」**）ボタンから、コマンドライン不要で両方アップデートできます。

- **GUI アプリ本体 (`kh813/ndlocr-lite-gpui`)**: GitHub Releases の最新 `.app` を自動ダウンロード・差し替え（同列 `venv/` はそのまま維持）・自動再起動
- **OCR エンジン本体 (本家 `ndlocr-lite`)**: 同列 `venv/` 内のみ最新化＆バックエンドを自動再接続（Rust バイナリ再ビルド不要）

コマンドラインから本家のみ更新する場合:

```bash
./venv/bin/pip install --upgrade --no-deps ndlocr-lite
```

## テスト実行

```bash
# 高速な回帰テスト（Rust ユニット/結合テスト + Python JSON-RPC テスト）
./scripts/run_tests.sh

# 実 ONNX モデル推論を含むフル E2E テスト
NDLOCR_RUN_MODEL_TESTS=1 ./scripts/run_tests.sh
```

## 設計仕様書

詳細なアーキテクチャ・IPC プロトコル・機能仕様は [docs/gpui-frontend-spec.md](./docs/gpui-frontend-spec.md) を参照してください。
