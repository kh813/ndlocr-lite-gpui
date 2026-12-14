# NDLOCR-Lite GPUI フロントエンド置換 仕様書

## 1. 背景と目的

### 1.1 背景
本家 [ndl-lab/ndlocr-lite](https://github.com/ndl-lab/ndlocr-lite) の現行デスクトップ GUI（`ndlocr-lite-gui/main.py`）は Python + Flet（Flutter）で実装されているが、最新の macOS 環境において Flet/Flutter ランタイム起因で起動できない問題が発生している。一方で、OCR 推論・レイアウト認識・読み順整序・各種形式への出力変換など、Python で実装されたコアロジック（`src/`）自体には問題がない。

### 1.2 目的
本仕様書は、**独立リポジトリ（`ndlocr-lite-gpui`）として GUI 層のみを Rust + GPUI で再実装し、内部処理は本家 `ndlocr-lite` の Python 実装をそのまま維持・実行する**ためのシステム設計・プロトコル・UI 仕様を定義する。

### 1.3 設計原則（必須要件）
1. **オリジナル Python 実装の最優先・無改変**
   - 本家 `ndlocr-lite` が提供する OCR 推論（DEIMv2 / PARSeq / TableCenterNet）、読み順整序、XML/JSON/TEI/Markdown/HTML/PDF/Text DAISY 生成、モデルダウンロード等のロジックをそのまま呼び出す。
   - 本家のソースコードや ONNX モデルは本リポジトリに含めず、改変も行わない。
2. **アップストリーム更新時に GUI（Rust + GPUI）の改変を不要にする**
   - 本家 `ndlocr-lite` がアップデートされた場合、**`venv` 内の Python パッケージ（および必要時のみ薄い Python ブリッジ）を差し替えるだけで追従でき、Rust + GPUI バイナリの修正・再ビルドを不要**とする。
   - そのため、バージョン文字列・翻訳文言・設定項目スキーマ・対応拡張子・利用可能機能フラグはすべて Python バックエンドから動的に取得して描画する（Backend-Driven UI）。
3. **実行ファイル同列 `venv` 構成**
   - アプリケーション実行ファイル（`ndlocr-lite.app` / `ndlocr-lite.exe` / `ndlocr-lite`）と同列に `venv/` を配置し、本家 `ndlocr-lite` およびブリッジを含むすべての Python コードと依存ライブラリを `venv/` 配下に格納する。
4. **マルチ OS 対応と現行 GUI との機能パリティ**
   - macOS（Apple Silicon / Intel）、Windows、Linux に対応し、現行 Flet GUI の全操作・出力形式・キーボードショートカットを再現する。

---

## 2. 全体アーキテクチャ

### 2.1 システム構成図

```mermaid
flowchart LR
    subgraph Frontend["フロントエンド (Rust + GPUI バイナリ)"]
        UI["GPUI ビュー / 動的設定UI"]
        Native["OS ネイティブ機能\n(ファイル選択 / 画面キャプチャ / 外部URL起動)"]
        IPC_R["JSON-RPC クライアント\n(stdin/stdout 管理)"]
        VenvResolver["venv / Python 検出器"]
    end

    subgraph Runtime["同列 venv/ (Python 環境)"]
        Bridge["薄い Python ブリッジ\n(ndlocr_gpui_bridge)"]
        FletStub["軽量 flet 互換スタブ\n(optional_features 読込用)"]
        subgraph Upstream["本家 ndlocr-lite パッケージ (無改変)"]
            OCR["ocr.py / deim.py / parseq.py"]
            Table["tablecenternet.py / optional_features/"]
            Order["reading_order/ / ndl_parser.py"]
            Export["pdf_output_utils.py / textdaisy.py\nhtml_output.py / tools/ndlkoten2tei.py"]
            ModelDL["model_download.py / config/"]
        end
    end

    UI <--> IPC_R
    UI <--> Native
    VenvResolver -.->|"python 起動"| Bridge
    IPC_R <-->|"stdin / stdout\nJSON Lines"| Bridge
    Bridge --> FletStub
    Bridge --> Upstream
```

### 2.2 レイヤ責務分離

| レイヤ | 言語 / 技術 | 責務 | 本家更新時の変更要否 |
|---|---|---|---|
| **フロントエンド** | Rust + GPUI | ウィンドウ管理、UI 描画、動的設定フォーム描画、画像/テキスト/Markdown プレビュー、矩形切り抜き UI、OS ネイティブのファイル選択・画面キャプチャ、子プロセス監視 | **不要** |
| **Python ブリッジ** | Python（`venv` 内） | JSON-RPC over stdio の制御、進捗/中断管理、設定スキーマと翻訳辞書の供給、本家モジュールのオーケストレーション、`userconf.yaml` 永続化 | 原則不要（新オプション公開時のみ軽微更新） |
| **本家 OCR エンジン** | Python（`venv` 内） | `ndlocr-lite` の全モジュール群（レイアウト認識・文字認識・表構造認識・読み順整序・各形式出力・モデル取得） | **そのまま差し替え** |

---

## 3. ディレクトリ構成と `venv` 解決仕様

### 3.1 配布・実行ディレクトリ構造

#### macOS
```text
ndlocr-lite-gpui/
├── ndlocr-lite.app/
│   └── Contents/
│       ├── Info.plist
│       ├── MacOS/
│       │   └── ndlocr-lite          # Rust + GPUI ネイティブバイナリ
│       └── Resources/
│           └── icon.icns
└── venv/                            # .app と同列に配置
    ├── bin/
    │   └── python3
    └── lib/python3.12/site-packages/
        ├── ocr.py, deim.py, ...     # 本家 ndlocr-lite パッケージ一式
        └── ndlocr_gpui_bridge/      # 薄い JSON-RPC ブリッジ
```

#### Windows
```text
ndlocr-lite-gpui/
├── ndlocr-lite.exe                  # Rust + GPUI ネイティブバイナリ
└── venv/
    ├── Scripts/
    │   └── python.exe
    └── Lib/site-packages/
        ├── ocr.py, deim.py, ...
        └── ndlocr_gpui_bridge/
```

#### Linux
```text
ndlocr-lite-gpui/
├── ndlocr-lite                      # Rust + GPUI ネイティブバイナリ
└── venv/
    ├── bin/
    │   └── python3
    └── lib/python3.12/site-packages/
        ├── ocr.py, deim.py, ...
        └── ndlocr_gpui_bridge/
```

### 3.2 `venv` と Python 実行ファイルの探索順序

Rust フロントエンドは起動時に以下の優先順位で Python 実行ファイルを探索する。

1. **環境変数オーバーライド**: `NDLOCR_PYTHON` が設定されていればそのパスを使用。
2. **実行ファイル / `.app` 同列の `venv/`**（既定）:
   - `exe_path = std::env::current_exe()` を取得。
   - macOS で `.../Foo.app/Contents/MacOS/<bin>` の構造である場合、ベースディレクトリを `Foo.app` の親ディレクトリとする。
   - それ以外（Windows / Linux / macOS 単体バイナリ）は `exe_path` の親ディレクトリをベースディレクトリとする。
   - 探索パス:
     - macOS / Linux: `<base>/venv/bin/python3`, `<base>/venv/bin/python`
     - Windows: `<base>\venv\Scripts\python.exe`
3. **macOS `.app` バンドル内フォールバック（App Translocation 対策）**:
   - 未署名 `.app` がブラウザ経由ダウンロード直後に隔離パスで起動された場合、同列 `venv/` を参照できない場合がある。
   - フォールバックとして `Foo.app/Contents/Resources/venv/bin/python3` が存在すれば使用する。
4. **未検出時の挙動**:
   - クラッシュさせず、GPUI 上に分かりやすいエラーダイアログ（期待パスとセットアップ案内）を表示して終了または再試行可能にする。

### 3.3 ポータブル `venv` と `flet` 除外の要件
- ローカルマシン専用であれば通常の `python3 -m venv venv` または `uv venv venv` で動作する。
- 他マシンへフォルダごと配布する用途では、システム Python への絶対パス symlink を避けるため、`python-build-standalone`（`uv` が管理するスタンドアロン Python）をベースにしたリロケータブル環境、または初回起動時の `uv` による自動構築を推奨する。
- `venv` 内には **`flet` / `flet-desktop` をインストールしない**（本家 `ndlocr-lite` を `--no-deps` で入れ、`flet` を除外した依存パッケージ群をインストールする）。

### 3.4 モデルファイルの配置と解決
本家 `ndlocr-lite` の `model_download.py` の仕様をそのまま踏襲する。
1. `venv` 内（または `<base>/models/`）に同梱 ONNX モデルが存在すればそれを優先使用。
2. 存在しない場合は本家の `model_download.get_model_path()` により初回起動時に自動ダウンロード＆SHA-256 検証し、OS 標準キャッシュに保存・再利用する。
   - macOS: `~/Library/Caches/ndlocr-lite/models/v2`
   - Windows: `%LOCALAPPDATA%\ndlocr-lite\models\v2`
   - Linux: `${XDG_CACHE_HOME:-~/.cache}/ndlocr-lite/models/v2`

---

## 4. アップストリーム更新耐性（フロントエンド無改変の仕組み）

### 4.1 Backend-Driven UI（動的スキーマ描画）
フロントエンド（Rust + GPUI）にバージョン番号・設定項目名・出力形式一覧・翻訳辞書をハードコードしない。起動直後の `initialize` 応答で Python バックエンドから以下を受け取る。

- `app_version`: 本家の `version.__version__`
- `translations`: 本家の `uicomponent.localelabel.TRANSLATIONS` をベースとした `ja` / `en` ラベル辞書
- `settings_schema`: 出力設定モーダルを構成するセクション・コントロール定義（型、キー、ラベル、説明、グルーピング、依存関係 `depends_on`、バリデーション）
- `config`: 現在の `userconf.yaml` とデフォルト設定をマージしたキー・値マップ（任意キーを透過保持）
- `capabilities`: `table_structure`, `crop_ocr`, `capture_ocr` 等の利用可否フラグ
- `supported_extensions`: 画像拡張子・PDF 拡張子一覧

これにより、将来本家に新しい出力形式（例: EPUB 等）や新しい設定オプションが追加されても、フロントエンド側は `settings_schema` に従って自動的にチェックボックスや数値入力欄を描画し、そのまま `config` JSON としてバックエンドへ送り返すため **Rust 側の改変が一切不要** になる。

### 4.2 本家コード無改変のための軽量 `flet` スタブ
現行本家の `optional_features/table_structure.py` は先頭で `import flet as ft` を行っている（UI コントロール生成メソッドでのみ使用し、推論・HTML/Markdown 生成には不要）。

本家のソースファイルを 1 行も変更せず、かつ `venv` に `flet` を入れずに動作させるため、`ndlocr_gpui_bridge` は起動直後（本家モジュールを import する前）に以下を行う。
- `flet` がインストールされていない場合のみ、最小限のダミーモジュールを `sys.modules["flet"]` に登録する（`ft.Checkbox` 等が呼ばれた場合も属性参照で落ちない最小スタブ）。
- これにより `optional_features.load_optional_features()` を無改変のまま安全に実行できる。

### 4.3 将来の本家アップデート手順
本家 `ndlocr-lite` が新バージョン（例: v2.1.0）をリリースした際の更新手順は以下の通り（**Rust バイナリの再ビルドは不要**）。

```bash
# PyPI 版で更新する場合
./venv/bin/pip install --upgrade --no-deps ndlocr-lite

# 本家 Git リポジトリ（ローカル clone または GitHub URL）から更新する場合
./venv/bin/pip install --upgrade --no-deps /path/to/ndlocr-lite

# 依存ライブラリに更新がある場合（flet 以外の requirements を反映）
./scripts/update_venv_deps.sh
```

---

## 5. プロセス間通信（IPC）プロトコル仕様

### 5.1 トランスポートとプロセス管理
- **起動コマンド**: `<venv_python> -m ndlocr_gpui_bridge [passthrough CLI args]`
- **常駐方式**: GUI 起動時にバックエンドプロセスを 1 つ起動し、アプリ終了まで常駐させる（モデルをメモリ上に保持し、2 回目以降の OCR を高速実行）。
- **フレーミング**: UTF-8 エンコードの **JSON Lines（1 メッセージ = 1 行、`\n` 区切り）**。
  - `stdin`: Rust → Python（リクエスト）
  - `stdout`: Python → Rust（レスポンスおよび非同期イベント専用）
  - `stderr`: Python のログ・ONNX Runtime 出力・例外トレース用（Rust 側でログファイルまたはデバッグ出力へ転送）
- **`stdout` 汚染防止**:
  - Python ブリッジは起動直後に元の stdout FD を複製（`os.dup(1)`）してプロトコル専用ストリームとし、FD 1 および `sys.stdout` を `sys.stderr` へリダイレクトする。これにより、本家コード内の `print(...)` や C/C++ ネイティブ拡張の標準出力が JSON プロトコルに混入する事故を完全に防ぐ。
- **OS 別プロセス起動オプション**:
  - 全 OS: 環境変数 `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`, `PYTHONUNBUFFERED=1` を付与。
  - Windows: `CREATE_NO_WINDOW`（`0x08000000`）フラグを付与し、コンソールウィンドウの表示を防止。
- **終了処理**:
  - GUI 終了時に `shutdown` リクエストを送信し、最大 3 秒待機したのち未終了であれば強制終了（ゾンビプロセス防止）。
  - バックエンドが予期せず終了（クラッシュ）した場合、Rust 側は `stderr` 末尾を取得してユーザーに通知し、「バックエンドを再起動」アクションを提供する。

### 5.2 メッセージ基本構造

#### リクエスト（Rust → Python）
```json
{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"cli_args": []}}
```

#### レスポンス（Python → Rust）
```json
{"jsonrpc": "2.0", "id": 1, "result": { "...": "..." }}
```
エラー時:
```json
{"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "人間向けエラーメッセージ", "detail": "詳細ログ"}}
```

#### 非同期イベント通知（Python → Rust、`id` なし）
```json
{"jsonrpc": "2.0", "method": "event", "params": {"type": "ocr_progress", "payload": { "...": "..." }}}
```

### 5.3 メソッド一覧と詳細仕様

| メソッド | 概要 | 応答/イベント |
|---|---|---|
| `initialize` | 初期設定・翻訳・設定スキーマ・バージョン・機能フラグ取得 | 即時レスポンス |
| `load_models` | OCR モデルおよび表構造モデルの非同期ロード開始 | 進捗/完了イベント + レスポンス |
| `set_locale` | 言語切替（`ja` / `en`）および `userconf.yaml` 保存 | 更新済み翻訳・スキーマを返却 |
| `update_config` | 設定値の部分更新および `userconf.yaml` 保存 | 更新後 `config` を返却 |
| `prepare_input_file` | 単一ファイル選択時の検証・PDF プレビュー画像展開 | 入力リスト（プレビュー画像パス群）を返却 |
| `prepare_input_directory` | フォルダ再帰走査（ソート順維持）・PDF プレビュー画像展開 | 進捗イベント + 入力リスト返却 |
| `run_ocr` | 選択済み入力に対するバッチ OCR 実行・全指定形式の保存 | ページ毎 `ocr_progress` イベント + 最終サマリ |
| `cancel_ocr` | 実行中バッチ OCR の安全な中断要求（`threading.Event`） | 即時レスポンス（完了は `run_ocr` 側） |
| `run_crop_ocr` | 指定画像の指定矩形に対する OCR 実行 | 切り抜き画像パス・テキスト・Markdown・所要時間 |
| `run_capture_ocr` | 画面キャプチャ画像（一時 PNG パス）に対する OCR 実行 | テキスト・Markdown・JSON・所要時間 |
| `shutdown` | バックエンドのクリーン終了（一時ファイル整理含む） | 即時レスポンス後にプロセス終了 |

### 5.4 主要ペイロード例

#### `initialize` レスポンス
```json
{
  "app_version": "2.0.0",
  "locale": "ja",
  "supported_locales": [
    {"code": "ja", "label": "日本語"},
    {"code": "en", "label": "English"}
  ],
  "supported_extensions": {
    "image": ["jpg", "jpeg", "png", "tiff", "tif", "jp2", "bmp", "webp"],
    "pdf": ["pdf"]
  },
  "capabilities": {
    "table_structure_available": true,
    "crop_ocr": true,
    "capture_ocr": true
  },
  "config": {
    "langcode": "ja",
    "json": true,
    "xml": true,
    "tei": true,
    "txt": true,
    "markdown": false,
    "html": false,
    "pdf": false,
    "pdf_viztxt": false,
    "pdf_merge": true,
    "pdf_page_output": true,
    "pdf_resolution": 300,
    "text_daisy": false,
    "character_inclusion": false,
    "table_structure": true,
    "result_markdown_display": false,
    "selected_output_path": null,
    "visualize": true
  },
  "translations": {
    "main_explain": "処理対象と出力先を選択して「OCR」ボタンを押してください",
    "...": "..."
  },
  "settings_schema": {
    "sections": [
      {
        "id": "output_formats",
        "title": "基本の出力形式",
        "description": "OCR結果を保存するファイル形式",
        "layout": "grid",
        "fields": [
          {"key": "txt", "type": "bool", "label": "TXT"},
          {"key": "json", "type": "bool", "label": "JSON"},
          {"key": "markdown", "type": "bool", "label": "Markdown（.md）"},
          {"key": "html", "type": "bool", "label": "HTML（.html）"},
          {"key": "xml", "type": "bool", "label": "XML"},
          {"key": "tei", "type": "bool", "label": "TEI"}
        ]
      },
      {
        "id": "pdf",
        "title": "PDFの出力・入力",
        "description": "テキスト付きPDFの生成と、複数ページPDFの処理",
        "layout": "column",
        "fields": [
          {"key": "pdf", "type": "bool", "label": "透明テキスト付PDF"},
          {"key": "pdf_resolution", "type": "int", "label": "PDFの出力解像度", "suffix": "dpi", "min": 72, "max": 1200, "depends_on": "pdf"},
          {"key": "pdf_viztxt", "type": "bool", "label": "PDFに青色で文字を重ねる", "depends_on": "pdf", "indent": true},
          {"key": "pdf_merge", "type": "bool", "label": "出力ファイルを1つのpdfにまとめる", "depends_on": "pdf", "indent": true},
          {"key": "pdf_page_output", "type": "bool", "label": "複数ページPDFを入力とする時はTXT/JSON/XML/TEI/HTMLをページ毎に出力する"}
        ]
      },
      {
        "id": "additional",
        "title": "追加出力・文字処理",
        "description": "アクセシビリティ用出力、文字の正規化、表の構造化",
        "layout": "column",
        "fields": [
          {"key": "text_daisy", "type": "bool", "label": "テキストDAISY（DAISY 3）"},
          {"key": "character_inclusion", "type": "bool", "label": "異体字・旧字体を新字体に包摂する"},
          {"key": "table_structure", "type": "bool", "label": "表構造の推定（HTML出力）", "requires_capability": "table_structure_ready"}
        ]
      }
    ]
  }
}
```

#### `run_ocr` 進行イベント（Python → Rust）
```json
{
  "jsonrpc": "2.0",
  "method": "event",
  "params": {
    "type": "ocr_progress",
    "payload": {
      "completed": 1,
      "total": 5,
      "ratio": 0.2,
      "message": "/path/to/page_001.jpg",
      "page_result": {
        "index": 0,
        "display_name": "viz_page_001.jpg",
        "image_path": "/output/viz_page_001.jpg",
        "plain_text": "認識されたプレーンテキスト...",
        "markdown_text": "# 見出し\n\n[表 1 をHTMLで開く](file:///output/page_001_table_00001.html)"
      }
    }
  }
}
```

#### `run_crop_ocr` リクエスト（Rust → Python）
```json
{
  "jsonrpc": "2.0",
  "id": 12,
  "method": "run_crop_ocr",
  "params": {
    "image_path": "/path/to/image.jpg",
    "crop_rect": {
      "x": 120,
      "y": 80,
      "width": 450,
      "height": 300
    },
    "output_dir": "/path/to/output"
  }
}
```
※ `crop_rect` は元画像ピクセル座標系で送信する（UI 表示サイズからの座標変換は GPUI 側で計算し、最小サイズ `width > 10 && height > 0` を検証）。

---

## 6. GUI 機能仕様（Rust + GPUI）

本家の Flet GUI（`ndlocr-lite-gui/main.py`）と完全な機能パリティを持つ。

### 6.1 ウィンドウ基本仕様
- **タイトル**: `NDLOCR-Lite-GUI v{app_version}`（バックエンドから取得）
- **初期サイズ / 最小サイズ**: `1024 x 900`（リサイズ可能、プレビュー領域は伸縮追従）
- **テーマ**: OS のライト / ダークモードに追従
- **多言語対応**: ヘッダーのセグメント切替（`日本語` / `English`）により `set_locale` を呼び出し、即時再描画・設定保存

### 6.2 メイン画面レイアウト
現行 GUI と同一の 6 セクション縦積み構成とする。

1. **アプリ設定バー**
   - 言語切替セグメントボタン（`日本語` / `English`）
2. **操作案内とキャプチャバー**
   - 案内ラベル（`main_explain`）
   - `キャプチャモード` ボタン（`capture_ocr`）
3. **手順 1: 処理対象の選択**
   - `画像ファイルを処理する` ボタン（OS ネイティブファイル選択ダイアログ：対応画像拡張子 + PDF）
   - `フォルダ内の画像を処理する` ボタン（OS ネイティブディレクトリ選択ダイアログ）
   - 選択中の入力パス表示（選択・コピー可能）
4. **手順 2: 出力先の選択**
   - `出力先を選択する` ボタン（OS ネイティブディレクトリ選択ダイアログ）
   - 選択中の出力先パス表示（前回値を `userconf.yaml` から復元）
5. **手順 3: OCR の実行とステータス**
   - 左側実行ボタン群: `OCR` ボタン、`OCRを中断` ボタン、`Crop&OCR` ボタン
   - 右側オプション・状況群:
     - `認識箇所の可視化画像を保存する` チェックボックス（即時 `config.visualize` へ反映）
     - `出力設定` ボタン（設定モーダルを開く）
     - ステータスメッセージ（選択・コピー可能）＋プログレスバー（モデル読込中は不確定インジケータ、OCR 実行中は `completed / total` 進捗）
6. **手順 4: 処理結果プレビュー**
   - 上部コントロール: ラベル、`前の画像` ボタン、`次の画像` ボタン、現在表示中のファイル名
   - 左ペイン: 画像プレビュー（ズーム 1x〜10x、ドラッグによるパン移動、可視化有効時は `viz_*` 画像、無効時は元画像を表示）
   - 右ペイン:
     - `整形表示（Markdown）` トグルスイッチ（変更時に `result_markdown_display` を保存し、切り抜き/キャプチャ結果ビューアとも同期）
     - テキスト表示領域（スクロール・テキスト選択・コピー可能）
     - Markdown モード時は見出し・リスト・コード・リンクを描画し、`file://` リンク（表構造 HTML 等）クリック時に OS の既定アプリ/ブラウザで開く

### 6.3 UI 状態遷移と操作ロック仕様

| 状態 | モデルロード中 | PDF 前処理中 | OCR 実行中 | OCR 中断要求中 | 待機中（モデル済） |
|---|---|---|---|---|---|
| 言語切替 | 無効 | 無効 | 無効 | 無効 | 有効 |
| 入力・出力選択 | 無効 | 無効 | 無効 | 無効 | 有効 |
| 可視化チェック・出力設定 | 無効 | 無効 | 無効 | 無効 | 有効 |
| `OCR` ボタン | 無効 | 無効 | 無効 | 無効 | 入力＆出力ありで有効 |
| `OCRを中断` ボタン | 無効 | 無効 | **有効** | 無効 | 無効 |
| `Crop&OCR` ボタン | 無効 | 無効 | 無効 | 無効 | 入力画像＆出力ありで有効 |
| `キャプチャモード` | 無効 | 無効 | 無効 | 無効 | 有効 |
| プレビュー前後ボタン | 無効 | 無効 | 結果 1 件以上で有効 | 結果 1 件以上で有効 | 結果 1 件以上で有効 |

※ 起動直後はウィンドウを即座に表示し、バックグラウンドで `load_models` を実行する（起動時フリーズを防ぐ本家仕様を踏襲）。

### 6.4 出力設定モーダル
- `settings_schema` に基づきセクション・フィールドを動的生成する。
- `depends_on` 指定がある項目（例: `pdf_viztxt`, `pdf_merge`, `pdf_resolution` は `pdf` に依存）は親項目が `false` のとき自動的に無効化・半透明表示にする。
- `requires_capability` 指定がある項目（例: `table_structure`）は、該当モデルの初期化に失敗している場合（`table_structure_ready == false`）に無効化する。
- `設定を保存` ボタン押下時に `update_config` を送信し、モーダルを閉じる。

### 6.5 切り抜き OCR モーダル（`ImageSelector` 相当）
- 対象画像（複数ページ/フォルダ入力時は `前の画像` / `次の画像` で循環切替可能）をアスペクト比維持で表示。
- マウスドラッグで矩形選択枠（青枠）を描画。
- アクションボタン:
  - `拡大する`: 拡大確認用モーダル（1x〜10x ズーム・パン）
  - `前の画像` / `次の画像`
  - `切り抜きOCR`: 選択矩形を元画像ピクセル座標に変換し `run_crop_ocr` を実行
  - `キャンセル`
- OCR 結果モーダル:
  - 左にクロップ画像（1x〜5x ズーム）、右にプレーンテキスト / Markdown 切替付き結果表示。

### 6.6 画面キャプチャモード（`CaptureTool` 相当）
- 現行の「透明最大化ウィンドウ＋`PIL.ImageGrab`」は macOS 最新版で権限・ウィンドウ制御の不具合を起こしやすいため、**GPUI 側の OS ネイティブ実装**でキャプチャ画像を取得し、PNG として一時ファイル保存後 `run_capture_ocr` で Python バックエンドへ渡す。
- **OS 別キャプチャ実装方針**:
  - **macOS**: 全画面スクリーンショット（`screencapture -x` / `xcap`）を取得し GPUI のオーバーレイ上で矩形選択して座標を記憶・切り出す方式を標準とする（初回のみ macOS の「画面収録」権限が必要）。`範囲固定` 有効時は記憶した矩形で再取得する。
  - **Windows / Linux**: `xcap` クレート等でディスプレイ画像を取得し、GPUI のオーバーレイウィンドウ上でドラッグ矩形選択して切り出し＆座標保持。
- キャプチャ結果確認モーダル:
  - 取得画像のプレビュー表示
  - `再キャプチャ` ボタン、`範囲固定` チェックボックス、`表の構造化` チェックボックス（表構造モデル有効時）、`OCR実行` ボタン、`閉じる` ボタン
- OCR 結果モーダル:
  - 左にキャプチャ画像（1x〜5x ズーム）、右にプレーンテキスト / Markdown 切替付き結果、下部に所要時間（`X.XX sec`）を表示。

### 6.7 キーボードショートカット
本家 `resolve_main_shortcut` と完全互換とする（`Primary` は macOS では `Cmd` または `Ctrl`、Windows/Linux では `Ctrl`）。モーダル表示中およびモデルロード中は無効。

| ショートカット | アクション |
|---|---|
| `Primary + O` | 画像ファイルを選択（`select_input_file`） |
| `Primary + Shift + O` | フォルダを選択（`select_input_directory`） |
| `Primary + Alt + O` | 出力先フォルダを選択（`select_output_directory`） |
| `Primary + Enter` | OCR 実行（`run_ocr`） |
| `Primary + Shift + Enter` | 切り抜き OCR（`crop_ocr`） |
| `Esc` | OCR 中断（`stop_ocr`） |
| `Primary + ,` | 出力設定を開く（`customize_output`） |
| `Alt + C` | キャプチャモード（`capture_ocr`） |
| `Alt + P` | プレビュー前の画像（`preview_previous`） |
| `Alt + N` | プレビュー次の画像（`preview_next`） |
| `Alt + M` | Markdown 整形表示トグル（`toggle_markdown`） |

---

## 7. Python バックエンドブリッジ仕様（`ndlocr_gpui_bridge`）

### 7.1 本家コードとの対応関係
ブリッジは処理を独自実装せず、以下の本家モジュール・関数を直接呼び出す。

| 処理内容 | 呼び出す本家実装（`ndlocr-lite` パッケージ内） |
|---|---|
| モデルパス解決・自動ダウンロード | `model_download` (`resolve_model_paths`, `get_model_path`, `TABLE_MODEL`) |
| 検出・認識モデル生成 | `ocr` (`get_detector`, `get_recognizer`) |
| 1 画像に対する OCR 実行 | `ocr` (`_run_ocr_on_image_array`) |
| 異体字・旧字体包摂 | `character_inclusion` (`apply_character_inclusion`) |
| 表構造認識・HTML/MD 生成 | `optional_features` (`load_optional_features`), `optional_features.table_structure` |
| Markdown 変換 | `ocr` (`build_markdown_text_from_xml`) |
| HTML 変換 | `html_output` (`build_html_document`) |
| TEI/XML 変換 | `tools.ndlkoten2tei` (`convert_tei`) |
| Text DAISY (DAISY 3) 出力 | `uicomponent.textdaisy` (`TextDaisyExporter`) |
| PDF ページ単位出力制御 | `pdf_output_utils` (`should_output_pdf_pages_separately`, `write_pdf_page_outputs`) |
| PDF 透明テキスト層埋め込み | `ocr` (`embed_text_layer_pdf`, `_draw_text_layer_line`) |
| 可視化画像描画 | `deim` (`DEIM.drawxml_detections`), `ndl_parser` (`categories_org_name_index`) |
| 翻訳辞書・バージョン | `uicomponent.localelabel` (`TRANSLATIONS`), `version` (`__version__`) |
| デフォルト設定 | `ndlocr_lite_gui.gui_config` (`build_default_config`) |

### 7.2 出力ファイル仕様（本家 GUI 互換）
- **単体画像入力時**: `<stem>.txt`, `<stem>.json`, `<stem>.xml`, `<stem>.md`, `<stem>.html`, `viz_<filename>`（`jp2` の場合は `.jpg` へ変換）, `<stem>.pdf`, `<stem>_table_00001.html`
- **PDF 入力時**:
  - `pdf_page_output == true`（かつ複数ページ）: ページ毎に `<stem>_00001.{txt,json,xml,tei,html}`、可視化 `viz_<stem>_00001.png`、表 `<stem>_page_00001_table_00001.html`
  - `pdf_page_output == false`: ドキュメント単位で `<stem>.{txt,json,xml,html}` を出力
  - Markdown はドキュメント単位 `<stem>.md`（ページ間 `---` 区切り）
  - テキスト付き PDF は元レイヤー維持の `<stem>_text.pdf`
- **バッチ全体出力**:
  - TEI: `<first_stem>_tei.xml`
  - Text DAISY: `<first_stem>_textdaisy` フォルダおよび ZIP
  - PDF 結合（`pdf && pdf_merge && 生成PDF > 1`）: `<first_stem>_merged.pdf`（結合後の中間 PDF は削除）
- **切り抜き OCR**: `<stem>_cropped_<n>.txt`（および有効時に `.html`, 表 HTML）

### 7.3 設定ファイルと一時ファイル保存先
- **ユーザー設定ファイル (`userconf.yaml`)**:
  - macOS: `~/Library/Application Support/ndlocr-lite/userconf.yaml`
  - Windows: `%APPDATA%\ndlocr-lite\userconf.yaml`
  - Linux: `${XDG_CONFIG_HOME:-~/.config}/ndlocr-lite/userconf.yaml`
  - （環境変数 `NDLOCR_DATA_DIR` が指定されている場合はその配下を優先）
- **一時ファイル（PDF プレビュー画像・キャプチャ画像）**:
  - OS 標準の一時ディレクトリ配下 `ndlocr-lite-tmp/` に保存し、新規入力選択時および `shutdown` 時にクリーンアップする。

---

## 8. リポジトリ構成と技術選定（独立リポジトリ `ndlocr-lite-gpui`）

### 8.1 リポジトリ構造
本家 `ndlocr-lite` のソースコードや ONNX モデルは含めず、GPUI フロントエンド・薄い Python ブリッジ・ビルドスクリプトのみを管理する。

```text
ndlocr-lite-gpui/
├── README.md
├── .gitignore
├── docs/
│   └── gpui-frontend-spec.md     # 本仕様書
├── gpui-frontend/                # Rust + GPUI クレート
│   ├── Cargo.toml
│   └── src/
│       ├── main.rs               # エントリポイント・ウィンドウ初期化
│       ├── venv.rs               # 同列 venv / Python 探索
│       ├── backend.rs            # 子プロセス管理・JSON-RPC 通信
│       ├── protocol.rs           # リクエスト・レスポンス・スキーマ型定義
│       ├── state.rs              # アプリ状態・アクション管理
│       ├── shortcuts.rs          # キーボードショートカット解決
│       ├── capture.rs            # マルチ OS 画面キャプチャ
│       └── ui/
│           ├── mod.rs
│           ├── main_view.rs        # メイン画面 6 セクション
│           ├── settings_modal.rs   # settings_schema による動的設定画面
│           ├── preview_pane.rs     # 画像ズーム＆テキスト/Markdown プレビュー
│           ├── crop_modal.rs       # 切り抜き OCR モーダル
│           └── capture_modal.rs    # キャプチャ確認＆結果モーダル
├── py-bridge/                    # 薄い Python ブリッジパッケージ
│   ├── pyproject.toml
│   └── ndlocr_gpui_bridge/
│       ├── __init__.py
│       ├── __main__.py           # エントリポイント（stdout 退避・JSON-RPC ループ）
│       ├── flet_stub.py          # optional_features 用軽量スタブ
│       ├── schema.py             # settings_schema / translations 生成
│       └── service.py            # 本家呼び出しオーケストレーション
└── scripts/
    ├── setup_venv.sh             # macOS/Linux 向け同列 venv 構築（flet 除外）
    ├── setup_venv.ps1            # Windows 向け同列 venv 構築（flet 除外）
    └── build_bundle.sh           # バイナリビルド + .app / 配布パッケージ化
```

### 8.2 主な Rust 依存クレート候補
- `gpui`: UI フレームワーク本体（macOS Metal / Windows DirectX / Linux Vulkan）
- `gpui-component`（または最小限の自作コンポーネント）: ボタン、チェックボックス、スイッチ、テキスト入力、モーダル、Markdown レンダリング
- `serde`, `serde_json`: JSON-RPC シリアライズ / デシリアライズ
- `rfd`: OS ネイティブのファイル / ディレクトリ選択ダイアログ
- `xcap` + `image`: マルチ OS 画面キャプチャおよび画像切り出し
- `open`: `file://` リンクや出力フォルダを OS 既定アプリで開く

---

## 9. ビルド・パッケージング仕様

### 9.1 ビルド手順（概要）
1. `gpui-frontend` を `cargo build --release` でビルド。
   - macOS の場合は `ndlocr-lite.app` バンドル構造を生成し、`Info.plist`（画面収録権限説明 `NSScreenCaptureUsageDescription` 等を含む）とアイコンを配置。
2. 成果物と同列に `venv/` を作成し、`scripts/setup_venv.*` で以下をインストール:
   - 本家 `ndlocr-lite`（PyPI または指定ローカル/Git ソースから `--no-deps` で導入）
   - 本家依存ライブラリ（`flet` を除外した一式）
   - `py-bridge`（`ndlocr_gpui_bridge`）
3. 任意でモデル同梱版を作る場合は `venv` 内または規定ディレクトリへ ONNX モデルを配置（未同梱時は初回自動ダウンロード）。

### 9.2 配布パッケージ形態
- macOS: `ndlocr-lite-gpui-macos-<arch>.tar.gz`（展開すると `ndlocr-lite.app` と `venv/` が同列に配置される）
- Windows: `ndlocr-lite-gpui-windows-x64.zip`（展開すると `ndlocr-lite.exe` と `venv/` が同列に配置される）
- Linux: `ndlocr-lite-gpui-linux-x64.tar.gz`（展開すると `ndlocr-lite` と `venv/` が同列に配置される）

---

## 10. 検証・テスト計画

### 10.1 事前検証（Phase 0）
- macOS 最新版（27.2.1 / Apple Silicon）上の `flet` 除外 `venv` で、本家 `ndlocr-lite` の OCR 推論および表構造認識（`tablecenternet`）がエラーなく完走することを確認する。

### 10.2 機能・回帰テスト項目
1. **起動・環境解決**:
   - macOS 最新版で `.app` ダブルクリックおよび CLI から起動できること。
   - 同列 `venv/` の自動検出、および未検出時に分かりやすいエラー画面が出ること。
   - 全角（日本語）を含むディレクトリパスに配置しても正常起動・OCR 実行できること。
2. **出力完全一致テスト**:
   - 本家サンプル画像（縦書き・横書き・資料画像）および複数ページ PDF を入力し、本家実装と TXT / JSON / XML / TEI / Markdown / HTML / テキスト付き PDF / Text DAISY / 表 HTML の出力が一致すること。
3. **非同期・中断テスト**:
   - 複数画像 / 複数ページ PDF 処理中に `OCRを中断`（および `Esc`）で安全に停止し、途中までの完了件数が表示されること。
4. **切り抜き・キャプチャテスト**:
   - 切り抜き OCR、画面キャプチャ OCR、範囲固定再キャプチャが正常動作すること。
5. **アップストリーム更新耐性テスト**:
   - Python 側の `settings_schema` にダミーの設定項目を 1 つ追加し、Rust バイナリを再ビルドせずに設定画面へ自動反映・保存されることを確認すること。

---

## 11. 実装ロードマップ

| Phase | 内容 | ゴール |
|---|---|---|
| **Phase 0** | macOS 27 上での本家 Python コア単体動作確認 | `flet` 無し `venv` で全モデル推論が通ることを実証 |
| **Phase 1** | `py-bridge` 実装 + JSON-RPC 単体テスト | CLI（stdin/stdout）で `initialize`〜`run_ocr`〜`cancel_ocr` が完走 |
| **Phase 2** | `gpui-frontend` 基本骨格（`venv` 検出 + メイン画面 + バッチ OCR） | macOS 上で GPUI 起動 → 画像/PDF OCR → 結果プレビューが動作 |
| **Phase 3** | 動的設定モーダル + プレビュー高機能化（ズーム・Markdown・リンク） + ショートカット | 現行メイン画面・出力設定と完全パリティ達成 |
| **Phase 4** | 切り抜き OCR モーダル + マルチ OS 画面キャプチャ + `.app`/`.exe` バンドルスクリプト | macOS / Windows / Linux 向けの配布構成完成 |
