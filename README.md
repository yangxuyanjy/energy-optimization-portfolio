# 月度多介质能源计划优化系统

一个面向钢铁企业能源计划场景的全栈演示项目。系统以月度生产计划、历史能源指标、检修安排、设备边界和能源价格为输入，依次完成工况识别、历史基准计算、能源月量换算、煤气—电力平衡、MILP 优化、场景压力测试，并导出 Excel 计划报告。

> 本仓库是作品集展示版本。仓库中的数据为可公开演示的样例数据，不包含企业敏感数据。

## 项目亮点

- 完整的端到端计算链路：从 CSV 计划数据到可下载的 Excel 优化报告
- 多介质协同：覆盖高炉煤气、焦炉煤气、转炉煤气、电力及 LNG 等能源介质
- 数学优化：使用 `scipy.optimize.milp` 求解能源分配与设备运行方案
- 场景分析：对产量、设备可用性、价格等扰动进行压力测试
- 零构建前端：原生 HTML、CSS、JavaScript，无需安装 Node.js
- 模块化后端：各计算步骤既可通过 Flask API 调用，也可单独运行和调试

## 系统流程

```text
基础计划数据
    ↓
工况识别与规则包
    ↓
历史基准计算
    ↓
月度能源量换算
    ↓
煤气—电力平衡
    ↓
MILP 优化求解
    ↓
场景压力测试
    ↓
Excel 报告导出
```

## 技术栈

- 后端：Python 3.10+、Flask
- 数据处理：Pandas、NumPy
- 优化求解：SciPy MILP
- 报告导出：OpenPyXL
- 前端：原生 HTML / CSS / JavaScript

## 目录结构

```text
energy-optimization-portfolio/
├── app.py                    # Flask 服务及 API 入口
├── requirements.txt          # Python 依赖
├── services/                 # 计算与优化模块
│   ├── 0_demo_data_generator.py
│   ├── 1_baseline_service.py
│   ├── 2_rule_service.py
│   ├── 3_quantity_engine.py
│   ├── 4_balance_engine.py
│   ├── 5_plan_optimizer.py
│   ├── 6_scenario_service.py
│   └── 7_export_service.py
├── static/index.html         # 单页 Web 前端
├── data/demo/                # 可直接运行的演示输入模板
│   └── output/               # 管道中间结果（运行时生成）
└── outputs/                  # Excel 报告（运行时生成）
```

## 快速开始

### 1. 创建虚拟环境

```bash
python -m venv .venv
```

Windows PowerShell：

```powershell
.venv\Scripts\Activate.ps1
```

macOS / Linux：

```bash
source .venv/bin/activate
```

### 2. 安装依赖

```bash
python -m pip install -r requirements.txt
```

### 3. 启动服务

```bash
python app.py
```

浏览器访问：<http://127.0.0.1:5000>

页面默认使用 `2026-07` 演示月份。点击“运行全部”即可执行完整优化管道，完成后可下载 Excel 报告。

## 演示输入

`data/demo/` 中包含七张基础输入表：

| 文件 | 用途 |
| --- | --- |
| `plan_items.csv` | 计划条目及指标映射 |
| `production_plan.csv` | 月度生产计划 |
| `historical_indicators.csv` | 历史能源指标 |
| `maintenance_plan.csv` | 设备检修安排 |
| `equipment_boundaries.csv` | 设备能力和运行边界 |
| `price_contracts.csv` | 能源价格与合同参数 |
| `rules.csv` | 工况识别与约束规则 |

如需重新生成演示模板，可在服务启动后调用：

```bash
curl -X POST http://127.0.0.1:5000/api/generate_demo
```

## 主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/status?month=2026-07` | 检查输入和输出状态 |
| POST | `/api/generate_demo` | 生成演示数据 |
| POST | `/api/run/rule` | 生成工况规则包 |
| POST | `/api/run/baseline` | 计算历史基准 |
| POST | `/api/run/quantity` | 换算月度能源量 |
| POST | `/api/run/balance` | 执行煤气—电力平衡 |
| POST | `/api/run/optimize` | 运行 MILP 优化 |
| POST | `/api/run/scenario` | 执行场景分析 |
| POST | `/api/run/export` | 导出 Excel 报告 |
| POST | `/api/run/all` | 顺序运行完整管道 |
| GET | `/api/download/<month>` | 下载指定月份报告 |

运行单个模块或完整管道时，请发送月份：

```bash
curl -X POST http://127.0.0.1:5000/api/run/all \
  -H "Content-Type: application/json" \
  -d '{"month":"2026-07"}'
```

## 输出结果

管道的 CSV / JSON 中间结果写入 `data/demo/output/`，最终报告写入：

```text
outputs/monthly_energy_plan_optimization_2026-07.xlsx
```

生成结果默认被 `.gitignore` 忽略，以保持仓库整洁。

## 说明

本项目用于展示能源计划数字化、数据建模和优化算法的工程实现。当前版本定位为本地演示系统；如用于生产环境，还需补充身份认证、数据库持久化、任务队列、权限审计和生产级部署配置。

