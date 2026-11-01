from __future__ import annotations

import sys
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING
from urllib.parse import quote

from loguru import logger as loguru_logger
from rich.console import Console


if TYPE_CHECKING:
    from loguru import BasicHandlerConfig, FileHandlerConfig, Record
    from loguru import Logger as LoguruLogger


console = Console()
_logger_lock = Lock()
_logger: LoguruLogger | None = None


def get_logger() -> LoguruLogger:
    with _logger_lock:
        return _spawn_logger()


def _spawn_logger() -> LoguruLogger:
    global _logger

    if _logger is not None:
        return _logger

    def get_pkg_name(file_path: str = "pyproject.toml") -> str:
        import toml

        pkg_name = "app"
        path = Path(file_path).resolve()
        if not path.exists():
            return pkg_name

        data = toml.load(file_path)

        if "project" in data and "name" in data["project"]:
            return data["project"]["name"]

        return pkg_name

    def build_file_hyperlink(record: Record, label: str) -> str:
        path = quote(str(Path(record["file"].path).resolve()), safe="/")
        lineno = record["line"]
        link = f"vscode://file{path}:{lineno}:1"
        osc_seq = f"\033]8;;{link}\a{label}\033]8;;\a"
        return osc_seq

    def module_name_patcher(record: Record) -> None:
        if record["name"] == "__main__":
            record["name"] = record["module"]

    def log_format(record: Record, *, hyperlinks: bool = False) -> str:
        time_format = "<green>{time:YYYY-MM-DD@HH:mm:ss.SSS}</green>"
        level_format = "<level>{level: <8}</level>"
        message_format = "<fg #56E045>{message}</fg #56E045>"
        location_format = ":".join([
            f"<light-cyan>{{name}}{'.{function}' if record['function'] != '<module>' else ''}</light-cyan>",
            "<dim>{line}</dim>",
        ])

        if hyperlinks is True:
            location_format = build_file_hyperlink(record, location_format)

        return f"{time_format} | {level_format} | {location_format} - {message_format}\n{{exception}}"

    def ensure_log_path(path: str = "logs/app.log") -> Path:
        log_path = (Path(__file__).parents[2] / path).resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        return log_path

    console_handler_config: BasicHandlerConfig = {
        "sink": sys.stdout,
        "level": "DEBUG",
        "format": lambda record: log_format(record, hyperlinks=sys.stdout.isatty()),
        "enqueue": True,
    }
    file_handler_config: FileHandlerConfig = {
        "sink": ensure_log_path(f"logs/{get_pkg_name()}.log"),
        "level": "WARNING",
        "rotation": "5 MB",
        "format": log_format,
        "colorize": False,
        "enqueue": True,
    }

    loguru_logger.configure(handlers=[file_handler_config, console_handler_config], patcher=module_name_patcher)

    _logger = loguru_logger
    return _logger
