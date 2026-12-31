"""Build and check a verified query template for a new official metric.

The intake agent drafts the metric formula as a typed expression over catalog
measures, for example "sum(daily_sales.net_sales)". Plain code then:

* parses the expression (a small grammar: numbers, catalog measures, sum, +, -, *, /,
  parentheses);
* builds one SELECT template from it over the known Glue tables, using the same
  promotion window, eligible store rule, and subject filter as the existing
  official templates;
* checks the built SQL: it parses as one SELECT, reads only catalog tables and
  columns, returns the metric column, and keeps the <SUBJECT_ID> filter;
* dry runs it for one catalog subject before anything is published.

No question text is read anywhere here.
"""
from __future__ import annotations

import re

GLUE = '"arn:aws:glue:<REGION>:<ACCOUNT_ID>:table/<GLUE_DATABASE>/{table}"'

# Catalog measures a formula may use, and how each is computed per store.
MEASURES = {
    "daily_sales.net_sales": "promo",
    "daily_sales.units": "promo",
    "products.unit_cost": "product",
    "daily_sales.baseline_net_sales": "baseline",
    "daily_sales.baseline_units": "baseline",
}
ELIGIBLE_STORE_DAYS = 60

_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([A-Za-z_][A-Za-z0-9_.]*)|(.))")


class FormulaError(ValueError):
    pass


def _tokens(text: str) -> list[tuple[str, str]]:
    out = []
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            break
        pos = m.end()
        if m.group(1) is not None:
            out.append(("num", m.group(1)))
        elif m.group(2) is not None:
            out.append(("name", m.group(2)))
        elif m.group(3).strip():
            out.append(("op", m.group(3)))
    if text[pos:].strip():
        raise FormulaError("formula has a character that is not allowed")
    return out


class _Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0
        self.measures: set[str] = set()

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def take(self):
        tok = self.peek()
        self.pos += 1
        return tok

    def expr(self):
        node = self.term()
        while self.peek() in (("op", "+"), ("op", "-")):
            op = self.take()[1]
            node = ("bin", op, node, self.term())
        return node

    def term(self):
        node = self.factor()
        while self.peek() in (("op", "*"), ("op", "/")):
            op = self.take()[1]
            node = ("bin", op, node, self.factor())
        return node

    def factor(self):
        kind, value = self.take()
        if kind == "num":
            return ("num", value)
        if kind == "op" and value == "(":
            node = self.expr()
            if self.take() != ("op", ")"):
                raise FormulaError("formula has an unclosed parenthesis")
            return node
        if kind == "op" and value == "-":
            return ("neg", self.factor())
        if kind == "name":
            if value.lower() == "sum":
                if self.take() != ("op", "("):
                    raise FormulaError("sum needs parentheses")
                k2, measure = self.take()
                if k2 != "name":
                    raise FormulaError("sum needs a catalog measure")
                if self.take() != ("op", ")"):
                    raise FormulaError("sum has an unclosed parenthesis")
                return self.measure(measure)
            return self.measure(value)
        raise FormulaError("formula is not a valid expression")

    def measure(self, name):
        key = name.lower()
        if key not in MEASURES:
            raise FormulaError("formula uses a measure that is not in the catalog: " + name)
        self.measures.add(key)
        return ("measure", key)


def parse_formula(text) -> tuple[tuple, set[str]]:
    if not isinstance(text, str) or not text.strip():
        raise FormulaError("formula_expression is required for a new metric")
    if len(text) > 300:
        raise FormulaError("formula_expression is longer than 300 characters")
    parser = _Parser(_tokens(text))
    node = parser.expr()
    if parser.pos != len(parser.tokens):
        raise FormulaError("formula has unexpected text after the expression")
    if not parser.measures:
        raise FormulaError("formula_expression must use at least one catalog measure")
    return node, parser.measures


def _render(node) -> str:
    kind = node[0]
    if kind == "num":
        return node[1]
    if kind == "measure":
        column = '"' + node[1].split(".", 1)[1] + '"'
        # unit cost is one value per product, so take MIN; summed measures add up over stores.
        return "MIN(" + column + ")" if MEASURES[node[1]] == "product" else "SUM(" + column + ")"
    if kind == "neg":
        return "(-" + _render(node[1]) + ")"
    if kind == "bin":
        left, right = _render(node[2]), _render(node[3])
        if node[1] == "/":
            return left + " / NULLIF(" + right + ", 0)"
        return "(" + left + " " + node[1] + " " + right + ")"
    raise FormulaError("formula is not a valid expression")


def build_template_sql(metric_id: str, formula_expression: str) -> tuple[str, list[str], set[str]]:
    """Return (sql, tables, measures) for a new metric."""
    node, measures = parse_formula(formula_expression)
    kinds = {MEASURES[m] for m in measures}
    promo = lambda col: 'SUM(CASE WHEN d."sale_date" BETWEEN p."start_date" AND p."end_date" THEN d."' + col + '" ELSE 0 END)'
    base = lambda col: 'SUM(CASE WHEN d."sale_date" < p."start_date" THEN d."' + col + '" ELSE 0 END)'
    inner_cols = [
        'p."promo_id"', 'p."promo_name"', 'd."store_id"',
        'ROUND(' + promo("net_sales") + ', 2) AS "net_sales"',
        'ROUND(' + promo("units") + ', 2) AS "units"',
        'ROUND(' + base("net_sales") + ', 2) AS "baseline_net_sales"',
        'ROUND(' + base("units") + ', 2) AS "baseline_units"',
        'COUNT(DISTINCT CASE WHEN d."sale_date" BETWEEN p."start_date" AND p."end_date" THEN d."sale_date" END) AS "promo_days"',
        'COUNT(DISTINCT CASE WHEN d."sale_date" < p."start_date" THEN d."sale_date" END) AS "baseline_days"',
        'MAX(d."sale_date") AS "latest_sale_date"',
    ]
    tables = ["promotions", "daily_sales", "stores"]
    joins = [
        "JOIN " + GLUE.format(table="daily_sales") + ' AS d ON d."sku_id" = p."sku_id"',
        "JOIN " + GLUE.format(table="stores") + ' AS s ON d."store_id" = s."store_id"',
    ]
    if "product" in kinds:
        inner_cols.append('MIN(pr."unit_cost") AS "unit_cost"')
        joins.append("JOIN " + GLUE.format(table="products") + ' AS pr ON pr."sku_id" = p."sku_id"')
        tables.append("products")
    where = 'WHERE p."promo_id" = \'<SUBJECT_ID>\''
    if "baseline" in kinds:
        where += (' AND d."sale_date" >= p."start_date" - (DATE_DIFF(\'day\', p."start_date", p."end_date") + 1) * INTERVAL \'1\' DAY')
    else:
        where += ' AND d."sale_date" >= p."start_date"'
    where += (' AND d."sale_date" <= p."end_date"'
              ' AND s."opened_on" <= p."end_date" - INTERVAL \'' + str(ELIGIBLE_STORE_DAYS) + '\' DAY')
    inner = ("SELECT " + ", ".join(inner_cols) + " FROM " + GLUE.format(table="promotions") + " AS p "
             + " ".join(joins) + " " + where + ' GROUP BY p."promo_id", p."promo_name", d."store_id"')
    outer_cols = [
        '"promo_id"', '"promo_name"',
        'ROUND(SUM("net_sales"), 2) AS "promo_sales"',
        'ROUND(SUM("units"), 2) AS "promo_units"',
    ]
    if "product" in kinds:
        outer_cols.append('MIN("unit_cost") AS "unit_cost"')
    if "baseline" in kinds:
        outer_cols.append('ROUND(SUM("baseline_net_sales"), 2) AS "baseline_sales"')
    outer_cols.append('ROUND(' + _render(node) + ', 4) AS "' + metric_id + '"')
    outer_cols += ['COUNT(DISTINCT "store_id") AS "store_count"', 'MAX("promo_days") AS "promo_days"']
    if "baseline" in kinds:
        outer_cols.append('MAX("baseline_days") AS "baseline_days"')
    outer_cols.append('MAX("latest_sale_date") AS "latest_sale_date"')
    sql = "SELECT " + ", ".join(outer_cols) + " FROM ( " + inner + ' ) AS t GROUP BY "promo_id", "promo_name"'
    return sql, tables, measures


_TABLE_REF = re.compile(r'table/<GLUE_DATABASE>/([A-Za-z_][A-Za-z0-9_]*)"')
_QUOTED = re.compile(r'"([A-Za-z_][A-Za-z0-9_]*)"')
_FORBIDDEN = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|MERGE|GRANT|REVOKE|TRUNCATE|UNLOAD|CALL)\b", re.I)


def check_template_sql(sql: str, metric_id: str, schema: dict, allowed_tables: list[str]) -> list[str]:
    """Static checks on a built template. Empty list means it passed."""
    problems = []
    text = (sql or "").strip()
    if not text.upper().startswith("SELECT"):
        problems.append("query template must be one SELECT")
    if ";" in text.rstrip(";"):
        problems.append("query template must be a single statement")
    if _FORBIDDEN.search(text):
        problems.append("query template must be read only")
    if text.count("(") != text.count(")"):
        problems.append("query template parentheses do not balance")
    if "<SUBJECT_ID>" not in text:
        problems.append("query template must keep the <SUBJECT_ID> subject filter")
    tables = _TABLE_REF.findall(text)
    if not tables:
        problems.append("query template reads no known Glue table")
    for table in tables:
        if table not in schema or table not in allowed_tables:
            problems.append("query template reads a table that is not allowed: " + table)
    known_columns = {c for t in schema.values() for c in t}
    aliases = set(re.findall(r'AS\s+"([A-Za-z_][A-Za-z0-9_]*)"', text))
    aliases |= {"t", "p", "d", "s", "pr"}
    for name in _QUOTED.findall(text):
        if name in known_columns or name in aliases or name == metric_id:
            continue
        problems.append("query template uses a column that is not in the catalog: " + name)
    if metric_id not in aliases:
        problems.append("query template does not return the metric column " + metric_id)
    try:
        import sqlglot  # optional stricter parse
        parsed = sqlglot.parse(text.replace("<SUBJECT_ID>", "X").replace("<REGION>", "r")
                               .replace("<ACCOUNT_ID>", "0").replace("<GLUE_DATABASE>", "db"), read="presto")
        if len(parsed) != 1 or parsed[0] is None or parsed[0].key != "select":
            problems.append("query template does not parse as one SELECT")
    except ImportError:
        pass
    except Exception as exc:
        problems.append("query template does not parse: " + type(exc).__name__)
    return problems


def dry_run_sql(sql: str, subject_id: str) -> str:
    return sql.replace("<SUBJECT_ID>", subject_id.replace("'", "''"))


_MONEY = {"daily_sales.net_sales", "daily_sales.baseline_net_sales", "products.unit_cost"}


def _has_division(node) -> bool:
    if node[0] == "bin":
        return node[1] == "/" or _has_division(node[2]) or _has_division(node[3])
    if node[0] == "neg":
        return _has_division(node[1])
    return False


def value_kind(formula_expression: str) -> str:
    """Display kind for a new metric, from its formula: percent, currency, or number."""
    node, measures = parse_formula(formula_expression)
    if _has_division(node):
        return "percent"
    if measures & _MONEY:
        return "currency"
    return "number"
