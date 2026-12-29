"""Настройка логирования Version 2."""
import logging


def setup_logging(level: str | None = None) -> None:
    """Единая настройка logging для всего приложения."""
    logging.basicConfig(
        level=getattr(logging, (level or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
