"""Lightweight high-DPI QPainter charts for battery discharge/charge curves and peer comparison."""

from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from battery_monitor.analytics import PeerComparisonEntry

SERIES_PALETTE: tuple[str, ...] = (
    "#38bdf8",  # sky
    "#34d399",  # emerald
    "#fbbf24",  # amber
    "#f472b6",  # pink
    "#a78bfa",  # violet
    "#fb923c",  # orange
    "#2dd4bf",  # teal
    "#f87171",  # coral
)


@dataclass(frozen=True)
class ChartSeries:
    label: str
    points: tuple[tuple[float, float], ...]  # (epoch_ts, battery_pct)
    color: str


class BatteryLineChart(QWidget):
    """Multi-series 0-100% battery time-series chart rendered with QPainter."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._series: list[ChartSeries] = []
        self._title: str = "배터리 추이"
        self._subtitle: str = ""
        self._empty_text: str = "표시할 배터리 데이터가 아직 없습니다."
        self.setMinimumHeight(210)

    def set_data(
        self,
        series: list[ChartSeries],
        *,
        title: str = "배터리 추이",
        subtitle: str = "",
        empty_text: str = "표시할 배터리 데이터가 아직 없습니다.",
    ) -> None:
        self._series = [s for s in series if s.points]
        self._title = title
        self._subtitle = subtitle
        self._empty_text = empty_text
        self.update()

    def paintEvent(self, event: object) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = self.rect()
        p.fillRect(rect, QColor("#111722"))
        p.setPen(QPen(QColor("#233046"), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, rect.width() - 1, rect.height() - 1), 10, 10)

        # Title & subtitle
        title_font = QFont(self.font())
        title_font.setPointSizeF(9.5)
        title_font.setBold(True)
        p.setFont(title_font)
        p.setPen(QColor("#e6edf7"))
        p.drawText(QRectF(14, 10, rect.width() - 28, 20), Qt.AlignmentFlag.AlignLeft, self._title)

        if self._subtitle:
            sub_font = QFont(self.font())
            sub_font.setPointSizeF(8.2)
            p.setFont(sub_font)
            p.setPen(QColor("#8f9fb8"))
            p.drawText(
                QRectF(14, 11, rect.width() - 28, 20),
                Qt.AlignmentFlag.AlignRight,
                self._subtitle,
            )

        if not self._series:
            empty_font = QFont(self.font())
            empty_font.setPointSizeF(9.0)
            p.setFont(empty_font)
            p.setPen(QColor("#64748b"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._empty_text)
            p.end()
            return

        # Legend row
        legend_y = 33
        legend_font = QFont(self.font())
        legend_font.setPointSizeF(8.0)
        p.setFont(legend_font)
        fm = p.fontMetrics()
        lx = 14.0
        for s in self._series[:6]:
            if lx > rect.width() - 90:
                break
            p.setBrush(QColor(s.color))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(lx + 4, legend_y + 6), 4.0, 4.0)
            p.setPen(QColor("#cbd5e1"))
            short_lbl = s.label[:22]
            p.drawText(QPointF(lx + 12, legend_y + 10), short_lbl)
            lx += fm.horizontalAdvance(short_lbl) + 26

        # Plot area
        left_pad = 44.0
        right_pad = 16.0
        top_pad = 54.0
        bottom_pad = 26.0
        plot = QRectF(
            left_pad,
            top_pad,
            max(40.0, rect.width() - left_pad - right_pad),
            max(40.0, rect.height() - top_pad - bottom_pad),
        )

        # Compute time domain
        all_ts = [pt[0] for s in self._series for pt in s.points]
        min_ts = min(all_ts)
        max_ts = max(all_ts)
        span_ts = max(60.0, max_ts - min_ts)

        # Horizontal grid (0, 25, 50, 75, 100%)
        axis_font = QFont(self.font())
        axis_font.setPointSizeF(7.8)
        p.setFont(axis_font)
        for pct in (0, 25, 50, 75, 100):
            y = plot.bottom() - (pct / 100.0) * plot.height()
            p.setPen(QPen(QColor("#1e293b"), 1.0, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(QColor("#7d8ea8"))
            p.drawText(
                QRectF(4, y - 8, left_pad - 10, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{pct}%",
            )

        # Time axis ticks (4 ticks)
        for i in range(4):
            frac = i / 3.0
            t_val = min_ts + span_ts * frac
            x = plot.left() + plot.width() * frac
            p.setPen(QPen(QColor("#1a2333"), 1.0))
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            p.setPen(QColor("#7d8ea8"))
            lbl = time.strftime("%H:%M", time.localtime(t_val))
            align = (
                Qt.AlignmentFlag.AlignLeft
                if i == 0
                else (Qt.AlignmentFlag.AlignRight if i == 3 else Qt.AlignmentFlag.AlignHCenter)
            )
            box_x = x if i == 0 else (x - 42 if i == 3 else x - 24)
            p.drawText(QRectF(box_x, plot.bottom() + 4, 48, 16), align, lbl)

        # Draw each series
        for s in self._series:
            color = QColor(s.color)
            pen = QPen(color, 2.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)

            if len(s.points) == 1:
                t, pct = s.points[0]
                x = plot.left() + ((t - min_ts) / span_ts) * plot.width()
                y = plot.bottom() - (max(0.0, min(100.0, pct)) / 100.0) * plot.height()
                p.setBrush(color)
                p.drawEllipse(QPointF(x, y), 3.5, 3.5)
                continue

            path = QPainterPath()
            last_pt = QPointF()
            for idx, (t, pct) in enumerate(s.points):
                x = plot.left() + ((t - min_ts) / span_ts) * plot.width()
                y = plot.bottom() - (max(0.0, min(100.0, pct)) / 100.0) * plot.height()
                pt = QPointF(x, y)
                if idx == 0:
                    path.moveTo(pt)
                else:
                    path.lineTo(pt)
                last_pt = pt
            p.drawPath(path)

            # Highlight latest dot
            p.setBrush(color)
            p.setPen(QPen(QColor("#0d1118"), 1.5))
            p.drawEllipse(last_pt, 4.0, 4.0)

        p.end()


class PeerComparisonChart(QWidget):
    """Horizontal bar chart comparing wireless drain rate (%/h) across same-model peers."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[tuple[str, PeerComparisonEntry]] = []
        self.setMinimumHeight(180)

    def set_entries(self, items: list[tuple[str, PeerComparisonEntry]]) -> None:
        self._items = sorted(items, key=lambda x: x[1].avg_rate_pct_per_hr, reverse=True)
        self.update()

    def paintEvent(self, event: object) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        p.fillRect(rect, QColor("#111722"))
        p.setPen(QPen(QColor("#233046"), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, rect.width() - 1, rect.height() - 1), 10, 10)

        title_font = QFont(self.font())
        title_font.setPointSizeF(9.4)
        title_font.setBold(True)
        p.setFont(title_font)
        p.setPen(QColor("#e6edf7"))
        p.drawText(
            QRectF(14, 10, rect.width() - 28, 20),
            Qt.AlignmentFlag.AlignLeft,
            "동종 기기 무선 소모 속도 비교 (%/h · 낮을수록 양호)",
        )

        if not self._items:
            f = QFont(self.font())
            f.setPointSizeF(8.6)
            p.setFont(f)
            p.setPen(QColor("#64748b"))
            p.drawText(
                QRectF(14, 34, rect.width() - 28, rect.height() - 42),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                "같은 기종 기기 2대 이상의 무선 방전 세션이 쌓이면\n소모 속도 편차(열화 의심 개체)를 자동으로 비교합니다.",
            )
            p.end()
            return

        max_rate = max(max(it[1].avg_rate_pct_per_hr for it in self._items), 10.0) * 1.15
        label_w = 135.0
        value_w = 105.0
        bar_left = 14.0 + label_w
        bar_w = max(50.0, rect.width() - bar_left - value_w - 14.0)
        y = 40.0
        row_h = min(28.0, max(20.0, (rect.height() - 52.0) / max(1, len(self._items))))

        row_font = QFont(self.font())
        row_font.setPointSizeF(8.2)
        p.setFont(row_font)

        status_colors = {
            "degraded_suspect": "#f87171",
            "faster": "#fbbf24",
            "normal": "#38bdf8",
            "better": "#34d399",
        }

        for display_name, entry in self._items[:8]:
            if y + row_h > rect.height() - 8:
                break
            p.setPen(QColor("#cbd5e1"))
            p.drawText(
                QRectF(14, y, label_w - 8, row_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                display_name[:18],
            )

            # Track background
            bh = min(14.0, row_h * 0.56)
            by = y + (row_h - bh) / 2.0
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#1c2638"))
            p.drawRoundedRect(QRectF(bar_left, by, bar_w, bh), 4, 4)

            # Value bar
            fill_w = max(4.0, (entry.avg_rate_pct_per_hr / max_rate) * bar_w)
            color = QColor(status_colors.get(entry.status, "#38bdf8"))
            p.setBrush(color)
            p.drawRoundedRect(QRectF(bar_left, by, fill_w, bh), 4, 4)

            # Peer median reference tick
            med_x = bar_left + (entry.peer_median_pct_per_hr / max_rate) * bar_w
            p.setPen(QPen(QColor("#94a3b8"), 1.3, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(med_x, by - 3), QPointF(med_x, by + bh + 3))

            # Text readout
            sign = "+" if entry.relative_delta_pct >= 0 else ""
            p.setPen(color)
            p.drawText(
                QRectF(bar_left + bar_w + 8, y, value_w, row_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                f"{entry.avg_rate_pct_per_hr:.1f}%/h ({sign}{entry.relative_delta_pct:.0f}%)",
            )
            y += row_h

        p.end()
