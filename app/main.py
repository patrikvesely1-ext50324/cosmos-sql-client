"""Entry point for the Cosmos DB SQL client desktop application."""
import faulthandler
import logging
import logging.handlers
import sys
import threading
from types import TracebackType
from typing import Optional

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication, QMessageBox

from app.storage import app_data_dir
from app.ui.app_icon import build_app_icon
from app.ui.main_window import MainWindow

LOG_FILE_NAME = "cosmos-sql-client.log"
CRASH_FILE_NAME = "cosmos-sql-client-crash.log"

logger = logging.getLogger("cosmos_sql_client")
_crash_file = None
_showing_error_dialog = False


def _configure_logging() -> None:
    log_dir = app_data_dir()
    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s")
    file_handler = logging.handlers.RotatingFileHandler(
        log_dir / LOG_FILE_NAME, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    stream_handler = logging.StreamHandler(sys.stderr)
    for handler in (file_handler, stream_handler):
        handler.setFormatter(formatter)
        logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)

    # Kept in a separate file: faulthandler writes to a raw fd, which would
    # go stale if the rotating log handler renamed the file.
    global _crash_file
    _crash_file = open(log_dir / CRASH_FILE_NAME, "a", encoding="utf-8")
    faulthandler.enable(file=_crash_file, all_threads=True)


def _show_error_dialog(exc_type: type, exc: BaseException) -> None:
    """Show a non-fatal error dialog; never raises and never re-enters itself."""
    global _showing_error_dialog
    if _showing_error_dialog:
        return
    _showing_error_dialog = True
    try:
        app = QApplication.instance()
        if app is None or QThread.currentThread() is not app.thread():
            return
        QMessageBox.critical(
            None,
            "Unexpected error",
            f"{exc_type.__name__}: {exc}\n\nThe application is still running. "
            f"Details were written to {app_data_dir() / LOG_FILE_NAME}.",
        )
    except Exception:
        logger.exception("Could not show the error dialog")
    finally:
        _showing_error_dialog = False


def _sys_excepthook(exc_type: type, exc: BaseException, tb: Optional[TracebackType]) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    logger.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
    _show_error_dialog(exc_type, exc)


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    logger.critical(
        "Unhandled exception in thread %s",
        args.thread.name if args.thread else "?",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )


def main() -> int:
    _configure_logging()
    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook

    app = QApplication(sys.argv)
    app.setApplicationName("Cosmos SQL Client")
    app.setWindowIcon(build_app_icon())
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
