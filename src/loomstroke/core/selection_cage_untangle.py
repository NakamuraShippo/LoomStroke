"""Untangle a cage mesh whose boundary already sits on the destination cage.

Garanzha et al., "Foldover-free maps in 50 lines of code" (2021). Each triangle's
determinant ``D`` enters through ``chi(D, eps) = (D + sqrt(eps^2 + D^2)) / 2``, which is
positive even for a folded triangle, so the energy below is finite and smooth everywhere:

    sum over triangles of area * ((1 - THETA) * |J|^2 / chi + THETA * (D^2 + 1) / chi)

Minimizing it with L-BFGS for a decreasing ``eps`` pushes folded triangles back over. Once
every triangle is positive, one more minimization with a vanishing ``eps`` moves the worst
ones away from collapse before SLIM takes over.

This is the reference of the untangling in native/loomstroke-core, which takes the same
steps; the two agree to rounding, not bit for bit.
"""

from __future__ import annotations

import math

import numpy as np
from numpy.typing import NDArray

from .selection_cage_terms import MeshTerms, determinants, jacobians

_Floats = NDArray[np.float64]

# Weight of the area term against the conformal one.
THETA = 0.5
OUTER_STEPS = 100
INNER_STEPS = 60
MEMORY = 7
ARMIJO = 1e-4
BACKTRACKS = 30
# An inner minimization stops once a step lowers the energy by less than this fraction.
STALL = 1e-12
# The regularization once every triangle is positive.
FINAL_EPS = 1e-10
# Each round shrinks the worst triangle's chi to at most this fraction. The paper's 0.9
# needs several times more rounds on the sharp cages a user drags.
SHRINK = 0.5


def _chi(det: _Floats, eps: float) -> tuple[_Floats, _Floats]:
    """``chi`` and the root ``sqrt(eps^2 + D^2)``; a folded triangle's chi without cancellation."""
    root = np.sqrt(eps * eps + det * det)
    with np.errstate(divide="ignore", invalid="ignore"):
        folded = 0.5 * (eps * eps) / (root - det)
    return np.where(det >= 0, 0.5 * (det + root), folded), root


def value_and_gradient(mesh: MeshTerms, x: _Floats, eps: float) -> tuple[float, _Floats]:
    """The regularized energy and its gradient for the free vertices (rows of ``free``)."""
    j = jacobians(mesh, x)
    a, b, c, d = j[:, 0], j[:, 1], j[:, 2], j[:, 3]
    det = a * d - b * c
    norm = a * a + b * b + c * c + d * d
    chi, root = _chi(det, eps)
    slope = chi / root
    area = mesh.area
    value = float((area * ((1.0 - THETA) * norm / chi + THETA * (det * det + 1.0) / chi)).sum())
    chi_squared = chi * chi
    scale = area * (1.0 - THETA) * 2.0 / chi
    # The derivative of D by J is the cofactor matrix (d, -c, -b, a).
    cofactor = area * (
        (1.0 - THETA) * (-norm * slope / chi_squared)
        + THETA * (2.0 * det / chi - (det * det + 1.0) * slope / chi_squared)
    )
    g00 = scale * a + cofactor * d
    g01 = scale * b - cofactor * c
    g10 = scale * c - cofactor * b
    g11 = scale * d + cofactor * a
    gradient = np.zeros_like(x)
    for v in range(3):
        gv = mesh.gradients[:, v]
        ids = mesh.triangles[:, v]
        np.add.at(gradient[:, 0], ids, g00 * gv[:, 0] + g01 * gv[:, 1])
        np.add.at(gradient[:, 1], ids, g10 * gv[:, 0] + g11 * gv[:, 1])
    return value, gradient[mesh.free].ravel()


def _minimize(mesh: MeshTerms, x: _Floats, eps: float) -> _Floats:
    """L-BFGS with Armijo backtracking on the free vertices."""
    value, gradient = value_and_gradient(mesh, x, eps)
    pairs: list[tuple[_Floats, _Floats]] = []
    for _ in range(INNER_STEPS):
        q = gradient.copy()
        alphas = []
        for s, y in reversed(pairs):
            alpha = float(s @ q) / float(y @ s)
            q -= alpha * y
            alphas.append(alpha)
        if pairs:
            s, y = pairs[-1]
            q *= float(s @ y) / float(y @ y)
        for (s, y), alpha in zip(pairs, reversed(alphas), strict=True):
            beta = float(y @ q) / float(y @ s)
            q += (alpha - beta) * s
        direction = -q
        slope = float(gradient @ direction)
        if not slope < 0:
            pairs.clear()
            direction = -gradient
            slope = -float(gradient @ gradient)
            if slope == 0:
                break
        step = 1.0
        for _ in range(BACKTRACKS):
            trial = x.copy()
            trial[mesh.free] += (step * direction).reshape(-1, 2)
            trial_value, trial_gradient = value_and_gradient(mesh, trial, eps)
            if trial_value <= value + ARMIJO * step * slope:
                break
            step *= 0.5
        else:
            break
        moved = step * direction
        change = trial_gradient - gradient
        if float(moved @ change) > 0:
            pairs.append((moved, change))
            if len(pairs) > MEMORY:
                pairs.pop(0)
        decrease = value - trial_value
        x, value, gradient = trial, trial_value, trial_gradient
        if decrease <= STALL * abs(value):
            break
    return x


def untangle(mesh: MeshTerms, x: _Floats) -> tuple[_Floats, bool]:
    """Return a placement whose triangles are all positive, and whether one was found."""
    lowest = float(determinants(mesh, x).min())
    if lowest > 0:
        return x, True
    eps = math.sqrt(1e-12 + 0.04 * lowest * lowest)
    for _ in range(OUTER_STEPS):
        before = value_and_gradient(mesh, x, eps)[0]
        x = _minimize(mesh, x, eps)
        after = value_and_gradient(mesh, x, eps)[0]
        lowest = float(determinants(mesh, x).min())
        if lowest > 0:
            settled = _minimize(mesh, x, FINAL_EPS)
            return (settled if determinants(mesh, settled).min() > 0 else x), True
        progress = max(1.0 - after / before, 1.0 - SHRINK)
        target = (1.0 - progress) * float(_chi(np.array([lowest]), eps)[0][0])
        # The eps at which the worst triangle's chi equals the target.
        eps = 2.0 * math.sqrt(target * (target - lowest))
    return x, False
