#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
6_scenario_service.py
====================
月度计划方案的多场景可执行率压力测试。

对 8 个预定义场景逐一施加参数扰动，重新计算煤气—电力平衡，
判定优化方案是否仍可执行。

场景库:
  1. low_production          铁水/粗钢产量 -5%
  2. high_production         铁水/粗钢产量 +5%
  3. low_BFG_heat_value      BFG热值 -5%
  4. low_LDG_recovery        LDG回收 -10%
  5. high_power_price        外购电价 +20%
  6. low_LNG_profit          LNG收益 -20%
  7. generator_maintenance   80MW机组可用率 -30%
  8. winter_steam_high       蒸汽需求 +10%

判定条件:
  1. 不违反硬约束 (煤气柜、机组容量、LNG产能、外购上限)
  2. 放散率不超过上限
  3. 外购电不超过上限
  4. LNG合同满足
  5. 关键指标偏差在允许范围内

输出:
  data/demo/scenario_analysis_result_{month}.json

用法:
  python energy_system/services/6_scenario_service.py --month 2026-07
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

# ══════════════════════════════════════════════════════════════════
# 路径
# ══════════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(BASE_DIR, "data", "demo")
OUTPUT_DIR = os.path.join(BASE_DIR, "data", "demo")
BALANCE_TMPL   = os.path.join(OUTPUT_DIR, "output/balance_result_{month}.json")
OPT_TMPL       = os.path.join(OUTPUT_DIR, "output/optimization_result_{month}.json")
RULE_PKG_TMPL  = os.path.join(OUTPUT_DIR, "output/rule_package_{month}.json")
OUTPUT_TMPL    = os.path.join(OUTPUT_DIR, "output/scenario_analysis_result_{month}.json")

# ══════════════════════════════════════════════════════════════════
# 物理常数 (与 balance_engine / plan_optimizer 一致)
# ══════════════════════════════════════════════════════════════════
BFG_CALORIFIC   = 2880.0    # kJ/m³
COG_CALORIFIC   = 16321.0   # kJ/m³
LDG_CALORIFIC   = 6700.0    # kJ/m³
POWER_EFF       = 0.318     # 综合发电效率
KJ_PER_KWH      = 3600.0

BFG_TO_KWH = BFG_CALORIFIC * POWER_EFF / KJ_PER_KWH   # ≈ 0.2544
COG_TO_KWH = COG_CALORIFIC * POWER_EFF / KJ_PER_KWH   # ≈ 1.4417
LDG_TO_KWH = LDG_CALORIFIC * POWER_EFF / KJ_PER_KWH   # ≈ 0.5918

LNG_YIELD_COG = 0.00021    # t LNG / m³ COG
DAYS = 31
HOURS = DAYS * 24

# 碳排
CO2_PER_KWH_PURCHASE = 0.80
CO2_PER_M3_BFG_FLARE = 0.0012
CO2_PER_M3_COG_FLARE = 0.0043
CO2_PER_M3_LDG_FLARE = 0.0018


# ══════════════════════════════════════════════════════════════════
# 场景定义: {scenario_name: {param: multiplier}}
# ══════════════════════════════════════════════════════════════════
SCENARIOS = {
    "low_production": {
        "bfg_gen_mult": 0.95,
        "cog_gen_mult": 0.95,
        "ldg_gen_mult": 0.95,
        "power_demand_mult": 0.95,
        "bfg_process_mult": 0.95,
        "cog_process_mult": 0.95,
        "ldg_process_mult": 0.95,
        "description": "铁水/粗钢产量下降5%，煤气产消同步缩减",
    },
    "high_production": {
        "bfg_gen_mult": 1.05,
        "cog_gen_mult": 1.05,
        "ldg_gen_mult": 1.05,
        "power_demand_mult": 1.05,
        "bfg_process_mult": 1.05,
        "cog_process_mult": 1.05,
        "ldg_process_mult": 1.05,
        "description": "铁水/粗钢产量上升5%，煤气产消同步增加",
    },
    "low_BFG_heat_value": {
        "bfg_to_kwh_mult": 0.95,
        "description": "BFG热值下降5%，BFG发电效率降低",
    },
    "low_LDG_recovery": {
        "ldg_gen_mult": 0.90,
        "description": "LDG回收下降10%，转炉工序气体回收率降低",
    },
    "high_power_price": {
        "power_price_mult": 1.20,
        "description": "外购电价上升20%，自发电经济性显著提升",
    },
    "low_LNG_profit": {
        "lng_price_mult": 0.80,
        "description": "LNG收益下降20%，COG制LNG经济性恶化",
    },
    "generator_maintenance": {
        "gen_80mw_avail_mult": 0.70,
        "description": "80MW机组可用率下降30%，发电容量受限",
    },
    "winter_steam_high": {
        "bfg_fixed_mult": 1.10,
        "power_demand_mult": 1.02,
        "description": "冬季蒸汽需求上升10%，锅炉BFG消耗增加",
    },
}


# ══════════════════════════════════════════════════════════════════
# 工具
# ══════════════════════════════════════════════════════════════════
def _s(v, ndigits=2):
    if v is None: return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return round(float(v), ndigits)


def _load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# ══════════════════════════════════════════════════════════════════
# 基线数据提取
# ══════════════════════════════════════════════════════════════════
class Baseline:
    """从 balance_result + optimization_result + rule_package 提取基线参数。"""

    def __init__(self, balance: dict, opt: dict, rule_pkg: dict):
        gb = balance.get("gas_balance", {})
        pb = balance.get("power_balance", {})
        dv = opt.get("decision_variables", {})

        # ── 煤气基线 (m³/月) ──
        self.bfg_gen        = gb.get("BFG", {}).get("generation", 0) or 0
        self.bfg_process    = gb.get("BFG", {}).get("process_consumption", 0) or 0
        self.bfg_fixed      = gb.get("BFG", {}).get("fixed_users", 0) or 0
        self.cog_gen        = gb.get("COG", {}).get("generation", 0) or 0
        self.cog_process    = gb.get("COG", {}).get("process_consumption", 0) or 0
        self.ldg_gen        = gb.get("LDG", {}).get("generation", 0) or 0
        self.ldg_process    = gb.get("LDG", {}).get("process_consumption", 0) or 0

        # ── 电力 ──
        # 兼容两种 balance_result.power_balance 结构:
        #   1) 旧结构: power_balance.demand.total
        #   2) 新结构: power_balance.total_demand_mwh
        _demand_section = pb.get("demand") if isinstance(pb.get("demand"), dict) else {}
        self.power_demand = (
            _demand_section.get("total")
            or pb.get("total_demand_mwh")
            or 0
        )
        trt = (pb.get("generation", {}) or {}).get("TRT", 0) or 0
        cdq = (pb.get("generation", {}) or {}).get("CDQ", 0) or 0
        self.gen_trt_cdq    = trt + cdq

        # ── 机组 ──
        self.gen_65mw_limit = 65.0
        self.gen_80mw_limit = 80.0
        for hc in rule_pkg.get("hard_constraints", []):
            if hc.get("variable") == "gen_65mw_output":
                self.gen_65mw_limit = float(hc.get("value", 65))
            elif hc.get("variable") == "gen_80mw_output":
                self.gen_80mw_limit = float(hc.get("value", 80))

        # ── 价格 ──
        self.power_price   = 0.7688
        self.lng_price     = 4200.0
        self.sell_price    = 0.38

        # ── 放散率上限 ──
        self.flare_rate_bfg = 0.02
        self.flare_rate_cog = 0.005
        self.flare_rate_ldg = 0.03
        for hc in rule_pkg.get("hard_constraints", []):
            n = hc.get("variable", "")
            if n == "flare_bfg_rate":
                self.flare_rate_bfg = float(hc.get("value", 0.02))
            elif n == "flare_cog_rate":
                self.flare_rate_cog = float(hc.get("value", 0.005))
            elif n == "flare_ldg_rate":
                self.flare_rate_ldg = float(hc.get("value", 0.03))

        # ── LNG 约束 ──
        self.lng_capacity = 6200       # t/月
        self.lng_contract_min = 100    # t/月

        # ── 外购/上网上限 ──
        self.purchase_limit = 800 * HOURS     # MWh/月
        self.sell_limit     = 200 * HOURS

        # ── 优化结果基线 (对比用) ──
        self.opt_bfg_power  = self._dv_val(dv, "x_BFG_power")
        self.opt_bfg_flare  = self._dv_val(dv, "x_BFG_flare")
        self.opt_cog_lng    = self._dv_val(dv, "x_COG_LNG")
        self.opt_cog_power  = self._dv_val(dv, "x_COG_power")
        self.opt_cog_flare  = self._dv_val(dv, "x_COG_flare")
        self.opt_ldg_power  = self._dv_val(dv, "x_LDG_power")
        self.opt_ldg_flare  = self._dv_val(dv, "x_LDG_flare")
        self.opt_gen_65     = self._dv_val(dv, "p_gen_65")
        self.opt_gen_80     = self._dv_val(dv, "p_gen_80")
        self.opt_purchase   = self._dv_val(dv, "p_purchase")
        self.opt_sell       = self._dv_val(dv, "p_sell")

    @staticmethod
    def _dv_val(dv, key, default=0):
        d = dv.get(key, {})
        return (d or {}).get("value", default) if isinstance(d, dict) else default


# ══════════════════════════════════════════════════════════════════
# 场景重算引擎
# ══════════════════════════════════════════════════════════════════
def recompute_balance(bl: Baseline, scenario_params: dict) -> dict:
    """
    给定场景扰动参数，重新计算煤气-电力平衡。
    使用与 plan_optimizer greedy_alloc 相同的利润有序分配逻辑。
    """
    # ── 应用扰动 ──────────────────────────────────────────
    bfg_gen     = bl.bfg_gen     * scenario_params.get("bfg_gen_mult", 1.0)
    bfg_process = bl.bfg_process * scenario_params.get("bfg_process_mult", 1.0)
    bfg_fixed   = bl.bfg_fixed   * scenario_params.get("bfg_fixed_mult", 1.0)
    cog_gen     = bl.cog_gen     * scenario_params.get("cog_gen_mult", 1.0)
    cog_process = bl.cog_process * scenario_params.get("cog_process_mult", 1.0)
    ldg_gen     = bl.ldg_gen     * scenario_params.get("ldg_gen_mult", 1.0)
    ldg_process = bl.ldg_process * scenario_params.get("ldg_process_mult", 1.0)

    power_demand = bl.power_demand * scenario_params.get("power_demand_mult", 1.0)

    bfg_kwh_local = BFG_TO_KWH * scenario_params.get("bfg_to_kwh_mult", 1.0)
    cog_kwh_local = COG_TO_KWH * scenario_params.get("cog_to_kwh_mult", 1.0)
    ldg_kwh_local = LDG_TO_KWH * scenario_params.get("ldg_to_kwh_mult", 1.0)

    gen_80mw_limit = bl.gen_80mw_limit * scenario_params.get("gen_80mw_avail_mult", 1.0)
    power_price    = bl.power_price  * scenario_params.get("power_price_mult", 1.0)
    lng_price      = bl.lng_price    * scenario_params.get("lng_price_mult", 1.0)

    # ── 煤气可用量 ────────────────────────────────────────
    bfg_avail = bfg_gen - bfg_process - bfg_fixed
    cog_avail = cog_gen - cog_process
    ldg_avail = ldg_gen - ldg_process

    # ── 利润有序分配 (同 plan_optimizer greedy_alloc) ────
    lng_cap     = bl.lng_capacity
    gen65_limit = bl.gen_65mw_limit * HOURS   # MW·h → MWh
    gen80_limit = gen_80mw_limit     * HOURS

    # Step 1: COG → LNG (最高利润)
    cog_to_lng = min(max(cog_avail, 0), lng_cap / LNG_YIELD_COG if LNG_YIELD_COG > 0 else 1e15)
    cog_to_lng = max(cog_to_lng, 0)
    if cog_to_lng * LNG_YIELD_COG < bl.lng_contract_min and max(cog_avail, 0) > 0:
        need = bl.lng_contract_min / LNG_YIELD_COG
        if need <= cog_avail:
            cog_to_lng = need
    cog_rem = cog_avail - cog_to_lng

    # Step 2: 煤气发电 (按利润: COG > BFG > LDG)
    gen_trt_cdq = bl.gen_trt_cdq
    power_needed = max(power_demand - gen_trt_cdq, 0)

    cog_to_power_m3 = 0.0
    bfg_to_power_m3 = 0.0
    ldg_to_power_m3 = 0.0

    # COG 发电
    cog_pwr_possible = max(cog_rem, 0) * cog_kwh_local / 1000
    if power_needed > 0 and cog_pwr_possible > 0:
        actual = min(cog_pwr_possible, power_needed)
        cog_to_power_m3 = actual / (cog_kwh_local / 1000)
        power_needed -= actual

    # BFG 发电
    bfg_pwr_possible = max(bfg_avail, 0) * bfg_kwh_local / 1000
    if power_needed > 0 and bfg_pwr_possible > 0:
        actual = min(bfg_pwr_possible, power_needed)
        bfg_to_power_m3 = actual / (bfg_kwh_local / 1000)
        power_needed -= actual

    # LDG 发电
    ldg_pwr_possible = max(ldg_avail, 0) * ldg_kwh_local / 1000
    if power_needed > 0 and ldg_pwr_possible > 0:
        actual = min(ldg_pwr_possible, power_needed)
        ldg_to_power_m3 = actual / (ldg_kwh_local / 1000)
        power_needed -= actual

    # ── 电力平衡 ──────────────────────────────────────────
    total_gas_power = (bfg_to_power_m3 * bfg_kwh_local +
                        cog_to_power_m3 * cog_kwh_local +
                        ldg_to_power_m3 * ldg_kwh_local) / 1000

    # 机组容量约束
    total_gen_limit = gen65_limit + gen80_limit
    if total_gas_power > total_gen_limit:
        scale = total_gen_limit / total_gas_power
        bfg_to_power_m3 *= scale
        cog_to_power_m3 *= scale
        ldg_to_power_m3 *= scale
        total_gas_power = total_gen_limit

    ratio_65 = gen65_limit / max(total_gen_limit, 1)
    p_gen_65 = total_gas_power * ratio_65
    p_gen_80 = total_gas_power * (1 - ratio_65)

    total_self = total_gas_power + gen_trt_cdq
    net = power_demand - total_self
    purchase = max(net, 0)
    sell     = max(-net, 0)
    purchase = min(purchase, bl.purchase_limit)
    sell     = min(sell, bl.sell_limit)

    # ── 储存缓冲 ──────────────────────────────────────────
    bfg_to_storage = min(max(bfg_avail - bfg_to_power_m3, 0), 300000)
    cog_to_storage = min(max(cog_rem - cog_to_power_m3, 0), 5000)
    ldg_to_storage = min(max(ldg_avail - ldg_to_power_m3, 0), 160000)

    # ── 放散 (最终手段) ───────────────────────────────────
    bfg_flare = max(bfg_avail - bfg_to_power_m3 - bfg_to_storage, 0)
    cog_flare = max(cog_rem - cog_to_power_m3 - cog_to_storage, 0)
    ldg_flare = max(ldg_avail - ldg_to_power_m3 - ldg_to_storage, 0)

    # ── 经济估算 ──────────────────────────────────────────
    lng_prod   = cog_to_lng * LNG_YIELD_COG
    purch_cost = purchase * power_price * 1000
    sell_rev   = sell * bl.sell_price * 1000
    lng_rev    = lng_prod * lng_price
    flare_cost = (bfg_flare * 0.07 + ldg_flare * 0.05 + cog_flare * 0.50)

    # ── 碳排 ──────────────────────────────────────────────
    co2_purchase = purchase * CO2_PER_KWH_PURCHASE
    co2_flare = (bfg_flare * CO2_PER_M3_BFG_FLARE +
                 cog_flare * CO2_PER_M3_COG_FLARE +
                 ldg_flare * CO2_PER_M3_LDG_FLARE)

    return {
        "bfg_avail":     _s(bfg_avail),
        "cog_avail":     _s(cog_avail),
        "ldg_avail":     _s(ldg_avail),
        "bfg_to_power":  _s(bfg_to_power_m3),
        "bfg_flare":     _s(bfg_flare),
        "bfg_storage":   _s(bfg_to_storage),
        "cog_to_lng":    _s(cog_to_lng),
        "cog_to_power":  _s(cog_to_power_m3),
        "cog_flare":     _s(cog_flare),
        "cog_storage":   _s(cog_to_storage),
        "ldg_to_power":  _s(ldg_to_power_m3),
        "ldg_flare":     _s(ldg_flare),
        "ldg_storage":   _s(ldg_to_storage),
        "p_gen_65":      _s(p_gen_65),
        "p_gen_80":      _s(p_gen_80),
        "purchase":      _s(purchase),
        "sell":          _s(sell),
        "power_demand":  _s(power_demand),
        "self_power":    _s(total_self),
        "lng_prod_t":    _s(lng_prod),
        "purchase_cost_wan": _s(purch_cost / 10000),
        "lng_revenue_wan":   _s(lng_rev / 10000),
        "flare_cost_wan":    _s(flare_cost / 10000),
        "co2_total":   _s(co2_purchase + co2_flare),
        "flare_rate_bfg":  _s(bfg_flare / bfg_gen if bfg_gen > 0 else 0, 4),
        "flare_rate_cog":  _s(cog_flare / cog_gen if cog_gen > 0 else 0, 4),
        "flare_rate_ldg":  _s(ldg_flare / ldg_gen if ldg_gen > 0 else 0, 4),
        "purchase_ratio":  _s(purchase / max(power_demand, 1), 4),
        "self_sufficiency":_s(total_self / max(power_demand, 1), 4),
    }


# ══════════════════════════════════════════════════════════════════
# 约束校验
# ══════════════════════════════════════════════════════════════════
def check_feasibility(scenario_name: str, bl: Baseline,
                      recalc: dict) -> dict:
    """
    判定场景可执行性。5 项检查:
      1. 煤气柜不超限
      2. 放散率不超上限
      3. 外购电不超上限
      4. LNG 合同满足
      5. 关键指标偏差不超 30%
    """
    failed = []
    risk_level = "low"

    # ── 1. 煤气柜 ────────────────────────────────────────
    for gas, tank_max, sto_val in [
        ("BFG", 300000, recalc["bfg_storage"]),
        ("COG", 5000,   recalc["cog_storage"]),
        ("LDG", 160000, recalc["ldg_storage"]),
    ]:
        if sto_val is None: continue
        if abs(sto_val) > tank_max * 0.95:
            failed.append({
                "constraint": f"{gas}_tank_overflow",
                "detail": f"{gas}柜存/取量 {sto_val:.0f} > 容量 {tank_max}",
            })
            risk_level = "high"

    # ── 2. 放散率 ────────────────────────────────────────
    for gas, fr_val, fr_max, flare_val in [
        ("BFG", recalc["flare_rate_bfg"], bl.flare_rate_bfg, recalc["bfg_flare"]),
        ("COG", recalc["flare_rate_cog"], bl.flare_rate_cog, recalc["cog_flare"]),
        ("LDG", recalc["flare_rate_ldg"], bl.flare_rate_ldg, recalc["ldg_flare"]),
    ]:
        fr_val_f = fr_val or 0
        if fr_val_f > fr_max:
            failed.append({
                "constraint": f"{gas}_flare_rate",
                "detail": (f"{gas}放散率 {fr_val_f*100:.1f}% > 上限{fr_max*100:.1f}% "
                           f"(放散量 {flare_val:,.0f} m³)"),
            })
            if fr_val_f > fr_max * 2:
                risk_level = "critical"
            else:
                risk_level = max(risk_level, "medium")

    # ── 3. 外购电 ──────────────────────────────────────
    purchase = recalc.get("purchase") or 0
    if purchase > bl.purchase_limit * 0.98:
        failed.append({
            "constraint": "purchase_limit",
            "detail": f"外购电 {purchase:,.0f} MWh 接近上限 {bl.purchase_limit:,.0f} MWh",
        })
        risk_level = max(risk_level, "medium")

    # ── 4. LNG合同 ──────────────────────────────────────
    lng_prod = recalc.get("lng_prod_t") or 0
    if lng_prod < bl.lng_contract_min:
        failed.append({
            "constraint": "lng_contract",
            "detail": f"LNG产量 {lng_prod:.0f} t < 合同最小量 {bl.lng_contract_min} t",
        })
        risk_level = max(risk_level, "high")

    # ── 5. 关键指标偏差 ──────────────────────────────────
    ss_opt = (bl.opt_gen_65 + bl.opt_gen_80 + bl.gen_trt_cdq) / max(bl.power_demand, 1)
    ss_new = recalc.get("self_sufficiency") or 0
    if ss_opt > 0 and abs(ss_new - ss_opt) > 0.3:
        failed.append({
            "constraint": "self_sufficiency_deviation",
            "detail": f"自供率从 {ss_opt*100:.1f}% 变为 {ss_new*100:.1f}% (偏差>30%)",
        })
        risk_level = max(risk_level, "medium")

    is_executable = len(failed) == 0

    if not failed and risk_level == "low":
        explanation = f"场景在扰动条件下所有约束均满足，方案可执行。"
    elif is_executable and risk_level != "low":
        explanation = f"场景约束均满足，但存在中等风险。"
    else:
        explanation = f"场景存在 {len(failed)} 项约束违规。"

    return {
        "scenario_name": scenario_name,
        "is_executable": is_executable,
        "failed_constraints": failed,
        "risk_level": risk_level,
        "explanation": explanation,
    }


# ══════════════════════════════════════════════════════════════════
# 主函数
# ══════════════════════════════════════════════════════════════════
def run_scenario_analysis(
    balance: dict,
    opt_result: dict,
    rule_pkg: dict,
) -> dict:
    """对全部 8 个场景运行压力测试。"""
    bl = Baseline(balance, opt_result, rule_pkg)
    results = []

    for scenario_name, params in SCENARIOS.items():
        recalc = recompute_balance(bl, params)

        kpi_changes = {
            "BFG_flare_delta":   _s((recalc["bfg_flare"] or 0) - (bl.opt_bfg_flare or 0)),
            "COG_flare_delta":   _s((recalc["cog_flare"] or 0) - (bl.opt_cog_flare or 0)),
            "purchase_delta":    _s((recalc["purchase"] or 0) - (bl.opt_purchase or 0)),
            "LNG_prod_delta":    _s((recalc["lng_prod_t"] or 0) - (bl.opt_cog_lng * LNG_YIELD_COG if bl.opt_cog_lng else 0)),
            "self_sufficiency_new": recalc.get("self_sufficiency"),
            "purchase_cost_wan": _s(recalc["purchase_cost_wan"]),
            "co2_total":         _s(recalc["co2_total"]),
        }

        check = check_feasibility(scenario_name, bl, recalc)
        check["kpi_changes"] = kpi_changes
        check["description"] = SCENARIOS[scenario_name]["description"]
        results.append(check)

    n_exec = sum(1 for r in results if r["is_executable"])
    n_total = len(results)
    executability_rate = round(n_exec / n_total, 2) if n_total > 0 else 0

    risks = {"low": 0, "medium": 0, "high": 0, "critical": 0}
    for r in results:
        lvl = r.get("risk_level", "low")
        if lvl in risks:
            risks[lvl] += 1

    summary = (
        f"{n_exec}/{n_total} 场景可执行 ({executability_rate*100:.0f}%)。"
        f" 风险分布: low={risks['low']} medium={risks['medium']} "
        f"high={risks['high']} critical={risks['critical']}"
    )

    return {
        "scenarios": results,
        "executability_rate": executability_rate,
        "executable_count": n_exec,
        "total_scenarios": n_total,
        "risk_distribution": risks,
        "summary": summary,
    }


# ══════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════
def main():
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                       errors="replace")

    parser = argparse.ArgumentParser(description="多场景可执行率压力测试")
    parser.add_argument("--month", required=True, help="目标月份 (YYYY-MM)")
    args = parser.parse_args()
    month = args.month

    balance  = _load_json(BALANCE_TMPL.format(month=month))
    opt      = _load_json(OPT_TMPL.format(month=month))
    rule_pkg = _load_json(RULE_PKG_TMPL.format(month=month))

    if not balance or not opt:
        print(f"错误: 找不到 {month} 的 balance_result 或 optimization_result")
        sys.exit(1)

    result = run_scenario_analysis(balance, opt, rule_pkg)

    out_path = OUTPUT_TMPL.format(month=month)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print("=" * 64)
    print(f"  Scenario Analysis -- 多场景压力测试")
    print(f"  目标月份: {month}")
    print("=" * 64)
    print()
    for r in result["scenarios"]:
        status = "PASS" if r["is_executable"] else "FAIL"
        sn = r["scenario_name"]
        rl = r["risk_level"]
        desc = r.get("description", "")
        print(f"  [{status}] {sn}  (risk: {rl})")
        print(f"    {desc}")
        kpi = r.get("kpi_changes", {})
        if kpi:
            for k in ["BFG_flare_delta", "purchase_delta", "LNG_prod_delta", "self_sufficiency_new"]:
                v = kpi.get(k)
                if v is not None and v != 0:
                    print(f"    {k} = {v}")
        if r["failed_constraints"]:
            for fc in r["failed_constraints"]:
                print(f"    ! {fc['constraint']}: {fc['detail'][:80]}")
        print()
    print(f"  可执行率: {result['executability_rate']*100:.0f}% "
          f"({result['executable_count']}/{result['total_scenarios']})")
    print(f"  风险分布: low={result['risk_distribution']['low']} "
          f"medium={result['risk_distribution']['medium']} "
          f"high={result['risk_distribution']['high']} "
          f"critical={result['risk_distribution']['critical']}")
    print()
    print(f"  输出: {out_path}")
    print("=" * 64)


if __name__ == "__main__":
    main()
