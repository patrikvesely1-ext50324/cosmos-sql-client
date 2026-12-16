"""Simple SQL keyword highlighter for the worksheet editor."""
from __future__ import annotations

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QColor, QFont, QSyntaxHighlighter, QTextCharFormat

KEYWORDS = [
    "SELECT", "FROM", "WHERE", "UPDATE", "SET", "DELETE", "AND", "OR", "NOT",
    "IN", "AS", "TOP", "ORDER", "BY", "ASC", "DESC", "NULL", "TRUE", "FALSE",
    "JOIN", "OFFSET", "LIMIT",
]


class SqlHighlighter(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        self.rules: list[tuple[QRegularExpression, QTextCharFormat]] = []

        keyword_format = QTextCharFormat()
        keyword_format.setForeground(QColor("#569CD6"))
        keyword_format.setFontWeight(QFont.Bold)
        for kw in KEYWORDS:
            pattern = QRegularExpression(rf"\b{kw}\b", QRegularExpression.CaseInsensitiveOption)
            self.rules.append((pattern, keyword_format))

        string_format = QTextCharFormat()
        string_format.setForeground(QColor("#CE9178"))
        self.rules.append((QRegularExpression(r"'[^']*'"), string_format))
        self.rules.append((QRegularExpression(r'"[^"]*"'), string_format))

        number_format = QTextCharFormat()
        number_format.setForeground(QColor("#B5CEA8"))
        self.rules.append((QRegularExpression(r"\b[0-9]+(\.[0-9]+)?\b"), number_format))

        comment_format = QTextCharFormat()
        comment_format.setForeground(QColor("#6A9955"))
        self.rules.append((QRegularExpression(r"--[^\n]*"), comment_format))

    def highlightBlock(self, text: str) -> None:
        for pattern, fmt in self.rules:
            it = pattern.globalMatch(text)
            while it.hasNext():
                match = it.next()
                self.setFormat(match.capturedStart(), match.capturedLength(), fmt)
