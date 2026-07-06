#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tree-sitter を用いて C ヘッダファイルに定義されている構造体とマクロを抽出し、
1 件ずつ JSONL 形式で出力するスクリプト。

各行には category ("struct" | "macro") が付与され、両者を区別できる。

対応する構造体定義:
  - typedef struct {...} Name;   (typedef 名を構造体名として扱う)
  - typedef struct Tag {...} Name;
  - struct Tag {...};            (タグ名を構造体名として扱う)

構造体の出力 (JSONL: 1 行 1 JSON オブジェクト):
  {
    "category": "struct",
    "name": 構造体名,
    "kind": "typedef" | "struct",   # 名前の由来
    "tag": タグ名 (無ければ null),
    "start_line": 開始行 (1 始まり),
    "end_line": 終了行 (1 始まり),
    "field_count": トップレベルのメンバ数,
    "fields": [メンバ名, ...]        # 無名メンバ (ビットフィールドのパディング等) は除外
  }

マクロの出力:
  {
    "category": "macro",
    "name": マクロ名,
    "kind": "object" | "function",  # #define NAME ... / #define NAME(args) ...
    "params": [引数名, ...] | null,  # 関数形式のみ、それ以外は null
    "value": 展開値 (無ければ null),
    "start_line": 開始行 (1 始まり),
    "end_line": 終了行 (1 始まり)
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

# CMSIS 系ヘッダのアクセス修飾マクロ (未定義のまま解析すると型として誤認され、
# メンバ名の抽出がずれる)。解析前に同数の空白へ置換して除去する。
# 空白へ置換することでバイト長・行番号が変わらず、位置情報がずれない。
_QUALIFIER_MACROS = ("__IOM", "__IM", "__OM", "__IO", "__I", "__O")
_QUALIFIER_RE = re.compile(r"\b(?:" + "|".join(_QUALIFIER_MACROS) + r")\b")


def strip_qualifier_macros(source: bytes) -> bytes:
    """CMSIS アクセス修飾マクロを同じ長さの空白へ置換する。"""
    text = source.decode("utf-8", errors="replace")
    text = _QUALIFIER_RE.sub(lambda m: " " * len(m.group(0)), text)
    return text.encode("utf-8")


def node_text(node, source: bytes) -> str:
    """ノードに対応するソーステキストを取り出す。"""
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def collect_field_names(struct_specifier, source: bytes):
    """構造体のメンバ名を収集する。

    無名 union / struct はメンバの入れ物なので内部へ再帰的に降りるが、
    名前付きのネスト型 (別途出力される) の内部へは降りない。
    無名メンバ (ビットフィールドのパディング等) は除外する。
    """
    names = []
    _collect_field_names(struct_specifier, source, names)
    return names


def _collect_field_names(struct_specifier, source: bytes, names: list):
    body = struct_specifier.child_by_field_name("body")  # field_declaration_list
    if body is None:
        return
    for child in body.named_children:
        if child.type != "field_declaration":
            continue
        ident = _find_field_identifier(child)
        if ident is not None:
            names.append(node_text(ident, source))
            continue
        # 名前を持たない宣言 = 無名 union / struct の可能性。内部へ降りる。
        nested = _find_anonymous_aggregate(child)
        if nested is not None:
            _collect_field_names(nested, source, names)


def _find_field_identifier(node):
    """field_declaration の宣言子部を辿って最初の field_identifier を返す。

    型部 (struct_specifier / union_specifier 等) の内部へは入らない。
    """
    for child in node.named_children:
        if child.type in ("struct_specifier", "union_specifier", "enum_specifier"):
            continue  # 型部はスキップ
        found = _descend_declarator(child)
        if found is not None:
            return found
    return None


def _descend_declarator(node):
    if node.type == "field_identifier":
        return node
    for child in node.named_children:
        found = _descend_declarator(child)
        if found is not None:
            return found
    return None


def _find_anonymous_aggregate(field_declaration):
    """field_declaration の型部にある無名 struct / union を返す (無ければ None)。"""
    for child in field_declaration.named_children:
        if child.type in ("struct_specifier", "union_specifier"):
            if child.child_by_field_name("body") is not None:
                return child
    return None


def extract_structs(source: bytes):
    """ソースを解析し、構造体情報の辞書を順に yield する。"""
    parser = Parser(C_LANGUAGE)
    tree = parser.parse(strip_qualifier_macros(source))
    root = tree.root_node

    # tree-sitter クエリで typedef と struct 定義を捕捉する
    query = Query(
        C_LANGUAGE,
        """
        (type_definition
            type: (struct_specifier) @struct
            declarator: (type_identifier) @typedef_name) @typedef

        (struct_specifier
            name: (type_identifier) @tag_name
            body: (field_declaration_list)) @tagged_struct
        """,
    )

    captures = QueryCursor(query).captures(root)

    seen = set()  # 同一 struct_specifier の重複出力を防ぐ

    # 1) typedef struct {...} Name;
    for typedef_node in captures.get("typedef", []):
        struct_spec = typedef_node.child_by_field_name("type")
        name_node = typedef_node.child_by_field_name("declarator")
        if struct_spec is None or name_node is None:
            continue
        if struct_spec.type != "struct_specifier":
            continue
        seen.add(struct_spec.id)

        tag_node = struct_spec.child_by_field_name("name")
        yield {
            "category": "struct",
            "name": node_text(name_node, source),
            "kind": "typedef",
            "tag": node_text(tag_node, source) if tag_node is not None else None,
            "start_line": typedef_node.start_point[0] + 1,
            "end_line": typedef_node.end_point[0] + 1,
            "field_count": len(collect_field_names(struct_spec, source)),
            "fields": collect_field_names(struct_spec, source),
        }

    # 2) 名前付き struct Tag {...}; (typedef に含まれないもの)
    for struct_spec in captures.get("tagged_struct", []):
        if struct_spec.id in seen:
            continue
        # body を持たない前方宣言は除外
        if struct_spec.child_by_field_name("body") is None:
            continue
        tag_node = struct_spec.child_by_field_name("name")
        if tag_node is None:
            continue
        seen.add(struct_spec.id)
        yield {
            "category": "struct",
            "name": node_text(tag_node, source),
            "kind": "struct",
            "tag": node_text(tag_node, source),
            "start_line": struct_spec.start_point[0] + 1,
            "end_line": struct_spec.end_point[0] + 1,
            "field_count": len(collect_field_names(struct_spec, source)),
            "fields": collect_field_names(struct_spec, source),
        }


def extract_macros(source: bytes):
    """ソースを解析し、#define マクロ情報の辞書を順に yield する。

    マクロ本体には CMSIS 修飾マクロ (#define __IM __I 等) 自体も含まれるため、
    構造体解析とは異なり、置換していない元ソースをそのまま解析する。
    """
    parser = Parser(C_LANGUAGE)
    tree = parser.parse(source)
    root = tree.root_node

    query = Query(
        C_LANGUAGE,
        """
        (preproc_def
            name: (identifier) @obj_name) @obj

        (preproc_function_def
            name: (identifier) @func_name
            parameters: (preproc_params) @func_params) @func
        """,
    )
    captures = QueryCursor(query).captures(root)

    def value_text(node):
        """preproc_def / preproc_function_def の value (preproc_arg) を取り出す。"""
        val = node.child_by_field_name("value")
        if val is None:
            return None
        return node_text(val, source).strip()

    # オブジェクト形式マクロ: #define NAME value
    for node in captures.get("obj", []):
        name_node = node.child_by_field_name("name")
        if name_node is None:
            continue
        yield {
            "category": "macro",
            "name": node_text(name_node, source),
            "kind": "object",
            "params": None,
            "value": value_text(node),
            "start_line": node.start_point[0] + 1,
            "end_line": node.end_point[0] + 1,
        }

    # 関数形式マクロ: #define NAME(args) value
    for node in captures.get("func", []):
        name_node = node.child_by_field_name("name")
        params_node = node.child_by_field_name("parameters")
        if name_node is None:
            continue
        params = []
        if params_node is not None:
            params = [
                node_text(c, source)
                for c in params_node.named_children
                if c.type == "identifier"
            ]
        yield {
            "category": "macro",
            "name": node_text(name_node, source),
            "kind": "function",
            "params": params,
            "value": value_text(node),
            "start_line": node.start_point[0] + 1,
            "end_line": node.end_point[0] + 1,
        }


def main():
    parser = argparse.ArgumentParser(
        description="tree-sitter で C 構造体・マクロの情報を JSONL 出力する"
    )
    parser.add_argument(
        "input",
        nargs="?",
        default=r"test\R7KA8T2LF_core0.h",
        help="入力 C ヘッダファイル (既定: test\\R7KA8T2LF_core0.h)",
    )
    parser.add_argument(
        "-o", "--output",
        default=None,
        help="出力 JSONL ファイル (既定: <入力名>.structs.jsonl)",
    )
    args = parser.parse_args()

    in_path = Path(args.input)
    if not in_path.is_file():
        print(f"入力ファイルが見つかりません: {in_path}", file=sys.stderr)
        sys.exit(1)

    out_path = Path(args.output) if args.output else in_path.with_suffix(".structs.jsonl")

    source = in_path.read_bytes()

    struct_count = 0
    macro_count = 0
    with out_path.open("w", encoding="utf-8") as f:
        for info in extract_structs(source):
            f.write(json.dumps(info, ensure_ascii=False) + "\n")
            struct_count += 1
        for info in extract_macros(source):
            f.write(json.dumps(info, ensure_ascii=False) + "\n")
            macro_count += 1

    print(
        f"struct {struct_count} 件 / macro {macro_count} 件を {out_path} に出力しました。"
    )


if __name__ == "__main__":
    main()
