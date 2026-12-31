"""Default-deny SQL and row-level access guard (role, column, restricted, and scope allowlist).

Enforced on BOTH official and exploratory SQL before execution, and on returned rows after execution.
Never reads question or history text. Depends only on SQL AST, role, AccessPolicy, and result rows.
"""
from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import build_scope

_SQL_DIALECT = "trino"
_READONLY_ROOTS = ("Select", "Union", "Intersect", "Except", "Subquery")
_ARN_TABLE_RE = re.compile(r'"arn:aws:glue:[^"]+/([^"/]+)"', re.I)


def normalize_table_refs(sql: str) -> str:
    return _ARN_TABLE_RE.sub(lambda m: '"' + m.group(1).lower() + '"', sql or "")


def _leaf_label(node) -> str | None:
    src = node.source
    col = str(node.name).split(".")[-1].strip('"').lower()
    if isinstance(src, exp.Table):
        return f"{src.name.lower()}.{col}"
    expr = getattr(node, "expression", None)
    if expr is not None and not any(True for _ in expr.find_all(exp.Column)):
        return None
    return f"?{type(src).__name__}.{col}"


def _lineage_leaves(column: str, tree, schema: dict, scope=None) -> set[str]:
    node = lineage(column, tree, schema=schema, dialect=_SQL_DIALECT, scope=scope)
    return {lab for l in node.walk() if not l.downstream for lab in [_leaf_label(l)] if lab is not None}


def _clause_leaves(expr, scope, schema: dict) -> set[str]:
    sel = scope.expression
    if isinstance(expr, exp.Literal) and expr.is_int:
        idx = int(expr.this) - 1
        if 0 <= idx < len(sel.selects):
            expr = sel.selects[idx]
            if isinstance(expr, exp.Alias):
                expr = expr.this
        else:
            raise ValueError("ordinal out of range")
    if isinstance(expr, exp.Column) and not expr.table:
        target = expr.name.lower()
        for s in sel.selects:
            if s.alias_or_name.lower() == target:
                inner = s.this if isinstance(s, exp.Alias) else s
                if not (isinstance(inner, exp.Column) and inner.name.lower() == target and not inner.table):
                    expr = inner
                break
    tmp = sel.copy()
    tmp.set("order", None)
    tmp.append("expressions", exp.alias_(expr.copy(), "__clause_probe"))
    return _lineage_leaves("__clause_probe", tmp, schema, scope=build_scope(tmp))


def _has_star(tree) -> bool:
    for star in tree.find_all(exp.Star):
        # Allow COUNT(*) only; reject SELECT * or table.* anywhere in projections.
        parent = star.parent
        if isinstance(parent, exp.Count):
            continue
        return True
    return False


def _conjuncts(node) -> list:
    """Split a boolean expression into top-level AND conjuncts (never descending into OR or NOT)."""
    if node is None:
        return []
    if isinstance(node, exp.Paren):
        return _conjuncts(node.this)
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _check_scope_enforcement(qualified, schema: dict, scope_cols: set[str], allowed_vals: set[str]) -> tuple[bool, str]:
    """Verify strict scope enforcement across every SELECT branch and predicate.

    1. No predicate anywhere may compare a scope column to a disallowed literal or use NEQ/NOT/LIKE/range.
    2. No scope predicate may be weakened by OR.
    3. Every top-level UNION/INTERSECT/EXCEPT branch (or single SELECT) must conjunctively restrict a scope
       column to a non-empty subset of allowed_vals (either directly or in an inner subquery feeding it).
    """
    if not scope_cols:
        return True, "no scope restriction"
    if not allowed_vals:
        return False, "role scope has no allowed values"

    root = build_scope(qualified)
    if root is None:
        return False, "no query scope"

    # Pass 1: Reject any predicate anywhere in any scope that touches a scope column with disallowed values or unsafe ops.
    for scope in root.traverse():
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        clause_nodes = []
        for key in ("where", "having"):
            c = sel.args.get(key)
            if c is not None and c.this is not None:
                clause_nodes.append(c.this)
        for j in sel.args.get("joins") or []:
            if j.args.get("on") is not None:
                clause_nodes.append(j.args["on"])

        for cnode in clause_nodes:
            # Check every comparison predicate touching a scope column
            for pred in cnode.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
                try:
                    cols = _clause_leaves(pred, scope, schema)
                except Exception:
                    return False, "untraceable predicate on scope"
                if not (cols & scope_cols):
                    continue
                if isinstance(pred, (exp.NEQ, exp.Like, exp.ILike, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)):
                    return False, "unsafe comparison operator on scope column"
                if isinstance(pred, exp.In) and pred.args.get("query") is not None:
                    return False, "subquery IN on scope column not allowed"
                # Check if inside a NOT
                p = pred.parent
                while p is not None and p is not cnode:
                    if isinstance(p, exp.Not):
                        return False, "negated predicate on scope column"
                    p = p.parent
                lits = [l for l in pred.find_all(exp.Literal) if l.is_string]
                if not lits:
                    # Column-to-column join condition like a.region = b.region is fine in JOIN ON
                    continue
                vals = {str(l.this).lower() for l in lits}
                if not vals <= allowed_vals:
                    return False, "query references scope value outside role allowlist"

    # Pass 2: Verify conjunctive positive scope restriction on every top-level query branch.
    def _scope_has_conjunctive_filter(sc) -> bool:
        sel = sc.expression
        if isinstance(sel, exp.Select):
            where = sel.args.get("where")
            if where is not None and where.this is not None:
                for conj in _conjuncts(where.this):
                    if isinstance(conj, (exp.EQ, exp.In)):
                        if isinstance(conj, exp.In) and conj.args.get("query") is not None:
                            continue
                        lits = [l for l in conj.find_all(exp.Literal) if l.is_string]
                        if not lits:
                            continue
                        try:
                            cols = _clause_leaves(conj, sc, schema)
                        except Exception:
                            continue
                        if cols & scope_cols:
                            vals = {str(l.this).lower() for l in lits}
                            if vals and vals <= allowed_vals:
                                return True
            # If outer SELECT wraps a derived table / CTE, every source subquery must itself be conjunctively scoped
            sub_sources = [src for src in sc.sources.values() if hasattr(src, "expression") and isinstance(src.expression, (exp.Select, exp.Union, exp.Intersect, exp.Except))]
            if sub_sources and all(_scope_has_conjunctive_filter(src) for src in sub_sources):
                return True
            return False
        if isinstance(sel, (exp.Union, exp.Intersect, exp.Except)):
            union_scopes = getattr(sc, "union_scopes", None) or []
            return bool(union_scopes) and all(_scope_has_conjunctive_filter(us) for us in union_scopes)
        return False

    if not _scope_has_conjunctive_filter(root):
        return False, "query is not conjunctively limited to role scope"
    return True, "scope allowed"


def trace_sql_strict(sql: str, schema: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Parse SQL and trace ALL columns across outputs, filters, joins, groups, sorts, subqueries, CTEs, and UNIONs."""
    text = normalize_table_refs(sql).strip().rstrip(";").strip()
    if not text:
        raise ValueError("empty sql")
    statements = [s for s in sqlglot.parse(text, read=_SQL_DIALECT) if s is not None]
    if len(statements) != 1:
        raise ValueError("expected one statement")
    tree = statements[0]
    if type(tree).__name__ not in _READONLY_ROOTS:
        raise ValueError("not a read-only query")
    if _has_star(tree):
        raise ValueError("SELECT * is not permitted")

    qualified = qualify(
        tree,
        schema=schema,
        dialect=_SQL_DIALECT,
        validate_qualify_columns=True,
        identify=False,
    )
    cte_names = {c.alias_or_name.lower() for c in qualified.find_all(exp.CTE)}
    tables = sorted({t.name.lower() for t in qualified.find_all(exp.Table) if t.name and t.name.lower() not in cte_names})
    if not tables:
        raise ValueError("no tables referenced")
    for t in tables:
        if t not in schema:
            raise ValueError(f"unknown table: {t}")

    root = build_scope(qualified)
    if root is None:
        raise ValueError("no scope")

    outputs: list[tuple[str, set[str], bool]] = []
    # Trace top-level outputs (including every UNION branch)
    def _collect_top_selects(node) -> list[exp.Select]:
        if isinstance(node, exp.Select):
            return [node]
        if isinstance(node, exp.Subquery):
            return _collect_top_selects(node.this)
        if isinstance(node, (exp.Union, exp.Intersect, exp.Except)):
            return _collect_top_selects(node.this) + _collect_top_selects(node.expression)
        return []

    top_selects = _collect_top_selects(qualified)
    if not top_selects:
        raise ValueError("no select branches")

    for br in top_selects:
        for s in br.selects:
            name = s.alias_or_name
            if not name or name == "*":
                raise ValueError("unexpanded star")
            node = lineage(name, br, schema=schema, dialect=_SQL_DIALECT)
            leaves = {lab for l in node.walk() if not l.downstream for lab in [_leaf_label(l)] if lab is not None}
            e = node.expression
            inner = e.this if isinstance(e, exp.Alias) else e
            aggregated = inner.find(exp.AggFunc) is not None
            outputs.append((name, leaves, aggregated))

    if not outputs:
        raise ValueError("no output columns")

    filters: set[str] = set()
    groups: set[str] = set()
    sorts: set[str] = set()
    literal_filters: set[str] = set()
    all_select_leaves: set[str] = set()

    for scope in root.traverse():
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        # Trace every projection in every subquery/CTE too so nothing hides in an unused subquery column
        for s in sel.selects:
            name = s.alias_or_name
            if name and name != "*":
                try:
                    all_select_leaves |= _lineage_leaves(name, sel, schema, scope=scope)
                except Exception:
                    pass
        for key in ("where", "having"):
            node = sel.args.get(key)
            if node is not None and node.this is not None:
                filters |= _clause_leaves(node.this, scope, schema)
                for pred in node.this.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
                    if any(True for _ in pred.find_all(exp.Literal)):
                        try:
                            literal_filters |= _clause_leaves(pred, scope, schema)
                        except Exception:
                            pass
        for j in sel.args.get("joins") or []:
            if j.args.get("on") is not None:
                filters |= _clause_leaves(j.args["on"], scope, schema)
        grp = sel.args.get("group")
        if grp is not None:
            for g in grp.expressions:
                groups |= _clause_leaves(g, scope, schema)
        order = sel.args.get("order")
        if order is not None:
            for o in order.expressions:
                sorts |= _clause_leaves(o.this if isinstance(o, exp.Ordered) else o, scope, schema)

    all_leaves = set().union(*[lv for _, lv, _ in outputs]) | all_select_leaves | filters | groups | sorts
    return {
        "qualified": qualified,
        "tables": tables,
        "outputs": outputs,
        "filters": filters,
        "groups": groups,
        "sorts": sorts,
        "literal_filters": literal_filters,
        "all": all_leaves,
    }


def _derived_computed_or_accompanied(dname: str, tr: dict[str, Any], policy: Any) -> bool:
    dd = policy.derived.get(dname) or {}
    pins = {c.lower() for c in (dd.get("protectedInputs") or [])}
    srcs = {c.lower() for c in (dd.get("sourceColumns") or [])}
    shown = set().union(*[lv for _, lv, _ in tr["outputs"]])
    if srcs <= shown:
        return True
    for _, lv, _ in tr["outputs"]:
        if lv & pins and lv & (srcs - pins):
            return True
    return False


def check_sql_access(
    sql: str,
    role: str,
    policy: Any,
    official_result: bool,
) -> tuple[bool, str, dict[str, Any]]:
    """Default-deny SQL access control for BOTH official and exploratory queries."""
    role_l = (role or "").strip().lower()
    role_decl = (policy.roles or {}).get(role_l)
    if not isinstance(role_decl, dict):
        return False, "role has no access declaration", {}

    try:
        tr = trace_sql_strict(sql, policy.schema)
    except Exception as e:
        return False, f"sql denied by strict parser/lineage ({type(e).__name__}: {str(e)[:120]})", {}

    # 1. Restricted and unknown column check across EVERY column touched anywhere in the query
    for col in sorted(tr["all"]):
        if col.startswith("?") or "." not in col:
            return False, f"untraceable column reference: {col}", tr
        k = policy.kind(col)
        if k == "restricted":
            return False, "query touches restricted data", tr
        if k == "unknown":
            return False, f"query touches column with no access declaration: {col}", tr

    direct = {c.lower() for c in (role_decl.get("exploratoryColumns") or [])}
    role_derived = set(role_decl.get("exploratoryDerived") or [])
    official_role = bool(role_decl.get("official"))

    derived_shown: set[str] = set()
    official_inputs_only: set[str] = set()
    protected_inputs: set[str] = set()
    for dname, dd in (policy.derived or {}).items():
        pins = {c.lower() for c in (dd.get("protectedInputs") or [])}
        protected_inputs |= pins
        srcs = {c.lower() for c in (dd.get("sourceColumns") or [])}
        for _, lv, _ in tr["outputs"]:
            if not (lv & pins):
                continue
            if lv & (srcs - pins):
                derived_shown.add(dname)
            elif not official_result:
                derived_shown.add(dname)
            else:
                official_inputs_only.add(dname)

    shown = set().union(*[lv for _, lv, _ in tr["outputs"]])
    measures_shown = {c for c in shown if policy.kind(c) == "measure"}
    hidden = (tr["filters"] | tr["sorts"]) - shown
    hidden_measures = {c for c in hidden if policy.kind(c) == "measure"}

    split_cols: set[str] = set()
    for _, lv, aggregated in tr["outputs"]:
        if not aggregated:
            split_cols |= lv
    split_cols |= set(tr["literal_filters"])
    split_dims = {
        dim_id
        for dim_id, dd in (policy.dimensions or {}).items()
        if split_cols & {c.lower() for c in (dd.get("columns") or [])}
    }

    def official_metric_allows() -> bool:
        if not official_result or not official_role:
            return False
        for mid, md in (policy.metrics or {}).items():
            if role_l not in (md.get("roles") or []):
                continue
            srcs = {c.lower() for c in (md.get("sourceColumns") or [])}
            inputs = {c.lower() for c in (md.get("shownInputs") or [])} | srcs
            if not (measures_shown & srcs):
                continue
            if not measures_shown <= (inputs | direct):
                continue
            if not hidden_measures <= (inputs | direct):
                continue
            if any(policy.dimension_status(d, mid) != "official" for d in split_dims if policy.dimension_status(d, mid) != "none"):
                continue
            return True
        return False

    unexplained = {c for c in measures_shown if c not in direct}
    unexplained_hidden = {c for c in hidden_measures if c not in direct and c not in protected_inputs}

    for dname in official_inputs_only - derived_shown:
        if not official_metric_allows():
            return False, "query shows an input of a derived measure outside an official result", tr

    derived_ok = True
    for dname in derived_shown:
        if dname in role_derived and not _derived_computed_or_accompanied(dname, tr, policy):
            return False, "query shows an input of a derived measure without that measure", tr
        if dname in role_derived:
            for d in split_dims:
                if policy.dimension_status(d, dname) == "unsupported":
                    derived_ok = False
            continue
        if official_role and split_dims and all(policy.dimension_status(d, dname) in ("none", "official") for d in split_dims) and any(policy.dimension_status(d, dname) == "official" for d in split_dims):
            continue
        if official_metric_allows():
            for d in split_dims:
                if policy.dimension_status(d, dname) not in ("none", "official"):
                    derived_ok = False
            continue
        derived_ok = False
    if not derived_ok:
        return False, "query shows a derived measure this role cannot read at this breakdown", tr

    derived_inputs = set()
    for dname in derived_shown:
        dd = (policy.derived or {}).get(dname) or {}
        derived_inputs |= {c.lower() for c in (dd.get("sourceColumns") or [])}
    remaining = unexplained - derived_inputs
    if remaining or unexplained_hidden:
        if not official_metric_allows():
            return False, "query shows measure columns this role cannot read", tr

    hidden_protected = {c for c in hidden_measures if c in protected_inputs}
    if hidden_protected and not derived_shown:
        if not official_metric_allows():
            return False, "query filters or sorts by an input of a derived measure", tr

    # 2. Strict scope allowlist check
    scope = role_decl.get("scope") or {}
    scope_cols = {c.lower() for c in (scope.get("columns") or [])}
    if scope_cols:
        allowed_vals = {str(v).lower() for v in (scope.get("values") or [])}
        ok_scope, scope_reason = _check_scope_enforcement(tr["qualified"], policy.schema, scope_cols, allowed_vals)
        if not ok_scope:
            return False, scope_reason, tr

    return True, "allowed", tr


def check_rows_access(
    rows: list[dict[str, Any]],
    role: str,
    policy: Any,
) -> tuple[bool, str]:
    """Post-execution row-level allowlist check. Default-deny on any restricted column or out-of-scope row."""
    role_l = (role or "").strip().lower()
    role_decl = (policy.roles or {}).get(role_l)
    if not isinstance(role_decl, dict):
        return False, "role has no access declaration"

    restricted_short = {
        col.lower()
        for cols in (policy.schema or {}).values()
        for col, kind in cols.items()
        if str(kind).lower() == "restricted"
    }
    scope = role_decl.get("scope") or {}
    scope_cols = [c.lower() for c in (scope.get("columns") or [])]
    short_scope_cols = {sc.split(".")[-1].lower() for sc in scope_cols}
    allowed_vals = {str(v).lower() for v in (scope.get("values") or [])}

    for r in rows:
        if not isinstance(r, dict):
            return False, "unexpected non-dict row"
        for k, v in r.items():
            kl = str(k).lower()
            if kl in restricted_short:
                return False, f"returned row contains restricted column: {k}"
            if short_scope_cols and kl in short_scope_cols:
                if str(v or "").strip().lower() not in allowed_vals:
                    return False, f"returned row outside role scope: {k}={v}"
    return True, "rows allowed"
