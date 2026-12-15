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

1. [スタートアップガイド（最短 3 分で使い始める）](#スタートアップガイド最短-3-分で使い始める)
   - [Step 1: ダウンロード & 初期セットアップ](#step-1-ダウンロード--初期セットアップ)
   - [Step 2: 画面構成の見方](#step-2-画面構成の見方)
   - [Step 3: はじめての文字起こし](#step-3-はじめての文字起こし)
   - [Step 4: 出力フォルダの構成](#step-4-出力フォルダの構成)
2. [コンセプト：すべてを OCR／AI 推論しないから、正確・高速・軽量](#コンセプトすべてを-ocrai-推論しないから正確高速軽量)
3. [OCR・PDF・出力オプション完全ガイド](#ocrpdf出力オプション完全ガイド)
   - [メイン画面のクイック設定パネル](#メイン画面のクイック設定パネル)
   - [「出力設定」画面の全オプション一覧](#出力設定画面の全オプション一覧)
   - [ユースケース別のおすすめ設定](#ユースケース別のおすすめ設定)
   - [範囲指定 OCR・画面キャプチャ OCR・ショートカット](#範囲指定-ocr画面キャプチャ-ocrショートカット)
4. [MCP サーバー完全ガイド（AI エージェント連携）](#mcp-サーバー完全ガイドai-エージェント連携)
   - [仕組みと事前準備](#仕組みと事前準備)
   - [各 AI クライアントへの登録方法](#各-ai-クライアントへの登録方法)
   - [提供ツール全 9 種とパラメーター詳細](#提供ツール全-9-種とパラメーター詳細)
   - [AI エージェントからの活用例](#ai-エージェントからの活用例)
5. [アップデート手順](#アップデート手順)
6. [アンインストール手順（完全削除）](#アンインストール手順完全削除)
7. [仕組み（アーキテクチャ）・本家との違い・サポート OS](#仕組みアーキテクチャ本家との違いサポート-os)
8. [データ保存先・トラブルシューティング](#データ保存先トラブルシューティング)
9. [開発者向けビルド & テスト](#開発者向けビルド--テスト)
10. [ライセンス](#ライセンス)

---

## スタートアップガイド（最短 3 分で使い始める）

コマンドライン操作なしで、アプリをダブルクリックするだけで環境構築から文字起こしまで完結します。

### Step 1: ダウンロード & 初期セットアップ

#### macOS（Apple Silicon / 最新 macOS — メインサポート）
1. [Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) の最新バージョンから **`ndlocr-lite-alt-v*-macos-arm64.tar.gz`** をダウンロードして展開します。
2. 展開された **`ndlocr-lite-alt.app`** を **`アプリケーション` フォルダ**（`/Applications` または `~/Applications`）へ移動します。
   - ※ `ダウンロード` フォルダのまま起動しても動作しますが、macOS の AppTranslocation（隔離領域）を避けるためアプリケーションフォルダへの移動を推奨します。
3. **`ndlocr-lite-alt.app`** をダブルクリックして起動します。
4. 初回のみ未署名アプリの警告が出た場合は、以下のいずれかで許可します：
   - **GUI で許可**: 「システム設定」→「プライバシーとセキュリティ」→ 下部の「このまま開く」をクリック。
   - **ターミナルで許可**:
     ```bash
     xattr -dr com.apple.quarantine /Applications/ndlocr-lite-alt.app
     ```
5. 初回起動時は自動でセットアップ画面が開き、プログレスバー付きで以下が自動構築されます（通常 1〜3 分・初回のみネット接続が必要）：
   - `uv` → Python 3.12 仮想環境（`~/.ndlocr-lite-alt/venv`）→ 本家 `ndlocr-lite` → `ndlocr-gpui-bridge` → ONNX モデル

#### Windows（x64 — サブサポート）
1. [Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) の最新バージョンから **`ndlocr-lite-alt-v*-windows-x64.zip`** をダウンロードし、書き込み可能なフォルダ（例: `C:\Apps\ndlocr-lite-alt\`）へ展開します。
2. **`ndlocr-lite-alt.exe`** をダブルクリックします（SmartScreen 警告が出た場合は「詳細情報」→「実行」）。
3. 初回起動時に自動でセットアップ画面が開き、実行ファイルと同列の `venv\` に環境が自動構築されます。

---

### Step 2: 画面構成の見方

メイン画面は上から順に 4 つのエリアで構成されています。ファイル読み込み前後でプレビュー領域の高さがずれないよう、**自動判別＆クイック設定パネル**は起動直後から（ファイル未選択時はグレーアウト状態で）常時表示されます。

```text
+------------------------------------------------------------------------------+
| [日本語/English]  [NDLOCR-Lite Alt v0.3.x / Engine v2.x]  [更新を確認] [ライセンス]  Python |
+------------------------------------------------------------------------------+
| ① 入力行                                                                     |
|   [画像またはPDFを選択する] [フォルダを選択する]  対象パス: ...   | [キャプチャーモード] |
+------------------------------------------------------------------------------+
| ② 出力先 ＆ OCR 実行行                                                        |
|   [出力先を選択] 出力先: ... [フォルダを開く] [出力設定] | [OCR] [OCR中断] [Crop&OCR] |
|   [======== 進捗バー ========] ステータス表示            [✓] 認識結果を可視化して保存 |
+------------------------------------------------------------------------------+
| ③ 自動判別 ＆ クイック設定パネル（ファイル未選択時はグレーアウト表示）          |
|   自動判別: テキストPDF / 縦書き（957ページ）...                              |
|   PDF: [スマート] [全ページOCR] [テキスト抽出]   書字方向: [自動] [縦書き] [横書き] |
|   ルビ: [付与] [除去] [そのまま]   その他: [レイアウト再現] [ヘッダー/フッター分離] [透かし除去] [表構造] |
+------------------------------------------------------------------------------+
| ④ プレビュー領域（左: 自動フィット画像＋赤枠 ／ 右: テキスト・Markdown 表示）    |
|   [前の画像] [次の画像]  ページ名 (1/10)                [-][100%][+][1:1]     |
|   +--------------------------+  +------------------------------------------+ |
|   |   入力画像／赤枠可視化     |  | [✓] 整形表示（Markdown）       [コピー]   | |
|   | （100%時は全体フィット）   |  | 認識結果テキスト / Markdown              | |
|   +--------------------------+  +------------------------------------------+ |
+------------------------------------------------------------------------------+
```

---

### Step 3: はじめての文字起こし

1. **① 入力を選ぶ**:
   - **「画像またはPDFを選択する」** から処理したい画像（PNG / JPEG / TIFF / BMP / WebP / JP2 等）または PDF を選びます。フォルダごと一括処理したい場合は **「フォルダを選択する」** を使います。
   - 読み込み直後に文書全体（最大 24 ページ代表スキャン）を自動解析し、③ のパネルに **PDF 種別（テキスト埋め込み／ハイブリッド／スキャン）** と **書字方向（縦書き／横書き）** の判別結果が表示されます。必要に応じてここでワンクリック上書きできます。
2. **② 出力先を選ぶ**:
   - **「出力先を選択」** から結果ファイルの保存先フォルダを指定します。
   - ※ 出力先が未設定のまま **「OCR」** を押しても、その場で保存先ダイアログが開き、選択後すぐ実行されます。
3. **「OCR」を押して実行**:
   - 進捗バーとともに処理が進み、④ のプレビューに赤枠付き画像とテキスト／Markdown が表示されます。
   - 完了後は **「フォルダを開く」** から保存先フォルダを直接開けます（処理中でも **「OCR中断」** でキャンセル可能）。

---

### Step 4: 出力フォルダの構成

- **単一ページ（画像 1 枚または 1 ページ PDF）**: 出力先フォルダ直下に出力します。
- **複数ページ（複数ページ PDF または複数画像フォルダ）**: 元ファイル名（またはフォルダ名）のサブフォルダを自動作成し、**統合済みの最終成果物**と**途中・詳細ファイル**を 2 階層で整理します。

```text
<出力先フォルダ>/
└── <元ファイル名またはフォルダ名>/
    ├── <元ファイル名>.docx          # 最終アウトプット：Word 統合ファイル（ページ区切り・表・ルビ・ヘッダー/フッター付）
    ├── <元ファイル名>.md            # 最終アウトプット：Markdown 統合ファイル（YAML フロントマター付）
    ├── <元ファイル名>.txt           # 最終アウトプット：プレーンテキスト統合ファイル
    ├── <元ファイル名>_text.pdf      # （透明テキスト付PDF ON 時）結合済み検索可能 PDF
    └── pages/                       # 途中経過・詳細ファイル格納フォルダ
        ├── viz_<ファイル名>_00001.png  # 検出枠（赤枠）可視化画像
        ├── <ファイル名>.json           # 座標・行単位 JSON
        ├── <ファイル名>.xml            # NDL OCR XML
        ├── <ファイル名>_tei.xml        # TEI XML
        └── ...（ページ別ファイル・表 HTML 等）
```

---

## コンセプト：すべてを OCR／AI 推論しないから、正確・高速・軽量

本アプリは見た目は OCR アプリですが、**実際にはすべてのページを闇雲に OCR／AI 推論しているわけではありません**。

- **テキスト埋め込み PDF（Word・Excel・電子書籍・DocuSign 押印済み請求書・公的書類 PDF 等）**:
  - 画像化や AI OCR を行わず、C++ ネイティブの PDFium から文字ボックス・フォントサイズ階層・ベクター罫線を直接読み取ります。縦書きの読み順（右→左）、ルビ（フリガナ）、ヘッダー／フッター、請求書の表や右寄せ配置も幾何学的に高精度に復元します。
- **テキスト＋画像が混在するハイブリッド PDF**:
  - テキスト部分は直接抽出し、**埋め込まれた図表・スクリーンショット・押印済みスキャン画像領域だけ**をピンポイントで OCR して統合します。
- **スキャン画像 PDF・写真・画像ファイル**:
  - 必要なページ・領域に対してのみ本家 `ndlocr-lite` の軽量 ONNX モデルでローカル OCR を実行します。

**AI／LLM や重い推論処理への依存を最小限に抑える設計**により、次の 3 つの実用的メリットを実現しています：

1. **圧倒的な正確性**: 埋め込みテキストからは誤認識やハルシネーションが原理上ゼロ。元の文字を忠実に取得できます。
2. **高速な文字起こし**: 数百ページのデジタル PDF（例: 957 ページの小説や 558 ページの洋書）でもモデル読み込みなし・十数秒程度で完了します。
3. **高スペック PC 不要（完全ローカル完結）**: GPU や大容量メモリ、外部クラウド API を必要とせず、省電力ノート PC（Surface Go 等の軽量 Windows PC や一般の Mac）でも快適に動作します。

---

## OCR・PDF・出力オプション完全ガイド

本アプリの設定は **「メイン画面のクイック設定パネル」** と **「出力設定モーダル」** の 2 か所から変更でき、変更内容はすべて `userconf.yaml` に自動保存されます。

### メイン画面のクイック設定パネル

入力ファイルを読み込むと有効化され、OCR 実行前にワンクリックで切り替えられます（非 PDF 画像のときは PDF 専用項目のみグレーアウト）。

#### 1 行目：`PDF:` → `書字方向:`

- **`PDF:`（PDF 読み込み方式 / `pdf_input_mode`）**
  | 選択肢 | 設定値 | 動作と使い分け |
  |---|---|---|
  | **スマート**（既定・推奨） | `smart` | ページ単位で自動分類。テキスト埋め込みページは OCR せず即時抽出、画像混在ページは画像領域のみ OCR 統合、スキャンページは全画面 OCR を実行します。 |
  | **全ページOCR** | `ocr_only` | 埋め込みテキストを使わず、全ページを画像化して本家 `ndlocr-lite` で OCR します。埋め込み文字が文字化けしている粗悪な PDF で有効です。 |
  | **テキスト抽出** | `text_only` | 埋め込みテキストのみを高速抽出します（OCR モデルを読み込みません）。デジタル PDF から最速で文字を取り出したいときに最適です。 |

- **`書字方向:`（`writing_direction`）**
  | 選択肢 | 設定値 | 動作と使い分け |
  |---|---|---|
  | **自動**（既定・推奨） | `auto` | ファイル読み込み時の文書全体スキャン結果（`→縦書き` / `→横書き`）を全ページへ一貫適用します。 |
  | **縦書き (右→左)** | `vertical` | 縦書きの読み順（右列→左列、上から下）を強制します。行数の少ない章扉や短行が多い縦書き小説で横書き誤判定を防ぎたいときに指定します。 |
  | **横書き (左→右)** | `horizontal` | 横書きの読み順（上から下、左→右）を強制します。ビジネス文書・技術書・欧文 PDF で確実に横書き処理したいときに指定します。 |

#### 2 行目：`ルビ:` → `その他:`

- **`ルビ:`（フリガナの処理 / `ruby_mode`）**
  | 選択肢 | 設定値 | Word (`.docx`) | Markdown (`.md`) | TXT (`.txt`) | 用途 |
  |---|---|---|---|---|---|
  | **付与**（既定・推奨） | `ruby` | ネイティブ `<w:ruby>`（Word のルビ機能） | `{吾輩\|わがはい}` | `吾輩（わがはい）` | 小説・古典・教科書など、フリガナを残したい場合 |
  | **除去** | `strip` | `吾輩`（本文のみ） | `吾輩`（本文のみ） | `吾輩`（本文のみ） | 検索・翻訳・AI 要約用にフリガナを綺麗に取り除きたい場合 |
  | **そのまま** | `off` | ルビ変換せずそのまま | ルビ変換せずそのまま | ルビ変換せずそのまま | 検出された行を無加工でそのまま出したい場合 |

  > **高精度化の仕組み**: 縦書き（右側）・横書き（上側）の両方に対応。デジタル PDF では文字単位ボックス＋フォントサイズ階層で本文とルビを分離し、スキャン画像では DEIMv2 の `<BLOCK TYPE="ルビ">` を語間余白で単語単位に自動分割＋拡大認識して親文字へ対応付けます。

- **`その他:`（構造・レイアウト再現トグル）**
  - **`レイアウト再現`（`preserve_layout`、既定 ON / PDF 専用）**:
    - Word / Excel 等から生成されたデジタル PDF（DocuSign 等で電子押印された請求書・見積書・契約書を含む）に対し、PDF 内部の座標・フォントサイズ・ベクター罫線から以下を再現します（縦書き文書では自動的に通常フローを維持します）：
      - **中央揃え・右寄せ・左寄せ**（Word `<w:jc>` / Markdown `<h1 align="center">`, `<div align="right">`）
      - **左右 2 カラムヘッダー**（左に宛先、右に発行日・発行元が並ぶ書式を Word 枠なし 2 列テーブル／Markdown テーブルで再現）
      - **ベクター罫線テーブル**（`colspan` / `rowspan` のセル結合、網掛けヘッダー、金額・数量列の右寄せ `---:`）
      - **見出しサイズ階層**
  - **`ヘッダー/フッター分離`（`strip_headers_footers`、既定 ON）**:
    - 柱（ランニングヘッダー）・ノンブル・上下余白の繰り返しヘッダー／フッター・単独ページ番号を本文から自動分離します（表ブロック内の数値は保護されます）。
    - **Word (`.docx`)**: Word ネイティブのヘッダー／フッター領域へ配置し、ページ番号は自動フィールド（`PAGE` / `NUMPAGES`）として設定します。
    - **Markdown (`.md`)**: 先頭の YAML フロントマター（`header`, `footer`, `page_numbers`）および `<!-- page: N -->` コメントとして構造化します。
  - **`透かし除去`（`remove_watermark`、既定 OFF）**:
    - 履歴事項全部証明書（登記簿謄本）・住民票・課税証明書などのスキャン PDF／画像に含まれる **淡色カラー地紋（薄緑・青緑の「法務局」「複写」等）・薄いグレーのコピー防止網掛け・文字に重なる赤い印影** を OpenCV 前処理で自動消去し、濃い黒文字と黒罫線だけを鮮明に残してから本家 OCR へ渡します。
  - **`表構造`（`table_structure`、既定 ON）**:
    - 登記簿（履歴事項全部証明書）・申請書・帳票などのスキャン画像で、**縦・横の実線罫線グリッドを OpenCV で直接抽出** して `rowspan` / `colspan`（長い複数行結合セルや右列内の横仕切り線）を忠実に Word の表・Markdown 表へ復元します（履歴事項の **抹消下線** は縦罫線に接続しないため表境界と誤認せず保護されます）。罫線のない一般の表は本家の `TableCenterNet` で解析します。

> **自動ノイズ除去・高精度再認識（設定不要・既定で有効）**:
> - **擬似区切り線・破線・下線の誤認識除去**: 登記簿の枠内にある `ーーーーーーーー` や破線・抹消下線を OCR が意味不明な文字列（`TO TO TO...` 等）に誤認識しないよう、行画像の縦ストローク厚み・直線性解析により自動除外します。
> - **QR コード・印鑑の自動除外（`exclude_qr_and_stamps`、既定 ON）**: 登記簿末尾の QR コードや印鑑（朱印・角印・丸印）を OCR 前に自動マスクします。**カラーのスキャン／PDF では赤色インクのピクセルだけを消去するため、請求書の社名の上に押印された赤い角印・丸印の下にある黒い社名文字はそのまま鮮明に残ります**（※ 白黒スキャンで社名の末尾文字と角印が完全に重なって欠ける場合は、「出力設定」画面から本項目を OFF に切り替えられます）。
> - **広域フッター分割＆広い字間（均等割付・全角スペース空け）の自動再認識**: 登記簿フッター（`整理番号 今xxxxx   *下線のあるものは抹消事項であることを示す   1/3`）のような横長多段行を広い空白で自動分割して個別に認識し、さらに請求書の `御　請　求　書` や登記簿の `商　号` のように文字間が広く空いた日本語行は認識用の仮画像上で字間を自然な間隔へ自動調整して再認識します（通常の日本語行や英語・フランス語等の欧文スペースには一切影響しません）。

---

### 「出力設定」画面の全オプション一覧

② 出力先＆OCR 行の **「出力設定」** ボタン（または `Cmd + ,` / `Ctrl + ,`）から全項目を設定できます。

#### 1. 出力形式（Output Formats）

| オプション（キー名） | 既定値 | 説明 |
|---|---|---|
| **TXT** (`txt`) | `ON` | プレーンテキスト出力。ルビ付与時は `親文字（ふりがな）` 形式で出力。複数ページ時は統合 `.txt` を生成。 |
| **Markdown** (`markdown`) | `ON` | Markdown（`.md`）出力。見出し・表・ルビ `{親文字\|ふりがな}`・YAML フロントマター・配置タグを反映。不要なバックスラッシュエスケープ（`\!` や行中 `\-` 等）は自動クリーンアップされます。 |
| **Word（.docx）** (`docx`) | `ON` | Microsoft Word 形式の統合ドキュメントを出力。複数ページは改ページ付きで結合され、ネイティブの表（結合セル・右寄せ）・ルビ（`<w:ruby>`）・ヘッダー／フッター・自動ページ番号を反映します。 |
| **JSON** (`json`) | `ON` | 各行の認識文字列・座標・信頼度等を含む構造化 JSON（本家形式）。 |
| **HTML** (`html`) | `OFF` | HTML 形式の出力。表構造認識有効時は表の個別 HTML も生成されます。 |
| **XML** (`xml`) | `ON` | NDL OCR 準拠の `<OCRDATASET>` / `<PAGE>` / `<LINE>` XML（本家形式）。 |
| **TEI** (`tei`) | `ON` | 人文学向けマークアップ規格 TEI XML 形式（本家 `ndlkoten2tei` 変換）。 |
| **テキストDAISY** (`text_daisy`) | `OFF` | 視覚障害者向け電子図書規格 DAISY 3（Text DAISY）形式で出力します。 |
| **認識結果を可視化して保存** (`visualize`) | `ON` | 検出された行の赤枠を重ねた可視化画像（`viz_*.png`）を保存します（メイン画面②行目のチェックボックスからも切替可能）。 |

#### 2. PDF 関連設定（PDF Settings）

| オプション（キー名） | 既定値 | 説明 |
|---|---|---|
| **PDF の読み込み方式** (`pdf_input_mode`) | `smart` | `smart`（自動判定）/ `ocr_only`（全ページOCR）/ `text_only`（テキスト抽出のみ）。 |
| **デジタル PDF のレイアウト・表再現** (`preserve_layout`) | `ON` | デジタル PDF のベクター罫線表・右寄せ/中央寄せ・2カラムヘッダー・見出しを Word / Markdown に再現。 |
| **透明テキスト付 PDF** (`pdf`) | `OFF` | 元画像の上に検索・コピー可能な透明テキスト層を重ねた PDF（`*_text.pdf`）を生成します。 |
| **PDF の出力解像度** (`pdf_resolution`) | `300 dpi` | 透明テキスト付 PDF 生成時の解像度（`72`〜`1200 dpi`、`pdf: ON` 時に有効）。 |
| **PDF に青色で文字を重ねる** (`pdf_viztxt`) | `OFF` | 透明テキストの位置確認用に、テキストを青色可視文字で重ねます（`pdf: ON` 時に有効）。 |
| **出力ファイルを 1 つの PDF にまとめる** (`pdf_merge`) | `ON` | 複数画像・複数ページを 1 つの `*_text.pdf` に結合します（`pdf: ON` 時に有効）。 |
| **複数ページ PDF のページ毎ファイルも個別出力する** (`pdf_page_output`) | `OFF` | ON にすると、統合ファイルに加えて 1 ページごとの `.txt` / `.json` / `.xml` / `.tei` / `.html` も `pages/` フォルダへ個別保存します。 |

#### 3. 追加の認識オプション（Additional Settings）

| オプション（キー名） | 既定値 | 説明 |
|---|---|---|
| **文書の書字方向** (`writing_direction`) | `auto` | `auto` / `vertical` / `horizontal`。 |
| **ルビ（フリガナ）の処理** (`ruby_mode`) | `ruby` | `ruby`（付与）/ `strip`（除去）/ `off`（そのまま）。 |
| **ヘッダー・フッター・ページ番号を本文から分離** (`strip_headers_footers`) | `ON` | 柱・ノンブル・繰り返しヘッダー／フッターを本文から自動分離。 |
| **透かし・地紋を除去** (`remove_watermark`) | `OFF` | 履歴事項全部証明書・住民票等の淡色地紋（薄緑・薄灰の「法務局」模様やコピー防止網掛け）や印影を前処理で除去し、黒文字・黒罫線だけを鮮明化して OCR します。 |
| **QR コード・印鑑を文字起こし対象から除外** (`exclude_qr_and_stamps`) | `ON` | 登記簿末尾の QR コードおよび朱印・角印・丸印を OCR 前に自動マスクし、誤認識ゴミ文字の混入を防ぎます。カラー文書では赤色インクのみを除去するため社名に重なる黒文字は保持されます（白黒スキャンで社名と角印が重なり文字が欠ける場合は OFF にしてください）。 |
| **異体字・旧字体の包摂処理** (`character_inclusion`) | `OFF` | 本家 `ndlocr-lite` の包摂処理を有効にし、旧字体・異体字を常用漢字等へ正規化します（古典籍・戦前資料の検索性向上に有効）。 |
| **表構造の推定（HTML 出力）** (`table_structure`) | `ON` | スキャン画像の実線罫線グリッド直接復元（履歴事項全部証明書等の大型結合セル表向け・抹消下線保護）および `TableCenterNet` による表構造認識を有効化します。 |

---

### ユースケース別のおすすめ設定

| 対象文書 | PDF | 書字方向 | ルビ | その他 | 出力形式のおすすめ |
|---|---|---|---|---|---|
| **請求書・契約書（Word / Excel → PDF・DocuSign 押印）** | `スマート` | `自動`（横書き） | `そのまま` | レイアウト再現 **ON** / 表構造 **ON** | Word (`.docx`) + Markdown |
| **縦書きの小説・電子書籍 PDF（青空文庫等）** | `スマート` | `自動`（縦書き） | `付与`（または `除去`） | ヘッダー/フッター分離 **ON** | Word (`.docx`) + Markdown + TXT |
| **スキャンした履歴事項全部証明書・登記簿・公的帳票** | `スマート`（または `全ページOCR`） | `横書き` | `除去`（または `そのまま`） | **透かし除去 ON** / **表構造 ON** / ヘッダー/フッター分離 ON | Word (`.docx`) + Markdown |
| **古典籍・戦前の旧字体資料** | `全ページOCR` | `縦書き` | `付与` | 異体字・旧字体包摂 **ON** | TXT + TEI / XML + 透明テキスト付 PDF |
| **英語・フランス語等の欧文書籍 PDF** | `スマート` | `横書き` | `オフ` | ヘッダー/フッター分離 **ON** | Markdown + TXT + Word (`.docx`) |

---

### 範囲指定 OCR・画面キャプチャ OCR・ショートカット

- **範囲指定 OCR（`Crop&OCR`）**: プレビュー中の画像上で任意の矩形をドラッグ選択し、その領域だけを即座に OCR します。
- **画面キャプチャ OCR（`キャプチャーモード`）**: 入力行の右端にある **「キャプチャーモード」** からデスクトップ画面を撮影し、ドラッグで切り抜いた領域をその場で文字起こしできます（macOS では初回のみ「画面収録」権限の許可が必要です）。

| 操作 | macOS | Windows / Linux |
|---|---|---|
| 画像または PDF を選択 | `Cmd + O` | `Ctrl + O` |
| フォルダを選択 | `Cmd + Shift + O` | `Ctrl + Shift + O` |
| 出力先フォルダを選択 | `Cmd + Shift + S` | `Ctrl + Shift + S` |
| OCR を実行 | `Cmd + Enter` | `Ctrl + Enter` |
| 範囲指定 OCR（Crop&OCR） | `Cmd + R` | `Ctrl + R` |
| 画面キャプチャ OCR | `Cmd + Shift + C` | `Ctrl + Shift + C` |
| 出力設定を開く | `Cmd + ,` | `Ctrl + ,` |
| 前／次のページへ移動 | `←` / `→` | `←` / `→` |

---

## MCP サーバー完全ガイド（AI エージェント連携）

### 仕組みと事前準備

- **GUI ウィンドウを開かずに**、同じ実行ファイルに **`--mcp`** 引数を渡すことで **Model Context Protocol（MCP / stdio JSON-RPC 2.0）サーバー** として動作します。
- Claude Code・Gemini CLI・Claude Desktop・Cursor・Antigravity などの AI エージェントからバックグラウンドで自動起動され、ローカル完結・無料・高速に OCR／PDF 抽出を実行できます。
- **事前準備**: MCP を使う前に **GUI アプリを 1 回だけ起動して初回セットアップ（`venv` 構築）を完了** させてください。以降は GUI を閉じたままでも MCP サーバーから自動で同じ `venv` を利用します。
- テキスト埋め込み PDF を `smart` または `text_only` で抽出する場合は、MCP 側でも OCR モデルを読み込まず即時返却するため非常に高速です。

### 各 AI クライアントへの登録方法

#### Claude Code
```bash
# macOS（/Applications に配置した場合）
claude mcp add ndlocr-lite-alt -- /Applications/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt --mcp

# Windows（PowerShell）
claude mcp add ndlocr-lite-alt -- C:\Apps\ndlocr-lite-alt\ndlocr-lite-alt.exe --mcp
```
登録確認: `claude mcp list`

#### Gemini CLI
```bash
# macOS
gemini mcp add ndlocr-lite-alt /Applications/ndlocr-lite-alt.app/Contents/MacOS/ndlocr-lite-alt --mcp

# Windows（PowerShell）
gemini mcp add ndlocr-lite-alt C:\Apps\ndlocr-lite-alt\ndlocr-lite-alt.exe --mcp
```

#### Claude Desktop / Cursor / Antigravity 等の JSON 設定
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

---

### 提供ツール全 9 種とパラメーター詳細

| ツール名 | 用途 | 主なパラメーター（* は必須） |
|---|---|---|
| **`ocr_image`** | 単一の画像ファイルまたは PDF を文字起こしし、Markdown / テキストを返却 | `path`*, `output_dir`, `format` (`markdown`\|`text`\|`both`), `pdf_mode` (`smart`\|`ocr_only`\|`text_only`), `writing_direction` (`auto`\|`vertical`\|`horizontal`), `ruby_mode` (`ruby`\|`strip`\|`off`), `preserve_layout` (`bool`), `remove_watermark` (`bool`), `exclude_qr_and_stamps` (`bool`, 既定 `true`), `pages` (例: `"1-3,5"`), `character_inclusion`, `table_structure`, `save_outputs` |
| **`ocr_pdf`** | 単一・複数ページ PDF をスマート判定＋ページ範囲指定で高速抽出・ハイブリッド統合・スキャン OCR | `path`*, `pdf_mode` (既定 `smart`), `writing_direction` (既定 `auto`), `ruby_mode` (既定 `ruby`), `preserve_layout` (既定 `true`), `remove_watermark` (既定 `false`), `exclude_qr_and_stamps` (既定 `true`), `pages` (例: `"1-5,10"`), `output_dir`, `format`, `character_inclusion`, `table_structure`, `save_outputs` |
| **`ocr_directory`** | フォルダ内の画像・PDF を再帰的に一括処理して `output_dir` へ出力 | `path`*, `output_dir`*, `format`, `pdf_mode`, `writing_direction`, `ruby_mode`, `remove_watermark`, `exclude_qr_and_stamps`, `character_inclusion`, `table_structure`, `save_outputs` |
| **`ocr_crop`** | 画像の矩形領域を切り抜いて OCR | `image_path`*, `x`*, `y`*, `width`* (>10), `height`* (>0), `output_dir`, `format`, `character_inclusion`, `table_structure` |
| **`ocr_screen_capture`** | 現在のデスクトップ画面（全体または指定矩形）をキャプチャして OCR | `x`, `y`, `width`, `height`, `output_dir`, `format`, `table_structure` |
| **`get_ocr_status`** | GUI / 本家エンジンバージョン、`venv` パス、対応拡張子、モデル読込状態・機能一覧を取得 | なし |
| **`get_config`** | 現在の永続設定（`userconf.yaml`）と動的設定スキーマを取得 | なし |
| **`update_config`** | `userconf.yaml` の設定項目を更新・永続化 | `patch`*（更新するキーと値の JSON オブジェクト） |
| **`check_updates`** | GitHub Releases（GUI 本体）と PyPI（本家 `ndlocr-lite`）の最新版を確認 | なし |

> **ファイル保存の挙動**: `ocr_image` / `ocr_pdf` / `ocr_crop` / `ocr_screen_capture` で `output_dir` を省略すると、ディスクへファイルを書き出さずテキスト／Markdown のみを軽量に返します。Word（`.docx`）や Markdown ファイルを保存したい場合は `output_dir`（必要に応じて `save_outputs: {"docx": true, "markdown": true, "txt": true}`）を指定します。

---

### AI エージェントからの活用例

Claude Code や Gemini CLI にそのまま日本語で指示するだけで、適切な MCP ツールとパラメーターが自動呼び出しされます：

- **請求書 PDF を Word 変換＆金額集計**:
  > 「`~/Downloads/invoice.pdf` を `ndlocr-lite-alt` の `ocr_pdf` でレイアウト再現 ON のまま読み取って、明細テーブルと合計金額を確認して。Word ファイルも `~/Desktop/out` に保存して」
- **縦書き小説 PDF の特定ページだけルビ付き抽出**:
  > 「`~/Downloads/novel.pdf` の 3〜5 ページを縦書き・ルビ付与で `ocr_pdf` を使って文字起こしして」
- **フォルダ内のスキャン資料を一括変換**:
  > 「`~/Documents/scans` フォルダ内の画像と PDF を `ocr_directory` で一括 OCR して `~/Documents/ocr_out` に保存して」
- **画面に表示中のエラーや表を読み取り**:
  > 「`ocr_screen_capture` で今の画面をキャプチャしてテキストを読み取って」

---

## アップデート手順

本アプリでは **「GUI 本体（NDLOCR-Lite Alt）」** と **「本家 OCR エンジン（PyPI `ndlocr-lite`）」** の 2 つをそれぞれアプリ内からワンクリックで更新できます。

### アプリ内ワンクリック自己アップデート（推奨）

1. アプリを起動すると、バックグラウンドで最新バージョンの有無を自動確認します。
2. 新しいバージョンがある場合、画面上部に **アップデート通知バナー** が表示されます（ヘッダーの **「更新を確認」**／**「↑ 更新あり」** ボタンからもいつでも開けます）。
3. **「今すぐ更新して再起動」** をクリックすると以下が自動実行されます：
   - GitHub Releases から対応プラットフォームの最新アーカイブをダウンロード・展開。
   - **macOS**: 隔離属性（`com.apple.quarantine`）を自動解除したうえで安全に差し替え（失敗時は自動ロールバック）して再起動します。`ダウンロード` フォルダ等の AppTranslocation 環境から起動していた場合は、次回から実行許可が不要になるよう `~/Applications/ndlocr-lite-alt.app` へ自動配置します。
   - **Windows**: 既存の `venv\` フォルダを保持したまま `ndlocr-lite-alt.exe` と同梱リソースを安全に差し替えて再起動します。
4. 更新後の初回起動時に `venv` 内の `py-bridge` バージョン差異を自動検知し、最新ブリッジへ自動同期します。
5. 本家 `ndlocr-lite` の新バージョンが出た場合は、同じモーダルの **「OCR 本体をアップデート (venv 内更新)」** ボタンから `venv` 内の `ndlocr-lite` だけを最新化できます。

### 手動で入れ替える場合

[Releases](https://github.com/kh813/ndlocr-lite-gpui/releases) から最新版をダウンロードして既存アプリを上書きしてください。初回起動時に既存の `venv` はそのまま再利用され、`py-bridge` だけが自動で最新バージョンへ同期されます。

---

## アンインストール手順（完全削除）

本アプリはシステム領域やレジストリを変更しないため、アプリ本体と関連フォルダを削除するだけで完全にアンインストールできます。

### macOS

1. **アプリ本体を削除**: `/Applications/ndlocr-lite-alt.app`（または `~/Applications/ndlocr-lite-alt.app`）をゴミ箱へ移動します。
2. **仮想環境・キャッシュ等を削除**（ターミナルで一括削除する場合）:
   ```bash
   # アプリ専用の仮想環境・uv・一時ファイル（必須）
   rm -rf ~/.ndlocr-lite-alt

   # 旧バージョン（v0.1.x）を使用していた場合のみ存在するフォルダ
   rm -rf ~/Library/Application\ Support/ndlocr-lite-gpui

   # 設定ファイル・モデルキャッシュ（本家 ndlocr-lite と共有。本家を併用している場合は削除しないでください）
   rm -rf ~/Library/Application\ Support/ndlocr-lite
   rm -rf ~/Library/Caches/ndlocr-lite
   rm -rf ~/.cache/ndlocr-lite
   ```
   - ※ アプリと同じフォルダに `venv` がある場合は、その `venv` フォルダもあわせて削除してください。

### Windows

1. **アプリ本体を削除**: 展開したフォルダごと削除します（例: `C:\Apps\ndlocr-lite-alt\`。フォルダ内の `venv\` や ONNX モデルもまとめて削除されます）。
2. **ユーザーフォルダ内の関連データを削除**（PowerShell で一括削除する場合）:
   ```powershell
   # 書き込み不可フォルダ起動時に作成されるフォールバック仮想環境・一時ファイル
   Remove-Item -Recurse -Force "$env:USERPROFILE\.ndlocr-lite-alt" -ErrorAction SilentlyContinue

   # 旧バージョン（v0.1.x）を使用していた場合のみ存在するフォルダ
   Remove-Item -Recurse -Force "$env:LOCALAPPDATA\ndlocr-lite-gpui" -ErrorAction SilentlyContinue

   # 設定ファイル・モデルキャッシュ（本家 ndlocr-lite と共有。本家を併用している場合は削除しないでください）
   Remove-Item -Recurse -Force "$env:APPDATA\ndlocr-lite" -ErrorAction SilentlyContinue
   Remove-Item -Recurse -Force "$env:LOCALAPPDATA\ndlocr-lite" -ErrorAction SilentlyContinue
   ```

### MCP サーバーの登録を解除する場合（登録していた方のみ）

```bash
# Claude Code
claude mcp remove ndlocr-lite-alt

# Gemini CLI
gemini mcp remove ndlocr-lite-alt
```
> Claude Desktop / Cursor / Antigravity 等の JSON 設定ファイルへ手動追記していた場合は、`"mcpServers"` 内の `"ndlocr-lite-alt"` エントリを削除してください。

---

## 仕組み（アーキテクチャ）・本家との違い・サポート OS

### サポート対象 OS

| OS | サポート区分 | 配布物・位置づけ |
|---|---|---|
| **macOS**（Apple Silicon / 最新 macOS） | **メインサポート（Primary）** | ビルド済み `ndlocr-lite-alt.app`（`.tar.gz`）をリリース配布。本家 Flet 版が起動できない最新 macOS 環境向けの代替フロントエンド。 |
| **Windows**（x64） | **サブサポート（Secondary）** | GitHub Actions でビルド済み `ndlocr-lite-alt.exe`（`.zip`）をリリース配布。ネイティブ高速起動・スマート PDF・MCP サーバー用途向け。 |
| **Linux** | **Best-effort** | ソースからビルド可能。 |

### アーキテクチャ

本家 `ndl-lab/ndlocr-lite` の GUI は Flutter ベースの **Flet** で実装されており、最新の macOS ではランタイム互換性の都合で起動できないケースがあります。一方で OCR コアは純粋な Python + ONNX Runtime で問題なく動作するため、**ネイティブ GUI／MCP 層（Rust + GPUI）** と **Python OCR バックエンド層（無改変の本家 `ndlocr-lite`）** をプロセス分離しています。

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
|  - スマート PDF・レイアウト/ベクター表復元・ルビ・Word (.docx) 生成  |
|  - 文書全体スキャン・ヘッダー／フッター・ページ番号自動分離          |
+------------------------------+------------------------------------+
                               | 直接 import（無改変）
+------------------------------v------------------------------------+
|  本家 ndl-lab/ndlocr-lite（PyPI パッケージ） + ONNX Runtime         |
|  - DEIMv2 / PARSeq / TableCenterNet / 読み順整序 / XML・TEI・PDF   |
+-------------------------------------------------------------------+
```

### 本家 `ndlocr-lite` との違い

| 機能・観点 | 本家 `ndl-lab/ndlocr-lite` | `NDLOCR-Lite Alt`（本アプリ） |
|---|---|---|
| **GUI 実装** | Python + Flet（Flutter） | **Rust + GPUI**（ネイティブ描画） |
| **最新 macOS（macOS 27 等）** | Flet ランタイム都合で起動不可の場合あり | **ネイティブ起動に対応** |
| **OCR エンジン・学習済みモデル** | DEIMv2 + PARSeq + TableCenterNet | **本家と完全同一**（PyPI の本家パッケージを無改変利用） |
| **PDF 処理** | 全ページを画像化して OCR 実行 | **スマート PDF 処理**（テキスト直接抽出／ハイブリッド画像部のみ OCR／スキャン逐次 OCR） |
| **デジタル PDF レイアウト・表再現** | なし | **ベクター罫線表（`rowspan` / `colspan`・数値右寄せ）・中央/右寄せ・左右 2 カラム・見出し**を Word / Markdown に再現 |
| **複数ページの出力整理** | 出力先フォルダへフラット出力 | **`<出力先>/<元ファイル名>/` に統合済み最終ファイル、`<出力先>/<元ファイル名>/pages/` に途中・詳細ファイルを自動整理** |
| **Word（`.docx`）統合出力** | なし | **ページ区切り・表・ネイティブルビ・ヘッダー/フッター・自動ページ番号付き `.docx` を出力** |
| **ヘッダー・フッター・ページ番号** | 本文行と混在 | **本文から自動分離**（Word ヘッダー/フッター＋`PAGE/NUMPAGES`、Markdown YAML フロントマター） |
| **ルビ（フリガナ）対応** | `block_rubi` の XML 出力のみ | **縦書き・横書き両対応の自動付与**（Word `<w:ruby>` / Markdown `{親\|ルビ}` / TXT `親（ルビ）`、`付与`/`除去`/`そのまま`切替） |
| **書字方向（縦書き／横書き）** | ページ個別判定のみ | **OCR 前の文書全体自動スキャン＋ワンクリック手動指定**（狭行間の欧文書籍にも対応） |
| **AI エージェント連携（MCP）** | なし | **MCP サーバー内蔵（`--mcp`）**、全 9 ツール対応 |
| **アップデート** | 手動再ダウンロード／`pip` 更新 | **アプリ内ワンクリック自己アップデート**（GUI 本体 + 本家 OCR の両方） |

---

## データ保存先・トラブルシューティング

### データ保存先

| 種別 | macOS | Windows |
|---|---|---|
| **Python 仮想環境（`venv`）** | `~/.ndlocr-lite-alt/venv`（またはアプリ同列の `venv`） | `<展開フォルダ>\venv`（書き込み不可時は `%USERPROFILE%\.ndlocr-lite-alt\venv`） |
| **ユーザー設定（`userconf.yaml`）** | `~/Library/Application Support/ndlocr-lite/userconf.yaml` | `%APPDATA%\ndlocr-lite\userconf.yaml` |
| **ONNX モデルキャッシュ** | `~/Library/Caches/ndlocr-lite/models/v2`（本家 `ndlocr-lite` 既定） | `%LOCALAPPDATA%\ndlocr-lite\models\v2`（本家 `ndlocr-lite` 既定） |

### トラブルシューティング

- **macOS で「壊れているため開けません」「開発元を検証できないため開けません」と表示される**:
  ```bash
  xattr -dr com.apple.quarantine /Applications/ndlocr-lite-alt.app
  ```
  を実行してから起動してください。
- **初回セットアップやアップデート後に動作がおかしい**:
  仮想環境フォルダ（macOS: `~/.ndlocr-lite-alt/venv`、Windows: `<展開フォルダ>\venv`）を削除してからアプリを再起動すると、クリーンな状態で自動再構築されます。
- **埋め込みテキストが文字化けしている PDF を正しく文字起こししたい**:
  メイン画面のクイック設定パネルで `PDF:` を **「全ページOCR」** に切り替えて実行してください。
- **縦書き小説の一部ページが横書きで認識されてしまった**:
  クイック設定パネルで `書字方向:` を **「縦書き (右→左)」** に指定して実行してください。
- **MCP サーバーが `Python venv not found` エラーを返す**:
  先に GUI アプリを 1 回起動して初回セットアップを完了させてください。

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

## ライセンス・クレジット表示（商用利用について）

- **NDLOCR-Lite Alt 本体**（Rust + GPUI フロントエンド、MCP サーバー、Python ブリッジ、および専用オリジナルアイコン）は GPUI のライセンスを継承し、**Apache License, Version 2.0** の下で公開します（商用利用可）。詳細は [LICENSE](./LICENSE) を参照してください。
- **依存ライブラリ監査結果**: Rust 依存全 683 クレートおよび Python ランタイム全 29 パッケージを監査し、GPL-only / AGPL / 商用不可ライセンスが含まれないことを確認済みです。
- **本家 `ndl-lab/ndlocr-lite` および学習済みモデル**（初回起動時にユーザー環境へ PyPI / NDL サーバーから取得・本アプリ配布物には非同梱）:
  - 本家コード: **CC BY 4.0**（国立国会図書館 NDL Lab — 無改変利用・商用利用可）
  - レイアウト認識 DEIMv2: **Apache-2.0**（2025年10月フォーク）
  - レイアウト認識バックボーン（DINOv3 蒸留 ViT-Tiny）: **[Meta DINOv3 License](https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md)**（**商用利用可**。輸出管理・制裁法規の遵守、軍事・核・諜報・武器用途の禁止、リバースエンジニアリング禁止、モデル再配布時のライセンス添付等の条項を遵守してください）
  - 文字列認識 PARSeq: **Apache-2.0** ／ 表構造認識 TableCenterNet: 本家配布（**CC BY 4.0**）
- **完全なクレジット一覧**: [THIRD_PARTY_LICENSES.md](./THIRD_PARTY_LICENSES.md) に全詳細をまとめており、アプリ画面上部の **「ライセンス」** ボタンからもいつでも閲覧できます（配布アーカイブにも同梱）。

## 設計仕様書

詳細なアーキテクチャ・IPC プロトコル・機能仕様は [docs/gpui-frontend-spec.md](./docs/gpui-frontend-spec.md) を参照してください。
