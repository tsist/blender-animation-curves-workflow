"""Scoped easing operations shared by the animation sidebar and blenderctl."""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass, field

import bpy
from bpy.app.handlers import persistent

from . import curve_segments, easing_curves as curves, native
from .production_slot import _slot_bags
from .production_drivers import require_undriven


_RECORD = "acw_easing_v1"
_SESSIONS = {}
_COLLECTIONS = {"OBJECT": "objects", "LIGHT": "lights", "CAMERA": "cameras",
                "MATERIAL": "materials", "MATERIAL_NODETREE": "materials", "KEY": "shape_keys"}


def _owner(channel):
    kind = channel.get("owner_type", "OBJECT")
    name = channel.get("object")
    if kind not in _COLLECTIONS or not isinstance(name, str):
        raise ValueError("请选择有效的动画对象和数据类型")
    value = getattr(bpy.data, _COLLECTIONS[kind]).get(name)
    if value is None:
        raise ValueError(f"找不到目标 {name}")
    if kind == "MATERIAL_NODETREE":
        value = value.node_tree
    if value is None:
        raise ValueError(f"{name} 没有节点树")
    return value


def _owners(obj):
    yield "OBJECT", obj.name, obj
    if obj.type in {"CAMERA", "LIGHT"}:
        yield obj.type, obj.data.name, obj.data
    keys = getattr(obj.data, "shape_keys", None)
    if keys:
        yield "KEY", keys.name, keys
    for slot in obj.material_slots:
        material = slot.material
        if material:
            yield "MATERIAL", material.name, material
            if material.node_tree:
                yield "MATERIAL_NODETREE", material.name, material.node_tree


def _bag(action, identifier):
    if not action:
        raise ValueError("目标没有绑定动作")
    slot, bag = _slot_bags(action).get(identifier, (None, None))
    if bag is None:
        raise ValueError(f"找不到动作槽 {identifier} 的曲线")
    return slot, bag


def selected_channels(context, *, explicit_range=False):
    """Resolve selection through the bound slot, including data and shape keys."""
    objects = list(context.selected_objects or [])
    if context.active_object and context.active_object not in objects:
        objects.append(context.active_object)
    in_graph = getattr(context.area, "type", "") == "GRAPH_EDITOR"
    visible = set(context.visible_fcurves or []) if in_graph else None
    selected_bones = list(getattr(context, "selected_pose_bones", None) or [])
    owners = set()
    explicit, bone_fallback = [], []
    for obj in objects:
        for kind, name, owner in _owners(obj):
            anim = owner.animation_data
            if owner in owners or not anim or not anim.action or not anim.action_slot:
                continue
            owners.add(owner)
            _, bag = _bag(anim.action, anim.action_slot.identifier)
            for curve in bag.fcurves:
                if curve.hide or visible is not None and curve not in visible:
                    continue
                item = dict(object=name, owner_type=kind, path=curve.data_path, index=curve.array_index)
                if selected_bones and owner == obj and obj.mode == "POSE":
                    if not any(b.id_data == obj and curve.data_path.startswith(b.path_from_id()+".")
                               for b in selected_bones):
                        continue
                    if not in_graph and len(curve.keyframe_points) > 1:
                        bone_fallback.append(dict(item, frames=[k.co.x for k in curve.keyframe_points]))
                selected = [k.co.x for k in curve.keyframe_points if k.select_control_point]
                if (selected or explicit_range and curve.select) and (in_graph or curve.select):
                    explicit.append(dict(item, frames=selected))
    if not explicit and not bone_fallback:
        raise ValueError("请在曲线编辑器中选择相邻关键帧，或在姿态模式选择有动作的控制骨")
    return explicit or bone_fallback


def _fingerprint(action, slot):
    """Exclude transient selection but include unedited channels and handle types."""
    _, bag = _bag(action, slot)
    digest = hashlib.sha256()
    for curve in bag.fcurves:
        if curve.group and (curve.group.lock or curve.group.mute):
            digest.update(repr((curve.group.name, curve.group.lock, curve.group.mute)).encode())
        digest.update(repr((curve.data_path, curve.array_index, curve.lock, curve.mute, curve.extrapolation,
                            curve.auto_smoothing, [m.type for m in curve.modifiers])).encode())
        for k in curve.keyframe_points:
            digest.update(repr((tuple(k.co), tuple(k.handle_left), tuple(k.handle_right),
                                k.handle_left_type, k.handle_right_type, k.interpolation, k.type,
                                k.easing, k.amplitude, k.back, k.period)).encode())
    return digest.hexdigest()


def _all_slots(action):
    return {slot: _fingerprint(action, slot) if bag else None
            for slot, (_, bag) in _slot_bags(action).items()}


def _bounds(owner, path):
    if path.endswith("]"):
        return -math.inf, math.inf
    target = owner
    field_name = path
    if "." in path:
        parent, field_name = path.rsplit(".", 1)
        target = owner.path_resolve(parent)
    prop = target.bl_rna.properties.get(field_name)
    if not prop or prop.type != "FLOAT":
        raise ValueError(f"{path} 不是可缓动的连续数值")
    if isinstance(target, bpy.types.NodeSocket) and target.is_linked:
        raise ValueError("节点输入已连接，请改动实际控制曲线")
    if isinstance(target, bpy.types.ShapeKey) and field_name == "value":
        return target.slider_min, target.slider_max
    if field_name == "default_value" and isinstance(target, bpy.types.NodeSocket):
        return getattr(target, "min_value", prop.hard_min), getattr(target, "max_value", prop.hard_max)
    return prop.hard_min, prop.hard_max


def _binding(owner):
    anim = owner.animation_data
    if not anim or not anim.action or not anim.action_slot:
        raise ValueError(f"{owner.name} 需要已有动作和动作槽")
    return anim.action, anim.action_slot.identifier


def _bind(owner, action, slot):
    anim = owner.animation_data
    anim.action = action
    anim.action_slot = action.slots[slot]
    owner.update_tag()


def _resolve(context, request, sources=None):
    items = request.get("channels")
    if items is None:
        items = selected_channels(context, explicit_range="start" in request and "end" in request)
    if not isinstance(items, list) or not items:
        raise ValueError("请指定至少一条曲线")
    seen, rotations, rows = set(), defaultdict(set), []
    for detail in items:
        if not isinstance(detail, dict):
            raise ValueError("曲线地址必须包含物体、属性与分量")
        channel = dict(detail)
        owner = _owner(channel)
        path, index = channel["path"], channel.get("index", 0)
        if type(index) is not int or index < 0 or not isinstance(path, str):
            raise ValueError("请检查曲线分量和路径")
        if (owner, path, index) in seen:
            raise ValueError("同一条曲线不能重复提交")
        seen.add((owner, path, index))
        native.local(owner)
        if isinstance(owner, bpy.types.Object):
            if context.view_layer.objects.get(owner.name) != owner or len(owner.users_scene) > 1:
                raise ValueError(f"{owner.name} 不在当前视图层内或被多个场景共用")
        elif not request.get("allow_shared"):
            data = bpy.data.materials[channel["object"]] if channel.get("owner_type") == "MATERIAL_NODETREE" else owner
            if native.effective_users(data) > 1 or (isinstance(owner, bpy.types.Key) and
                                                   native.effective_users(owner.user) > 1):
                raise ValueError(f"{channel['object']} 为共享数据，请先创建独立副本或明确选择共享编辑")
        current, identifier = _binding(owner)
        source = (sources or {}).get(owner, current)
        native.local(source)
        if channel.get("slot", identifier) != identifier or channel.get("action", source.name) != source.name:
            raise ValueError(f"{owner.name} 的动作或绑定槽已变化，请重新选择")
        anim = owner.animation_data
        if anim.use_tweak_mode or anim.use_nla and any(not track.mute and track.strips for track in anim.nla_tracks):
            raise ValueError(f"{owner.name} 正在叠加非线性动画，请先烘焙到独立副本")
        try:
            require_undriven(owner, {(path,index)})
        except native.WorkflowError as error:
            raise ValueError(f"{owner.name} 的 {path}[{index}] 已有驱动，联动组停止。可先烘焙到独立副本") from error
        _, bag = _bag(source, identifier)
        curve = bag.fcurves.find(path, index=index)
        if not curve or not curve.keyframe_points:
            raise ValueError(f"{owner.name} 的 {path}[{index}] 没有可编辑的关键帧")
        if curve.lock or curve.mute or curve.group and (curve.group.lock or curve.group.mute):
            raise ValueError(f"{owner.name} 的 {path}[{index}] 已锁定或静音，联动组已停止")
        if curve.modifiers or curve.sampled_points:
            raise ValueError(f"{path} 存在修改器或采样数据，请先烘焙副本")
        value = owner.path_resolve(path)
        if isinstance(value, (bool, int, str)):
            raise ValueError(f"{path} 为离散属性，不能连续缓动")
        if (isinstance(value, float) and index) or (not isinstance(value, float) and
                (not hasattr(value, "__len__") or index >= len(value))):
            raise ValueError(f"{path} 没有第 {index} 个分量")
        if path.endswith("rotation_quaternion"):
            rotations[owner, path].add(index)
        channel.update(index=index, slot=identifier)
        original = curves.read(curve)
        spans = curves.runs(original, channel, request)
        channel["intervals"] = [list(span) for span in spans]
        rows.append(dict(owner=owner, channel=channel, source=source, slot=identifier, curve=curve,
                         states=original, spans=spans, bounds=_bounds(owner, path)))
    if request.get("command") not in {"capture", "capture_timing"}:
        if request.get("mode", "path") in {"path", "dense"} and any(
                row["spans"] != rows[0]["spans"] for row in rows):
            raise ValueError("联动通道选段不一致，请指定共同的起止帧，或分组预览")
        if any(group != {0,1,2,3} for group in rotations.values()):
            raise ValueError("四元数旋转需要同时选中四个分量，避免姿态翻转")
        if rotations and request.get("mode", "path") not in {"path","dense","stamp","retime"}:
            raise ValueError("四元数请使用联动路径调速或拍点，避免各分量独立变形")
    return rows


def _capture(context, request):
    rows = _resolve(context, request)
    if request["command"] == "capture_timing":
        times = sorted({k["co"][0] for row in rows for k in row["states"]
                        if any(a <= k["co"][0] <= b for a,b in row["spans"])})
        return dict(status="captured", timing=times, message=f"已复制 {len(times)} 个拍点")
    if len(rows) != 1 or len(rows[0]["spans"]) != 1:
        raise ValueError("请在单条曲线上选择一个连续片段")
    row = rows[0]
    states = curve_segments.trim_states(row["states"], *row["spans"][0])
    return dict(status="captured", shape=curves.capture(states), message=f"已复制 {len(states)} 点曲线")


def _contact_list(context, request, rows):
    from . import easing_contacts
    targets = {row["channel"]["object"] for row in rows}
    records = list(request.get("contacts", []))
    for item in easing_contacts.discover(context, targets):
        if item not in records:
            records.append(item)
    return records


@dataclass
class Binding:
    owner: object
    previous: object
    source: object
    result: object
    slot: str
    source_digest: str
    result_digest: str = ""
    slot_digests: dict = field(default_factory=dict)


@dataclass
class Session:
    request: dict
    bindings: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    receipt: dict = field(default_factory=dict)
    validated: bool = False
    showing_source: bool = False

    def bind(self, target):
        for item in self.bindings.values():
            _bind(item.owner, getattr(item, target), item.slot)

    def restore(self):
        for item in self.bindings.values():
            bound = item.owner.animation_data
            rebound = bound and bound.action in {item.source, item.result} and (
                not bound.action_slot or bound.action_slot.identifier != item.slot)
            try:
                edited = rebound or bool(item.slot_digests and _all_slots(item.result) != item.slot_digests)
            except (native.WorkflowError, ValueError):
                edited = True
            if edited:
                item.result.use_fake_user = True
                item.previous.use_fake_user = True
            if bound and not rebound and bound.action in {item.source, item.result}:
                _bind(item.owner, item.previous, item.slot)
            if not edited and not item.result.users:
                bpy.data.actions.remove(item.result)

    def check(self):
        for item in self.bindings.values():
            expected = item.source if self.showing_source else item.result
            if _binding(item.owner) != (expected, item.slot):
                raise ValueError("预览期间绑定动作已改变，请重新读取当前工程")
            if (_fingerprint(item.source, item.slot) != item.source_digest or
                    _all_slots(item.result) != item.slot_digests):
                raise ValueError("预览期间有手调。取消后会保留手调动作供选择")

    def reply(self, message):
        return {**self.receipt, "status": "source" if self.showing_source else "preview",
                "message": message, "active": True, "validated": self.validated,
                "showing_source": self.showing_source, "request": self.request}


def _snapshot(row):
    owner, source, slot = row["owner"], row["source"], row["slot"]
    digest = _fingerprint(source, slot)
    result = source.copy()
    for key in ("ac_instance_uuid", "ac_template_owner", "ac_practice_owner", _RECORD):
        if key in result:
            del result[key]
    result.use_fake_user = False
    result.name = source.name[:46] + " · 缓动"
    return Binding(owner, _binding(owner)[0], source, result, slot, digest)


def _changed_keys(original, states):
    before = {s["co"][0]: s["co"][1] for s in original}
    after = {s["co"][0]: s["co"][1] for s in states}
    kept = sum(after.get(t) == value for t,value in before.items())
    return dict(kept=kept, added=len(after.keys() - before.keys()), replaced=len(before)-kept)


def _preview(context, request, sources=None):
    rows = _resolve(context, request, sources)
    contacts = _contact_list(context, request, rows)
    request = dict(request, channels=[r["channel"] for r in rows], contacts=contacts, command="apply")
    prepared = curves.prepare(request)
    marks = sorted({s["co"][0] for row in rows for s in row["states"]
                    if any(a <= s["co"][0] <= b for a,b in row["spans"])})
    session = Session(request, rows=rows)
    counts = dict(kept=0, added=0, replaced=0, channels=len(rows))
    warnings = list(prepared[2])
    try:
        for row in rows:
            owner = row["owner"]
            if owner not in session.bindings:
                session.bindings[owner] = _snapshot(row)
            item = session.bindings[owner]
            _, bag = _bag(item.result, item.slot)
            curve = bag.fcurves.find(row["curve"].data_path, index=row["curve"].array_index)
            row["candidate"] = curve
            locks = set(request.get("locks", []))
            for contact in contacts:
                if owner.name in {contact["object"], contact["prop"]}:
                    locks.update((contact["start"], contact["end"]))
            state, row["checks"] = curves.plan(row["curve"], row["states"], row["spans"],
                                               dict(request, locks=sorted(locks)), prepared, marks)
            row["expected"] = state
            row["locks"] = locks
            row["progress"] = prepared[1]
            if state != row["states"]:
                curve_segments.write_states(curve, state)
                curve.keyframe_points.sort()
                if len(curve.keyframe_points) != len(state):
                    raise ValueError("写入后关键帧数量变化，已停止联动组")
                item.result.update_tag()
            for key, count in _changed_keys(row["states"], state).items():
                counts[key] += count
            if prepared[2]:
                for a,b in row["spans"]:
                    for u, v in curves.turns(prepared[0]):
                        if v < 0 or v > 1:
                            warnings.append(f"{owner.name} 第 {a+(b-a)*u:.3f} 帧可能提前接触")
        for item in session.bindings.values():
            item.slot_digests = _all_slots(item.result)
            item.result_digest = item.slot_digests[item.slot]
        session.receipt = dict(counts=counts, warnings=list(dict.fromkeys(warnings)))
        session.bind("result")
        context.view_layer.update()
        return session
    except Exception:
        session.restore()
        raise


def _samples(start, end, n=8):
    return [start + (end-start)*i/n for i in range(n+1)]


def _verify_rows(session):
    worst = 0.0
    for row in session.rows:
        src, dst = row["curve"], row["candidate"]
        label = f'{row["owner"].name} · {src.data_path}[{src.array_index}]'
        actual = curves.read(dst)
        if len(actual) != len(row["expected"]):
            raise ValueError(f"{label} 写入时有关键帧合并")
        for expected, key in zip(row["expected"], actual):
            if curves.frame32(expected["co"][0]) != key["co"][0] or not math.isclose(
                    expected["co"][1], key["co"][1], abs_tol=1e-6, rel_tol=2e-7):
                raise ValueError(f"{label} 关键帧的时间或数值发生意外变化")
        for t in row["locks"]:
            if not math.isclose(src.evaluate(t), dst.evaluate(t), abs_tol=1e-5, rel_tol=1e-6):
                raise ValueError(f"{label} 受保护帧 {t:g} 的数值发生变化")
        low, high = row["bounds"]
        for p,q in zip(actual,actual[1:]):
            if p["interpolation"] != "BEZIER" or not any(
                    a <= p["co"][0] and q["co"][0] <= b for a,b in row["spans"]):
                continue
            shape = {"points": [{"co": p["co"], "right": p["handle_right"]},
                                {"co": q["co"], "left": q["handle_left"]}]}
            for t,value in curves.turns(shape):
                if not low-1e-6 <= value <= high+1e-6:
                    raise ValueError(f"{label} 第 {t:.4f} 帧的转折超出属性范围")
        probe = {s["co"][0] for s in row["states"] + actual}
        times = sorted(probe)
        for left,right in zip(times,times[1:]):
            inside = any(a <= (left+right)/2 <= b for a,b in row["spans"])
            for time in _samples(left, right):
                value = dst.evaluate(time)
                if not math.isfinite(value):
                    raise ValueError(f"{label} 第 {time:g} 帧返回无效值")
                if inside and not low-1e-6 <= value <= high+1e-6:
                    raise ValueError(f"{label} 第 {time:g} 帧超出属性范围")
                if not inside or session.request.get("mode") == "stamp":
                    if not math.isclose(value, src.evaluate(time), abs_tol=2e-5, rel_tol=2e-6):
                        raise ValueError(f"{label} 第 {time:g} 帧原曲线形状发生变化")
        for left, right in row["checks"]:
            for t in _samples(left, right, 32):
                fraction = min(1., max(0., (t-left)/(right-left)))
                original = src.evaluate(left+(right-left)*row["progress"](fraction))
                error = abs(dst.evaluate(t)-original)
                worst = max(worst, error)
                if error > 0.00006 + 2e-6*abs(original):
                    raise ValueError(f"{label} 第 {t:.3f} 帧无法保持原轨迹，误差 {error:g}")
    return worst


def _validate(context, session):
    from . import easing_contacts, easing_world
    session.check()
    session.validated = False
    session.receipt["max_path_error"] = _verify_rows(session)
    session.receipt["world_path_check"] = easing_world.validate(context, session)
    contacts = session.request["contacts"]
    if contacts:
        extra = set()
        for row in session.rows:
            for states in (row["states"],row["expected"]):
                extra.update(s["co"][0] for s in states)
                for left,right in zip(states, states[1:]):
                    if left["interpolation"] != "BEZIER":
                        continue
                    shape = {"points": [{"co": left["co"], "right": left["handle_right"]},
                                        {"co": right["co"], "left": right["handle_left"]}]}
                    extra.update(t for t,_ in curves.turns(shape))
        try:
            session.bind("source")
            context.view_layer.update()
            before = easing_contacts.inspect(context, contacts, extra)
            session.bind("result")
            context.view_layer.update()
            after = easing_contacts.inspect(context, contacts, extra)
            report = easing_contacts.compare(before, after)
            session.receipt["contact_check"] = report
            labels = [item["message"] for item in report["warnings"]]
            session.receipt["warnings"] = list(dict.fromkeys(session.receipt["warnings"] + labels))
        finally:
            session.bind("source" if session.showing_source else "result")
            context.view_layer.update()
    session.validated = True
    return session.reply("已核对选段、锁定帧和接触，可确认应用")


def _commit(context, session):
    session.check()
    if not session.validated:
        _validate(context, session)
    saved = []
    for item in session.bindings.values():
        saved.append(dict(source=item.source.name, result=item.result.name, slot=item.slot,
                          source_digest=item.source_digest, result_digest=item.result_digest))
    record = json.dumps(dict(version=1, request=session.request, actions=saved), ensure_ascii=False,
                        allow_nan=False, separators=(",", ":"))
    session.bind("result")
    for item in session.bindings.values():
        item.source.use_fake_user = True
        item.result[_RECORD] = record
        if item.previous != item.source:
            item.previous.use_fake_user = True
    context.scene[_RECORD] = record
    _SESSIONS.pop(context.scene, None)
    return {**session.receipt, "status": "committed", "actions": saved, "active": False,
            "message": "已保留原动作和可继续编辑的缓动结果", "request": session.request}


def _reopen(context, request):
    raw = context.scene.get(_RECORD)
    if request.get("object"):
        current, _ = _binding(_owner(request))
        raw = current.get(_RECORD)
    if not raw:
        raise ValueError("当前场景没有已保存的缓动操作")
    record = json.loads(raw)
    if record.get("version") != 1:
        raise ValueError("无法识别这个版本的缓动记录")
    params = record["request"]
    # Resolve renamed objects only through a unique binding to this exact result.
    targets = list(dict.fromkeys((ch.get("owner_type","OBJECT"),ch["object"]) for ch in params["channels"]))
    for (kind,name), saved in zip(targets, record["actions"]):
        if kind != "OBJECT" or name in bpy.data.objects:
            continue
        candidates = [obj for obj in context.scene.objects if obj.animation_data and obj.animation_data.action
                      and obj.animation_data.action.name == saved["result"] and obj.animation_data.action.get(_RECORD)==raw]
        if len(candidates) == 1:
            for ch in params["channels"]:
                if ch.get("owner_type","OBJECT") == kind and ch["object"] == name:
                    ch["object"] = candidates[0].name
            for contact in params.get("contacts",[]):
                for field_name in ("object","prop"):
                    if contact[field_name] == name:
                        contact[field_name] = candidates[0].name
    owners = list(dict.fromkeys(_owner(ch) for ch in params["channels"]))
    if len(owners) != len(record["actions"]):
        raise ValueError("保存的动作记录不完整")
    sources = {}
    basis = request.get("basis", "ask")
    if basis not in {"source", "current", "ask"}:
        raise ValueError("请选择原版或当前版本")
    for owner, saved in zip(owners, record["actions"]):
        current, slot = _binding(owner)
        source = bpy.data.actions.get(saved["source"])
        if basis == "ask" and (not source or current.name != saved["result"] or slot != saved["slot"]
                or _fingerprint(current, slot) != saved["result_digest"]
                or _fingerprint(source, slot) != saved["source_digest"]):
            return dict(status="conflict", active=False, request=params,
                        message="保存后检测到手调或绑定变化，请选用原动作或当前版本")
        if basis != "current" and (not source or slot != saved["slot"]):
            raise ValueError("原动作或动作槽已变化，请从当前版本继续")
        sources[owner] = current if basis == "current" else source
    if basis == "current":
        for ch in params["channels"]:
            ch.pop("action", None)
            ch.pop("slot", None)
            _, bag = _bag(*_binding(_owner(ch)))
            curve = bag.fcurves.find(ch["path"], index=ch["index"])
            if curve and ch.get("frames") and ch.get("intervals"):
                ch["frames"] = [k.co.x for k in curve.keyframe_points
                                if any(lo <= k.co.x <= hi for lo,hi in ch["intervals"])]
    return _start(context, params, sources)


def _start(context, request, sources=None):
    session = _preview(context, request, sources)
    _SESSIONS[context.scene] = session
    return session.reply("正在预览，可与原动作对照")


def _batch(context, requests):
    """Commit a sequence in one job. Roll back prior groups on any failure."""
    if not isinstance(requests, list) or not requests:
        raise ValueError("请列出至少一项缓动操作")
    bindings = {}
    for task in requests:
        if not isinstance(task, dict) or not task.get("channels") or task.get("command", "apply") != "apply":
            raise ValueError("批量处理只接受明确指定通道的应用请求")
        for channel in task["channels"]:
            owner = _owner(channel)
            source, slot = _binding(owner)
            bindings[owner] = (source, slot, source.use_fake_user)
    previous = context.scene.get(_RECORD)
    results, created = [], []
    try:
        for task in requests:
            result = apply(context, dict(task, command="apply"))
            results.append(result)
            created.extend(bpy.data.actions[item["result"]] for item in result["actions"])
    except Exception:
        for owner, (source, slot, keep) in bindings.items():
            _bind(owner, source, slot)
            source.use_fake_user = keep
        for result in reversed(created):
            result.use_fake_user = False
            if not result.users:
                bpy.data.actions.remove(result)
        if previous is None:
            if _RECORD in context.scene:
                del context.scene[_RECORD]
        else:
            context.scene[_RECORD] = previous
        context.view_layer.update()
        raise
    return dict(status="committed", message=f"已应用 {len(results)} 组缓动", results=results)


def apply(context, request):
    command = request.get("command", "apply")
    scene = context.scene
    session = _SESSIONS.get(scene)
    if command == "status":
        if session:
            return session.reply("当前预览")
        return dict(status="idle", active=False, message="", saved=bool(scene.get(_RECORD)))
    if command == "cancel":
        if session:
            session.restore()
            _SESSIONS.pop(scene, None)
            context.view_layer.update()
        return dict(status="cancelled", message="已恢复预览前的动作", active=False)
    if command in {"compare", "validate", "commit"}:
        if not session:
            raise ValueError("请先开始预览")
        if command == "compare":
            session.check()
            session.showing_source = not session.showing_source
            session.bind("source" if session.showing_source else "result")
            context.view_layer.update()
            return session.reply("原动作" if session.showing_source else "缓动预览")
        if command == "validate":
            return _validate(context, session)
        return _commit(context, session)
    if command in {"capture", "capture_timing"}:
        return _capture(context, request)
    if session:
        if command != "preview":
            raise ValueError("请先确认或取消当前预览")
        session.check()
        sources = {owner: item.source for owner,item in session.bindings.items()}
        request = dict(request, channels=session.request["channels"])
        session.bind("previous")
        try:
            replacement = _preview(context, request, sources)
        except Exception:
            session.bind("source" if session.showing_source else "result")
            context.view_layer.update()
            raise
        _SESSIONS[scene] = replacement
        for item in session.bindings.values():
            if not item.result.users:
                bpy.data.actions.remove(item.result)
        return replacement.reply("已根据原动作更新预览")
    if command == "reopen":
        return _reopen(context, request)
    if command == "batch":
        return _batch(context, request.get("requests"))
    if command == "bake":
        from . import easing_bake
        return easing_bake.bake(context, request)
    if command == "preview":
        return _start(context, request)
    if command != "apply":
        raise ValueError("未知缓动操作")
    _start(context, request)
    try:
        return _commit(context, _SESSIONS[scene])
    except Exception:
        apply(context, {"command": "cancel"})
        raise


@persistent
def _abandon(_data):
    for scene, session in list(_SESSIONS.items()):
        if scene in bpy.data.scenes.values():
            session.restore()
    _SESSIONS.clear()


def register():
    for handlers in (bpy.app.handlers.load_pre, bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre,
                     bpy.app.handlers.save_pre):
        if _abandon not in handlers:
            handlers.append(_abandon)


def unregister():
    _abandon(None)
    for handlers in (bpy.app.handlers.load_pre, bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre,
                     bpy.app.handlers.save_pre):
        if _abandon in handlers:
            handlers.remove(_abandon)
