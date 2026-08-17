#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
5_plan_optimizer.py  (v1.1 — 指标层适配版)
============================================
能源去向优化引擎。第一版不做指标变量优化，只做能源去向优化 + 优化后指标反算。

决策变量 (14个，与 v1.0 一致):
  BFG:  power / flare / storage
  COG:  LNG / power / flare / storage
  LDG:  power / flare / storage
  电力: p_gen_65 / p_gen_80 / p_purchase / p_sell

新增输出:
  optimized_indicators_{month}.csv  — 优化后指标反算
  recommendations_{month}.csv       — 增强指标列

用法:
    python energy_system/services/5_plan_optimizer.py --month 2026-07
"""

import argparse
import copy
import io
import json
import math
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# ── 尝试导入 scipy ───────────────────────────────────────────
try:
    from scipy.optimize import milp, LinearConstraint, Bounds
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False

# ══════════════════════════════════════════════════════════════════
# 路径配置
# ══════════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(BASE_DIR, "data", "demo")

QUANTITY_PATH          = os.path.join(DEMO_DIR, "output/monthly_quantities_{month}.csv")
BASELINE_INDICATOR_TPL = os.path.join(DEMO_DIR, "output/baseline_indicator_results_{month}.csv")
BASELINE_RESULTS_TPL   = os.path.join(DEMO_DIR, "output/baseline_results_{month}.csv")
BALANCE_PATH           = os.path.join(DEMO_DIR, "output/balance_result_{month}.json")
PRODUCTION_PATH        = os.path.join(DEMO_DIR, "production_plan.csv")
EQUIPMENT_PATH         = os.path.join(DEMO_DIR, "equipment_boundaries.csv")
PRICE_PATH             = os.path.join(DEMO_DIR, "price_contracts.csv")
RULE_PKG_TEMPLATE      = os.path.join(DEMO_DIR, "output", "rule_package_{month}.json")

RESULT_OUTPUT          = os.path.join(DEMO_DIR, "output/optimization_result_{month}.json")
RECOMMEND_OUTPUT       = os.path.join(DEMO_DIR, "output/recommendations_{month}.csv")
INDICATOR_OUTPUT_TPL   = os.path.join(DEMO_DIR, "output/optimized_indicators_{month}.csv")

# ══════════════════════════════════════════════════════════════════
# 物理常数
# ══════════════════════════════════════════════════════════════════
BFG_KWH  = 0.2544
COG_KWH  = 1.4417
LDG_KWH  = 0.5918
LNG_YIELD_COG = 0.00021

CO2_PER_KWH_PURCHASE = 0.80
CO2_PER_M3_BFG_FLARE = 0.0012
CO2_PER_M3_COG_FLARE = 0.0043
CO2_PER_M3_LDG_FLARE = 0.0018

TANK_MAX = {"BFG": 300000, "COG": 5000, "LDG": 160000}
GEN_CAP_RATED = {"65MW": 65, "80MW": 80}
HOURS_PER_MONTH_ESTIMATE = 744

# 燃料热值 (kJ/m³)
BFG_CALORIFIC = 2880.0
COG_CALORIFIC = 16321.0
LDG_CALORIFIC = 6700.0
POWER_EFF_65MW = 0.318
KJ_PER_KWH = 3600.0


# ══════════════════════════════════════════════════════════════════
# 工具函数
# ══════════════════════════════════════════════════════════════════
def _s(v, ndigits=4):
    if v is None: return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)): return None
    return round(float(v), ndigits)


def _s2(v):
    return _s(v, 2)


def _lf(df: pd.DataFrame, item_id: str, col="monthly_quantity", default=0.0):
    """在 DataFrame 中按 item_id 查找月度量。"""
    rows = df[df["item_id"] == item_id]
    if rows.empty: return default
    for c in (col, "monthly_value", "value", "amount"):
        val = rows.iloc[0].get(c)
        if val not in (None, "", np.nan):
            try:
                fv = float(val)
                if not math.isnan(fv): return fv
            except: pass
    return default


def _load_csv(path: str) -> pd.DataFrame:
    if not os.path.exists(path): return pd.DataFrame()
    return pd.read_csv(path, encoding="utf-8-sig", dtype=str)


# ══════════════════════════════════════════════════════════════════
# 引擎 A: scipy.optimize.milp
# ══════════════════════════════════════════════════════════════════
def _solve_milp_scipy(
    gas_available: Dict[str, float],
    power_demand: float,
    costs: dict,
    constraints: dict,
) -> Optional[np.ndarray]:
    n_vars = 14
    hour_total = constraints.get("hours", HOURS_PER_MONTH_ESTIMATE)

    purchase_cost_per_mwh = costs.get("purchase", 0.55) * 1000
    sell_price_per_mwh    = costs.get("sell", 0.38) * 1000
    lng_price_per_t       = costs.get("lng_price", 4200)

    c = np.zeros(n_vars)
    c[1] = costs.get("bfg_flare_penalty", 0.07) + CO2_PER_M3_BFG_FLARE * costs.get("co2_price", 60)
    c[2] = 0.005
    c[3] = -lng_price_per_t * LNG_YIELD_COG
    c[5] = costs.get("cog_flare_penalty", 0.50) + CO2_PER_M3_COG_FLARE * costs.get("co2_price", 60)
    c[6] = 0.01
    c[8] = costs.get("ldg_flare_penalty", 0.05) + CO2_PER_M3_LDG_FLARE * costs.get("co2_price", 60)
    c[9] = 0.003
    c[12] = purchase_cost_per_mwh
    c[13] = -sell_price_per_mwh

    lb = np.zeros(n_vars)
    ub = np.full(n_vars, np.inf)
    lb[2] = -TANK_MAX["BFG"]; ub[2] = TANK_MAX["BFG"]
    lb[6] = -TANK_MAX["COG"]; ub[6] = TANK_MAX["COG"]
    lb[9] = -TANK_MAX["LDG"]; ub[9] = TANK_MAX["LDG"]
    ub[10] = constraints.get("gen_65mw_limit", 65) * hour_total
    ub[11] = constraints.get("gen_80mw_limit", 80) * hour_total
    ub[12] = constraints.get("purchase_limit", 800 * hour_total)
    ub[13] = constraints.get("sell_limit", 200 * hour_total)

    A_eq = []; b_eq = []
    # BFG balance
    row = np.zeros(n_vars); row[0] = row[1] = row[2] = 1
    A_eq.append(row); b_eq.append(gas_available["BFG"])
    # COG balance
    row = np.zeros(n_vars); row[3] = row[4] = row[5] = row[6] = 1
    A_eq.append(row); b_eq.append(gas_available["COG"])
    # LDG balance
    row = np.zeros(n_vars); row[7] = row[8] = row[9] = 1
    A_eq.append(row); b_eq.append(gas_available["LDG"])

    A_ub = []; b_ub = []

    # LNG 产能
    row = np.zeros(n_vars); row[3] = LNG_YIELD_COG
    A_ub.append(row); b_ub.append(constraints.get("lng_capacity_t_per_month", 6200))

    # 煤气发电热值换算
    row = np.zeros(n_vars)
    row[0] = -BFG_KWH / 1000; row[4] = -COG_KWH / 1000; row[7] = -LDG_KWH / 1000
    row[10] = 1; row[11] = 1
    A_ub.append(row); b_ub.append(0)

    # 蒸汽耦合参考发电量作为“已知固定发电”的一部分直接进入净需求
    steam_gen_ref = constraints.get("steam_coupled_generation_mwh", 0)
    net_demand = power_demand - constraints.get("gen_trt_mwh", 0) - constraints.get("gen_cdq_mwh", 0) - steam_gen_ref
    row = np.zeros(n_vars)
    row[10] = 1; row[11] = 1; row[12] = 1; row[13] = -1
    A_eq.append(row); b_eq.append(max(net_demand, 0))

    # 放散率
    for gas_name, flare_idx, gen_val, rate_key in [
        ("BFG", 1, gas_available.get("BFG", 0), "bfg_flare_rate"),
        ("COG", 5, gas_available.get("COG", 0), "cog_flare_rate"),
        ("LDG", 8, gas_available.get("LDG", 0), "ldg_flare_rate"),
    ]:
        rate = constraints.get(rate_key, 0.02)
        if gen_val > 0 and rate > 0:
            row = np.zeros(n_vars); row[flare_idx] = 1
            A_ub.append(row); b_ub.append(gen_val * rate)

    cons = []
    if A_eq: cons.append(LinearConstraint(np.array(A_eq), b_eq, b_eq))
    if A_ub: cons.append(LinearConstraint(np.array(A_ub), -np.inf, b_ub))

    res = milp(c=c, constraints=cons, bounds=Bounds(lb, ub))
    if not res.success: return None
    return res.x


# ══════════════════════════════════════════════════════════════════
# 引擎 B: 利润有序分配 (fallback)
# ══════════════════════════════════════════════════════════════════
def _solve_fallback(
    gas_available: Dict[str, float],
    power_demand: float,
    costs: dict,
    constraints: dict,
    rule_pkg: dict,
) -> np.ndarray:
    n_vars = 14
    sol = np.zeros(n_vars)
    hour_total = constraints.get("hours", HOURS_PER_MONTH_ESTIMATE)

    lng_price    = costs.get("lng_price", 4200)
    co2_price    = costs.get("co2_price", 60)
    bfg_flare_p  = costs.get("bfg_flare_penalty", 0.07)
    cog_flare_p  = costs.get("cog_flare_penalty", 0.50)
    ldg_flare_p  = costs.get("ldg_flare_penalty", 0.05)

    lng_cap      = constraints.get("lng_capacity_t_per_month", 6200)
    gen65_limit  = constraints.get("gen_65mw_limit", 65) * hour_total
    gen80_limit  = constraints.get("gen_80mw_limit", 80) * hour_total
    gen65_min    = constraints.get("gen_65mw_min", 25) * hour_total if constraints.get("gen_65mw_limit", 65) > 0 else 0
    gen80_min    = constraints.get("gen_80mw_min", 30) * hour_total
    bfg_flare_rate = constraints.get("bfg_flare_rate", 0.02)
    cog_flare_rate = constraints.get("cog_flare_rate", 0.005)
    ldg_flare_rate = constraints.get("ldg_flare_rate", 0.03)

    bfg_avail = max(gas_available.get("BFG", 0), 0)
    cog_avail = max(gas_available.get("COG", 0), 0)
    ldg_avail = max(gas_available.get("LDG", 0), 0)

    # Step 1: COG → LNG
    x_COG_LNG = min(cog_avail, lng_cap / LNG_YIELD_COG if LNG_YIELD_COG > 0 else float("inf"))
    x_COG_LNG = max(x_COG_LNG, 0)
    sol[3] = x_COG_LNG
    cog_remaining = cog_avail - x_COG_LNG

    lng_contract_min = constraints.get("lng_contract_min", 0)
    if sol[3] * LNG_YIELD_COG < lng_contract_min:
        needed = lng_contract_min / LNG_YIELD_COG
        if needed <= cog_avail:
            sol[3] = needed
            cog_remaining = cog_avail - sol[3]

    # Step 2: 煤气发电
    gen_trt_cdq = (
        constraints.get("gen_trt_mwh", 0) +
        constraints.get("gen_cdq_mwh", 0) +
        constraints.get("steam_coupled_generation_mwh", 0)
    )
    power_needed_from_gas = max(power_demand - gen_trt_cdq, 0)

    # COG剩余发电
    cog_power_possible = cog_remaining * COG_KWH / 1000
    if power_needed_from_gas > 0 and cog_power_possible > 0:
        actual = min(cog_power_possible, power_needed_from_gas)
        sol[4] = actual / (COG_KWH / 1000)
        power_needed_from_gas -= actual
        cog_remaining -= sol[4]

    # BFG发电
    bfg_power_possible = bfg_avail * BFG_KWH / 1000
    if power_needed_from_gas > 0 and bfg_power_possible > 0:
        actual = min(bfg_power_possible, power_needed_from_gas)
        sol[0] = actual / (BFG_KWH / 1000)
        power_needed_from_gas -= actual
    bfg_remaining = bfg_avail - sol[0]

    # LDG发电
    ldg_power_possible = ldg_avail * LDG_KWH / 1000
    if power_needed_from_gas > 0 and ldg_power_possible > 0:
        actual = min(ldg_power_possible, power_needed_from_gas)
        sol[7] = actual / (LDG_KWH / 1000)
        power_needed_from_gas -= actual
    ldg_remaining = ldg_avail - sol[7]

    # Step 3: 电力平衡
    total_gas_gen = (sol[0] * BFG_KWH + sol[4] * COG_KWH + sol[7] * LDG_KWH) / 1000
    total_self_gen = total_gas_gen + gen_trt_cdq

    if total_gas_gen > gen65_limit + gen80_limit:
        scale = (gen65_limit + gen80_limit) / total_gas_gen
        sol[0] *= scale; sol[4] *= scale; sol[7] *= scale
        total_gas_gen *= scale

    ratio_65 = gen65_limit / max(gen65_limit + gen80_limit, 1)
    sol[10] = total_gas_gen * ratio_65
    sol[11] = total_gas_gen * (1 - ratio_65)

    if sol[10] > 0 and sol[10] < gen65_min: sol[10] = gen65_min
    if sol[11] > 0 and sol[11] < gen80_min: sol[11] = gen80_min

    total_self_gen = sol[10] + sol[11] + gen_trt_cdq
    net = power_demand - total_self_gen

    if net > 0: sol[12] = net
    elif net < 0: sol[13] = -net

    # Step 4: 储存缓冲
    sol[2] = min(bfg_remaining, TANK_MAX["BFG"]); bfg_remaining -= sol[2]
    sol[6] = min(cog_remaining, TANK_MAX["COG"]); cog_remaining -= sol[6]
    sol[9] = min(ldg_remaining, TANK_MAX["LDG"]); ldg_remaining -= sol[9]

    # Step 5: 放散
    sol[1] = max(bfg_remaining, 0)
    sol[5] = max(cog_remaining, 0)
    sol[8] = max(ldg_remaining, 0)

    # 放散率约束
    for flare_idx, gen_val, rate in [
        (1, bfg_avail, bfg_flare_rate),
        (5, cog_avail, cog_flare_rate),
        (8, ldg_avail, ldg_flare_rate),
    ]:
        if gen_val > 0 and sol[flare_idx] > gen_val * rate:
            sol[flare_idx] = gen_val * rate

    return sol


# ══════════════════════════════════════════════════════════════════
# 求解封装
# ══════════════════════════════════════════════════════════════════
VAR_NAMES = [
    "x_BFG_power", "x_BFG_flare", "x_BFG_storage",
    "x_COG_LNG", "x_COG_power", "x_COG_flare", "x_COG_storage",
    "x_LDG_power", "x_LDG_flare", "x_LDG_storage",
    "p_gen_65", "p_gen_80", "p_purchase", "p_sell",
]

VAR_UNITS = [
    "m³/月","m³/月","m³/月",
    "m³/月","m³/月","m³/月","m³/月",
    "m³/月","m³/月","m³/月",
    "MWh/月","MWh/月","MWh/月","MWh/月",
]

# 优化变量 → item_id 映射
VAR_TO_ITEM_ID = {
    0: "gas_to_power_bfg",  1: "gas_flare_bfg",  2: "gas_storage_bfg",
    3: "gas_lng_cog",       4: "gas_to_power_cog",5: "gas_flare_cog",  6: "gas_storage_cog",
    7: "gas_to_power_ldg",  8: "gas_flare_ldg",  9: "gas_storage_ldg",
    10:"elec_gen_65mw",     11:"elec_gen_80mw",  12:"elec_purchase",   13:"elec_sell",
}

# 优化变量对应的 item_id（dispatch 条目中 monthly_quantity 用于 before）
VAR_MONTHLY_ITEM = {
    0: "gas_to_power_bfg",  1: "gas_flare_bfg",
    3: "gas_lng_cog",       4: "gas_to_power_cog", 5: "gas_flare_cog",
    7: "gas_to_power_ldg",  8: "gas_flare_ldg",
    10:"elec_gen_65mw",     11:"elec_gen_80mw",
    12:"elec_purchase",     13:"elec_sell",
}

def solve_plan(
    gas_available: Dict[str, float],
    power_demand: float,
    costs: dict,
    constraints: dict,
    rule_pkg: dict,
) -> Tuple[Optional[np.ndarray], str]:
    if HAS_SCIPY:
        sol = _solve_milp_scipy(gas_available, power_demand, costs, constraints)
        if sol is not None: return sol, "scipy.milp"
    sol = _solve_fallback(gas_available, power_demand, costs, constraints, rule_pkg)
    return sol, "greedy_alloc"


# ══════════════════════════════════════════════════════════════════
# baseline 加载
# ══════════════════════════════════════════════════════════════════
def _load_baseline(month: str) -> Tuple[pd.DataFrame, str]:
    """按优先级加载 baseline 输出。返回 (DataFrame, source)。"""
    path1 = BASELINE_INDICATOR_TPL.format(month=month)
    if os.path.exists(path1): return _load_csv(path1), "baseline_indicator_results"
    path2 = BASELINE_RESULTS_TPL.format(month=month)
    if os.path.exists(path2): return _load_csv(path2), "baseline_results"
    return pd.DataFrame(), "none"


def _baseline_lookup(baseline_df: pd.DataFrame) -> Dict[str, dict]:
    """构建 item_id → {base_indicator, recommended_lower, recommended_upper}。"""
    lookup = {}
    for _, row in baseline_df.iterrows():
        iid = str(row.get("item_id", "") or "")
        if not iid: continue
        info = {}
        # 新版列名
        for col, key in [
            ("base_indicator", "base_indicator"),
            ("recommended_lower_indicator", "lower"),
            ("recommended_upper_indicator", "upper"),
            ("confidence_level", "confidence"),
        ]:
            v = row.get(col)
            if v not in (None, "", np.nan):
                try:
                    fv = float(v)
                    if not math.isnan(fv): info[key] = fv
                except: pass
        # 兼容旧版列名
        if "base_indicator" not in info:
            for col, key in [
                ("base_value", "base_indicator"),
                ("recommended_lower", "lower"),
                ("recommended_upper", "upper"),
            ]:
                v = row.get(col)
                if v not in (None, "", np.nan):
                    try:
                        fv = float(v)
                        if not math.isnan(fv): info[key] = fv
                    except: pass
        lookup[iid] = info
    return lookup


# ══════════════════════════════════════════════════════════════════
# 输出：优化结果 JSON
# ══════════════════════════════════════════════════════════════════
def _build_optimization_result(
    solution: np.ndarray,
    gas_available: Dict[str, float],
    power_demand: float,
    costs: dict,
    constraints: dict,
    rule_pkg: dict,
    engine: str,
    month_str: str,
    quantities_df: pd.DataFrame,
    indicator_summary: dict,
) -> dict:
    result = {
        "meta": {
            "month": month_str,
            "engine": engine,
            "num_variables": len(solution),
        },
        "decision_variables": {},
        "gas_balance": {},
        "power_balance": {},
        "lng_summary": {},
        "economic_summary": {},
        "carbon_summary": {},
        "indicator_summary": indicator_summary,
        "warnings": [],
        "constraint_validation": {},
    }

    for i, name in enumerate(VAR_NAMES):
        result["decision_variables"][name] = {"value": _s(solution[i]), "unit": VAR_UNITS[i]}

    bfg_avail = gas_available["BFG"]
    cog_avail = gas_available["COG"]
    ldg_avail = gas_available["LDG"]

    result["gas_balance"] = {
        "BFG": {
            "available": _s(bfg_avail), "to_power": _s(solution[0]),
            "to_flare": _s(solution[1]), "to_storage": _s(solution[2]),
            "utilization_rate": _s(1 - solution[1]/bfg_avail if bfg_avail>0 else 0),
        },
        "COG": {
            "available": _s(cog_avail), "to_LNG": _s(solution[3]),
            "to_power": _s(solution[4]), "to_flare": _s(solution[5]),
            "to_storage": _s(solution[6]), "LNG_yield_rate": _s(LNG_YIELD_COG),
        },
        "LDG": {
            "available": _s(ldg_avail), "to_power": _s(solution[7]),
            "to_flare": _s(solution[8]), "to_storage": _s(solution[9]),
        },
    }

    gen_trt_cdq = (
        constraints.get("gen_trt_mwh", 0) +
        constraints.get("gen_cdq_mwh", 0) +
        constraints.get("steam_coupled_generation_mwh", 0)
    )
    gas_power_total = (solution[0]*BFG_KWH + solution[4]*COG_KWH + solution[7]*LDG_KWH) / 1000
    self_gen = gas_power_total + gen_trt_cdq
    result["power_balance"] = {
        "demand_total": _s(power_demand), "gas_power_generation": _s(gas_power_total),
        "TRT_CDQ_generation": _s(gen_trt_cdq), "total_self_gen": _s(self_gen),
        "steam_coupled_generation": _s(constraints.get("steam_coupled_generation_mwh", 0)),
        "purchase": _s(solution[12]), "sell": _s(solution[13]),
        "net_grid_after_steam": _s(solution[12] - solution[13]),
        "p_gen_65": _s(solution[10]), "p_gen_80": _s(solution[11]),
        "self_sufficiency": _s(self_gen/power_demand if power_demand>0 else 1),
    }

    lng_prod = solution[3] * LNG_YIELD_COG
    result["lng_summary"] = {
        "COG_to_LNG": _s(solution[3]), "LNG_production_t": _s(lng_prod),
        "historical_LNG_prod_t": _s(_lf(quantities_df,"lng_production")),
        "LNG_contract_min": constraints.get("lng_contract_min",0),
        "LNG_capacity_limit": constraints.get("lng_capacity_t_per_month",0),
    }

    purchase_cost = solution[12]*costs.get("purchase",0.55)*1000
    sell_revenue  = solution[13]*costs.get("sell",0.38)*1000
    lng_revenue   = lng_prod*costs.get("lng_price",4200)
    bfg_flare_cost = solution[1]*(costs.get("bfg_flare_penalty",0.07)+CO2_PER_M3_BFG_FLARE*costs.get("co2_price",60))
    cog_flare_cost = solution[5]*(costs.get("cog_flare_penalty",0.50)+CO2_PER_M3_COG_FLARE*costs.get("co2_price",60))
    ldg_flare_cost = solution[8]*(costs.get("ldg_flare_penalty",0.05)+CO2_PER_M3_LDG_FLARE*costs.get("co2_price",60))
    total_flare_cost = bfg_flare_cost+cog_flare_cost+ldg_flare_cost
    net_cost = purchase_cost-sell_revenue+total_flare_cost-lng_revenue

    result["economic_summary"] = {
        "purchase_cost_wan":_s(purchase_cost/10000), "sell_revenue_wan":_s(sell_revenue/10000),
        "LNG_revenue_wan":_s(lng_revenue/10000), "flare_cost_wan":_s(total_flare_cost/10000),
        "net_cost_wan":_s(net_cost/10000), "unit":"万元/月",
    }

    co2_purchase = solution[12]*CO2_PER_KWH_PURCHASE
    co2_flare = solution[1]*CO2_PER_M3_BFG_FLARE + solution[5]*CO2_PER_M3_COG_FLARE + solution[8]*CO2_PER_M3_LDG_FLARE
    result["carbon_summary"] = {
        "co2_purchase":_s(co2_purchase), "co2_flare":_s(co2_flare),
        "co2_total":_s(co2_purchase+co2_flare), "unit":"tCO₂/月",
    }

    if solution[1] > bfg_avail*constraints.get("bfg_flare_rate",0.02):
        result["warnings"].append("BFG放散量超过推荐上限")
    if solution[5] > cog_avail*constraints.get("cog_flare_rate",0.005):
        result["warnings"].append("COG放散风险 CRITICAL")
    if solution[8] > ldg_avail*constraints.get("ldg_flare_rate",0.03):
        result["warnings"].append("LDG放散量超过推荐上限")
    if solution[2] < -TANK_MAX["BFG"]*0.8:
        result["warnings"].append("BFG柜存量过低，有断供风险")
    result["warnings"] = list(dict.fromkeys(result["warnings"]))
    return result


# ══════════════════════════════════════════════════════════════════
# 新增：优化后指标反算
# ══════════════════════════════════════════════════════════════════
def _build_optimized_indicators(
    month_str: str,
    quantities_df: pd.DataFrame,
    baseline_lookup: Dict[str, dict],
    solution: np.ndarray,
    production_df: pd.DataFrame,
) -> pd.DataFrame:
    """
    遍历 monthly_quantities 中的所有条目，反算优化后的指标。

    逻辑：
    - intensity 条目: 指标不变（未被优化器改变）
    - dispatch 条目: 用优化变量值作为 optimized_quantity
    - production 条目: 从 production_plan 取
    - 能反算的: optimized_indicator = optimized_quantity / planned_month_output
    """
    # 反算逻辑完全在本函数内完成，无需导入 quantity_engine

    # 构建优化变量结果映射
    opt_quantities = {}
    for idx, iid in VAR_TO_ITEM_ID.items():
        opt_quantities[iid] = solution[idx]

    # 生产计划查找
    prod_lookup = {}
    for _, row in production_df.iterrows():
        if str(row.get("month","")) == month_str:
            pn = str(row.get("product_name","")).strip()
            pm = float(row.get("planned_month_output", row.get("planned_output", 0)))
            prod_lookup[pn] = {"planned_month": pm, "days": int(float(row.get("plan_days",30)))}

    # product name ↔ 查找
    PROD_ALIAS = {
        "铁水":"铁水","粗钢":"粗钢","焦炭":"焦炭",
        "烧结矿":"烧结矿","球团矿":"球团矿","石灰":"石灰","轧材":"轧材",
    }

    rows = []
    for _, qrow in quantities_df.iterrows():
        iid  = str(qrow.get("item_id","") or "")
        if not iid: continue

        item_name     = str(qrow.get("item_name","") or "")
        media         = str(qrow.get("media","") or "")
        process       = str(qrow.get("process","") or "")
        base_product  = str(qrow.get("base_product","") or "")
        indicator_unit = str(qrow.get("indicator_unit","") or "")
        quantity_unit  = str(qrow.get("quantity_unit","") or "")

        # before quantity
        before_qty = None
        for c in ("monthly_quantity","monthly_value","value","amount"):
            v = qrow.get(c)
            if v not in (None,"",np.nan):
                try:
                    fv = float(v)
                    if not math.isnan(fv): before_qty = fv; break
                except: pass

        # baseline indicator
        bl = baseline_lookup.get(iid, {})
        before_ind = bl.get("base_indicator")
        rec_lower  = bl.get("lower")
        rec_upper  = bl.get("upper")

        # 产量
        resolved_bp = PROD_ALIAS.get(base_product, base_product)
        prod = prod_lookup.get(resolved_bp, {})
        pmo = prod.get("planned_month")
        if pmo is None and resolved_bp != "总":
            for pn, pdict in prod_lookup.items():
                if resolved_bp in pn or pn in resolved_bp:
                    pmo = pdict["planned_month"]; break

        # optimized quantity
        opt_qty = None
        note = ""

        # 检查是否 dispatch 变量被优化
        if iid in opt_quantities and opt_quantities[iid] != 0:
            opt_qty = opt_quantities[iid]
            note = "由优化器决定"
        elif iid in ("lng_production", "lng_sale"):
            # LNG 产量/外售 从优化结果推导
            if iid == "lng_production":
                opt_qty = solution[3] * LNG_YIELD_COG
            elif iid == "lng_sale":
                opt_qty = solution[3] * LNG_YIELD_COG * 0.92
            note = "由COG送LNG优化变量推导"
        else:
            # 非优化变量，保持不变
            opt_qty = before_qty

        # 反算指标
        opt_ind = None
        if opt_qty is not None and pmo and pmo > 0 and before_ind is not None:
            opt_ind = opt_qty / pmo
        elif opt_qty is not None and pmo and pmo > 0:
            # 即使没有 before_indicator 也尝试反算
            opt_ind = opt_qty / pmo

        # 指标变化
        ind_change = None
        ind_change_rate = None
        if before_ind and opt_ind:
            ind_change = opt_ind - before_ind
            ind_change_rate = ind_change / before_ind if before_ind > 0 else 0

        # 是否在区间内
        is_within_range = None
        if opt_ind is not None and rec_lower is not None and rec_upper is not None:
            is_within_range = rec_lower <= opt_ind <= rec_upper

        rows.append({
            "month": month_str,
            "item_id": iid,
            "item_name": item_name,
            "media": media,
            "process": process,
            "base_product": base_product,
            "indicator_unit": indicator_unit,
            "quantity_unit": quantity_unit,
            "planned_month_output": _s2(pmo) if pmo else None,
            "before_indicator": _s2(before_ind),
            "before_quantity": _s2(before_qty),
            "optimized_quantity": _s2(opt_qty),
            "optimized_indicator": _s2(opt_ind),
            "indicator_change": _s2(ind_change),
            "indicator_change_rate": _s(ind_change_rate, 4) if ind_change_rate else None,
            "recommended_lower_indicator": _s2(rec_lower),
            "recommended_upper_indicator": _s2(rec_upper),
            "is_within_range": is_within_range,
            "note": note,
        })

    return pd.DataFrame(rows)


def _build_indicator_summary(opt_ind_df: pd.DataFrame) -> dict:
    """统计指标区间判断摘要。"""
    total = len(opt_ind_df)
    # 只统计有 before_indicator 的条目
    has_ind = opt_ind_df[opt_ind_df["before_indicator"].notna()]
    total_ind = len(has_ind)
    within = (has_ind[has_ind["is_within_range"] == True]).shape[0]
    out_of  = (has_ind[has_ind["is_within_range"] == False]).shape[0]
    missing = (opt_ind_df[(opt_ind_df["before_indicator"].isna()) & (opt_ind_df["optimized_indicator"].isna())]).shape[0]

    return {
        "total_indicator_items": total_ind,
        "within_range_count": int(within),
        "out_of_range_count": int(out_of),
        "missing_indicator_count": int(missing),
    }


# ══════════════════════════════════════════════════════════════════
# 输出：recommendations.csv (增强版)
# ══════════════════════════════════════════════════════════════════
def _build_recommendations(
    solution: np.ndarray,
    result: dict,
    quantities_df: pd.DataFrame,
    costs: dict,
    constraints: dict,
    month_str: str,
    rule_pkg: dict,
    opt_ind_df: pd.DataFrame,
    baseline_lookup: Dict[str, dict],
) -> pd.DataFrame:
    rows = []

    # ── 煤气去向推荐 ──────────────────────────────────────
    gas_recs = [
        ("REC-BFG-01","BFG","gas_to_power_bfg","BFG发电用气",
         _lf(quantities_df,"gas_to_power_bfg"),solution[0],
         "dispatch_adjustment","优化BFG发电分配，减少放散"),
        ("REC-BFG-02","BFG","gas_flare_bfg","BFG放散",
         _lf(quantities_df,"gas_flare_bfg"),solution[1],
         "flare_reduction","控制BFG放散在2%以内"),
        ("REC-COG-01","COG","gas_lng_cog","COG送LNG",
         _lf(quantities_df,"gas_lng_cog"),solution[3],
         "lng_profit","提高COG高附加值利用(LNG)"),
        ("REC-COG-02","COG","gas_to_power_cog","COG发电用气",
         _lf(quantities_df,"gas_to_power_cog"),solution[4],
         "dispatch_adjustment","COG发电作为调峰手段"),
        ("REC-COG-03","COG","gas_flare_cog","COG放散",
         0,solution[5],
         "flare_reduction","COG零放散目标"),
        ("REC-LDG-01","LDG","gas_to_power_ldg","LDG发电用气",
         _lf(quantities_df,"gas_to_power_ldg"),solution[7],
         "dispatch_adjustment","LDG优先发电消纳"),
        ("REC-LDG-02","LDG","gas_flare_ldg","LDG放散",
         _lf(quantities_df,"gas_flare_ldg"),solution[8],
         "flare_reduction","控制LDG放散"),
    ]

    for rec_id, media, target_item, target_name, old_val, opt_val, rec_type, reason in gas_recs:
        delta = opt_val - old_val
        delta_rate = delta/old_val if old_val>0 and abs(old_val)>1e-10 else 0
        need_confirm = abs(delta_rate)>0.20

        eco = 0.0
        if "放散" in reason:
            if "BFG" in target_name: eco = -delta*(costs.get("bfg_flare_penalty",0.07))
            elif "COG" in target_name: eco = -delta*(costs.get("cog_flare_penalty",0.50))
            elif "LDG" in target_name: eco = -delta*(costs.get("ldg_flare_penalty",0.05))
        elif "LNG" in reason: eco = delta*costs.get("lng_price",4200)*LNG_YIELD_COG

        carbon = 0.0
        if "BFG" in target_name: carbon = -delta*CO2_PER_M3_BFG_FLARE
        elif "COG" in target_name: carbon = -delta*CO2_PER_M3_COG_FLARE
        elif "LDG" in target_name: carbon = -delta*CO2_PER_M3_LDG_FLARE

        risk = "↑" if ("放散" in reason and delta>0) else ("↓" if ("放散" in reason and delta<0) else "→")

        # 指标相关
        bl = baseline_lookup.get(target_item, {})
        before_ind   = bl.get("base_indicator")
        opt_ind      = None

        rows.append({
            "recommendation_id": rec_id, "media": media,
            "target_item": target_item, "target_name": target_name,
            "recommendation_type": rec_type,
            "before_quantity": _s2(old_val), "optimized_quantity": _s2(opt_val),
            "quantity_change": _s2(delta), "quantity_change_rate": _s(delta_rate,4),
            "before_indicator": _s2(before_ind), "optimized_indicator": _s2(opt_ind),
            "indicator_change": None, "indicator_unit": "",
            "reason": reason,
            "economic_impact": _s(eco/10000,4), "carbon_impact": _s(carbon,2),
            "risk_impact": risk, "need_manual_confirm": "Y" if need_confirm else "N",
        })

    # ── 电力推荐 ──────────────────────────────────────────
    power_recs = [
        ("REC-PWR-01","电力","elec_gen_65mw","65MW机组出力","dispatch_adjustment",
         constraints.get("gen_65mw_limit",65)*HOURS_PER_MONTH_ESTIMATE*0.5, solution[10]),
        ("REC-PWR-02","电力","elec_gen_80mw","80MW机组出力","dispatch_adjustment",
         constraints.get("gen_80mw_limit",80)*HOURS_PER_MONTH_ESTIMATE*0.5, solution[11]),
        ("REC-PWR-03","电力","elec_purchase","外购电量","purchase_reduction",
         _lf(quantities_df,"elec_purchase"), solution[12]),
        ("REC-PWR-04","电力","elec_sell","上网电量","dispatch_adjustment",
         _lf(quantities_df,"elec_sell"), solution[13]),
    ]

    for rec_id, media, target_item, target_name, rec_type, old_val, opt_val in power_recs:
        delta = opt_val-old_val
        delta_rate = delta/old_val if old_val>0 and abs(old_val)>1e-10 else 0
        eco = 0.0
        if "外购" in target_name: eco = -delta*costs.get("purchase",0.55)*1000
        elif "上网" in target_name: eco = delta*costs.get("sell",0.38)*1000
        carbon = -delta*CO2_PER_KWH_PURCHASE if "外购" in target_name else 0
        risk = "↑" if ("外购" in target_name and delta>0) else "→"
        need_confirm = abs(delta_rate)>0.20

        rows.append({
            "recommendation_id": rec_id, "media": media,
            "target_item": target_item, "target_name": target_name,
            "recommendation_type": rec_type,
            "before_quantity": _s2(old_val), "optimized_quantity": _s2(opt_val),
            "quantity_change": _s2(delta), "quantity_change_rate": _s(delta_rate,4),
            "before_indicator": None, "optimized_indicator": None,
            "indicator_change": None, "indicator_unit": "",
            "reason": f"{'优化外购电策略' if '外购' in target_name else '余电上网收益'}",
            "economic_impact": _s(eco/10000,4), "carbon_impact": _s(carbon,2),
            "risk_impact": risk, "need_manual_confirm": "Y" if need_confirm else "N",
        })

    # ── LNG 推荐 ──────────────────────────────────────────
    lng_recs = [
        ("REC-LNG-01","LNG","lng_production","LNG产量","lng_profit",
         _lf(quantities_df,"lng_production"), solution[3]*LNG_YIELD_COG),
        ("REC-LNG-02","LNG","lng_sale","LNG外售","lng_profit",
         _lf(quantities_df,"lng_sale"), solution[3]*LNG_YIELD_COG*0.92),
    ]
    for rec_id, media, target_item, target_name, rec_type, old_val, opt_val in lng_recs:
        delta = opt_val-old_val
        delta_rate = delta/old_val if old_val>0 and abs(old_val)>1e-10 else 0
        eco = delta*costs.get("lng_price",4200)*LNG_YIELD_COG
        need_confirm = abs(delta_rate)>0.20
        rows.append({
            "recommendation_id": rec_id, "media": media,
            "target_item": target_item, "target_name": target_name,
            "recommendation_type": rec_type,
            "before_quantity": _s2(old_val), "optimized_quantity": _s2(opt_val),
            "quantity_change": _s2(delta), "quantity_change_rate": _s(delta_rate,4),
            "before_indicator": None, "optimized_indicator": None,
            "indicator_change": None, "indicator_unit": "",
            "reason": "LNG产量优化", "economic_impact": _s(eco/10000,4),
            "carbon_impact": None, "risk_impact": "→",
            "need_manual_confirm": "Y" if need_confirm else "N",
        })

    # ── 指标超限警告 ──────────────────────────────────────
    if not opt_ind_df.empty:
        out_of_range = opt_ind_df[
            (opt_ind_df["is_within_range"] == False) &
            (opt_ind_df["optimized_indicator"].notna())
        ]
        for _, oi_row in out_of_range.iterrows():
            rows.append({
                "recommendation_id": f"REC-IND-{oi_row['item_id']}",
                "media": oi_row.get("media",""),
                "target_item": oi_row["item_id"],
                "target_name": oi_row.get("item_name",""),
                "recommendation_type": "indicator_warning",
                "before_quantity": _s2(oi_row.get("before_quantity")),
                "optimized_quantity": _s2(oi_row.get("optimized_quantity")),
                "quantity_change": None, "quantity_change_rate": None,
                "before_indicator": _s2(oi_row.get("before_indicator")),
                "optimized_indicator": _s2(oi_row.get("optimized_indicator")),
                "indicator_change": _s2(oi_row.get("indicator_change")),
                "indicator_unit": str(oi_row.get("indicator_unit","")),
                "reason": (f"优化后指标超出合理区间 [{oi_row.get('recommended_lower_indicator')}, "
                           f"{oi_row.get('recommended_upper_indicator')}]"),
                "economic_impact": None, "carbon_impact": None,
                "risk_impact": "↑", "need_manual_confirm": "Y",
            })

    return pd.DataFrame(rows)


# ══════════════════════════════════════════════════════════════════
# 主流程
# ══════════════════════════════════════════════════════════════════
def run(month_str: str) -> Tuple[dict, pd.DataFrame, pd.DataFrame]:
    """
    主流程: 加载 → 求解 → 指标反算 → 输出。

    返回: (optimization_result_dict, recommendations_df, optimized_indicators_df)
    """
    # ── 加载数据 ─────────────────────────────────────────
    quantities   = _load_csv(QUANTITY_PATH.format(month=month_str))
    equipment    = _load_csv(EQUIPMENT_PATH)
    prices       = _load_csv(PRICE_PATH)
    production   = _load_csv(PRODUCTION_PATH)
    baseline_df, bl_source = _load_baseline(month_str)
    baseline_lookup = _baseline_lookup(baseline_df)

    prices_month = prices.copy()
    if not prices_month.empty and "month" in prices_month.columns:
        prices_month = prices_month[prices_month["month"] == month_str]

    with open(BALANCE_PATH.format(month=month_str), "r", encoding="utf-8") as f:
        balance = json.load(f)

    rp_path = RULE_PKG_TEMPLATE.format(month=month_str)
    rule_pkg = {"scenario_tags":[],"hard_constraints":[],
                 "soft_penalties":[],"explanations":[]}
    if os.path.exists(rp_path):
        with open(rp_path,"r",encoding="utf-8") as f:
            rule_pkg = json.load(f)

    days = balance.get("plan_days", 31)
    hour_total = days * 24

    # ── 提取输入 ────────────────────────────────────────
    gas_bal = balance["gas_balance"]
    gas_available = {
        "BFG": gas_bal["BFG"].get("available_for_dispatch", 0) or 0,
        "COG": gas_bal["COG"].get("available_for_dispatch", 0) or 0,
        "LDG": gas_bal["LDG"].get("available_for_dispatch", 0) or 0,
    }

    power_demand = (
        balance["power_balance"].get("total_demand_mwh") or
        balance["power_balance"].get("demand", {}).get("total") or 0
    )

    # 固定发电：优先取含蒸汽耦合前的固定发电，再额外叠加蒸汽耦合参考
    gen_trt_mwh = (
        balance["power_balance"].get("fixed_generation_mwh") or
        balance["power_balance"].get("generation", {}).get("TRT", 0) or 0
    )
    gen_cdq_mwh = balance["power_balance"].get("generation", {}).get("CDQ", 0) or 0
    if gen_trt_mwh == gen_cdq_mwh == 0:
        gen_trt_mwh = (balance["power_balance"].get("generation", {}).get("TRT", 0) or 0)

    steam_ref = balance.get("power_balance", {}).get("steam_coupling_reference", {})
    steam_coupled_gen_mwh = balance.get("power_balance", {}).get("steam_coupled_generation_reference_mwh") or 0

    # ── 提取价格 ────────────────────────────────────────
    costs = {
        "purchase":0.55,"sell":0.38,"lng_price":4200,
        "bfg_flare_penalty":0.07,"cog_flare_penalty":0.50,
        "ldg_flare_penalty":0.05,"co2_price":60,
    }
    for _, row in prices_month.iterrows():
        pt = str(row.get("price_type",""))
        v  = float(row.get("value",0))
        if pt=="electricity_purchase": costs["purchase"]=v
        elif pt=="electricity_sell": costs["sell"]=v
        elif pt=="lng_sale": costs["lng_price"]=v
        elif pt=="co2": costs["co2_price"]=v
    for sp in rule_pkg.get("soft_penalties",[]):
        item = sp.get("item",""); pen = sp.get("penalty",0)
        if item=="gas_flare_bfg": costs["bfg_flare_penalty"]=pen
        elif item=="gas_flare_cog": costs["cog_flare_penalty"]=pen
        elif item=="gas_flare_ldg": costs["ldg_flare_penalty"]=pen

    # ── 提取约束 ────────────────────────────────────────
    constraints = {
        "hours":hour_total,
        "gen_trt_mwh":gen_trt_mwh,"gen_cdq_mwh":gen_cdq_mwh,
        "steam_coupled_generation_mwh": steam_coupled_gen_mwh,
        "gen_65mw_limit":65,"gen_80mw_limit":80,
        "gen_65mw_min":25,"gen_80mw_min":30,
        "purchase_limit":800*hour_total,"sell_limit":200*hour_total,
        "lng_capacity_t_per_month":6200,"lng_contract_min":100,
        "bfg_flare_rate":0.02,"cog_flare_rate":0.005,"ldg_flare_rate":0.03,
    }
    for hc in rule_pkg.get("hard_constraints",[]):
        vname = hc.get("variable",""); val = float(hc.get("value",0))
        if vname=="gen_65mw_output": constraints["gen_65mw_limit"]=val
        elif vname=="gen_80mw_output": constraints["gen_80mw_limit"]=val
        elif vname=="flare_bfg_rate": constraints["bfg_flare_rate"]=val
        elif vname=="flare_cog_rate": constraints["cog_flare_rate"]=val
        elif vname=="flare_ldg_rate": constraints["ldg_flare_rate"]=val
        elif vname=="power_purchase_max": constraints["purchase_limit"]=val*hour_total
    for _, row in equipment.iterrows():
        vname = str(row.get("variable_name",""))
        ub    = float(row.get("upper_bound",0))
        if vname=="gen_65mw_output": constraints["gen_65mw_limit"]=min(constraints["gen_65mw_limit"],ub)
        if vname=="gen_80mw_output": constraints["gen_80mw_limit"]=min(constraints["gen_80mw_limit"],ub)
        if vname=="lng_prod_capacity": constraints["lng_capacity_t_per_month"]=min(constraints["lng_capacity_t_per_month"],ub*days)
        if vname=="lng_storage_capacity": constraints["lng_contract_min"]=0

    # ── 求解 ────────────────────────────────────────────
    solution, engine = solve_plan(gas_available, power_demand, costs, constraints, rule_pkg)
    if solution is None:
        raise RuntimeError("优化求解失败: 无可行解。请检查约束条件。")
    print(f"  [INFO] 使用引擎: {engine}")

    # ── 指标反算 ────────────────────────────────────────
    opt_ind_df = _build_optimized_indicators(
        month_str, quantities, baseline_lookup, solution, production
    )
    indicator_summary = _build_indicator_summary(opt_ind_df)

    # ── 构建输出 ────────────────────────────────────────
    result = _build_optimization_result(
        solution, gas_available, power_demand, costs, constraints,
        rule_pkg, engine, month_str, quantities, indicator_summary
    )
    result["warnings"] = list(dict.fromkeys(result["warnings"]))

    recommendations = _build_recommendations(
        solution, result, quantities, costs, constraints,
        month_str, rule_pkg, opt_ind_df, baseline_lookup
    )

    return result, recommendations, opt_ind_df


# ══════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════
def main():
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="月度煤气—电力—LNG 计划优化器 (v1.1 指标层适配)")
    parser.add_argument("--month", required=True, help="目标月份 (YYYY-MM)")
    args = parser.parse_args()
    month_str = args.month

    result, recommendations, opt_ind_df = run(month_str)

    # ── 写 JSON ─────────────────────────────────────────
    json_path = RESULT_OUTPUT.format(month=month_str)
    os.makedirs(os.path.dirname(json_path), exist_ok=True)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)

    # ── 写推荐 CSV ──────────────────────────────────────
    csv_path = RECOMMEND_OUTPUT.format(month=month_str)
    recommendations.to_csv(csv_path, index=False, encoding="utf-8-sig", float_format="%.4f")

    # ── 写指标反算 CSV（新增）───────────────────────────
    ind_path = INDICATOR_OUTPUT_TPL.format(month=month_str)
    opt_ind_df.to_csv(ind_path, index=False, encoding="utf-8-sig", float_format="%.4f")

    # ── 摘要 ────────────────────────────────────────────
    dv  = result["decision_variables"]
    eco = result["economic_summary"]
    co2 = result["carbon_summary"]
    gb  = result["gas_balance"]
    pb  = result["power_balance"]
    ind_sum = result.get("indicator_summary", {})

    print("=" * 70)
    print(f"  Plan Optimizer v1.1 (指标层适配) — {month_str}")
    print(f"  引擎: {result['meta']['engine']}")
    print(f"  优化状态: 成功")
    print("=" * 70)
    print()
    print("  [决策变量]")
    for name, d in dv.items():
        print(f"    {name:<18} = {d['value']:>15,.1f}  {d['unit']}")
    print()
    print("  [煤气分配] (万m³/月)")
    for gas in ("BFG","COG","LDG"):
        d = gb[gas]
        items = [(k,v or 0) for k,v in d.items() if k!="unit" and k!="LNG_yield_rate" and k!="utilization_rate"]
        for k,v in items:
            if isinstance(v,(int,float)): print(f"    {gas}.{k:<14} = {v/10000:>10.1f}")
    print()
    print("  [电力平衡] (MWh/月)")
    for k,v in pb.items():
        if isinstance(v,(int,float)): print(f"    {k:<22} = {v:>12,.1f}")
    print()
    print("  [经济] (万元/月)")
    for k,v in eco.items():
        if k!="unit" and v is not None: print(f"    {k:<22} = {v:>10.2f}")
    print()
    print("  [碳排放]")
    for k,v in co2.items():
        if k!="unit" and v is not None: print(f"    {k:<22} = {v:>10.1f}")
    print()
    print("  [指标反算摘要]")
    print(f"    指标条目数:       {ind_sum.get('total_indicator_items','?')}")
    print(f"    区间内条目:       {ind_sum.get('within_range_count','?')}")
    print(f"    超出区间条目:     {ind_sum.get('out_of_range_count','?')}")
    print(f"    缺少指标条目:     {ind_sum.get('missing_indicator_count','?')}")
    print()
    n_recs = len(recommendations)
    n_confirm = len(recommendations[recommendations["need_manual_confirm"]=="Y"]) if not recommendations.empty else 0
    print(f"  [Recommendations] {n_recs} 条 (需确认: {n_confirm})")
    print()
    if result["warnings"]:
        print(f"  [Warnings] {len(result['warnings'])} 条:")
        for w in result["warnings"]: print(f"    ! {w}")
    print()
    print(f"  输出 optimization_result:  {json_path}")
    print(f"  输出 recommendations:      {csv_path}")
    print(f"  输出 optimized_indicators: {ind_path}")
    print("=" * 70)


if __name__ == "__main__":
    main()
