"""Zero-hallucination sqlglot AST drill-down engine and SQL trust-badge metadata extractor."""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

from mcp_server.config import WarehouseConfig
from mcp_server.guardrails import validate_and_rewrite_sql

# Human-friendly Chinese labels for common Olist analytical dimensions
DIMENSION_LABELS: dict[str, str] = {
    "customer_state": "客户所在州",
    "customer_city": "客户城市",
    "primary_seller_state": "主商户所在州",
    "seller_state": "商户所在州",
    "primary_product_category_en": "主商品品类",
    "product_category_name_english": "商品品类",
    "primary_payment_type": "主支付方式",
    "payment_type": "支付方式",
    "credit_risk_tier": "授信风险等级",
    "business_segment": "商户行业类目",
    "order_purchase_month": "下单月份",
    "order_status": "订单状态",
    "funnel_origin": "招商渠道",
    "lead_type": "线索类型",
    "is_high_installment": "是否高分期",
    "is_mixed_payment": "是否混合支付",
    "is_delivery_late": "是否配送延误",
    "is_seller_ship_late": "是否备货延误",
}

_VALID_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def get_dimension_label(dim: str) -> str:
    """Return a user-friendly Chinese label for a dimension column."""
    return DIMENSION_LABELS.get(dim, dim)


def _normalize_table_ref(tbl: exp.Table) -> str:
    parts = [p for p in (tbl.catalog, tbl.db, tbl.name) if p]
    return ".".join(parts)


def _extract_cte_names(tree: exp.Expression) -> set[str]:
    names: set[str] = set()
    for cte in tree.find_all(exp.CTE):
        alias = cte.alias_or_name
        if alias:
            names.add(alias.lower())
    return names


def _check_ast_drilldown_eligibility(tree: exp.Expression) -> tuple[bool, str | None]:
    """Determine whether a parsed SQL AST can be deterministically rewritten for drill-down."""
    if not isinstance(tree, exp.Select):
        return (
            False,
            f"当前查询为复合集合操作（{type(tree).__name__.upper()}），需回退大模型重新生成下钻 SQL。",
        )

    if tree.args.get("with_") is not None:
        return (
            False,
            "当前查询包含多层 CTE 嵌套，为避免维度作用域歧义，已自动回退大模型处理。",
        )

    from_clause = tree.args.get("from_")
    if from_clause is None or not isinstance(from_clause.this, exp.Table):
        return (
            False,
            "当前查询源自子查询而非直连数仓表，已自动回退大模型处理。",
        )

    for join in tree.args.get("joins") or []:
        if isinstance(join, exp.Join) and not isinstance(join.this, exp.Table):
            return (
                False,
                "当前查询包含派生子查询 JOIN，已自动回退大模型处理。",
            )

    if any(True for _ in tree.find_all(exp.Window)):
        return (
            False,
            "当前查询包含窗口函数（OVER），直接改写 GROUP BY 可能改变窗口语义，已回退大模型处理。",
        )

    # Check if there is at least one aggregate function in SELECT projections
    has_agg = any(
        isinstance(node, exp.AggFunc)
        for proj in tree.expressions
        for node in proj.walk()
    )
    if not has_agg:
        return (
            False,
            "当前查询为明细查询（无聚合函数），不支持按维度聚合下钻。",
        )

    return True, None


def extract_sql_trust_summary(
    sql: str,
    config: WarehouseConfig | None = None,
) -> dict[str, Any]:
    """Parse SQL via sqlglot and extract trust-badge facts (tables, filters, aggs, eligibility)."""
    if not sql or not sql.strip():
        return {
            "guardrail_passed": False,
            "tables": [],
            "filters": [],
            "aggregations": [],
            "group_by": [],
            "limit": None,
            "can_ast_drilldown": False,
            "fallback_reason": "SQL 为空。",
        }

    guard = validate_and_rewrite_sql(sql, config=config)
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        return {
            "guardrail_passed": False,
            "tables": [],
            "filters": [],
            "aggregations": [],
            "group_by": [],
            "limit": None,
            "can_ast_drilldown": False,
            "fallback_reason": f"SQL 语法解析失败：{exc}",
        }

    cte_names = _extract_cte_names(tree)
    tables: list[str] = []
    seen_tables: set[str] = set()
    for tbl in tree.find_all(exp.Table):
        raw_name = (tbl.name or "").lower()
        if not tbl.db and raw_name in cte_names:
            continue
        full = _normalize_table_ref(tbl)
        if full and full.lower() not in seen_tables:
            seen_tables.add(full.lower())
            tables.append(full)

    filters: list[str] = []
    if isinstance(tree, exp.Select):
        where_node = tree.args.get("where")
        if where_node is not None and where_node.this is not None:
            filters.append(where_node.this.sql(dialect="duckdb"))
    else:
        for where_node in tree.find_all(exp.Where):
            if where_node.this is not None:
                txt = where_node.this.sql(dialect="duckdb")
                if txt not in filters:
                    filters.append(txt)

    aggs: list[str] = []
    seen_aggs: set[str] = set()
    for agg in tree.find_all(exp.AggFunc):
        name = agg.sql_name().upper()
        if name not in seen_aggs:
            seen_aggs.add(name)
            aggs.append(name)

    group_by: list[str] = []
    if isinstance(tree, exp.Select):
        group_node = tree.args.get("group")
        if group_node is not None:
            for g_expr in group_node.expressions:
                if isinstance(g_expr, exp.Literal) and g_expr.is_int:
                    pos = int(g_expr.this) - 1
                    if 0 <= pos < len(tree.expressions):
                        group_by.append(tree.expressions[pos].alias_or_name)
                elif isinstance(g_expr, exp.Column):
                    group_by.append(g_expr.name)
                else:
                    group_by.append(g_expr.sql(dialect="duckdb"))

    can_drill, fallback_reason = _check_ast_drilldown_eligibility(tree)
    if not guard.allowed:
        can_drill = False
        fallback_reason = guard.error or "安全守卫未通过。"

    return {
        "guardrail_passed": guard.allowed,
        "tables": tables,
        "filters": filters,
        "aggregations": aggs,
        "group_by": group_by,
        "limit": guard.limit_applied,
        "can_ast_drilldown": can_drill,
        "fallback_reason": fallback_reason,
    }


def get_legal_drilldown_dimensions(
    sql: str,
    metrics: list[dict[str, Any]],
    *,
    config: WarehouseConfig | None = None,
) -> list[dict[str, str]]:
    """Return legal drill-down dimensions for the base table(s) referenced by SQL."""
    summary = extract_sql_trust_summary(sql, config=config)
    tables_lower = {t.lower() for t in summary["tables"]}
    tables_bare = {t.split(".")[-1].lower() for t in summary["tables"]}
    existing_groups = {g.lower() for g in summary["group_by"]}

    dims: list[dict[str, str]] = []
    seen: set[str] = set()

    for m in metrics:
        base_tbl = str(m.get("base_table") or "").lower()
        base_bare = base_tbl.split(".")[-1] if base_tbl else ""
        if not base_tbl:
            continue
        if base_tbl not in tables_lower and base_bare not in tables_bare:
            continue

        for raw_dim in m.get("drill_down_dimensions") or []:
            dim = str(raw_dim).strip()
            if not dim or not _VALID_IDENT_RE.match(dim):
                continue
            dim_low = dim.lower()
            if dim_low in seen or dim_low in existing_groups:
                continue
            seen.add(dim_low)
            dims.append(
                {
                    "column": dim,
                    "label": get_dimension_label(dim),
                }
            )

    return dims


def _is_aggregate_projection(expr: exp.Expression) -> bool:
    return any(isinstance(node, exp.AggFunc) for node in expr.walk())


def rewrite_sql_for_drilldown(
    sql: str,
    dimension: str,
    config: WarehouseConfig | None = None,
    *,
    limit: int = 20,
    allowed_dimensions: set[str] | None = None,
) -> dict[str, Any]:
    """Deterministically rewrite a SELECT query AST to slice by `dimension` with zero LLM calls."""
    dim = dimension.strip()
    if not dim or not _VALID_IDENT_RE.match(dim):
        return {
            "status": "error",
            "error": f"非法下钻维度列名：{dimension!r}",
        }

    if allowed_dimensions is not None and dim not in allowed_dimensions:
        return {
            "status": "error",
            "error": f"维度 '{dim}' 不在当前指标合法可下钻维度白名单中。",
        }

    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError as exc:
        return {
            "status": "fallback_to_llm",
            "reason": f"SQL 解析失败，已回退大模型：{exc}",
        }

    can_drill, fallback_reason = _check_ast_drilldown_eligibility(tree)
    if not can_drill:
        return {
            "status": "fallback_to_llm",
            "reason": fallback_reason or "查询结构复杂，已回退大模型处理。",
        }

    assert isinstance(tree, exp.Select)
    # Work on a cloned AST so original is untouched
    cloned = tree.copy()
    assert isinstance(cloned, exp.Select)

    # Identify table alias (if FROM has an alias) to qualify the dimension cleanly when joins exist
    from_clause = cloned.args.get("from_")
    has_joins = bool(cloned.args.get("joins"))
    table_qualifier: str | None = None
    if has_joins and from_clause is not None and isinstance(from_clause.this, exp.Table):
        table_qualifier = from_clause.this.alias or from_clause.this.name

    dim_col = exp.column(dim, table=table_qualifier) if table_qualifier else exp.column(dim)

    # Separate existing projections into non-agg (existing dimensions) and aggregate expressions
    existing_non_aggs: list[exp.Expression] = []
    existing_aggs: list[exp.Expression] = []
    dim_already_projected = False

    for proj in list(cloned.expressions):
        if _is_aggregate_projection(proj):
            existing_aggs.append(proj)
        else:
            if proj.alias_or_name.lower() == dim.lower():
                dim_already_projected = True
            existing_non_aggs.append(proj)

    # Build new SELECT projection list: put the newly requested drill-down dimension first,
    # keep up to 1 existing dimension if different (avoid overly wide multi-key tables), plus all aggregates.
    new_projections: list[exp.Expression] = []
    if not dim_already_projected:
        new_projections.append(dim_col.copy())

    for non_agg in existing_non_aggs:
        # Avoid carrying over time grain if slicing purely by a categorical dimension unless already projected
        if non_agg.alias_or_name.lower() == dim.lower():
            new_projections.append(non_agg)
        elif len(new_projections) < 2:
            new_projections.append(non_agg)

    new_projections.extend(existing_aggs)
    cloned.set("expressions", new_projections)

    # Rebuild GROUP BY over all non-aggregate projections (positional 1..k for clean DuckDB compatibility)
    non_agg_count = len(new_projections) - len(existing_aggs)
    group_exprs = [exp.Literal.number(i) for i in range(1, non_agg_count + 1)]
    cloned.set("group", exp.Group(expressions=group_exprs))

    # Order by the first aggregate column descending so Top slices surface immediately
    first_agg_pos = non_agg_count + 1
    cloned.set(
        "order",
        exp.Order(
            expressions=[
                exp.Ordered(this=exp.Literal.number(first_agg_pos), desc=True, nulls_first=False)
            ]
        ),
    )

    # Set bounded limit for clean drill-down chart readability
    cloned.set("limit", exp.Limit(expression=exp.Literal.number(max(1, min(limit, 500)))))

    candidate_sql = cloned.sql(dialect="duckdb")
    guard = validate_and_rewrite_sql(candidate_sql, config=config, max_limit=max(1, min(limit, 500)))
    if not guard.allowed or not guard.rewritten_sql:
        return {
            "status": "fallback_to_llm",
            "reason": guard.error or "改写后的 SQL 未通过安全守卫，已回退大模型处理。",
        }

    return {
        "status": "ok",
        "dimension": dim,
        "dimension_label": get_dimension_label(dim),
        "rewritten_sql": guard.rewritten_sql,
        "trust_summary": extract_sql_trust_summary(guard.rewritten_sql, config=config),
    }
