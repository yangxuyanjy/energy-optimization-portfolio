#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
7_export_service.py  (v2 — 指标层适配版)
============================================
月度多介质能源计划优化结果导出 Excel。

生成 sheets (9 张):
  1.  计划基础表            -- production_plan + 检修
  2.  预算指标基准表        -- baseline_indicator_results
  3.  指标到月量换算表      -- monthly_quantities (指标 × 产量 = 月量)
  4.  煤气电力平衡表        -- balance_result (BFG/COG/LDG + 电力)
  5.  能源去向优化表        -- optimization_result (决策变量 + KPIs)
  6.  优化建议表            -- recommendations (含指标视角)
  7.  优化后指标反算表      -- optimized_indicators (NEW)
  8.  场景可执行率表        -- scenario_analysis_result (优先) / 内置场景
  9.  规则触发记录          -- rule_package

用法:
    python energy_system/services/7_export_service.py --month 2026-07

输出:
    outputs/monthly_energy_plan_optimization_{month}.xlsx
"""

import argparse
import io
import json
import os
import sys
from datetime import datetime

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

# ══════════════════════════════════════════════════════════════════
# 路径配置
# ══════════════════════════════════════════════════════════════════
BASE_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_DIR    = os.path.join(BASE_DIR, "data", "demo")
EXCEL_OUTPUT_DIR = os.path.join(BASE_DIR, "outputs")

PROD_TMPL           = os.path.join(DEMO_DIR, "production_plan.csv")
BASELINE_INDICATOR_TPL = os.path.join(DEMO_DIR, "output/baseline_indicator_results_{month}.csv")
QUANTITY_TMPL       = os.path.join(DEMO_DIR, "output/monthly_quantities_{month}.csv")
BALANCE_TMPL        = os.path.join(DEMO_DIR, "output/balance_result_{month}.json")
OPT_TMPL            = os.path.join(DEMO_DIR, "output/optimization_result_{month}.json")
RECOMMEND_TMPL      = os.path.join(DEMO_DIR, "output/recommendations_{month}.csv")
OPTIMIZED_INDICATOR_TPL = os.path.join(DEMO_DIR, "output/optimized_indicators_{month}.csv")
SCENARIO_TMPL       = os.path.join(DEMO_DIR, "output/scenario_analysis_result_{month}.json")
RULE_PKG_TMPL       = os.path.join(DEMO_DIR, "output/rule_package_{month}.json")

OUTPUT_TMPL         = os.path.join(EXCEL_OUTPUT_DIR, "monthly_energy_plan_optimization_{month}.xlsx")

# ══════════════════════════════════════════════════════════════════
# 样式常量
# ══════════════════════════════════════════════════════════════════
THIN_BORDER = Border(
    left=Side(style="thin"), right=Side(style="thin"),
    top=Side(style="thin"), bottom=Side(style="thin"),
)
HEADER_FILL  = PatternFill("solid", fgColor="1C2840")
HEADER_FONT  = Font(name="Microsoft YaHei", size=9, bold=True, color="FFFFFF")
TITLE_FONT   = Font(name="Microsoft YaHei", size=12, bold=True, color="000000")
BODY_FONT    = Font(name="Microsoft YaHei", size=9, color="000000")
WARN_FONT    = Font(name="Microsoft YaHei", size=9, color="C0392B")

def _is_blank(v):
    """安全检测值是否为空。pd.NA 不能参与直接的 == / in 比较。"""
    if v is None:
        return True
    if isinstance(v, str) and v == "":
        return True
    try:
        if pd.isna(v):
            return True
    except (TypeError, ValueError):
        pass
    return False


def _fmt(v, ndigits=2):
    if v is None: return ""
    if isinstance(v, float):
        import math
        if math.isnan(v) or math.isinf(v): return ""
        return round(v, ndigits)
    if isinstance(v, (int,)):
        return v
    return str(v)

def _safe_num(v):
    """安全转数值：能转 float 就转，否则原样返回（如字符串列）。"""
    if _is_blank(v):
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return v


def _read_csv(path):
    """安全读 CSV。不存在返回空 DataFrame。"""
    if not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, encoding="utf-8-sig", dtype=str)


def _read_json(path):
    """安全读 JSON。不存在返回空 dict。"""
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _style_sheet(ws, headers, rows, title="", col_widths=None):
    """统一写入 + 样式化工作表。"""
    if title:
        ws.merge_cells(start_row=1, start_column=1,
                       end_row=1, end_column=len(headers))
        ws.cell(1, 1, title).font = TITLE_FONT
        ws.cell(1, 1).alignment = Alignment(horizontal="center")
        start_row = 2
    else:
        start_row = 1

    for ci, h in enumerate(headers, 1):
        cell = ws.cell(start_row, ci, h)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.border = THIN_BORDER
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for ri, row in enumerate(rows, start_row + 1):
        for ci, val in enumerate(row, 1):
            cell = ws.cell(ri, ci, _fmt(val) if not isinstance(val, (int, float)) else val)
            cell.font = BODY_FONT
            cell.border = THIN_BORDER
            if isinstance(val, (int, float)):
                cell.alignment = Alignment(horizontal="right")
                cell.number_format = "#,##0.00"
            else:
                cell.alignment = Alignment(horizontal="left", wrap_text=True)

    if col_widths:
        for ci, w in enumerate(col_widths, 1):
            ws.column_dimensions[get_column_letter(ci)].width = w
    else:
        for ci in range(1, len(headers) + 1):
            max_len = min(len(str(headers[ci - 1])) + 2, 50)
            ws.column_dimensions[get_column_letter(ci)].width = max_len

    ws.freeze_panes = f"A{start_row + 1}"
    ws.auto_filter.ref = ws.dimensions


# ══════════════════════════════════════════════════════════════════
# 1. 计划基础表
# ══════════════════════════════════════════════════════════════════
def _sheet1_production_plan(wb, prod: pd.DataFrame, rule_pkg: dict, month: str):
    ws = wb.active
    ws.title = "1.计划基础表"

    headers = ["产品名称", "计划日产量", "计划月产量", "单位", "计划天数", "说明"]
    rows = []
    days = 31

    if not prod.empty:
        pm = prod[prod["month"] == month]
        if not pm.empty:
            for _, r in pm.iterrows():
                pn = r.get("product_name", "")
                daily = float(r.get("planned_daily_output", r.get("planned_output", 0)))
                monthly = float(r.get("planned_month_output", 0))
                days = int(float(r.get("plan_days", 31)))
                rows.append([pn, _fmt(daily, 1), _fmt(monthly, 1), "t/月", days,
                             f"日产量={daily:.1f} t/天 | 计划天数={days}"])

    rows.append([])
    rows.append(["目标月份", month, "", "", "", ""])
    rows.append(["计划天数", days, "", "天", "", ""])

    # 检修信息
    rows.append([])
    rows.append(["[检修信息]", "", "", "", "", ""])
    for hc in rule_pkg.get("hard_constraints", []):
        if "mtce" in str(hc.get("constraint_id", "")).lower():
            rows.append([
                hc.get("variable", ""), hc.get("value", ""), "",
                hc.get("unit", ""), "", hc.get("reason", "")
            ])

    # 场景标签
    tags = rule_pkg.get("scenario_tags", [])
    if tags:
        rows.append([])
        rows.append(["[场景标签]", ", ".join(tags), "", "", "", ""])

    _style_sheet(ws, headers, rows, f"月度计划基础表 —— {month}",
                 col_widths=[18, 16, 18, 8, 10, 45])


# ══════════════════════════════════════════════════════════════════
# 2. 预算指标基准表（优先读新文件，fallback 旧文件）
# ══════════════════════════════════════════════════════════════════
def _sheet2_indicators(wb, baseline: pd.DataFrame, month: str):
    ws = wb.create_sheet("2.预算指标基准表")

    if baseline.empty:
        ws.cell(1, 1, "无数据（来源: baseline_indicator_results）").font = BODY_FONT
        return

    # 新字段名优先，旧字段兼容
    headers_map = [
        ("item_id", "条目ID"),
        ("item_name", "名称"),
        ("media", "介质"),
        ("process", "工序"),
        ("base_product", "基准产品"),
        ("indicator_unit", "指标单位"),
        ("last_year_same_month_indicator", "去年同月指标",
         "last_year_same_month"),
        ("recent_3m_avg_indicator", "近3月均值",
         "recent_3m_avg"),
        ("advanced_indicator", "先进值",
         "advanced_value"),
        ("p10_indicator", "P10", "p10"),
        ("p50_indicator", "P50", "p50"),
        ("p90_indicator", "P90", "p90"),
        ("recommended_lower_indicator", "建议下限",
         "recommended_lower"),
        ("recommended_upper_indicator", "建议上限",
         "recommended_upper"),
        ("base_indicator", "预算基准",
         "base_value"),
        ("confidence_level", "置信度"),
        ("scenario_adjustment", "场景修正"),
        ("explanation", "说明"),
    ]

    display_headers = [h[1] for h in headers_map]
    rows = []

    for _, r in baseline.iterrows():
        row_vals = []
        for hm in headers_map:
            col_name = hm[0]
            # fallback 列名
            fallback_cols = []
            if len(hm) > 2:
                fallback_cols.append(hm[2])
            # 尝试取
            v = r.get(col_name, "")
            if _is_blank(v):
                for fb in fallback_cols:
                    v = r.get(fb, "")
                    if not _is_blank(v):
                        break
            row_vals.append(_fmt(_safe_num(v) if not _is_blank(v) else None) if not _is_blank(v) else "")
        rows.append(row_vals)

    _style_sheet(ws, display_headers, rows,
                 f"预算指标基准表（来源: baseline_indicator_results）—— {month}",
                 col_widths=[16, 20, 8, 12, 10, 12, 12, 12, 12, 10, 10, 10, 10, 10, 12, 10, 30, 50])


# ══════════════════════════════════════════════════════════════════
# 3. 指标到月量换算表
# ══════════════════════════════════════════════════════════════════
def _sheet3_quantities(wb, quantities: pd.DataFrame, month: str):
    ws = wb.create_sheet("3.指标到月量换算表")

    if quantities.empty:
        ws.cell(1, 1, "无数据").font = BODY_FONT
        return

    headers = [
        "条目ID", "名称", "介质", "工序",
        "预算指标", "指标单位", "计划产量(t)", "月量", "量单位",
        "换算公式", "方法", "置信度", "警告",
    ]
    cols = [
        "item_id", "item_name", "media", "process",
        "base_indicator", "indicator_unit", "planned_month_output",
        "monthly_quantity", "quantity_unit",
        "calculation_formula", "calculation_method",
        "confidence_level", "warning",
    ]

    rows = []
    for _, r in quantities.iterrows():
        row_vals = []
        for c in cols:
            v = r.get(c, "")
            try:
                v = _safe_num(v)
            except: pass
            row_vals.append(_fmt(v) if isinstance(v, (int, float)) else str(v) if v not in ("", None) else "")
        rows.append(row_vals)

    _style_sheet(ws, headers, rows, f"指标到月量换算 —— {month}",
                 col_widths=[16, 22, 8, 10, 12, 10, 14, 14, 10, 45, 16, 8, 35])


# ══════════════════════════════════════════════════════════════════
# 4. 煤气电力平衡表
# ══════════════════════════════════════════════════════════════════
def _sheet4_balance(wb, balance: dict, month: str):
    ws = wb.create_sheet("4.煤气电力平衡表")

    headers = ["类别", "项目", "数值", "单位", "备注"]
    rows = []

    # ── 煤气平衡 ──────────────────────────────────────────
    gb = balance.get("gas_balance", {})
    for gas in ("BFG", "COG", "LDG"):
        g = gb.get(gas, {})
        if not g:
            rows.append([f"[{gas}煤气]", "无数据", "", "", ""])
            continue

        rows.append([f"[{gas}煤气]", f"来源: {balance['month']}", "", "", ""])
        # 汇总行
        for key, label in [("source_total", "发生总量"), ("process_demand_total", "工序消耗合计"),
                           ("available_for_dispatch", "可用余量"), ("flare_limit", "放散上限")]:
            v = g.get(key)
            if v is not None:
                rows.append([gas, label, _fmt(v), g.get("unit", "m³/月"), ""])

        # breakdown 明细
        bd = g.get("breakdown", [])
        if bd:
            rows.append([gas, "--- 明细 ---", "", "", ""])
            for b in bd:
                role = b.get("role", "")
                iid  = b.get("item_id", "")
                qty  = b.get("quantity", 0)
                role_cn = {"source": "来源", "demand": "工序消耗", "sink": "去向",
                           "storage": "储存", "external": "外购/外售"}
                rows.append([gas, f"  {iid}", _fmt(qty), g.get("unit", ""),
                             f"角色: {role_cn.get(role, role)}"])

        rows.append([])

    # ── 电力平衡 ─────────────────────────────────────────
    pb = balance.get("power_balance", {})
    rows.append(["[电力平衡]", f"来源: {balance['month']}", "", "", ""])
    power_keys = [
        ("total_demand_mwh", "总需求"),
        ("fixed_generation_mwh", "固定发电(TRT+CDQ)"),
        ("gas_power_potential_mwh", "煤气发电潜力"),
        ("capped_gas_power_mwh", "容量限制后"),
        ("purchase_required_before_optimization_mwh", "优化前外购缺口"),
        ("self_sufficiency_rate_before_optimization", "自给率(优化前)"),
    ]
    for key, label in power_keys:
        v = pb.get(key)
        if v is not None:
            if "rate" in key:
                rows.append(["电力", label, f"{v*100:.1f}%", "", ""])
            else:
                rows.append(["电力", label, _fmt(v), "MWh/月", ""])

    # 需求明细
    detail = pb.get("detail", {})
    dd = detail.get("demand_breakdown_mwh", {})
    if dd:
        rows.append(["电力", "--- 需求明细 ---", "", "", ""])
        for k, v in sorted(dd.items()):
            rows.append(["电力", f"  {k}", _fmt(v), "MWh/月", ""])

    rows.append([])

    # ── Warnings ──────────────────────────────────────────
    for w in balance.get("warnings", []):
        rows.append(["警告", str(w), "", "", ""])

    # ── data_quality ──────────────────────────────────────
    dq = balance.get("data_quality", {})
    if dq:
        missing = dq.get("missing_quantity_items", [])
        fallback = dq.get("fallback_items", [])
        if missing:
            rows.append(["数据质量", f"缺失月量条目: {len(missing)}个", "", "", ", ".join(missing)])
        if fallback:
            rows.append(["数据质量", f"Fallback条目: {len(fallback)}个", "", "", ", ".join(fallback)])

    _style_sheet(ws, headers, rows, f"煤气电力平衡表 —— {month}",
                 col_widths=[14, 28, 16, 12, 40])


# ══════════════════════════════════════════════════════════════════
# 5. 能源去向优化表
# ══════════════════════════════════════════════════════════════════
def _sheet5_optimization(wb, opt_result: dict, month: str):
    ws = wb.create_sheet("5.能源去向优化表")

    headers = ["类别", "项目", "优化值", "单位", "备注"]
    rows = []

    # ── 决策变量 ─────────────────────────────────────────
    dv = opt_result.get("decision_variables", {})
    rows.append(["[决策变量]", "", "", "", f"引擎: {opt_result.get('meta',{}).get('engine','?')}"])
    for name, d in sorted(dv.items()):
        if isinstance(d, dict):
            rows.append(["决策变量", name, _fmt(d.get("value")), d.get("unit", ""), ""])

    rows.append([])

    # ── 煤气分配 ─────────────────────────────────────────
    gb = opt_result.get("gas_balance", {})
    for gas in ("BFG", "COG", "LDG"):
        g = gb.get(gas, {})
        if not g:
            continue
        rows.append([f"[{gas}去向]", "", "", "", ""])
        for k, v in g.items():
            if k in ("unit", "breakdown"):
                continue
            if isinstance(v, (int, float)):
                label = {"available": "可用量", "to_power": "送发电", "to_flare": "放散",
                         "to_storage": "库存变化", "to_LNG": "送LNG",
                         "LNG_yield_rate": "LNG产率", "utilization_rate": "利用率"}.get(k, k)
                rows.append([gas, label, _fmt(v),
                             "m³/月" if "rate" not in k else ("t/m³" if "LNG_yield" in k else "%"),
                             ""])
        rows.append([])

    # ── 电力平衡 ─────────────────────────────────────────
    pb = opt_result.get("power_balance", {})
    rows.append(["[电力平衡]", "", "", "", ""])
    for k, v in pb.items():
        if k == "unit": continue
        if isinstance(v, (int, float)):
            label = {
                "demand_total": "总需求", "gas_power_generation": "煤气发电",
                "TRT_CDQ_generation": "TRT+CDQ", "total_self_gen": "自发电合计",
                "p_gen_65": "65MW出力", "p_gen_80": "80MW出力",
                "purchase": "外购电", "sell": "上网电",
                "self_sufficiency": "自给率",
            }.get(k, k)
            if "sufficiency" in k or "rate" in k:
                rows.append(["电力", label, f"{v*100:.1f}%", "", ""])
            else:
                rows.append(["电力", label, _fmt(v), "MWh/月", ""])

    rows.append([])

    # ── LNG ──────────────────────────────────────────────
    lng = opt_result.get("lng_summary", {})
    if lng:
        rows.append(["[LNG]", "", "", "", ""])
        for k, v in lng.items():
            if k == "unit": continue
            if isinstance(v, (int, float)):
                label = {"COG_to_LNG": "COG送LNG用气", "LNG_production_t": "LNG产量",
                         "LNG_contract_min": "合同底线", "LNG_capacity_limit": "产能上限",
                         "historical_LNG_prod_t": "历史LNG产量"}.get(k, k)
                unit = "m³/月" if "COG" in k else "t/月"
                rows.append(["LNG", label, _fmt(v), unit, ""])

    rows.append([])

    # ── 经济/碳排 ────────────────────────────────────────
    eco = opt_result.get("economic_summary", {})
    rows.append(["[经济效益]", "", "", eco.get("unit", "万元/月"), ""])
    for k, v in eco.items():
        if k == "unit": continue
        label = {"purchase_cost_wan": "外购电成本", "sell_revenue_wan": "上网收益",
                 "LNG_revenue_wan": "LNG收益", "flare_cost_wan": "放散惩罚",
                 "net_cost_wan": "净成本"}.get(k, k)
        rows.append(["经济", label, _fmt(v), eco.get("unit", ""), ""])

    co2 = opt_result.get("carbon_summary", {})
    rows.append(["[碳排放]", "", "", co2.get("unit", "tCO₂/月"), ""])
    for k, v in co2.items():
        if k == "unit": continue
        label = {"co2_purchase": "外购电碳排", "co2_flare": "放散碳排",
                 "co2_total": "合计"}.get(k, k)
        rows.append(["碳排", label, _fmt(v), co2.get("unit", ""), ""])

    rows.append([])

    # ── 指标反算摘要 ──────────────────────────────────────
    ind_sum = opt_result.get("indicator_summary", {})
    if ind_sum:
        rows.append(["[指标反算摘要]", "", "", "", ""])
        for k, v in ind_sum.items():
            label = {"total_indicator_items": "指标条目数", "within_range_count": "区间内",
                     "out_of_range_count": "超出区间", "missing_indicator_count": "缺少指标"}.get(k, k)
            rows.append(["指标摘要", label, str(v), "", ""])

    # ── Warnings ──────────────────────────────────────────
    for w in opt_result.get("warnings", []):
        rows.append(["警告", str(w), "", "", ""])

    _style_sheet(ws, headers, rows, f"能源去向优化结果 —— {month}",
                 col_widths=[14, 28, 16, 12, 40])


# ══════════════════════════════════════════════════════════════════
# 6. 优化建议表（增强指标视角）
# ══════════════════════════════════════════════════════════════════
def _sheet6_recommendations(wb, recs: pd.DataFrame, month: str):
    ws = wb.create_sheet("6.优化建议表")

    if recs.empty:
        ws.cell(1, 1, "无建议数据").font = BODY_FONT
        return

    headers = [
        "建议编号", "介质", "对象ID", "对象名称", "建议类型",
        "优化前量", "优化后量", "量变化", "量变化率",
        "优化前指标", "优化后指标", "指标变化", "指标单位",
        "原因", "经济影响(万元)", "碳排影响(tCO₂)", "风险", "需确认",
    ]
    cols = [
        "recommendation_id", "media", "target_item", "target_name", "recommendation_type",
        "before_quantity", "optimized_quantity", "quantity_change", "quantity_change_rate",
        "before_indicator", "optimized_indicator", "indicator_change", "indicator_unit",
        "reason", "economic_impact", "carbon_impact", "risk_impact", "need_manual_confirm",
    ]

    rows = []
    for _, r in recs.iterrows():
        row_vals = []
        for c in cols:
            v = r.get(c, "")
            row_vals.append(_fmt(_safe_num(v) if not _is_blank(v) else None) if not _is_blank(v) else str(v) if v else "")
        rows.append(row_vals)

    _style_sheet(ws, headers, rows, f"优化建议表 —— {month}",
                 col_widths=[18, 6, 18, 16, 16, 14, 14, 12, 10, 12, 12, 12, 10, 38, 14, 14, 8, 8])

    # 高亮需确认的行
    confirm_fill = PatternFill("solid", fgColor="332200")
    for ri, r in enumerate(recs.itertuples(), 3):
        if getattr(r, "need_manual_confirm", "N") == "Y":
            for ci in range(1, len(cols) + 1):
                ws.cell(ri, ci).fill = confirm_fill


# ══════════════════════════════════════════════════════════════════
# 7. 优化后指标反算表（NEW）
# ══════════════════════════════════════════════════════════════════
def _sheet7_optimized_indicators(wb, opt_ind: pd.DataFrame, month: str):
    ws = wb.create_sheet("7.优化后指标反算表")

    if opt_ind.empty:
        ws.cell(1, 1, "无数据（请先运行 plan_optimizer）").font = WARN_FONT
        return

    headers = [
        "条目ID", "名称", "介质", "工序", "基准产品",
        "指标单位", "计划月产量", "优化前指标", "优化前月量",
        "优化后月量", "优化后指标", "指标变化", "变化率",
        "建议下限", "建议上限", "区间内？", "备注",
    ]
    cols = [
        "item_id", "item_name", "media", "process", "base_product",
        "indicator_unit", "planned_month_output", "before_indicator", "before_quantity",
        "optimized_quantity", "optimized_indicator", "indicator_change", "indicator_change_rate",
        "recommended_lower_indicator", "recommended_upper_indicator", "is_within_range", "note",
    ]

    rows = []
    for _, r in opt_ind.iterrows():
        row_vals = []
        for c in cols:
            v = r.get(c, "")
            if c == "is_within_range":
                if v in (True, "True", "true"):
                    v = "是"
                elif v in (False, "False", "false"):
                    v = "否"
                else:
                    v = "-"
            row_vals.append(_fmt(_safe_num(v) if not _is_blank(v) else None) if not _is_blank(v) else str(v) if v else "")
        rows.append(row_vals)

    _style_sheet(ws, headers, rows, f"优化后指标反算 —— {month}",
                 col_widths=[16, 22, 7, 10, 10, 10, 14, 12, 14, 14, 12, 10, 8, 10, 10, 8, 25])

    # 高亮超出区间行
    out_fill = PatternFill("solid", fgColor="331111")
    for ri, r in enumerate(opt_ind.itertuples(), 3):
        is_ok = getattr(r, "is_within_range", True)
        if is_ok == False or is_ok == "False" or is_ok == "false":
            for ci in range(1, len(cols) + 1):
                ws.cell(ri, ci).fill = out_fill


# ══════════════════════════════════════════════════════════════════
# 8. 场景可执行率表
# ══════════════════════════════════════════════════════════════════
def _sheet8_scenario_analysis(wb, month: str):
    ws = wb.create_sheet("8.场景可执行率表")

    # 优先读取 scenario_analysis_result
    scenario_path = SCENARIO_TMPL.format(month=month)
    scenario_data = _read_json(scenario_path)

    if scenario_data and "scenarios" in scenario_data:
        headers = ["场景名称", "严重程度", "描述", "可执行率", "预案说明", "关键指标变化"]
        rows = []
        for s in scenario_data.get("scenarios", []):
            rows.append([
                s.get("name", ""),
                s.get("severity", ""),
                s.get("description", ""),
                s.get("feasibility", "") or s.get("executable_rate", ""),
                s.get("contingency", ""),
                s.get("indicator_changes", ""),
            ])
    else:
        # 内置场景（旧版兼容）
        headers = ["场景名称", "严重程度", "描述", "是否可执行", "预案说明"]
        rows = [
            ("低产量 (-10%)", "中", "铁水产量下降到90%基准，煤气产量同步减少", "可执行", "自动调整发电分配，外购电增加"),
            ("低热值 (-5%)", "中", "BFG热值下降5%，发电量降低", "可执行", "增加COG补充发电比例"),
            ("高电价 (+30%)", "中", "外购电价上升30%，自发电经济性显著提升", "可执行", "最大化自发电，减少外购"),
            ("65MW机组停机", "高", "65MW机组全停，最大发电能力受限", "可执行", "已生成硬约束，由80MW机组和外购电补足"),
            ("高炉检修 (5天)", "高", "高炉休风5天，BFG产量下降15%", "可执行", "BFG指标下调至85%，自动调整"),
            ("冬季采暖", "中", "冬季采暖增加蒸汽需求8-15%", "可执行", "蒸汽/热量指标上调，锅炉补燃增加"),
            ("碳价暴涨 (+200%)", "高", "碳价翻倍，放散惩罚大幅增加", "可执行", "目标权重自动切换，减少放散、多用煤气发电"),
            ("LNG价格暴跌 (-30%)", "低", "LNG外售价下降30%，COG倾向发电", "可执行", "COG→LNG优先级降低，转向发电"),
        ]

    _style_sheet(ws, headers, rows, f"场景可执行率分析 —— {month}",
                 col_widths=[22, 10, 45, 14, 40, 30][:len(headers)])


# ══════════════════════════════════════════════════════════════════
# 9. 规则触发记录
# ══════════════════════════════════════════════════════════════════
def _sheet9_rules(wb, rule_pkg: dict, month: str):
    ws = wb.create_sheet("9.规则触发记录")

    headers = ["类别", "条目", "值/内容", "单位", "说明"]
    ws.merge_cells("A1:E1")
    ws.cell(1, 1, f"规则触发记录 —— {month}").font = TITLE_FONT
    ws.cell(1, 1).alignment = Alignment(horizontal="center")

    row_idx = 3

    # 场景标签
    ws.cell(row_idx, 1, "场景标签").font = HEADER_FONT
    ws.cell(row_idx, 1).fill = HEADER_FILL
    tags = rule_pkg.get("scenario_tags", [])
    for tag in tags:
        row_idx += 1
        ws.cell(row_idx, 1, "场景").font = BODY_FONT
        ws.cell(row_idx, 2, tag).font = BODY_FONT

    row_idx += 2

    # 硬约束
    for ci, h in enumerate(["约束ID", "类型", "变量", "约束值", "单位", "原因"], 1):
        cell = ws.cell(row_idx, ci, h)
        cell.font = HEADER_FONT; cell.fill = HEADER_FILL
        cell.border = THIN_BORDER
    row_idx += 1

    for hc in rule_pkg.get("hard_constraints", []):
        for ci, k in enumerate(["constraint_id", "type", "variable", "value", "unit", "reason"], 1):
            ws.cell(row_idx, ci, str(hc.get(k, ""))).font = BODY_FONT
            ws.cell(row_idx, ci).border = THIN_BORDER
        row_idx += 1

    row_idx += 2

    # 软惩罚
    for ci, h in enumerate(["惩罚ID", "类型", "变量", "惩罚值", "单位", "原因"], 1):
        cell = ws.cell(row_idx, ci, h)
        cell.font = HEADER_FONT; cell.fill = HEADER_FILL
        cell.border = THIN_BORDER
    row_idx += 1

    for sp in rule_pkg.get("soft_penalties", []):
        for ci, k in enumerate(["penalty_id", "type", "item", "penalty", "unit", "reason"], 1):
            ws.cell(row_idx, ci, str(sp.get(k, ""))).font = BODY_FONT
            ws.cell(row_idx, ci).border = THIN_BORDER
        row_idx += 1

    row_idx += 2

    # 目标权重
    for ci, h in enumerate(["权重项", "权重值", "说明"], 1):
        cell = ws.cell(row_idx, ci, h)
        cell.font = HEADER_FONT; cell.fill = HEADER_FILL
        cell.border = THIN_BORDER
    row_idx += 1

    ow = rule_pkg.get("objective_weights", {})
    for k, v in ow.items():
        if not str(k).startswith("_"):
            ws.cell(row_idx, 1, k).font = BODY_FONT
            ws.cell(row_idx, 1).border = THIN_BORDER
            ws.cell(row_idx, 2, str(v)).font = BODY_FONT
            ws.cell(row_idx, 2).border = THIN_BORDER
            row_idx += 1

    row_idx += 2

    # 解释
    ws.cell(row_idx, 1, "规则触发说明").font = HEADER_FONT
    ws.cell(row_idx, 1).fill = HEADER_FILL
    ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=4)
    row_idx += 1
    for exp in rule_pkg.get("explanations", []):
        ws.cell(row_idx, 1, exp).font = BODY_FONT
        ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=4)
        row_idx += 1

    for ci, w in enumerate([16, 16, 30, 12, 10, 50], 1):
        ws.column_dimensions[get_column_letter(ci)].width = w


# ══════════════════════════════════════════════════════════════════
# 主入口
# ══════════════════════════════════════════════════════════════════
def export_monthly_plan(month: str) -> str:
    """
    加载所有数据 → 生成 9 张 Sheet 的 Excel → 返回输出路径。
    优先读新文件，不存在时 fallback。
    """
    os.makedirs(EXCEL_OUTPUT_DIR, exist_ok=True)
    errors = []

    # ── 加载数据 ──────────────────────────────────────────
    prod = _read_csv(PROD_TMPL)

    baseline_path = BASELINE_INDICATOR_TPL.format(month=month)
    if os.path.exists(baseline_path):
        baseline = _read_csv(baseline_path)
    else:
        baseline = pd.DataFrame()
        errors.append(f"缺少 baseline_indicator_results_{month}.csv，请先运行 baseline_service.py --month {month}")

    qty_path = QUANTITY_TMPL.format(month=month)
    quantities = _read_csv(qty_path)
    if quantities.empty:
        errors.append(f"缺少 monthly_quantities_{month}.csv，请先运行 quantity_engine.py --month {month}")

    balance_path = BALANCE_TMPL.format(month=month)
    balance = _read_json(balance_path)
    if not balance:
        errors.append(f"缺少 balance_result_{month}.json，请先运行 balance_engine.py --month {month}")

    opt_path = OPT_TMPL.format(month=month)
    opt_result = _read_json(opt_path)
    if not opt_result:
        errors.append(f"缺少 optimization_result_{month}.json，请先运行 plan_optimizer.py --month {month}")

    rec_path = RECOMMEND_TMPL.format(month=month)
    recs = _read_csv(rec_path)

    opt_ind_path = OPTIMIZED_INDICATOR_TPL.format(month=month)
    opt_ind = _read_csv(opt_ind_path)

    rp_path = RULE_PKG_TMPL.format(month=month)
    rule_pkg = _read_json(rp_path)
    if not rule_pkg:
        rule_pkg = {"scenario_tags": [], "hard_constraints": [],
                         "soft_penalties": [], "explanations": [],
                         "objective_weights": {}, "item_adjustments": []}

    # ── 如果关键文件全缺，打印错误但继续生成空 Excel ─────
    if errors:
        for e in errors:
            print(f"  [WARN] {e}")

    # ── 创建 Excel ──────────────────────────────────────
    wb = Workbook()

    _sheet1_production_plan(wb, prod, rule_pkg, month)
    _sheet2_indicators(wb, baseline, month)
    _sheet3_quantities(wb, quantities, month)
    _sheet4_balance(wb, balance, month)
    _sheet5_optimization(wb, opt_result, month)
    _sheet6_recommendations(wb, recs, month)
    _sheet7_optimized_indicators(wb, opt_ind, month)
    _sheet8_scenario_analysis(wb, month)
    _sheet9_rules(wb, rule_pkg, month)

    # ── 写入 ──────────────────────────────────────────────
    out_path = OUTPUT_TMPL.format(month=month)
    wb.save(out_path)
    return out_path


# ══════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════
def main():
    if sys.stdout.encoding != "utf-8":
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="月度计划优化结果导出 Excel (指标层版 v2)")
    parser.add_argument("--month", required=True, help="目标月份 (YYYY-MM)")
    args = parser.parse_args()

    month = args.month
    out_path = export_monthly_plan(month)

    try:
        from openpyxl import load_workbook
        wb = load_workbook(out_path)
        print("=" * 60)
        print(f"  Export Service v2 — Excel 导出完毕")
        print(f"  目标月份: {month}")
        print(f"  输出文件: {out_path}")
        print(f"  文件大小: {os.path.getsize(out_path)/1024:.1f} KB")
        print("=" * 60)
        print()
        for name in wb.sheetnames:
            ws = wb[name]
            print(f"  [{name}]  {ws.max_row} 行 × {ws.max_column} 列")
        print()
        print("=" * 60)
    except Exception as ex:
        print(f"  [OK] {out_path} ({os.path.getsize(out_path)/1024:.1f} KB)")
        print(f"  (无法用 openpyxl 重新读取验证: {ex})")


if __name__ == "__main__":
    main()
