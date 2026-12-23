"""C94 analysis and a read-only current-frame API for Animation Curves Workflow."""
from pathlib import Path

from .core.analyze import analyze
from .core.mass import segment_com
from .core.support import evaluate_support
from .core.terrain import analyze_terrain


def _find_skin_mesh(context, rig, preferred=None):
    if preferred:
        obj = context.view_layer.objects.get(preferred)
        if obj is not None and obj.type == 'MESH':
            if any(m.type == 'ARMATURE' and m.object == rig and m.show_viewport for m in obj.modifiers):
                return obj.name
    candidates = []
    for obj in context.view_layer.objects:
        if obj.type != 'MESH':
            continue
        if any(m.type == 'ARMATURE' and m.object == rig and m.show_viewport for m in obj.modifiers):
            groups = {g.name for g in obj.vertex_groups}
            if '形变-脚跟.L' in groups and '形变-脚掌.L' in groups:
                candidates.append((len(obj.data.vertices), obj.name))
    if candidates:
        candidates.sort(reverse=True)
        return candidates[0][1]
    return preferred or '千早爱音-躯干网格'


def measure_current(context, support=None, ground=0.0, *, rig_name=None, mesh_name=None,
                    surfaces=None, contacts=None):
    """Read the evaluated pose. Never seek, key, or assume support from proximity."""
    import bpy
    from .capture import read, sha, sole_indices, palm_indices, sample_surface
    from .c94 import bind_character
    from .sample import snapshot
    if support not in (None, 'L', 'R', 'LR'):
        raise ValueError('expected L, R or LR')
    directory = Path(__file__).parent
    calibration = directory / 'calibration.json'
    cal_data = read(calibration)
    if not rig_name:
        active = getattr(context, 'active_object', None)
        rig_name = active.name if (active is not None and active.type == 'ARMATURE') else '千早爱音-素体骨架'
    rig = context.view_layer.objects.get(rig_name)
    if rig is None or rig.type != 'ARMATURE':
        raise ValueError(f'找不到目标骨架：{rig_name}')
    skin_name = mesh_name or _find_skin_mesh(context, rig, preferred=cal_data.get('reference_mesh'))
    if surfaces:
        # Derive effective flat height from first declared surface if ground not overridden
        surf_obj = context.view_layer.objects.get(surfaces[0])
        if surf_obj is not None and surf_obj.type == 'MESH' and ground == 0.0:
            dg0 = context.evaluated_depsgraph_get()
            ev_s = surf_obj.evaluated_get(dg0)
            zs = [(ev_s.matrix_world @ v.co).z for v in ev_s.data.vertices]
            if zs:
                ground = float(max(zs))
    spec = dict(object=rig_name, mesh=skin_name,
                ground_z_m=ground, calibration=str(calibration),
                sole_map_sha256=sha(directory / 'sole-map.json'))
    use_hands = bool(contacts and any(c.get('part', '').startswith('palm.') for c in contacts))
    if use_hands:
        spec['multibody'] = True
    binding = bind_character(context, dict(object=spec['object'], mesh=spec['mesh'], calibration=cal_data))
    frame = context.scene.frame_current_final
    dg = context.evaluated_depsgraph_get()
    skin_ev = binding.skin.evaluated_get(dg)
    ix = sole_indices(skin_ev, spec)
    sample = snapshot(binding, mesh=True)
    sample.update(frame=frame, seconds=0., props=[], legacy_centers=None,
                  sole=sample_surface(binding, dg, ix, ground))
    if use_hands:
        sample['regions'] = sample_surface(binding, dg, palm_indices(skin_ev), ground)
    take = dict(schema='balance.capture.s03', spec=spec, binding=binding.report, unchanged=True,
                build=bpy.app.build_hash.decode(), samples=[sample])
    if contacts:
        rules = [dict(c) for c in contacts]
    else:
        rules = [dict(part='foot.' + side, surface='ground', span=[frame, frame], mode='plant', bearing=True)
                 for side in (support or '')]
    return analyze(take, overrides=rules, multibody=use_hands, friction=0.55 if use_hands else None)['frames'][0]
