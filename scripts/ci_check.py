"""Локальный CI Version 2 (этап 4.6): компиляция .py, полный прогон тестов, метрики.

Запуск из папки Version2:
    python scripts/ci_check.py
Код возврата 0 — всё зелёное; 1 — ошибка компиляции или тестов.
"""
from __future__ import annotations

import py_compile
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {"__pycache__", "data", ".venv", "venv", ".git"}


def find_sources(root: Path = ROOT) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("*.py")
        if not any(part in SKIP_DIRS for part in path.parts)
    )


def compile_sources(root: Path = ROOT) -> list[str]:
    """Компилирует все .py; возвращает список ошибок (пусто — всё ок)."""
    errors: list[str] = []
    for path in find_sources(root):
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"{path}: {exc}")
    return errors


def run_tests(root: Path = ROOT) -> int:
    return subprocess.call(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=str(root),
    )


def main() -> int:
    errors = compile_sources()
    if errors:
        print("Ошибки компиляции:")
        print("\n".join(errors))
        return 1
    print(f"py_compile: OK ({len(find_sources())} файлов)")
    code = run_tests()
    if code != 0:
        return code
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from core import metrics

        print(metrics.build_metrics_text())
    except Exception as exc:  # noqa: BLE001 — метрики не должны ломать CI
        print(f"Метрики недоступны: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
