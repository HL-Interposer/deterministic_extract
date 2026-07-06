#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tree-sitter を用いて C ソースファイルを解析し、シンボル辞書 (JSONL) に記録された
シンボルを含む「文 (statement)」の情報を、別の JSONL に 1 件ずつ出力するスクリプト。

シンボル辞書 (extract_structs.py の出力) から集める名前:
  - category == "struct": name (構造体名) と fields[] (メンバ名)
  - category == "macro" : name (マクロ名)

「文」の判定:
  シンボルに一致する識別子ノードから親を辿り、最初に見つかった文/宣言ノード
  (STATEMENT_TYPES) をその識別子を含む「文」とみなす。1 つの文に複数シンボルが
  含まれる場合は 1 レコードにまとめ、matched_symbols に列挙する。

出力 (JSONL: 1 行 1 JSON オブジェクト):
  {
    "file": 対象ファイルパス,
    "node_type": 文のノード種別 (expression_statement 等),
    "start_line": 開始行 (1 始まり),
    "end_line": 終了行 (1 始まり),
    "text": 文のソーステキスト,
    "matched_symbols": [
        {"name": シンボル名, "categories": ["struct"|"field"|"macro", ...]}, ...
    ]
  }
"""

import argparse
import json
import re
import sys
from pathlib import Path

from tree_sitter import Language, Parser, Query, QueryCursor
import tree_sitter_c


C_LANGUAGE = Language(tree_sitter_c.language())

# シンボルを含む「文」とみなすノード種別。これらのいずれかが見つかった時点で
# 親を辿るのを止め、その識別子を含む最小の文とする。
STATEMENT_TYPES = frozenset({
    "expression_statement",
    "declaration",
    "return_statement",
    "if_statement",
    "for_statement",
    "while_statement",
    "do_statement",
    "switch_statement",
    "case_statement",
    "break_statement",
    "continue_statement",
    "goto_statement",
    "labeled_statement",
    # プリプロセッサ行も 1 つの「文」として扱う
    "preproc_def",
    "preproc_function_def",
    "preproc_call",
})

# シンボルとして照合する識別子ノードの種別
IDENTIFIER_TYPES = frozenset({
    "identifier",
    "type_identifier",
    "field_identifier",
})

# preproc_arg (マクロ本体) は tree-sitter では 1 個の不透明トークンになり、
# 内部の識別子に分解されない。そのため本体テキストを自前でトークン分割して照合する。
# 否定後読みで、数値リテラルの接尾辞 (例: 60U, 0x1FUL の U/UL) を識別子として
# 拾わないようにする (直前が英数字/アンダースコアなら識別子開始としない)。
_TOKEN_RE = re.compile(rb"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*")

# マクロ本体中の文字列/文字リテラル (例: 'A', "text") の中身が識別子として
# 誤検出されるのを防ぐため、リテラルを同じ長さの空白へ置換して無効化する。
_LITERAL_RE = re.compile(rb"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", re.DOTALL)


def _blank_literals(text: bytes) -> bytes:
    return _LITERAL_RE.sub(lambda m: b" " * len(m.group(0)), text)


def load_symbols(jsonl_path: Path, categories):
    """シンボル辞書 JSONL を読み、名前 -> カテゴリ集合 の辞書を作る。

    categories: 取り込むカテゴリ ("struct" / "field" / "macro") の集合。
    """
    symbols = {}

    def add(name, category):
        if not name:
            return
        symbols.setdefault(name, set()).add(category)

    with jsonl_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            cat = rec.get("category")
            if cat == "struct":
                if "struct" in categories:
                    add(rec.get("name"), "struct")
                if "field" in categories:
                    for fld in rec.get("fields", []) or []:
                        add(fld, "field")
            elif cat == "macro":
                if "macro" in categories:
                    add(rec.get("name"), "macro")

    return symbols


def node_text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def enclosing_statement(node):
    """識別子ノードから親を辿り、最初の文/宣言ノードを返す (無ければ None)。"""
    cur = node.parent
    while cur is not None:
        if cur.type in STATEMENT_TYPES:
            return cur
        cur = cur.parent
    return None


def iter_symbol_hits(root, source, symbols):
    """ツリーを走査し、(シンボル名, カテゴリ集合, 対象ノード) を列挙する。

    - 識別子系ノード: ノードテキストをそのまま照合。
    - preproc_arg (マクロ本体): 不透明トークンなのでテキストを分割して照合。
    """
    stack = [root]
    while stack:
        node = stack.pop()
        t = node.type
        if t in IDENTIFIER_TYPES:
            name = node_text(node, source)
            cats = symbols.get(name)
            if cats is not None:
                yield name, cats, node
        elif t == "preproc_arg":
            body = _blank_literals(source[node.start_byte:node.end_byte])
            for m in _TOKEN_RE.finditer(body):
                name = m.group(0).decode("utf-8", errors="replace")
                cats = symbols.get(name)
                if cats is not None:
                    yield name, cats, node
        for child in node.children:
            stack.append(child)


def extract_statements(source: bytes, symbols, file_label: str):
    """シンボルを含む文の情報を yield する。"""
    parser = Parser(C_LANGUAGE)
    tree = parser.parse(source)
    root = tree.root_node

    # 文ノード id -> {"node": ノード, "symbols": {名前: カテゴリ集合}}
    matched = {}
    order = []  # 出現順を保つための文ノード id リスト

    for name, cats, node in iter_symbol_hits(root, source, symbols):
        stmt = enclosing_statement(node)
        if stmt is None:
            continue
        entry = matched.get(stmt.id)
        if entry is None:
            entry = {"node": stmt, "symbols": {}}
            matched[stmt.id] = entry
            order.append(stmt.id)
        sym = entry["symbols"].setdefault(name, set())
        sym.update(cats)

    for stmt_id in order:
        entry = matched[stmt_id]
        stmt = entry["node"]
        matched_symbols = [
            {"name": n, "categories": sorted(c)}
            for n, c in sorted(entry["symbols"].items())
        ]
        yield {
            "file": file_label,
            "node_type": stmt.type,
            "start_line": stmt.start_point[0] + 1,
            "end_line": stmt.end_point[0] + 1,
            "text": node_text(stmt, source),
            "matched_symbols": matched_symbols,
        }


def main():
    parser = argparse.ArgumentParser(
        description="シンボル辞書(JSONL)のシンボルを含む C の文を JSONL 出力する"
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=r"test\r_rmac.c",
        help="解析対象の C ソース (既定: test\\r_rmac.c)",
    )
    parser.add_argument(
        "-s", "--symbols",
        default=r"test\R7KA8T2LF_core0.structs.jsonl",
        help="シンボル辞書 JSONL (既定: test\\R7KA8T2LF_core0.structs.jsonl)",
    )
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="出力 JSONL (既定: <ソース名>.symbol_stmts.jsonl)",
    )
    parser.add_argument(
        "-c", "--categories",
        default="struct,field,macro",
        help="照合するシンボル種別をカンマ区切りで指定 "
             "(struct/field/macro のうち。既定: すべて)",
    )
    args = parser.parse_args()

    src_path = Path(args.source)
    sym_path = Path(args.symbols)
    if not src_path.is_file():
        print(f"ソースファイルが見つかりません: {src_path}", file=sys.stderr)
        sys.exit(1)
    if not sym_path.is_file():
        print(f"シンボル辞書が見つかりません: {sym_path}", file=sys.stderr)
        sys.exit(1)

    categories = {c.strip() for c in args.categories.split(",") if c.strip()}
    valid = {"struct", "field", "macro"}
    if not categories <= valid:
        print(f"不正なカテゴリ: {categories - valid} (有効: {valid})", file=sys.stderr)
        sys.exit(1)

    out_path = Path(args.output) if args.output else src_path.with_suffix(".symbol_stmts.jsonl")

    symbols = load_symbols(sym_path, categories)
    source = src_path.read_bytes()

    count = 0
    with out_path.open("w", encoding="utf-8") as f:
        for info in extract_statements(source, symbols, str(src_path)):
            f.write(json.dumps(info, ensure_ascii=False) + "\n")
            count += 1

    print(
        f"シンボル {len(symbols)} 種を対象に、{count} 件の文を {out_path} に出力しました。"
    )


if __name__ == "__main__":
    main()
