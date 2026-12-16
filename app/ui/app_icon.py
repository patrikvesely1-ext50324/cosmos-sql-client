"""Programmatically drawn application icon (database cylinder with a prompt)."""
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap


def build_app_icon(size: int = 512) -> QIcon:
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    s = size / 512

    p.setBrush(QColor("#0b3d6b"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(QRectF(0, 0, size, size), 110 * s, 110 * s)

    body, edge = QColor("#3aa0ff"), QColor("#d6ecff")
    left, width, top, height, cap = 116 * s, 280 * s, 120 * s, 270 * s, 70 * s
    p.setPen(QPen(edge, 8 * s))
    p.setBrush(body)
    p.drawRect(QRectF(left, top + cap / 2, width, height))
    p.drawEllipse(QRectF(left, top + height, width, cap))
    p.setPen(Qt.NoPen)
    p.drawRect(QRectF(left + 4 * s, top + cap / 2, width - 8 * s, height))
    p.setPen(QPen(edge, 8 * s))
    for y in (top + height * 0.38, top + height * 0.7):
        p.drawArc(QRectF(left, y, width, cap), 180 * 16, 180 * 16)
    p.setBrush(edge)
    p.drawEllipse(QRectF(left, top, width, cap))

    cy = top + height * 0.75
    p.setPen(QPen(QColor("#ffffff"), 18 * s, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.drawPolyline([QPointF(190 * s, cy - 32 * s), QPointF(236 * s, cy), QPointF(190 * s, cy + 32 * s)])
    p.drawLine(QPointF(262 * s, cy + 32 * s), QPointF(322 * s, cy + 32 * s))
    p.end()
    return QIcon(pix)
