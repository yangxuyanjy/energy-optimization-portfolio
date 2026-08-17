#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
3_quantity_engine.py  (v2 — 指标→月量换算引擎)
================================================
新定位：把 baseline_service 输出的预算指标（base_indicator）与
production_plan.csv 的月计划产量结合，生成月计划量。

核心公式：
    monthly_quantity = base_indicator × planned_month_output

其中 base_indicator 是预算指标（m3/t, kWh/t 等），
planned_month_output 来自 production_plan.csv（已 = daily × days）。

不要再 × plan_days，production_plan 已提供月量口径。

用法：
    python energy_system/services/3_quantity_engine.py --month 2026-07

输出：
    data/demo/monthly_quantities_{month}.csv
"""

import argparse
import io
import json
import math
import os
import sys
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# ══════════════════════════════════════════════════════════════════
# 路径配置
# ══════════════════════════════════════════════════════════════════
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR = os.path.join(BASE_DIR, "data", "demo")

PLAN_ITEMS_PATH      = os.path.join(DEMO_DIR, "plan_items.csv")
PRODUCTION_PATH      = os.path.join(DEMO_DIR, "production_plan.csv")

# baseline 读取优先级：新版指标输出 → 兼容输出
BASELINE_INDICATOR_TPL = os.path.join(DEMO_DIR, "output", "baseline_indicator_results_{month}.csv")
BASELINE_RESULTS_TPL   = os.path.join(DEMO_DIR, "output", "baseline_results_{month}.csv")

OUTPUT_TEMPLATE        = os.path.join(DEMO_DIR, "output/monthly_quantities_{month}.csv")

# ══════════════════════════════════════════════════════════════════
# Fallback 默认指标（仅 demo 用，企业上线需替换真实历史数据）
# ══════════════════════════════════════════════════════════════════
FALLBACK_INDICATORS: Dict[str, dict] = {
    # 煤气发生
    "gas_gen_bfg":       {"indicator": 1830.0, "indicator_unit": "m3/t铁",   "base_product": "铁水"},
    "gas_gen_cog":       {"indicator": 430.0,  "indicator_unit": "m3/t焦炭",  "base_product": "焦炭"},
    "gas_gen_ldg":       {"indicator": 150.0,  "indicator_unit": "m3/t钢",   "base_product": "粗钢"},
    # 煤气消耗
    "gas_blast_bfg":     {"indicator": 630.0,  "indicator_unit": "m3/t铁",   "base_product": "铁水"},
    "gas_blast_cog":     {"indicator": 20.0,   "indicator_unit": "m3/t铁",   "base_product": "铁水"},
    "gas_sinter_cog":    {"indicator": 3.8,    "indicator_unit": "m3/t烧结矿","base_product": "烧结矿"},
    "gas_rotary_bfg":    {"indicator": 80.0,   "indicator_unit": "m3/t球团矿","base_product": "球团矿"},
    "gas_rotary_cog":    {"indicator": 15.0,   "indicator_unit": "m3/t球团矿","base_product": "球团矿"},
    "gas_lime_bfg":      {"indicator": 260.0,  "indicator_unit": "m3/t石灰",  "base_product": "石灰"},
    "gas_lime_cog":      {"indicator": 160.0,  "indicator_unit": "m3/t石灰",  "base_product": "石灰"},
    "gas_lime_ldg":      {"indicator": 20.0,   "indicator_unit": "m3/t石灰",  "base_product": "石灰"},
    "gas_bof_cog":       {"indicator": 0.5,    "indicator_unit": "m3/t钢",   "base_product": "粗钢"},
    "gas_rolling_bfg":   {"indicator": 310.0,  "indicator_unit": "m3/t材",   "base_product": "轧材"},
    "gas_rolling_cog":   {"indicator": 5.0,    "indicator_unit": "m3/t材",   "base_product": "轧材"},
    "gas_rolling_ldg":   {"indicator": 25.0,   "indicator_unit": "m3/t材",   "base_product": "轧材"},
    # 电耗
    "elec_sinter":       {"indicator": 56.0,   "indicator_unit": "kWh/t烧结矿","base_product": "烧结矿"},
    "elec_bf":           {"indicator": 114.0,  "indicator_unit": "kWh/t铁",   "base_product": "铁水"},
    "elec_bof":          {"indicator": 43.0,   "indicator_unit": "kWh/t钢",   "base_product": "粗钢"},
    "elec_rolling":      {"indicator": 74.0,   "indicator_unit": "kWh/t材",   "base_product": "轧材"},
    "elec_coking":       {"indicator": 42.0,   "indicator_unit": "kWh/t焦炭",  "base_product": "焦炭"},
    "elec_aux":          {"indicator": 20.0,   "indicator_unit": "kWh/t总产量","base_product": "总"},
}

# quantity_unit 映射（从 plan_items 拿不到时用 fallback 推断）
DEFAULT_QUANTITY_UNITS = {
    "m3/t铁": "m3/月", "m3/t焦炭": "m3/月", "m3/t钢": "m3/月",
    "m3/t烧结矿": "m3/月", "m3/t球团矿": "m3/月", "m3/t石灰": "m3/月",
    "m3/t材": "m3/月",
    "kWh/t烧结矿": "kWh/月", "kWh/t铁": "kWh/月", "kWh/t钢": "kWh/月",
    "kWh/t材": "kWh/月", "kWh/t焦炭": "kWh/月", "kWh/t总产量": "kWh/月",
}

# 产品名别名映射
PRODUCT_ALIASES = {
    "铁水":   "铁水",   "粗钢":   "粗钢",   "焦炭":   "焦炭",
    "烧结矿": "烧结矿", "球团矿": "球团矿", "石灰":   "石灰",
    "轧材":   "轧材",   "总":     "总",
}

# production 条目 → product_name 映射
PRODUCTION_ITEM_PRODUCT = {
    "mat_hm":     "铁水",
    "mat_steel":  "粗钢",
    "mat_coke":   "焦炭",
    "mat_sinter": "烧结矿",
    "mat_ball":   "球团矿",
    "mat_lime":   "石灰",
    "mat_rolled": "轧材",
}


# ══════════════════════════════════════════════════════════════════
# 工具函数
# ══════════════════════════════════════════════════════════════════
def _s(v):
    """安全数值：NaN/Inf/None → None，否则保留 2 位小数。"""
    if v is None:
        return None
    try:
        fv = float(v)
        if math.isnan(fv) or math.isinf(fv):
            return None
        return round(fv, 2)
    except (ValueError, TypeError):
        return None


def _load_csv(path: str) -> pd.DataFrame:
    """安全加载 CSV。"""
    if not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, encoding="utf-8-sig", dtype=str)


def _load_baseline(month: str,
                   baseline_path: Optional[str] = None,
                   compat_baseline_path: Optional[str] = None) -> Tuple[pd.DataFrame, str]:
    """
    按优先级加载 baseline 输出。
    返回 (DataFrame, source_description)。

    优先级：
      1. 显式指定 baseline_path
      2. 显式指定 compat_baseline_path
      3. 默认新版指标输出
      4. 默认兼容输出
    """
    if baseline_path:
        df = _load_csv(baseline_path)
        if not df.empty:
            return df, "baseline_indicator_results(custom)"

    if compat_baseline_path:
        df = _load_csv(compat_baseline_path)
        if not df.empty:
            return df, "baseline_results(custom)"

    # 1) 新版指标输出
    path1 = BASELINE_INDICATOR_TPL.format(month=month)
    if os.path.exists(path1):
        return _load_csv(path1), "baseline_indicator_results"

    # 2) 兼容输出
    path2 = BASELINE_RESULTS_TPL.format(month=month)
    if os.path.exists(path2):
        return _load_csv(path2), "baseline_results"

    return pd.DataFrame(), "none"


def _extract_base_indicator(row: pd.Series, source: str) -> Optional[float]:
    """
    从 baseline 行提取 base_indicator 值。
    新版用 base_indicator 列，兼容版用 base_value 列。
    """
    # 优先新版列名
    for col in ["base_indicator", "base_value"]:
        v = row.get(col, "")
        if v not in (None, "", np.nan):
            try:
                fv = float(v)
                if not math.isnan(fv):
                    return fv
            except (ValueError, TypeError):
                pass
    return None


# ══════════════════════════════════════════════════════════════════
# 产品产量查找
# ══════════════════════════════════════════════════════════════════
def _build_production_lookup(prod_df: pd.DataFrame, month_str: str) -> Dict[str, dict]:
    """
    从 production_plan.csv 提取当月各产品产量数据。
    返回: { product_name: { "planned_month": ..., "daily": ..., "days": ... } }
    """
    prod_month = prod_df[prod_df["month"] == month_str]
    lookup = {}

    # 新字段名优先，旧字段兼容
    planned_col = "planned_month_output"
    if planned_col not in prod_df.columns:
        planned_col = "planned_output"  # 旧字段

    days_col = "plan_days"
    daily_planned_col = "planned_daily_output"

    for _, row in prod_month.iterrows():
        pn = str(row.get("product_name", "") or "").strip()
        if not pn:
            continue
        pm = float(row.get(planned_col, 0))
        days = int(float(row.get(days_col, 30)))
        daily = float(row.get(daily_planned_col, 0)) if daily_planned_col in prod_df.columns else (pm / days if days > 0 else 0)
        lookup[pn] = {
            "planned_month": pm,
            "daily": daily,
            "days": days,
        }
    return lookup


# ══════════════════════════════════════════════════════════════════
# 计算单个条目的月量
# ══════════════════════════════════════════════════════════════════
def _compute_item_quantity(
    item_id: str,
    item_meta: dict,
    base_indicator: Optional[float],
    prod_lookup: Dict[str, dict],
    plan_days: int,
    baseline_source: str,
    confidence_level: str,
) -> dict:
    """
    对单个计划条目计算月计划量。

    计算逻辑：
      - intensity:  monthly_quantity = base_indicator × planned_month_output
      - production: 直接从 production_plan 取 planned_month_output
      - dispatch:   不计算，标记 dispatch_to_optimize
      - fixed:      有值则用，无值标记 missing
    """
    value_type   = str(item_meta.get("value_type", "") or "")
    item_role    = str(item_meta.get("item_role", "") or "")
    item_name    = str(item_meta.get("item_name", "") or "")
    media        = str(item_meta.get("media", "") or "")
    process      = str(item_meta.get("process", "") or "")
    category     = str(item_meta.get("category", "") or "")
    base_product = str(item_meta.get("base_product", "") or "")
    indicator_unit = str(item_meta.get("indicator_unit", "") or "")
    quantity_unit  = str(item_meta.get("quantity_unit", "") or "")
    balance_role = str(item_meta.get("balance_role", "") or "")

    # 基本模板
    row = {
        "month":             "",
        "item_id":           item_id,
        "item_name":         item_name,
        "media":             media,
        "process":           process,
        "category":          category,
        "base_product":      base_product,
        "indicator_unit":    indicator_unit,
        "quantity_unit":     quantity_unit,
        "value_type":        value_type,
        "item_role":         item_role,
        "balance_role":      balance_role,
        "base_indicator":    _s(base_indicator),
        "planned_month_output": None,
        "output_unit":       quantity_unit,
        "monthly_quantity":  None,
        "daily_quantity":    None,
        "calculation_method":"",
        "calculation_formula":"",
        "data_source":       "",
        "confidence_level":  confidence_level,
        "warning":           "",
    }

    # 补齐 quantity_unit（如果 CSV 中没有）
    if not quantity_unit and indicator_unit:
        for iu, qu in DEFAULT_QUANTITY_UNITS.items():
            if iu in indicator_unit or indicator_unit in iu:
                row["quantity_unit"] = qu
                row["output_unit"] = qu
                break

    vt_lower  = value_type.lower()
    role_lower = item_role.lower()

    # ── A. 生产计划条目 ─────────────────────────────────
    if role_lower == "production":
        prod_name = PRODUCTION_ITEM_PRODUCT.get(item_id, base_product or item_name)
        prod = prod_lookup.get(prod_name, {})
        pmo = prod.get("planned_month")
        days = prod.get("days", plan_days)
        daily = prod.get("daily")

        if pmo is not None and pmo > 0:
            row["planned_month_output"] = _s(pmo)
            row["monthly_quantity"]      = _s(pmo)
            row["daily_quantity"]        = _s(daily) if daily else _s(pmo / days)
            row["output_unit"]           = "t/月"
            row["quantity_unit"]         = "t/月"
            row["calculation_method"]    = "given_production"
            row["calculation_formula"]   = f"生产计划: {prod_name}={pmo:,.0f} t/月"
            row["data_source"]           = "production_plan"
        else:
            row["calculation_method"]    = "missing"
            row["warning"]               = f"生产计划中未找到产品 {prod_name}"
        return row

    # ── B. dispatch_variable ─────────────────────────────
    if vt_lower == "dispatch" or role_lower == "dispatch_variable":
        row["calculation_method"] = "dispatch_to_optimize"
        row["warning"]            = "该条目由优化器决定，3_quantity_engine 不计算"
        row["data_source"]        = baseline_source if base_indicator is not None else "none"
        return row

    # ── C. fixed_quantity ────────────────────────────────
    if vt_lower == "fixed_quantity":
        if base_indicator is not None:
            row["monthly_quantity"]   = _s(base_indicator)
            row["daily_quantity"]     = _s(base_indicator / plan_days) if plan_days else None
            row["planned_month_output"] = None
            row["calculation_method"]  = "fixed_quantity"
            row["calculation_formula"] = f"固定量={_s(base_indicator)}"
            row["data_source"]         = baseline_source
        else:
            row["calculation_method"] = "missing"
            row["warning"]            = "fixed_quantity 条目无基准值"
        return row

    # ── D. intensity 条目（核心计算路径）───────────────
    if vt_lower == "intensity" or role_lower in (
        "generation_intensity", "consumption_intensity", "power_consumption_intensity"
    ):
        # 获取产品月产量
        resolved_bp = PRODUCT_ALIASES.get(base_product, base_product)
        prod = prod_lookup.get(resolved_bp)

        # 处理 base_product="总" 的情况
        if resolved_bp == "总" or not prod:
            # "总" = 所有产品月产量之和
            total_pm = sum(p["planned_month"] for p in prod_lookup.values())
            # 如果查不到对应产品，找最通用的
            prod = {"planned_month": total_pm, "days": plan_days, "daily": 0}
            if resolved_bp != "总":
                # 仍然尝试匹配
                for pn, pdict in prod_lookup.items():
                    if resolved_bp in pn or pn in resolved_bp:
                        prod = pdict
                        break

        pmo = prod.get("planned_month", 0) if prod else 0
        days = prod.get("days", plan_days) if prod else plan_days
        row["planned_month_output"] = _s(pmo) if pmo else None

        # 获取 base_indicator（可能为 None）
        bi = base_indicator
        use_fallback = False

        if bi is None or bi <= 0:
            # 尝试 fallback
            fb = FALLBACK_INDICATORS.get(item_id)
            if fb:
                bi = fb["indicator"]
                row["base_indicator"] = _s(bi)
                row["indicator_unit"] = row["indicator_unit"] or fb.get("indicator_unit", "")
                use_fallback = True
                row["data_source"] = "fallback_default"
                row["confidence_level"] = "low"
                row["warning"] = "使用默认指标，需企业补历史数据"
            else:
                row["calculation_method"] = "missing"
                row["warning"] = "缺少指标且无 fallback"
                row["data_source"] = "none"
                return row

        # 计算月量: indicator × planned_month_output
        if pmo and pmo > 0 and bi and bi > 0:
            mq = bi * pmo
            dq = mq / days if days else mq / 30
            row["monthly_quantity"] = _s(mq)
            row["daily_quantity"]   = _s(dq)

            iu = row["indicator_unit"] or ""
            qu = row["quantity_unit"] or ""
            bp_name = resolved_bp

            if use_fallback:
                row["calculation_method"] = "fallback"
                row["calculation_formula"] = (
                    f"fallback: {bi} {iu} × {pmo:,.0f} t{bp_name} = {mq:,.0f} {qu}"
                )
            else:
                row["calculation_method"] = "intensity_to_quantity"
                row["calculation_formula"] = (
                    f"{bi} {iu} × {pmo:,.0f} t{bp_name} = {mq:,.0f} {qu}"
                )
                row["data_source"] = baseline_source
        else:
            row["calculation_method"] = "missing"
            row["warning"] = f"无法计算: bi={bi}, pmo={pmo}"
        return row

    # ── E. 其他 / 兜底 ──────────────────────────────────
    row["calculation_method"] = "missing"
    row["warning"] = f"未识别的 value_type={value_type}, item_role={item_role}"
    return row


# ══════════════════════════════════════════════════════════════════
# 主计算函数
# ══════════════════════════════════════════════════════════════════
def calculate_monthly_quantities(
    plan_items: pd.DataFrame,
    baseline_df: pd.DataFrame,
    production_df: pd.DataFrame,
    month_str: str = "2026-07",
    baseline_source: str = "baseline_results",
) -> pd.DataFrame:
    """
    主入口：遍历 plan_items → 计算 monthly_quantity。

    参数
    ----
    plan_items      : plan_items.csv DataFrame
    baseline_df     : baseline 输出 DataFrame（含 base_indicator / base_value）
    production_df   : production_plan.csv DataFrame
    month_str       : 目标月份 "2026-07"
    baseline_source : 数据来源标识
    """
    # 建立 baseline lookup
    baseline_lookup: Dict[str, dict] = {}
    for _, row in baseline_df.iterrows():
        iid = str(row.get("item_id", "") or "")
        if not iid:
            continue
        bi = _extract_base_indicator(row, baseline_source)
        cl = str(row.get("confidence_level", "") or "")
        baseline_lookup[iid] = {
            "base_indicator": bi,
            "confidence_level": cl,
        }

    # 建立产品产量 lookup
    prod_lookup = _build_production_lookup(production_df, month_str)

    # 计算计划天数（取任一产品的 plan_days）
    plan_days = 30
    for prod in prod_lookup.values():
        plan_days = prod.get("days", 30)
        break

    # 逐行计算
    result_rows = []
    for _, item in plan_items.iterrows():
        iid = str(item.get("item_id", "") or "")
        if not iid:
            continue

        meta = {
            "value_type":    item.get("value_type", ""),
            "item_role":     item.get("item_role", ""),
            "item_name":     item.get("item_name", ""),
            "media":         item.get("media", ""),
            "process":       item.get("process", ""),
            "category":      item.get("category", ""),
            "base_product":  item.get("base_product", ""),
            "indicator_unit": item.get("indicator_unit", ""),
            "quantity_unit":  item.get("quantity_unit", ""),
            "balance_role":  item.get("balance_role", ""),
        }

        bl = baseline_lookup.get(iid, {})
        base_indicator = bl.get("base_indicator")
        confidence     = bl.get("confidence_level", "low")

        row = _compute_item_quantity(
            item_id=iid,
            item_meta=meta,
            base_indicator=base_indicator,
            prod_lookup=prod_lookup,
            plan_days=plan_days,
            baseline_source=baseline_source,
            confidence_level=confidence,
        )
        row["month"] = month_str
        result_rows.append(row)

    # ── 组装 DataFrame ──────────────────────────────────
    columns = [
        "month", "item_id", "item_name", "media", "process", "category",
        "base_product", "indicator_unit", "quantity_unit",
        "value_type", "item_role", "balance_role",
        "base_indicator", "planned_month_output", "output_unit",
        "monthly_quantity", "daily_quantity",
        "calculation_method", "calculation_formula",
        "data_source", "confidence_level", "warning",
    ]
    df = pd.DataFrame(result_rows, columns=columns)

    # ── 兼容旧字段（给 balance_engine 用）───────────────
    df["monthly_value"] = df["monthly_quantity"]
    df["daily_value"]   = df["daily_quantity"]
    df["unit"]          = df["quantity_unit"]

    return df


# ══════════════════════════════════════════════════════════════════
# 汇总打印
# ══════════════════════════════════════════════════════════════════
def print_summary(df: pd.DataFrame, month_str: str, output_path: str,
                  baseline_source: str):
    """控制台输出友好的结果摘要。"""
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    n_total        = len(df)
    n_intensity    = (df["calculation_method"] == "intensity_to_quantity").sum()
    n_fallback     = (df["calculation_method"] == "fallback").sum()
    n_production   = (df["calculation_method"] == "given_production").sum()
    n_dispatch     = (df["calculation_method"] == "dispatch_to_optimize").sum()
    n_fixed        = (df["calculation_method"] == "fixed_quantity").sum()
    n_missing      = (df["calculation_method"] == "missing").sum()
    n_has_mq       = df["monthly_quantity"].notna().sum()

    print("=" * 74)
    print(f"  Quantity Engine — 指标到月量换算引擎（二版）")
    print(f"  目标月份: {month_str}")
    print(f"  数据来源: {baseline_source}")
    print("=" * 74)
    print()
    print(f"  总条目数:               {n_total}")
    print(f"  成功换算条目数:         {n_has_mq}")
    print(f"    - intensity_to_quantity: {n_intensity}")
    print(f"    - fallback (默认指标):   {n_fallback}")
    print(f"    - given_production:      {n_production}")
    print(f"    - fixed_quantity:        {n_fixed}")
    print(f"  dispatch 条目数:        {n_dispatch}")
    print(f"  missing 条目数:         {n_missing}")
    print(f"  输出路径: {output_path}")
    print("=" * 74)
    print()

    # 按 media 分组展示
    for media_name in ["BFG", "COG", "LDG", "电力", "LNG", "物料"]:
        subset = df[
            (df["media"] == media_name) &
            (df["monthly_quantity"].notna())
        ]
        if subset.empty:
            # 展示 dispatch 条目
            subset_d = df[
                (df["media"] == media_name) &
                (df["calculation_method"] == "dispatch_to_optimize")
            ]
            if subset_d.empty:
                continue
            print(f"  [{media_name}]（dispatch 条目: {len(subset_d)}，由优化器决定）")
            continue

        print(f"  [{media_name}]")
        for _, row in subset.iterrows():
            mq  = row["monthly_quantity"]
            dq  = row["daily_quantity"]
            qu  = row.get("output_unit", "") or row.get("quantity_unit", "")
            method = row["calculation_method"]
            tag = ""
            if method == "fallback":
                tag = " [!FALLBACK]"
            elif method == "intensity_to_quantity":
                tag = ""
            elif method == "given_production":
                tag = " [生产计划]"

            mq_s = f"{mq:>15,.1f}" if mq is not None else "?"
            dq_s = f"{dq:>12,.1f}" if dq is not None else "?"
            print(f"    {row['item_id']:<22} "
                  f"月量={mq_s} {qu}"
                  f"  日量={dq_s}{tag}")
        print()

    # 警告汇总
    warned = df[df["warning"].notna() & (df["warning"] != "")]
    if not warned.empty:
        print("  [Warnings]")
        for _, wrow in warned.iterrows():
            print(f"    {wrow['item_id']:<22} {wrow['warning']}")
    print()


# ══════════════════════════════════════════════════════════════════
# CLI 入口
# ══════════════════════════════════════════════════════════════════
def main():
    parser = argparse.ArgumentParser(
        description="指标到月量换算引擎（3_quantity_engine v2）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python services/3_quantity_engine.py --month 2026-07\n"
        ),
    )
    parser.add_argument("--month", required=True,
                        help="目标月份，格式 YYYY-MM（如 2026-07）")
    parser.add_argument("--plan-items", default=PLAN_ITEMS_PATH,
                        help="plan_items.csv 路径")
    parser.add_argument("--production", default=PRODUCTION_PATH,
                        help="production_plan.csv 路径")
    parser.add_argument("--baseline", default=None,
                        help="baseline_indicator_results CSV 路径（可选，自定义输入）")
    parser.add_argument("--compat-baseline", default=None,
                        help="baseline_results CSV 路径（可选，自定义输入）")
    parser.add_argument("--output", default=None,
                        help="输出 CSV 路径（默认自动生成）")

    args = parser.parse_args()
    month_str = args.month

    # 加载数据
    plan_items = _load_csv(args.plan_items)
    if plan_items.empty:
        print(f"[ERROR] plan_items 为空: {args.plan_items}")
        sys.exit(1)

    production = _load_csv(args.production)
    if production.empty:
        print(f"[ERROR] production_plan 为空: {args.production}")
        sys.exit(1)

    baseline_df, baseline_source = _load_baseline(
        month_str,
        baseline_path=args.baseline,
        compat_baseline_path=args.compat_baseline,
    )
    if baseline_df.empty:
        print(f"[WARN] 未找到 baseline 输出文件，将全部使用 fallback 默认指标")

    # 计算
    df = calculate_monthly_quantities(
        plan_items=plan_items,
        baseline_df=baseline_df,
        production_df=production,
        month_str=month_str,
        baseline_source=baseline_source,
    )

    # 输出
    output_path = args.output or OUTPUT_TEMPLATE.format(month=month_str)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    df.to_csv(output_path, index=False, encoding="utf-8-sig",
              float_format="%.2f", na_rep="")

    print_summary(df, month_str, output_path, baseline_source)


if __name__ == "__main__":
    main()
