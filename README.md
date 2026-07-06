# deterministic_extract

[tree-sitter](https://tree-sitter.github.io/) を用いて C ヘッダ/ソースを解析するための Python スクリプト群です。

| スクリプト | 役割 |
|---|---|
| [extract_structs.py](extract_structs.py) | C ヘッダから **構造体** と **マクロ** を抽出し JSONL 出力する |
| [extract_statements_with_symbols.py](extract_statements_with_symbols.py) | 抽出したシンボルを **含む文 (statement)** を C ソースから抽出し JSONL 出力する |

想定ワークフローは次の 2 段階です。

```
ヘッダ (.h) ──extract_structs.py──▶ シンボル辞書 (structs.jsonl)
                                              │
ソース (.c) ──────────────────────────────────┴─extract_statements_with_symbols.py──▶ 文の一覧 (symbol_stmts.jsonl)
```

---

## 必要環境

- Python 3.12 以降（3.12.6 で動作確認）
- 依存パッケージ

  ```
  pip install tree_sitter tree_sitter_c
  ```

  動作確認バージョン: `tree_sitter==0.25.2` / `tree_sitter_c==0.24.1`

  > **注意**: `tree_sitter` 0.25 系では `Query` / `QueryCursor` を使う新 API に変更されています。本スクリプトは新 API 前提です。

---

## 1. extract_structs.py

C ヘッダに定義された構造体とマクロを抽出し、1 件 1 行の JSONL に出力します。

### 使い方

```powershell
# 既定 (test\R7KA8T2LF_core0.h を解析 → test\R7KA8T2LF_core0.structs.jsonl)
python extract_structs.py

# 入力ファイルを指定
python extract_structs.py path\to\header.h

# 出力先も指定
python extract_structs.py path\to\header.h -o out.jsonl
```

### 引数

| 引数 | 既定値 | 説明 |
|---|---|---|
| `input` (位置引数) | `test\R7KA8T2LF_core0.h` | 解析対象の C ヘッダファイル |
| `-o`, `--output` | `<入力名>.structs.jsonl` | 出力 JSONL ファイル |

### 出力フォーマット

各行に `category` (`"struct"` / `"macro"`) が付与され、両者を区別できます。

**構造体 (`category = "struct"`)**

```json
{
  "category": "struct",
  "name": "R_BUS_Type",
  "kind": "typedef",
  "tag": null,
  "start_line": 3981,
  "end_line": 4092,
  "field_count": 26,
  "fields": ["CSa", "RESERVED", "CSb", "..."]
}
```

| キー | 説明 |
|---|---|
| `name` | 構造体名（`typedef struct {...} Name;` の `Name`、または `struct Tag {...}` の `Tag`） |
| `kind` | 名前の由来。`"typedef"`（typedef 名）/ `"struct"`（タグ名） |
| `tag` | タグ名。無ければ `null` |
| `start_line` / `end_line` | 定義の開始・終了行（1 始まり） |
| `field_count` / `fields` | メンバ名一覧。無名 union / struct は再帰的に展開する。無名メンバ（ビットフィールドのパディング等）は除外 |

対応する構造体定義:
- `typedef struct {...} Name;`
- `typedef struct Tag {...} Name;`
- `struct Tag {...};`

**マクロ (`category = "macro"`)**

```json
{
  "category": "macro",
  "name": "R_BUS_BASE",
  "kind": "object",
  "params": null,
  "value": "(0x40003000UL + BASE_NS_OFFSET)",
  "start_line": 53922,
  "end_line": 53923
}
```

| キー | 説明 |
|---|---|
| `name` | マクロ名 |
| `kind` | `"object"`（`#define NAME ...`）/ `"function"`（`#define NAME(args) ...`） |
| `params` | 関数形式マクロの引数名リスト。object 形式は `null` |
| `value` | 展開値。無ければ `null` |
| `start_line` / `end_line` | 定義の行番号 |

### 実装メモ

- **CMSIS アクセス修飾マクロ対策**: `__IM` / `__IOM` / `__OM` / `__IO` / `__I` / `__O` は未定義のまま解析すると型名として誤認され、メンバ名の抽出がずれます。構造体解析の前にこれらを**同じ長さの空白へ置換**して除去します（バイト長・行番号が変わらないため位置情報がずれません）。
- **マクロは元ソースを解析**: `#define __IM __I` のようにマクロ定義自体が上記の置換対象を含むため、マクロ抽出は置換前の元ソースから別途行います。

---

## 2. extract_statements_with_symbols.py

`extract_structs.py` が出力したシンボル辞書 (JSONL) に記録されたシンボルを含む、C ソースの**文 (statement)** を抽出して JSONL 出力します。

### 使い方

```powershell
# 既定 (test\r_rmac.c を解析、辞書は test\R7KA8T2LF_core0.structs.jsonl)
#   → test\r_rmac.symbol_stmts.jsonl
python extract_statements_with_symbols.py

# ソース・辞書・出力先を指定
python extract_statements_with_symbols.py path\to\src.c -s dict.structs.jsonl -o out.jsonl

# 照合するシンボル種別を絞る (メンバ名を除外して構造体名・マクロ名のみ)
python extract_statements_with_symbols.py -c macro,struct
```

### 引数

| 引数 | 既定値 | 説明 |
|---|---|---|
| `source` (位置引数) | `test\r_rmac.c` | 解析対象の C ソースファイル |
| `-s`, `--symbols` | `test\R7KA8T2LF_core0.structs.jsonl` | シンボル辞書 JSONL（`extract_structs.py` の出力） |
| `-o`, `--output` | `<ソース名>.symbol_stmts.jsonl` | 出力 JSONL ファイル |
| `-c`, `--categories` | `struct,field,macro` | 照合するシンボル種別をカンマ区切りで指定 |

`--categories` で選べる種別:

| 種別 | 対応するシンボル |
|---|---|
| `struct` | 構造体名（辞書の `struct` レコードの `name`） |
| `field` | 構造体のメンバ名（`struct` レコードの `fields[]`） |
| `macro` | マクロ名（`macro` レコードの `name`） |

> **ヒント**: メンバ名には `E` / `N` のような短い汎用名も含まれ得ます。誤検出が気になる場合は `-c macro,struct` として `field` を外すと安全です。

### 出力フォーマット

シンボルを含む文ごとに 1 行を出力します。1 つの文に複数のシンボルが含まれる場合は 1 レコードにまとめ、`matched_symbols` に列挙します。

```json
{
  "file": "test\\r_rmac.c",
  "node_type": "expression_statement",
  "start_line": 2234,
  "end_line": 2234,
  "text": "p_instance_ctrl->p_reg_rmac->MMIS2 = status_rmpi;",
  "matched_symbols": [
    {"name": "MMIS2", "categories": ["field"]}
  ]
}
```

| キー | 説明 |
|---|---|
| `file` | 対象ソースファイルのパス |
| `node_type` | 文のノード種別（`expression_statement` / `if_statement` / `declaration` / `preproc_def` など） |
| `start_line` / `end_line` | 文の開始・終了行（1 始まり） |
| `text` | 文のソーステキスト |
| `matched_symbols` | 一致したシンボル。`name`（シンボル名）と `categories`（`struct` / `field` / `macro` の由来）を持つ |

### 「文」の判定について

シンボルに一致した識別子ノードから親を辿り、最初に見つかった文/宣言ノードを「その識別子を含む文」とみなします。対象ノード種別:

`expression_statement`, `declaration`, `return_statement`, `if_statement`, `for_statement`, `while_statement`, `do_statement`, `switch_statement`, `case_statement`, `break_statement`, `continue_statement`, `goto_statement`, `labeled_statement`, `preproc_def`, `preproc_function_def`, `preproc_call`

### 実装メモ

- **マクロ本体 (`preproc_arg`) の走査**: tree-sitter は `#define` の本体を不透明な 1 トークンとして扱い、内部の識別子に分解しません。そのため複数行にまたがるマクロ定義内の `R_RMAC0_MRAFC_*_Msk` などを取りこぼします。これを補うため、マクロ本体テキストを自前でトークン分割して照合します。
- **誤検出の抑制**: 上記のトークン分割時、数値リテラルの接尾辞（`60U` の `U` 等）は否定後読みで除外し、文字列/文字リテラル（`'A'`, `"text"` 等）は中身を空白化して識別子として拾わないようにしています。

---

## 実行例（一連の流れ）

```powershell
# 1. ヘッダから構造体・マクロを抽出
python extract_structs.py test\R7KA8T2LF_core0.h
#   → struct 124 件 / macro 19466 件 を test\R7KA8T2LF_core0.structs.jsonl に出力

# 2. その辞書を使って、シンボルを含む文をソースから抽出
python extract_statements_with_symbols.py test\r_rmac.c -s test\R7KA8T2LF_core0.structs.jsonl
#   → 19 件の文を test\r_rmac.symbol_stmts.jsonl に出力
```
