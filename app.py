"""
app.py  v4.0  —  月度多介质能源计划优化 Demo 管道 Flask 后端
===========================================================================
项目目录约定:
  data/demo/    输入模板 + 中间结果（7 张 CSV 模板 + 管道各步骤产出）
  outputs/      最终导出 Excel
  static/       新版前端
===========================================================================
"""
from flask import Flask, request, jsonify, send_from_directory
import json
import os
import subprocess
import sys as _sys
import time
import traceback

app = Flask(__name__)

BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
DEMO_DIR     = os.path.join(BASE_DIR, "data", "demo")
OUTPUT_DIR   = os.path.join(BASE_DIR, "outputs")
STATIC_DIR   = os.path.join(BASE_DIR, "static")
PYTHON       = _sys.executable

# ── 基础输入文件 ──────────────────────────────────────────────
INPUT_FILES = [
    "plan_items.csv",
    "production_plan.csv",
    "historical_indicators.csv",
    "maintenance_plan.csv",
    "equipment_boundaries.csv",
    "price_contracts.csv",
    "rules.csv",
]

# ── 月份相关的中间结果文件 ─────────────────────────────────────
MONTH_FILES = [
    "rule_package_{month}.json",
    "baseline_indicator_results_{month}.csv",   # 新版指标输出（优先）
    "baseline_results_{month}.csv",             # 兼容输出
    "monthly_quantities_{month}.csv",
    "balance_result_{month}.json",
    "optimization_result_{month}.json",
    "recommendations_{month}.csv",
    "optimized_indicators_{month}.csv",         # 新增：优化后指标反算
    "scenario_analysis_result_{month}.json",
]

# ── 模块名 → (script, module_label) ───────────────────────────
MODULE_MAP = {
    "rule":        ("services/2_rule_service.py",         "rule"),
    "baseline":    ("services/1_baseline_service.py",     "baseline"),
    "quantity":    ("services/3_quantity_engine.py",      "quantity"),
    "balance":     ("services/4_balance_engine.py",       "balance"),
    "optimize":    ("services/5_plan_optimizer.py",       "optimize"),
    "scenario":    ("services/6_scenario_service.py",     "scenario"),
    "export":      ("services/7_export_service.py",       "export"),
}


# ══════════════════════════════════════════════════════════════
# 辅助函数
# ══════════════════════════════════════════════════════════════

def get_output_path(module: str, month: str) -> str:
    """统一管理各模块输出路径。baseline 优先返回新文件。"""
    paths = {
        "rule":         os.path.join(DEMO_DIR, "output", f"rule_package_{month}.json"),
        "baseline":     os.path.join(DEMO_DIR, "output", f"baseline_indicator_results_{month}.csv"),
        "baseline_legacy": os.path.join(DEMO_DIR, "output", f"baseline_results_{month}.csv"),
        "quantity":     os.path.join(DEMO_DIR, "output", f"monthly_quantities_{month}.csv"),
        "balance":      os.path.join(DEMO_DIR, "output", f"balance_result_{month}.json"),
        "optimize":     os.path.join(DEMO_DIR, "output", f"optimization_result_{month}.json"),
        "recommendations": os.path.join(DEMO_DIR, "output", f"recommendations_{month}.csv"),
        "optimized_indicators": os.path.join(DEMO_DIR, "output", f"optimized_indicators_{month}.csv"),
        "scenario":     os.path.join(DEMO_DIR, "output", f"scenario_analysis_result_{month}.json"),
        "export":       os.path.join(OUTPUT_DIR, f"monthly_energy_plan_optimization_{month}.xlsx"),
    }
    return paths.get(module, "")


def read_csv_json(path: str) -> list:
    """读取 CSV，返回 list[dict]。"""
    import pandas as pd
    if not os.path.exists(path):
        return []
    df = pd.read_csv(path, encoding="utf-8-sig", dtype=str)
    return json.loads(df.to_json(orient="records", force_ascii=False))


def read_json_file(path: str) -> dict:
    """读取 JSON 文件。"""
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def file_info(path: str) -> dict:
    """返回文件元信息。"""
    if not os.path.exists(path):
        return {"exists": False}
    stat = os.stat(path)
    rows = 0
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".csv":
            import pandas as pd
            rows = len(pd.read_csv(path, encoding="utf-8-sig"))
        elif ext == ".json":
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                rows = len(data) if isinstance(data, list) else 1
    except Exception:
        rows = -1
    return {
        "exists": True,
        "rows": rows,
        "size_kb": round(stat.st_size / 1024, 2),
        "modified_time": time.strftime("%Y-%m-%d %H:%M:%S",
                                       time.localtime(stat.st_mtime)),
    }


def run_script(module_name: str, script_filename: str,
               month: str = None, extra_args: list = None) -> dict:
    """subprocess 调用 Python 脚本，返回统一结果。"""
    args = [PYTHON, script_filename]
    if month:
        args.extend(["--month", month])
    if extra_args:
        args.extend(extra_args)

    t0 = time.time()
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            cwd=BASE_DIR, timeout=120,
        )
        duration_ms = round((time.time() - t0) * 1000)
        # 手动 decode，绕过 Windows _readerthread 的 GBK 问题
        stdout = proc.stdout.decode("utf-8", errors="replace") if proc.stdout else ""
        stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
        return {
            "success": proc.returncode == 0,
            "returncode": proc.returncode,
            "duration_ms": duration_ms,
            "stdout": stdout,
            "stderr": stderr,
        }
    except subprocess.TimeoutExpired:
        duration_ms = round((time.time() - t0) * 1000)
        return {
            "success": False,
            "returncode": -1,
            "duration_ms": duration_ms,
            "stdout": "",
            "stderr": "Script timed out (120s)",
        }
    except Exception as e:
        duration_ms = round((time.time() - t0) * 1000)
        return {
            "success": False,
            "returncode": -1,
            "duration_ms": duration_ms,
            "stdout": "",
            "stderr": str(e),
        }


def _ok(module: str, month: str = None, data=None, output_file: str = "",
        message: str = "运行成功", **kwargs) -> dict:
    """构建成功响应。"""
    resp = {"success": True, "module": module}
    if month:
        resp["month"] = month
    if output_file:
        resp["output_file"] = output_file
    if data is not None:
        resp["data"] = data
    resp["message"] = message
    resp.update(kwargs)
    return resp


def _fail(module: str, error: str, month: str = None, **kwargs) -> dict:
    """构建失败响应。"""
    resp = {"success": False, "module": module, "error": error}
    if month:
        resp["month"] = month
    resp.update(kwargs)
    return resp


# ══════════════════════════════════════════════════════════════
# 前端入口
# ══════════════════════════════════════════════════════════════

@app.route("/")
def index():
    """返回 static/index.html。"""
    if os.path.exists(os.path.join(STATIC_DIR, "index.html")):
        return send_from_directory(STATIC_DIR, "index.html")
    return jsonify({
        "service": "月度多介质能源计划优化 Demo 管道",
        "version": "4.1-indicator",
        "docs": "GET /api/status?month=2026-07",
    })


# ══════════════════════════════════════════════════════════════
# 1. GET /api/status
# ══════════════════════════════════════════════════════════════

@app.route("/api/status")
def api_status():
    """检查基础输入文件和当前月份输出文件是否存在。"""
    month = request.args.get("month", "2026-07")

    inputs = {}
    for fname in INPUT_FILES:
        path = os.path.join(DEMO_DIR, fname)
        inputs[fname] = file_info(path)

    outputs = {}
    for fname_tpl in MONTH_FILES:
        fname = fname_tpl.format(month=month)
        path = os.path.join(DEMO_DIR, "output", fname)
        outputs[fname] = file_info(path)

    excel_name = f"monthly_energy_plan_optimization_{month}.xlsx"
    excel_path = os.path.join(OUTPUT_DIR, excel_name)
    outputs[excel_name] = file_info(excel_path)

    all_inputs_ok = all(v.get("exists") for v in inputs.values())
    return jsonify({
        "success": True,
        "module": "status",
        "month": month,
        "inputs_ready": all_inputs_ok,
        "inputs": inputs,
        "outputs": outputs,
    })


# ══════════════════════════════════════════════════════════════
# 2. POST /api/generate_demo
# ══════════════════════════════════════════════════════════════

@app.route("/api/generate_demo", methods=["POST"])
def api_generate_demo():
    """运行 0_demo_data_generator.py 生成 7 张基础模板。"""
    result = run_script("demo", "services/0_demo_data_generator.py")
    if not result["success"]:
        return jsonify(_fail(
            "demo", "Demo 数据生成失败",
            stderr=result["stderr"],
            duration_ms=result["duration_ms"],
        )), 500

    # 收集各文件信息
    files_info = {}
    for fname in INPUT_FILES:
        path = os.path.join(DEMO_DIR, fname)
        files_info[fname] = file_info(path)

    return jsonify(_ok(
        module="demo",
        data={"files": files_info},
        message="Demo 数据生成成功",
        duration_ms=result["duration_ms"],
    ))


# ══════════════════════════════════════════════════════════════
# 3~8. POST /api/run/<module>
# ══════════════════════════════════════════════════════════════

def _run_step(module_key: str):
    """通用步骤运行：运行脚本 → 读取输出 → 返回统一 JSON。"""
    month = (request.get_json() or {}).get("month", "2026-07")
    script, label = MODULE_MAP[module_key]
    output_path = get_output_path(module_key, month)

    # 显式传 --output 给脚本，消除 subprocess cwd 导致的路径偏差
    # 仅对支持 --output 参数的模块传递（rule/baseline/quantity/balance）
    extra_args = None
    if module_key in ("rule", "baseline", "quantity", "balance"):
        extra_args = ["--output", output_path]
        if module_key == "baseline":
            compat_path = get_output_path("baseline_legacy", month)
            extra_args += ["--compat-output", compat_path]

    result = run_script(label, script, month=month, extra_args=extra_args)

    if not result["success"]:
        return jsonify(_fail(
            label, f"{label} 运行失败",
            month=month,
            stderr=result["stderr"],
            duration_ms=result["duration_ms"],
            traceback=result["stderr"][:2000],
        )), 500

    # 读取输出
    ext = os.path.splitext(output_path)[1].lower()
    if ext == ".csv":
        data = read_csv_json(output_path)
    elif ext == ".json":
        data = read_json_file(output_path)
    else:
        data = None

    return jsonify(_ok(
        module=label, month=month,
        data=data, output_file=output_path,
        duration_ms=result["duration_ms"],
    ))


@app.route("/api/run/rule", methods=["POST"])
def api_run_rule():
    return _run_step("rule")


@app.route("/api/run/baseline", methods=["POST"])
def api_run_baseline():
    return _run_step("baseline")


@app.route("/api/run/quantity", methods=["POST"])
def api_run_quantity():
    return _run_step("quantity")


@app.route("/api/run/balance", methods=["POST"])
def api_run_balance():
    return _run_step("balance")


@app.route("/api/run/optimize", methods=["POST"])
def api_run_optimize():
    month = (request.get_json() or {}).get("month", "2026-07")
    script, label = MODULE_MAP["optimize"]
    opt_path = get_output_path("optimize", month)
    rec_path = get_output_path("recommendations", month)
    ind_path = get_output_path("optimized_indicators", month)

    result = run_script(label, script, month=month)

    if not result["success"]:
        return jsonify(_fail(
            label, f"{label} 运行失败",
            month=month,
            stderr=result["stderr"],
            duration_ms=result["duration_ms"],
        )), 500

    opt_data = read_json_file(opt_path)
    rec_data = read_csv_json(rec_path)
    ind_data = read_csv_json(ind_path)

    return jsonify(_ok(
        module=label, month=month,
        data={
            "optimization_result": opt_data,
            "recommendations": rec_data,
            "optimized_indicators": ind_data,
        },
        output_file=opt_path,
        duration_ms=result["duration_ms"],
    ))


@app.route("/api/run/scenario", methods=["POST"])
def api_run_scenario():
    return _run_step("scenario")


# ══════════════════════════════════════════════════════════════
# 9. POST /api/run/export
# ══════════════════════════════════════════════════════════════

@app.route("/api/run/export", methods=["POST"])
def api_run_export():
    month = (request.get_json() or {}).get("month", "2026-07")
    script, label = MODULE_MAP["export"]
    excel_name = f"monthly_energy_plan_optimization_{month}.xlsx"
    excel_path = os.path.join(OUTPUT_DIR, excel_name)

    result = run_script(label, script, month=month)

    if not result["success"]:
        return jsonify(_fail(
            label, f"{label} 运行失败",
            month=month,
            stderr=result["stderr"],
            duration_ms=result["duration_ms"],
        )), 500

    return jsonify(_ok(
        module=label, month=month,
        output_file=excel_path,
        download_url=f"/api/download/{month}",
        file_info=file_info(excel_path),
        duration_ms=result["duration_ms"],
    ))


# ══════════════════════════════════════════════════════════════
# 10. POST /api/run/all
# ══════════════════════════════════════════════════════════════

STEPS_ORDER = ["rule", "baseline", "quantity", "balance",
               "optimize", "scenario", "export"]


@app.route("/api/run/all", methods=["POST"])
def api_run_all():
    """按序运行全部 7 步管道。"""
    body = request.get_json() or {}
    month = body.get("month", "2026-07")

    # 前置检查：基础输入文件
    missing_inputs = []
    for fname in INPUT_FILES:
        if not os.path.exists(os.path.join(DEMO_DIR, fname)):
            missing_inputs.append(fname)
    if missing_inputs:
        return jsonify(_fail(
            "pipeline", f"基础输入文件缺失: {', '.join(missing_inputs)}",
            month=month,
        )), 400

    steps_result = []
    for step_key in STEPS_ORDER:
        script, label = MODULE_MAP[step_key]
        output_path = get_output_path(step_key, month)

        t0 = time.time()
        extra_args = None
        if step_key in ("rule", "baseline", "quantity", "balance"):
            extra_args = ["--output", output_path]
            if step_key == "baseline":
                compat_path = get_output_path("baseline_legacy", month)
                extra_args += ["--compat-output", compat_path]
        run = run_script(label, script, month=month, extra_args=extra_args)

        step_info = {
            "step": label,
            "status": "success" if run["success"] else "failed",
            "duration_ms": run["duration_ms"],
            "output_file": output_path,
        }

        if not run["success"]:
            step_info["error"] = run["stderr"][:500]
            steps_result.append(step_info)
            # 尝试读取已产出的输出（如果有）
            ext = os.path.splitext(output_path)[1].lower()
            if os.path.exists(output_path):
                if ext == ".csv":
                    step_info["data"] = read_csv_json(output_path)
                elif ext == ".json":
                    step_info["data"] = read_json_file(output_path)
            steps_result.append(step_info)
            return jsonify({
                "success": False,
                "module": "pipeline",
                "month": month,
                "error": f"管道在 '{label}' 步骤失败",
                "steps": steps_result,
            }), 500

        # 成功：读取该步骤输出
        ext = os.path.splitext(output_path)[1].lower()
        if os.path.exists(output_path):
            if ext == ".csv":
                step_info["data"] = read_csv_json(output_path)
            elif ext == ".json":
                step_info["data"] = read_json_file(output_path)

        steps_result.append(step_info)

    total_ms = sum(s["duration_ms"] for s in steps_result)
    excel_name = f"monthly_energy_plan_optimization_{month}.xlsx"
    excel_path = os.path.join(OUTPUT_DIR, excel_name)

    return jsonify({
        "success": True,
        "module": "pipeline",
        "month": month,
        "message": f"管道 7 步全部完成，耗时 {total_ms}ms",
        "total_duration_ms": total_ms,
        "download_url": f"/api/download/{month}",
        "output_file": excel_path,
        "file_info": file_info(excel_path),
        "steps": steps_result,
    })


# ══════════════════════════════════════════════════════════════
# 11. GET /api/result/<module>
# ══════════════════════════════════════════════════════════════

RESULT_MODULES = {
    "rule": "rule",
    "baseline": "baseline",
    "quantity": "quantity",
    "balance": "balance",
    "optimize": "optimize",
    "recommendations": "recommendations",
    "optimized_indicators": "optimized_indicators",
    "scenario": "scenario",
}


@app.route("/api/result/<module_name>")
def api_result(module_name: str):
    """读取某模块某月已有结果，不重新运行。"""
    if module_name not in RESULT_MODULES:
        return jsonify(_fail(
            "result", f"未知模块: {module_name}",
        )), 404

    month = request.args.get("month", "2026-07")
    module_key = RESULT_MODULES[module_name]
    path = get_output_path(module_key, month)

    # baseline: 新文件不存在时 fallback 到旧文件
    if not os.path.exists(path) and module_name == "baseline":
        legacy_path = get_output_path("baseline_legacy", month)
        if os.path.exists(legacy_path):
            path = legacy_path

    if not path or not os.path.exists(path):
        return jsonify(_fail(
            module_name, f"{module_name} 结果文件不存在: {path}",
            month=month,
        )), 404

    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        data = read_csv_json(path)
    elif ext == ".json":
        data = read_json_file(path)
    else:
        data = None

    return jsonify(_ok(
        module=module_name, month=month,
        data=data, output_file=path,
        file_info=file_info(path),
        message="读取已有结果（未重新运行）",
    ))


# ══════════════════════════════════════════════════════════════
# 12. GET /api/download/<month>
# ══════════════════════════════════════════════════════════════

@app.route("/api/download/<month>")
def api_download(month: str):
    """下载导出的 Excel 文件。"""
    filename = f"monthly_energy_plan_optimization_{month}.xlsx"
    path = os.path.join(OUTPUT_DIR, filename)
    if not os.path.exists(path):
        return jsonify(_fail(
            "download", f"文件不存在: {filename}",
            month=month,
        )), 404
    return send_from_directory(OUTPUT_DIR, filename, as_attachment=True)


# ══════════════════════════════════════════════════════════════
# 启动
# ══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    os.makedirs(DEMO_DIR, exist_ok=True)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(STATIC_DIR, exist_ok=True)
    print("=" * 56)
    print("  月度多介质能源计划优化 Demo 管道  v4.1-indicator")
    print(f"  DEMO_DIR:  {DEMO_DIR}")
    print(f"  OUTPUT_DIR: {OUTPUT_DIR}")
    print(f"  STATIC_DIR: {STATIC_DIR}")
    print("=" * 56)
    app.run(debug=True, host="0.0.0.0", port=5000)
