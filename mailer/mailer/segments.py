"""Segment rules -> parameterised SQL.

A segment is a tree:
    {"match": "all" | "any", "rules": [ rule | group, ... ]}
    rule  = {"field": "PAESE", "op": "eq", "value": "Italy"}
    group = {"match": "any", "rules": [...]}   (groups nest)

Any field can be used. Field names are checked against the fields table and
values are always bound as parameters, never pasted into SQL.
"""
from __future__ import annotations

from .db import json_path

OPERATORS = {
    "eq": "è uguale a",
    "neq": "è diverso da",
    "contains": "contiene",
    "not_contains": "non contiene",
    "starts": "inizia con",
    "ends": "finisce con",
    "in": "è uno di (separati da virgola)",
    "not_in": "non è nessuno di",
    "empty": "è vuoto",
    "not_empty": "non è vuoto",
    "gt": "maggiore di",
    "gte": "maggiore o uguale a",
    "lt": "minore di",
    "lte": "minore o uguale a",
    "before": "data prima del",
    "after": "data dopo il",
    "regex": "corrisponde all'espressione",
}
NO_VALUE = {"empty", "not_empty"}
# Virtual field for group membership. A real field key must start with a letter, so it can't clash.
GROUP_KEY = "_GROUP"
GROUP_OPS = {"eq": "è nel gruppo", "neq": "non è nel gruppo"}
MAX_DEPTH = 6


class SegmentError(ValueError):
    pass


def field_expr(key: str) -> tuple[str, list]:
    if key == "EMAIL":
        return "c.email", []
    if key == "STATUS":
        return "c.status", []
    return "json_extract(c.data, ?)", [json_path(key)]


def _split_list(value) -> list[str]:
    if isinstance(value, list):
        items = value
    else:
        items = str(value or "").replace("\n", ",").split(",")
    return [str(v).strip() for v in items if str(v).strip() != ""]


def _group_rule_sql(rule: dict) -> tuple[str, list]:
    op = rule.get("op")
    if op not in GROUP_OPS:
        raise SegmentError(f"Operatore non valido per i gruppi: {op}")
    try:
        gid = int(rule.get("value"))
    except (TypeError, ValueError):
        raise SegmentError("Scegli un gruppo")
    exists = "EXISTS (SELECT 1 FROM group_members gm WHERE gm.contact_id = c.id AND gm.group_id = ?)"
    return (exists if op == "eq" else "NOT " + exists), [gid]


def _rule_sql(rule: dict, fields: set[str]) -> tuple[str, list]:
    key = rule.get("field")
    op = rule.get("op")
    if key == GROUP_KEY:
        return _group_rule_sql(rule)
    if key not in fields:
        raise SegmentError(f"Campo inesistente: {key}")
    if op not in OPERATORS:
        raise SegmentError(f"Operatore non valido: {op}")
    expr, p = field_expr(key)
    text = f"COALESCE(CAST({expr} AS TEXT),'')"
    value = rule.get("value", "")
    if op not in NO_VALUE and op not in ("in", "not_in") and value in (None, ""):
        # comparing with an empty value means "is empty"
        op = "empty" if op == "eq" else ("not_empty" if op == "neq" else op)
    v = "" if value is None else str(value)
    if op == "eq":
        return f"lower({text}) = lower(?)", p + [v]
    if op == "neq":
        return f"lower({text}) <> lower(?)", p + [v]
    if op == "contains":
        return f"instr(lower({text}), lower(?)) > 0", p + [v]
    if op == "not_contains":
        return f"instr(lower({text}), lower(?)) = 0", p + [v]
    if op == "starts":
        return f"substr(lower({text}), 1, length(?)) = lower(?)", p + [v, v]
    if op == "ends":
        return f"(length({text}) >= length(?) AND substr(lower({text}), -length(?)) = lower(?))", \
            p + [v] + p + [v, v]
    if op in ("in", "not_in"):
        items = _split_list(value)
        if not items:
            return ("0" if op == "in" else "1"), []
        marks = ",".join("lower(?)" for _ in items)
        neg = "NOT " if op == "not_in" else ""
        return f"lower({text}) {neg}IN ({marks})", p + items
    if op == "empty":
        return f"trim({text}) = ''", p
    if op == "not_empty":
        return f"trim({text}) <> ''", p
    if op in ("gt", "gte", "lt", "lte"):
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            raise SegmentError(f"'{v}' non è un numero")
        sym = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
        return f"(trim({text}) <> '' AND CAST(replace({text}, ',', '.') AS REAL) {sym} ?)", p + p + [num]
    if op in ("before", "after"):
        sym = "<" if op == "before" else ">"
        return f"(trim({text}) <> '' AND {text} {sym} ?)", p + p + [v]
    if op == "regex":
        return f"regexp(?, {text})", [v] + p
    raise SegmentError(op)


def _group_sql(group: dict, fields: set[str], depth: int = 0) -> tuple[str, list]:
    if depth > MAX_DEPTH:
        raise SegmentError("Troppi gruppi annidati")
    match = group.get("match", "all")
    if match not in ("all", "any"):
        raise SegmentError(f"match non valido: {match}")
    parts, params = [], []
    for r in group.get("rules") or []:
        if "rules" in r:
            sql, p = _group_sql(r, fields, depth + 1)
        else:
            sql, p = _rule_sql(r, fields)
        parts.append(f"({sql})")
        params += p
    if not parts:
        return "1", []
    joiner = " AND " if match == "all" else " OR "
    return joiner.join(parts), params


def to_sql(rules: dict | None, fields: set[str]) -> tuple[str, list]:
    """WHERE clause (on table alias c) for a rule tree."""
    if not rules:
        return "1", []
    return _group_sql(rules, fields)


def describe(rules: dict | None, labels: dict[str, str] | None = None,
             group_names: dict[int, str] | None = None) -> str:
    labels = labels or {}
    group_names = group_names or {}
    if not rules or not rules.get("rules"):
        return "Tutti i contatti"

    def walk(g):
        bits = []
        for r in g.get("rules", []):
            if "rules" in r:
                bits.append("(" + walk(r) + ")")
            elif r.get("field") == GROUP_KEY:
                try:
                    name = group_names.get(int(r.get("value")), "?")
                except (TypeError, ValueError):
                    name = "?"
                bits.append(f'{GROUP_OPS.get(r.get("op"), r.get("op")).capitalize()} "{name}"')
            else:
                op = OPERATORS.get(r.get("op"), r.get("op"))
                val = "" if r.get("op") in NO_VALUE else f' "{r.get("value", "")}"'
                bits.append(f'{labels.get(r.get("field"), r.get("field"))} {op}{val}')
        return (" E " if g.get("match", "all") == "all" else " O ").join(bits)
    return walk(rules)
