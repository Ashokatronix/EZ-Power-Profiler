"""Entry point for Coin Cell Battery Simulator desktop application."""

from __future__ import annotations

import argparse
import sys

from PySide6.QtWidgets import QApplication

from app_logging import setup_logging
from config.settings import APP_NAME, ensure_data_dirs, load_settings
from gui.main_window import MainWindow


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Start in Mock PPK2 mode (synthetic simulated hardware, no physical PPK2 needed).",
    )
    parser.add_argument(
        "--theme",
        choices=("dark", "light"),
        default=None,
        help="Override GUI theme (dark or light).",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="Application logging verbosity.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ensure_data_dirs()
    setup_logging(level=args.log_level)

    settings = load_settings()
    if args.theme:
        settings.theme = args.theme

    app = QApplication(sys.argv if argv is None else [sys.argv[0], *argv])
    app.setApplicationName(APP_NAME)

    window = MainWindow(settings=settings, force_mock=args.mock)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
