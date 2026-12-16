"""Entry point for the Cosmos DB SQL client desktop application."""
import sys

from PySide6.QtWidgets import QApplication

from app.ui.app_icon import build_app_icon
from app.ui.main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Cosmos SQL Client")
    app.setWindowIcon(build_app_icon())
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
