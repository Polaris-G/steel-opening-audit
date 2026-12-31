# 钢结构构件开口审查软件 (`steel-opening-audit`)

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![CI](https://github.com/Polaris-G/steel-opening-audit/actions/workflows/ci.yml/badge.svg)](https://github.com/Polaris-G/steel-opening-audit/actions/workflows/ci.yml)

**[English](README.md)** | **简体中文**

面向钢结构加工与工程结算审图的**全离线桌面端 / 命令行 CAD 开口审查工具**。支持批量扫描 AutoCAD DWG/DXF 构件图、零件图及 Excel 清单，自动定位圆孔、长圆孔、矩形/异形内孔以及板件边槽/切角，并在本地三栏工作台中完成高效人工复核与可追溯留痕。

---

## 解决的核心审图痛点

在钢结构工程结算审图中，传统人工逐图排查或简单脚本常出现以下高风险漏洞：

- **按图层过滤导致静默漏检**：大径套管孔与长圆孔常位于 `Bolt` / `BoltMark` 图层，不能整层排除。
- **凸包差低估切角面积 50%**：对带矩形切角的板件直接取 `convex_hull - polygon` 会沿对角线拉成三角形，导致面积漏算一半（例如 `200×120` 钢板切角 `60×40`，凸包差仅得 `1200 mm²`，原边还原才是真实 `2400 mm²`）。
- **先四舍五入再判超限**：如 `50.04 mm` 四舍五入后再比对 `> 50` 会错误放行边界开口。
- **多剖面异比例与 BOM 数量口径陷阱**：单张构件图可能混合不同局部剖面比例，且 ERP 导出清单中的零件数量常为「批次合计数量」而非「单构件数量」。

---

## 核心功能

1. **只读资料盘点与 BOM 关联核对（`inventory.py`）**
   - 严格只读扫描图纸与 Excel 清单，支持 SHA-256 去重、平铺图纸目录角色识别、ERP 前缀构件号映射、共享零件关联、批次合计数量校验，以及自动识别「取消加工/甲方制作」与「变更联系单」目录。
2. **统一缓存 CAD IR 与多通道开口检测（`cad_extract.py` / `detector.py`）**
   - `.dxf` 由 `ezdxf` 原生解析，`.dwg` 由隔离的 Node.js + `@mlightcad/libredwg-web`（WASM）离线解析（可选接 ODA File Converter）。
   - 解析结果按内容哈希缓存为统一 JSON IR，**修改合同口径后可秒级纯缓存重判**，无需重读图纸。
   - 多通道识别：紧凑孔径与长圆孔文字（`8Φ22`、`1Φ50`、`4*D30(36x30)`）、几何圆/同心弧去重、可见实线（`Part`）无文字内孔、以及**基于原最小外接矩形基准边的边槽/切角面积还原**；多剖面比例异常保守转「待核」。
3. **未舍入区间合同规则引擎（`rules.py`）**
   - 初始规则模板（`data/templates/contract_rule_template.json`）严格保持 `UNCONFIGURED` 与全 `null` 阈值，绝不预置示例临界值。
   - 基于不确定度区间 `[low, high]` 执行未舍入 `>` / `>=` 及 `ANY` / `ALL` 复合条件判定，落入临界不确定区间的线索自动保守进入「待核」。
4. **B 版多证据归并、拆分与交互式框选（`openings.py`）**
   - 同位文字与几何线索自动归并为逐处开口，保留数量组不伪造坐标，标注与几何偏差时并列显示冲突警示（`dim_conflict`）；支持人工拆分误合并项与 SVG 拖拽框选补录。
5. **全离线三栏桌面工作台与多表 Excel 导出（`workbench.py` / `desktop_app.py` / `exporter.py`）**
   - 仅监听 `127.0.0.1` 的纯标准库本地服务 + 无地址栏独立桌面窗口（关窗自动退出，零外网 CDN 依赖）。
   - 焦点高亮单框降噪 SVG 阅图、`1`/`2`/`3`/`Space`/`↑`/`↓` 快捷键、缺项防误选「无开口」强校验、SQLite 断点续审、图形化新建扫描与规则编辑器，以及带相对路径超链接校验的 6 表 Excel 报告和 5 项盲测验收指标评估器。

---

## 快速开始

### 方式一：直接安装 Windows 独立离线版（零依赖）
前往 [GitHub Releases](https://github.com/Polaris-G/steel-opening-audit/releases) 下载 **`SteelOpeningAudit_Setup_v1.0.0.exe`**：
- 内置 Python 运行时、全部几何依赖、独立 `node.exe` 与 LibreDWG WASM；
- 无需管理员权限、无需联网即可双击安装；用户审核数据独立存于 `%USERPROFILE%\Documents\钢结构开口审查数据`，后续升级覆盖安装不丢历史记录。

### 方式二：源码运行（Python 3.11+ & Node.js 18+）

```bash
git clone https://github.com/Polaris-G/steel-opening-audit.git
cd steel-opening-audit

pip install -e .
cd tools/libredwg_probe && npm install && cd ../..

# 环境自检
python scripts/audit_cli.py env-check
```

### 使用内置合成样例一键试跑

仓库 `data/fixtures/` 自带合成 DXF 图纸与示例 BOM（不含任何真实商业图纸），可直接验证完整闭环：

```bash
# 1. 使用示例规则跑通一批次扫描
python scripts/audit_cli.py audit-scan \
  --input data/fixtures \
  --output outputs/demo_batch \
  --rules data/templates/sample_contract_rule_v1.json \
  --render-svg

# 2. 启动独立桌面端三栏工作台
python scripts/launch_desktop.py --data-dir outputs
```

### 运行全部 26 项自动化测试

```bash
python -m unittest discover -s tests -v
```

### 从源码自行打包 Windows 安装包

```powershell
pip install pyinstaller
powershell -NoProfile -ExecutionPolicy Bypass -File packaging/build_release.ps1
```

---

## 开源许可与第三方声明

本项目采用 **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)** 协议开源，详见 [LICENSE](LICENSE)。

- `tools/libredwg_probe/` 下的 DWG 原生解析桥接依赖 [`@mlightcad/libredwg-web`](https://github.com/mlightcad/libredwg-web)（GPL-3.0）；
- DXF 解析与几何计算分别依赖 `ezdxf`（MIT）、`shapely`（BSD-3-Clause）与 `numpy`（BSD-3-Clause）。
