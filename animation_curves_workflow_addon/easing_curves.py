"""Plan local edits in frame/value coordinates, without modifying the source Action."""
from copy import deepcopy
from functools import lru_cache
import math
import struct

from . import curve_segments
from . import easing_presets as presets


def frame32(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("帧号必须是有限数值")
    if abs(value) > 1048574:
        raise ValueError("帧号超过 Blender 时间范围")
    return struct.unpack("f", struct.pack("f", value))[0]


def ordered(values, label="关键帧"):
    result = [frame32(x) for x in values]
    if any(x >= y for x, y in zip(result, result[1:])):
        raise ValueError(f"{label}必须递增，实际帧号不得重合")
    return result


def read(curve):
    fields = ("interpolation", "easing", "type", "back", "amplitude", "period",
              "handle_left_type", "handle_right_type", "select_control_point",
              "select_left_handle", "select_right_handle")
    states = []
    for key in curve.keyframe_points:
        state = {field: getattr(key, field) for field in fields}
        state.update(co=list(key.co), handle_left=list(key.handle_left), handle_right=list(key.handle_right))
        states.append(state)
    ordered([s["co"][0] for s in states])
    return states


def _line_handles(a, b):
    return [[x + (y - x) * ratio for x, y in zip(a, b)] for ratio in (1/3, 2/3)]


def capture(states):
    points = [{"co": k["co"], "left": k["handle_left"], "right": k["handle_right"]} for k in states]
    for i, key in enumerate(states[:-1]):
        if key["interpolation"] == 'LINEAR':
            points[i]["right"], points[i+1]["left"] = _line_handles(key["co"], states[i+1]["co"])
        elif key["interpolation"] != 'BEZIER':
            raise ValueError("复制形状需要连续的贝塞尔或线性段，其他类型可先复制拍点")
    points[0]["left"] = points[0]["co"]
    points[-1]["right"] = points[-1]["co"]
    return presets.capture(points)


def runs(states, channel, request):
    times = [s["co"][0] for s in states]
    if "start" in request or "end" in request:
        if "start" not in request or "end" not in request:
            raise ValueError("同时指定起始与结束帧")
        start, end = ordered([request["start"], request["end"]], "区间")
        if start < times[0] or end > times[-1]:
            raise ValueError("选段超出曲线已有键的范围，请缩小范围")
        return [(start, end)]
    if channel.get("intervals"):
        spans = []
        for span in channel["intervals"]:
            start, end = ordered(span, "已保存的选段")
            if start < times[0] or end > times[-1] or spans and start <= spans[-1][1]:
                raise ValueError("已保存的选段超出当前动画范围或相互重叠")
            spans.append((start, end))
        return spans
    selected = set(ordered(channel.get("frames", [])))
    if not selected or not selected.issubset(times):
        raise ValueError("未选中有效的关键帧，或原来的帧号已变化")
    if request.get("mode") in {"rebuild", "dense"} and len(selected) >= 2:
        return [(min(selected), max(selected))]
    result = []
    start = None
    for index, t in enumerate(times):
        if t in selected:
            if start is None:
                start = t
            if index + 1 == len(times) or times[index + 1] not in selected:
                if t > start:
                    result.append((start, t))
                start = None
    if not result:
        raise ValueError("请选中至少两个相邻关键帧，或明确指定一段范围")
    return result


def _pin(state, side):
    state["handle_" + side + "_type"] = "FREE"


def _boundary(states, frame):
    for state in states:
        if state["co"][0] == frame:
            return state
    try:
        curve_segments.insert_boundary(states, frame)
    except ValueError as error:
        raise ValueError(f"第 {frame:g} 帧无法无损切分，请先检查插值或交叉手柄") from error
    return next(s for s in states if s["co"][0] == frame)


def _new_key(template, time, value):
    state = deepcopy(template)
    state.update(co=[time, value], type="BREAKDOWN", handle_left=[time, value],
                 handle_right=[time, value], handle_left_type="FREE", handle_right_type="FREE",
                 select_control_point=True, select_left_handle=False, select_right_handle=False)
    return state


def _join(states, points):
    """Splice inner handles only. Both original endpoint values are authoritative."""
    pairs = []
    previous = None
    for point in points:
        frame = frame32(point["co"][0])
        if previous is not None and frame <= previous:
            raise ValueError("曲线过密，多个转折挤在同一小数帧，请减少次数或延长区间")
        previous = frame
        pairs.append((frame, point))
    start, end = pairs[0][0], pairs[-1][0]
    match = {s["co"][0]: s for s in states}
    result = []
    for frame, point in pairs:
        entry = match.get(frame)
        if entry is None:
            entry = _new_key(match[start], frame, point["co"][1])
        elif frame not in {start, end} and abs(entry["co"][1] - point["co"][1]) > 1e-6:
            raise ValueError(f"第 {frame:g} 帧已有姿势，请指定对应关系或选择重建")
        if frame != start:
            _pin(entry, "left")
            entry["handle_left"] = point["left"]
        if frame != end:
            _pin(entry, "right")
            entry["handle_right"] = point["right"]
            entry["interpolation"] = "BEZIER"
        result.append(entry)
    states[:] = [s for s in states if s["co"][0] < start] + result + [
        s for s in states if s["co"][0] > end]


def _direct(shape, first, last, options):
    x, y = first
    dx, dy = last[0] - x, last[1] - y
    if shape.get("value_mode") == "return":
        if dy != 0:
            raise ValueError("归位预设需应用于起止值相同的两帧")
        dy = options.get("amplitude", shape.get("source_amplitude", 1.0))
    def convert(pair):
        return [x + pair[0] * dx, y + pair[1] * dy]
    return [{key: convert(pair) for key, pair in point.items()} for point in shape["points"]]


def _fit_segment(evaluate, start, end, result, tolerance, depth=0):
    # Fit the cubic at four distinct times, then test intermediate samples.
    # Refit smaller spans when the source speed changes rapidly.
    h = (end - start) / 3
    a, b, c, d = (evaluate(t) for t in (start, start + h, end - h, end))
    b1 = (18*b - 9*c - 5*a + 2*d) / 6
    b2 = (18*c - 9*b - 5*d + 2*a) / 6
    for u in (0.125, 0.25, 0.5, 0.75, 0.875):
        v = 1-u
        fitted = a*v**3 + 3*b1*v*v*u + 3*b2*v*u*u + d*u**3
        if abs(fitted - evaluate(start + (end - start) * u)) > tolerance:
            mid = (start + end) / 2
            if depth >= 13 or frame32(mid) in (frame32(start), frame32(end)):
                raise ValueError("当前帧距不足以保留轨迹，请放宽区间或简化曲线")
            _fit_segment(evaluate, start, mid, result, tolerance, depth+1)
            _fit_segment(evaluate, mid, end, result, tolerance, depth+1)
            return
    result[-1]["right"] = [start + h, b1]
    result.append({"co": [end, d], "left": [end - h, b2], "right": [end, d]})


def _path_points(curve, start, end, shape, progress, tolerance):
    width = end - start
    def at(frame):
        fraction = min(1.0, max(0.0, (frame - start) / width))
        u = progress(fraction)
        if not 0 <= u <= 1:
            raise ValueError("沿原路径调速不能超出路径，请选择增加动作并明确允许越界")
        return float(curve.evaluate(start + width*u))
    result = [{"co": [start, at(start)], "left": [start, at(start)]}]
    for left, right in zip(shape["points"], shape["points"][1:]):
        _fit_segment(at, start + width*left["co"][0], start + width*right["co"][0], result, tolerance)
    return result


def _remap(states, selected, destinations):
    times = ordered(destinations, "目标拍点")
    if len(times) != len(selected):
        raise ValueError("拍点数与已有转折数不同，请指定相同数量的拍点")
    before = [key["co"][0] for key in selected]
    if before[0] != times[0] or before[-1] != times[-1]:
        raise ValueError("改时须保留两端，请在选段范围内指定首末拍点")
    for index, (key, frame) in enumerate(zip(selected, times)):
        for side, other in (("left", index-1), ("right", index+1)):
            if 0 <= other < len(times):
                ratio = (times[other] - frame) / (before[other] - before[index])
                point = key["handle_" + side]
                point[0] = frame + (point[0] - before[index]) * ratio
                _pin(key, side)
        key["co"][0] = frame
    ordered([s["co"][0] for s in states])


def _inverse_progress(shape, progress, fraction):
    if fraction in (0, 1):
        return fraction
    low, high = 0., 1.
    for _ in range(32):
        mid = (low + high) / 2
        if progress(mid) < fraction:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def _align(shape, selected, mapping, options):
    """Retain target landmarks; interpolate only the missing knots between them."""
    points = shape["points"]
    if not mapping and len(points) == len(selected):
        mapping = [[i, key["co"][0]] for i, key in enumerate(selected)]
    if not mapping and len(selected) > 2:
        raise ValueError(f"预设有 {len(points)} 个点，目标有 {len(selected)} 个姿势。请先指定转折对应帧")
    by_time = {k["co"][0]: k for k in selected}
    indices = {0: selected[0]["co"][0], len(points)-1: selected[-1]["co"][0]}
    for index, target in mapping:
        t = frame32(target)
        if type(index) is not int or not 0 <= index < len(points) or t not in by_time:
            raise ValueError("对应关系须指定有效的预设点和已有姿势帧")
        if index in indices and indices[index] != t:
            raise ValueError("对应关系冲突，不能移动选段端点")
        indices[index] = t
    ordered([indices[i] for i in sorted(indices)], "对应帧")
    output = []
    anchors = sorted(indices)
    for a, b in zip(anchors, anchors[1:]):
        left, right = by_time[indices[a]], by_time[indices[b]]
        subset = points[a:b+1]
        part = presets.capture(subset)
        if part.get("value_mode") == "return" and left["co"][1] != right["co"][1]:
            raise ValueError("对应的归位段需要起止值相同")
        chunk = _direct(part, left["co"], right["co"], options)
        # A target may have more authored poses than the template. Split its
        # normalized time at those poses, scaling each piece to the real poses.
        extra = [key for t, key in by_time.items() if indices[a] < t < indices[b]]
        if extra:
            local = [dict(co=p["co"], handle_left=p["left"], handle_right=p["right"],
                          interpolation="BEZIER") for p in chunk]
            for key in extra:
                _boundary(local, key["co"][0])
            chunk = []
            poses = [left, *extra, right]
            for first, last in zip(poses, poses[1:]):
                segment = [p for p in local if first["co"][0] <= p["co"][0] <= last["co"][0]]
                piece = _direct(capture(segment), first["co"], last["co"], options)
                if chunk:
                    chunk[-1]["right"] = piece.pop(0)["right"]
                chunk.extend(piece)
        if output:
            output[-1]["right"] = chunk[0]["right"]
            chunk = chunk[1:]
        output.extend(chunk)
    return output


def turns(shape):
    """Include extrema inside Bézier segments, even on a two-key selection."""
    points = shape["points"]
    for left, right in zip(points, points[1:]):
        yield left["co"]
        x, y = presets._segment_axes(left, right)
        for t in sorted(presets._extrema_parameters(y)):
            if 0 < t < 1:
                yield presets._bezier(x, t), presets._bezier(y, t)
    yield points[-1]["co"]


def prepare(request):
    mode = request.get("mode", "path")
    if mode not in {"path", "handles", "add", "dense", "rebuild", "stamp", "retime"}:
        raise ValueError("未知的缓动方式")
    options = request.get("options", {})
    shape = presets.profile(request.get("preset", "ease_in_out"), options)
    progress = lru_cache(maxsize=32768)(lambda t: presets.sample(shape, t))
    is_return = shape.get("value_mode") == "return"
    if mode in {"stamp", "retime"}:
        if not request.get("timing"):
            raise ValueError("请指定要复制的拍点")
        ordered(request["timing"], "拍点")
        return shape, progress, []
    if is_return and mode in {"path", "dense"}:
        raise ValueError("归位曲线需选用增加动作或重建")
    if mode == "handles" and len(shape["points"]) > 2:
        raise ValueError("只调手柄时请选择两点预设，多段形状请用增加动作")
    values = [y for _, y in turns(shape)]
    if mode == "dense" and (any(a > b for a,b in zip(values, values[1:])) or
                            any(a["co"][1] >= b["co"][1] for a,b in zip(shape["points"],shape["points"][1:]))):
        raise ValueError("密集动作调速需要时间始终向前的预设")
    warnings = []
    if not is_return and (min(values) < 0 or max(values) > 1):
        if mode in {"path", "dense"} or not request.get("allow_overshoot"):
            raise ValueError("预设包含越界，请改用增加动作或重建，并开启允许越界")
        warnings.append("允许越界，预备与回弹可能提前接触目标")
    return shape, progress, warnings


def plan(curve, original, spans, request, prepared, marks=()):
    shape, progress, _ = prepared
    mode = request.get("mode", "path")
    options = request.get("options", {})
    states = deepcopy(original)
    if mode not in {"stamp", "retime"} and options.get("strength", 1) == 0:
        return states, []
    locks = {frame32(x) for x in request.get("locks", [])}
    checks = []
    for start, end in spans:
        _boundary(states, start)
        _boundary(states, end)
        protected = sorted({start, end, *(t for t in locks if start < t < end)})
        for t in protected:
            _boundary(states, t)
        if mode == "stamp":
            for t in ordered(request["timing"], "拍点"):
                if not start <= t <= end:
                    raise ValueError("复制的拍点超出所选区间")
                _boundary(states, t)
            continue
        if mode in {"path", "dense"}:
            for t in marks:
                if start < t < end:
                    _boundary(states, t)
        active = [s for s in states if start <= s["co"][0] <= end]
        if mode == "retime":
            times = ordered(request["timing"], "拍点")
            if any(key["co"][0] in locks and t != key["co"][0] for key, t in zip(active, times)):
                raise ValueError("移动后的拍点与锁定帧冲突")
            _remap(states, active, times)
            continue
        if mode == "dense":
            for left, right in zip(protected, protected[1:]):
                segment = [k for k in active if left <= k["co"][0] <= right]
                width = right - left
                targets = [left + width*_inverse_progress(shape, progress, (k["co"][0]-left)/width) for k in segment]
                _remap(states, segment, targets)
            continue
        if mode == "rebuild":
            states = [s for s in states if not start < s["co"][0] < end or s["co"][0] in locks]
            active = [s for s in states if start <= s["co"][0] <= end]
        if mode == "add" and (request.get("mapping") or isinstance(request.get("preset"), dict)) and len(shape["points"]) > 2:
            if len(active) == 2 and not request.get("mapping"):
                points = _direct(shape, active[0]["co"], active[1]["co"], options)
            else:
                points = _align(shape, active, request.get("mapping"), options)
            _join(states, points)
            continue
        for first, last in zip(active, active[1:]):
            a, b = first["co"][0], last["co"][0]
            if mode == "path":
                if first["interpolation"] == "CONSTANT":
                    continue
                if first["interpolation"] == "LINEAR" or first["co"][1] == last["co"][1] and all(
                        handle[1] == first["co"][1] for handle in (first["handle_right"], last["handle_left"])):
                    points = _direct(shape, first["co"], last["co"], options)
                else:
                    points = _path_points(curve, a, b, shape, progress, 0.00002)
                checks.append((a,b))
            else:
                points = _direct(shape, first["co"], last["co"], options)
            _join(states, points)
    ordered([s["co"][0] for s in states])
    return states, checks
