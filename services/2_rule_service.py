#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
2_rule_service.py
================
面向计划优化的规则包生成器。

将 maintenance_plan / price_contracts / equipment_boundaries 等数据源
转化为结构化的 rule_package，供优化模块直接使用。

用法：
    python energy_system/services/2_rule_service.py --month 2026-07
    python services/2_rule_service.py --month 2026-01

输出：
    data/demo/rule_package_2026-07.json

规则体系（与 rules.csv 对齐）：
    1.  冬季采暖月           → scenario_tag: winter
    2.  高炉检修月           → scenario_tag: blast_furnace_maintenance
    3.  转炉检修月           → scenario_tag: converter_maintenance
    4.  发电机组检修         → hard_constraints: 机组出力上限
    5.  高电价               → scenario_tag: high_power_price → objective_weights
    6.  LNG 收益高           → scenario_tag: high_lng_profit → objective_weights
    7.  放散控制             → hard_constraints + soft_penalties
    8.  计划偏离控制         → post_checks
"""

import argparse
import io
import json
import os
import sys
from typing import Any, Dict, List, Optional

import pandas as pd

# ══════════════════════════════════════════════════════════════════
# 路径配置
# ══════════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(BASE_DIR, "data", "demo")
OUTPUT_DIR = os.path.join(BASE_DIR, "data", "demo")
MAINTENANCE_PATH    = os.path.join(DEMO_DIR, "maintenance_plan.csv")
PRICE_PATH          = os.path.join(DEMO_DIR, "price_contracts.csv")
EQUIPMENT_PATH      = os.path.join(DEMO_DIR, "equipment_boundaries.csv")
PRODUCTION_PATH     = os.path.join(DEMO_DIR, "production_plan.csv")
RULES_PATH          = os.path.join(DEMO_DIR, "rules.csv")
OUTPUT_TEMPLATE     = os.path.join(OUTPUT_DIR, "output/rule_package_{month}.json")

# ══════════════════════════════════════════════════════════════════
# 阈值参数
# ══════════════════════════════════════════════════════════════════
WINTER_MONTHS          = {11, 12, 1, 2, 3}         # 采暖月
HIGH_POWER_PRICE_YUAN  = 0.65                       # 高电价阈值 (元/kWh)
STEAM_ADJUST_MIN       = 1.08                       # 蒸汽上调下限
STEAM_ADJUST_MAX       = 1.15                       # 蒸汽上调上限
BFG_REDUCTION_FACTOR   = 0.85                       # 高炉检修 BFG 发生下调系数
LDG_REDUCTION_FACTOR   = 0.92                       # 转炉检修 LDG 回收下调系数
FLARE_RATE_BFG_MAX     = 0.02                       # BFG 放散率上限
FLARE_RATE_LDG_MAX     = 0.03                       # LDG 放散率上限
FLARE_RATE_COG_MAX     = 0.005                      # COG 放散率上限（COG 原则上不放散）
MIN_MAINTENANCE_DAYS   = 3                          # 触发检修场景的最小天数
PLAN_DEVIATION_MAX     = 0.20                       # 计划偏离超过此值需人工确认

# COG→LNG vs COG→发电 经济性对比参数
COG_CALORIFIC         = 16321.0                    # kJ/m³
POWER_EFFICIENCY      = 0.318                      # 综合发电效率
KWH_PER_COG = COG_CALORIFIC * POWER_EFFICIENCY / 3600.0  # ≈ 1.44 kWh/m³ COG
LNG_YIELD_COG = 0.65                               # t LNG / 万 m³ COG → 即 0.65 kg/m³? 
# 实际：1万m³ COG ≈ 热值 163210 MJ, LNG热值 ~50 MJ/kg → 理论产率 ~3.26 t/万m³
# 工艺效率 ~65% → 约 2.1 t/万m³ = 0.00021 t/m³
LNG_YIELD_PER_M3_COG = 0.00021                     # t LNG / m³ COG


# ══════════════════════════════════════════════════════════════════
# 数据加载辅助函数
# ══════════════════════════════════════════════════════════════════
def _load_csv(path: str) -> pd.DataFrame:
    """安全加载 CSV，文件不存在返回空 DataFrame。"""
    if not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, encoding="utf-8-sig", dtype=str)


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def _to_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


# ══════════════════════════════════════════════════════════════════
# 规则 1：冬季采暖月
# ══════════════════════════════════════════════════════════════════
def _rule_winter(month_str: str, context: dict, pkg: dict):
    """
    如果月份为 11,12,1,2,3 → 触发 winter。
    item_adjustments：蒸汽/热量/锅炉相关指标需求上调。
    上调幅度根据月份不同（深冬 12-2 更高，初冬/初春 11/3 稍低）。
    """
    mo = int(month_str.split("-")[1])
    if mo not in WINTER_MONTHS:
        return

    pkg["scenario_tags"].append("winter")

    # 深冬 vs 边缘
    if mo in (12, 1):
        factor = 1.12   # +12%
    elif mo == 2:
        factor = 1.15   # +15% (最冷月)
    else:
        factor = 1.08   # +8% (11月、3月)

    # 蒸汽/热量相关指标
    steam_items = [
        ("heat_total_recovery", "蒸汽总回收", "GJ/天"),
        ("heat_total_consumption", "蒸汽总消耗", "GJ/天"),
        ("heat_CDQ_recovery", "干熄焦蒸汽回收", "GJ/天"),
        ("heat_BOF_recovery", "转炉汽化冷却蒸汽", "GJ/天"),
        ("heat_sinter_WHR", "烧结余热蒸汽", "GJ/天"),
        ("heat_fixed_domestic", "生活采暖固定用汽", "GJ/天"),
        ("steam_boiler_output", "锅炉产汽量", "t/天"),
        ("boiler_fuel_BFG", "锅炉补燃BFG", "万m³/月"),
    ]

    for item_id, item_name, unit in steam_items:
        pkg["item_adjustments"][item_id] = {
            "item_name": item_name,
            "factor": round(factor, 4),
            "unit": unit,
            "reason": f"冬季采暖月 (月份={mo})，上调 {factor*100-100:.0f}%",
        }

    pkg["explanations"].append(
        f"[winter] 月份 {month_str} 属于采暖月 ({mo}月)，"
        f"蒸汽/热量相关指标基准上调 {factor*100-100:.0f}%，"
        f"共调整 {len(steam_items)} 项。"
    )


# ══════════════════════════════════════════════════════════════════
# 规则 2：高炉检修月
# ══════════════════════════════════════════════════════════════════
def _rule_blast_furnace_mtce(maintenance: pd.DataFrame, pkg: dict):
    """
    如果 maintenance_plan 中存在 equipment_type='高炉' 且 days >= 3。
    BFG 发生指标下调，BFG 可用量下降。
    """
    if maintenance.empty or "equipment_type" not in maintenance.columns:
        return

    bf_rows = maintenance[
        (maintenance["equipment_type"].str.contains("高炉", na=False)) &
        (maintenance["days"].apply(_to_int) >= MIN_MAINTENANCE_DAYS)
    ]
    if bf_rows.empty:
        return

    pkg["scenario_tags"].append("blast_furnace_maintenance")

    for _, row in bf_rows.iterrows():
        eq_name = row.get("equipment_name", "未知高炉")
        eq_days = _to_int(row.get("days", 0))
        avail   = _to_float(row.get("availability", 0.85))
        desc    = row.get("description", "")

        pkg["hard_constraints"].append({
            "constraint_id": f"bf_mtce_{row.get('equipment_id','?')}",
            "type": "upper_bound",
            "variable": "BFG_gen_available_ratio",
            "value": round(avail, 2),
            "unit": "ratio",
            "reason": f"{eq_name} 检修 {eq_days}天，BFG可用率={avail}",
            "source": desc,
        })

    # item_adjustments: BFG 发生指标下调
    bfg_items = [
        ("gas_gen_bfg", "BFG 发生量", "m³/天"),
        ("gas_blast_bfg", "高炉自用BFG(热风炉)", "m³/天"),
        ("elec_bf", "高炉电耗", "kWh/天"),
    ]
    for item_id, item_name, unit in bfg_items:
        pkg["item_adjustments"][item_id] = {
            "item_name": item_name,
            "factor": round(BFG_REDUCTION_FACTOR, 4),
            "unit": unit,
            "reason": f"高炉检修，BFG相关指标下调至 {BFG_REDUCTION_FACTOR*100:.0f}%",
        }

    pkg["explanations"].append(
        f"[blast_furnace_maintenance] 高炉检修 {len(bf_rows)} 台次，"
        f"BFG发生及相关指标下调至 {BFG_REDUCTION_FACTOR*100:.0f}%，"
        f"共调整 {len(bfg_items)} 项 + {len(bf_rows)} 个硬约束。"
    )


# ══════════════════════════════════════════════════════════════════
# 规则 3：转炉检修月
# ══════════════════════════════════════════════════════════════════
def _rule_converter_mtce(maintenance: pd.DataFrame, pkg: dict):
    """
    如果 maintenance_plan 中存在 equipment_type='转炉' 且 days >= 3。
    LDG 回收指标下调。
    """
    if maintenance.empty or "equipment_type" not in maintenance.columns:
        return

    cv_rows = maintenance[
        (maintenance["equipment_type"].str.contains("转炉", na=False)) &
        (maintenance["days"].apply(_to_int) >= MIN_MAINTENANCE_DAYS)
    ]
    if cv_rows.empty:
        return

    pkg["scenario_tags"].append("converter_maintenance")

    ldg_items = [
        ("gas_gen_ldg", "LDG 回收量", "m³/天"),
        ("gas_to_power_ldg", "LDG发电用气", "m³/天"),
        ("gas_flare_ldg", "LDG放散", "m³/天"),
    ]
    for item_id, item_name, unit in ldg_items:
        pkg["item_adjustments"][item_id] = {
            "item_name": item_name,
            "factor": round(LDG_REDUCTION_FACTOR, 4),
            "unit": unit,
            "reason": f"转炉检修，LDG回收指标下调至 {LDG_REDUCTION_FACTOR*100:.0f}%",
        }

    pkg["explanations"].append(
        f"[converter_maintenance] 转炉检修，"
        f"LDG回收及相关指标下调至 {LDG_REDUCTION_FACTOR*100:.0f}%，"
        f"共调整 {len(ldg_items)} 项。"
    )


# ══════════════════════════════════════════════════════════════════
# 规则 4：发电机组检修
# ══════════════════════════════════════════════════════════════════
def _rule_power_unit_mtce(maintenance: pd.DataFrame,
                          equipment: pd.DataFrame, pkg: dict):
    """
    如果 65MW 或 80MW 机组检修 → hard_constraints 限制出力。
    """
    if maintenance.empty:
        return

    power_kw = ["65MW", "80MW", "65mw", "80mw"]
    pattern = "|".join(power_kw)
    mt_mask = maintenance["equipment_name"].str.contains(pattern, na=False, case=False)
    pu_rows = maintenance[mt_mask]
    if pu_rows.empty:
        return

    pkg["scenario_tags"].append("power_unit_maintenance")

    for _, row in pu_rows.iterrows():
        eq_name = row.get("equipment_name", "")
        eq_days = _to_int(row.get("days", 0))
        avail   = _to_float(row.get("availability", 0.5))
        desc    = row.get("description", "")

        # 从 equipment_boundaries 查额定容量
        eq_match = equipment[
            equipment["equipment_name"].str.contains(eq_name[:4], na=False)
        ] if not equipment.empty else pd.DataFrame()

        rated_cap = 65.0
        if "80" in eq_name:
            rated_cap = 80.0
        elif "65" in eq_name:
            rated_cap = 65.0

        # 查 CSV 中的上限
        if not eq_match.empty:
            rated_cap = _to_float(eq_match.iloc[0].get("upper_bound", rated_cap), rated_cap)

        reduced_cap = rated_cap * avail
        var_name = f"gen_{'65mw' if '65' in eq_name else '80mw'}_output" if (
            "65" in eq_name or "80" in eq_name
        ) else f"gen_{eq_name.replace(' ','_')}_output"

        pkg["hard_constraints"].append({
            "constraint_id": f"pu_mtce_{row.get('equipment_id','?')}",
            "type": "upper_bound",
            "variable": var_name,
            "value": round(reduced_cap, 1),
            "unit": "MW",
            "reason": f"{eq_name} 检修 {eq_days}天，可用率={avail}，"
                      f"出力上限从 {rated_cap}MW 降至 {reduced_cap}MW",
            "source": desc,
        })

    pkg["explanations"].append(
        f"[power_unit_maintenance] {len(pu_rows)} 台机组检修，"
        f"已添加硬约束限制出力。"
    )


# ══════════════════════════════════════════════════════════════════
# 价格提取辅助（兼容 dict 和 CSV 两种格式）
# ══════════════════════════════════════════════════════════════════
def _get_price(prices: pd.DataFrame, key_csv_cn: str, key_dict: str, default: float = 0.0) -> float:
    """
    从价格 DataFrame 中提取指定价格，兼容两种格式：
    1. Dict 格式：列名为 elec_purchase_price / lng_price 等
    2. CSV 格式：列 price_type (中文) + value
    """
    if prices.empty:
        return default
    # Dict 格式：列名就是 key
    if key_dict in prices.columns:
        return _to_float(prices.iloc[0][key_dict], default)
    # CSV 格式：price_type 列 + value 列
    if "price_type" in prices.columns and "value" in prices.columns:
        rows = prices[prices["price_type"] == key_csv_cn]
        if not rows.empty:
            return _to_float(rows.iloc[0]["value"], default)
    return default


# ══════════════════════════════════════════════════════════════════
# 规则 5：高电价
# ══════════════════════════════════════════════════════════════════
def _rule_high_power_price(prices: pd.DataFrame, pkg: dict):
    """
    如果外购电价高于阈值 (0.65 元/kWh) → 触发 high_power_price。
    objective_weights: 提高外购电成本权重、提高煤气发电优先级。
    """
    ep = _get_price(prices, "外购电价", "elec_purchase_price", 0.55)
    if ep <= HIGH_POWER_PRICE_YUAN:
        return

    pkg["scenario_tags"].append("high_power_price")

    # 权重乘数：超阈值越多，权重越高
    excess = (ep - HIGH_POWER_PRICE_YUAN) / HIGH_POWER_PRICE_YUAN
    weight_factor = min(round(1.0 + excess * 3, 2), 3.0)

    pkg["objective_weights"]["purchase_power_cost"] = weight_factor
    pkg["objective_weights"]["gas_to_power_priority"] = round(1.0 + excess * 2, 2)
    pkg["objective_weights"]["_comment_power"] = (
        f"外购电价 {ep:.4f} 元/kWh > 阈值 {HIGH_POWER_PRICE_YUAN}，"
        f"外购电成本权重 ×{weight_factor}，煤气发电优先级提高"
    )

    pkg["explanations"].append(
        f"[high_power_price] 当月外购电价 {ep:.4f} 元/kWh > "
        f"阈值 {HIGH_POWER_PRICE_YUAN} 元/kWh，提高自发电激励。"
    )


# ══════════════════════════════════════════════════════════════════
# 规则 6：LNG 收益高
# ══════════════════════════════════════════════════════════════════
def _rule_high_lng_profit(prices: pd.DataFrame, pkg: dict):
    """
    如果 COG→LNG 收益 > COG→发电收益 → 触发 high_lng_profit。
    COG→发电 等效价值 = KWH_PER_COG × 外购电价 (替代收益)
    COG→LNG 收益   = LNG_YIELD_PER_M3_COG × LNG外售价 - 制取成本
    """
    ep        = _get_price(prices, "外购电价", "elec_purchase_price", 0.55)
    lng_price = _get_price(prices, "LNG价格", "lng_price", 4200.0)
    # LNG 制取成本：有则取，无则默认 0.7 元/m³ COG
    lng_cost  = _get_price(prices, "LNG制取成本", "lng_production_cost", 0.7)

    # COG→发电 等效价值 (元/m³ COG)
    cog_power_value = KWH_PER_COG * ep

    # COG→LNG 收益 (元/m³ COG)
    # LNG制取成本以元/m³COG计，LNG外售以元/t计
    cog_lng_revenue = LNG_YIELD_PER_M3_COG * lng_price
    cog_lng_profit  = cog_lng_revenue - lng_cost

    if cog_lng_profit <= cog_power_value:
        return

    pkg["scenario_tags"].append("high_lng_profit")
    profit_ratio = round(cog_lng_profit / max(cog_power_value, 0.01), 2)

    # 提高 LNG 收益权重
    pkg["objective_weights"]["lng_revenue"] = round(1.0 + (profit_ratio - 1) * 2, 2)

    # soft_penalties: 提高 COG→LNG 优先级
    pkg["soft_penalties"].append({
        "penalty_id": "cog_to_lng_priority",
        "type": "priority",
        "item": "gas_lng_cog",
        "penalty": round(-50 * (profit_ratio - 1), 0),  # 负值=鼓励
        "reason": f"COG→LNG 收益 {cog_lng_profit:.4f} > "
                  f"COG→发电 {cog_power_value:.4f} (元/m³COG)，比率 {profit_ratio}x",
    })

    pkg["objective_weights"]["_comment_lng"] = (
        f"COG→LNG 收益 {cog_lng_profit:.4f} > COG→发电 {cog_power_value:.4f} 元/m³COG "
        f"(×{profit_ratio})，LNG收益权重 ×{pkg['objective_weights']['lng_revenue']}"
    )

    pkg["explanations"].append(
        f"[high_lng_profit] COG→LNG 经济性 (收益 {cog_lng_profit:.4f} 元/m³COG) "
        f"优于 COG→发电 (等效 {cog_power_value:.4f} 元/m³COG)，"
        f"提高 COG 送 LNG 优先级。"
    )


# ══════════════════════════════════════════════════════════════════
# 规则 7：放散控制
# ══════════════════════════════════════════════════════════════════
def _rule_flare_control(equipment: pd.DataFrame, pkg: dict):
    """硬约束：放散率上限。软惩罚：放散惩罚权重。"""
    # 硬约束
    flare_constraints = [
        ("flare_bfg_rate", FLARE_RATE_BFG_MAX, "",
         f"BFG放散率上限 {FLARE_RATE_BFG_MAX*100:.1f}%"),
        ("flare_cog_rate", FLARE_RATE_COG_MAX, "",
         f"COG放散率上限 {FLARE_RATE_COG_MAX*100:.1f}% (原则上不放散)"),
        ("flare_ldg_rate", FLARE_RATE_LDG_MAX, "",
         f"LDG放散率上限 {FLARE_RATE_LDG_MAX*100:.1f}%"),
    ]

    # 从 equipment_boundaries 读取放散容量上限
    for var_name, rate_max, _, reason in flare_constraints:
        pkg["hard_constraints"].append({
            "constraint_id": f"flare_{var_name}",
            "type": "upper_bound",
            "variable": var_name,
            "value": rate_max,
            "unit": "ratio",
            "reason": reason,
        })

    # 软惩罚
    pkg["soft_penalties"].append({
        "penalty_id": "flare_penalty_bfg",
        "type": "cost",
        "item": "gas_flare_bfg",
        "penalty": 0.07,          # 元/m³
        "unit": "yuan/m³",
        "reason": "BFG放散环境+碳惩罚",
    })
    pkg["soft_penalties"].append({
        "penalty_id": "flare_penalty_ldg",
        "type": "cost",
        "item": "gas_flare_ldg",
        "penalty": 0.05,
        "unit": "yuan/m³",
        "reason": "LDG放散环境惩罚",
    })
    pkg["soft_penalties"].append({
        "penalty_id": "flare_penalty_cog",
        "type": "cost",
        "item": "gas_flare_cog",
        "penalty": 0.50,
        "unit": "yuan/m³",
        "reason": "COG放散严重惩罚 (高价值煤气)",
    })

    pkg["explanations"].append(
        "[flare_control] 已添加 BFG/COG/LDG 放散率上限硬约束和放散惩罚。"
    )


# ══════════════════════════════════════════════════════════════════
# 规则 8：计划偏离控制
# ══════════════════════════════════════════════════════════════════
def _rule_plan_deviation(pkg: dict):
    """post_checks：如果建议值偏离历史基准或原计划 >20%，需人工确认。"""
    check_items = [
        ("gas_gen_bfg",     "BFG发生量"),
        ("gas_gen_cog",     "COG发生量"),
        ("gas_gen_ldg",     "LDG回收量"),
        ("elec_gen_total",  "自发电量"),
        ("elec_purchase",   "外购电量"),
        ("lng_production",  "LNG产量"),
        ("BFG_to_gen",      "BFG送发电"),
        ("COG_to_LNG",      "COG送LNG"),
    ]
    for item_id, item_name in check_items:
        pkg["post_checks"].append({
            "check_id": f"deviation_{item_id}",
            "type": "deviation_alert",
            "threshold": PLAN_DEVIATION_MAX,
            "item_id": item_id,
            "item_name": item_name,
            "action": "warn_if_exceeded",
            "message": (
                f"{item_name}({item_id}) 优化结果偏离历史基准或企业原计划 "
                f"超过 {PLAN_DEVIATION_MAX*100:.0f}%，建议人工确认。"
            ),
        })

    pkg["explanations"].append(
        f"[plan_deviation] 已添加 {len(check_items)} 项计划偏离校验 "
        f"(阈值 {PLAN_DEVIATION_MAX*100:.0f}%)，输出时自动触发人工确认。"
    )


# ══════════════════════════════════════════════════════════════════
# 主入口：build_rule_package
# ══════════════════════════════════════════════════════════════════
def build_rule_package(plan_context: dict) -> dict:
    """
    根据 plan_context 生成结构化规则包。

    参数
    ----
    plan_context : dict
        {
            "month": "2026-07",
            "production_plan": {...},      # 可选
            "maintenance_plan": [...],     # 可选，列表格式
            "prices": {...},               # 可选
            "equipment_status": {...}      # 可选
        }

    返回
    ----
    rule_package : dict
        {
            "scenario_tags":      [],
            "hard_constraints":   [],
            "soft_penalties":     [],
            "objective_weights":  {},
            "item_adjustments":   {},
            "post_checks":        [],
            "explanations":       []
        }
    """
    month_str = plan_context.get("month", "2026-01")

    pkg = {
        "scenario_tags":      [],
        "hard_constraints":   [],
        "soft_penalties":     [],
        "objective_weights":  {},
        "item_adjustments":   {},
        "post_checks":        [],
        "explanations":       [],
    }

    # 解析 maintenance_plan
    # plan_context 可能直接传了 list[dict] 或 pd.DataFrame
    maint = plan_context.get("maintenance_plan", None)
    if maint is None or (isinstance(maint, list) and len(maint) == 0):
        maintenance_df = pd.DataFrame()
    elif isinstance(maint, pd.DataFrame):
        maintenance_df = maint.copy()
    elif isinstance(maint, list):
        maintenance_df = pd.DataFrame(maint)
    else:
        maintenance_df = pd.DataFrame()

    # 解析 prices
    prices = plan_context.get("prices", None)
    if prices is None or (isinstance(prices, list) and len(prices) == 0):
        prices_df = pd.DataFrame()
    elif isinstance(prices, pd.DataFrame):
        prices_df = prices.copy()
    elif isinstance(prices, list):
        prices_df = pd.DataFrame(prices)
    elif isinstance(prices, dict):
        # 字典转单行 DataFrame
        prices_df = pd.DataFrame([prices])
    else:
        prices_df = pd.DataFrame()

    # 解析 equipment_status / equipment_boundaries
    equip = plan_context.get("equipment_status", None)
    if equip is None or (isinstance(equip, list) and len(equip) == 0):
        equipment_df = pd.DataFrame()
    elif isinstance(equip, pd.DataFrame):
        equipment_df = equip.copy()
    elif isinstance(equip, list):
        equipment_df = pd.DataFrame(equip)
    else:
        equipment_df = pd.DataFrame()

    # ── 按顺序执行 8 条规则 ──────────────────────────────────
    _rule_winter(month_str, plan_context, pkg)
    _rule_blast_furnace_mtce(maintenance_df, pkg)
    _rule_converter_mtce(maintenance_df, pkg)
    _rule_power_unit_mtce(maintenance_df, equipment_df, pkg)
    _rule_high_power_price(prices_df, pkg)
    _rule_high_lng_profit(prices_df, pkg)
    _rule_flare_control(equipment_df, pkg)
    _rule_plan_deviation(pkg)

    # ── 默认 objective_weights（未被覆盖的保持默认） ─────────
    defaults = {
        "purchase_power_cost":   1.0,
        "lng_revenue":           1.0,
        "flare_penalty":         1.0,
        "gas_to_power_priority": 1.0,
        "carbon_cost":           1.0,
    }
    for k, v in defaults.items():
        if k not in pkg["objective_weights"]:
            pkg["objective_weights"][k] = v

    # ── 去重 scenario_tags ───────────────────────────────────
    pkg["scenario_tags"] = list(dict.fromkeys(pkg["scenario_tags"]))

    return pkg


# ══════════════════════════════════════════════════════════════════
# 命令行入口：从 CSV 加载数据构建 plan_context
# ══════════════════════════════════════════════════════════════════
def _load_context_from_csv(month_str: str) -> dict:
    """从 data/demo/*.csv 加载数据，组装 plan_context。"""
    # 加载当月检修计划
    maint_df = _load_csv(MAINTENANCE_PATH)
    if not maint_df.empty and "month" in maint_df.columns:
        maint_df = maint_df[maint_df["month"] == month_str]

    # 加载当月价格
    price_df = _load_csv(PRICE_PATH)
    if not price_df.empty and "month" in price_df.columns:
        price_df = price_df[price_df["month"] == month_str]

    # 加载设备边界
    equip_df = _load_csv(EQUIPMENT_PATH)

    # 加载生产计划（当月）
    prod_df = _load_csv(PRODUCTION_PATH)
    prod_plan = {}
    if not prod_df.empty and "month" in prod_df.columns:
        prod_month = prod_df[prod_df["month"] == month_str]
        for _, row in prod_month.iterrows():
            pn = row.get("product_name", "")
            po = _to_float(row.get("planned_output", 0))
            prod_plan[pn] = {
                "planned_output": po,
                "unit": row.get("unit", "t/天"),
            }

    return {
        "month": month_str,
        "production_plan": prod_plan,
        "maintenance_plan": maint_df,
        "prices": price_df,
        "equipment_status": equip_df,
    }


def main():
    # 解决 Windows 控制台编码
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                       errors="replace")

    parser = argparse.ArgumentParser(
        description="面向计划优化的规则包生成器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python services/2_rule_service.py --month 2026-07\n"
            "  python services/2_rule_service.py --month 2026-01\n"
        ),
    )
    parser.add_argument("--month", required=True, help="目标月份 (YYYY-MM)")
    parser.add_argument("--output", default=None,
                        help="输出 JSON 路径 (默认 data/demo/rule_package_YYYY-MM.json)")
    args = parser.parse_args()

    month_str = args.month

    # 加载数据 → 构建 plan_context
    context = _load_context_from_csv(month_str)

    # 生成规则包
    pkg = build_rule_package(context)

    # 输出路径
    output_path = args.output or OUTPUT_TEMPLATE.format(month=month_str)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(pkg, f, ensure_ascii=False, indent=2)

    # ── 控制台摘要 ───────────────────────────────────────────
    print("=" * 64)
    print(f"  Rule Service - 规则包生成完毕")
    print(f"  目标月份: {month_str}")
    print("=" * 64)
    print()
    print(f"  场景标签 ({len(pkg['scenario_tags'])}):")
    for tag in pkg["scenario_tags"]:
        print(f"    [+] {tag}")
    print()
    print(f"  硬约束 ({len(pkg['hard_constraints'])}):")
    for hc in pkg["hard_constraints"]:
        print(f"    [{hc['constraint_id']}] {hc['variable']} <= {hc['value']} "
              f"({hc.get('reason','')[:50]})")
    print()
    print(f"  软惩罚 ({len(pkg['soft_penalties'])}):")
    for sp in pkg["soft_penalties"]:
        print(f"    [{sp['penalty_id']}] {sp.get('item','')} penalty={sp['penalty']}")
    print()
    print(f"  目标权重:")
    for k, v in pkg["objective_weights"].items():
        if not k.startswith("_"):
            print(f"    {k:<30} = {v}")
    print()
    print(f"  item_adjustments ({len(pkg['item_adjustments'])}):")
    for item_id, adj in pkg["item_adjustments"].items():
        print(f"    {item_id:<28} x{adj['factor']:.2f}  ({adj['reason'][:40]})")
    print()
    print(f"  post_checks ({len(pkg['post_checks'])}):")
    for pc in pkg["post_checks"]:
        print(f"    [{pc['check_id']}] {pc['item_name']} @ {pc['threshold']*100:.0f}%")
    print()
    print(f"  说明 ({len(pkg['explanations'])}):")
    for e in pkg["explanations"]:
        print(f"    - {e[:90]}")
    print()
    print(f"  输出: {output_path}")
    print("=" * 64)


if __name__ == "__main__":
    main()
