<p align="center">
  <img src="./assets/icon-1024.png" width="112" alt="NDLOCR-Lite Alt Icon" />
</p>

<h1 align="center">NDLOCR-Lite Alt</h1>

<p align="center">
  本家 <a href="https://github.com/ndl-lab/ndlocr-lite">ndl-lab/ndlocr-lite</a> の Python OCR エンジンを無改変のまま利用し、<br />
  最新 macOS 対応のネイティブ GUI（<strong>Rust + GPUI</strong>）・スマート PDF 処理・<strong>MCP サーバー</strong> を提供する非公式サードパーティ製フロントエンド
</p>

> **免責・非公式の明記**: 本プロジェクト（`NDLOCR-Lite Alt`）は独立した個人開発の OSS であり、国立国会図書館（NDL）による公式アプリケーションではありません。本リポジトリに含まれるソースコードおよび専用アイコンはすべてオリジナル（Apache-2.0）であり、本家 `ndlocr-lite` の公式アイコンや配布バイナリは同梱していません。

---

## 目次

- [コンセプト：すべてを OCR／AI 推論しないから、正確・高速・軽量](#コンセプトすべてを-ocrai-推論しないから正確高速軽量)
- [サポート対象 OS](#サポート対象-os)
- [仕組み（アーキテクチャ）](#仕組みアーキテクチャ)
- [本家 `ndlocr-lite` との違い](#本家-ndlocr-lite-との違い)
- [初期セットアップ手順](#初期セットアップ手順)
  - [macOS（Apple Silicon）](#macosapple-silicon)
  - [Windows（x64）](#windowsx64)
  - [初回起動時の自動構築と保存先](#初回起動時の自動構築と保存先)
- [使い方（GUI）](#使い方gui)
  - [基本操作（3 ステップ）](#基本操作3-ステップ)
  - [出力フォルダの構成](#出力フォルダの構成)
  - [スマート PDF・表構造・ヘッダー／フッター分離](#スマート-pdf表構造ヘッダーフッター分離)
  - [範囲指定 OCR・画面キャプチャ OCR・ショートカット](#範囲指定-ocr画面キャプチャ-ocrショートカット)
- [使い方（MCP サーバー：AI エージェント連携）](#使い方mcp-サーバーai-エージェント連携)
- [アップデート手順](#アップデート手順)
- [トラブルシューティング](#トラブルシューティング)
- [開発者向けビルド & テスト](#開発者向けビルド--テスト)
- [ライセンス](#ライセンス)

---

## コンセプト：すべてを OCR／AI 推論しないから、正確・高速・軽量

本アプリは見た目は OCR アプリですが、**実際にはすべてのページを闇雲に OCR／AI 推論しているわけではありません**。

- **テキストが埋め込まれた PDF（Word・PowerPoint・電子書籍・公的書類 PDF 等）**: 画像化や OCR を行わず、PDF 内部の文字データ・座標・フォントサイズ階層から**元のテキストをそのまま直接取り出します**。縦書きの読み順（右→左）、ルビ（フリガナ）、ヘッダー／フッターも幾何学的に高精度に復元します。
- **テキスト＋画像が混在するハイブリッド PDF**: テキスト部分はそのまま抽出し、**埋め込まれた図表・スクリーンショット等の画像領域だけ**をピンポイントで OCR して統合します。
- **スキャン画像 PDF・写真・画像ファイル**: 必要なページ・領域に対してのみ本家 `ndlocr-lite` の軽量 ONNX モデルでローカル OCR を実行します。

**AI／LLM や重い推論処理への依存を最小限に抑える設計**にすることで、以下の 3 つの実用的メリットを実現しています：

1. **圧倒的な正確性**: 埋め込みテキストからは誤認識・ハルシネーションが原理上ゼロ。元の文字を忠実に取り出せます。
2. **高速な文字起こし**: 数百ページのデジタル PDF でもモデル読み込みなし・数秒〜十数秒で完了します。
3. **高スペック PC 不要（ローカル完結）**: GPU や大容量メモリ、クラウド LLM API を必須とせず、省電力ノート PC（Surface Go 等の軽量 Windows PC や一般の Mac）でも快適に動作します。

---

## サポート対象 OS

| OS | サポート区分 | 配布物・位置づけ |
|---|---|---|
| **macOS**（Apple Silicon / 最新 macOS） | **メインサポート（Primary）** | ビルド済み `ndlocr-lite-alt.app`（`.tar.gz`）をリリース配布。本家 Flet 版が起動できない最新 macOS 環境向けの代替フロントエンド。 |
| **Windows**（x64） | **サブサポート（Secondary）** | GitHub Actions でビルド済み `ndlocr-lite-alt.exe`（`.zip`）をリリース配布。ネイティブ高速起動・スマート PDF・MCP サーバー用途向け。 |
| **Linux** | **Best-effort** | ソースからビルド可能。 |

---

## 仕組み（アーキテクチャ）

本家 `ndl-lab/ndlocr-lite` の GUI は Flutter ベースの **Flet** で実装されており、最新の macOS ではランタイム互換性の問題により起動できないケースがあります。一方で、OCR コア（DEIMv2 レイアウト認識 / PARSeq 文字認識 / TableCenterNet 表構造認識 / 読み順整序 / 各種出力）は純粋な Python + ONNX Runtime で問題なく動作します。

そこで `NDLOCR-Lite Alt` では、**「ネイティブ GUI／MCP 層（Rust + GPUI）」と「Python OCR バックエンド層（無改変の本家 `ndlocr-lite`）」をプロセス分離**しています。

```text
+-------------------------------------------------------------------+
|  ndlocr-lite-alt (.app / .exe)  [Rust + GPUI シングルバイナリ]      |
|  - ネイティブ GUI（macOS Metal / Windows DirectX 描画）             |
|  - 初回自動ブートストラップ（uv / Python 3.12 venv / モデル取得）    |
|  - 自己アップデータ（GitHub Releases & PyPI）                       |
|  - MCP サーバー内蔵（`--mcp` 起動時：stdin/stdout JSON-RPC）         |
+------------------------------+------------------------------------+
                               | JSON-RPC 2.0 (NDJSON over stdio)
+------------------------------v------------------------------------+
|  py-bridge (ndlocr_gpui_bridge)  [薄いブリッジ層 / venv 内]         |
|  - 本家 `ndlocr-lite` モジュール呼び出し（`flet` 非依存スタブ経由）  |
|  - 動的設定スキーマ生成（本家の新設定項目を GUI 改変なしで表示）     |
|  - スマート PDF 判定・ハイブリッド統合・Word (.docx) 生成           |
|  - ヘッダー／フッター・ページ番号の自動分離                         |
+------------------------------+------------------------------------+
                               | 直接 import（無改変）
+------------------------------v------------------------------------+
|  本家 ndl-lab/ndlocr-lite（PyPI パッケージ） + ONNX Runtime         |
|  - DEIMv2 / PARSeq / TableCenterNet / 読み順整序 / XML・TEI・PDF   |
+-------------------------------------------------------------------+
```

### この設計のメリット
1. **最新 macOS でも安定・高速起動**: Flet / Flutter を一切含まず、Rust + GPUI のネイティブバイナリとして起動します。
2. **本家の OCR 精度・仕様を 100% 維持**: レイアウト解析・文字認識・表構造認識・XML/JSON/TEI/透明テキスト付 PDF 生成はすべて本家実装をそのまま呼び出します。
3. **本家アップデートへの追従が容易**: 本家 `ndlocr-lite` が PyPI で更新された際は、`venv` 内の Python パッケージだけを更新すれば最新エンジンを利用できます（設定画面もバックエンドからの動的スキーマで構築されます）。

---

## 本家 `ndlocr-lite` との違い

| 機能・観点 | 本家 `ndl-lab/ndlocr-lite` | `NDLOCR-Lite Alt`（本アプリ） |
|---|---|---|
| **GUI 実装** | Python + Flet（Flutter） | **Rust + GPUI**（ネイティブ描画） |
| **最新 macOS（macOS 27 等）** | Flet ランタイム都合で起動不可の場合あり | **ネイティブ起動に対応** |
| **OCR エンジン・学習済みモデル** | DEIMv2 + PARSeq + TableCenterNet | **本家と完全同一**（PyPI の本家パッケージを無改変利用） |
| **PDF 処理** | 全ページを画像化して OCR 実行 | **スマート PDF 処理**（テキスト埋め込みページは OCR せず即時抽出、画像混在ページは画像部分のみ OCR して統合、スキャンページは先頭から一時ファイルへ逐次追記） |
| **複数ページの出力整理** | 出力先フォルダへフラットに出力 | **`<出力先>/<元ファイル名>/` に統合済み最終ファイル、`<出力先>/<元ファイル名>/pages/` に途中・ページ別ファイルを自動整理** |
| **統合ドキュメント出力** | TXT / Markdown / JSON / XML / TEI / HTML / 透明テキスト付 PDF / Text DAISY | 本家出力に加え、ページ区切り付きの **Word（`.docx`）統合出力** に対応 |
| **表構造の再現（登記簿・請求書・帳票等）** | HTML / Markdown テーブル出力 | スキャン画像の `TableCenterNet` 表に加え、**デジタル PDF のベクター罫線表（`rowspan` / `colspan`・数値列右寄せ）** および **左/中央/右寄せ配置・左右 2 カラムヘッダー・見出しサイズ** を Word（`.docx`）と Markdown プレビューへ忠実に再現 |
| **ヘッダー・フッター・ページ番号** | 本文行と混在して出力 | **`柱`・`ノンブル`・上下余白の繰り返しヘッダー／フッター・ページ番号を本文から自動分離**。Word ではネイティブのヘッダー／フッター＋自動ページ番号フィールド（`PAGE`/`NUMPAGES`）、Markdown では YAML フロントマターへ構造化（ON/OFF 可能） |
| **ルビ（フリガナ）対応** | `block_rubi` を XML 出力するのみで本文非対応 | **縦書き・横書き両対応のルビ自動付与**（行全体の `<BLOCK TYPE="ルビ">` を語間の余白で単語単位に自動分割して高精度認識）。Word ではネイティブ `<w:ruby>`、Markdown では `{親文字|ふりがな}`、TXT では `親文字（ふりがな）` として出力（`付与` / `除去` / `そのまま` を切替可能） |
| **AI エージェント連携（MCP）** | なし | **MCP サーバー内蔵（`--mcp`）**。Claude Code / Gemini CLI / Cursor 等から全 9 ツールを直接利用可能 |
| **アップデート** | 手動で再ダウンロード／`pip` 更新 | **アプリ内ワンクリック自己アップデート**（GUI 本体 + 本家 OCR エンジンの両対応） |

---

## 初期セットアップ手順

コマンドライン操作なしで、ダウンロードしたアプリをダブルクリックするだけで環境構築が完了します。

### macOS（Apple Silicon）

1. [Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) の最新バージョンから `ndlocr-lite-alt-v*-macos-arm64.tar.gz` をダウンロードして展開します。
2. 展開された **`ndlocr-lite-alt.app`** を **`アプリケーション` フォルダ**（`/Applications` または `~/Applications`）へドラッグ＆ドロップで移動します。
   - ※ `ダウンロード` フォルダのまま起動すると macOS の AppTranslocation（読み取り専用隔離領域）で実行されます。そのままでも起動・セットアップは可能ですが、アプリケーションフォルダへの移動を推奨します。
3. **`ndlocr-lite-alt.app`** をダブルクリックして起動します。
4. **未署名アプリの警告が表示された場合**（初回のみ）：
   - **方法 A（GUI）**: 「システム設定」→「プライバシーとセキュリティ」→ 下部の「このまま開く」をクリック。
   - **方法 B（ターミナル）**: 以下のコマンドで隔離属性を解除してからダブルクリックします。
     ```bash
     xattr -dr com.apple.quarantine /Applications/ndlocr-lite-alt.app
     ```
5. 初回起動時は自動でセットアップ画面が開き、プログレスバー付きで Python 3.12 仮想環境・本家 `ndlocr-lite`・ONNX モデルが構成されます（通常 1〜3 分程度、インターネット接続が必要です）。

### Windows（x64）

1. [Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) の最新バージョンから `ndlocr-lite-alt-v*-windows-x64.zip` をダウンロードして、書き込み可能な任意のフォルダ（例: `C:\Apps\ndlocr-lite-alt\`）へ展開します。
2. フォルダ内の **`ndlocr-lite-alt.exe`** をダブルクリックして起動します。
   - Windows Defender SmartScreen の警告が出た場合は、「詳細情報」→「実行」を選択します。
3. 初回起動時に自動でセットアップ画面が開き、`ndlocr-lite-alt.exe` と同列の `venv\` フォルダへ環境と ONNX モデルが自動構築されます。

### 初回起動時の自動構築と保存先

初回ブートストラップでは以下の 5 ステップが自動実行されます：

1. `uv`（高速 Python パッケージマネージャ）の確認・取得
2. Python 3.12 の仮想環境（`venv`）作成
3. 本家 `ndlocr-lite`（`flet` 除外）および依存ライブラリのインストール
4. 同梱ブリッジパッケージ `ndlocr-gpui-bridge` のインストール
5. OCR / 表構造認識用 ONNX モデルの自動ダウンロードと読み込み

各環境のデータ保存先は以下のとおりです：

| 種別 | macOS | Windows |
|---|---|---|
| **Python 仮想環境（`venv`）** | `~/.ndlocr-lite-alt/venv`（またはアプリ同列の `venv`） | `<展開フォルダ>\venv`（書き込み不可時は `%USERPROFILE%\.ndlocr-lite-alt\venv`） |
| **ユーザー設定（`userconf.yaml`）** | `~/Library/Application Support/ndlocr-lite/userconf.yaml` | `%APPDATA%\ndlocr-lite\userconf.yaml` |
| **ONNX モデルキャッシュ** | 本家 `ndlocr-lite` 既定キャッシュ（`~/.cache/ndlocr-lite` 等） | 本家 `ndlocr-lite` 既定キャッシュ |

---

## 使い方（GUI）

### 基本操作（3 ステップ）

1. **Step 1 — 入力ファイルまたはフォルダを選択（自動スキャン & OCR 実行前パラメーター指定）**
   - **「画像またはPDFを選択する」**: 単一の画像（PNG / JPEG / TIFF / BMP / JPEG 2000 等）または単一／複数ページ PDF を選択します。
   - **「フォルダを選択する」**: フォルダ内の画像・PDF を再帰的にまとめて処理対象にします。
   - 読み込み直後に文書全体（最大 24 ページ代表スキャン）を自動解析し、**「縦書き／横書き／混在」および PDF 種別（テキスト埋め込み／ハイブリッド／スキャン）の判別結果**を表示します。OCR を実行する前に、メイン画面上で **書字方向（自動／縦書き／横書き）**・**PDF 処理モード**・**ヘッダー／フッター分離**・**表構造認識** をワンクリックで指定・上書きできます。
2. **Step 2 — 出力先フォルダを選択**
   - 「出力先を選択する」ボタンから保存先フォルダを指定します。
   - ※ 出力先が未設定のまま **Step 3 の「OCR を実行」** を押した場合も、その場で保存先選択ダイアログが開き、選択後すぐに OCR が開始されます。
3. **Step 3 — OCR を実行 & 結果確認**
   - **「OCR を実行」** を押すと処理が進捗バーとともに実行され、右側のプレビュー画面に検出枠（赤枠）付き画像と認識テキスト／Markdown がリアルタイム表示されます。
   - 完了後は「フォルダを開く」ボタンから出力フォルダを直接開けます。処理中でも「キャンセル」ボタンで中断できます。

### 出力フォルダの構成

- **単一ページ（画像 1 枚または 1 ページ PDF）の場合**: 出力先フォルダ直下へ出力します。
- **複数ページ（複数ページ PDF または複数画像フォルダ）の場合**: 元ファイル名／フォルダ名のサブフォルダを自動作成し、**最終成果物**と**途中・詳細ファイル**を 2 階層で整理します。

```text
<出力先フォルダ>/
└── <元ファイル名またはフォルダ名>/
    ├── <元ファイル名>.docx          # 最終アウトプット：Word 統合ファイル（ページ区切り・表・ヘッダー/フッター付）
    ├── <元ファイル名>.md            # 最終アウトプット：Markdown 統合ファイル（YAML フロントマター付）
    ├── <元ファイル名>.txt           # 最終アウトプット：プレーンテキスト統合ファイル
    ├── <元ファイル名>_text.pdf      # （PDF 出力 ON 時）透明テキスト付き PDF
    └── pages/                       # 途中経過・詳細ファイル格納フォルダ
        ├── viz_<ファイル名>_00001.png  # 検出枠可視化画像
        ├── <ファイル名>.json           # 座標・行単位 JSON
        ├── <ファイル名>.xml            # NDL OCR XML
        ├── <ファイル名>_tei.xml        # TEI XML
        └── ...（ページ別ファイル・表 HTML 等）
```

### スマート PDF・表構造・ヘッダー／フッター分離

ヘッダーの **「設定」** パネルから以下のオプションを切り替えられます（変更は `userconf.yaml` に自動保存されます）：

- **文書の書字方向（`writing_direction`）**:
  - `auto`（既定・推奨）: ファイル読み込み時の文書全体スキャン結果（縦書き／横書き）を全ページへ一貫して適用します。
  - `vertical`: 縦書き（右→左、上から下）を強制適用します。縦書き小説 PDF の埋め込みテキスト再構成や、行数の少ない章扉・短行での横書き誤認識を防ぎます。
  - `horizontal`: 横書き（左→右、上から下）を強制適用します。
- **ルビ（フリガナ）の処理（`ruby_mode`）**:
  - `ruby`（既定・推奨）: 縦書き（右側）・横書き（上側）のフリガナ（DEIMv2 `<BLOCK TYPE="ルビ">` を語間余白で単語単位に自動分割して認識＋隣接する小サイズかな行）を親文字へ自動対応付けし、**Word（`.docx`）では Microsoft Word ネイティブの `<w:ruby>`**、**Markdown（`.md`）では `{親文字|ふりがな}`**、**TXT（`.txt`）では `親文字（ふりがな）`** として出力します。
  - `strip`: 本文からフリガナを綺麗に取り除き、本文テキストのみ出力します。
  - `off`: ルビ変換を行わずそのまま出力します。
- **PDF 読み込み方式（`pdf_input_mode`）**:
  - `smart`（既定・推奨）: ページ単位で自動判定。Word 等から出力されたテキスト埋め込みページは OCR せず即時抽出、画像・図表が混在するページは画像領域のみ OCR してテキストと統合、スキャンページは全画面 OCR を実行。
  - `ocr_only`: すべてのページを画像として本家 OCR で処理。
  - `text_only`: 埋め込みテキストのみ高速抽出（OCR モデル不要）。
- **デジタル PDF のレイアウト・表再現（`preserve_layout`、既定 ON）**:
  - Word / Excel 等から生成されたデジタル PDF（DocuSign 等で電子押印された請求書・契約書・帳票を含む）について、PDF 内部のベクター罫線・座標・フォントサイズから **中央寄せ・右寄せ配置**、**左右 2 カラムヘッダー（宛先と発行元）**、**結合セル付き明細表＋数値列の右寄せ**、**見出しサイズ強調** を Word（`.docx`）と Markdown（`.md`）プレビューへ忠実に再現します。
- **表構造認識（`table_structure`）**: 登記簿・申請書・帳票などの表を TableCenterNet で解析し、セル結合（`rowspan` / `colspan`）を保ったまま Word（`.docx`）の表および Markdown / HTML 表として本文中に再現します。
- **ヘッダー・フッター・ページ番号を本文から分離（`strip_headers_footers`、既定 ON）**:
  - DEIMv2 の `柱`・`ノンブル` および上下余白の繰り返しヘッダー・フッター・単独ページ番号を自動検出して本文から分離します（表ブロック内の数値は保護されます）。
  - **Word（`.docx`）**: Word ネイティブのヘッダー・フッター領域へ配置し、ページ番号は Word の自動フィールド（`PAGE` / `NUMPAGES`）として反映します。
  - **Markdown（`.md`）**: 先頭の YAML フロントマター（`header`, `footer`, `page_numbers`）と `<!-- page: N -->` コメントで構造化します。

### 範囲指定 OCR・画面キャプチャ OCR・ショートカット

- **範囲指定 OCR（Crop OCR）**: プレビュー画像上で任意の矩形をドラッグ選択し、その部分だけを即座に OCR できます。
- **画面キャプチャ OCR（Capture OCR）**: デスクトップ画面をキャプチャし、任意の領域を切り抜いて文字起こしできます（macOS では初回のみ「画面収録」権限の許可が必要です）。

| 操作 | macOS | Windows / Linux |
|---|---|---|
| 画像または PDF を選択 | `Cmd + O` | `Ctrl + O` |
| フォルダを選択 | `Cmd + Shift + O` | `Ctrl + Shift + O` |
| 出力先フォルダを選択 | `Cmd + Shift + S` | `Ctrl + Shift + S` |
| OCR を実行 | `Cmd + Enter` | `Ctrl + Enter` |
| 範囲指定 OCR | `Cmd + R` | `Ctrl + R` |
| 画面キャプチャ OCR | `Cmd + Shift + C` | `Ctrl + Shift + C` |
| 設定を開く | `Cmd + ,` | `Ctrl + ,` |
| 前／次のページ | `←` / `→` | `←` / `→` |

---

## 使い方（MCP サーバー：AI エージェント連携）

GUI アプリを一度起動して `venv` を構築したあと、**同じ実行ファイルに `--mcp` を渡すだけ**で、Gemini CLI・Claude Code・Claude Desktop・Cursor・Antigravity などの AI エージェントからローカル日本語 OCR を直接操作できます。

### Claude Code への登録例
```bash
# macOS
claude mcp add ndlocr-lite-alt -- /Applications/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt --mcp

# Windows (PowerShell)
claude mcp add ndlocr-lite-alt -- C:\Apps\ndlocr-lite-alt\ndlocr-lite-alt.exe --mcp
```

### Gemini CLI への登録例
```bash
# macOS
gemini mcp add ndlocr-lite-alt /Applications/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt --mcp

# Windows (PowerShell)
gemini mcp add ndlocr-lite-alt C:\Apps\ndlocr-lite-alt\ndlocr-lite-alt.exe --mcp
```

### JSON 設定例（Claude Desktop / Cursor / Antigravity 等）
```json
{
  "mcpServers": {
    "ndlocr-lite-alt": {
      "command": "/Applications/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt",
      "args": ["--mcp"]
    }
  }
}
```
> Windows の場合は `"command": "C:\\Apps\\ndlocr-lite-alt\\ndlocr-lite-alt.exe"` を指定してください。

### 提供する MCP ツール（全 9 ツール）

| ツール名 | 概要 |
|---|---|
| `get_ocr_status` | NDLOCR-Lite / Alt バージョン、Python `venv` パス、対応拡張子、モデル読込状態を取得 |
| `get_config` | 現在の設定（`userconf.yaml`）および動的設定スキーマを取得 |
| `update_config` | 出力形式・PDF 読み込み方式（`pdf_input_mode`）・解像度・出力先・言語・表構造・ヘッダー／フッター分離などの設定を更新・保存 |
| `ocr_image` | 単一の画像ファイルまたは PDF を OCR し、Markdown / プレーンテキストを返却（`output_dir` 指定時は各種形式のファイルも保存） |
| `ocr_pdf` | 単一・複数ページ PDF をスマート判定（`smart` / `ocr_only` / `text_only`）＋ページ範囲指定（`pages`）で高速抽出・ハイブリッド統合・スキャン OCR |
| `ocr_directory` | フォルダ内の画像・PDF を再帰的に一括処理して `output_dir` へ出力 |
| `ocr_crop` | 画像の矩形領域（`x`, `y`, `width`, `height`）を切り抜いて OCR |
| `ocr_screen_capture` | 現在の画面（全体または指定矩形）をキャプチャして OCR 実行 |
| `check_updates` | GUI 本体（GitHub Releases）および本家 OCR（PyPI）の最新バージョンを確認 |

---

## アップデート手順

本アプリでは **「GUI 本体（NDLOCR-Lite Alt）」** と **「本家 OCR エンジン（PyPI `ndlocr-lite`）」** の 2 つをそれぞれアプリ内からワンクリックで更新できます。

### アプリ内ワンクリック自己アップデート（推奨）

1. アプリを起動すると、バックグラウンドで最新バージョンの有無を自動確認します。
2. 新しいバージョンがある場合、画面上部に **アップデート通知バナー** が表示されます（ヘッダー右上の **「更新を確認」**／**「↑ 更新あり」** ボタンからもいつでも確認できます）。
3. **「GUI を今すぐアップデート」** をクリックすると、以下が自動実行されます：
   - GitHub Releases から対応プラットフォームの最新アーカイブをダウンロード・展開。
   - **macOS**: 隔離属性（`com.apple.quarantine`）を自動解除したうえで安全に差し替え（失敗時は自動ロールバック）して再起動します。`ダウンロード` フォルダ等の AppTranslocation 環境から起動していた場合は、次回から実行許可ダイアログが出ないよう `~/Applications/ndlocr-lite-alt.app` へ自動配置します。
   - **Windows**: 既存の `venv\` フォルダを保持したまま `ndlocr-lite-alt.exe` と同梱リソースを安全に差し替えて再起動します。
4. 更新後の初回起動時に `venv` 内の `py-bridge` バージョン差異を自動検知し、最新ブリッジへ自動同期します（手動コマンド不要）。
5. 本家 `ndlocr-lite` の新バージョンが出た場合は、同じ画面の **「本家 OCR エンジンを更新」** ボタンから `venv` 内の `ndlocr-lite` だけを最新化できます。

### 手動で入れ替える場合

[Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) から最新版をダウンロードして既存アプリを上書きしてください。初回起動時に既存の `venv` はそのまま再利用され、`py-bridge` だけが自動で最新バージョンへ同期されます。

---

## トラブルシューティング

- **macOS で「壊れているため開けません」「開発元を検証できないため開けません」と表示される**:
  ```bash
  xattr -dr com.apple.quarantine /Applications/ndlocr-lite-alt.app
  ```
  を実行してから起動してください。
- **初回セットアップやアップデート後に動作がおかしい**:
  仮想環境フォルダ（macOS: `~/.ndlocr-lite-alt/venv`、Windows: `<展開フォルダ>\venv`）を削除してからアプリを再起動すると、クリーンな状態で自動再構築されます。
- **PDF の文字抽出ではなく全ページを強制的に画像 OCR したい**:
  「設定」から **PDF 読み込み方式（`pdf_input_mode`）** を `ocr_only` に切り替えて実行してください。

---

## 開発者向けビルド & テスト

```bash
# 1. flet 除外の Python 3.12 venv を構築
./scripts/setup_venv.sh ndlocr-lite ./venv

# 2. リリースビルド & バンドル作成（macOS / Linux）
./scripts/build_bundle.sh

# 3. 回帰テスト実行（Rust ユニット/MCP テスト + Python JSON-RPC / PDF / DOCX / MCP バイナリ E2E）
./scripts/run_tests.sh

# 4. 実 ONNX モデル推論を含むフル E2E テスト
NDLOCR_RUN_MODEL_TESTS=1 ./scripts/run_tests.sh
```

---

## ライセンス

- 本リポジトリ（Rust + GPUI フロントエンド、MCP サーバー、Python ブリッジ、および専用オリジナルアイコン）は GPUI のライセンスを継承し、**Apache License, Version 2.0** の下で公開します。詳細は [LICENSE](./LICENSE) を参照してください。
- 実行時に利用する本家 [ndl-lab/ndlocr-lite](https://github.com/ndl-lab/ndlocr-lite) および学習済みモデルには本家のライセンス（CC BY 4.0、DINOv3 ライセンス、DEIMv2 Apache-2.0 等）が適用されます。

## 設計仕様書

詳細なアーキテクチャ・IPC プロトコル・機能仕様は [docs/gpui-frontend-spec.md](./docs/gpui-frontend-spec.md) を参照してください。
