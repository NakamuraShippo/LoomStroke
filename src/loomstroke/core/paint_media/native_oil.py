"""Use Rust for the reference oil brush: one dab is one call into the extension."""

import math

import numpy as np

from .oil import _DRY_BRUSH, _DRY_EDGE, _STREAK, OilBrush, _density
from .paper import sample_tooth

_DRY = (_STREAK, _DRY_BRUSH, _DRY_EDGE)
# NumPy's own single-precision functions, which the kernel calls on its work space.
_MATHS = (np.log, np.exp, np.sin)


class RustOilBrush(OilBrush):
    def __init__(self, stroke, native):
        super().__init__(stroke)
        self.native = native
        self._first_tip = float(self.tip_positions[0])
        # Work space of the kernel: the plane across the bristles, the bending, the colour
        # each tuft picked up and the colour each bristle lays down.
        self._across = np.empty(stroke.x.shape, dtype=np.float32)
        self._bend = np.empty(stroke.x.shape, dtype=np.float32)
        self._picked = np.empty((self._BUNDLES, 3), dtype=np.float32)
        self._table = np.empty((len(self.bristles), 3), dtype=np.float32)

    def dab(self, x, y, pieces):
        # The state of the stroke moves on as in OilBrush.dab; the kernel does the rest of
        # that method with the same arithmetic.
        ink = self.stroke.dab_ink
        if ink is not self._ink_source:
            target = _density(ink)
            self.loads += target - self.ink
            self.ink, self._ink_source = target, ink
        self.footprint = self.stroke.contact.apply(self.upright_footprint)
        distance = self._orientation(x, y)
        self.length += distance
        load = self.stroke.load = max(0.18, math.exp(-self.length / self.depletion_distance))
        dry = load < 1.0
        packed = []
        for tile, sector, mask in pieces:
            if dry and tile.tooth is None:
                tile.tooth = self._tooth(tile)
            rows, columns = mask
            packed.append(
                (
                    tile.pixels,
                    tile.grain,
                    tile.tooth if dry else None,
                    sector[0].start,
                    sector[1].start,
                    rows.start,
                    columns.start,
                    rows.stop - rows.start,
                    columns.stop - columns.start,
                )
            )
        self.native.oil_dab(
            packed,
            self.footprint,
            self.stroke.x,
            self.stroke.y,
            self.direction,
            self.radius,
            self.forward,
            self.length,
            distance,
            self.step,
            load,
            self.loads,
            self.ink,
            self.uptake,
            self.replenishment,
            self.left,
            self.fade,
            self.bristles,
            self._first_tip,
            self._SAMPLES_PER_PIXEL,
            self._across,
            self._bend,
            self._picked,
            self._table,
            _DRY,
            _MATHS,
        )

    def _tooth(self, tile):
        layer = self.stroke.layer
        sheet = tile.rect.translated(int(layer.offset_x), int(layer.offset_y))
        # Kept in units of the soft edge, as OilBrush._catching keeps it.
        return sample_tooth(sheet, self.stroke.paper, tile.grain) / np.float32(_DRY_EDGE)
