"""Simple Geometry objects in warpX

A mechanism to provide simple geometries as an EmbeddedBoundary
object for warpX.

WarpX has the option to define complex shapes as analytical
functions. We use this ability to make it easy to place simple shapes
in the warpX universe and to translate and rotate them.

WarpX uses the following definition when given a function to define an
embedded object. Given x,y,z values to a function the point is either
inside or outside of a conductor depending on:

   > 0 inside the conductor
   < 0 outside of the conductor.

Every primitive returns a smooth function that is positive inside,
negative outside and exactly zero on its surface (where practical, an
approximate signed distance, e.g. r - sqrt(x**2 + y**2) for a cylinder).
Only the sign matters, so shapes are combined with min/max, which keep the
zero crossing exactly on the combined surface:

   union        A | B   ->  max(fA, fB)
   intersection A & B   ->  min(fA, fB)
   difference   A - B   ->  min(fA, -fB)

The result can be handed to warpX directly. Keeping the function smooth
(instead of a 0/1 step) lets AMReX's root finder locate the cut cells
quickly. Primitives must be strictly negative everywhere outside; a region
of exact zeros would be treated as surface.

PolygonRZ is the one primitive with comparisons: it is a distance times a
sign of +-1 from comparisons, and the sign only flips where the distance is
zero, so the function is still continuous and zero only on the surface (in
RZ for x >= 0: x < 0 counts as the axis, where a body that touches the axis
jumps from +|x| to -|x|).

eval() still returns 0/1 (inside/outside) for plotting and tests.
"""

import collections.abc
import copy
import os
import re
import sys
import warnings

import matplotlib.pyplot as plt
import numpy as np

from . import parser_stack


class BBox:
    """Axis-aligned bounding box for a geometry object.

    All values in the same units as the geometry (SI, typically meters).
    Unbounded dimensions use +/-np.inf.
    """

    def __init__(self, xmin, xmax, ymin, ymax, zmin, zmax):
        self.xmin = xmin
        self.xmax = xmax
        self.ymin = ymin
        self.ymax = ymax
        self.zmin = zmin
        self.zmax = zmax

    @property
    def cx(self):
        return (self.xmin + self.xmax) / 2

    @property
    def cy(self):
        return (self.ymin + self.ymax) / 2

    @property
    def cz(self):
        return (self.zmin + self.zmax) / 2

    @property
    def center(self):
        return (self.cx, self.cy, self.cz)

    @property
    def size(self):
        return (
            self.xmax - self.xmin,
            self.ymax - self.ymin,
            self.zmax - self.zmin,
        )

    def expanded(self, margin: float) -> "BBox":
        """Return a new BBox enlarged by margin in every direction."""
        return BBox(
            self.xmin - margin,
            self.xmax + margin,
            self.ymin - margin,
            self.ymax + margin,
            self.zmin - margin,
            self.zmax + margin,
        )

    def __repr__(self):
        return (
            f"BBox(x=[{self.xmin}, {self.xmax}], "
            f"y=[{self.ymin}, {self.ymax}], "
            f"z=[{self.zmin}, {self.zmax}])"
        )


class RZBBox:
    """Bounding box in RZ (cylindrical) coordinates.

    Stores (rmin, rmax, zmin, zmax).  rmin >= 0 always.
    Used for overlap checks in RZ simulations.
    """

    def __init__(self, rmin: float, rmax: float, zmin: float, zmax: float):
        self.rmin = max(0.0, rmin)
        self.rmax = rmax
        self.zmin = zmin
        self.zmax = zmax

    def expanded(self, margin: float) -> "RZBBox":
        """Return a new RZBBox enlarged by margin in every direction."""
        return RZBBox(
            self.rmin - margin,  # constructor clamps to >= 0
            self.rmax + margin,
            self.zmin - margin,
            self.zmax + margin,
        )

    def __repr__(self):
        return f"RZBBox(r=[{self.rmin}, {self.rmax}], z=[{self.zmin}, {self.zmax}])"


def bboxes_overlap(a, b, tolerance: float = 0) -> bool:
    """Return True if two bounding boxes overlap.

    Works with both BBox and RZBBox objects.

    Args:
        a, b: BBox or RZBBox objects (must be the same type).
        tolerance: Positive value shrinks both boxes before the check
            (useful to verify separation survives a later expansion).
            Negative value is equivalent to an expansion.

    Returns:
        True if the boxes intersect after applying tolerance.
    """
    if isinstance(a, RZBBox) and isinstance(b, RZBBox):
        return (
            a.rmin + tolerance < b.rmax - tolerance
            and b.rmin + tolerance < a.rmax - tolerance
            and a.zmin + tolerance < b.zmax - tolerance
            and b.zmin + tolerance < a.zmax - tolerance
        )
    elif isinstance(a, BBox) and isinstance(b, BBox):
        return (
            a.xmin + tolerance < b.xmax - tolerance
            and b.xmin + tolerance < a.xmax - tolerance
            and a.ymin + tolerance < b.ymax - tolerance
            and b.ymin + tolerance < a.ymax - tolerance
            and a.zmin + tolerance < b.zmax - tolerance
            and b.zmin + tolerance < a.zmax - tolerance
        )
    else:
        raise TypeError(
            "bboxes_overlap requires two BBox or two RZBBox objects, "
            f"got {type(a)} and {type(b)}"
        )


class BaseObject:
    """A BaseObject for geometries in warpX."""

    def __init__(self):
        self.name: str | None = None
        self.default_voltage: float | str = 0

    def __str__(self):
        return self.build_expr(rz=False)

    def __repr__(self):
        args = [
            f"{key.lstrip('_')}={value!r}"
            for key, value in vars(self).items()
            if not (key == "name" and value is None)
            and not (key == "default_voltage" and value == 0)
        ]
        return f"{type(self).__name__}({', '.join(args)})"

    def __add__(self, other):
        return Union(self, other)

    def __sub__(self, other):
        return Diff(self, other)

    def __mul__(self, other):
        return Intersection(self, other)

    @property
    def shape(self) -> str:
        return self.build_expr(rz=False)

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        """Return the WarpX expression string, optionally in RZ-optimized form.

        The expression is > 0 inside, < 0 outside and 0 on the surface.
        x, y, z are the coordinate expressions to evaluate the shape at.
        Transforms (Translate, Scale, Rotate) pass modified coordinates down
        the tree instead of rewriting the finished string, mirroring eval().
        """
        raise NotImplementedError(f"{type(self).__name__} must implement build_expr")

    def named(self, name: str, default_voltage: float | str = 0):
        """Set name and default_voltage and return self.

        Works for any object, including unions and transforms, e.g.
        ``Translate(letter, x=0.1).named("w", default_voltage=100)``.
        """
        self.name = name
        self.default_voltage = default_voltage
        return self

    def _children(self) -> tuple:
        """Return the sub-objects this object is built from."""
        return ()

    def _transforms(self) -> tuple:
        """Return (self,) for a transform (Translate, Scale, Rotate), else ()."""
        return ()

    def collect_named(
        self, registry: dict, placements: dict | None = None, _outer: tuple = ()
    ) -> None:
        """Populate registry with {name: obj} for all named conductors in this tree.

        A named object registers itself and hides any names below it.

        If placements is given, it gets {name: {key: placed}}, where placed is
        the object with the transforms above it in the tree applied, i.e., where
        the conductor really is, one entry per distinct path to it (a named
        object used at several places has several).
        """
        if self.name is not None:
            if registry.get(self.name, self) is not self:
                raise ValueError(f"conductor name {self.name!r} is used twice")
            registry[self.name] = self
            if placements is not None:
                placed = self
                for transform in reversed(_outer):  # innermost first
                    placed = transform._applied_to(placed)
                key = tuple(id(t) for t in _outer)
                placements.setdefault(self.name, {}).setdefault(key, placed)
            return
        outer = _outer + self._transforms()
        for child in self._children():
            child.collect_named(registry, placements, outer)

    def signed_value(self, x, y, z, rz: bool = False):
        """Evaluate the WarpX expression numerically (> 0 inside, < 0 outside).

        This evaluates exactly the string WarpX gets. With rz=True, x is the
        radial coordinate.
        """
        return evaluate_expr(self.build_expr(rz), x, y, z)

    def to_potential_expr(self, voltage, rz: bool, margin: float | None = None) -> str:
        """Return a WarpX potential expression assigning voltage to this object.

        See Geometry.to_potential_expr for margin.
        """
        if margin is None:
            margin = _default_margin([self], rz)
        region = self._region_expr(rz, margin)
        _check_parser_stack(
            "potential expression",
            [("the region", region), (f"the voltage {str(voltage)!r}", str(voltage))],
        )
        return f"if({region}, {voltage}, 0)"

    def _region_expr(self, rz: bool, margin: float) -> str:
        """Return the condition for being inside this object or within margin of it."""
        return f"{self.build_expr(rz)} > {_num(-margin)}"

    @property
    def bbox(self):
        raise NotImplementedError(f"{type(self).__name__} must implement bbox")

    @property
    def rz_bbox(self) -> RZBBox:
        raise NotImplementedError(f"{type(self).__name__} must implement rz_bbox")


class Intersection(BaseObject):
    def __init__(self, a, b):
        super().__init__()
        self.a = a
        self.b = b

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        terms = [o.build_expr(rz, x, y, z) for o in _flatten(self, Intersection)]
        return _nest("min", terms)

    def _children(self):
        return (self.a, self.b)

    def eval(self, x, y, z):
        a_eval = self.a.eval(x, y, z)
        b_eval = self.b.eval(x, y, z)

        return a_eval * b_eval

    @property
    def bbox(self):
        a, b = self.a.bbox, self.b.bbox
        return BBox(
            max(a.xmin, b.xmin),
            min(a.xmax, b.xmax),
            max(a.ymin, b.ymin),
            min(a.ymax, b.ymax),
            max(a.zmin, b.zmin),
            min(a.zmax, b.zmax),
        )

    @property
    def rz_bbox(self) -> RZBBox:
        a, b = self.a.rz_bbox, self.b.rz_bbox
        return RZBBox(
            max(a.rmin, b.rmin),
            min(a.rmax, b.rmax),
            max(a.zmin, b.zmin),
            min(a.zmax, b.zmax),
        )


class Union(BaseObject):
    def __init__(self, a, b):
        super().__init__()
        self.a = a
        self.b = b

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        terms = [o.build_expr(rz, x, y, z) for o in _flatten(self, Union)]
        return _nest("max", terms)

    def _children(self):
        return (self.a, self.b)

    def eval(self, x, y, z):
        a_eval = self.a.eval(x, y, z)
        b_eval = self.b.eval(x, y, z)

        return np.maximum(a_eval, b_eval)

    @property
    def bbox(self):
        a, b = self.a.bbox, self.b.bbox
        return BBox(
            min(a.xmin, b.xmin),
            max(a.xmax, b.xmax),
            min(a.ymin, b.ymin),
            max(a.ymax, b.ymax),
            min(a.zmin, b.zmin),
            max(a.zmax, b.zmax),
        )

    @property
    def rz_bbox(self) -> RZBBox:
        a, b = self.a.rz_bbox, self.b.rz_bbox
        return RZBBox(
            min(a.rmin, b.rmin),
            max(a.rmax, b.rmax),
            min(a.zmin, b.zmin),
            max(a.zmax, b.zmax),
        )


class Diff(BaseObject):
    def __init__(self, a, b):
        super().__init__()
        self.a = a
        self.b = b

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        a = self.a.build_expr(rz, x, y, z)
        b = self.b.build_expr(rz, x, y, z)
        return f"min({a}, -{b})"

    def _children(self):
        return (self.a, self.b)

    def eval(self, x, y, z):
        a_eval = self.a.eval(x, y, z)
        b_eval = self.b.eval(x, y, z)

        return np.where((a_eval - b_eval) > 0.5, 1, 0)

    @property
    def bbox(self):
        return self.a.bbox

    @property
    def rz_bbox(self) -> RZBBox:
        # Conservative: the subtracted region is interior, overall extent stays a's.
        # Subclasses that know the inner radius (e.g. CylinderZ_hollow) override this.
        return self.a.rz_bbox


def _num(value) -> str:
    """Format a number for an expression without float round-off noise.

    12 significant digits, e.g. 0.009000000000000001 -> 0.009.
    """
    return f"{float(value) + 0.0:.12g}"  # + 0.0 turns -0.0 into 0.0


def _shift(coord: str, offset) -> str:
    """Return the expression for coord - offset, avoiding a double minus."""
    if offset == 0:
        return coord
    if offset < 0:
        return f"({coord}+{_num(-offset)})"
    return f"({coord}-{_num(offset)})"


def _lincomb(a, u: str, b, v: str) -> str:
    """Return the expression for a*u + b*v, dropping zero terms and unit factors."""
    terms = ""
    for coef, var in ((a, u), (b, v)):
        if coef == 0:
            continue
        sign = "-" if coef < 0 else ("+" if terms else "")
        term = var if abs(coef) == 1 else f"{_num(abs(coef))}*{var}"
        terms += sign + term
    return f"({terms or '0'})"


def _rotated_range(a, ulo, uhi, b, vlo, vhi) -> tuple:
    """Return the (min, max) of a*u + b*v for u and v in the given ranges."""
    us = (0.0, 0.0) if a == 0 else (a * ulo, a * uhi)  # also avoids 0 * inf
    vs = (0.0, 0.0) if b == 0 else (b * vlo, b * vhi)
    return min(us) + min(vs), max(us) + max(vs)


def _check_order(lo_name, lo, hi_name, hi):
    if not lo < hi:
        raise ValueError(f"{lo_name} must be less than {hi_name}, got {lo} and {hi}")


def _check_positive(name, value):
    if not value > 0:
        raise ValueError(f"{name} must be positive, got {value}")


def _default_margin(objs, rz: bool) -> float:
    """Return a margin that covers WarpX's approximation of the surface.

    WarpX evaluates the potential on a piecewise linear surface, which is off
    by about dx**2 / (8 * curvature radius). That stays below 1% of an object's
    size as long as the grid resolves the object at all.
    """
    extents = []
    for obj in objs:
        if rz:
            bb = obj.rz_bbox
            extents += [bb.rmax - bb.rmin, bb.zmax - bb.zmin]
        else:
            extents += obj.bbox.size
    extents = [e for e in extents if 0 < e < np.inf]
    return 0.01 * min(extents) if extents else 0.0


def _nest(func: str, args) -> str:
    """Return func(...) over args as a balanced tree of two-argument calls.

    The WarpX parser's min/max take two arguments; a balanced tree keeps the
    nesting depth at log2(len(args)) even for hundreds of electrodes.
    """
    if len(args) == 1:
        return args[0]
    mid = len(args) // 2
    return f"{func}({_nest(func, args[:mid])}, {_nest(func, args[mid:])})"


def _min(*args: str) -> str:
    return _nest("min", args)


def _union_all(objs: list):
    """Return the union of objs as a balanced tree (the object itself for one)."""
    if len(objs) == 1:
        return objs[0]
    mid = len(objs) // 2
    return Union(_union_all(objs[:mid]), _union_all(objs[mid:]))


def _collect_conductors(obj) -> tuple[dict, dict]:
    """Return ({name: obj}, {name: placed}) for the named conductors in obj.

    placed is where the conductor is in the whole geometry: the named object
    with the transforms above it applied, or the union of all places where
    the same named object is used.
    """
    registry, placements = {}, {}
    obj.collect_named(registry, placements)
    placed = {name: _union_all(list(p.values())) for name, p in placements.items()}
    return registry, placed


def _flatten(obj, cls) -> list:
    """Return the operands of a chain of cls (e.g. a + b + c) as a flat list."""
    # iterative, so that long chains do not hit the recursion limit
    leaves, stack = [], [obj]
    while stack:
        node = stack.pop()
        if type(node).build_expr is cls.build_expr:
            stack.extend(reversed(node._children()))
        else:
            leaves.append(node)
    return leaves


_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def _caller_stacklevel() -> int:
    """Return the warnings.warn stacklevel of the first caller outside this package.

    Called by the function that warns; also right through str(), subclasses
    and other entry points.
    """
    frame, level = sys._getframe(1), 1
    while frame.f_back is not None and os.path.abspath(
        frame.f_code.co_filename
    ).startswith(_PACKAGE_DIR + os.sep):
        frame, level = frame.f_back, level + 1
    return level


def _check_parser_stack(what: str, parts) -> None:
    """Warn if the WarpX/AMReX parser stack is too small for an expression.

    parts are (label, expression) pairs that the parser evaluates one after
    the other with the same stack, e.g., the conditions and voltages of the
    if() chain of a potential, so the largest one counts and is named.
    The warnings point at the user's call. Parts that
    parser_stack_size cannot analyze (e.g., a voltage with a user-defined
    function) are reported in a warning of their own.
    """
    stacklevel = _caller_stacklevel()
    sizes = [parser_stack.parser_stack_size(expr) for _, expr in parts]
    known = [(n, label) for n, (label, _) in zip(sizes, parts, strict=True) if n]
    need, label = max(known, key=lambda k: k[0], default=(0, ""))
    limit = parser_stack.AMREX_PARSER_STACK_SIZE
    if need > limit:
        where = f" (for {label})" if label else ""
        warnings.warn(
            f"the {what} needs {need} entries on the WarpX/AMReX parser stack"
            f"{where}, but the stack has {limit} (AMREX_PARSER_STACK_SIZE), so "
            "WarpX will abort at startup; simplify it, e.g., with fewer shapes "
            "or fewer PolygonRZ edges",
            stacklevel=stacklevel,
        )
    unknown = [label or expr[:80] for n, (label, expr) in zip(sizes, parts, strict=True)
               if n is None]  # fmt: skip
    if unknown:
        warnings.warn(
            f"could not check the WarpX/AMReX parser stack for {unknown[0]} in the "
            f"{what}: parser_stack_size does not handle its syntax (user-defined "
            "functions, a < b < c, several statements)",
            stacklevel=stacklevel,
        )


def evaluate_expr(expr: str, x, y, z):
    """Evaluate a WarpX expression string generated by this package with numpy."""
    namespace = {
        "max": np.maximum,
        "min": np.minimum,
        "sqrt": np.sqrt,
        "where": np.where,
        "x": x,
        "y": y,
        "z": z,
    }
    expr = re.sub(r"\bif\(", "where(", expr)  # if is a keyword in Python
    return eval(expr, {"__builtins__": {}}, namespace)


def _rho(rz: bool, x: str, y: str) -> str:
    """Return the radial distance from the z-axis (x is r in RZ)."""
    return x if rz else f"sqrt({x}**2 + {y}**2)"


def _between(coord: str, lo, hi) -> list[str]:
    """Return terms that are positive for lo < coord < hi (skips infinite bounds)."""
    terms = []
    if np.isfinite(lo):
        terms.append(_shift(coord, lo))
    if np.isfinite(hi):
        terms.append(f"({_num(hi)}-{coord})")
    return terms


class Translate(BaseObject):
    def __init__(self, obj, x=0, y=0, z=0):
        super().__init__()
        self.obj = obj
        self.dx = x
        self.dy = y
        self.dz = z

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        if rz:
            self._check_rz()
        return self.obj.build_expr(
            rz, _shift(x, self.dx), _shift(y, self.dy), _shift(z, self.dz)
        )

    def _check_rz(self):
        """Raise unless this translation keeps the geometry axisymmetric."""
        if self.dy != 0:
            raise ValueError(f"RZ geometry has no y direction, got y={self.dy}")
        if self.dx != 0:
            rmin = self.obj.rz_bbox.rmin
            if rmin <= 0 or rmin + self.dx <= 0:
                raise ValueError(
                    f"translating by x={self.dx} in RZ only works for a ring that "
                    f"stays off the axis, but the object starts at r={rmin}"
                )

    def _children(self):
        return (self.obj,)

    def _transforms(self):
        return (self,)

    def _applied_to(self, obj):
        """Return this transform applied to obj instead of self.obj."""
        transform = copy.copy(self)
        transform.obj, transform.name, transform.default_voltage = obj, None, 0
        return transform

    def eval(self, x, y, z):
        return self.obj.eval(x - self.dx, y - self.dy, z - self.dz)

    @property
    def bbox(self):
        b = self.obj.bbox
        return BBox(
            b.xmin + self.dx,
            b.xmax + self.dx,
            b.ymin + self.dy,
            b.ymax + self.dy,
            b.zmin + self.dz,
            b.zmax + self.dz,
        )

    @property
    def rz_bbox(self) -> RZBBox:
        b = self.obj.rz_bbox
        # In RZ, x is the radial coordinate; dx shifts the r-extent.
        return RZBBox(
            b.rmin + self.dx,  # RZBBox constructor clamps to >= 0
            b.rmax + self.dx,
            b.zmin + self.dz,
            b.zmax + self.dz,
        )


class Scale(BaseObject):
    """Scale a geometry object around the origin.

    Parameters:
        obj: Geometry object to scale
        sx, sy, sz: Scale factors per axis (must be > 0)

    Example::

        # Double the radius of a cylinder
        big = Scale(Cylinder(radius=0.01), sx=2, sy=2)
        # Stretch a box in z only
        tall = Scale(box, sz=3)
    """

    def __init__(self, obj, sx=1, sy=1, sz=1):
        super().__init__()
        _check_positive("sx", sx)
        _check_positive("sy", sy)
        _check_positive("sz", sz)
        self.obj = obj
        self.sx = sx
        self.sy = sy
        self.sz = sz

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        if rz and self.sx != self.sy:
            raise ValueError(
                "RZ geometry needs the same radial scale, "
                f"got sx={self.sx} and sy={self.sy}"
            )
        if self.sx != 1:
            x = f"({x}/{_num(self.sx)})"
        if self.sy != 1:
            y = f"({y}/{_num(self.sy)})"
        if self.sz != 1:
            z = f"({z}/{_num(self.sz)})"
        return self.obj.build_expr(rz, x, y, z)

    def _children(self):
        return (self.obj,)

    def _transforms(self):
        return (self,)

    def _applied_to(self, obj):
        """Return this transform applied to obj instead of self.obj."""
        transform = copy.copy(self)
        transform.obj, transform.name, transform.default_voltage = obj, None, 0
        return transform

    def eval(self, x, y, z):
        return self.obj.eval(x / self.sx, y / self.sy, z / self.sz)

    @property
    def bbox(self):
        b = self.obj.bbox
        return BBox(
            b.xmin * self.sx,
            b.xmax * self.sx,
            b.ymin * self.sy,
            b.ymax * self.sy,
            b.zmin * self.sz,
            b.zmax * self.sz,
        )

    @property
    def rz_bbox(self) -> RZBBox:
        b = self.obj.rz_bbox
        return RZBBox(
            b.rmin * self.sx,
            b.rmax * self.sx,
            b.zmin * self.sz,
            b.zmax * self.sz,
        )


def scale_around(obj, sx=1, sy=1, sz=1, cx=0, cy=0, cz=0):
    """Scale obj by (sx, sy, sz) around an arbitrary center point.

    Equivalent to: translate to origin, scale, translate back.

    Example::

        # Scale cylinder by 2x in z around its base (z=0)
        scaled = scale_around(cyl, sz=2, cz=0)
    """
    return Translate(
        Scale(Translate(obj, x=-cx, y=-cy, z=-cz), sx, sy, sz),
        x=cx,
        y=cy,
        z=cz,
    )


def scale_to_bbox_center(obj, sx=1, sy=1, sz=1):
    """Scale obj around its own bounding box center.

    Example::

        # Double the size of an electrode around its own center
        big = scale_to_bbox_center(electrode, sx=2, sy=2, sz=2)
    """
    bb = obj.bbox
    return scale_around(obj, sx, sy, sz, bb.cx, bb.cy, bb.cz)


class Rotate(BaseObject):
    """Rotate a geometry object around the x, y, or z axis through the origin.

    Parameters:
        obj: Geometry object to rotate
        angle: Rotation angle in radians (counter-clockwise when viewed from +axis)
        axis: Rotation axis — 'x', 'y', or 'z' (default 'z')

    Example::

        # Rotate a box 45 degrees around the z-axis
        rotated = Rotate(box, angle=np.pi / 4, axis="z")
    """

    def __init__(self, obj, angle, axis="z"):
        super().__init__()
        if axis not in ("x", "y", "z"):
            raise ValueError(f"axis must be 'x', 'y', or 'z', got {axis!r}")
        self.obj = obj
        self.angle = angle
        self.axis = axis

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        # round so that e.g. cos(pi/2) = 6e-17 becomes an exact 0
        c = round(float(np.cos(self.angle)), 12)
        s = round(float(np.sin(self.angle)), 12)
        if rz:
            return self._build_rz_expr(c, s, x, y, z)
        if self.axis == "z":
            x, y = _lincomb(c, x, s, y), _lincomb(-s, x, c, y)
        elif self.axis == "y":
            x, z = _lincomb(c, x, s, z), _lincomb(-s, x, c, z)
        elif self.axis == "x":
            y, z = _lincomb(c, y, s, z), _lincomb(-s, y, c, z)
        return self.obj.build_expr(rz, x, y, z)

    def _build_rz_expr(self, c, s, x, y, z) -> str:
        """Return the expression in RZ, which only allows flipping z."""
        if self.axis == "z":
            return self.obj.build_expr(True, x, y, z)  # axisymmetric
        if s != 0:
            raise ValueError(
                f"rotating around {self.axis} by {self.angle} tilts the axis of "
                "symmetry, which RZ geometry cannot do"
            )
        return self.obj.build_expr(True, x, y, z if c > 0 else f"(-{z})")

    def _children(self):
        return (self.obj,)

    def _transforms(self):
        return (self,)

    def _applied_to(self, obj):
        """Return this transform applied to obj instead of self.obj."""
        transform = copy.copy(self)
        transform.obj, transform.name, transform.default_voltage = obj, None, 0
        return transform

    def eval(self, x, y, z):
        c, s = np.cos(self.angle), np.sin(self.angle)
        if self.axis == "z":
            return self.obj.eval(c * x + s * y, -s * x + c * y, z)
        elif self.axis == "y":
            return self.obj.eval(c * x + s * z, y, -s * x + c * z)
        else:  # axis == "x"
            return self.obj.eval(x, c * y + s * z, -s * y + c * z)

    @property
    def bbox(self):
        b = self.obj.bbox
        # same rounding as build_expr, so that right angles stay exact
        c = round(float(np.cos(self.angle)), 12)
        s = round(float(np.sin(self.angle)), 12)
        if self.axis == "z":
            x = _rotated_range(c, b.xmin, b.xmax, -s, b.ymin, b.ymax)
            y = _rotated_range(s, b.xmin, b.xmax, c, b.ymin, b.ymax)
            return BBox(*x, *y, b.zmin, b.zmax)
        elif self.axis == "y":
            x = _rotated_range(c, b.xmin, b.xmax, -s, b.zmin, b.zmax)
            z = _rotated_range(s, b.xmin, b.xmax, c, b.zmin, b.zmax)
            return BBox(*x, b.ymin, b.ymax, *z)
        else:  # axis == "x"
            y = _rotated_range(c, b.ymin, b.ymax, -s, b.zmin, b.zmax)
            z = _rotated_range(s, b.ymin, b.ymax, c, b.zmin, b.zmax)
            return BBox(b.xmin, b.xmax, *y, *z)

    @property
    def rz_bbox(self) -> RZBBox:
        # Conservative: derive max radial extent from the 3D bbox corners.
        b = self.bbox
        rmax = max(abs(b.xmin), abs(b.xmax), abs(b.ymin), abs(b.ymax))
        return RZBBox(0, rmax, b.zmin, b.zmax)


class Cylinder(BaseObject):
    def __init__(self, radius, name=None, default_voltage=0):
        super().__init__()
        _check_positive("radius", radius)
        self.radius = radius
        self.name = name
        self.default_voltage = default_voltage

    def eval(self, x, y, z):
        val = self.radius**2 - (x**2 + y**2)
        val = np.where(val > 0, 1, 0)
        return val

    @property
    def bbox(self):
        r = self.radius
        return BBox(-r, r, -r, r, -np.inf, np.inf)

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        return f"({_num(self.radius)}-{_rho(rz, x, y)})"

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(0, self.radius, -np.inf, np.inf)


class CylinderZ(Intersection):
    def __init__(self, radius, zmin, zmax, name=None, default_voltage=0):
        a = Cylinder(radius)
        b = SlabZ(zmin, zmax)
        super().__init__(a, b)
        self.name = name
        self.default_voltage = default_voltage


class SlabZ(BaseObject):
    """Infinite slab zmin < z < zmax (unbounded in x and y)."""

    def __init__(self, zmin, zmax):
        super().__init__()
        _check_order("zmin", zmin, "zmax", zmax)
        self.zmin = zmin
        self.zmax = zmax

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        return _min(*_between(z, self.zmin, self.zmax))

    def eval(self, x, y, z):
        val = (z > self.zmin) * (z < self.zmax) * np.ones_like(x)
        return np.asarray(val, dtype=float)

    @property
    def bbox(self):
        return BBox(-np.inf, np.inf, -np.inf, np.inf, self.zmin, self.zmax)

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(0, np.inf, self.zmin, self.zmax)


class CylinderZ_hollow(Diff):
    def __init__(
        self, radius_outer, radius_inner, zmin, zmax, name=None, default_voltage=0
    ):
        _check_positive("radius_inner", radius_inner)
        _check_order("radius_inner", radius_inner, "radius_outer", radius_outer)
        self._r_inner = radius_inner
        self._r_outer = radius_outer
        self._zmin = zmin
        self._zmax = zmax
        a = CylinderZ(radius_outer, zmin, zmax)
        dz = (zmax - zmin) * 0.75  # some extra space
        z_mid = (zmin + zmax) * 0.5
        b = CylinderZ(radius_inner, z_mid - dz, z_mid + dz)
        super().__init__(a, b)
        self.name = name
        self.default_voltage = default_voltage

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        rho = _rho(rz, x, y)
        return _min(
            *_between(rho, self._r_inner, self._r_outer),
            *_between(z, self._zmin, self._zmax),
        )

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(self._r_inner, self._r_outer, self._zmin, self._zmax)


class Box(BaseObject):
    def __init__(
        self, xmin, xmax, ymin, ymax, zmin, zmax, name=None, default_voltage=0
    ):
        super().__init__()
        _check_order("xmin", xmin, "xmax", xmax)
        _check_order("ymin", ymin, "ymax", ymax)
        _check_order("zmin", zmin, "zmax", zmax)
        self.name = name
        self.default_voltage = default_voltage
        self.xmin = xmin
        self.xmax = xmax
        self.ymin = ymin
        self.ymax = ymax
        self.zmin = zmin
        self.zmax = zmax

    def eval(self, x, y, z):
        val = (
            (x > self.xmin)
            * (x < self.xmax)
            * (y > self.ymin)
            * (y < self.ymax)
            * (z > self.zmin)
            * (z < self.zmax)
        )
        # Convert to float, handling both scalar and array inputs
        val = np.asarray(val, dtype=float)
        return val

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        terms = _between(x, self.xmin, self.xmax)
        if not rz:
            terms += _between(y, self.ymin, self.ymax)
        terms += _between(z, self.zmin, self.zmax)
        return _min(*terms)

    @property
    def bbox(self):
        return BBox(self.xmin, self.xmax, self.ymin, self.ymax, self.zmin, self.zmax)

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(max(0.0, self.xmin), self.xmax, self.zmin, self.zmax)


class Torus(BaseObject):
    """Torus with major radius R (distance from z-axis to tube center)
    and minor radius r (tube radius). Axis aligned with z-axis.

    Parameters:
        major_radius: Distance from z-axis to center of tube
        minor_radius: Radius of the tube itself
        z_center: Z-position of the torus center (default 0)

    Example::

        # Torus at z=0.1m with 10mm major radius and 1mm minor radius
        torus = Torus(major_radius=0.010, minor_radius=0.001, z_center=0.1)
    """

    def __init__(
        self, major_radius, minor_radius, z_center=0, name=None, default_voltage=0
    ):
        super().__init__()
        _check_positive("minor_radius", minor_radius)
        if major_radius < 0:
            raise ValueError(f"major_radius must not be negative, got {major_radius}")
        self.name = name
        self.default_voltage = default_voltage
        self.R = major_radius
        self.r = minor_radius
        self.z0 = z_center

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        # Signed distance to the tube: r - sqrt((rho - R)^2 + (z - z0)^2)
        rho = _rho(rz, x, y)
        r, big_r = _num(self.r), _num(self.R)
        return f"({r}-sqrt(({rho}-{big_r})**2 + {_shift(z, self.z0)}**2))"

    def eval(self, x, y, z):
        r_xy = np.sqrt(x**2 + y**2)
        val = self.r**2 - ((r_xy - self.R) ** 2 + (z - self.z0) ** 2)
        val = np.where(val > 0, 1, 0)
        return val

    @property
    def bbox(self):
        extent = self.R + self.r
        return BBox(
            -extent, extent, -extent, extent, self.z0 - self.r, self.z0 + self.r
        )

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(
            self.R - self.r, self.R + self.r, self.z0 - self.r, self.z0 + self.r
        )


class Cone(BaseObject):
    """Cone along z-axis from z1 to z2, with radii r1 and r2.

    Parameters:
        z1, z2: Axial extent (z1 < z2)
        r1, r2: Radii at z1 and z2 respectively

    Example::

        # Cone from z=0 to z=0.1m, tapering from 10mm to 5mm radius
        cone = Cone(z1=0.0, z2=0.1, r1=0.010, r2=0.005)
    """

    def __init__(self, z1, z2, r1, r2, name=None, default_voltage=0):
        super().__init__()
        _check_order("z1", z1, "z2", z2)
        if r1 < 0 or r2 < 0 or r1 + r2 == 0:
            raise ValueError(f"radii must not be negative or both 0, got {r1}, {r2}")
        self.name = name
        self.default_voltage = default_voltage
        self.z1 = z1
        self.z2 = z2
        self.r1 = r1
        self.r2 = r2

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        # Linear interpolation: r(z) = r1 + (r2-r1)*(z-z1)/(z2-z1)
        # Inside cone if: rho < r(z) AND z1 < z < z2
        z1, z2 = self.z1, self.z2
        slope = (self.r2 - self.r1) / (z2 - z1)
        op = "-" if slope < 0 else "+"
        r_of_z = f"{_num(self.r1)} {op} {_num(abs(slope))}*{_shift(z, z1)}"
        return _min(f"({r_of_z}-{_rho(rz, x, y)})", *_between(z, z1, z2))

    def eval(self, x, y, z):
        # Linear interpolation of radius
        slope = (self.r2 - self.r1) / (self.z2 - self.z1)
        r_z = self.r1 + slope * (z - self.z1)

        # Inside cone if r_xy < r(z) and z in range
        r_xy = np.sqrt(x**2 + y**2)
        inside_cone = (r_xy < r_z) * (z > self.z1) * (z < self.z2)
        val = inside_cone.astype(float)
        return val

    @property
    def bbox(self):
        rmax = max(self.r1, self.r2)
        return BBox(-rmax, rmax, -rmax, rmax, self.z1, self.z2)

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(0, max(self.r1, self.r2), self.z1, self.z2)


def _check_simple(pts) -> None:
    """Raise ValueError unless the closed outline pts is a simple polygon.

    Edges that are not neighbours must not cross or touch (this also rejects a
    vertex used twice or lying on another edge), and neighbouring edges must not
    fold back onto each other.  "Touch" allows for rounding: distances below
    1e-12 of the outline size count as zero.  Each edge is tested against all
    later edges at once with numpy.
    """
    a = np.asarray(pts, dtype=float)
    b = np.roll(a, -1, axis=0)
    n = len(a)
    size = float(np.max(a.max(axis=0) - a.min(axis=0)))
    eps = 1e-12 * size  # a length
    # A cross product (q - o) x (p - o) is the distance of p from the line
    # through o and q times |q - o|: compare it with eps times that length.

    def cross(o, p, q):  # cross product (p - o) x (q - o), broadcast over edges
        return (p[..., 0] - o[..., 0]) * (q[..., 1] - o[..., 1]) - (
            p[..., 1] - o[..., 1]
        ) * (q[..., 0] - o[..., 0])

    def within(lo, hi, p):  # p, on the line through lo and hi, is on the segment
        return np.all(
            (np.minimum(lo, hi) - eps <= p) & (p <= np.maximum(lo, hi) + eps), axis=-1
        )

    for i in range(n - 1):
        j = np.arange(i + 1, n)
        c, d = a[j], b[j]
        p1, p2 = a[i], b[i]
        tol_cd = eps * np.hypot(*(d - c).T)  # for distances from the lines cd
        tol_12 = eps * float(np.hypot(*(p2 - p1)))  # from the line p1 p2
        d1, d2 = cross(c, d, p1), cross(c, d, p2)
        d3, d4 = cross(p1, p2, c), cross(p1, p2, d)
        crossing = ((d1 > tol_cd) & (d2 < -tol_cd) | (d1 < -tol_cd) & (d2 > tol_cd)) & (
            (d3 > tol_12) & (d4 < -tol_12) | (d3 < -tol_12) & (d4 > tol_12)
        )
        touching = (
            ((np.abs(d1) <= tol_cd) & within(c, d, p1))
            | ((np.abs(d2) <= tol_cd) & within(c, d, p2))
            | ((np.abs(d3) <= tol_12) & within(p1, p2, c))
            | ((np.abs(d4) <= tol_12) & within(p1, p2, d))
        )
        neighbour = (j == i + 1) | ((i == 0) & (j == n - 1))
        if np.any((crossing | touching) & ~neighbour):
            raise ValueError("polygon edges touch or cross: the outline is not simple")
        # neighbours share one vertex; they overlap if they leave it in the same
        # direction: the end of the shorter one lies on the longer one
        for k in j[neighbour]:
            shared, u, v = (b[i], a[i], b[k]) if k == i + 1 else (a[i], b[i], a[k])
            du, dv = u - shared, v - shared
            longer = max(float(np.hypot(*du)), float(np.hypot(*dv)))
            if (
                abs(du[0] * dv[1] - du[1] * dv[0]) <= eps * longer
                and np.dot(du, dv) > 0
            ):
                raise ValueError("polygon edges overlap: the outline is not simple")


def _scaled(coef, expr: str) -> str:
    """Return the expression for coef*expr (empty for a zero coefficient)."""
    if coef == 0:
        return ""
    return expr if coef == 1 else f"{_num(coef)}*{expr}"


def _minus(u: str, coef, t: str) -> str:
    """Return the expression for u - coef*t."""
    if coef == 0:
        return u
    sign = "-" if coef > 0 else "+"
    return f"({u}{sign}{_scaled(abs(coef), t)})"


def _product(args) -> str:
    """Return the product of args as a balanced tree, like _nest."""
    if len(args) == 1:
        return args[0]
    mid = len(args) // 2
    return f"({_product(args[:mid])}*{_product(args[mid:])})"


_POLYGON_EDGES_WARN = 256  # PolygonRZ warns above this number of edges


class PolygonRZ(BaseObject):
    """Body of revolution about the z-axis with a polygonal (z, r) cross-section.

    Electrodes from engineering drawings (stepped bores, chamfered apertures,
    conical noses, cavities) are given by the vertices of their half
    cross-section in the (z, r) plane, in either orientation. The polygon must
    be simple (its edges neither cross nor touch) and lie in r >= 0; it may have
    edges on the axis (a solid body), which are not surfaces. The vertices are
    rounded to the 12 significant digits that the expression has. Radii within
    1e-12 of the outline size of zero count as on the axis, and consecutive
    vertices that close are dropped (rounding noise, e.g. from arcs). In RZ,
    x < 0 counts as the axis.

    The expression is the signed distance in the (z, r) plane, which is the
    distance to the body of revolution: the distance to the nearest edge (edges
    on the axis left out), positive inside, negative outside and zero on the
    outline. Inside or outside follows from the number of edges crossed by a
    ray in +z, as in eval(). The edges are combined in balanced min and product
    trees, so the nesting grows with log2 of the number of edges. This matters
    because the WarpX/AMReX parser evaluates with a stack of 16 entries: in 3D
    the expression needs about 6-8 for 10 edges (depending on the shape), 12
    for 130, 14 for 514 and 15 for 1026 edges. Combining shapes adds about one
    per level of the balanced union. Geometry.build_eb_expr and
    to_potential_expr warn when the whole expression needs more than 16 (see
    parser_stack_size). Long outlines also take long to compile when WarpX
    starts, once for the EB function and once for the potential: on one core,
    about 0.1 s for 130 edges, 1 s for 256, 16 s for 514 and 4 min for 1026
    edges, so PolygonRZ warns above 256 edges.

    Parameters:
        points: sequence of (z, r) vertices

    Example::

        # A plasma electrode: a 3 mm thick disc with a 6.5 mm radius aperture,
        # a 0.5 mm straight bore and a 45 deg chamfer on the downstream side
        pe = PolygonRZ(
            [(0, 6.5e-3), (0.5e-3, 6.5e-3), (3e-3, 9e-3), (3e-3, 20e-3), (0, 20e-3)]
        )
    """

    def __init__(self, points, name=None, default_voltage=0):
        super().__init__()
        try:
            if isinstance(points, collections.abc.Iterator):
                points = list(points)  # e.g., zip(z, r)
            # a copy: later changes to points do not leak in
            pts = np.array(points, dtype=float)
        except (TypeError, ValueError) as err:
            raise ValueError("points must be a sequence of (z, r) pairs") from err
        if pts.ndim != 2 or pts.shape[1] != 2:
            raise ValueError(
                f"points must be a sequence of (z, r) pairs, got shape {pts.shape}"
            )
        if not np.all(np.isfinite(pts)):
            raise ValueError("polygon vertices must be finite")
        if len(pts) < 3:
            raise ValueError(f"a polygon needs at least 3 vertices, got {len(pts)}")
        # The expression writes 12 significant digits (_num): work with the
        # outline as written, so that the inside test, the distance and eval()
        # agree with the vertices WarpX gets, also for nearly horizontal edges.
        pts = np.array([[float(_num(v)) for v in p] for p in pts], dtype=float)
        # rounding noise, e.g. from arcs computed with sin/cos: radii within 1e-12
        # of the outline size of the axis are on the axis, and vertices that close
        # to the next one repeat it
        eps = 1e-12 * float(np.max(pts.max(axis=0) - pts.min(axis=0)))
        pts[np.abs(pts[:, 1]) <= eps, 1] = 0.0
        step = np.max(np.abs(pts - np.roll(pts, -1, axis=0)), axis=1)  # to the next
        keep = step > eps
        if not np.any(keep):
            keep[0] = True
        pts = pts[keep]
        if len(pts) < 3:
            raise ValueError(f"a polygon needs at least 3 vertices, got {len(pts)}")
        if np.any(pts[:, 1] < 0):
            raise ValueError("polygon vertices must have r >= 0")
        _check_simple(pts)  # a simple polygon also has a non-zero area
        if len(pts) > _POLYGON_EDGES_WARN:
            warnings.warn(
                f"PolygonRZ with {len(pts)} edges: the WarpX/AMReX parser takes long "
                "to compile the expression when WarpX starts (on one core, about "
                "16 s for 514 edges and 4 min for 1026); consider simplifying the "
                "outline, e.g., by merging short edges of discretized arcs",
                stacklevel=2,
            )
        pts.flags.writeable = False
        self.points = pts
        self.name = name
        self.default_voltage = default_voltage

    def __repr__(self):
        pts = ", ".join(f"({float(zv)!r}, {float(rv)!r})" for zv, rv in self.points)
        args = [f"[{pts}]"]
        if self.name is not None:
            args.append(f"name={self.name!r}")
        if self.default_voltage != 0:
            args.append(f"default_voltage={self.default_voltage!r}")
        return f"PolygonRZ({', '.join(args)})"

    def _edges(self):
        pts = self.points
        return zip(pts, np.roll(pts, -1, axis=0), strict=True)

    def build_expr(self, rz: bool, x="x", y="y", z="z") -> str:
        # the distance uses the radial coordinate as is; the inside test counts
        # x < 0 in RZ as the axis, so that a ring translated in x is not mirrored
        rho = _rho(rz, x, y)
        rho_sign = f"max({x}, 0)" if rz else rho
        dist2, signs = [], []
        for (za, ra), (zb, rb) in self._edges():
            dz, dr = float(zb - za), float(rb - ra)
            u, v = _shift(z, za), _shift(rho, ra)
            if not (ra == 0 and rb == 0):
                # squared distance to the edge (an edge on the axis is no surface):
                # t is the clamped position of the nearest point along the edge
                length2 = dz * dz + dr * dr
                t = f"max(0, min(1, {_lincomb(dz / length2, u, dr / length2, v)}))"
                dist2.append(f"({_minus(u, dz, t)}**2 + {_minus(v, dr, t)}**2)")
            if ra != rb:
                # the ray from (z, rho) in +z crosses this edge (half-open in r)
                lo, hi = (ra, rb) if ra < rb else (rb, ra)
                q = _lincomb(1, u, -dz / dr, _shift(rho_sign, ra))  # z - z_edge(rho)
                r = rho_sign
                signs.append(f"(1-2*(({r}>={_num(lo)})*({r}<{_num(hi)})*({q}<0)))")
        # an odd number of crossings is inside: the product of the signs is then -1
        return f"(-{_product(signs)}*sqrt({_min(*dist2)}))"

    def eval(self, x, y, z):
        rho = np.sqrt(np.asarray(x, dtype=float) ** 2 + np.asarray(y, dtype=float) ** 2)
        z = np.asarray(z, dtype=float)
        inside = np.zeros(np.broadcast(rho, z).shape, dtype=bool)
        for (za, ra), (zb, rb) in self._edges():
            if ra == rb:
                continue  # parallel to the z-axis: never crossed by r = const
            cross = ((ra > rho) != (rb > rho)) & (
                z < za + (rho - ra) * (zb - za) / (rb - ra)
            )
            inside ^= cross
        return inside.astype(float)

    @property
    def bbox(self):
        rmax = float(self.points[:, 1].max())
        zmin, zmax = float(self.points[:, 0].min()), float(self.points[:, 0].max())
        return BBox(-rmax, rmax, -rmax, rmax, zmin, zmax)

    @property
    def rz_bbox(self) -> RZBBox:
        return RZBBox(
            float(self.points[:, 1].min()),
            float(self.points[:, 1].max()),
            float(self.points[:, 0].min()),
            float(self.points[:, 0].max()),
        )


class RoundedCylinderZ(Union):
    """Cylinder with filleted (rounded) edges at top and/or bottom.

    Parameters:
        radius: Cylinder outer radius
        zmin, zmax: Axial extent
        fillet_radius: Radius of the fillet (rounding) at edges
        fillet_top: Add fillet at top (default True)
        fillet_bottom: Add fillet at bottom (default True)

    Example::

        # 10mm radius cylinder from z=0 to z=0.05m with 1mm fillets
        cyl = RoundedCylinderZ(radius=0.010, zmin=0.0, zmax=0.05, fillet_radius=0.001)
    """

    def __init__(
        self,
        radius,
        zmin,
        zmax,
        fillet_radius,
        fillet_top=True,
        fillet_bottom=True,
        name=None,
        default_voltage=0,
    ):
        _check_positive("fillet_radius", fillet_radius)
        _check_order("fillet_radius", fillet_radius, "radius", radius)
        height = (fillet_top + fillet_bottom) * fillet_radius
        if height > zmax - zmin:
            raise ValueError(
                f"fillets of {fillet_radius} do not fit between {zmin} and {zmax}"
            )

        # Main cylinder body (reduced height to accommodate fillets)
        z_body_min = zmin + (fillet_radius if fillet_bottom else 0)
        z_body_max = zmax - (fillet_radius if fillet_top else 0)
        body = CylinderZ(radius, z_body_min, z_body_max)

        # Full height core, fills the end caps inside the fillets
        core = CylinderZ(radius - fillet_radius, zmin, zmax)

        parts = [body, core]

        # Bottom fillet (torus)
        if fillet_bottom:
            bottom_fillet = Torus(
                major_radius=radius - fillet_radius,
                minor_radius=fillet_radius,
                z_center=zmin + fillet_radius,
            )
            parts.append(bottom_fillet)

        # Top fillet (torus)
        if fillet_top:
            top_fillet = Torus(
                major_radius=radius - fillet_radius,
                minor_radius=fillet_radius,
                z_center=zmax - fillet_radius,
            )
            parts.append(top_fillet)

        # Union all parts
        result = parts[0]
        for part in parts[1:]:
            result = Union(result, part)

        super().__init__(result.a, result.b)
        self.name = name
        self.default_voltage = default_voltage


class RoundedCylinderZ_hollow(Diff):
    """Hollow cylinder with filleted edges.

    Parameters:
        radius_outer: Outer radius
        radius_inner: Inner radius (hollow bore)
        zmin, zmax: Axial extent
        fillet_radius: Radius of fillets
        fillet_top, fillet_bottom: Enable fillets at top/bottom

    Example::

        # Hollow cylinder (tube) with rounded edges
        tube = RoundedCylinderZ_hollow(
            radius_outer=0.011,
            radius_inner=0.010,
            zmin=0.0,
            zmax=0.05,
            fillet_radius=0.001,
        )
    """

    def __init__(
        self,
        radius_outer,
        radius_inner,
        zmin,
        zmax,
        fillet_radius,
        fillet_top=True,
        fillet_bottom=True,
        name=None,
        default_voltage=0,
    ):
        _check_positive("radius_inner", radius_inner)
        _check_order("radius_inner", radius_inner, "radius_outer", radius_outer)
        self._r_inner = radius_inner
        # Outer rounded cylinder
        outer = RoundedCylinderZ(
            radius_outer, zmin, zmax, fillet_radius, fillet_top, fillet_bottom
        )

        # Inner cylinder to subtract (make it taller to ensure clean subtraction)
        dz = (zmax - zmin) * 0.75
        z_mid = (zmin + zmax) * 0.5
        inner = CylinderZ(radius_inner, z_mid - dz, z_mid + dz)

        super().__init__(outer, inner)
        self.name = name
        self.default_voltage = default_voltage

    @property
    def rz_bbox(self) -> RZBBox:
        bb = self.a.rz_bbox  # outer rounded cylinder's rz_bbox
        return RZBBox(self._r_inner, bb.rmax, bb.zmin, bb.zmax)


class Geometry:
    def __init__(self, obj, rz: bool = False):
        self.object = obj
        self.rz = rz
        # conductors: {name: the named object}; _placed: {name: where it is in
        # the geometry, with the transforms above it applied}
        self.conductors, self._placed = _collect_conductors(obj)

    def build_eb_expr(self) -> str:
        """Return the WarpX embedded-boundary expression string.

        Warns if the expression needs more than the 16 entries of the WarpX/AMReX
        parser stack (see parser_stack_size). The check takes about 0.8 s per MB
        of expression; str(geometry) does the same.
        """
        expr = self.object.build_expr(rz=self.rz)
        _check_parser_stack("embedded-boundary expression", [("", expr)])
        return expr

    def __str__(self):
        return self.build_eb_expr()

    def __repr__(self):
        return f"Geometry({self.object!r}, rz={self.rz})"

    @property
    def bbox(self):
        return self.object.bbox

    @property
    def rz_bbox(self):
        return self.object.rz_bbox

    def eval(self, x, y, z):
        return self.object.eval(x, y, z)

    def to_potential_expr(self, volt_dict=None, margin: float | None = None) -> str:
        """Return a combined WarpX potential expression for all named conductors.

        Each conductor's voltage applies inside the conductor's own shape and
        within margin of its surface. If regions overlap, the first conductor wins.

        Args:
            volt_dict: mapping of conductor name → voltage (number or string).
                Missing names use the conductor's default_voltage.
            margin: distance from a conductor's surface (m) that still gets its
                voltage. WarpX evaluates the potential on an approximate surface,
                so this has to be larger than zero and smaller than the gap between
                conductors. The default is 1% of the smallest conductor size.

        Returns:
            Combined potential expression string, or "0" if all voltages are zero.

        Warns if the expression needs more than the 16 entries of the WarpX/AMReX
        parser stack (see parser_stack_size).
        """
        if volt_dict is None:
            volt_dict = {}
        unknown = set(volt_dict) - set(self.conductors)
        if unknown:
            raise ValueError(
                f"unknown conductors {sorted(unknown)}, "
                f"available: {sorted(self.conductors)}"
            )
        if margin is None:
            # from the named objects: Scale does not rescale expression values,
            # so a margin in their units stays the same fraction of the size
            margin = _default_margin(self.conductors.values(), self.rz)

        parts, names = [], []
        for name, obj in self.conductors.items():
            voltage = volt_dict.get(name, obj.default_voltage)
            # Skip purely numeric zeros
            try:
                if float(voltage) == 0.0:
                    continue
            except (TypeError, ValueError):
                pass  # string voltages are never skipped
            parts.append((self._placed[name]._region_expr(self.rz, margin), voltage))
            names.append(name)

        if not parts:
            return "0"

        # the if() chain evaluates one condition or voltage at a time
        checks = []
        for name, (region, v) in zip(names, parts, strict=True):
            checks.append((f"the region of conductor {name!r}", region))
            checks.append((f"the voltage {str(v)!r} of conductor {name!r}", str(v)))
        _check_parser_stack("potential expression", checks)
        result = "0"
        for region, voltage in reversed(parts):
            result = f"if({region}, {voltage}, {result})"
        return result

    def plot(self, xmin, xmax, Nx, ymin, ymax, Ny, zmin, zmax, Nz):
        x = np.linspace(xmin, xmax, Nx)
        y = np.linspace(ymin, ymax, Ny)
        z = np.linspace(zmin, zmax, Nz)

        X, Y, Z = np.meshgrid(x, y, z, indexing="ij")

        x_edges = np.linspace(xmin, xmax, Nx + 1)
        y_edges = np.linspace(ymin, ymax, Ny + 1)
        z_edges = np.linspace(zmin, zmax, Nz + 1)

        X_edges, Y_edges, Z_edges = np.meshgrid(
            x_edges, y_edges, z_edges, indexing="ij"
        )

        values = self.eval(X, Y, Z)

        fig = plt.figure(figsize=(10, 10))
        ax = fig.add_subplot(111, projection="3d")

        filled = values > 0

        colors = np.empty(filled.shape, dtype=object)
        colors[filled] = "blue"

        ax.voxels(X_edges, Y_edges, Z_edges, filled, facecolors=colors, edgecolor="k")

        ax.set_xlim(xmin, xmax)
        ax.set_ylim(ymin, ymax)
        ax.set_zlim(zmin, zmax)

        ax.set_xlabel("X Axis")
        ax.set_ylabel("Y Axis")
        ax.set_zlabel("Z Axis")

        ax.view_init(elev=10, azim=45, roll=-90)

        plt.show()
