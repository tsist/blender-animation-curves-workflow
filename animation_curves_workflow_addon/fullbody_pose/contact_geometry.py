# SPDX-License-Identifier: GPL-3.0-or-later
"""Recover the long axis of a rounded handle from the picked surface patch."""
from math import cos, pi, sin

import numpy as np


def grasp_frame(surface, near, normal, tangent, thickness):
    """Keep the artist's axial direction while compensating for screen projection."""
    if thickness <= .002:
        return normal, tangent
    second = normal.cross(tangent).normalized()
    step = min(.018, .24 * thickness)
    gradients = []
    for i in range(8):
        angle = i * pi / 4
        direction = cos(angle) * tangent + sin(angle) * second
        point, face_normal, _ = surface.nearest(near + step * direction)
        # A cap, another object part or a sharp crease is outside this patch.
        if point is None or normal.dot(face_normal) < .79:
            continue
        gradients.append((face_normal.dot(tangent), face_normal.dot(second)))
    if len(gradients) < 5:
        return normal, tangent
    changes = np.asarray(gradients)
    changes -= changes.mean(axis=0)
    variances, vectors = np.linalg.eigh(changes.T @ changes / len(changes))
    if variances[1] < .001 or variances[0] > .10 * variances[1]:
        return normal, tangent
    axis = (float(vectors[0, 0]) * tangent + float(vectors[1, 0]) * second).normalized()
    if axis.dot(tangent) < 0:
        axis.negate()
    return normal, axis
