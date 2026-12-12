"""一键启动：同时拉起 FastAPI 后端（默认 8000）与 Streamlit 管理后台（默认 8501）。

用法：
    python run_all.py
    python run_all.py --backend-port 8000 --admin-port 8501 --no-browser
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

REQUIRED_PACKAGES = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "streamlit": "streamlit",
    "chromadb": "chromadb",
    "sentence_transformers": "sentence-transformers",
    "langchain_text_splitters": "langchain-text-splitters",
    "markitdown": "markitdown",
    "openai": "openai",
    "requests": "requests",
    "pandas": "pandas",
    "openpyxl": "openpyxl",
}


def check_dependencies() -> list[str]:
    missing = [package for module, package in REQUIRED_PACKAGES.items() if importlib.util.find_spec(module) is None]
    return missing


def child_env() -> dict:
    env = os.environ.copy()
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONPATH", str(BASE_DIR))
    return env


def start_process(name: str, args: list[str]) -> subprocess.Popen:
    print(f"[启动] {name}: {' '.join(args)}")
    return subprocess.Popen(args, cwd=str(BASE_DIR), env=child_env())


def stop_process(process: subprocess.Popen | None, name: str) -> None:
    if process is None or process.poll() is not None:
        return
    print(f"[停止] {name} …")
    try:
        process.terminate()
        process.wait(timeout=10)
    except Exception:  # noqa: BLE001 - 退出阶段兜底
        process.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description="WhatsApp AI 客服一键启动")
    parser.add_argument("--backend-port", type=int, default=int(os.getenv("BACKEND_PORT", "8000")))
    parser.add_argument("--admin-port", type=int, default=int(os.getenv("ADMIN_PORT", "8501")))
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--skip-check", action="store_true", help="跳过依赖检查")
    args = parser.parse_args()

    missing = [] if args.skip_check else check_dependencies()
    if missing:
        print("[错误] 缺少依赖包：" + ", ".join(missing))
        print("       请先执行：pip install -r requirements.txt")
        return 1

    from core.config_manager import ensure_data_dirs, load_config, load_prompt
    from core.db_logger import init_db

    paths = ensure_data_dirs()
    init_db()
    cfg = load_config()
    load_prompt()

    print("=" * 72)
    print("  外贸 WhatsApp AI 客服一体化服务")
    print("=" * 72)
    print(f"  管理后台   : http://127.0.0.1:{args.admin_port}")
    print(f"  后端 API   : http://127.0.0.1:{args.backend_port}")
    print(f"  Webhook    : http://<公网IP>:{args.backend_port}/webhook/chatwoot")
    print(f"  数据目录   : {paths['data_dir']}")
    print(f"  当前模型   : {(cfg.get('llm') or {}).get('model')}")
    print("=" * 72)
    print("  按 Ctrl+C 同时停止两个服务")
    print()

    backend = None
    admin = None
    try:
        backend = start_process(
            "FastAPI 后端",
            [
                sys.executable, "-m", "uvicorn", "backend_api:app",
                "--host", "0.0.0.0", "--port", str(args.backend_port), "--log-level", "info",
            ],
        )
        time.sleep(2.0)
        admin_cmd = [
            sys.executable, "-m", "streamlit", "run", "admin_ui.py",
            "--server.port", str(args.admin_port),
            "--server.address", "0.0.0.0",
            "--browser.gatherUsageStats", "false",
        ]
        if args.no_browser:
            admin_cmd += ["--server.headless", "true"]
        admin = start_process("Streamlit 后台", admin_cmd)

        if not args.no_browser:
            time.sleep(2.5)
            webbrowser.open(f"http://127.0.0.1:{args.admin_port}")

        while True:
            time.sleep(1.0)
            if backend.poll() is not None:
                print(f"[错误] FastAPI 后端已退出（退出码 {backend.returncode}），请查看上方日志。")
                return 1
            if admin.poll() is not None:
                print(f"[错误] Streamlit 后台已退出（退出码 {admin.returncode}），请查看上方日志。")
                return 1
    except KeyboardInterrupt:
        print("\n[退出] 收到 Ctrl+C，正在停止服务…")
        return 0
    finally:
        stop_process(admin, "Streamlit 后台")
        stop_process(backend, "FastAPI 后端")
        print("[完成] 所有服务已停止")


if __name__ == "__main__":
    sys.exit(main())
