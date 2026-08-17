#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
demo_data_generator.py
======================
在没有钢厂真实数据的情况下，生成演示用"月度多介质能源计划优化"数据集。

新主线（指标层）：
  1. 企业历史数据包括能源量、产品产量、实际指标；
  2. baseline_service 根据历史指标生成目标月份预算指标基准；
  3. quantity_engine 用 预算指标 × 计划产量 × 计划天数 生成月计划量；
  4. balance_engine 继续用月计划量做煤气、电力等平衡；
  5. plan_optimizer 优化能源去向；
  6. 最后把优化后的量反算成指标，给企业看。

用法：
    cd energy_system
    python services/0_demo_data_generator.py

输出目录：data/demo/
生成文件：
    1. plan_items.csv             计划条目字段映射（新增 indicator_unit, quantity_unit, item_role 等）
    2. production_plan.csv        生产计划（含日产量和月产量）
    3. historical_indicators.csv  历史指标（指标 × 产量 = 月量，24 个月）
    4. maintenance_plan.csv       检修计划（保持兼容）
    5. equipment_boundaries.csv   设备运行边界（保持兼容）
    6. price_contracts.csv        能源价格/合同（保持兼容）
    7. rules.csv                  规则库 CSV 版本（保持兼容）

原则：
    - 随机种子固定，保证可复现
    - 数值量级符合钢铁企业实际
    - value_type 口径：given / intensity / dispatch / fixed_quantity / calculated
    - 指标单位（indicator_unit）与月量单位（quantity_unit）严格分开
"""

import csv
import io
import os
import random
import sys
from datetime import datetime, timedelta

# ══════════════════════════════════════════════════════════════════
# 配置
# ══════════════════════════════════════════════════════════════════
SEED = 42
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "demo")

# ---- 基准日产量（t/天）----
HM_DAILY     = 12800.0   # 铁水
STEEL_DAILY  = 13800.0   # 粗钢
COKE_DAILY   = 5222.4    # 焦炭
SINTER_DAILY = 15385.6   # 烧结矿
BALL_DAILY   = 6336.0    # 球团矿
LIME_DAILY   = 496.8     # 石灰
ROLLED_DAILY = 13027.0   # 轧材

# 标准月天数
DAYS_PER_MONTH = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

# 历史月份范围（24个月）
HISTORY_START_YR, HISTORY_START_MO = 2025, 1
HISTORY_END_YR,   HISTORY_END_MO   = 2026, 12

# 计划月份范围
PLAN_START_YR, PLAN_START_MO = 2026, 1
PLAN_END_YR,   PLAN_END_MO   = 2026, 12


# ══════════════════════════════════════════════════════════════════
# 产品基准日产量查找表
# ══════════════════════════════════════════════════════════════════
PRODUCT_BASE_DAILY = {
    "铁水":    HM_DAILY,
    "粗钢":    STEEL_DAILY,
    "焦炭":    COKE_DAILY,
    "烧结矿":  SINTER_DAILY,
    "球团矿":  BALL_DAILY,
    "石灰":    LIME_DAILY,
    "轧材":    ROLLED_DAILY,
}

# 产品名 → plan_items 中的 item_id
PRODUCT_TO_ITEM_ID = {
    "铁水":   "mat_hm",
    "粗钢":   "mat_steel",
    "焦炭":   "mat_coke",
    "烧结矿": "mat_sinter",
    "球团矿": "mat_ball",
    "石灰":   "mat_lime",
    "轧材":   "mat_rolled",
}


# ══════════════════════════════════════════════════════════════════
# 所有计划条目定义（小而完整的第一版）
# ══════════════════════════════════════════════════════════════════
# 字段含义见文件头部注释及 generate_plan_items() 的 header
PLAN_ITEMS_DEF = [
    # ──────────────────────────────────────────────────────────
    # A. 生产计划类 production —— 企业直接给定量
    # ──────────────────────────────────────────────────────────
    dict(item_id="mat_hm",      sheet_name="物料流", media="物料",  category="主流程",
         process="高炉",   item_name="铁水产量",    indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="高炉铁水产量，企业月度生产计划给定"),

    dict(item_id="mat_steel",   sheet_name="物料流", media="物料",  category="主流程",
         process="转炉",   item_name="粗钢产量",    indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="转炉粗钢产量，企业月度生产计划给定"),

    dict(item_id="mat_coke",    sheet_name="物料流", media="物料",  category="主流程",
         process="焦化",   item_name="焦炭产量",    indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="焦化焦炭产量"),

    dict(item_id="mat_sinter",  sheet_name="物料流", media="物料",  category="主流程",
         process="烧结",  item_name="烧结矿产量",  indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="烧结矿产量"),

    dict(item_id="mat_ball",    sheet_name="物料流", media="物料",  category="主流程",
         process="回转窑", item_name="球团矿产量",  indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="球团矿产量"),

    dict(item_id="mat_lime",    sheet_name="物料流", media="物料",  category="主流程",
         process="麦窑",   item_name="石灰产量",    indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="石灰产量"),

    dict(item_id="mat_rolled",  sheet_name="物料流", media="物料",  category="主流程",
         process="轧线",   item_name="轧材产量",    indicator_name="",              indicator_unit="",
         quantity_unit="t/月",   base_product="",       base_product_unit="",
         value_type="given",     item_role="production",          balance_media="物料",
         balance_role="none",    editable_flag="Y", optimizable_flag="N",
         required_flag="Y",      evaluation_flag="N", default_weight=1.0,
         description="轧材/商品材产量"),

    # ──────────────────────────────────────────────────────────
    # B. 煤气发生/回收指标 generation_intensity（平衡角色 source）
    # ──────────────────────────────────────────────────────────
    dict(item_id="gas_gen_bfg",  sheet_name="煤气", media="BFG", category="煤气发生",
         process="高炉",   item_name="BFG发生量",      indicator_name="BFG发生指标",
         indicator_unit="m3/t铁",         quantity_unit="m3/月",
         base_product="铁水",             base_product_unit="t",
         value_type="intensity",          item_role="generation_intensity",
         balance_media="BFG",             balance_role="source",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=1.0,
         description="高炉煤气发生指标，单位：m³/t铁"),

    dict(item_id="gas_gen_cog",  sheet_name="煤气", media="COG", category="煤气发生",
         process="焦化",   item_name="COG发生量",      indicator_name="COG发生指标",
         indicator_unit="m3/t焦炭",       quantity_unit="m3/月",
         base_product="焦炭",             base_product_unit="t",
         value_type="intensity",          item_role="generation_intensity",
         balance_media="COG",             balance_role="source",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=1.0,
         description="焦炉煤气发生指标，单位：m³/t焦炭"),

    dict(item_id="gas_gen_ldg",  sheet_name="煤气", media="LDG", category="煤气发生",
         process="转炉",   item_name="LDG回收量",      indicator_name="LDG回收指标",
         indicator_unit="m3/t钢",         quantity_unit="m3/月",
         base_product="粗钢",             base_product_unit="t",
         value_type="intensity",          item_role="generation_intensity",
         balance_media="LDG",             balance_role="source",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=1.0,
         description="转炉煤气回收指标，单位：m³/t钢"),

    # ──────────────────────────────────────────────────────────
    # C. 煤气消耗指标 consumption_intensity（平衡角色 demand）
    # ──────────────────────────────────────────────────────────
    dict(item_id="gas_blast_bfg", sheet_name="煤气", media="BFG", category="工艺消耗",
         process="高炉",   item_name="热风炉BFG消耗",    indicator_name="热风炉BFG消耗指标",
         indicator_unit="m3/t铁",         quantity_unit="m3/月",
         base_product="铁水",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="BFG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.9,
         description="高炉热风炉BFG消耗指标"),

    dict(item_id="gas_blast_cog", sheet_name="煤气", media="COG", category="工艺消耗",
         process="高炉",   item_name="热风炉COG消耗",    indicator_name="热风炉COG消耗指标",
         indicator_unit="m3/t铁",         quantity_unit="m3/月",
         base_product="铁水",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="COG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="N",
         evaluation_flag="N", default_weight=0.1,
         description="高炉热风炉COG消耗指标"),

    dict(item_id="gas_sinter_cog",sheet_name="煤气", media="COG", category="工艺消耗",
         process="烧结",  item_name="烧结COG消耗",       indicator_name="烧结COG消耗指标",
         indicator_unit="m3/t烧结矿",     quantity_unit="m3/月",
         base_product="烧结矿",           base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="COG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.7,
         description="烧结工序COG消耗指标"),

    dict(item_id="gas_rotary_bfg",sheet_name="煤气", media="BFG", category="工艺消耗",
         process="回转窑", item_name="回转窑BFG消耗",    indicator_name="回转窑BFG消耗指标",
         indicator_unit="m3/t球团矿",     quantity_unit="m3/月",
         base_product="球团矿",           base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="BFG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.5,
         description="回转窑/球团BFG消耗指标"),

    dict(item_id="gas_rotary_cog",sheet_name="煤气", media="COG", category="工艺消耗",
         process="回转窑", item_name="回转窑COG消耗",    indicator_name="回转窑COG消耗指标",
         indicator_unit="m3/t球团矿",     quantity_unit="m3/月",
         base_product="球团矿",           base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="COG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.3,
         description="回转窑/球团COG消耗指标"),

    dict(item_id="gas_lime_bfg",  sheet_name="煤气", media="BFG", category="工艺消耗",
         process="麦窑",   item_name="麦窑BFG消耗",       indicator_name="麦窑BFG消耗指标",
         indicator_unit="m3/t石灰",       quantity_unit="m3/月",
         base_product="石灰",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="BFG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.5,
         description="麦窑BFG消耗指标"),

    dict(item_id="gas_lime_cog",  sheet_name="煤气", media="COG", category="工艺消耗",
         process="麦窑",   item_name="麦窑COG消耗",       indicator_name="麦窑COG消耗指标",
         indicator_unit="m3/t石灰",       quantity_unit="m3/月",
         base_product="石灰",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="COG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.5,
         description="麦窑COG消耗指标"),

    dict(item_id="gas_lime_ldg",  sheet_name="煤气", media="LDG", category="工艺消耗",
         process="麦窑",   item_name="麦窑LDG消耗",       indicator_name="麦窑LDG消耗指标",
         indicator_unit="m3/t石灰",       quantity_unit="m3/月",
         base_product="石灰",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="LDG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.3,
         description="麦窑LDG消耗指标"),

    dict(item_id="gas_bof_cog",   sheet_name="煤气", media="COG", category="工艺消耗",
         process="转炉",   item_name="转炉COG消耗",       indicator_name="转炉COG消耗指标",
         indicator_unit="m3/t钢",         quantity_unit="m3/月",
         base_product="粗钢",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="COG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="N",
         evaluation_flag="N", default_weight=0.3,
         description="转炉工序COG消耗指标"),

    dict(item_id="gas_rolling_bfg",sheet_name="煤气", media="BFG", category="工艺消耗",
         process="轧线",   item_name="轧线加热炉BFG消耗", indicator_name="轧线BFG消耗指标",
         indicator_unit="m3/t材",         quantity_unit="m3/月",
         base_product="轧材",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="BFG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.8,
         description="轧线加热炉BFG消耗指标"),

    dict(item_id="gas_rolling_cog",sheet_name="煤气", media="COG", category="工艺消耗",
         process="轧线",   item_name="轧线加热炉COG消耗", indicator_name="轧线COG消耗指标",
         indicator_unit="m3/t材",         quantity_unit="m3/月",
         base_product="轧材",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="COG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.7,
         description="轧线加热炉COG消耗指标"),

    dict(item_id="gas_rolling_ldg",sheet_name="煤气", media="LDG", category="工艺消耗",
         process="轧线",   item_name="轧线加热炉LDG消耗", indicator_name="轧线LDG消耗指标",
         indicator_unit="m3/t材",         quantity_unit="m3/月",
         base_product="轧材",             base_product_unit="t",
         value_type="intensity",          item_role="consumption_intensity",
         balance_media="LDG",             balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.6,
         description="轧线加热炉LDG消耗指标"),

    # ──────────────────────────────────────────────────────────
    # D. 电耗指标 power_consumption_intensity（平衡角色 demand）
    # ──────────────────────────────────────────────────────────
    dict(item_id="elec_sinter",  sheet_name="电力", media="电力", category="工艺耗电",
         process="烧结",  item_name="烧结电耗",        indicator_name="烧结电耗指标",
         indicator_unit="kWh/t烧结矿",   quantity_unit="kWh/月",
         base_product="烧结矿",          base_product_unit="t",
         value_type="intensity",         item_role="power_consumption_intensity",
         balance_media="电力",           balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.6,
         description="烧结机电耗指标"),

    dict(item_id="elec_bf",      sheet_name="电力", media="电力", category="工艺耗电",
         process="高炉",  item_name="高炉电耗",        indicator_name="高炉电耗指标",
         indicator_unit="kWh/t铁",       quantity_unit="kWh/月",
         base_product="铁水",            base_product_unit="t",
         value_type="intensity",         item_role="power_consumption_intensity",
         balance_media="电力",           balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.7,
         description="高炉电耗指标"),

    dict(item_id="elec_bof",     sheet_name="电力", media="电力", category="工艺耗电",
         process="转炉",  item_name="转炉+连铸电耗",   indicator_name="转炉+连铸电耗指标",
         indicator_unit="kWh/t钢",       quantity_unit="kWh/月",
         base_product="粗钢",            base_product_unit="t",
         value_type="intensity",         item_role="power_consumption_intensity",
         balance_media="电力",           balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.7,
         description="转炉+连铸电耗指标"),

    dict(item_id="elec_rolling", sheet_name="电力", media="电力", category="工艺耗电",
         process="轧线",  item_name="轧线电耗",        indicator_name="轧线电耗指标",
         indicator_unit="kWh/t材",       quantity_unit="kWh/月",
         base_product="轧材",            base_product_unit="t",
         value_type="intensity",         item_role="power_consumption_intensity",
         balance_media="电力",           balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.7,
         description="轧线电耗指标"),

    dict(item_id="elec_coking",  sheet_name="电力", media="电力", category="工艺耗电",
         process="焦化",  item_name="焦化电耗",        indicator_name="焦化电耗指标",
         indicator_unit="kWh/t焦炭",     quantity_unit="kWh/月",
         base_product="焦炭",            base_product_unit="t",
         value_type="intensity",         item_role="power_consumption_intensity",
         balance_media="电力",           balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.5,
         description="焦化电耗指标"),

    dict(item_id="elec_aux",     sheet_name="电力", media="电力", category="工艺耗电",
         process="公辅",  item_name="公辅电耗",        indicator_name="公辅电耗指标",
         indicator_unit="kWh/t总产量",   quantity_unit="kWh/月",
         base_product="总",              base_product_unit="t",
         value_type="intensity",         item_role="power_consumption_intensity",
         balance_media="电力",           balance_role="demand",
         editable_flag="Y", optimizable_flag="N", required_flag="Y",
         evaluation_flag="Y", default_weight=0.5,
         description="公辅系统电耗指标（按总产量）"),

    # ──────────────────────────────────────────────────────────
    # E. 能源去向 dispatch_variable
    # ──────────────────────────────────────────────────────────
    # --- 煤气发电 ---
    dict(item_id="gas_to_power_bfg",sheet_name="煤气", media="BFG", category="可优化",
         process="自备电厂",item_name="BFG发电用气",    indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="BFG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=1.0,
         description="BFG送自备电厂发电用气"),

    dict(item_id="gas_to_power_cog",sheet_name="煤气", media="COG", category="可优化",
         process="自备电厂",item_name="COG发电用气",    indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="COG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=1.0,
         description="COG送自备电厂发电用气"),

    dict(item_id="gas_to_power_ldg",sheet_name="煤气", media="LDG", category="可优化",
         process="自备电厂",item_name="LDG发电用气",    indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="LDG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=1.0,
         description="LDG送自备电厂发电用气"),

    # --- COG 送 LNG ---
    dict(item_id="gas_lng_cog",  sheet_name="煤气", media="COG", category="可优化",
         process="LNG站",  item_name="COG送LNG制取",    indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="COG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=0.6,
         description="COG送LNG站制取LNG用气"),

    # --- 放散 ---
    dict(item_id="gas_flare_bfg", sheet_name="煤气", media="BFG", category="可优化",
         process="放散塔", item_name="BFG放散",         indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="BFG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=-1.0,
         description="BFG放散量"),

    dict(item_id="gas_flare_cog", sheet_name="煤气", media="COG", category="可优化",
         process="放散塔", item_name="COG放散",         indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="COG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=-0.8,
         description="COG放散量"),

    dict(item_id="gas_flare_ldg", sheet_name="煤气", media="LDG", category="可优化",
         process="放散塔", item_name="LDG放散",         indicator_name="",
         indicator_unit="",              quantity_unit="m3/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="LDG",            balance_role="sink",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=-0.8,
         description="LDG放散量"),

    # --- 发电 ---
    dict(item_id="elec_gen_65mw", sheet_name="电力", media="电力", category="发电",
         process="65MW机组",item_name="65MW机组发电",   indicator_name="",
         indicator_unit="",              quantity_unit="MWh/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="电力",           balance_role="source",
         editable_flag="N", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=0.8,
         description="65MW机组发电量"),

    dict(item_id="elec_gen_80mw", sheet_name="电力", media="电力", category="发电",
         process="80MW机组",item_name="80MW机组发电",   indicator_name="",
         indicator_unit="",              quantity_unit="MWh/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="电力",           balance_role="source",
         editable_flag="N", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=0.8,
         description="80MW机组发电量"),

    # --- 外购/上网电 ---
    dict(item_id="elec_purchase", sheet_name="电力", media="电力", category="外购",
         process="电网",   item_name="外购电量",        indicator_name="",
         indicator_unit="",              quantity_unit="MWh/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="电力",           balance_role="external",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=-1.0,
         description="外购电量"),

    dict(item_id="elec_sell",    sheet_name="电力", media="电力", category="外售",
         process="电网",   item_name="上网电量",        indicator_name="",
         indicator_unit="",              quantity_unit="MWh/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="电力",           balance_role="external",
         editable_flag="Y", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=0.5,
         description="上网电量"),

    # --- LNG ---
    dict(item_id="lng_production",sheet_name="LNG",  media="LNG",  category="可优化",
         process="LNG站",  item_name="LNG产量",         indicator_name="",
         indicator_unit="",              quantity_unit="t/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="LNG",            balance_role="sink",
         editable_flag="N", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=0.7,
         description="LNG产量"),

    dict(item_id="lng_sale",     sheet_name="LNG",  media="LNG",  category="可优化",
         process="LNG站",  item_name="LNG外售量",       indicator_name="",
         indicator_unit="",              quantity_unit="t/月",
         base_product="",                base_product_unit="",
         value_type="dispatch",          item_role="dispatch_variable",
         balance_media="LNG",            balance_role="external",
         editable_flag="N", optimizable_flag="Y", required_flag="N",
         evaluation_flag="Y", default_weight=0.7,
         description="LNG外售量"),
]

# 构建 item_id → 定义 的快速索引
ITEM_MAP = {d["item_id"]: d for d in PLAN_ITEMS_DEF}


# ══════════════════════════════════════════════════════════════════
# 指标基准值（用于生成历史数据时的随机波动基准）
# ══════════════════════════════════════════════════════════════════
INDICATOR_BASELINE = {
    # 煤气发生指标
    "gas_gen_bfg":      1780.0,    # m³/t铁  (提高: 1600→1780, 增加BFG发电余量)
    "gas_gen_cog":       450.0,    # m³/t焦炭 (提高: 420→450, 确保COG有优化空间)
    "gas_gen_ldg":       115.0,    # m³/t钢  (微调: 110→115)
    # 煤气消耗指标 (COG消耗大幅下调, 企业实际以BFG为主力燃料)
    "gas_blast_bfg":     530.0,    # m³/t铁
    "gas_blast_cog":      30.0,    # m³/t铁 (下调: 40→30)
    "gas_sinter_cog":     10.0,    # m³/t烧结矿 (下调: 26→10, 烧结主要用固体燃料)
    "gas_rotary_bfg":    300.0,    # m³/t球团矿
    "gas_rotary_cog":     25.0,    # m³/t球团矿 (下调: 32→25)
    "gas_lime_bfg":      380.0,    # m³/t石灰
    "gas_lime_cog":       40.0,    # m³/t石灰 (下调: 68→40, 麦窑多用BFG)
    "gas_lime_ldg":       30.0,    # m³/t石灰 (下调: 45→30)
    "gas_bof_cog":        12.0,    # m³/t钢 (大幅下调: 42→12, 转炉COG消耗应很小)
    "gas_rolling_bfg":   400.0,    # m³/t材
    "gas_rolling_cog":    35.0,    # m³/t材 (大幅下调: 125→35, 轧线主要烧BFG+LDG)
    "gas_rolling_ldg":    65.0,    # m³/t材
    # 电耗指标
    "elec_sinter":        58.0,    # kWh/t烧结矿
    "elec_bf":           110.0,    # kWh/t铁 (微调: 118→110)
    "elec_bof":           44.0,    # kWh/t钢
    "elec_rolling":       75.0,    # kWh/t材
    "elec_coking":        54.0,    # kWh/t焦炭
    "elec_aux":           28.0,    # kWh/t总产量
}

# dispatch 条目月度基准量（用于生成实际量）
DISPATCH_BASELINE_MONTHLY = {
    "gas_to_power_bfg":  90_000_000,   # m³/月 (大幅提高, 配合BFG余量)
    "gas_to_power_cog":  15_000_000,   # m³/月 (提高, COG余量送往发电)
    "gas_to_power_ldg":  15_000_000,   # m³/月 (提高, LDG余量送往发电)
    "gas_lng_cog":       8_000_000,   # m³/月 (提高, COG制LNG有经济性)
    "gas_flare_bfg":       256_000,   # m³/月
    "gas_flare_cog":        40_000,   # m³/月
    "gas_flare_ldg":        41_500,   # m³/月
    "elec_gen_65mw":        28_000,   # MWh/月 (提高, 配合煤气发电余量)
    "elec_gen_80mw":        35_000,   # MWh/月 (提高)
    "elec_purchase":       110_000,   # MWh/月 (钢铁企业外购电仍占大头)
    "elec_sell":              1_500,   # MWh/月
    "lng_production":         1_680,   # t/月 (800万m³COG × 0.00021)
    "lng_sale":               1_500,   # t/月
}

# intensity 条目对应的 base_product（中文名）
INTENSITY_BASE_PRODUCT = {
    "gas_gen_bfg":       "铁水",
    "gas_gen_cog":       "焦炭",
    "gas_gen_ldg":       "粗钢",
    "gas_blast_bfg":     "铁水",
    "gas_blast_cog":     "铁水",
    "gas_sinter_cog":    "烧结矿",
    "gas_rotary_bfg":    "球团矿",
    "gas_rotary_cog":    "球团矿",
    "gas_lime_bfg":      "石灰",
    "gas_lime_cog":      "石灰",
    "gas_lime_ldg":      "石灰",
    "gas_bof_cog":       "粗钢",
    "gas_rolling_bfg":   "轧材",
    "gas_rolling_cog":   "轧材",
    "gas_rolling_ldg":   "轧材",
    "elec_sinter":       "烧结矿",
    "elec_bf":           "铁水",
    "elec_bof":          "粗钢",
    "elec_rolling":      "轧材",
    "elec_coking":       "焦炭",
    "elec_aux":          "总",
}


# ══════════════════════════════════════════════════════════════════
# 1. plan_items.csv
# ══════════════════════════════════════════════════════════════════
def generate_plan_items():
    """生成扩展后的计划条目元数据表。"""
    header = [
        "item_id", "sheet_name", "media", "category", "process",
        "item_name", "indicator_name", "indicator_unit", "quantity_unit",
        "base_product", "base_product_unit", "value_type", "item_role",
        "balance_media", "balance_role",
        "editable_flag", "optimizable_flag", "required_flag",
        "evaluation_flag", "default_weight", "description"
    ]
    rows = []
    for d in PLAN_ITEMS_DEF:
        rows.append((
            d["item_id"], d["sheet_name"], d["media"], d["category"], d["process"],
            d["item_name"], d["indicator_name"], d["indicator_unit"], d["quantity_unit"],
            d["base_product"], d["base_product_unit"], d["value_type"], d["item_role"],
            d["balance_media"], d["balance_role"],
            d["editable_flag"], d["optimizable_flag"], d["required_flag"],
            d["evaluation_flag"], d["default_weight"], d["description"],
        ))
    write_csv("plan_items.csv", header, rows)


# ══════════════════════════════════════════════════════════════════
# 2. production_plan.csv
# ══════════════════════════════════════════════════════════════════
def generate_production_plan():
    """
    12 个月生产计划（2026-01 ~ 2026-12）。
    明确口径：
      - planned_daily_output  计划日产量 t/天
      - actual_daily_output   实际日产量 t/天
      - planned_month_output  计划月产量 t/月 = planned_daily_output × plan_days
      - actual_month_output   实际月产量 t/月 = actual_daily_output × plan_days
    """
    products = [
        ("铁水",   HM_DAILY,     0.04),
        ("粗钢",   STEEL_DAILY,  0.04),
        ("焦炭",   COKE_DAILY,   0.05),
        ("烧结矿", SINTER_DAILY, 0.06),
        ("球团矿", BALL_DAILY,   0.07),
        ("石灰",   LIME_DAILY,   0.05),
        ("轧材",   ROLLED_DAILY, 0.04),
    ]
    rows = []
    for m in range(1, 13):
        month_str = f"2026-{m:02d}"
        days = DAYS_PER_MONTH[m - 1]

        if m in (1, 2, 12):
            season_factor = random.gauss(0.94, 0.02)
        elif m in (7, 8):
            season_factor = random.gauss(0.93, 0.03)
        else:
            season_factor = 1.0

        for prod_name, base_daily, cv in products:
            planned_daily = base_daily * season_factor * random.gauss(1.0, cv)
            actual_daily  = planned_daily * random.gauss(1.0, 0.03)
            planned_month = planned_daily * days
            actual_month  = actual_daily * days

            rows.append((
                month_str,
                prod_name,
                round(planned_daily, 1),
                round(actual_daily, 1),
                round(planned_month, 1),
                round(actual_month, 1),
                "t/天",
                days,
            ))

    header = [
        "month", "product_name",
        "planned_daily_output", "actual_daily_output",
        "planned_month_output", "actual_month_output",
        "unit", "plan_days"
    ]
    write_csv("production_plan.csv", header, rows)


# ══════════════════════════════════════════════════════════════════
# 辅助：生成某个月的产品产量（返回 dict）
# ══════════════════════════════════════════════════════════════════
def _gen_monthly_outputs(yr: int, mo: int):
    """
    为指定月份生成各产品产量。
    返回: { product_name: {"planned_daily": ..., "actual_daily": ...,
                           "planned_month": ..., "actual_month": ..., "days": ... } }
    """
    days = DAYS_PER_MONTH[mo - 1]
    if mo in (1, 2, 12):
        season_factor = random.gauss(0.94, 0.02)
    elif mo in (7, 8):
        season_factor = random.gauss(0.93, 0.03)
    else:
        season_factor = 1.0

    # 检修月额外降幅
    mtce_months = {"2025-07", "2026-02", "2026-08"}
    month_key = f"{yr}-{mo:02d}"
    mtce_factor = random.gauss(0.85, 0.05) if month_key in mtce_months else 1.0

    result = {}
    for prod_name, base_daily in PRODUCT_BASE_DAILY.items():
        cv = 0.07 if prod_name == "球团矿" else (0.06 if prod_name == "烧结矿" else 0.05 if prod_name in ("焦炭", "石灰") else 0.04)
        planned_daily = base_daily * season_factor * mtce_factor * random.gauss(1.0, cv)
        actual_daily  = planned_daily * random.gauss(1.0, 0.03)
        planned_month = planned_daily * days
        actual_month  = actual_daily * days
        result[prod_name] = {
            "planned_daily":  round(planned_daily, 1),
            "actual_daily":   round(actual_daily, 1),
            "planned_month":  round(planned_month, 1),
            "actual_month":   round(actual_month, 1),
            "days":           days,
        }
    return result


# ══════════════════════════════════════════════════════════════════
# 3. historical_indicators.csv
# ══════════════════════════════════════════════════════════════════
def generate_historical_indicators():
    """
    24 个月历史数据，严格按"指标 × 产量 = 月量"生成。
    覆盖所有 intensity 条目和主要 dispatch 条目。

    对于 value_type=intensity 的条目：
      planned_quantity  = planned_indicator × planned_output
      actual_quantity   = actual_indicator  × actual_output

    对于 dispatch_variable：
      直接生成 planned_quantity / actual_quantity，
      planned_indicator / actual_indicator 留空。
    """
    # 异常月份预设
    abnormal_months = {
        "2025-03": {"gas_flare_bfg": 2.5, "gas_flare_cog": 1.8,
                     "reason": "煤气管网压力波动导致BFG放散增大"},
        "2025-07": {"elec_purchase": 1.6,
                     "reason": "65MW机组检修，外购电增加"},
        "2025-11": {"elec_gen_65mw": 0.6, "elec_gen_80mw": 0.7,
                     "reason": "高炉休风3天，发电量下降"},
        "2026-01": {"lng_production": 0.55, "lng_sale": 0.5,
                     "reason": "LNG装置故障停机10天"},
        "2026-06": {"elec_purchase": 1.5, "gas_flare_bfg": 2.0,
                     "reason": "电网限电+煤气柜满"},
        "2026-08": {"gas_flare_ldg": 3.0,
                     "reason": "LDG回收系统检修，放散增加"},
    }
    maintenance_months = {"2025-07", "2026-02", "2026-08"}

    # ---- 收集所有需要生成 history 的条目 ----
    intensity_items = [d for d in PLAN_ITEMS_DEF if d["value_type"] == "intensity"]
    dispatch_items  = [d for d in PLAN_ITEMS_DEF if d["value_type"] == "dispatch"]

    rows = []

    for yr in range(HISTORY_START_YR, HISTORY_END_YR + 1):
        for mo in range(1, 13):
            if yr == HISTORY_START_YR and mo < HISTORY_START_MO:
                continue
            if yr == HISTORY_END_YR and mo > HISTORY_END_MO:
                continue

            month_str = f"{yr}-{mo:02d}"
            is_winter = mo in (1, 2, 12)
            is_mtce   = month_str in maintenance_months
            ab_info   = abnormal_months.get(month_str, {})

            # 生成当月产品产量
            outputs = _gen_monthly_outputs(yr, mo)

            # 计算"总产量"（用于 elec_aux）
            total_planned = sum(v["planned_month"] for v in outputs.values())
            total_actual  = sum(v["actual_month"]  for v in outputs.values())

            # ---- A. intensity 条目：指标 × 产量 = 月量 ----
            for item in intensity_items:
                iid = item["item_id"]
                bp  = INTENSITY_BASE_PRODUCT.get(iid, "")
                if not bp:
                    continue

                # 获取对应产品产量
                if bp == "总":
                    p_out = total_planned
                    a_out = total_actual
                else:
                    out = outputs.get(bp, {})
                    p_out = out.get("planned_month", 0)
                    a_out = out.get("actual_month",  0)

                # 获取指标基准值
                base_ind = INDICATOR_BASELINE.get(iid, 0)
                if base_ind == 0:
                    continue

                # 季节性调整
                season_ind_factor = 1.0
                if is_winter:
                    if "gas_gen" in iid:
                        season_ind_factor = random.gauss(1.03, 0.02)  # 冬季高炉顺行，发生量高
                    elif "elec" in iid:
                        season_ind_factor = random.gauss(1.05, 0.03)  # 冬季电耗高
                # 检修月对指标的影响（指标本身可能略高，因为设备效率下降）
                mtce_ind_factor = random.gauss(1.02, 0.02) if is_mtce else 1.0

                # 计划指标：基准 × 季节因子 × 检修因子 × 小幅随机
                planned_ind = base_ind * season_ind_factor * mtce_ind_factor * random.gauss(1.0, 0.03)
                # 实际指标：计划指标 × 随机偏差（实际通常有波动）
                actual_ind  = planned_ind * random.gauss(1.0, 0.05)

                # 量 = 指标 × 产量
                planned_qty = planned_ind * p_out
                actual_qty  = actual_ind  * a_out

                is_ab = 0
                reason = ""

                rows.append((
                    month_str,
                    iid,
                    item["item_name"],
                    item["media"],
                    item["process"],
                    bp,
                    round(planned_qty, 1),
                    round(actual_qty, 1),
                    round(p_out, 1),
                    round(a_out, 1),
                    round(planned_ind, 2),
                    round(actual_ind, 2),
                    item["indicator_unit"],
                    item["quantity_unit"],
                    1 if is_mtce else 0,
                    1 if is_winter else 0,
                    is_ab,
                    reason,
                ))

            # ---- B. dispatch 条目：直接给量 ----
            for item in dispatch_items:
                iid = item["item_id"]
                base_qty = DISPATCH_BASELINE_MONTHLY.get(iid, 0)
                if base_qty == 0:
                    continue

                # 季节性调整
                season_qty_factor = 1.0
                if is_winter:
                    if "gas_to_power" in iid or "gas_flare" in iid:
                        season_qty_factor = random.gauss(1.02, 0.03)
                    elif "elec" in iid:
                        season_qty_factor = random.gauss(1.05, 0.03)
                mtce_qty_factor = random.gauss(0.85, 0.05) if is_mtce else 1.0

                # 异常因子
                ab_factor = ab_info.get(iid, 1.0) if isinstance(ab_info, dict) else 1.0
                is_ab = 1 if (iid in ab_info and isinstance(ab_info, dict)) else 0
                reason = ab_info.get("reason", "") if is_ab and isinstance(ab_info, dict) else ""

                planned_qty = base_qty * season_qty_factor * mtce_qty_factor
                actual_qty  = planned_qty * ab_factor * random.gauss(1.0, 0.06)

                rows.append((
                    month_str,
                    iid,
                    item["item_name"],
                    item["media"],
                    item["process"],
                    "",                           # base_product 对于 dispatch 不适用
                    round(planned_qty, 1),
                    round(actual_qty, 1),
                    "",                           # planned_output
                    "",                           # actual_output
                    "",                           # planned_indicator
                    "",                           # actual_indicator
                    "",                           # indicator_unit
                    item["quantity_unit"],
                    1 if is_mtce else 0,
                    1 if is_winter else 0,
                    is_ab,
                    reason,
                ))

    header = [
        "month", "item_id", "item_name", "media", "process",
        "base_product",
        "planned_quantity", "actual_quantity",
        "planned_output", "actual_output",
        "planned_indicator", "actual_indicator",
        "indicator_unit", "quantity_unit",
        "is_maintenance", "is_winter", "is_abnormal", "abnormal_reason"
    ]
    write_csv("historical_indicators.csv", header, rows)


# ══════════════════════════════════════════════════════════════════
# 4. maintenance_plan.csv（保持兼容）
# ══════════════════════════════════════════════════════════════════
def generate_maintenance_plan():
    """年度检修计划。"""
    plans = [
        ("M001", "5#高炉",     "高炉",    "2026-07-01", "2026-07-05",  5,  0.85,
         "gas_gen_bfg,gas_blast_bfg,elec_bf",               "高炉休风检修，BFG产量下降15%"),
        ("M002", "6#高炉",     "高炉",    "2026-02-10", "2026-02-14",  5,  0.85,
         "gas_gen_bfg,gas_blast_bfg,elec_bf",               "高炉休风检修，BFG产量下降15%"),
        ("M003", "1#烧结机",   "烧结",    "2026-08-15", "2026-08-20",  6,  0.67,
         "gas_sinter_cog,elec_sinter",                      "烧结机年修，1台停运"),
        ("M004", "2#烧结机",   "烧结",    "2026-04-10", "2026-04-14",  5,  0.67,
         "gas_sinter_cog,elec_sinter",                      "烧结机中修"),
        ("M005", "65MW机组",   "发电",    "2026-07-01", "2026-07-10", 10,  0.50,
         "elec_gen_65mw,gas_to_power_bfg,gas_to_power_cog", "65MW机组年修"),
        ("M006", "80MW机组",   "发电",    "2026-03-15", "2026-03-20",  6,  0.50,
         "elec_gen_80mw,gas_to_power_bfg,gas_to_power_ldg", "80MW机组中修"),
        ("M007", "LNG装置",    "LNG",     "2026-01-05", "2026-01-14", 10,  0.0,
         "lng_production,lng_sale",                         "LNG装置年度大修"),
        ("M008", "焦化干熄焦", "焦化",    "2026-06-10", "2026-06-12",  3,  0.67,
         "gas_gen_cog",                                     "干熄焦设备检修"),
        ("M009", "1#麦窑",     "石灰",    "2026-09-01", "2026-09-03",  3,  0.50,
         "gas_lime_bfg,gas_lime_cog,gas_lime_ldg",          "麦窑检修"),
        ("M010", "TRT装置",    "发电",    "2026-05-20", "2026-05-22",  3,  0.50,
         "elec_gen_trt",                                    "TRT余压发电装置检修"),
    ]

    header = [
        "month", "equipment_id", "equipment_name", "equipment_type",
        "start_date", "end_date", "days", "availability",
        "affected_items", "description"
    ]
    write_csv("maintenance_plan.csv", header, [
        (p[3][:7],) + p for p in plans
    ])


# ══════════════════════════════════════════════════════════════════
# 5. equipment_boundaries.csv（保持兼容）
# ══════════════════════════════════════════════════════════════════
def generate_equipment_boundaries():
    """设备运行边界：硬约束参数。"""
    rows = [
        ("E001", "5#高炉",     "铁水",  "hot_metal_daily",       3000,  7000, "t/天",   "正常生产", "soft"),
        ("E002", "6#高炉",     "铁水",  "hot_metal_daily",       3000,  7000, "t/天",   "正常生产", "soft"),
        ("E003", "1#烧结机",   "烧结矿","sinter_daily_1",       1500,  5500, "t/天",   "正常生产", "soft"),
        ("E004", "2#烧结机",   "烧结矿","sinter_daily_2",       1500,  5500, "t/天",   "正常生产", "soft"),
        ("E005", "3#烧结机",   "烧结矿","sinter_daily_3",       1500,  5500, "t/天",   "正常生产", "soft"),
        ("E006", "65MW机组",   "电力",  "gen_65mw_output",      25,    65,   "MW",      "在线运行", "hard"),
        ("E007", "80MW机组",   "电力",  "gen_80mw_output",      30,    80,   "MW",      "在线运行", "hard"),
        ("E008", "TRT装置",    "电力",  "gen_trt_output",        5,    12,   "MW",      "高炉正常", "hard"),
        ("E009", "干熄焦发电", "电力",  "gen_cdq_output",       10,    25,   "MW",      "焦化正常", "hard"),
        ("E010", "BFG煤气柜",  "BFG",   "bfg_tank_level",        0, 300000, "m³",      "在线",     "hard"),
        ("E011", "COG煤气柜",  "COG",   "cog_tank_level",        0,  5000,  "m³",      "在线",     "hard"),
        ("E012", "LDG煤气柜",  "LDG",   "ldg_tank_level",        0, 160000, "m³",      "在线",     "hard"),
        ("E013", "LNG装置",    "LNG",   "lng_prod_capacity",     0,   200,  "t/天",    "正常生产", "hard"),
        ("E014", "LNG储罐",    "LNG",   "lng_storage_capacity",  0,  3000,  "t",       "正常",     "hard"),
        ("E015", "BFG放散塔",  "BFG",   "bfg_flare_max",         0, 500000, "m³/天",   "正常",     "soft"),
        ("E016", "LDG放散塔",  "LDG",   "ldg_flare_max",         0, 200000, "m³/天",   "正常",     "soft"),
        ("E017", "外购电接口", "电力",  "power_purchase_max",    0,   800,  "MW",      "电网正常", "hard"),
        ("E018", "上网接口",   "电力",  "power_sell_max",        0,   200,  "MW",      "电网正常", "hard"),
        ("E019", "制氧站",     "氧氮",  "o2_production_max",     0, 80000,  "m³/h",    "正常生产", "hard"),
        ("E020", "补燃锅炉",   "蒸汽",  "boiler_steam_max",      0,   250,  "t/h",     "正常生产", "soft"),
    ]

    header = [
        "equipment_id", "equipment_name", "media", "variable_name",
        "lower_bound", "upper_bound", "unit", "condition", "constraint_type"
    ]
    write_csv("equipment_boundaries.csv", header, rows)


# ══════════════════════════════════════════════════════════════════
# 6. price_contracts.csv（保持兼容）
# ══════════════════════════════════════════════════════════════════
def generate_price_contracts():
    """月度能源价格和合同量约束。"""
    rows = []
    for m in range(1, 13):
        month_str = f"2026-{m:02d}"

        if m in (6, 7, 8):
            elec_price = random.gauss(0.72, 0.03)
        elif m in (1, 2, 12):
            elec_price = random.gauss(0.65, 0.03)
        else:
            elec_price = random.gauss(0.55, 0.03)

        sell_price = random.gauss(0.38, 0.02)
        ng_price   = random.gauss(3.5 + (m in (1,2,12)) * 0.8, 0.2)
        lng_price  = random.gauss(4200, 150)
        lng_cost   = random.gauss(0.75, 0.05)

        base_entries = [
            ("electricity_purchase", "电力", round(elec_price, 4), "元/kWh",  0,      800*24, "外购电价（月度均价）"),
            ("electricity_sell",     "电力", round(sell_price, 4), "元/kWh",  0,      200*24, "上网电价"),
            ("natural_gas",          "天然气",round(ng_price, 2),   "元/m³",   0,      150000, "天然气采购价"),
            ("lng_sale",             "LNG",  round(lng_price, 0),   "元/t",    100,    200,    "LNG外售合同价"),
            ("lng_production_cost",  "LNG",  round(lng_cost, 2),    "元/m³COG",0,      0,      "LNG制取成本（每m³COG）"),
            ("co2",                  "碳",   round(random.gauss(60, 10), 1), "元/tCO₂",0, 0,      "碳交易价格"),
        ]

        for price_type, media, value, unit, min_q, max_q, desc in base_entries:
            rows.append((month_str, price_type, media, value, unit, min_q, max_q, desc))

    header = [
        "month", "price_type", "media", "value", "unit",
        "min_contract_qty", "max_contract_qty", "description"
    ]
    write_csv("price_contracts.csv", header, rows)


# ══════════════════════════════════════════════════════════════════
# 7. rules.csv（保持兼容）
# ══════════════════════════════════════════════════════════════════
def generate_rules():
    """规则库 CSV 版本。"""
    rows = [
        ("A-001", "BFG低热值禁单独锅炉燃烧",     "hard", "BFG", "normal", "BFG热值<2800 kJ/m³",
         "gas_to_power_bfg", "BFG_boiler_ratio_max", "upper_bound", 0, 0, 100, 1,
         "禁止BFG单独作为锅炉燃料，需混合COG提高热值至>2.8MJ/m³"),
        ("A-002", "煤气柜高料位强制送电",         "soft", "BFG", "high_tank","BFG柜料位>80%",
         "gas_to_power_bfg", "elec_gen_total", "lower_bound", 0, 0, 50, 2,
         "增加送电厂煤气量20%，优先消纳余气，防止放散"),
        ("A-003", "煤气柜低料位保护",             "hard", "BFG", "low_tank", "BFG柜料位<15%",
         "gas_flare_bfg", "BFG_flare_ratio_max", "upper_bound", 0, 0.005, 80, 1,
         "禁止放散，提高缓冲要求至25%，保障安全"),
        ("A-004", "BFG放散率控制",                "soft", "BFG", "normal",  "计划BFG放散率>2%",
         "gas_flare_bfg", "BFG_flare_ratio_max", "upper_bound", 0, 0.02, 30, 2,
         "调整电厂负荷或锅炉负荷，优先消纳BFG"),
        ("A-005", "梯级利用优先原则",             "soft", "COG", "normal",  "COG用于低品位加热",
         "gas_rotary_cog,gas_rolling_cog", "COG_boiler_ratio_min", "lower_bound",
         0, 0, 20, 3,
         "优先将高热值COG用于高温工序，BFG用于发电"),
        ("A-006", "COG提氢经济性校验",            "soft", "COG", "high_price","外售氢气价格>COG发电收益×1.2",
         "gas_lng_cog", "lng_production", "lower_bound", 0, 0, 15, 4,
         "经济性好时提高COG送PSA/LNG比例"),
        ("A-007", "TRT发电优先",                  "hard", "电力", "normal",  "高炉正常+TRT可用",
         "elec_gen_trt", "elec_gen_trt", "lower_bound", 0, 288, 80, 1,
         "TRT余压发电优先满负荷，不受其他约束限制"),
        ("B-001", "高炉热风炉优先供气",           "hard", "BFG", "normal",  "高炉正常生产",
         "gas_blast_bfg", "gas_blast_BFG", "lower_bound", 0, 0, 100, 1,
         "热风炉BFG供气量不低于额定需求的95%"),
        ("C-001", "机组最小负荷保护",             "hard", "电力", "normal",  "机组在线运行",
         "elec_gen_65mw,elec_gen_80mw", "unit_min_load", "lower_bound", 0.4, 0, 90, 1,
         "机组负荷率不低于40%额定功率"),
        ("D-001", "分时电价响应",                 "soft", "电力", "peak_hour","外购电价处于高峰时段",
         "elec_purchase", "elec_weight_multiplier", "coefficient", 2.0, 0, 35, 2,
         "高峰时段最大化自发电，减少外购电"),
        ("D-002", "碳配额预算控制",               "soft", "碳",   "tight_carbon","月度碳排放>碳配额×90%",
         "gas_flare_bfg,gas_to_power_bfg", "carbon_weight_multiplier", "coefficient", 1.5, 0, 40, 1,
         "触发减排模式：减少BFG放散，增加煤气发电替代外购"),
        ("D-004", "余电上网时机",                 "soft", "电力", "surplus", "自发电量>厂内需求 且上网电价>成本",
         "elec_sell", "elec_sell", "lower_bound", 0, 0, 20, 3,
         "最大化上网收益，满足厂内需求前提下"),
        ("D-005", "LNG外售优先级",                "soft", "LNG",  "normal",  "LNG纯度>=99% 且外售价格有效",
         "lng_sale", "lng_sale", "lower_bound", 0, 0, 30, 3,
         "优先满足合同量"),
        ("E-001", "能源紧缺预案",                 "hard", "ALL",  "emergency","任意主要能源<需求80%",
         "", "power_purchase_ratio_max", "upper_bound", 0, 0, 100, 1,
         "按优先级削减用能：先非核心→辅助→保障主工序"),
    ]

    header = [
        "rule_id", "rule_name", "rule_type", "media", "scenario",
        "trigger_condition", "affected_items", "affected_variables",
        "constraint_type", "lower_bound", "upper_bound", "penalty_weight",
        "priority", "explanation"
    ]
    write_csv("rules.csv", header, rows)


# ══════════════════════════════════════════════════════════════════
# 工具函数
# ══════════════════════════════════════════════════════════════════
def write_csv(filename: str, header: list, rows: list):
    """写入 CSV 文件到 OUTPUT_DIR。"""
    filepath = os.path.join(OUTPUT_DIR, filename)
    with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)
    print(f"  [OK] {filename}  ({len(rows)} rows)")


# ══════════════════════════════════════════════════════════════════
# 主入口
# ══════════════════════════════════════════════════════════════════
def main():
    # 解决 Windows GBK 控制台中文输出问题
    if sys.stdout.encoding != 'utf-8':
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

    random.seed(SEED)
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    print("=" * 58)
    print("  月度多介质能源计划优化 - Demo 数据集生成器（指标层版）")
    print(f"  输出目录: {OUTPUT_DIR}")
    print(f"  随机种子: {SEED}")
    print("=" * 58)
    print()

    generators = [
        ("1. plan_items.csv (计划条目-指标层扩展)",      generate_plan_items),
        ("2. production_plan.csv (生产计划-日/月产量)",   generate_production_plan),
        ("3. historical_indicators.csv (历史指标-指标×产量)",generate_historical_indicators),
        ("4. maintenance_plan.csv (检修计划)",            generate_maintenance_plan),
        ("5. equipment_boundaries.csv (设备边界)",        generate_equipment_boundaries),
        ("6. price_contracts.csv (价格合同)",             generate_price_contracts),
        ("7. rules.csv (规则库)",                         generate_rules),
    ]

    for label, gen_func in generators:
        print(f"[生成] {label}")
        gen_func()
        print()

    print("=" * 58)
    print("  全部 Demo 数据生成完毕！")
    print(f"  共 7 个文件，位于 {OUTPUT_DIR}/")
    print("=" * 58)

    # 打印统计摘要
    print("\n  文件统计:")
    for fname in ["plan_items.csv", "production_plan.csv",
                  "historical_indicators.csv", "maintenance_plan.csv",
                  "equipment_boundaries.csv", "price_contracts.csv",
                  "rules.csv"]:
        fpath = os.path.join(OUTPUT_DIR, fname)
        with open(fpath, "r", encoding="utf-8-sig") as f:
            lines = sum(1 for _ in f) - 1
        size_kb = os.path.getsize(fpath) / 1024
        print(f"    {fname:<35} {lines:>5} 行  {size_kb:>6.1f} KB")


if __name__ == "__main__":
    main()