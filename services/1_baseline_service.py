#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
1_baseline_service.py
===================
预算指标基准生成服务（指标层版本）。

输入：
  - data/demo/plan_items.csv             计划条目映射（含 item_role, value_type 等）
  - data/demo/historical_indicators.csv   24个月历史数据（含 actual_indicator）
  - data/demo/production_plan.csv        生产计划（可选，验证用）
  - data/demo/maintenance_plan.csv       检修计划（可选）
  - data/demo/rule_package_{month}.json  场景规则包（可选）

输出：
  - data/demo/baseline_indicator_results_{month}.csv  主要输出：预算指标基准
  - data/demo/baseline_results_{month}.csv             兼容输出：base_value=base_indicator

用法：
  python energy_system/services/1_baseline_service.py --month 2026-07
  python services/1_baseline_service.py --month 2026-07 --tags winter
"""

import argparse
import csv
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

PLAN_ITEMS_PATH       = os.path.join(DEMO_DIR, "plan_items.csv")
HISTORICAL_PATH       = os.path.join(DEMO_DIR, "historical_indicators.csv")
PRODUCTION_PLAN_PATH  = os.path.join(DEMO_DIR, "production_plan.csv")
MAINTENANCE_PATH      = os.path.join(DEMO_DIR, "maintenance_plan.csv")
RULE_PACKAGE_TPL      = os.path.join(DEMO_DIR, "output", "rule_package_{month}.json")

BASELINE_OUTPUT_TPL          = os.path.join(DEMO_DIR, "output/baseline_indicator_results_{month}.csv")
BASELINE_COMPAT_OUTPUT_TPL   = os.path.join(DEMO_DIR, "output/baseline_results_{month}.csv")

# ══════════════════════════════════════════════════════════════════
# 指标方向判断
# ══════════════════════════════════════════════════════════════════
def _indicator_direction(item_role: str) -> str:
    """
    根据 item_role 判断指标优劣方向。
    generation_intensity → higher_better（发生/回收越多越好）
    consumption_intensity → lower_better（消耗越低越好）
    power_consumption_intensity → lower_better（电耗越低越好）
    其他 → neutral
    """
    if not item_role:
        return "neutral"
    role = str(item_role).lower()
    if role == "generation_intensity":
        return "higher_better"
    if role in ("consumption_intensity", "power_consumption_intensity"):
        return "lower_better"
    return "neutral"


def _is_indicator_item(value_type: str, item_role: str) -> bool:
    """判断该条目是否应该生成指标基准。"""
    vt = str(value_type).lower() if value_type else ""
    role = str(item_role).lower() if item_role else ""
    if vt == "intensity":
        return True
    if role in ("generation_intensity", "consumption_intensity",
                 "power_consumption_intensity"):
        return True
    return False


# ══════════════════════════════════════════════════════════════════
# 工具函数
# ══════════════════════════════════════════════════════════════════
def _s(v):
    """安全数值：NaN/Inf/None → None，否则保留 4 位小数。"""
    if v is None:
        return None
    try:
        fv = float(v)
        if math.isnan(fv) or math.isinf(fv):
            return None
        return round(fv, 4)
    except (ValueError, TypeError):
        return None


def _add_months(month_str: str, delta: int) -> str:
    """月份加减。如 '2026-07' + (-3) → '2026-04'。"""
    yr, mo = month_str.split("-")
    yr, mo = int(yr), int(mo)
    mo += delta
    while mo <= 0:
        yr -= 1
        mo += 12
    while mo > 12:
        yr += 1
        mo -= 12
    return f"{yr:04d}-{mo:02d}"


def _month_range(start: str, end: str) -> List[str]:
    """生成连续月份列表。['2025-01', '2025-02', ...]"""
    months = []
    yr, mo = int(start[:4]), int(start[5:])
    ey, em = int(end[:4]), int(end[5:])
    while (yr, mo) <= (ey, em):
        months.append(f"{yr:04d}-{mo:02d}")
        mo += 1
        if mo > 12:
            mo = 1
            yr += 1
    return months


# ══════════════════════════════════════════════════════════════════
# 数据加载
# ══════════════════════════════════════════════════════════════════
def _load_plan_items(path: str) -> pd.DataFrame:
    """加载 plan_items.csv，补齐默认值。"""
    df = pd.read_csv(path, encoding="utf-8-sig", dtype=str)
    for col in ["item_role", "value_type", "balance_role", "indicator_unit",
                "quantity_unit", "base_product", "item_name", "media",
                "process", "category", "description"]:
        if col not in df.columns:
            df[col] = ""
    return df


def _load_historical(path: str) -> pd.DataFrame:
    """
    加载 historical_indicators.csv，数值列安全转换。
    如果 actual_indicator 缺失但 actual_quantity / actual_output 存在，则自动计算。
    """
    df = pd.read_csv(path, encoding="utf-8-sig", dtype=str)
    for col in ["planned_indicator", "actual_indicator",
                "planned_quantity", "actual_quantity",
                "planned_output", "actual_output"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    # 数值安全列
    for col in ["is_maintenance", "is_winter", "is_abnormal"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype(int)

    # 自动回填 actual_indicator
    if "actual_indicator" in df.columns and "actual_quantity" in df.columns and "actual_output" in df.columns:
        mask = df["actual_indicator"].isna() & df["actual_quantity"].notna() & (df["actual_output"] > 0)
        df.loc[mask, "actual_indicator"] = (
            df.loc[mask, "actual_quantity"] / df.loc[mask, "actual_output"]
        )
    return df


def _load_rule_package(month: str) -> Optional[dict]:
    """加载 rule_package_{month}.json（如果存在）。"""
    path = RULE_PACKAGE_TPL.format(month=month)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════
# 单个 item 的指标基准计算
# ══════════════════════════════════════════════════════════════════
def compute_indicator_baseline(
    item_id: str,
    item_meta: dict,
    history_df: pd.DataFrame,
    target_month: str,
) -> dict:
    """
    对单个计划条目计算预算指标基准。

    参数
    ----
    item_id     : 计划条目 ID
    item_meta   : plan_items 中的元数据（item_role, value_type, media 等）
    history_df  : 该 item_id 在 historical_indicators 中的所有行
    target_month: 目标月份，如 '2026-07'
    """
    item_role    = str(item_meta.get("item_role", "") or "")
    value_type   = str(item_meta.get("value_type", "") or "")
    item_name    = str(item_meta.get("item_name", "") or "")
    media        = str(item_meta.get("media", "") or "")
    process      = str(item_meta.get("process", "") or "")
    category     = str(item_meta.get("category", "") or "")
    base_product = str(item_meta.get("base_product", "") or "")
    indicator_unit = str(item_meta.get("indicator_unit", "") or "")
    quantity_unit  = str(item_meta.get("quantity_unit", "") or "")
    balance_role = str(item_meta.get("balance_role", "") or "")

    # ── 基础模板 ──────────────────────────────────────────
    row = {
        "item_id":          item_id,
        "item_name":        item_name,
        "media":            media,
        "process":          process,
        "category":         category,
        "base_product":     base_product,
        "indicator_unit":   indicator_unit,
        "quantity_unit":    quantity_unit,
        "value_type":       value_type,
        "item_role":        item_role,
        "balance_role":     balance_role,
        "last_year_same_month_indicator": None,
        "recent_3m_avg_indicator":        None,
        "advanced_indicator":             None,
        "p10_indicator":                  None,
        "p50_indicator":                  None,
        "p90_indicator":                  None,
        "recommended_lower_indicator":    None,
        "recommended_upper_indicator":    None,
        "base_indicator":                 None,
        "confidence_level":               "low",
        "sample_count":                   0,
        "scenario_adjustment":            "",
        "data_status":                    "ok",
        "explanation":                    "",
    }

    # ── 非指标条目直接返回 ────────────────────────────────
    if not _is_indicator_item(value_type, item_role):
        row["data_status"] = "no_indicator_needed"
        row["confidence_level"] = "low"
        row["explanation"] = f"该条目类型为 {value_type}/{item_role}，不需要生成预算指标"
        return row

    # ── 无历史数据 ────────────────────────────────────────
    if history_df.empty or "actual_indicator" not in history_df.columns:
        row["data_status"] = "missing_history"
        row["confidence_level"] = "low"
        row["explanation"] = "无历史数据"
        return row

    # ── 构建有效样本（剔除 is_abnormal=1） ────────────────
    if "is_abnormal" in history_df.columns:
        clean = history_df[history_df["is_abnormal"] == 0].copy()
    else:
        clean = history_df.copy()

    # 如果剔除后样本太少（<3），回退到全量
    if len(clean) < 3:
        clean = history_df.copy()

    indicators = clean["actual_indicator"].dropna()
    sample_count = len(indicators)
    row["sample_count"] = sample_count

    if sample_count == 0:
        row["data_status"] = "missing_history"
        row["confidence_level"] = "low"
        row["explanation"] = "有效历史指标样本为空"
        return row

    # ── 置信度 ────────────────────────────────────────────
    if sample_count >= 18:
        row["confidence_level"] = "high"
    elif sample_count >= 8:
        row["confidence_level"] = "medium"
    else:
        row["confidence_level"] = "low"
        row["data_status"] = "insufficient_history"

    vals = indicators.values

    # ── 1. 去年同期 ───────────────────────────────────────
    ly_month = _add_months(target_month, -12)
    ly_rows = clean[clean["month"] == ly_month]
    if not ly_rows.empty and ly_rows["actual_indicator"].notna().any():
        row["last_year_same_month_indicator"] = _s(ly_rows["actual_indicator"].values[0])

    # ── 2. 近三月均值 ─────────────────────────────────────
    recent_months = [_add_months(target_month, -i) for i in range(1, 4)]
    recent = clean[clean["month"].isin(recent_months) & clean["actual_indicator"].notna()]
    if not recent.empty:
        row["recent_3m_avg_indicator"] = _s(recent["actual_indicator"].mean())

    # ── 3. 分位数 ─────────────────────────────────────────
    if sample_count >= 3:
        row["p10_indicator"] = _s(np.percentile(vals, 10))
        row["p50_indicator"] = _s(np.percentile(vals, 50))
        row["p90_indicator"] = _s(np.percentile(vals, 90))
    else:
        # 样本太少，用均值估算
        mu = float(np.mean(vals))
        row["p10_indicator"] = _s(mu * 0.85)
        row["p50_indicator"] = _s(mu)
        row["p90_indicator"] = _s(mu * 1.15)

    # ── 4. advanced_indicator ─────────────────────────────
    direction = _indicator_direction(item_role)
    if direction == "higher_better":
        if sample_count >= 4:
            row["advanced_indicator"] = _s(np.percentile(vals, 75))
        else:
            row["advanced_indicator"] = _s(np.max(vals))
    elif direction == "lower_better":
        if sample_count >= 4:
            row["advanced_indicator"] = _s(np.percentile(vals, 25))
        else:
            row["advanced_indicator"] = _s(np.min(vals))
    else:
        row["advanced_indicator"] = _s(np.percentile(vals, 50) if sample_count >= 3 else np.mean(vals))

    # ── 5. base_indicator 加权计算 ────────────────────────
    weights = {
        "ly":  row["last_year_same_month_indicator"],
        "r3m": row["recent_3m_avg_indicator"],
        "adv": row["advanced_indicator"],
        "p50": row["p50_indicator"],
    }
    w_map = {"ly": 0.35, "r3m": 0.35, "adv": 0.20, "p50": 0.10}
    total_w = 0.0
    weighted_sum = 0.0
    for key, w in w_map.items():
        val = weights[key]
        if val is not None:
            weighted_sum += w * val
            total_w += w
    if total_w > 0:
        row["base_indicator"] = _s(weighted_sum / total_w)

    # ── 6. 推荐区间 ───────────────────────────────────────
    p10 = row["p10_indicator"]
    p90 = row["p90_indicator"]
    adv = row["advanced_indicator"]

    if p10 is not None and p90 is not None:
        if direction == "lower_better":
            # 下限：取 p10 与 advanced×0.95 的较大值（不要过低）
            candidate_lower = adv * 0.95 if adv else p10
            row["recommended_lower_indicator"] = _s(max(p10, candidate_lower))
            row["recommended_upper_indicator"] = _s(p90)
        elif direction == "higher_better":
            row["recommended_lower_indicator"] = _s(p10)
            candidate_upper = adv * 1.05 if adv else p90
            row["recommended_upper_indicator"] = _s(min(p90, candidate_upper))
        else:
            row["recommended_lower_indicator"] = _s(p10)
            row["recommended_upper_indicator"] = _s(p90)

        # 确保 lower ≤ upper
        lo = row["recommended_lower_indicator"]
        hi = row["recommended_upper_indicator"]
        if lo is not None and hi is not None and lo > hi:
            row["recommended_lower_indicator"] = _s(p10)
            row["recommended_upper_indicator"] = _s(p90)

    # ── 7. explanation ────────────────────────────────────
    parts = []
    ly  = row["last_year_same_month_indicator"]
    r3m = row["recent_3m_avg_indicator"]
    av  = row["advanced_indicator"]
    bv  = row["base_indicator"]
    lo  = row["recommended_lower_indicator"]
    hi  = row["recommended_upper_indicator"]

    if ly is not None:
        parts.append(f"去年同期指标={ly}")
    if r3m is not None:
        parts.append(f"近三月均值={r3m}")
    if av is not None:
        parts.append(f"先进值={av}({direction})")
    if bv is not None:
        parts.append(f"加权基准={bv}")
    parts.append(f"有效样本数={sample_count}")
    if lo is not None and hi is not None:
        parts.append(f"推荐区间=[{lo}, {hi}]")

    # 标注检修月保留
    if "is_maintenance" in clean.columns and clean["is_maintenance"].any():
        mt_months = clean[clean["is_maintenance"] == 1]["month"].unique()
        if len(mt_months) > 0:
            parts.append(f"含检修月: {', '.join(mt_months[:3])}")

    row["explanation"] = " | ".join(parts)
    return row


# ══════════════════════════════════════════════════════════════════
# 场景修正
# ══════════════════════════════════════════════════════════════════
def _apply_scenario_adjustments(
    rows: List[dict],
    rule_package: Optional[dict],
) -> List[dict]:
    """根据 rule_package 中的 item_adjustments 进行指标修正。"""
    if not rule_package:
        return rows

    adjustments = rule_package.get("item_adjustments", None)
    if not adjustments:
        return rows

    # 兼容两种格式：dict（rule_service 产出，key=item_id）或 list
    adj_map = {}
    if isinstance(adjustments, dict):
        # dict 格式：{item_id: {factor, reason, ...}}
        for iid, adj in adjustments.items():
            adj_map[iid] = adj
    elif isinstance(adjustments, list):
        # list 格式：[{item_id, adjustment_factor, reason, ...}]
        for adj in adjustments:
            iid = adj.get("item_id", "")
            if iid:
                adj_map[iid] = adj
    else:
        return rows

    for row in rows:
        iid = row["item_id"]
        adj = adj_map.get(iid)
        if not adj:
            continue

        # 兼容 factor / adjustment_factor 两种字段名
        factor = float(adj.get("factor", adj.get("adjustment_factor", 1.0)))
        reason = adj.get("reason", "")
        if factor == 1.0:
            continue

        bv = row["base_indicator"]
        if bv is not None:
            row["base_indicator"] = _s(bv * factor)

        # 同步调整分位数和推荐区间
        for key in ("p10_indicator", "p50_indicator", "p90_indicator",
                     "advanced_indicator",
                     "recommended_lower_indicator", "recommended_upper_indicator"):
            v = row.get(key)
            if v is not None:
                row[key] = _s(v * factor)

        row["scenario_adjustment"] = (
            f"规则修正: {reason}，指标乘以{factor}"
            if reason else f"规则修正: 指标乘以{factor}"
        )

    return rows


# ══════════════════════════════════════════════════════════════════
# 主运行函数
# ══════════════════════════════════════════════════════════════════
def run(
    target_month: str,
    scenario_tags: Optional[List[str]] = None,
    plan_items_path: str = PLAN_ITEMS_PATH,
    historical_path: str = HISTORICAL_PATH,
    output_path: Optional[str] = None,
    compat_output_path: Optional[str] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """
    主入口：读取数据 → 计算指标基准 → 输出两个 CSV。

    返回
    ----
    (indicator_df, compat_df)
    """
    if output_path is None:
        output_path = BASELINE_OUTPUT_TPL.format(month=target_month)
    if compat_output_path is None:
        compat_output_path = BASELINE_COMPAT_OUTPUT_TPL.format(month=target_month)

    # ── 加载数据 ──────────────────────────────────────────
    items_df = _load_plan_items(plan_items_path)
    hist_df  = _load_historical(historical_path)
    rule_pkg = _load_rule_package(target_month)

    # ── 按 item_id 分组历史 ────────────────────────────────
    hist_by_item = {}
    if "item_id" in hist_df.columns:
        for iid, group in hist_df.groupby("item_id"):
            hist_by_item[iid] = group

    # ── 遍历 plan_items 计算基准 ──────────────────────────
    result_rows = []
    for _, item_row in items_df.iterrows():
        iid = str(item_row.get("item_id", "") or "")
        if not iid:
            continue

        meta = {
            "item_role":    item_row.get("item_role", ""),
            "value_type":   item_row.get("value_type", ""),
            "item_name":    item_row.get("item_name", ""),
            "media":        item_row.get("media", ""),
            "process":      item_row.get("process", ""),
            "category":     item_row.get("category", ""),
            "base_product": item_row.get("base_product", ""),
            "indicator_unit": item_row.get("indicator_unit", ""),
            "quantity_unit":  item_row.get("quantity_unit", ""),
            "balance_role": item_row.get("balance_role", ""),
        }

        item_hist = hist_by_item.get(iid, pd.DataFrame())

        baseline_row = compute_indicator_baseline(
            iid, meta, item_hist, target_month
        )
        result_rows.append(baseline_row)

    # ── 场景修正 ──────────────────────────────────────────
    result_rows = _apply_scenario_adjustments(result_rows, rule_pkg)

    # ── 主输出 DataFrame ──────────────────────────────────
    primary_columns = [
        "item_id", "item_name", "media", "process", "category",
        "base_product", "indicator_unit", "quantity_unit",
        "value_type", "item_role", "balance_role",
        "last_year_same_month_indicator", "recent_3m_avg_indicator",
        "advanced_indicator", "p10_indicator", "p50_indicator", "p90_indicator",
        "recommended_lower_indicator", "recommended_upper_indicator",
        "base_indicator", "confidence_level", "sample_count",
        "scenario_adjustment", "data_status", "explanation",
    ]
    df_primary = pd.DataFrame(result_rows, columns=primary_columns)

    # ── 兼容输出 DataFrame ────────────────────────────────
    # base_value = base_indicator（指标口径，不是月量）
    compat_rows = []
    for row in result_rows:
        cr = {
            "item_id":          row["item_id"],
            "item_name":        row["item_name"],
            "media":            row["media"],
            "process":          row["process"],
            "unit":             row["indicator_unit"] or row["quantity_unit"],
            "last_year_same_month": row["last_year_same_month_indicator"],
            "recent_3m_avg":        row["recent_3m_avg_indicator"],
            "advanced_value":       row["advanced_indicator"],
            "p10":                  row["p10_indicator"],
            "p50":                  row["p50_indicator"],
            "p90":                  row["p90_indicator"],
            "recommended_lower":    row["recommended_lower_indicator"],
            "recommended_upper":    row["recommended_upper_indicator"],
            "base_value":           row["base_indicator"],
            "confidence_level":     row["confidence_level"],
            "scenario_adjustment":  row["scenario_adjustment"],
            "explanation":          row["explanation"],
        }
        compat_rows.append(cr)

    compat_columns = [
        "item_id", "item_name", "media", "process", "unit",
        "last_year_same_month", "recent_3m_avg", "advanced_value",
        "p10", "p50", "p90",
        "recommended_lower", "recommended_upper",
        "base_value", "confidence_level",
        "scenario_adjustment", "explanation",
    ]
    df_compat = pd.DataFrame(compat_rows, columns=compat_columns)

    # ── 写入 CSV ──────────────────────────────────────────
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    df_primary.to_csv(output_path, index=False, encoding="utf-8-sig",
                      float_format="%.4f", na_rep="")
    df_compat.to_csv(compat_output_path, index=False, encoding="utf-8-sig",
                     float_format="%.4f", na_rep="")

    return df_primary, df_compat


# ══════════════════════════════════════════════════════════════════
# 汇总打印
# ══════════════════════════════════════════════════════════════════
def print_summary(
    df_primary: pd.DataFrame,
    target_month: str,
    output_path: str = "",
    compat_output_path: str = "",
):
    """控制台输出友好的结果摘要。"""
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    n_total       = len(df_primary)
    n_with_ind    = (df_primary["base_indicator"].notna()).sum()
    n_no_need     = (df_primary["data_status"] == "no_indicator_needed").sum()
    n_no_hist     = (df_primary["data_status"] == "missing_history").sum()
    n_insuff      = (df_primary["data_status"] == "insufficient_history").sum()
    n_high        = (df_primary["confidence_level"] == "high").sum()
    n_medium      = (df_primary["confidence_level"] == "medium").sum()
    n_low         = (df_primary["confidence_level"] == "low").sum()

    print("=" * 74)
    print(f"  Baseline Service - 预算指标基准生成结果（指标层）")
    print(f"  目标月份: {target_month}")
    print("=" * 74)
    print()
    print(f"  总条目数:              {n_total}")
    print(f"  有 base_indicator 的:  {n_with_ind}")
    print(f"  无需指标的条目:        {n_no_need}")
    print(f"  缺少历史数据:          {n_no_hist}")
    print(f"  历史数据不足:          {n_insuff}")
    print(f"  置信度: high={n_high}  medium={n_medium}  low={n_low}")
    print()

    # 按 media 分组展示关键指标条目
    for media_name in ["BFG", "COG", "LDG", "电力", "LNG"]:
        subset = df_primary[
            (df_primary["media"] == media_name) &
            (df_primary["base_indicator"].notna())
        ]
        if subset.empty:
            # 也显示 dispatch 条目概要
            subset_disp = df_primary[
                (df_primary["media"] == media_name) &
                (df_primary["data_status"] == "no_indicator_needed")
            ]
            if subset_disp.empty:
                continue
            print(f"  [{media_name}]（无需指标条目: {len(subset_disp)}）")
            continue

        print(f"  [{media_name}]")
        for _, row in subset.iterrows():
            bv  = row["base_indicator"]
            lo  = row["recommended_lower_indicator"]
            hi  = row["recommended_upper_indicator"]
            adj = row["scenario_adjustment"]
            flag = " *ADJ" if adj else ""
            iu  = row.get("indicator_unit", "") or ""
            if bv is not None:
                lo_s = f"{lo:.2f}" if lo is not None else "?"
                hi_s = f"{hi:.2f}" if hi is not None else "?"
                print(f"    {row['item_id']:<22}  "
                      f"base={bv:>10.4f}  "
                      f"range=[{lo_s:>8}, {hi_s:>8}]  "
                      f"{iu}{flag}")
        print()

    print(f"  主要输出: {output_path}")
    print(f"  兼容输出: {compat_output_path}")
    print("=" * 74)


# ══════════════════════════════════════════════════════════════════
# CLI 入口
# ══════════════════════════════════════════════════════════════════
def main():
    parser = argparse.ArgumentParser(
        description="预算指标基准生成服务（指标层版本）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python services/1_baseline_service.py --month 2026-07\n"
            "  python services/1_baseline_service.py --month 2026-07 --tags winter\n"
        ),
    )
    parser.add_argument("--month", required=True,
                        help="目标月份，格式 YYYY-MM（如 2026-07）")
    parser.add_argument("--tags", default="normal",
                        help="场景标签，逗号分隔（保留兼容，实际从 rule_package 读取）")
    parser.add_argument("--plan-items", default=PLAN_ITEMS_PATH,
                        help="plan_items.csv 路径")
    parser.add_argument("--historical", default=HISTORICAL_PATH,
                        help="historical_indicators.csv 路径")
    parser.add_argument("--output", default=None,
                        help="主要输出 CSV 路径")
    parser.add_argument("--compat-output", default=None,
                        help="兼容输出 CSV 路径")

    args = parser.parse_args()

    output_path = args.output or BASELINE_OUTPUT_TPL.format(month=args.month)
    compat_output_path = args.compat_output or BASELINE_COMPAT_OUTPUT_TPL.format(month=args.month)

    df_primary, df_compat = run(
        target_month=args.month,
        scenario_tags=[t.strip() for t in args.tags.split(",") if t.strip()],
        plan_items_path=args.plan_items,
        historical_path=args.historical,
        output_path=output_path,
        compat_output_path=compat_output_path,
    )

    print_summary(df_primary, args.month, output_path, compat_output_path)


if __name__ == "__main__":
    main()
