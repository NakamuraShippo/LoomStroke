"""Paint selection warp guides in device-independent screen coordinates."""

from __future__ import annotations

from collections.abc import Collection

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF

from loomstroke.core.selection_cage import Cage
from loomstroke.core.selection_depth_wrap import DepthWrap
from loomstroke.core.selection_spine import Spine

from .warp_handles import is_cage_vertex, radial_point


def paint_warp(controller, painter, handles, mapping) -> None:
    shape = controller.shape
    points = {name: QPointF(*p) for name, p in handles.items()}
    if isinstance(shape, DepthWrap):
        _paint_depth_wrap(painter, shape, points, failed=controller.failed)
        return
    warning_segments = getattr(controller.geometry, "invalid_segments", ())
    if isinstance(shape, Cage):
        _paint_cage(
            painter,
            points,
            len(shape.destination),
            warning_segments,
            invalid=controller.failed,
        )
        return
    _paint_spine_and_polar(controller, painter, points, mapping, warning_segments)


def _paint_spine_and_polar(controller, painter, points, mapping, warning_segments) -> None:
    shape = controller.shape
    if isinstance(shape, Spine):
        start, end = points["start"], points["end"]
        path = QPainterPath(start)
        path.cubicTo(points["tangent-start"], points["tangent-end"], end)
        painter.drawPath(path)
        painter.setPen(QPen(QColor(80, 150, 230), 1.0, Qt.PenStyle.DashLine))
        painter.drawLine(start, points["tangent-start"])
        painter.drawLine(end, points["tangent-end"])
        if controller.stretch is not None:
            painter.drawText(end + QPointF(8, -8), f"{controller.stretch:.1%}")
        geometry = controller.geometry
        if warning_segments:
            painter.setPen(QPen(QColor(245, 58, 58), 3.0))
            for i in warning_segments:
                for_line = geometry.centerline[i : i + 2]
                if len(for_line) == 2:
                    painter.drawLine(*(QPointF(*mapping(*p)) for p in for_line))
    else:
        for radius in (shape.inner_radius, shape.outer_radius):
            steps = max(2, round(shape.sweep_degrees / 4))
            arc = QPolygonF(
                [
                    QPointF(
                        *mapping(
                            *radial_point(
                                shape, radius, shape.start_degrees + shape.sweep_degrees * i / steps
                            )
                        )
                    )
                    for i in range(steps + 1)
                ]
            )
            painter.drawPolyline(arc)
        for degrees in (shape.start_degrees, shape.start_degrees + shape.sweep_degrees):
            painter.drawLine(
                *(
                    QPointF(*mapping(*radial_point(shape, radius, degrees)))
                    for radius in (shape.inner_radius, shape.outer_radius)
                )
            )
        painter.drawText(points["polar-end"] + QPointF(8, -8), f"{shape.sweep_degrees:.1f}°")
    warning_color = (
        QColor(230, 50, 50) if warning_segments or controller.failed else QColor(20, 120, 255)
    )
    painter.setPen(QPen(warning_color, 2.0))
    painter.setBrush(QColor("white"))
    for name, point in points.items():
        if name in {"start", "end", "polar-start", "polar-end"}:
            painter.drawRect(QRectF(point.x() - 4.5, point.y() - 4.5, 9, 9))
        else:
            painter.drawEllipse(point, 4, 4)


def _paint_depth_wrap(
    painter: QPainter,
    shape: DepthWrap,
    points: dict[str, QPointF],
    *,
    failed: bool,
) -> None:
    color = QColor(230, 50, 50) if failed else QColor(20, 120, 255)
    corners = ("corner-tl", "corner-tr", "corner-br", "corner-bl")
    polygon = QPolygonF([points[name] for name in corners])
    painter.setPen(QPen(color, 1.5, Qt.PenStyle.DashLine))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPolygon(polygon)

    top_mid = (points["corner-tl"] + points["corner-tr"]) * 0.5
    painter.setPen(QPen(color, 2.0))
    painter.drawLine(top_mid, points["rotate"])

    center = points["move-area"]
    painter.drawLine(center + QPointF(-6, 0), center + QPointF(6, 0))
    painter.drawLine(center + QPointF(0, -6), center + QPointF(0, 6))

    painter.setBrush(QColor("white"))
    for name, point in points.items():
        if name.startswith("corner-"):
            painter.drawRect(QRectF(point.x() - 4.5, point.y() - 4.5, 9, 9))
        elif name.startswith("edge-"):
            diamond = (QPointF(0, -4), QPointF(4, 0), QPointF(0, 4), QPointF(-4, 0))
            painter.drawPolygon(QPolygonF([point + offset for offset in diamond]))
        else:
            painter.drawEllipse(point, 4, 4)

    scale_pct = round(((shape.scale_x + shape.scale_y) * 0.5) * 100)
    label = f"{scale_pct}%  {shape.rotation_deg:.1f}°"
    painter.drawText(points["rotate"] + QPointF(8, -4), label)


def _paint_cage(
    painter: QPainter,
    points: dict[str, QPointF],
    vertex_count: int,
    warning_segments: Collection[int],
    *,
    invalid: bool,
) -> None:
    blue = QPen(QColor(20, 120, 255), 2.0)
    red = QPen(QColor(245, 58, 58), 3.0)
    for i in range(vertex_count):
        painter.setPen(red if invalid or i in warning_segments else blue)
        painter.drawLine(points[f"cage-{i}"], points[f"cage-{(i + 1) % vertex_count}"])
    painter.setPen(red if invalid else blue)
    painter.setBrush(QColor("white"))
    for name, point in points.items():
        if is_cage_vertex(name):
            painter.drawRect(QRectF(point.x() - 4.5, point.y() - 4.5, 9, 9))
        elif name.startswith("cage-mid-"):
            diamond = (QPointF(0, -4), QPointF(4, 0), QPointF(0, 4), QPointF(-4, 0))
            painter.drawPolygon(QPolygonF([point + offset for offset in diamond]))
        else:
            painter.drawEllipse(point, 4, 4)
