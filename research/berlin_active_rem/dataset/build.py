"""Block geometry and connected 3D airspace loader."""

from __future__ import annotations

from pathlib import Path
import numpy as np
from scipy.sparse.csgraph import connected_components

from online.policy import Airspace


def block(i: int):
    """Load OSM building height field and largest connected safe 3D airspace component for block i."""
    d = Path(f"dataset/block{i}")
    h = np.load(d / "geo.npz")["H"]
    space = Airspace(h)
    _, cc = connected_components(space.graph)
    largest = np.bincount(cc).argmax()
    keep = cc == largest
    space.nodes = space.nodes[keep]
    space.ids = {tuple(p): j for j, p in enumerate(space.nodes)}
    space.graph = space.graph[keep][:, keep]
    return d, space
