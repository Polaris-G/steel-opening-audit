"""统一命令行入口（第一步：环境自检、数据库初始化、资料盘点、CAD 解析探针）。"""

from __future__ import annotations

import argparse
import importlib.metadata as importlib_metadata
import json
from pathlib import Path
import platform
import sqlite3
import sys
from typing import Sequence

from . import __version__, db
from .acceptance import evaluate_acceptance, load_ground_truth, write_acceptance_report
from .batch_runner import export_ground_truth_csv, run_multi_batch_rejudge, run_multi_batch_scan
from .desktop_app import launch_desktop_app
from .dwg_probe import detect_libredwg_node, detect_oda_converter, probe_directory
from .inventory import run_inventory
from .pipeline import rejudge_batch, run_audit_batch
from .workbench import create_workbench_server


REQUIRED_PACKAGES = ("ezdxf", "shapely", "numpy", "openpyxl", "pydantic")
OPTIONAL_PACKAGES = ("fastapi", "uvicorn", "pytest")


def collect_env_check(repo_root: Path) -> dict[str, object]:
    pkg_versions: dict[str, str] = {}
    missing_required: list[str] = []
    for pkg in REQUIRED_PACKAGES:
        try:
            pkg_versions[pkg] = importlib_metadata.version(pkg)
        except importlib_metadata.PackageNotFoundError:
            pkg_versions[pkg] = "MISSING"
            missing_required.append(pkg)

    optional_versions: dict[str, str] = {}
    for pkg in OPTIONAL_PACKAGES:
        try:
            optional_versions[pkg] = importlib_metadata.version(pkg)
        except importlib_metadata.PackageNotFoundError:
            optional_versions[pkg] = "NOT INSTALLED"

    oda = detect_oda_converter()
    libredwg = detect_libredwg_node(repo_root)
    raw_dir = repo_root / "data" / "raw"
    raw_files = [
        p.name
        for p in raw_dir.rglob("*")
        if p.is_file() and p.name.lower() != "readme.md" and not p.name.startswith(".")
    ] if raw_dir.exists() else []

    return {
        "tool_version": __version__,
        "platform": platform.platform(),
        "python_executable": sys.executable,
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
        "required_packages": pkg_versions,
        "optional_packages": optional_versions,
        "missing_required_packages": missing_required,
        "oda_file_converter": str(oda) if oda else "NOT INSTALLED",
        "libredwg_node": libredwg,
        "workspace_paths": {
            "repo_root": str(repo_root),
            "proposal_exists": (repo_root / "钢结构构件开口审查软件_结算辅助审图设计方案_V1.0.md").is_file(),
            "rule_template_exists": (repo_root / "data" / "templates" / "contract_rule_template.json").is_file(),
            "layer_template_exists": (repo_root / "data" / "templates" / "layer_map_template.json").is_file(),
            "raw_data_file_count": len(raw_files),
        },
        "ready_for_dxf_and_excel": len(missing_required) == 0,
        "ready_for_native_dwg": oda is not None or bool(libredwg["libredwg_installed"]),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="steel-opening-audit",
        description="钢结构构件开口审查软件（第一步：环境自检、资料盘点与 CAD 解析验证）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("env-check", help="检查本机 Python、依赖库、SQLite、ODA 与 Node 状态")

    p_db = sub.add_parser("init-db", help="初始化 SQLite 可追溯数据库")
    p_db.add_argument("--db", required=True, help="SQLite 数据库输出路径（建议放在 outputs/ 下）")

    p_inv = sub.add_parser("inventory", help="对输入目录执行严格只读盘点与 Excel 清单核对")
    p_inv.add_argument("--input", required=True, help="待盘点目录（只读，如 data/fixtures 或 data/raw）")
    p_inv.add_argument("--output", required=True, help="盘点报告输出目录（如 outputs/step1_fixtures）")
    p_inv.add_argument("--db", default=None, help="可选：同步写入 SQLite 追溯库路径")
    p_inv.add_argument("--project-name", default="默认项目", help="写入数据库时的项目名称")

    p_probe = sub.add_parser("probe-cad", help="对目录中 DWG/DXF 文件运行解析探针与质量检查")
    p_probe.add_argument("--input", required=True, help="待探查目录（只读）")
    p_probe.add_argument("--output", required=True, help="探针报告输出目录")
    p_probe.add_argument(
        "--backend",
        default="auto",
        choices=("auto", "oda_ezdxf", "libredwg_node"),
        help="DWG 解析后端选择（DXF 始终直读 ezdxf）",
    )
    p_probe.add_argument("--oda-path", default=None, help="手动指定 ODAFileConverter.exe 路径")
    p_probe.add_argument("--limit", type=int, default=None, help="可选：仅抽样探查前 N 张图纸")

    p_scan = sub.add_parser("audit-scan", help="A 版找图原型：两路批扫、规则判定、SQLite 持久化与 5 表 Excel 底稿导出")
    p_scan.add_argument("--input", required=True, help="原始资料目录（严格只读）")
    p_scan.add_argument("--output", required=True, help="批次输出目录（底稿 Excel、SQLite、JSON 与 SVG 证据目录）")
    p_scan.add_argument("--rules", default=None, help="合同规则 JSON 路径（留空则按口径待核模式扫描）")
    p_scan.add_argument(
        "--backend",
        default="auto",
        choices=("auto", "libredwg_node", "oda_ezdxf"),
        help="DWG 解析后端（DXF 始终直读 ezdxf）",
    )
    p_scan.add_argument("--oda-path", default=None, help="手动指定 ODAFileConverter.exe 路径")
    p_scan.add_argument("--cache-dir", default=None, help="分文件 CAD IR 缓存目录（默认 outputs/cache/cad_ir）")
    p_scan.add_argument("--limit", type=int, default=None, help="可选：仅抽样扫描前 N 张图纸")
    p_scan.add_argument(
        "--sample-components",
        default=None,
        help="可选：逗号分隔构件号（自动拉取这些构件及其全部关联零件图执行两路验证）",
    )
    p_scan.add_argument("--render-svg", action="store_true", help="为命中线索的图纸生成红框 SVG 证据叠加图")
    p_scan.add_argument("--project-name", default="默认项目", help="项目名称")

    p_rejudge = sub.add_parser("rejudge", help="规则变更后基于历史批次缓存一键重判（不重扫图纸）")
    p_rejudge.add_argument("--batch-json", required=True, help="历史批次生成的 batch_result.json 路径")
    p_rejudge.add_argument("--rules", required=True, help="新合同规则 JSON 路径")
    p_rejudge.add_argument("--output", required=True, help="重判输出目录")

    p_wb = sub.add_parser("workbench", help="第三步：启动本机离线三栏复核工作台（仅监听 127.0.0.1）")
    p_wb.add_argument("--outputs-dir", default="outputs", help="包含已扫描批次的 outputs 目录（默认 outputs）")
    p_wb.add_argument("--cache-dir", default=None, help="CAD IR 缓存目录（默认 <outputs-dir>/cache/cad_ir）")
    p_wb.add_argument("--host", default="127.0.0.1", help="仅允许本机回环地址（默认 127.0.0.1）")
    p_wb.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_wb.add_argument("--open", action="store_true", help="启动后自动打开本机默认浏览器")

    p_desk = sub.add_parser("desktop", help="以独立无地址栏桌面窗口启动软件（关闭窗口自动安全退出）")
    p_desk.add_argument("--data-dir", default=None, help="独立用户数据目录（默认开发态 outputs/，安装态 文档/钢结构开口审查数据）")
    p_desk.add_argument("--port", type=int, default=8765, help="首选本地端口（默认 8765）")

    p_acc = sub.add_parser("evaluate-acceptance", help="方案第 10 节：按人工复核基准计算 5 项盲测验收指标")
    p_acc.add_argument("--batch-json", required=True, help="冻结后的批次输出 batch_result.json")
    p_acc.add_argument("--ground-truth", required=True, help="人工复核基准清单（JSON 或 CSV）")
    p_acc.add_argument("--output", required=True, help="验收报告输出目录")
    p_acc.add_argument("--manual-hours", type=float, default=None, help="可选：人工基准总工时（小时）")
    p_acc.add_argument("--tool-hours", type=float, default=None, help="可选：工具辅助总工时（小时）")

    p_bscan = sub.add_parser("batch-scan", help="多批次项目隔离批扫（默认排除取消加工/甲方制作目录，共享缓存支持断点续跑）")
    p_bscan.add_argument("--raw-root", required=True, help="包含多个项目批次子目录的只读根目录（如 data/raw）")
    p_bscan.add_argument("--output", required=True, help="多批次输出根目录（如 outputs/full_project）")
    p_bscan.add_argument("--rules", default=None, help="可选：合同规则 JSON 路径（留空则按口径待核模式）")
    p_bscan.add_argument("--backend", default="libredwg_node", choices=("auto", "libredwg_node", "oda_ezdxf"))
    p_bscan.add_argument("--oda-path", default=None, help="可选：ODAFileConverter.exe 路径")
    p_bscan.add_argument("--cache-dir", default=None, help="分文件 CAD IR 缓存目录（默认 outputs/cache/cad_ir）")
    p_bscan.add_argument("--render-svg", action="store_true", help="同时生成红框 SVG 证据目录")
    p_bscan.add_argument("--include-folders", default=None, help="可选：逗号分隔，仅扫描指定子目录名")
    p_bscan.add_argument("--include-canceled", action="store_true", help="默认跳过取消加工/甲方制作目录；加此项则强制纳入")

    p_brej = sub.add_parser("batch-rejudge", help="合同规则确认后对整个多批次项目无重扫一键重判")
    p_brej.add_argument("--project-dir", required=True, help="已扫描项目输出目录（含各子批次 batch_result.json）")
    p_brej.add_argument("--rules", required=True, help="已确认（status=CONFIRMED）的合同规则 JSON 路径")
    p_brej.add_argument("--output", required=True, help="重判输出目录")

    p_gt = sub.add_parser("export-ground-truth", help="从工作台已复核批次导出方案第 10 节盲测基准 CSV")
    p_gt.add_argument("--batch-dir", required=True, help="批次输出目录（含 batch_result.json 与 audit.sqlite）")
    p_gt.add_argument("--output", required=True, help="导出的盲测基准 CSV 路径")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[2]

    if args.command == "env-check":
        info = collect_env_check(repo_root)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info["ready_for_dxf_and_excel"] else 1

    if args.command == "init-db":
        out_path = db.init_db(args.db)
        tables = db.get_table_names(out_path)
        print(
            json.dumps(
                {"db_path": str(out_path.resolve()), "schema_version": db.SCHEMA_VERSION, "tables": tables},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "inventory":
        report = run_inventory(
            input_dir=args.input,
            output_dir=args.output,
            db_path=args.db,
            project_name=args.project_name,
        )
        print(json.dumps({"stats": report["stats"], "artifacts": report.get("artifacts")}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "probe-cad":
        report = probe_directory(
            input_dir=args.input,
            output_dir=args.output,
            backend=args.backend,
            oda_path=args.oda_path,
            limit=args.limit,
        )
        print(json.dumps({"summary": report["summary"], "artifacts": report.get("artifacts")}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "audit-scan":
        sample_list = [s.strip() for s in args.sample_components.split(",") if s.strip()] if args.sample_components else None
        report = run_audit_batch(
            input_dir=args.input,
            output_dir=args.output,
            rule_path=args.rules,
            backend=args.backend,
            oda_path=args.oda_path,
            cache_dir=args.cache_dir,
            limit=args.limit,
            sample_components=sample_list,
            render_svg=args.render_svg,
            project_name=args.project_name,
        )
        print(
            json.dumps(
                {"meta": report["meta"], "stats": report["stats"], "artifacts": report["artifacts"]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "rejudge":
        report = rejudge_batch(
            prev_batch_json=args.batch_json,
            new_rule_path=args.rules,
            output_dir=args.output,
        )
        print(
            json.dumps(
                {
                    "meta": report["meta"],
                    "stats": report["stats"],
                    "affected_components": report.get("rule_change_diff", []),
                    "artifacts": report["artifacts"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "workbench":
        import webbrowser

        server = create_workbench_server(
            outputs_dir=args.outputs_dir,
            host=args.host,
            port=args.port,
            cache_dir=args.cache_dir,
        )
        url = f"http://{args.host}:{args.port}/"
        print(f"钢结构开口审查工作台已启动（仅限本机访问）：{url}")
        print("按 Ctrl+C 停止服务。")
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n工作台已安全停止。")
        finally:
            server.server_close()
        return 0

    if args.command == "desktop":
        return launch_desktop_app(data_dir=args.data_dir, preferred_port=args.port)

    if args.command == "evaluate-acceptance":
        batch_data = json.loads(Path(args.batch_json).read_text(encoding="utf-8"))
        gt = load_ground_truth(args.ground_truth)
        res = evaluate_acceptance(
            batch_report=batch_data,
            ground_truth=gt,
            manual_hours=args.manual_hours,
            tool_hours=args.tool_hours,
        )
        artifacts = write_acceptance_report(res, args.output)
        print(json.dumps({"overall_acceptance_pass": res["overall_acceptance_pass"], "metrics": res["metrics"], "artifacts": artifacts}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "batch-scan":
        inc = [s.strip() for s in args.include_folders.split(",") if s.strip()] if args.include_folders else None
        summary = run_multi_batch_scan(
            raw_root=args.raw_root,
            output_root=args.output,
            rule_path=args.rules,
            backend=args.backend,
            oda_path=args.oda_path,
            cache_dir=args.cache_dir,
            render_svg=args.render_svg,
            include_folders=inc,
            include_canceled=args.include_canceled,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "batch-rejudge":
        summary = run_multi_batch_rejudge(
            project_output_dir=args.project_dir,
            rule_path=args.rules,
            output_root=args.output,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-ground-truth":
        res = export_ground_truth_csv(batch_dir=args.batch_dir, out_csv_path=args.output)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    parser.print_help()
    return 2
