"""Static SQL AST security and anti-fan-out granularity guardrails."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

import sqlglot
from sqlglot import exp

from mcp_server.config import GranularityRule, WarehouseConfig

ALLOWED_ROOT_TYPES = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)

FORBIDDEN_NODE_TYPES = tuple(
    t
    for t in (
        getattr(exp, name, None)
        for name in (
            "Drop",
            "Delete",
            "Update",
            "Insert",
            "Alter",
            "Copy",
            "Attach",
            "Detach",
            "Create",
            "TruncateTable",
            "Merge",
            "Grant",
            "Revoke",
            "Set",
            "Pragma",
            "Command",
            "Use",
            "Execute",
            "Call",
            "LoadData",
            "Export",
        )
    )
    if t is not None
)

FORBIDDEN_KEYWORDS = (
    "DROP",
    "DELETE",
    "UPDATE",
    "INSERT",
    "ALTER",
    "COPY",
    "ATTACH",
    "DETACH",
    "TRUNCATE",
    "CREATE",
    "MERGE",
    "GRANT",
    "REVOKE",
    "PRAGMA",
)


@dataclass
class GuardrailResult:
    """Outcome of static SQL validation and rewriting."""

    allowed: bool
    rewritten_sql: str | None = None
    error: str | None = None
    fix_hint: str | None = None
    limit_applied: int | None = None
    was_clamped: bool = False
    warnings: list[str] = field(default_factory=list)


def _is_select_aggregated(select_node: exp.Select) -> bool:
    """Return True if a SELECT node aggregates rows (GROUP BY, DISTINCT, or scalar aggregate)."""
    if select_node.args.get("group") is not None:
        return True
    if select_node.args.get("distinct") is not None:
        return True
    for expr in select_node.expressions:
        if any(isinstance(node, exp.AggFunc) for node in expr.walk()):
            return True
    return False


def _normalize_table_name(table_expr: exp.Table) -> list[str]:
    """Return candidate lowercase names for matching rules (full db.table and bare table)."""
    name = (table_expr.name or "").lower()
    db = (table_expr.db or "").lower()
    catalog = (table_expr.catalog or "").lower()
    candidates = []
    if catalog and db and name:
        candidates.append(f"{catalog}.{db}.{name}")
    if db and name:
        candidates.append(f"{db}.{name}")
    if name:
        candidates.append(name)
    return candidates


def _extract_direct_tables_from_source(
    source_expr: exp.Expression | None,
    cte_map: dict[str, set[str]],
) -> set[str]:
    """Extract unaggregated base table names referenced directly at this SELECT level."""
    if source_expr is None:
        return set()

    if isinstance(source_expr, exp.Table):
        name_lower = (source_expr.name or "").lower()
        if not source_expr.db and name_lower in cte_map:
            return set(cte_map[name_lower])
        return set(_normalize_table_name(source_expr))

    if isinstance(source_expr, exp.Subquery):
        inner = source_expr.this
        if isinstance(inner, exp.Select):
            if _is_select_aggregated(inner):
                return set()
            return _collect_select_unaggregated_tables(inner, cte_map)
        return set()

    if isinstance(source_expr, exp.Join):
        return _extract_direct_tables_from_source(source_expr.this, cte_map)

    return set()


def _collect_select_unaggregated_tables(
    select_node: exp.Select,
    parent_cte_map: dict[str, set[str]],
) -> set[str]:
    """Collect unaggregated base tables directly joined in this SELECT."""
    cte_map = dict(parent_cte_map)
    with_clause = select_node.args.get("with_")
    if isinstance(with_clause, exp.With):
        for cte in with_clause.expressions:
            if isinstance(cte, exp.CTE):
                alias = (cte.alias_or_name or "").lower()
                inner = cte.this
                if isinstance(inner, exp.Select):
                    if _is_select_aggregated(inner):
                        cte_map[alias] = set()
                    else:
                        cte_map[alias] = _collect_select_unaggregated_tables(inner, cte_map)
                else:
                    cte_map[alias] = set()

    tables: set[str] = set()
    from_clause = select_node.args.get("from_")
    if isinstance(from_clause, exp.From):
        tables.update(_extract_direct_tables_from_source(from_clause.this, cte_map))

    for join in select_node.args.get("joins") or []:
        if isinstance(join, exp.Join):
            tables.update(_extract_direct_tables_from_source(join.this, cte_map))

    return tables


def _find_granularity_conflict(
    tree: exp.Expression,
    rules: Iterable[GranularityRule],
    table_grains: dict[str, str],
) -> tuple[str, str] | None:
    """Inspect all SELECT nodes for direct joins between incompatible tables/grains."""
    rule_list = list(rules)
    if not rule_list:
        return None

    for node in tree.walk():
        if not isinstance(node, exp.Select):
            continue

        # Build CTE map visible to this select (and its ancestors' WITH clauses are handled top-down,
        # so we only evaluate top-level or nested selects with an empty/local CTE map if not already visited).
        direct_tables = _collect_select_unaggregated_tables(node, {})
        if len(direct_tables) < 2:
            continue

        # Check all pairs against rules
        table_list = sorted(direct_tables)
        for i in range(len(table_list)):
            for j in range(i + 1, len(table_list)):
                t1, t2 = table_list[i], table_list[j]
                g1 = table_grains.get(t1)
                g2 = table_grains.get(t2)

                for rule in rule_list:
                    if rule.left_table and rule.right_table:
                        lt = rule.left_table.lower()
                        rt = rule.right_table.lower()
                        if (t1 == lt and t2 == rt) or (t1 == rt and t2 == lt):
                            msg = (
                                f"Granularity conflict: direct unaggregated JOIN between "
                                f"'{t1}' and '{t2}'. {rule.reason}"
                            )
                            return msg, rule.suggestion

                    if rule.left_grain and rule.right_grain and g1 and g2:
                        lg = rule.left_grain.lower()
                        rg = rule.right_grain.lower()
                        if (g1.lower() == lg and g2.lower() == rg) or (
                            g1.lower() == rg and g2.lower() == lg
                        ):
                            msg = (
                                f"Granularity conflict: direct unaggregated JOIN between "
                                f"'{t1}' (grain={g1}) and '{t2}' (grain={g2}). {rule.reason}"
                            )
                            return msg, rule.suggestion

    return None


def _inject_or_clamp_limit(
    tree: exp.Expression,
    max_limit: int,
) -> tuple[exp.Expression, int, bool, list[str]]:
    """Ensure the outer query has a LIMIT <= max_limit."""
    warnings: list[str] = []
    was_clamped = False
    limit_applied = max_limit

    if isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        limit_node = tree.args.get("limit")
        if limit_node is None:
            tree.set("limit", exp.Limit(expression=exp.Literal.number(max_limit)))
            warnings.append(f"Auto-injected LIMIT {max_limit}.")
        else:
            limit_expr = limit_node.expression
            if isinstance(limit_expr, exp.Literal) and limit_expr.is_int:
                requested = int(limit_expr.this)
                if requested > max_limit:
                    limit_node.set("expression", exp.Literal.number(max_limit))
                    was_clamped = True
                    warnings.append(
                        f"Requested LIMIT {requested} exceeded max {max_limit}; clamped to {max_limit}."
                    )
                else:
                    limit_applied = requested
            else:
                # Non-literal limit expression: wrap in bounded subquery
                tree = exp.select("*").from_(tree.subquery(alias="_bounded_query")).limit(max_limit)
                was_clamped = True
                warnings.append(f"Wrapped non-literal LIMIT with outer LIMIT {max_limit}.")
    else:
        tree = exp.select("*").from_(tree.subquery(alias="_bounded_query")).limit(max_limit)
        warnings.append(f"Auto-injected outer LIMIT {max_limit}.")

    return tree, limit_applied, was_clamped, warnings


def validate_and_rewrite_sql(
    sql: str,
    config: WarehouseConfig | None = None,
    *,
    max_limit: int | None = None,
    granularity_rules: list[GranularityRule] | None = None,
    table_grains: dict[str, str] | None = None,
) -> GuardrailResult:
    """Validate SQL AST for read-only safety, granularity conflicts, and LIMIT enforcement."""
    if not sql or not sql.strip():
        return GuardrailResult(
            allowed=False,
            error="Empty SQL query.",
            fix_hint="Provide a valid SELECT or WITH ... SELECT query.",
        )

    effective_max_limit = max_limit or (config.max_query_limit if config else 500)

    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        return GuardrailResult(
            allowed=False,
            error=f"SQL syntax error: {exc}",
            fix_hint="Fix SQL syntax using valid DuckDB SELECT/WITH syntax.",
        )

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return GuardrailResult(
            allowed=False,
            error=f"Expected exactly 1 SQL statement, got {len(statements)}.",
            fix_hint="Submit a single read-only SELECT or WITH ... SELECT statement.",
        )

    tree = statements[0]

    # 1. Root statement type check
    if not isinstance(tree, ALLOWED_ROOT_TYPES):
        stmt_type = type(tree).__name__.upper()
        return GuardrailResult(
            allowed=False,
            error=f"Forbidden SQL statement type: {stmt_type}. Only SELECT / WITH queries are allowed.",
            fix_hint="Rewrite as a read-only SELECT or WITH ... SELECT query.",
        )

    # 2. Deep AST scan for forbidden DDL/DML/admin nodes (e.g., DROP/DELETE/UPDATE/INSERT/ALTER/COPY/ATTACH)
    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODE_TYPES):
            node_type = type(node).__name__.upper()
            return GuardrailResult(
                allowed=False,
                error=f"Forbidden SQL operation detected in AST: {node_type}.",
                fix_hint="Remove DDL/DML/filesystem operations; only read-only SELECT queries are permitted.",
            )

    # Guard against SELECT ... INTO
    if isinstance(tree, exp.Select) and tree.args.get("into") is not None:
        return GuardrailResult(
            allowed=False,
            error="Forbidden SELECT ... INTO statement.",
            fix_hint="Remove the INTO clause and return rows directly with SELECT.",
        )

    # 3. Granularity conflict check
    if granularity_rules is not None or table_grains is not None:
        rules = granularity_rules or []
        grains = {k.lower(): v for k, v in (table_grains or {}).items()}
    elif config is not None:
        rules, grains = config.load_granularity_config()
    else:
        rules, grains = [], {}

    conflict = _find_granularity_conflict(tree, rules, grains)
    if conflict is not None:
        err_msg, hint = conflict
        return GuardrailResult(
            allowed=False,
            error=err_msg,
            fix_hint=hint,
        )

    # 4. Enforce LIMIT
    rewritten_tree, limit_applied, was_clamped, warnings = _inject_or_clamp_limit(
        tree, effective_max_limit
    )
    rewritten_sql = rewritten_tree.sql(dialect="duckdb")

    return GuardrailResult(
        allowed=True,
        rewritten_sql=rewritten_sql,
        limit_applied=limit_applied,
        was_clamped=was_clamped,
        warnings=warnings,
    )
