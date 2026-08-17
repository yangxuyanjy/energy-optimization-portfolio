#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
4_balance_engine.py  (v2 — 基于指标层月量的煤气-电力平衡校核引擎)
================================================================
新定位：
  - 只读取 monthly_quantities_{month}.csv 中的 monthly_quantity
  - 按 balance_role（source / demand / sink / external）归集
  - 不做指标相关计算（指标已由 baseline_service + quantity_engine 完成）
  - 输出 balance_result_{month}.json 供 plan_optimizer 使用

用法：
    python energy_system/services/4_balance_engine.py --month 2026-07

输出：
    data/demo/balance_result_{month}.json
"""

import argparse
import io
import json
import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# ══════════════════════════════════════════════════════════════════
# 路径配置
# ══════════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(BASE_DIR, "data", "demo")

QUANTITY_PATH     = os.path.join(DEMO_DIR, "output/monthly_quantities_{month}.csv")
EQUIPMENT_PATH    = os.path.join(DEMO_DIR, "equipment_boundaries.csv")
PRICE_PATH        = os.path.join(DEMO_DIR, "price_contracts.csv")
RULE_PKG_TEMPLATE = os.path.join(DEMO_DIR, "output", "rule_package_{month}.json")
OUTPUT_TEMPLATE   = os.path.join(DEMO_DIR, "output/balance_result_{month}.json")

# ══════════════════════════════════════════════════════════════════
# 物理常数（保持不变）
# ══════════════════════════════════════════════════════════════════
BFG_CALORIFIC   = 2880.0     # kJ/m³
COG_CALORIFIC   = 16321.0    # kJ/m³
LDG_CALORIFIC   = 6700.0     # kJ/m³
POWER_EFF_65MW  = 0.318
POWER_EFF_80MW  = 0.318
KJ_PER_KWH      = 3600.0

BFG_TO_KWH = BFG_CALORIFIC * POWER_EFF_65MW / KJ_PER_KWH   # ≈ 0.2544
COG_TO_KWH = COG_CALORIFIC * POWER_EFF_65MW / KJ_PER_KWH   # ≈ 1.4420
LDG_TO_KWH = LDG_CALORIFIC * POWER_EFF_65MW / KJ_PER_KWH   # ≈ 0.5918

LNG_YIELD_PER_M3_COG = 0.00021    # t LNG / m³ COG

DAYS_PER_MONTH = {1:31, 2:28, 3:31, 4:30, 5:31, 6:30,
                  7:31, 8:31, 9:30, 10:31, 11:30, 12:31}


# ══════════════════════════════════════════════════════════════════
# 工具函数
# ══════════════════════════════════════════════════════════════════
def _s(v, ndigits=4):
    """安全数值：NaN/Inf/None → None，否则保留 ndigits 位小数。"""
    if v is None:
        return None
    try:
        fv = float(v)
        if math.isnan(fv) or math.isinf(fv):
            return None
        return round(fv, ndigits)
    except (ValueError, TypeError):
        return None


def _s2(v):
    """安全数值：保留 2 位小数（用于展示用途）。"""
    return _s(v, 2)


def _to_float(val, default=0.0):
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _extract_monthly_amount(row: pd.Series, default=None):
    """
    从一行记录中提取“月量”数值。
    兼容 monthly_quantities / historical-like / fixed reference / manual adjustment 几种格式。
    """
    for col in (
        "monthly_quantity", "monthly_value", "actual_quantity", "planned_quantity",
        "value", "amount"
    ):
        v = row.get(col)
        if v not in (None, "", np.nan):
            try:
                fv = float(v)
                if not math.isnan(fv):
                    return fv
            except (ValueError, TypeError):
                pass
    return default


def _lookup_quantity(df: pd.DataFrame, item_id: str, default=0.0) -> float:
    """
    在 quantities DataFrame 中按 item_id 查找 monthly_quantity。
    回退顺序: monthly_quantity → monthly_value → actual_quantity → planned_quantity → value → amount
    """
    rows = df[df["item_id"] == item_id]
    if rows.empty:
        return default
    return _extract_monthly_amount(rows.iloc[0], default=default)


def _sum_rows_by_item_ids(df: pd.DataFrame, month_str: str, item_ids: List[str]) -> Tuple[float, Dict[str, float]]:
    """按 item_id 汇总某月记录，返回总量与分项明细。"""
    if df is None or df.empty:
        return 0.0, {}
    subset = df[df.get("month", "") == month_str] if "month" in df.columns else df
    detail: Dict[str, float] = {}
    for _, row in subset.iterrows():
        iid = str(row.get("item_id", "") or "")
        if iid not in item_ids:
            continue
        val = _extract_monthly_amount(row, default=None)
        if val is None:
            continue
        detail[iid] = detail.get(iid, 0.0) + val
    return sum(detail.values()), detail


def _sum_manual_adjustment(df: pd.DataFrame, month_str: str, media: str) -> Tuple[float, Dict[str, float]]:
    """汇总某月某介质的人工平衡补差。"""
    if df is None or df.empty:
        return 0.0, {}
    subset = df
    if "month" in subset.columns:
        subset = subset[subset["month"] == month_str]
    if "media" in subset.columns:
        subset = subset[subset["media"] == media]
    detail: Dict[str, float] = {}
    for _, row in subset.iterrows():
        iid = str(row.get("item_id", "") or "")
        val = _extract_monthly_amount(row, default=None)
        if not iid or val is None:
            continue
        detail[iid] = detail.get(iid, 0.0) + val
    return sum(detail.values()), detail


def _gather_by_role(
    df: pd.DataFrame,
    media: str,
    roles: List[str],
) -> Dict[str, float]:
    """
    按 media + balance_role 汇总。
    返回: { item_id: monthly_quantity } 的字典。
    """
    subset = df[
        (df["media"] == media) &
        (df["balance_role"].isin(roles))
    ]
    result = {}
    for _, row in subset.iterrows():
        iid = str(row.get("item_id", "") or "")
        if not iid:
            continue
        mq = _extract_monthly_amount(row, default=None)
        if mq is not None:
            result[iid] = mq
    return result


def _build_media_network(
    monthly_quantities: pd.DataFrame,
    manual_adjustments: pd.DataFrame,
    fixed_generation_reference: pd.DataFrame,
    month_str: str,
    steam_historical: Optional[pd.DataFrame] = None,
    thermal_historical: Optional[pd.DataFrame] = None,
) -> dict:
    """
    构建首版通用介质网络骨架。
    当前仍以 BFG/COG/LDG/电力 为核心，但输出结构升级为 media_nodes / flow_edges / conversion_summary / balance_gaps。
    """
    media_nodes: Dict[str, dict] = {}
    flow_edges: List[dict] = []
    balance_gaps: Dict[str, dict] = {}

    for media in ("BFG", "COG", "LDG"):
        sources = _gather_by_role(monthly_quantities, media, ["source"])
        demands = _gather_by_role(monthly_quantities, media, ["demand"])
        sinks = _gather_by_role(monthly_quantities, media, ["sink"])
        storage = _gather_by_role(monthly_quantities, media, ["storage"])
        external = _gather_by_role(monthly_quantities, media, ["external"])
        adjustment_total, adjustment_detail = _sum_manual_adjustment(manual_adjustments, month_str, media)

        source_total = sum(sources.values())
        demand_total = sum(demands.values())
        sink_total = sum(sinks.values())
        storage_total = sum(storage.values())
        external_total = sum(external.values())
        residual_before_adjustment = source_total - demand_total - sink_total - storage_total - external_total
        residual_after_adjustment = residual_before_adjustment - adjustment_total

        media_nodes[media] = {
            "node_id": media,
            "media": media,
            "unit": "m3/月",
            "source_total": _s(source_total),
            "demand_total": _s(demand_total),
            "sink_total": _s(sink_total),
            "storage_total": _s(storage_total),
            "external_total": _s(external_total),
            "adjustment_total": _s(adjustment_total),
            "residual_before_adjustment": _s(residual_before_adjustment),
            "residual_after_adjustment": _s(residual_after_adjustment),
        }
        balance_gaps[media] = {
            "residual_before_adjustment": _s(residual_before_adjustment),
            "residual_after_adjustment": _s(residual_after_adjustment),
            "adjustment_total": _s(adjustment_total),
            "unit": "m3/月",
        }

        for iid, val in sorted(sources.items()):
            flow_edges.append({"media": media, "edge_type": "source", "item_id": iid, "quantity": _s2(val), "unit": "m3/月"})
        for iid, val in sorted(demands.items()):
            flow_edges.append({"media": media, "edge_type": "demand", "item_id": iid, "quantity": _s2(val), "unit": "m3/月"})
        for iid, val in sorted(sinks.items()):
            flow_edges.append({"media": media, "edge_type": "sink", "item_id": iid, "quantity": _s2(val), "unit": "m3/月"})
        for iid, val in sorted(storage.items()):
            flow_edges.append({"media": media, "edge_type": "storage", "item_id": iid, "quantity": _s2(val), "unit": "m3/月"})
        for iid, val in sorted(external.items()):
            flow_edges.append({"media": media, "edge_type": "external", "item_id": iid, "quantity": _s2(val), "unit": "m3/月"})
        for iid, val in sorted(adjustment_detail.items()):
            flow_edges.append({"media": media, "edge_type": "adjustment", "item_id": iid, "quantity": _s2(val), "unit": "m3/月"})

    power_demands = {
        iid: _lookup_quantity(monthly_quantities, iid, 0.0)
        for iid in ("elec_sinter", "elec_bf", "elec_bof", "elec_rolling", "elec_coking", "elec_aux")
    }
    power_demands = {k: v for k, v in power_demands.items() if v and v > 0}
    demand_total_kwh = sum(power_demands.values())

    fixed_total_kwh, fixed_detail = _sum_rows_by_item_ids(
        fixed_generation_reference,
        month_str,
        ["elec_gen_trt", "elec_gen_cdq"],
    )
    adjustment_total_kwh, adjustment_detail = _sum_manual_adjustment(manual_adjustments, month_str, "电力")
    external_known_kwh = _lookup_quantity(monthly_quantities, "elec_purchase", 0.0) - _lookup_quantity(monthly_quantities, "elec_sell", 0.0)

    residual_before_adjustment_kwh = fixed_total_kwh + external_known_kwh - demand_total_kwh
    residual_after_adjustment_kwh = residual_before_adjustment_kwh + adjustment_total_kwh

    media_nodes["电力"] = {
        "node_id": "电力",
        "media": "电力",
        "unit": "kWh/月",
        "source_total": _s(fixed_total_kwh + max(external_known_kwh, 0.0)),
        "demand_total": _s(demand_total_kwh),
        "sink_total": _s(max(-external_known_kwh, 0.0)),
        "storage_total": _s(0),
        "external_total": _s(external_known_kwh),
        "adjustment_total": _s(adjustment_total_kwh),
        "residual_before_adjustment": _s(residual_before_adjustment_kwh),
        "residual_after_adjustment": _s(residual_after_adjustment_kwh),
    }
    balance_gaps["电力"] = {
        "residual_before_adjustment": _s(residual_before_adjustment_kwh),
        "residual_after_adjustment": _s(residual_after_adjustment_kwh),
        "adjustment_total": _s(adjustment_total_kwh),
        "unit": "kWh/月",
    }

    for iid, val in sorted(power_demands.items()):
        flow_edges.append({"media": "电力", "edge_type": "demand", "item_id": iid, "quantity": _s2(val), "unit": "kWh/月"})
    for iid, val in sorted(fixed_detail.items()):
        flow_edges.append({"media": "电力", "edge_type": "source", "item_id": iid, "quantity": _s2(val), "unit": "kWh/月"})
    for iid, val in sorted(adjustment_detail.items()):
        flow_edges.append({"media": "电力", "edge_type": "adjustment", "item_id": iid, "quantity": _s2(val), "unit": "kWh/月"})
    for iid in ("elec_purchase", "elec_sell"):
        val = _lookup_quantity(monthly_quantities, iid, 0.0)
        if val and val > 0:
            edge_type = "external_in" if iid == "elec_purchase" else "external_out"
            flow_edges.append({"media": "电力", "edge_type": edge_type, "item_id": iid, "quantity": _s2(val), "unit": "kWh/月"})

    if steam_historical is not None and not steam_historical.empty:
        steam_bal = _compute_steam_balance(steam_historical, [], month_str)
        media_nodes["蒸汽"] = {
            "node_id": "蒸汽",
            "media": "蒸汽",
            "unit": "t/月",
            "source_total": steam_bal.get("source_total"),
            "source_capacity_reference_total": steam_bal.get("source_capacity_reference_total"),
            "demand_total": steam_bal.get("process_demand_total"),
            "sink_total": steam_bal.get("sink_total"),
            "storage_total": steam_bal.get("storage_total"),
            "external_total": steam_bal.get("external_total"),
            "adjustment_total": steam_bal.get("adjustment_total"),
            "residual_before_adjustment": steam_bal.get("residual_before_adjustment"),
            "residual_after_adjustment": steam_bal.get("residual_after_adjustment"),
        }
        balance_gaps["蒸汽"] = {
            "residual_before_adjustment": steam_bal.get("residual_before_adjustment"),
            "residual_after_adjustment": steam_bal.get("residual_after_adjustment"),
            "adjustment_total": steam_bal.get("adjustment_total"),
            "unit": "t/月",
        }
        for row in steam_bal.get("breakdown", []):
            flow_edges.append({
                "media": "蒸汽",
                "edge_type": row.get("role"),
                "item_id": row.get("item_id"),
                "quantity": row.get("quantity"),
                "unit": "t/月",
            })

    if thermal_historical is not None and not thermal_historical.empty:
        thermal_bal = _compute_thermal_balance(thermal_historical, [], month_str)
        hotwater_bal = thermal_bal.get("hotwater_balance")
        heat_bal = thermal_bal.get("heat_balance")
        if hotwater_bal:
            media_nodes["热水"] = {
                "node_id": "热水",
                "media": "热水",
                "unit": hotwater_bal.get("unit"),
                "source_total": hotwater_bal.get("source_total"),
                "demand_total": hotwater_bal.get("process_demand_total"),
                "sink_total": hotwater_bal.get("sink_total"),
                "storage_total": hotwater_bal.get("storage_total"),
                "external_total": hotwater_bal.get("external_total"),
                "adjustment_total": hotwater_bal.get("adjustment_total"),
                "residual_before_adjustment": hotwater_bal.get("residual_before_adjustment"),
                "residual_after_adjustment": hotwater_bal.get("residual_after_adjustment"),
            }
            balance_gaps["热水"] = {
                "residual_before_adjustment": hotwater_bal.get("residual_before_adjustment"),
                "residual_after_adjustment": hotwater_bal.get("residual_after_adjustment"),
                "adjustment_total": hotwater_bal.get("adjustment_total"),
                "unit": hotwater_bal.get("unit"),
            }
            for row in hotwater_bal.get("breakdown", []):
                flow_edges.append({
                    "media": "热水",
                    "edge_type": row.get("role"),
                    "item_id": row.get("item_id"),
                    "quantity": row.get("quantity"),
                    "unit": hotwater_bal.get("unit"),
                })
        if heat_bal:
            media_nodes["热量"] = {
                "node_id": "热量",
                "media": "热量",
                "unit": heat_bal.get("unit"),
                "source_total": heat_bal.get("source_capacity_reference_total"),
                "source_capacity_reference_total": heat_bal.get("source_capacity_reference_total"),
                "demand_total": heat_bal.get("demand_reference_total"),
                "sink_total": _s(0),
                "storage_total": _s(0),
                "external_total": heat_bal.get("external_reference_total"),
                "adjustment_total": _s(0),
                "residual_before_adjustment": heat_bal.get("residual_reference_total"),
                "residual_after_adjustment": heat_bal.get("residual_reference_total"),
            }
            balance_gaps["热量"] = {
                "residual_before_adjustment": heat_bal.get("residual_reference_total"),
                "residual_after_adjustment": heat_bal.get("residual_reference_total"),
                "adjustment_total": _s(0),
                "unit": heat_bal.get("unit"),
            }

    return {
        "media_nodes": media_nodes,
        "flow_edges": flow_edges,
        "balance_gaps": balance_gaps,
    }


def _load_csv(path: str) -> pd.DataFrame:
    if not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, encoding="utf-8-sig", dtype=str)


# ══════════════════════════════════════════════════════════════════
# 煤气平衡计算
# ══════════════════════════════════════════════════════════════════
def _compute_gas_balance(
    q: pd.DataFrame,
    rule_pkg: dict,
    days: int,
    warnings: List[str],
    data_quality: dict,
    manual_adjustments: Optional[pd.DataFrame] = None,
    month_str: str = "2026-07",
) -> dict:
    """
    按 balance_role 归集煤气的 source / demand / sink。

    balance_role 定义：
      source   → 能源来源（如 gas_gen_bfg, gas_gen_cog, gas_gen_ldg）
      demand   → 工序消耗
      sink     → 去向消纳（发电、LNG、放散）
      storage  → 储存
      external → 外购/外售
      none     → 不参与平衡
    """
    def _sum_dict(d: Dict[str, float]) -> float:
        return sum(v for v in d.values())

    # ── 归集 ──────────────────────────────────────────────
    gas_media = ("BFG", "COG", "LDG")

    result = {}
    for media in gas_media:
        sources  = _gather_by_role(q, media, ["source"])
        demands  = _gather_by_role(q, media, ["demand"])
        sinks    = _gather_by_role(q, media, ["sink"])
        storage  = _gather_by_role(q, media, ["storage"])
        external = _gather_by_role(q, media, ["external"])

        source_total   = _sum_dict(sources)
        demand_total   = _sum_dict(demands)
        sink_total     = _sum_dict(sinks)
        storage_total  = _sum_dict(storage)
        external_total = _sum_dict(external)

        adjustment_total, adjustment_detail = _sum_manual_adjustment(manual_adjustments, month_str, media)
        residual_before_adjustment = source_total - demand_total - sink_total - storage_total - external_total
        residual_after_adjustment = residual_before_adjustment - adjustment_total

        # available_for_dispatch = source - demand
        available = source_total - demand_total

        # ── 构建 breakdown ─────────────────────────────────
        breakdown = []
        for iid, val in sorted(sources.items()):
            breakdown.append({"item_id": iid, "role": "source", "quantity": _s2(val)})
        for iid, val in sorted(demands.items()):
            breakdown.append({"item_id": iid, "role": "demand", "quantity": _s2(val)})
        for iid, val in sorted(sinks.items()):
            breakdown.append({"item_id": iid, "role": "sink", "quantity": _s2(val)})
        for iid, val in sorted(storage.items()):
            breakdown.append({"item_id": iid, "role": "storage", "quantity": _s2(val)})
        for iid, val in sorted(external.items()):
            breakdown.append({"item_id": iid, "role": "external", "quantity": _s2(val)})
        for iid, val in sorted(adjustment_detail.items()):
            breakdown.append({"item_id": iid, "role": "adjustment", "quantity": _s2(val)})

        # ── 警告 ───────────────────────────────────────────
        if source_total <= 0 and media == "BFG":
            warnings.append(
                f"{media}发生量为零，请检查 quantity_engine 是否正确生成了 gas_gen_{media.lower()}"
            )
        elif residual_before_adjustment < 0:
            deficit = abs(residual_before_adjustment)
            warnings.append(
                f"{media}平衡前缺口 {deficit:,.0f} m³/月，"
                f"发生={source_total:,.0f}，需求={demand_total:,.0f}，"
                f"sink={sink_total:,.0f}，storage={storage_total:,.0f}，external={external_total:,.0f}"
            )
        elif available < source_total * 0.05:
            warnings.append(
                f"{media}可用余量仅 {available:,.0f} m³/月，"
                f"占发生量 {(available/source_total*100):.1f}%，请关注放散或发电安排"
            )

        if adjustment_total > 0:
            warnings.append(
                f"{media}存在人工平衡补差 {adjustment_total:,.0f} m³/月，建议后续用规则/转化约束逐步替代"
            )

        # ── 检查缺失条目 ───────────────────────────────────
        if not sources:
            missing = [iid for iid in (
                f"gas_gen_{media.lower()}",
            ) if _lookup_quantity(q, iid, None) == 0.0 or _lookup_quantity(q, iid, None) is None]
            # 更准确的缺失检测
            pass

        result[media] = {
            "source_total":           _s(source_total),
            "process_demand_total":   _s(demand_total),
            "fixed_user_total":       _s(0),  # 当前 demo 无独立 fixed_user 角色
            "sink_total":             _s(sink_total),
            "storage_total":          _s(storage_total),
            "external_total":         _s(external_total),
            "adjustment_total":       _s(adjustment_total),
            "residual_before_adjustment": _s(residual_before_adjustment),
            "residual_after_adjustment":  _s(residual_after_adjustment),
            "available_for_dispatch": _s(available),
            "unit":                   "m3/月",
            "breakdown":              breakdown,
        }

    # ── 放散上限（硬约束）────────────────────────────────
    flare_max = {"BFG": 0.02, "COG": 0.005, "LDG": 0.03}
    for hc in rule_pkg.get("hard_constraints", []):
        vname = hc.get("variable", "")
        if vname == "flare_bfg_rate":
            flare_max["BFG"] = float(hc.get("value", 0.02))
        elif vname == "flare_cog_rate":
            flare_max["COG"] = float(hc.get("value", 0.005))
        elif vname == "flare_ldg_rate":
            flare_max["LDG"] = float(hc.get("value", 0.03))

    for media in gas_media:
        st = result[media]["source_total"] or 0
        result[media]["flare_limit"] = _s(st * flare_max[media])

        # 检修因子调整
        for hc in rule_pkg.get("hard_constraints", []):
            vname = hc.get("variable", "")
            if vname == f"{media}_gen_available_ratio":
                factor = float(hc.get("value", 1.0))
                av = result[media]["available_for_dispatch"] or 0
                result[media]["available_for_dispatch"] = _s(av * factor)
                if factor < 1.0:
                    warnings.append(f"{media}可用量受检修影响，乘以因子 {factor}")

    return result


def _extract_steam_source_capacity_reference(
    equipment_boundaries: Optional[pd.DataFrame],
    days: int,
) -> Tuple[float, Dict[str, float]]:
    """
    从企业边界表提取蒸汽来源能力参考（t/月）。
    这些是能力上限参考，不是实际月发生量。
    """
    if equipment_boundaries is None or equipment_boundaries.empty:
        return 0.0, {}

    mapping = {
        "boiler_80mw_steam_max": "boiler_80mw_steam",
        "boiler_65mw_steam_max": "boiler_65mw_steam",
        "boiler_cdq_steam_max": "boiler_cdq_steam",
        "sinter_180_wh_steam": "sinter_180_wh_steam",
        "sinter_240_wh_steam": "sinter_240_wh_steam",
        "sinter_320_wh_steam": "sinter_320_wh_steam",
    }
    detail: Dict[str, float] = {}
    for _, row in equipment_boundaries.iterrows():
        vname = str(row.get("variable_name", "") or "")
        key = mapping.get(vname)
        if not key:
            continue
        ub = _to_float(row.get("upper_bound", 0), 0)
        if ub <= 0:
            continue
        detail[key] = ub * 24 * days
    return sum(detail.values()), detail


def _compute_steam_balance(
    steam_historical: pd.DataFrame,
    warnings: List[str],
    month_str: str,
    equipment_boundaries: Optional[pd.DataFrame] = None,
    days: int = 30,
) -> dict:
    """
    首轮蒸汽平衡：
    - 使用从 raw_energy_facts 聚合出来的 fixed_quantity 类历史月量
    - 先显式区分：工序外送、锅炉余热外送、工序蒸汽消耗、人工补差
    - 暂不做蒸汽->电力/热水细分优化，只先把蒸汽纳入统一平衡视图
    """
    if steam_historical is None or steam_historical.empty:
        return {
            "source_total": _s(0),
            "process_demand_total": _s(0),
            "fixed_user_total": _s(0),
            "sink_total": _s(0),
            "storage_total": _s(0),
            "external_total": _s(0),
            "adjustment_total": _s(0),
            "residual_before_adjustment": _s(0),
            "residual_after_adjustment": _s(0),
            "available_for_dispatch": _s(0),
            "unit": "t/月",
            "breakdown": [],
        }

    subset = steam_historical
    if "month" in subset.columns:
        subset = subset[subset["month"] == month_str]

    source_capacity_total, source_capacity_detail = _extract_steam_source_capacity_reference(
        equipment_boundaries,
        days,
    )

    sources: Dict[str, float] = {}
    demands: Dict[str, float] = {}
    externals: Dict[str, float] = {}
    adjustments: Dict[str, float] = {}

    for _, row in subset.iterrows():
        iid = str(row.get("item_id", "") or "")
        val = _extract_monthly_amount(row, default=None)
        if not iid or val is None:
            continue
        if iid == "steam_demand_process":
            demands[iid] = val
        elif iid == "manual_balance_adjustment_蒸汽":
            adjustments[iid] = val
        elif iid in ("steam_export_process", "steam_export_boiler_wh"):
            externals[iid] = val
        elif iid == "steam_source_wh_recovery":
            sources[iid] = val
        else:
            sources[iid] = val

    source_total = sum(sources.values())
    demand_total = sum(demands.values())
    external_total = sum(externals.values())
    adjustment_total = sum(adjustments.values())
    residual_before_adjustment = source_total - demand_total - external_total
    residual_after_adjustment = residual_before_adjustment - adjustment_total

    breakdown = []
    for iid, val in sorted(sources.items()):
        breakdown.append({"item_id": iid, "role": "source", "quantity": _s2(val)})
    for iid, val in sorted(demands.items()):
        breakdown.append({"item_id": iid, "role": "demand", "quantity": _s2(val)})
    for iid, val in sorted(externals.items()):
        breakdown.append({"item_id": iid, "role": "external", "quantity": _s2(val)})
    for iid, val in sorted(adjustments.items()):
        breakdown.append({"item_id": iid, "role": "adjustment", "quantity": _s2(val)})

    if adjustment_total > 0:
        warnings.append(
            f"蒸汽存在人工平衡补差 {adjustment_total:,.0f} t/月，后续需用锅炉/余热/汽机耦合规则逐步替代"
        )

    if source_capacity_total > 0:
        warnings.append(
            f"蒸汽来源能力参考约 {source_capacity_total:,.0f} t/月；当前实际统计来源 {source_total:,.0f} t/月，可用于后续来源完整性校核"
        )

    return {
        "source_total": _s(source_total),
        "source_capacity_reference_total": _s(source_capacity_total),
        "source_capacity_reference_detail": {k: _s(v) for k, v in source_capacity_detail.items()},
        "process_demand_total": _s(demand_total),
        "fixed_user_total": _s(0),
        "sink_total": _s(0),
        "storage_total": _s(0),
        "external_total": _s(external_total),
        "adjustment_total": _s(adjustment_total),
        "residual_before_adjustment": _s(residual_before_adjustment),
        "residual_after_adjustment": _s(residual_after_adjustment),
        "available_for_dispatch": _s(max(residual_after_adjustment, 0)),
        "unit": "t/月",
        "breakdown": breakdown,
    }

# ══════════════════════════════════════════════════════════════════
# 电力平衡计算
# ══════════════════════════════════════════════════════════════════
def _compute_power_balance(
    q: pd.DataFrame,
    gas_bal: dict,
    rule_pkg: dict,
    days: int,
    warnings: List[str],
    fixed_generation_reference: Optional[pd.DataFrame] = None,
    manual_adjustments: Optional[pd.DataFrame] = None,
    month_str: str = "2026-07",
    equipment_boundaries: Optional[pd.DataFrame] = None,
    steam_balance: Optional[dict] = None,
) -> dict:
    """
    电力平衡：需求汇总 + 已知发电 + 煤气发电潜力 + 外购缺口。

    balance_role 含义：
      demand   → 公司/公辅电耗
      source   → 自发电（TRT, CDQ 固定 + 65MW/80MW 可优化）
      external → 外购/上网
    """
    def g(item_id, default=0.0):
        return _lookup_quantity(q, item_id, default=default)

    # ── 电力需求汇总（kWh/月 → MWh/月）──────────────────
    demand_items = {
        "elec_sinter":  g("elec_sinter"),
        "elec_bf":      g("elec_bf"),
        "elec_bof":     g("elec_bof"),
        "elec_rolling": g("elec_rolling"),
        "elec_coking":  g("elec_coking"),
        "elec_aux":     g("elec_aux"),
    }

    # 如果数据全为空，尝试按 balance_role=demand 汇总
    total_demand_kwh = sum(demand_items.values())
    if total_demand_kwh <= 0:
        # fallback：按 media="电力" + balance_role="demand" 汇总
        power_demands = _gather_by_role(q, "电力", ["demand"])
        total_demand_kwh = sum(power_demands.values())

    total_demand_mwh = total_demand_kwh / 1000.0

    detail_demand = {}
    for item_id, kwh in demand_items.items():
        if kwh > 0:
            detail_demand[item_id] = _s(kwh / 1000.0, 2)

    if total_demand_kwh <= 0:
        warnings.append("电力需求汇总为零，请检查 elec_* 条目的 monthly_quantity")

    # ── 已知固定发电（TRT + CDQ，如有）─────────────────
    trt_kwh = g("elec_gen_trt", 0)
    cdq_kwh = g("elec_gen_cdq", 0)
    if fixed_generation_reference is not None and not fixed_generation_reference.empty:
        fixed_total_kwh, fixed_detail = _sum_rows_by_item_ids(
            fixed_generation_reference,
            month_str,
            ["elec_gen_trt", "elec_gen_cdq"],
        )
        trt_kwh = fixed_detail.get("elec_gen_trt", trt_kwh)
        cdq_kwh = fixed_detail.get("elec_gen_cdq", cdq_kwh)
        fixed_gen_mwh = fixed_total_kwh / 1000.0
    else:
        fixed_gen_mwh = (trt_kwh + cdq_kwh) / 1000.0
        fixed_detail = {
            "elec_gen_trt": trt_kwh,
            "elec_gen_cdq": cdq_kwh,
        }

    # ── 人工平衡补差（电力）──────────────────────────────
    adjustment_total_kwh, adjustment_detail = _sum_manual_adjustment(
        manual_adjustments,
        month_str,
        "电力",
    )
    adjustment_mwh = adjustment_total_kwh / 1000.0

    # ── 煤气发电潜力 ─────────────────────────────────────
    bfg_avail = gas_bal.get("BFG", {}).get("available_for_dispatch", 0) or 0
    cog_avail = gas_bal.get("COG", {}).get("available_for_dispatch", 0) or 0
    ldg_avail = gas_bal.get("LDG", {}).get("available_for_dispatch", 0) or 0

    # 可优化机组：65MW + 80MW
    bfg_potential_mwh = bfg_avail * BFG_TO_KWH / 1000.0
    cog_potential_mwh = cog_avail * COG_TO_KWH / 1000.0
    ldg_potential_mwh = ldg_avail * LDG_TO_KWH / 1000.0
    gas_power_potential_mwh = bfg_potential_mwh + cog_potential_mwh + ldg_potential_mwh

    # ── 机组容量约束（先用默认值，再用规则包/设备边界收紧）────────────
    gen_65mw_limit = 65 * 24 * days
    gen_80mw_limit = 80 * 24 * days

    if equipment_boundaries is not None and not equipment_boundaries.empty:
        for _, row in equipment_boundaries.iterrows():
            vname = str(row.get("variable_name", "") or "")
            ub = _to_float(row.get("upper_bound", 0), 0)
            if vname == "gen_65mw_output" and ub > 0:
                gen_65mw_limit = min(gen_65mw_limit, ub * 24 * days)
            elif vname == "gen_80mw_output" and ub > 0:
                gen_80mw_limit = min(gen_80mw_limit, ub * 24 * days)

    for hc in rule_pkg.get("hard_constraints", []):
        vname = hc.get("variable", "")
        cap   = float(hc.get("value", 0))
        if vname == "gen_65mw_output":
            gen_65mw_limit = min(gen_65mw_limit, cap * 24 * days)
        elif vname == "gen_80mw_output":
            gen_80mw_limit = min(gen_80mw_limit, cap * 24 * days)

    total_capacity_mwh = gen_65mw_limit + gen_80mw_limit
    capped_gas_power = min(gas_power_potential_mwh, total_capacity_mwh)

    # ── 外购缺口（优化前）───────────────────────────────
    total_gen_known_mwh = fixed_gen_mwh + capped_gas_power
    purchase_required_mwh = max(total_demand_mwh - total_gen_known_mwh, 0)
    residual_before_adjustment_mwh = total_gen_known_mwh - total_demand_mwh
    residual_after_adjustment_mwh = residual_before_adjustment_mwh + adjustment_mwh

    # 自给率（优化前）
    if total_demand_mwh > 0:
        self_sufficiency = total_gen_known_mwh / total_demand_mwh
    else:
        self_sufficiency = 1.0

    # ── 蒸汽-电力耦合占位能力校核（首轮仅提示，不改变电力主公式）────
    steam_to_power_capacity_tpm = None
    saturated_steam_power_mwh = None
    steam_80 = None
    steam_65 = None
    gen80_mw = None
    gen65_mw = None
    sat_gen = None
    steam_available_t = None
    steam_coupled_power_cap_mwh = None
    steam_power_factor_mwh_per_t = None
    if steam_balance is not None:
        steam_available_t = _to_float(steam_balance.get("available_for_dispatch", 0), 0)

    if equipment_boundaries is not None and not equipment_boundaries.empty:
        eq = equipment_boundaries.copy()
        for _, row in eq.iterrows():
            vname = str(row.get("variable_name", "") or "")
            ub = _to_float(row.get("upper_bound", 0), 0)
            if vname == "steam_80mw_main_flow":
                steam_80 = ub
            elif vname == "steam_65mw_main_flow":
                steam_65 = ub
            elif vname == "gen_80mw_output":
                gen80_mw = ub
            elif vname == "gen_65mw_output":
                gen65_mw = ub
            elif vname == "gen_saturated_steam_output":
                sat_gen = ub
        if steam_80 is not None or steam_65 is not None:
            total_steam_flow = (steam_80 or 0) + (steam_65 or 0)
            steam_to_power_capacity_tpm = total_steam_flow * 24 * days
            total_mw = (gen80_mw or 80.0) + (gen65_mw or 65.0)
            if total_steam_flow > 0:
                steam_power_factor_mwh_per_t = total_mw / total_steam_flow
            if steam_available_t is not None and steam_power_factor_mwh_per_t is not None:
                steam_coupled_power_cap_mwh = min(
                    steam_available_t * steam_power_factor_mwh_per_t,
                    total_mw * 24 * days,
                )
        if sat_gen is not None:
            saturated_steam_power_mwh = sat_gen * 24 * days

    if steam_to_power_capacity_tpm is not None:
        warnings.append(
            f"蒸汽-电力耦合占位能力：65/80MW机组主蒸汽月能力约 {steam_to_power_capacity_tpm:,.1f} t/月，参考换算系数约 {steam_power_factor_mwh_per_t:,.4f} MWh/t"
        )
    if steam_coupled_power_cap_mwh is not None:
        warnings.append(
            f"蒸汽可用于耦合发电的月度上限参考约 {steam_coupled_power_cap_mwh:,.1f} MWh/月（由蒸汽月平衡余量换算）"
        )
    if saturated_steam_power_mwh is not None and saturated_steam_power_mwh > 0:
        warnings.append(
            f"存在饱和蒸汽发电能力上限 {saturated_steam_power_mwh:,.1f} MWh/月，将作为额外固定供给参考"
        )

    steam_generation_reference_mwh = (steam_coupled_power_cap_mwh or 0) + (saturated_steam_power_mwh or 0)
    total_gen_with_steam_ref_mwh = total_gen_known_mwh + steam_generation_reference_mwh
    purchase_required_with_steam_ref_mwh = max(total_demand_mwh - total_gen_with_steam_ref_mwh, 0)

    # ── 正式主公式：把蒸汽耦合参考并入“含蒸汽后的总已知发电”────────
    total_gen_integrated_mwh = total_gen_known_mwh + steam_generation_reference_mwh
    purchase_required_after_steam_coupling_mwh = max(total_demand_mwh - total_gen_integrated_mwh, 0)
    residual_after_steam_coupling_mwh = total_gen_integrated_mwh - total_demand_mwh
    if total_demand_mwh > 0:
        self_sufficiency_after_steam = total_gen_integrated_mwh / total_demand_mwh
    else:
        self_sufficiency_after_steam = 1.0

    return {
        "total_demand_mwh":     _s(total_demand_mwh),
        "fixed_generation_mwh": _s(fixed_gen_mwh),
        "manual_adjustment_mwh": _s(adjustment_mwh),
        "gas_power_potential_mwh": _s(gas_power_potential_mwh),
        "capped_gas_power_mwh":    _s(capped_gas_power),
        "purchase_required_before_optimization_mwh": _s(purchase_required_mwh),
        "purchase_required_after_steam_coupling_mwh": _s(purchase_required_after_steam_coupling_mwh),
        "residual_before_adjustment_mwh": _s(residual_before_adjustment_mwh),
        "residual_after_adjustment_mwh":  _s(residual_after_adjustment_mwh),
        "residual_after_steam_coupling_mwh": _s(residual_after_steam_coupling_mwh),
        "steam_coupled_generation_reference_mwh": _s(steam_generation_reference_mwh),
        "steam_coupling_reference": {
            "steam_main_flow_capacity_tph": _s((steam_80 or 0) + (steam_65 or 0)) if (steam_to_power_capacity_tpm is not None) else None,
            "steam_main_flow_reference_monthly_t": _s(steam_to_power_capacity_tpm),
            "steam_available_for_power_reference_mwh": _s(steam_coupled_power_cap_mwh),
            "steam_power_factor_mwh_per_t": _s(steam_power_factor_mwh_per_t, 6),
            "saturated_steam_power_reference_mwh": _s(saturated_steam_power_mwh),
            "power_purchase_after_steam_reference_mwh": _s(purchase_required_with_steam_ref_mwh),
            "status": "integrated_into_power_balance_reference",
        },
        "self_sufficiency_rate_before_optimization": _s(self_sufficiency, 4),
        "self_sufficiency_rate_after_steam_coupling": _s(self_sufficiency_after_steam, 4),
        "detail": {
            "demand_breakdown_mwh":       detail_demand,
            "fixed_generation_breakdown_mwh": {
                "elec_gen_trt": _s((fixed_detail.get("elec_gen_trt", 0) or 0) / 1000.0),
                "elec_gen_cdq": _s((fixed_detail.get("elec_gen_cdq", 0) or 0) / 1000.0),
            },
            "manual_adjustment_breakdown_mwh": {
                k: _s(v / 1000.0) for k, v in adjustment_detail.items()
            },
            "gas_power_breakdown_mwh": {
                "BFG_potential":  _s(bfg_potential_mwh),
                "COG_potential":  _s(cog_potential_mwh),
                "LDG_potential":  _s(ldg_potential_mwh),
            },
            "capacity_constraints_mwh": {
                "65MW_max": gen_65mw_limit,
                "80MW_max": gen_80mw_limit,
            },
            "conversion_factors": {
                "BFG_kWh_per_m3": _s(BFG_TO_KWH),
                "COG_kWh_per_m3": _s(COG_TO_KWH),
                "LDG_kWh_per_m3": _s(LDG_TO_KWH),
            },
        },
        "unit": "MWh/月",
    }


# ══════════════════════════════════════════════════════════════════
# dispatch_inputs 构建
# ══════════════════════════════════════════════════════════════════
def _build_dispatch_inputs(
    gas_bal: dict,
    power_bal: dict,
) -> dict:
    """汇总供 plan_optimizer 使用的调度输入。"""
    return {
        "bfg_available":    gas_bal.get("BFG", {}).get("available_for_dispatch"),
        "cog_available":    gas_bal.get("COG", {}).get("available_for_dispatch"),
        "ldg_available":    gas_bal.get("LDG", {}).get("available_for_dispatch"),
        "power_demand_mwh": power_bal.get("total_demand_mwh"),
        "gas_power_potential_mwh": power_bal.get("gas_power_potential_mwh"),
        "purchase_required_mwh":   power_bal.get("purchase_required_before_optimization_mwh"),
    }


# ══════════════════════════════════════════════════════════════════
# data_quality 构建
# ══════════════════════════════════════════════════════════════════
def _build_data_quality(q: pd.DataFrame) -> dict:
    """统计缺失和 fallback 条目。"""
    missing_items = []
    fallback_items = []

    for _, row in q.iterrows():
        iid = str(row.get("item_id", "") or "")
        mq  = None
        for col in ("monthly_quantity", "monthly_value", "value", "amount"):
            v = row.get(col)
            if v not in (None, "", np.nan):
                try:
                    fv = float(v)
                    if not math.isnan(fv):
                        mq = fv
                        break
                except (ValueError, TypeError):
                    pass

        cm = str(row.get("calculation_method", "") or "")
        if mq is None or mq == 0:
            if cm != "dispatch_to_optimize":
                missing_items.append(iid)

        if cm == "fallback":
            fallback_items.append(iid)

    return {
        "missing_quantity_items": missing_items,
        "fallback_items": fallback_items,
    }


def _compute_thermal_balance(
    thermal_historical: pd.DataFrame,
    warnings: List[str],
    month_str: str,
) -> dict:
    """
    首轮热水/热量平衡：
    - 热水：按回收来源 / 工序消耗 / 外送 / 人工补差
    - 热量：按供热能力参考展示，不参与净平衡闭合
    """
    if thermal_historical is None or thermal_historical.empty:
        return {
            "hotwater_balance": None,
            "heat_balance": None,
        }

    subset = thermal_historical
    if "month" in subset.columns:
        subset = subset[subset["month"] == month_str]

    hotwater_sources: Dict[str, float] = {}
    hotwater_source_components: Dict[str, float] = {}
    hotwater_demands: Dict[str, float] = {}
    hotwater_adjustments: Dict[str, float] = {}
    hotwater_externals: Dict[str, float] = {}
    hotwater_demand_components: Dict[str, float] = {}
    heat_sources: Dict[str, float] = {}
    heat_demands: Dict[str, float] = {}
    heat_externals: Dict[str, float] = {}

    for _, row in subset.iterrows():
        iid = str(row.get("item_id", "") or "")
        val = _extract_monthly_amount(row, default=None)
        if not iid or val is None:
            continue
        if iid == "hotwater_source_recovery":
            hotwater_sources[iid] = val
        elif iid in ("hotwater_source_coking", "hotwater_source_slag5", "hotwater_source_slag6", "hotwater_source_slag34"):
            hotwater_source_components[iid] = val
        elif iid == "hotwater_demand_process":
            hotwater_demands[iid] = val
        elif iid in (
            "hotwater_demand_bf",
            "hotwater_demand_sinter",
            "hotwater_demand_ball",
            "hotwater_demand_bof",
            "hotwater_demand_rolling",
            "hotwater_demand_living",
            "hotwater_demand_aux",
            "hotwater_demand_o2station",
        ):
            hotwater_demand_components[iid] = val
        elif iid == "hotwater_external_out":
            hotwater_externals[iid] = val
        elif iid == "manual_balance_adjustment_热水":
            hotwater_adjustments[iid] = val
        elif iid == "heat_source_capacity_reference":
            heat_sources[iid] = val
        elif iid == "heat_demand_reference":
            heat_demands[iid] = val
        elif iid == "heat_external_out":
            heat_externals[iid] = val

    hw_source_total = sum(hotwater_sources.values())
    hotwater_source_component_total = sum(hotwater_source_components.values())
    hw_demand_total = sum(hotwater_demands.values())
    hw_external_total = sum(hotwater_externals.values())
    hw_adjustment_total = sum(hotwater_adjustments.values())
    hw_residual_before = hw_source_total - hw_demand_total - hw_external_total
    hw_residual_after = hw_residual_before - hw_adjustment_total

    hotwater_breakdown = []
    for iid, val in sorted(hotwater_sources.items()):
        hotwater_breakdown.append({"item_id": iid, "role": "source", "quantity": _s2(val)})
    for iid, val in sorted(hotwater_source_components.items()):
        hotwater_breakdown.append({"item_id": iid, "role": "source_component", "quantity": _s2(val)})
    for iid, val in sorted(hotwater_demands.items()):
        hotwater_breakdown.append({"item_id": iid, "role": "demand", "quantity": _s2(val)})
    for iid, val in sorted(hotwater_demand_components.items()):
        hotwater_breakdown.append({"item_id": iid, "role": "demand_component", "quantity": _s2(val)})
    for iid, val in sorted(hotwater_externals.items()):
        hotwater_breakdown.append({"item_id": iid, "role": "external", "quantity": _s2(val)})
    for iid, val in sorted(hotwater_adjustments.items()):
        hotwater_breakdown.append({"item_id": iid, "role": "adjustment", "quantity": _s2(val)})

    if hw_adjustment_total > 0:
        warnings.append(
            f"热水存在人工平衡补差 {hw_adjustment_total:,.0f}（当前单位口径未确认），后续需结合热力网络和单位确认继续修正"
        )

    if hotwater_source_components and abs(hotwater_source_component_total - hw_source_total) > 1e-6:
        warnings.append(
            f"热水来源子层合计 {hotwater_source_component_total:,.0f} 与总量 {hw_source_total:,.0f} 不一致，需检查来源拆分口径"
        )

    hotwater_component_sum = sum(hotwater_demand_components.values())
    if hotwater_demand_components and abs(hotwater_component_sum - hw_demand_total) > 1e-6:
        warnings.append(
            f"热水需求子层合计 {hotwater_component_sum:,.0f} 与总量 {hw_demand_total:,.0f} 不一致，需检查拆分口径"
        )

    hotwater_balance = {
        "source_total": _s(hw_source_total),
        "source_component_total": _s(hotwater_source_component_total),
        "source_component_detail": {k: _s(v) for k, v in hotwater_source_components.items()},
        "process_demand_total": _s(hw_demand_total),
        "demand_component_total": _s(hotwater_component_sum),
        "demand_component_detail": {k: _s(v) for k, v in hotwater_demand_components.items()},
        "fixed_user_total": _s(0),
        "sink_total": _s(0),
        "storage_total": _s(0),
        "external_total": _s(hw_external_total),
        "adjustment_total": _s(hw_adjustment_total),
        "residual_before_adjustment": _s(hw_residual_before),
        "residual_after_adjustment": _s(hw_residual_after),
        "available_for_dispatch": _s(max(hw_residual_after, 0)),
        "unit": "GJ_or_m3/月",
        "breakdown": hotwater_breakdown,
    }

    heat_source_total = sum(heat_sources.values())
    heat_demand_total = sum(heat_demands.values())
    heat_external_total = sum(heat_externals.values())
    heat_residual = heat_source_total - heat_demand_total - heat_external_total

    heat_balance = {
        "source_capacity_reference_total": _s(heat_source_total),
        "source_capacity_reference_detail": {k: _s(v) for k, v in heat_sources.items()},
        "demand_reference_total": _s(heat_demand_total),
        "external_reference_total": _s(heat_external_total),
        "residual_reference_total": _s(heat_residual),
        "unit": "GJ/月",
        "status": "reference_only",
    }

    return {
        "hotwater_balance": hotwater_balance,
        "heat_balance": heat_balance,
    }


# ══════════════════════════════════════════════════════════════════
# 主函数
# ══════════════════════════════════════════════════════════════════
def check_gas_power_balance(
    monthly_quantities: pd.DataFrame,
    equipment_boundaries: pd.DataFrame,
    prices: pd.DataFrame,
    rule_package: dict,
    month_str: str = "2026-07",
    manual_adjustments: Optional[pd.DataFrame] = None,
    fixed_generation_reference: Optional[pd.DataFrame] = None,
    steam_historical: Optional[pd.DataFrame] = None,
    thermal_historical: Optional[pd.DataFrame] = None,
) -> dict:
    """
    煤气—电力平衡校核（指标层版 v2）。

    参数
    ----
    monthly_quantities   : monthly_quantities CSV 的 DataFrame
    equipment_boundaries : 设备运行边界
    prices               : 价格合同
    rule_package         : 规则包 dict
    month_str            : 目标月份 "2026-07"

    返回
    ----
    balance_result dict
    """
    mo   = int(month_str.split("-")[1])
    days = DAYS_PER_MONTH.get(mo, 30)

    warnings: List[str] = []
    data_quality = _build_data_quality(monthly_quantities)

    # ── 1. 煤气平衡 ────────────────────────────────────────
    gas_bal = _compute_gas_balance(
        monthly_quantities, rule_package, days, warnings, data_quality,
        manual_adjustments=manual_adjustments, month_str=month_str,
    )

    steam_balance = None
    if steam_historical is not None and not steam_historical.empty:
        steam_balance = _compute_steam_balance(
            steam_historical,
            warnings,
            month_str,
            equipment_boundaries=equipment_boundaries,
            days=days,
        )

    # ── 2. 电力平衡 ────────────────────────────────────────
    power_bal = _compute_power_balance(
        monthly_quantities, gas_bal, rule_package, days, warnings,
        fixed_generation_reference=fixed_generation_reference,
        manual_adjustments=manual_adjustments,
        month_str=month_str,
        equipment_boundaries=equipment_boundaries,
        steam_balance=steam_balance,
    )

    # ── 2.5 通用介质网络骨架 ─────────────────────────────
    media_network = _build_media_network(
        monthly_quantities=monthly_quantities,
        manual_adjustments=manual_adjustments if manual_adjustments is not None else pd.DataFrame(),
        fixed_generation_reference=fixed_generation_reference if fixed_generation_reference is not None else pd.DataFrame(),
        month_str=month_str,
        steam_historical=steam_historical,
        thermal_historical=thermal_historical,
    )

    thermal_balance = None
    if thermal_historical is not None and not thermal_historical.empty:
        thermal_balance = _compute_thermal_balance(thermal_historical, warnings, month_str)

    # ── 3. dispatch_inputs ─────────────────────────────────
    dispatch_inputs = _build_dispatch_inputs(gas_bal, power_bal)

    return {
        "month": month_str,
        "gas_balance": gas_bal,
        "power_balance": power_bal,
        "steam_balance": steam_balance,
        "thermal_balance": thermal_balance,
        "media_network": media_network,
        "dispatch_inputs": dispatch_inputs,
        "warnings": warnings,
        "data_quality": data_quality,
    }


# ══════════════════════════════════════════════════════════════════
# 汇总打印
# ══════════════════════════════════════════════════════════════════
def print_summary(result: dict, out_path: str):
    """控制台友好的结果摘要。"""
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    gb = result["gas_balance"]
    pb = result["power_balance"]
    di = result["dispatch_inputs"]
    dq = result["data_quality"]

    print("=" * 74)
    print(f"  Balance Engine — 煤气电力平衡校核（指标层版 v2）")
    print(f"  目标月份: {result['month']}")
    print("=" * 74)
    print()

    # 煤气平衡
    print("  [煤气平衡]  (m³/月)")
    for gas in ("BFG", "COG", "LDG"):
        d = gb.get(gas, {})
        stt  = (d.get("source_total") or 0)
        pdt  = (d.get("process_demand_total") or 0)
        avl  = (d.get("available_for_dispatch") or 0)
        print(f"    {gas}:  发生={stt:>15,.0f}"
              f"  工序消耗={pdt:>15,.0f}"
              f"  可用余量={avl:>15,.0f}")
        # breakdown detail
        bd = d.get("breakdown", [])
        if bd:
            for b in bd:
                role_tag = {
                    "source": "[SOURCE]",
                    "demand": "[DEMAND]",
                    "sink": "[SINK]",
                    "storage": "[STORAGE]",
                    "external": "[EXTERNAL]",
                }.get(b.get("role", ""), "")
                qty = b.get("quantity") or 0
                print(f"      {b.get('item_id',''):<25} {role_tag:<10} {qty:>12,.0f}")
    print()

    # 电力平衡
    print("  [电力平衡]")
    print(f"    总需求:           {pb.get('total_demand_mwh') or 0:>12,.1f} MWh/月")
    print(f"    固定发电(TRT+CDQ):{pb.get('fixed_generation_mwh') or 0:>12,.1f} MWh/月")
    print(f"    煤气发电潜力:     {pb.get('gas_power_potential_mwh') or 0:>12,.1f} MWh/月")
    print(f"    容量限制后:       {pb.get('capped_gas_power_mwh') or 0:>12,.1f} MWh/月")
    print(f"    优化前外购缺口:   {pb.get('purchase_required_before_optimization_mwh') or 0:>12,.1f} MWh/月")
    print(f"    自给率(优化前):   {pb.get('self_sufficiency_rate_before_optimization') or 0:>12.2%}")

    detail = pb.get("detail", {})
    dd = detail.get("demand_breakdown_mwh", {})
    if dd:
        print("    需求明细:")
        for k, v in sorted(dd.items()):
            print(f"      {k:<25} {v or 0:>10,.1f} MWh")
    print()

    # dispatch_inputs
    print("  [dispatch_inputs → plan_optimizer]")
    for k, v in di.items():
        print(f"    {k:<35} = {v}")
    print()

    # media_network / balance_gaps
    mn = result.get("media_network", {})
    gaps = mn.get("balance_gaps", {}) if isinstance(mn, dict) else {}
    if gaps:
        print("  [balance_gaps]")
        for media, info in gaps.items():
            before = info.get("residual_before_adjustment") or 0
            after = info.get("residual_after_adjustment") or 0
            adj = info.get("adjustment_total") or 0
            unit = info.get("unit", "")
            print(f"    {media:<8} before={before:>12,.2f}  adj={adj:>12,.2f}  after={after:>12,.2f}  {unit}")
        print()

    # data_quality
    print("  [data_quality]")
    missing = dq.get("missing_quantity_items", [])
    fallback = dq.get("fallback_items", [])
    print(f"    missing_quantity_items: {len(missing)} 个  {missing}")
    print(f"    fallback_items:         {len(fallback)} 个  {fallback}")
    print()

    # warnings
    wcount = len(result.get("warnings", []))
    print(f"  [Warnings] ({wcount})")
    for w in result.get("warnings", []):
        print(f"    ! {w}")
    print()

    print(f"  输出: {out_path}")
    print("=" * 74)


# ══════════════════════════════════════════════════════════════════
# CLI 入口
# ══════════════════════════════════════════════════════════════════
def main():
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="煤气—电力平衡校核引擎（指标层版 v2）")
    parser.add_argument("--month", required=True, help="目标月份 (YYYY-MM)")
    parser.add_argument("--quantities", default=None,
                        help="monthly_quantities CSV 路径")
    parser.add_argument("--rule-package", default=None,
                        help="规则包 JSON 路径")
    parser.add_argument("--manual-adjustments", default=None,
                        help="人工平衡补差 CSV 路径（可选）")
    parser.add_argument("--fixed-generation", default=None,
                        help="固定发电参考 CSV 路径（可选）")
    parser.add_argument("--steam-historical", default=None,
                        help="蒸汽月度平衡历史 CSV 路径（可选）")
    parser.add_argument("--output", default=None,
                        help="输出 JSON 路径")
    args = parser.parse_args()

    month_str = args.month

    # 加载数据
    qty_path = args.quantities or QUANTITY_PATH.format(month=month_str)
    rp_path  = args.rule_package or RULE_PKG_TEMPLATE.format(month=month_str)

    print(f"[INFO] 加载: {qty_path}")
    quantities = _load_csv(qty_path)
    if quantities.empty:
        print(f"[ERROR] monthly_quantities 为空: {qty_path}")
        print("  请先运行: python services/quantity_engine.py --month " + month_str)
        sys.exit(1)

    equipment  = _load_csv(EQUIPMENT_PATH)
    prices     = _load_csv(PRICE_PATH)
    manual_adjustments = _load_csv(args.manual_adjustments) if args.manual_adjustments else pd.DataFrame()
    fixed_generation_reference = _load_csv(args.fixed_generation) if args.fixed_generation else pd.DataFrame()
    steam_historical = _load_csv(args.steam_historical) if args.steam_historical else pd.DataFrame()

    if not prices.empty and "month" in prices.columns:
        prices = prices[prices["month"] == month_str]

    # 加载规则包
    rule_pkg = {"scenario_tags": [], "hard_constraints": [],
                 "soft_penalties": [], "explanations": []}
    if os.path.exists(rp_path):
        with open(rp_path, "r", encoding="utf-8") as f:
            rule_pkg = json.load(f)
        print(f"[INFO] 加载规则包: {rp_path}")

    # 运行
    result = check_gas_power_balance(
        monthly_quantities=quantities,
        equipment_boundaries=equipment,
        prices=prices,
        rule_package=rule_pkg,
        month_str=month_str,
        manual_adjustments=manual_adjustments,
        fixed_generation_reference=fixed_generation_reference,
        steam_historical=steam_historical,
    )

    # 输出 JSON
    out_path = args.output or OUTPUT_TEMPLATE.format(month=month_str)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)

    print_summary(result, out_path)


if __name__ == "__main__":
    main()
