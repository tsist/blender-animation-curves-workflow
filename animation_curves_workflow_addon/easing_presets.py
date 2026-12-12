"""Editable cubic easing profiles and a versioned, portable preset library."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


BUILTINS = {
    "linear": "匀速",
    "ease_in": "缓入",
    "ease_out": "缓出",
    "ease_in_out": "缓入缓出",
    "quick_stop": "快起急停",
    "anticipate": "蓄力",
    "overshoot": "过冲",
    "anticipate_overshoot": "蓄力与过冲",
    "spring": "弹簧回稳",
    "bounce": "落地弹跳",
}

# (outgoing width, outgoing value, incoming width, incoming value)
_BASIC_HANDLES = {
    "linear": (1 / 3, 1 / 3, 1 / 3, 2 / 3),
    "ease_in": (0.40, 0.00, 0.25, 0.55),
    "ease_out": (0.25, 0.45, 0.40, 1.00),
    "ease_in_out": (0.42, 0.00, 0.42, 1.00),
    "quick_stop": (0.12, 0.66, 0.50, 1.00),
}
_EFFECT_DEFAULTS = {
    "anticipate": (0.12, 0.28, 1),
    "overshoot": (0.12, 0.32, 1),
    "anticipate_overshoot": (0.12, 0.55, 1),
    "spring": (0.18, 0.55, 3),
    "bounce": (0.22, 0.48, 3),
}
_OPTIONS = {"strength", "reverse", "amplitude", "duration", "count", "start", "end"}
_POINT_FIELDS = ("co", "left", "right")
_LIBRARY_VERSION = 1
_RETURN_MODE = "return"
# Even the longest effect needs a positive-width interval for the main travel.
_MIN_TRAVEL = 1e-6


def _number(value, label, lower=None, upper=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是有限数值")
    try:
        value = float(value)
    except OverflowError as error:
        raise ValueError(f"{label} 必须是有限数值") from error
    if not math.isfinite(value):
        raise ValueError(f"{label} 必须是有限数值")
    if (lower is not None and value < lower) or (upper is not None and value > upper):
        raise ValueError(f"{label} 超出允许范围")
    return value


def _options(options):
    if options is None:
        return {}
    if not isinstance(options, Mapping) or options.keys() - _OPTIONS:
        raise ValueError("预设参数包含无法识别的字段")
    result = dict(options)
    for field in ("strength", "duration", "start", "end"):
        if field in result:
            result[field] = _number(result[field], field, 0, 1)
    if "amplitude" in result:
        result["amplitude"] = _number(result["amplitude"], "amplitude", 0)
    if "reverse" in result and type(result["reverse"]) is not bool:
        raise ValueError("reverse 必须为布尔值")
    if "count" in result:
        count = result["count"]
        if type(count) is not int or not 0 <= count <= 32:
            raise ValueError("count 必须是 0 至 32 的整数")
    return result


def _point(co, left=None, right=None):
    return {
        "co": list(co),
        "left": list(co if left is None else left),
        "right": list(co if right is None else right),
    }


def _read_points(points):
    if not isinstance(points, (list, tuple)) or len(points) < 2:
        raise ValueError("曲线至少需要两个控制点")
    result = []
    for index, point in enumerate(points):
        if not isinstance(point, Mapping):
            raise ValueError(f"第 {index + 1} 个控制点格式无效")
        coords = {}
        for name in _POINT_FIELDS:
            pair = point.get(name)
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError(f"第 {index + 1} 个控制点的 {name} 必须有两个坐标")
            coords[name] = [_number(axis, f"第 {index + 1} 个控制点的 {name}") for axis in pair]
        result.append(coords)
    return result


def _segment_axes(first, second):
    controls = first["co"], first["right"], second["left"], second["co"]
    return tuple(zip(*controls))


def _time_handles(x):
    start, outgoing, incoming, end = x
    width = end - start
    if not 0 < width < math.inf:
        raise ValueError("控制点的时间必须严格递增")
    outgoing = (outgoing - start) / width
    incoming = (incoming - start) / width
    if not math.isfinite(outgoing) or not math.isfinite(incoming):
        raise ValueError("时间手柄超出可表示范围")

    # x'(t)/3 is a quadratic in Bernstein form. Crossed handles can still
    # define a single-valued function of time, including the stationary case.
    first = outgoing
    middle = incoming - outgoing
    last = 1 - incoming
    if not math.isfinite(middle):
        raise ValueError("时间手柄超出可表示范围")
    if first < 0 or last < 0:
        raise ValueError("贝塞尔时间手柄导致时间倒退")
    if middle < 0:
        # The endpoint terms dominate the negative middle term exactly when
        # its magnitude is at most the geometric mean of the endpoint terms.
        limit = math.sqrt(first) * math.sqrt(last)
        if -middle > limit + 8 * math.ulp(max(-middle, limit)):
            raise ValueError("贝塞尔时间手柄导致时间倒退")
    return outgoing, incoming


def _shape(shape):
    if not isinstance(shape, Mapping):
        raise ValueError("曲线形状应是包含 points 的字典")
    mode = shape.get("value_mode")
    if mode is not None and mode != _RETURN_MODE:
        raise ValueError("曲线形状的值模式无效")
    points = _read_points(shape.get("points"))
    end_value = 0 if mode == _RETURN_MODE else 1
    if points[0]["co"] != [0, 0] or points[-1]["co"] != [1, end_value]:
        raise ValueError(f"曲线形状应从 (0, 0) 开始，在 (1, {end_value}) 结束")
    for first, second in zip(points, points[1:]):
        x, _ = _segment_axes(first, second)
        _time_handles(x)
    result = {"points": points}
    if mode == _RETURN_MODE:
        result["value_mode"] = _RETURN_MODE
        if "source_amplitude" in shape:
            amplitude = _number(shape["source_amplitude"], "source_amplitude")
            if amplitude <= 0:
                raise ValueError("source_amplitude 必须为正数")
            result["source_amplitude"] = amplitude
    elif "source_amplitude" in shape:
        raise ValueError("只有归位形状可以保存 source_amplitude")
    return result


def _mix(first, second, weight):
    return (1 - weight) * first + weight * second


def _bezier(values, t):
    first, second, third, last = values
    left = _mix(first, second, t)
    middle = _mix(second, third, t)
    right = _mix(third, last, t)
    return _mix(_mix(left, middle, t), _mix(middle, right, t), t)


def sample(shape, u):
    """Evaluate at normalized time, including a return-to-start motion's offset."""
    u = _number(u, "u", 0, 1)
    points = _shape(shape)["points"]
    times = [point["co"][0] for point in points]
    index = bisect_right(times, u) - 1
    if u == times[index]:
        return points[index]["co"][1]

    x, y = _segment_axes(points[index], points[index + 1])
    outgoing, incoming = _time_handles(x)
    target = (u - x[0]) / (x[-1] - x[0])
    lower, upper = 0.0, 1.0
    for _ in range(56):
        mid = (lower + upper) / 2
        time = _bezier((0.0, outgoing, incoming, 1.0), mid)
        if time == target or mid == lower or mid == upper:
            return _bezier(y, mid)
        if time < target:
            lower = mid
        else:
            upper = mid
    return _bezier(y, (lower + upper) / 2)


def _line(end_value=1):
    return [
        _point((0, 0), right=(1 / 3, end_value / 3)),
        _point((1, end_value), left=(2 / 3, 2 * end_value / 3)),
    ]


def _basic(preset, start, end):
    out_width, out_value, in_width, in_value = _BASIC_HANDLES[preset]
    out_width = out_width if start is None else start
    in_x = 1 - (in_width if end is None else end)
    if preset == "linear":
        out_value, in_value = out_width, in_x
    return [
        _point((0, 0), right=(out_width, out_value)),
        _point((1, 1), left=(in_x, in_value)),
    ]


def _smooth_knots(knots, start, end):
    """Interpolate event knots with shared tangents and no extra extrema."""
    result = [_point(knot) for knot in knots]
    slopes = []
    for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
        if not x1 > x0:
            raise ValueError("预设的次数和持续时长无法排成不同时间点")
        slopes.append((y1 - y0) / (x1 - x0))

    tangents = [0.0]
    for before, after in zip(slopes, slopes[1:]):
        same_direction = (before > 0 and after > 0) or (before < 0 and after < 0)
        # Keeping the tangent at or below both secants preserves each adjacent
        # segment's direction. Opposite signs indicate an explicit extremum.
        tangent = math.copysign(min(abs(before), abs(after)), before) if same_direction else 0.0
        tangents.append(tangent)
    tangents.append(0.0)

    for index, ((x0, y0), (x1, y1)) in enumerate(zip(knots, knots[1:])):
        width = x1 - x0
        outgoing = start if index == 0 and start is not None else 1 / 3
        incoming = end if index == len(knots) - 2 and end is not None else 1 / 3
        out_x = width * outgoing
        in_x = width * incoming
        result[index]["right"] = [min(x1, x0 + out_x), y0 + out_x * tangents[index]]
        result[index + 1]["left"] = [max(x0, x1 - in_x), y1 - in_x * tangents[index + 1]]
    return result


def _spring_knots(first_hit, duration, amplitude, count):
    # Alternating extrema, with an explicit first peak and exact rest pose.
    return [
        (first_hit + duration * (index + 0.5) / count,
         1 + (-1) ** index * amplitude * 0.55 ** index)
        for index in range(count)
    ]


def _bounce_knots(first_hit, duration, amplitude, count):
    # Successive flights shorten. Keep every impact and each rebound apex.
    widths = [0.62 ** index for index in range(count)]
    total_width = sum(widths)
    elapsed = 0.0
    knots = []
    for index, width in enumerate(widths):
        apex = first_hit + duration * (elapsed + width / 2) / total_width
        knots.append((apex, 1 - amplitude * 0.46 ** index))
        elapsed += width
        if index + 1 < count:
            knots.append((first_hit + duration * elapsed / total_width, 1))
    return knots


def _bounce_handles(points):
    # Each contact is a change of velocity, while the adjacent apices retain
    # horizontal handles. The default one-third widths give parabolic flights.
    for index in range(1, len(points), 2):
        impact = points[index]
        frame, value = impact["co"]
        for side, neighbor in (("left", index - 1), ("right", index + 1)):
            if neighbor < len(points):
                other_frame, other_value = points[neighbor]["co"]
                fraction = abs(impact[side][0] - frame) / abs(other_frame - frame)
                impact[side][1] = _mix(value, other_value, min(1.0, 2 * fraction))


def _effect(preset, options):
    default_amplitude, default_duration, default_count = _EFFECT_DEFAULTS[preset]
    amplitude = options.get("amplitude", default_amplitude)
    duration = min(options.get("duration", default_duration), 1 - _MIN_TRAVEL)
    count = options.get("count", default_count)
    start, end = options.get("start"), options.get("end")
    if not amplitude or not duration or (preset in {"spring", "bounce"} and not count):
        return _basic("ease_in_out", start, end)

    preparation = duration if preset == "anticipate" else 0.0
    recovery = 0.0 if preset == "anticipate" else duration
    if preset == "anticipate_overshoot":
        preparation = recovery = duration / 2

    knots = [(0.0, 0.0)]
    if preparation:
        knots.extend(((preparation * 0.55, -amplitude), (preparation, 0.0)))
    if recovery:
        first_hit = 1 - recovery
        knots.append((first_hit, 1.0))
        if preset == "spring":
            knots.extend(_spring_knots(first_hit, recovery, amplitude, count))
        elif preset == "bounce":
            knots.extend(_bounce_knots(first_hit, recovery, amplitude, count))
        else:
            knots.append((first_hit + recovery * 0.45, 1 + amplitude))
    knots.append((1.0, 1.0))
    points = _smooth_knots(knots, start, end)
    if preset == "bounce":
        _bounce_handles(points)
    return points


def profile(preset, options=None):
    """Build or adjust a normalized shape without changing the input.

    Start and end control handle width as a fraction of the adjacent segment.
    Strength blends with linear progress (zero offset for a return shape).
    A saved shape keeps its knots and handles; only strength and reverse apply.
    """
    options = _options(options)
    if isinstance(preset, str):
        if preset not in BUILTINS:
            raise ValueError(f"没有名为 {preset!r} 的内置预设")
        if preset in _BASIC_HANDLES:
            points = _basic(preset, options.get("start"), options.get("end"))
        else:
            points = _effect(preset, options)
        shape = {"points": points}
    else:
        shape = _shape(preset)

    strength = options.get("strength", 1.0)
    is_return = shape.get("value_mode") == _RETURN_MODE
    end_value = 0 if is_return else 1
    if strength == 0:
        shape["points"] = _line(end_value)
    elif strength < 1:
        for point in shape["points"]:
            for name in _POINT_FIELDS:
                x, y = point[name]
                point[name][1] = _mix(x * end_value, y, strength)
    if options.get("reverse"):
        def flip(pair):
            x, y = pair
            return 1 - x, y if is_return else 1 - y

        shape["points"] = [
            _point(flip(point["co"]), flip(point["right"]), flip(point["left"]))
            for point in reversed(shape["points"])
        ]
    return _shape(shape)


def _extrema_parameters(values):
    y0, y1, y2, y3 = values
    first, middle, last = y1 - y0, y2 - y1, y3 - y2
    a = first - 2 * middle + last
    b = 2 * (middle - first)
    c = first
    if not a:
        return (-c / b,) if b else ()
    discriminant = b * b - 4 * a * c
    if discriminant < 0:
        return ()
    q = -0.5 * (b + math.copysign(math.sqrt(discriminant), b))
    return (q / a, c / q) if q else (0.0,)


def _return_scale(points):
    maximum = 0.0
    for first, second in zip(points, points[1:]):
        _, y = _segment_axes(first, second)
        maximum = max(maximum, abs(y[0]), abs(y[-1]))
        for t in _extrema_parameters(y):
            if 0 < t < 1:
                maximum = max(maximum, abs(_bezier(y, t)))
    return maximum


def capture(points):
    """Normalize editable Bézier points in frame/value coordinates.

    Unequal endpoints use their signed value difference. Equal endpoints use
    the greatest absolute excursion and mark the result as a return shape.
    Apply that shape to equal target values, scaling the offset by either the
    saved source_amplitude or an amplitude specified for the target.
    A fully flat selection becomes a zero-offset shape. Constant and linear
    source interpolation must be handled by the caller before taking a capture.
    """
    points = _read_points(points)
    time0, value0 = points[0]["co"]
    time1, value1 = points[-1]["co"]
    width = _number(time1 - time0, "片段时长")
    if width <= 0:
        raise ValueError("片段末端必须晚于起点")
    height = _number(value1 - value0, "片段端点差")
    is_return = height == 0
    if is_return:
        height = max(abs(point[field][1] - value0) for point in points for field in _POINT_FIELDS) or 1.0
    _number(height, "片段值域")

    for point in points:
        for field in _POINT_FIELDS:
            x, y = point[field]
            point[field] = [(x - time0) / width, (y - value0) / height]

    shape = {"points": points}
    if is_return:
        shape["value_mode"] = _RETURN_MODE
        scale = _return_scale(points)
        if scale:
            shape["source_amplitude"] = height * scale
            for point in points:
                for field in _POINT_FIELDS:
                    point[field][1] /= scale
    return _shape(shape)


def _library(library):
    if not isinstance(library, Mapping):
        raise ValueError("预设库必须是字典")
    version = library.get("version")
    if type(version) is not int or version != _LIBRARY_VERSION:
        raise ValueError("预设库的版本不受支持")
    presets = library.get("presets")
    if not isinstance(presets, Mapping):
        raise ValueError("预设库的 presets 必须是字典")
    validated = {}
    for name, entry in presets.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(entry, Mapping):
            raise ValueError("预设条目必须包含有效名称和内容")
        category = entry.get("category")
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f"预设 {name!r} 缺少分类")
        try:
            validated[name] = {"category": category, "shape": _shape(entry.get("shape"))}
        except ValueError as error:
            raise ValueError(f"预设 {name!r} 的形状无效：{error}") from error
    return {"version": _LIBRARY_VERSION, "presets": validated}


def _unique_keys(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"预设库包含重复字段 {name!r}")
        result[name] = value
    return result


def library_load(path):
    """Read and validate a UTF-8 library. A missing file represents an empty library."""
    try:
        with Path(path).open(encoding="utf-8-sig") as handle:
            library = json.load(handle, object_pairs_hook=_unique_keys)
    except FileNotFoundError:
        return {"version": _LIBRARY_VERSION, "presets": {}}
    return _library(library)


def library_save(path, library):
    """Validate, write a sibling temporary file, then atomically replace the destination."""
    library = _library(library)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp",
                                mode="w", encoding="utf-8", newline="\n", delete=False) as handle:
            temporary_path = Path(handle.name)
            json.dump(library, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if library_load(temporary_path) != library:
            raise ValueError("预设库暂存文件与输入内容不一致")
        os.replace(temporary_path, target)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def library_merge(current, incoming, replace=False):
    """Merge independent libraries, refusing differing same-name entries by default."""
    if type(replace) is not bool:
        raise ValueError("replace 必须为布尔值")
    result = _library(current)
    entries = result["presets"]
    for name, entry in _library(incoming)["presets"].items():
        if name in entries and entries[name] != entry and not replace:
            raise ValueError(f"预设 {name!r} 已存在，请改名或明确替换")
        entries[name] = entry
    return result
