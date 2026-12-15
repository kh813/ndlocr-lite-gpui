# Third-Party Licenses & Attribution / サードパーティライセンス・クレジット表示

This document provides copyright notices, license information, and commercial-use compliance notes for **NDLOCR-Lite Alt** and all third-party software and pre-trained models it depends on.

> **非公式・免責の明記 / Unofficial Software Notice**
> `NDLOCR-Lite Alt` is an independent open-source project and is **not** an official application of the National Diet Library of Japan (NDL / 国立国会図書館). Official NDL icons and pre-trained model weights are **not** bundled in this repository or its release archives; upstream packages and models are fetched directly on the user's machine during initial setup.

---

## 1. 商用利用監査サマリー / Commercial Use Audit Summary

| 区分 / Category | ライセンス / License | 商用利用 / Commercial Use | 遵守事項 / Key Conditions |
|---|---|---|---|
| **NDLOCR-Lite Alt 本体**（Rust + GPUI GUI・MCP サーバー・`py-bridge`・専用アイコン） | **Apache License, Version 2.0** | **可 (Permitted)** | 著作権表示・[LICENSE](./LICENSE) の保持 |
| **Rust / GPUI 依存クレート**（全 683 クレート監査済） | MIT / Apache-2.0 / BSD / Zlib / ISC / Unicode-3.0 / MPL-2.0 (3件) | **可 (Permitted)** | GPL-only / AGPL は **0件**。二重ライセンス（`r-efi`, `self_cell`）は Apache-2.0 / MIT 側を選択。MPL-2.0 クレートは無改変利用 |
| **Python ランタイム依存パッケージ**（`venv` 内全 29 パッケージ監査済） | MIT / Apache-2.0 / BSD / MIT-CMU / MPL-2.0+MIT | **可 (Permitted)** | GPL / AGPL は **0件**。`pypdfium2` は Apache-2.0/BSD + PDFium 帰属表示を保持 |
| **本家 `ndl-lab/ndlocr-lite` コード**（実行時 PyPI 取得・無改変利用） | **CC BY 4.0**（国立国会図書館） | **可 (Permitted)** | クレジット帰属表示・無改変の明記・ライセンス URL 明示・公式推奨の誤認防止（本ファイルおよびアプリ内画面で充足） |
| **レイアウト認識 DEIMv2** | **Apache-2.0** | **可 (Permitted)** | 2025年10月時点フォーク（Apache-2.0） |
| **レイアウト認識バックボーン（DINOv3 蒸留 ViT-Tiny）** | **Meta DINOv3 License** | **条件付き可 (Permitted with conditions)** | **要遵守**: 輸出管理・制裁法規の遵守、軍事・核・諜報・武器用途の禁止、リバースエンジニアリング禁止、モデル自体を再配布する場合は DINOv3 License 全文の添付必須（※本アプリはモデルを同梱・再配布せずユーザー環境で本家より取得）。詳細は下記参照 |
| **文字列認識 PARSeq** | **Apache-2.0** | **可 (Permitted)** | 著作権表示・Apache-2.0 条項の保持 |
| **表構造認識 TableCenterNet** | 本家 `ndlocr-lite`（**CC BY 4.0**）配布モデル | **可 (Permitted)** | 出典・クレジット表示（下記参照） |

*※ 本まとめは 2026年12月時点の監査結果であり法的助言ではありません。法人での大規模商用導入・再配布時は、各上流ライセンス原文（特に Meta DINOv3 License）を法務担当者にて最終ご確認ください。*

---

## 2. 本家 `ndlocr-lite` および学習済みモデルのクレジット表示（CC BY 4.0 / DINOv3 等）

### NDLOCR-Lite (National Diet Library of Japan / 国立国会図書館 NDL Lab)
- **Repository**: https://github.com/ndl-lab/ndlocr-lite
- **License**: Creative Commons Attribution 4.0 International (**CC BY 4.0**)
  - Full text: https://creativecommons.org/licenses/by/4.0/
  - Upstream license file: https://github.com/ndl-lab/ndlocr-lite/blob/main/LICENCE
  - Upstream dependency licenses: https://github.com/ndl-lab/ndlocr-lite/blob/main/LICENCE_DEPENDENCEIES
- **Usage in NDLOCR-Lite Alt**: Upstream `ndlocr-lite` is installed unmodified from PyPI into the user's local Python virtual environment (`venv`) and invoked as a backend engine. No modifications are made to upstream source files.

### Pre-trained Model & Academic Attributions
1. **DEIMv2** (Layout Detection)
   - Citation: Shihua Huang, Yongjie Hou, Longfei Liu, Xuanlong Yu, Xi Shen. *Real-Time Object Detection Meets DINOv3*. arXiv:2509.20787, 2025.
   - Upstream fork commit: https://github.com/Intellindust-AI-Lab/DEIMv2/tree/726dee043b1f62f5c31ca8de5d2d9f2f6ccf38a4
   - License: **Apache License, Version 2.0**
2. **DINOv3** (Distilled ViT-Tiny Backbone for Layout Detection)
   - License: **DINOv3 License (Meta Platforms, Inc.)**
   - Full text: https://github.com/facebookresearch/dinov3/blob/main/LICENSE.md
   - Key terms: Commercial use is permitted subject to compliance with the DINOv3 License, including export control / sanctions compliance, prohibition of military/nuclear/espionage/weapons end-uses, prohibition of reverse engineering, and license inclusion if redistributing model weights.
3. **PARSeq** (Text Recognition)
   - Citation: Darwin Bautista, Rowel Atienza. *Scene Text Recognition with Permuted Autoregressive Sequence Models*. ECCV 2022 (arXiv:2207.06966).
   - License: **Apache License, Version 2.0**
4. **TableCenterNet** (Table Structure Recognition)
   - Citation: Anyi Xiao, Cihui Yang. *TableCenterNet: A One-Stage Network for Table Structure Recognition*. arXiv:2504.17522, 2025.
   - Distributed as part of upstream `ndl-lab/ndlocr-lite` (CC BY 4.0).

---

## 3. Rust / GPUI フロントエンド主要依存クレート

`gpui-frontend/Cargo.lock` の全 683 クレートを監査した結果、GPL-only / AGPL クレートは 0 件です。

### Direct Dependencies (`gpui-frontend/Cargo.toml`)
| Crate | License | Repository / Notes |
|---|---|---|
| `gpui` / `gpui_platform` (Zed Industries) | Apache-2.0 | https://github.com/zed-industries/zed |
| `serde` / `serde_json` | MIT OR Apache-2.0 | https://github.com/serde-rs/serde |
| `rfd` | MIT | https://github.com/PolyMeilex/rfd |
| `ureq` | MIT OR Apache-2.0 | https://github.com/algesten/ureq |
| `flate2` | MIT OR Apache-2.0 | https://github.com/rust-lang/flate2-rs |
| `tar` | MIT OR Apache-2.0 | https://github.com/alexcrichton/tar-rs |
| `zip` | MIT | https://github.com/zip-rs/zip2 |
| `image` | MIT OR Apache-2.0 | https://github.com/image-rs/image |
| `xcap` | Apache-2.0 | https://github.com/nashaofu/xcap |
| `open` | MIT | https://github.com/Byron/open-rs |
| `semver` | MIT OR Apache-2.0 | https://github.com/dtolnay/semver |
| `winresource` (Windows build) | MIT | https://github.com/mxre/winres |

### Notable Transitive License Notices
- **MPL-2.0** (weak file-level copyleft, unmodified):
  - `dwrote` (Windows DirectWrite bindings — https://github.com/servo/dwrote-rs)
  - `option-ext` (https://github.com/soc/option-ext)
  - `cbindgen` (build-time only — https://github.com/mozilla/cbindgen)
- **Dual/Tri-Licensed Crates (Permissive Option Elected)**:
  - `r-efi`: `MIT OR Apache-2.0 OR LGPL-2.1-or-later` → used under **Apache-2.0 / MIT**
  - `self_cell`: `Apache-2.0 OR GPL-2.0-only` → used under **Apache-2.0**
- **Unicode-3.0**: `icu_*`, `zerovec`, `zerotrie`, `litemap`, `tinystr`, `yoke`, `unicode-ident` (ICU4X / Unicode Consortium)

---

## 4. Python ランタイム・ツール依存パッケージ

初回ブートストラップ時にユーザー環境の `venv` へ導入される主要パッケージ（すべて商用利用可能ライセンス）：

| Package / Tool | License | Role |
|---|---|---|
| `uv` (Astral) | Apache-2.0 OR MIT | Python 3.12 ランタイム・`venv` 自動構築ツール |
| `Python 3.12` (python-build-standalone / PSF) | PSF-2.0 | Python 実行環境 |
| `onnxruntime` (Microsoft) | MIT | ONNX モデル CPU 推論エンジン |
| `opencv-python-headless` | Apache-2.0 | 透かし除去・罫線表検出・QR/印鑑除外・画像処理 |
| `pypdfium2` & **PDFium** | Apache-2.0 OR BSD-3-Clause (+ PDFium Third-Party Notices) | 高速 PDF レンダリング・文字ボックス・ベクター罫線抽出 |
| `pypdf` | BSD-3-Clause | ページ選択・PDF 結合 |
| `pillow` | MIT-CMU | 画像読み込み・クロップ・変換 |
| `numpy` | BSD-3-Clause | 数値・画像配列演算 |
| `lxml` | BSD-3-Clause | XML / TEI / OOXML 処理 |
| `PyYAML` | MIT | `userconf.yaml` 設定読み書き |
| `reportlab` | BSD-3-Clause | 透明テキスト付 PDF 生成 |
| `markdown-it-py` / `mdurl` | MIT | Markdown 補助 |
| `tqdm` | MPL-2.0 AND MIT | 進捗表示 |
| `cryptography` | Apache-2.0 OR BSD-3-Clause | PDF 暗号化処理補助 |
| `networkx` / `sympy` / `mpmath` / `protobuf` / `flatbuffers` / `dill` / `pycparser` / `cffi` / `chardet` / `coloredlogs` / `humanfriendly` / `ordered-set` / `packaging` / `pyparsing` | MIT / BSD / Apache-2.0 / 0BSD / MIT-0 | ONNX Runtime・OCR 処理補助ライブラリ |
