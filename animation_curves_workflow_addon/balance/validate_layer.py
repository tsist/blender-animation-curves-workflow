"""python -B validate_layer.py <folder containing adjusted/job.json and request.json>

Cold-read both C94 files in independent offline Blender processes. Never save
either file. The only Blender mutation is muting and restoring the new track.
Set BLENDER_BIN to the absolute path of Blender 5.3.0, or put blender on PATH.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve()


def host():
    custom = os.environ.get('BLENDER_BIN')
    if custom and not Path(custom).is_absolute():
        raise ValueError('BLENDER_BIN must be an absolute executable path')
    executable = custom or shutil.which('blender')
    if not executable or not Path(executable).is_file():
        raise FileNotFoundError('Set BLENDER_BIN to the Blender 5.3.0 executable')
    return str(Path(executable).resolve(strict=True))


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def save(path, data):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False)


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

BUILD = '02f0899d78e3'
NEUTRAL_SHA = 'fa907c1d4c201d72aa9efe949a0c5161aa1eb260fb37a40d1c09afe9adc44c56'
TOL_MM = .001
FINGER_IK = '["手指IK"]'
BACK_ROOTS = tuple('后发-%02d' % n for n in (1,9,16,23,29,36,42,49,56,62,69,77))
HAIR_ROOTS = BACK_ROOTS + ('左侧发-01','右侧发-01')
ALLOWED = {'pose.bones["' + name + '"].location': name for name in (
    '躯干', '手掌IK-目标.L', '手掌IK-目标.R', '大臂IK-极点.L', '大臂IK-极点.R')}
FOCUS = ['千早爱音-' + part for part in ('上睫毛网格', '下睫毛网格', '前发网格',
         '后发网格', '固定鼻影', '瞳孔网格.L', '瞳孔网格.R', '躯干网格')]


def require(ok, note):
    if not ok:
        raise ValueError(note)


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def timestamps(start, end):
    require(1 <= start < end and end <= 1048573, 'invalid frame window')
    lo, hi = max(1, start - 1), end + 1
    return sorted({lo, start, end, hi, *(i / 2 for i in range(math.ceil(2 * lo), math.floor(2 * hi)+1))})


def allowed_paths(step_side=None,palm_brace=False,terrain=False,carry=False,reach=False,pose_seed=False,rail=False):
    require(sum((step_side is not None, palm_brace, terrain, carry, reach, pose_seed, rail)) <= 1,
            'layer profiles are mutually exclusive')
    if rail:
        return {'pose.bones["手掌IK-目标.L"].location':'手掌IK-目标.L',
                'pose.bones["手掌IK-目标.L"].rotation_quaternion':'手掌IK-目标.L',
                'pose.bones["大臂IK-极点.L"].location':'大臂IK-极点.L',
                'pose.bones["大臂IK-极点.R"].location':'大臂IK-极点.R',
                'pose.bones["头颅控制器"].rotation_quaternion':'头颅控制器'}
    if pose_seed:
        both = ('location','rotation_quaternion')
        controls = {'根骨骼':both,'躯干':both}
        for name in ('胸腔控制器','颈椎控制器','头颅控制器') + HAIR_ROOTS:
            controls[name] = ('rotation_quaternion',)
        for side in 'LR':
            controls['手掌IK-目标.'+side] = both
            controls['腿部IK-目标.'+side] = ('location','rotation_euler')
            for pole in ('腿部IK-极点.','大臂IK-极点.'):
                controls[pole+side] = ('location',)
        return {f'pose.bones["{name}"].{prop}':name
                for name,props in controls.items() for prop in props}
    if reach:
        return {'pose.bones["胸腔控制器"].rotation_quaternion': '胸腔控制器',
                'pose.bones["躯干"].location': '躯干',
                'pose.bones["手掌IK-目标.R"].location': '手掌IK-目标.R'}
    if carry:
        paths = {'pose.bones["手掌IK-目标.R"].'+prop: '手掌IK-目标.R'
                 for prop in ('location', 'rotation_quaternion')}
        joints = ['掌骨1.R', '掌骨2.R', '掌骨5.R']
        for finger in ('大拇指', '食指', '中指', '无名指', '小拇指'):
            name = finger+'IK.R'
            paths[f'pose.bones["{name}"]'+FINGER_IK] = name
            joints.extend(f'{finger}{i}.R' for i in range(1, 3 if finger == '大拇指' else 4))
        paths.update({f'pose.bones["{name}"].{prop}': name for name in joints
                      for prop in ('rotation_euler', 'rotation_quaternion')})
        return paths
    if terrain:
        paths={'pose.bones["躯干"].location':'躯干'}
        for side in 'LR':
            name='腿部IK-目标.'+side
            paths.update({'pose.bones["'+name+'"].'+prop:name for prop in ('location','rotation_euler')})
        return paths
    if palm_brace:
        return {'pose.bones["'+name+'"].location':name for name in
                ('躯干','大臂IK-极点.L','大臂IK-极点.R','腿部IK-极点.L','腿部IK-极点.R')}
    paths=ALLOWED.copy()
    if step_side is not None:
        require(step_side in ('L','R'),'expected an explicit step side')
        name='腿部IK-目标.'+step_side
        paths.update({'pose.bones["'+name+'"].'+prop:name for prop in ('location','rotation_euler')})
    return paths


def expected(spec, rig, paths, *, carry=False, reach=False, pose_seed=False,rail=False):
    replace = carry or reach or pose_seed or rail
    if rail:
        require(paths==allowed_paths(rail=True) and len(spec['channels'])==17 and
                all([k['frame'] for k in ch['keys']]==list(range(1,34)) for ch in spec['channels']),
                'requires complete left wrist, elbow poles and head on the 33-frame rail shot')
    blend = 'REPLACE' if replace else 'COMBINE'
    require(spec['op'] == 'correction' and spec['blend_type'] == blend and
            not spec.get('layer_name') and spec['object'] == '千早爱音-素体骨架', 'new C94 '+blend+' only')
    if pose_seed:
        require(not (carry or reach) and paths==allowed_paths(pose_seed=True)
                and 1 <= spec['start'] < spec['end'] <= 1048573, 'unexpected pose profile or time range')
        driven = {(d.data_path,d.array_index) for d in rig.animation_data.drivers}
    elif replace:
        require((spec['start'], spec['end']) == (1, 33), 'REPLACE requires frames 1-33')
    groups = {'四肢', 'IK控制'} if carry else {'躯干控制', 'IK控制'}
    if reach:
        require(not carry and paths == allowed_paths(reach=True) and len(spec['channels']) in (4,7,10),
                'reach requires a chest quaternion and optional right wrist and torso translations')
    rotations = {}
    result = {}
    for channel in spec['channels']:
        path, i = channel['path'], channel['index']
        require(path in paths and type(i) == int and i >= 0, 'unexpected channel ' + path)
        pb = rig.pose.bones[paths[path]]
        if rail:
            groups={'躯干控制'} if pb.name=='头颅控制器' else {'IK控制'}
            require(not any(d.data_path==path for d in rig.animation_data.drivers),'driven control '+path)
        if pose_seed:
            groups = {'根骨骼'} if pb.name=='根骨骼' else {'IK控制'} if 'IK-' in pb.name else {'躯干控制'}
            if pb.name in HAIR_ROOTS:
                groups = {'HRIG-头发-链首'}
            require((path,i) not in driven, 'driven control '+path)
        if reach:
            groups = {'躯干控制'} if pb.name in ('胸腔控制器','躯干') else {'IK控制'}
        require(pb.custom_shape and not pb.bone.use_deform and {c.name for c in pb.bone.collections} & groups
                and (replace or not pb.bone.use_connect), 'unsafe control ' + path)
        prop = path.rsplit('.', 1)[-1]
        if carry and path.endswith(FINGER_IK):
            require(i == 0 and pb.path_from_id()+FINGER_IK == path and '手指IK' in pb
                    and type(pb['手指IK']) in (float, int, bool) and math.isfinite(pb['手指IK']),
                    'invalid native finger IK property ' + path)
        else:
            if prop == 'location':
                unlocked = i < 3 and not pb.bone.use_connect and not pb.lock_location[i]
            elif replace and prop == 'rotation_quaternion':
                unlocked = i < 4 and pb.rotation_mode == 'QUATERNION' and not (
                    pb.lock_rotation_w if i == 0 else pb.lock_rotation[i-1])
            else:
                unlocked = prop == 'rotation_euler' and i < 3 and pb.rotation_mode == 'XYZ' and not pb.lock_rotation[i]
            require(unlocked and pb.path_from_id(prop) == path, 'unsafe transform ' + path)
        require((path, i) not in result, 'duplicate channel')
        keys = {k['frame']: k['value'] for k in channel['keys']}
        require(keys and len(keys) == len(channel['keys']) and spec['start'] <= min(keys)
                and max(keys) <= spec['end'], 'bad keys')
        if replace:
            require(all(math.isfinite(f) and math.isfinite(v) for f, v in keys.items()), 'nonfinite correction key')
            if path.endswith(FINGER_IK):
                require(all(v == 0 for v in keys.values()), 'finger IK must remain zero')
            elif prop == 'rotation_quaternion':
                rotations.setdefault(path, {})[i] = keys.copy()
        keys.setdefault(spec['start'], keys[min(keys)])
        keys.setdefault(spec['end'], keys[max(keys)])
        result[path, i] = [[x, keys[x], channel.get('interpolation', 'LINEAR')] for x in sorted(keys)]
    require(result and (not reach or rotations), 'empty channels or missing chest')
    if reach:
        for path in paths:
            if path.endswith('.location'):
                axes = {i for p,i in result if p==path}
                require(not axes or axes=={0,1,2}, 'incomplete location '+path)
    for path, axes in rotations.items():
        require(len(axes) == 4 and all(values.keys() == axes[0].keys() for values in axes.values()),
                'incomplete quaternion ' + path)
        if reach or pose_seed or rail:
            require(len({result[path, i][0][2] for i in axes}) == 1, 'mixed quaternion interpolation '+path)
            for frame in axes[0]:
                norm = math.hypot(*(axis[frame] for axis in axes.values()))
                require(abs(norm - 1) <= 1e-5, f'non-unit quaternion {path} at frame {frame}')
    return result


def curve(f):
    require(not f.modifiers and not f.sampled_points and not f.mute and f.is_valid,
            'unsupported curve ' + f.data_path)
    return [f.data_path, f.array_index, f.extrapolation,
            [[k.co.x, k.co.y, k.interpolation, k.easing, k.handle_left_type, k.handle_right_type,
              list(k.handle_left), list(k.handle_right)] for k in f.keyframe_points]]


def layer(t):
    require(not t.is_solo and not t.mute and len(t.strips) == 1, 'expected one active strip ' + t.name)
    s = t.strips[0]
    a = s.action
    require(a and not s.mute and a.users == 1 and len(a.slots) == len(a.layers) == 1
            and s.action_slot == a.slots[0] and len(a.layers[0].strips) == 1 and
            len(a.layers[0].strips[0].channelbags) == 1 and not s.use_animated_time
            and not s.use_reverse and s.scale == s.repeat == 1, 'unexpected strip binding ' + t.name)
    curves = sorted(curve(f) for f in a.layers[0].strips[0].channelbags[0].fcurves)
    return dict(name=t.name, action=a.name, slot=s.action_slot.identifier, start=s.frame_start,
                end=s.frame_end, first=s.action_frame_start, last=s.action_frame_end,
                blend=s.blend_type, extrapolation=s.extrapolation, curves=curves,
                animated_influence=s.use_animated_influence, weights=sorted(curve(f) for f in s.fcurves))


def driver_signature(d):
    variables = []
    for v in d.driver.variables:
        targets = [[t.id.name_full if t.id else None, t.data_path, t.bone_target, t.transform_type,
                    t.transform_space, t.rotation_mode] for t in v.targets]
        variables.append([v.name, v.type, targets])
    return [d.data_path, d.array_index, d.mute, d.driver.type, d.driver.expression,
            d.driver.use_self, variables]


def check_layer(row, wanted, spec, reference=False, *, pose_seed=False):
    require(row['slot'] == 'OB'+spec['object'] and row['start'] == row['first'] == spec['start']
            and row['end'] == row['last'] == spec['end'], 'unexpected action range or slot')
    if reference:
        require(row['name'].startswith('Correction Reference') and row['blend']=='REPLACE'
                and row['extrapolation']=='HOLD', 'unexpected added reference')
    else:
        weights = row['weights']
        if spec['blend_type'] == 'REPLACE':
            require(all(re.fullmatch(r'Performance Correction(?:\.[0-9]{3,})?', row[k]) for k in ('name', 'action')),
                    'unexpected correction layer or action name')
        require(row['name'].startswith('Performance Correction') and row['blend']==spec['blend_type']
                and row['extrapolation']=='NOTHING' and row['animated_influence'] and len(weights)==1
                and weights[0][0]=='influence' and len(weights[0][3])==1 and weights[0][3][0][1]==1,
                'unexpected correction blend, weight or name')
    require(len(row['curves']) == len(wanted), 'unexpected channel count')
    for (path, i, _, keys), (address, expected_keys) in zip(row['curves'], sorted(wanted.items()), strict=True):
        require(address == (path, i), 'unexpected channel ' + path)
        for k, (frame, value, mode) in zip(keys, expected_keys, strict=True):
            if pose_seed:
                # Key coordinates in the Action are Blender single-precision values.
                import struct
                frame,value=struct.unpack('ff',struct.pack('ff',frame,value))
            require(abs(k[0]-frame)<1.e-5 and abs(k[1]-value)<1.e-7 and k[2]==mode,
                    f'key mismatch {path}[{i}] at {frame}')


def worker(tmp, phase):
    import bpy
    import numpy as np
    manifest = read(tmp/'plan.json')
    inp, spec = manifest[phase], manifest['spec']
    require(bpy.app.background and bpy.app.version == (5,3,0) and bpy.app.build_hash.decode()==BUILD,
            'unexpected host')
    require(Path(bpy.data.filepath).resolve() == Path(inp['file']).resolve() and
            sha(bpy.data.filepath) == inp['expected_sha256'], 'stale input')
    scene = bpy.context.scene
    rig = scene.objects[spec['object']]
    ad = rig.animation_data
    require(ad and ad.use_nla and ad.action is None and rig.data.users == 1 and not ad.use_tweak_mode,
            'expected non-shared, managed C94 NLA')
    carry = manifest.get('carry', False)
    reach = manifest.get('reach', False)
    pose_seed = manifest.get('pose_seed', False)
    rail=manifest.get('rail',False)
    paths=allowed_paths(manifest.get('step_side'),manifest.get('palm_brace',False),manifest.get('terrain',False),carry,reach,pose_seed,rail)
    requested = expected(spec, rig, paths, carry=carry, reach=reach, pose_seed=pose_seed,rail=rail)
    layers = [layer(t) for t in ad.nla_tracks]
    drivers = sorted(driver_signature(d) for d in ad.drivers)
    meshes = {o.name:[o.data.name, len(o.data.vertices), o.data.users] for o in scene.objects if o.type=='MESH'}
    common = dict(drivers=digest(drivers), meshes=digest(meshes), units=scene.unit_settings.scale_length,
                  fps=scene.render.fps, fps_base=scene.render.fps_base, name=scene.name)
    require(common['units'] == 1. and all(name in meshes for name in FOCUS), 'expected calibrated C94 meshes')
    times = timestamps(spec['start'], spec['end'])
    if pose_seed:
        require(manifest['source']['expected_sha256']==NEUTRAL_SHA and ad.action_slot is None and
                scene.render.fps / scene.render.fps_base == 24, 'requires empty v006 neutral at 24 fps')
        names = [] if phase=='source' else ['Correction Reference','Performance Correction']
        require([t.name for t in ad.nla_tracks]==names and sorted(a.name for a in bpy.data.actions)==names
                and [item['action'] for item in layers]==names,
                'expected only the pose seed and its neutral reference')
        for track in ad.nla_tracks:
            strip = track.strips[0]
            require(strip.type=='CLIP' and not strip.modifiers and not strip.use_auto_blend
                    and strip.blend_in==strip.blend_out==0, 'unexpected seed strip settings')
        require(not any(o!=rig and o.animation_data and
                        (o.animation_data.action or o.animation_data.nla_tracks) for o in bpy.data.objects),
                'unexpected additional animated object')
        native = {}
        for name in {paths[p] for p,i in requested}:
            pb = rig.pose.bones[name]
            native[name] = (pb.custom_shape.name,sorted(pb.bone.collections.keys()),
                            pb.rotation_mode,pb.parent.name if pb.parent else None)
        common['native'] = digest(native)
        times = sorted(set(times) | {float(np.float32(k[0])) for keys in requested.values() for k in keys})
    nose = '千早爱音-固定鼻影'
    focus = [name for name in FOCUS if name!=nose]+[nose] if pose_seed else FOCUS
    if pose_seed:
        # Calibrate after the strip. Subdivision precedes the profile hide
        # modifier, so the datablock vertex count is not the visible count.
        scene.frame_set(spec['end']+1)
        dg = bpy.context.evaluated_depsgraph_get()
        evaluated={n:len(scene.objects[n].evaluated_get(dg).data.vertices) for n in focus}
        require(all(evaluated.values()),'incomplete neutral evaluated mesh inventory')
        common['evaluated']=evaluated

    def sample(t):
        scene.frame_set(math.floor(t), subframe=t%1)
        require(abs(scene.frame_current_final-(float(np.float32(t)) if pose_seed else t))<1.e-5, 'unsupported clock')
        dg = bpy.context.evaluated_depsgraph_get()
        parts = []
        for name in focus:
            obj = scene.objects[name].evaluated_get(dg)
            v = np.empty((len(obj.data.vertices),3), np.float32)
            obj.data.vertices.foreach_get('co', v.ravel())
            w = np.asarray(obj.matrix_world)
            if pose_seed:
                require(len(v)==evaluated[name] or name==nose and len(v)==0,
                        'unexpected evaluated topology: '+name)
            parts.append(v @ w[:3,:3].T + w[:3,3])
        vertices = np.vstack(parts)
        require(len(vertices)>0 and np.isfinite(vertices).all(), 'invalid vertices')
        return vertices

    def difference(a,b,changing=False):
        # The nose driver can hide the last patch only during an active pose.
        # Mute, restore and outside-window comparisons always include it.
        if pose_seed and changing and abs(len(a)-len(b))==evaluated[nose]:
            n = min(len(a),len(b))
            a,b = a[:n],b[:n]
        require(a.shape==b.shape, 'evaluated vertex count changed')
        return float(np.linalg.norm(a-b,axis=1).max()*1000)

    if phase == 'source':
        base = json.loads(rig.get('_acw_production_layers_v1', '{}')).get('base') if carry or reach or rail else None
        covered = {(p,i) for row in layers if row['name'].startswith('Correction Reference') or row['name']==base
                   for p,i,_,_ in row['curves']}
        refs = []
        for p, i in sorted(requested.keys()-covered):
            value = rig.path_resolve(p)
            refs.append([p, i, float(value if p.endswith(FINGER_IK) else value[i])])
        save(tmp/'old.json', dict(common=common, tracks=len(layers), original=digest(layers),
              curves=sum(len(l['curves']) for l in layers), refs=refs))
        for i,t in enumerate(times):
            np.save(tmp/f'{i}.npy', sample(t), allow_pickle=False)
        return

    old = read(tmp/'old.json')
    n = old['tracks']
    require(old['common']==common and old['original']==digest(layers[:n]), 'original scene, curves or drivers changed')
    extra = layers[n:]
    require(len(extra)==1+int(bool(old['refs'])), 'unexpected number of added layers')
    if old['refs']:
        check_layer(extra[0], {(p,i):[[t,v,'LINEAR'] for t in (spec['start'],spec['end'])]
                              for p,i,v in old['refs']}, spec, reference=True, pose_seed=pose_seed)
    check_layer(extra[-1], requested, spec, pose_seed=pose_seed)
    latest = ad.nla_tracks[-1]
    checks = []
    for i,t in enumerate(times):
        prior = np.load(tmp/f'{i}.npy', allow_pickle=False)
        on = sample(t)
        try:
            latest.mute = True
            off = sample(t)
        finally:
            latest.mute = False
        back = sample(t)
        inside = spec['start'] <= t <= spec['end']
        checks.append(dict(frame=t, inside=inside, vertices=len(on), change_mm=difference(on, prior,inside),
                           off_vs_old_mm=difference(off, prior), restored_vs_on_mm=difference(back,on)))
    peaks = {k:max(row[k] for row in checks) for k in ('off_vs_old_mm','restored_vs_on_mm','change_mm')}
    peaks['outside_mm'] = max(row['change_mm'] for row in checks if not row['inside'])
    passed = max(peaks['off_vs_old_mm'], peaks['restored_vs_on_mm'], peaks['outside_mm']) < TOL_MM and peaks['change_mm'] > TOL_MM
    save(tmp/'result.json', dict(schema='balance.layer_validation.s04', passed=passed, build=BUILD,
         source=manifest['source'], candidate=inp, request_sha256=manifest['request_sha256'],
         controls=sorted({paths[p] for p,_ in requested}), channels=len(requested),step_side=manifest.get('step_side'),
         new_layer=latest.name, new_reference=extra[0]['name'] if old['refs'] else None,
         original_curves=old['curves'], original_keys_unchanged=True, drivers_checked=len(drivers),
         meshes_checked=len(meshes), focus=focus, frame_range=[spec['start'],spec['end']],
         tolerance_mm=TOL_MM, max_errors=peaks, restored=checks))


def validate(folder,step_side=None,*,palm_brace=False,terrain=False,carry=False,reach=False,pose_seed=False,rail=False):
    allowed_paths(step_side,palm_brace,terrain,carry,reach,pose_seed,rail)
    folder = Path(folder).resolve(strict=True)
    report = folder/'validation.json'
    if report.exists():
        raise FileExistsError(report)
    jobfile = folder/'adjusted/job.json'
    reqfile = folder/'adjusted/request.json'
    job_sha, req_sha = sha(jobfile), sha(reqfile)
    job, spec = read(jobfile), read(reqfile)
    require(job['source_unchanged'] and job['exit_code']==0, 'invalid production receipt')
    source = dict(file=job['source'], expected_sha256=job['expected_sha256'])
    if pose_seed:
        require(source['expected_sha256']==NEUTRAL_SHA, 'requires the verified blank v006 source')
    plan = dict(source=source, candidate=job['candidate'], spec=spec, request_sha256=req_sha,
                step_side=step_side,palm_brace=palm_brace,terrain=terrain,carry=carry,reach=reach,pose_seed=pose_seed,rail=rail)
    def unchanged():
        require(sha(jobfile)==job_sha and sha(reqfile)==req_sha, 'receipts changed')
        for key in ('source','candidate'):
            ref=plan[key]
            require(Path(ref['file']).suffix.lower()=='.blend' and sha(ref['file'])==ref['expected_sha256'],
                    'invalid or changed '+key)
    unchanged()
    blender = host()
    with tempfile.TemporaryDirectory(dir=folder, prefix='validate-') as scratch:
        tmp=Path(scratch)
        save(tmp/'plan.json', plan)
        for phase in ('source', 'candidate'):
            cmd = [blender, '-b', '--factory-startup', '--disable-autoexec', '--offline-mode',
                   plan[phase]['file'], '--python-exit-code', '1', '-P', str(HERE), '--', str(tmp), phase]
            print('Cold open', phase, flush=True)
            p = subprocess.run(cmd, cwd=tmp, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),capture_output=True,
                               env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
            if p.returncode:
                raise RuntimeError((p.stdout+p.stderr).decode('utf8','replace')[-2200:])
        unchanged()
        result=read(tmp/'result.json')
        save(report,result)
    print('Samples',len(result['restored']),result['max_errors'],flush=True)
    require(result['passed'], 'failed geometry comparison, see '+str(report))
    return result


if __name__=='__main__':
    if 'bpy' in sys.modules and '--' in sys.argv:
        worker(Path(sys.argv[-2]),sys.argv[-1])
    else:
        p=argparse.ArgumentParser(description=__doc__)
        p.add_argument('folder',type=Path)
        profiles=p.add_mutually_exclusive_group()
        profiles.add_argument('--step-side',choices=('L','R'),help='Only for a separate recovery step. Also check the named leg IK target.')
        profiles.add_argument('--palm-brace',action='store_true',help='Only torso and four pole translations in a hand brace.')
        profiles.add_argument('--terrain',action='store_true',help='Only torso translation and both native leg IK targets on ramps and steps.')
        profiles.add_argument('--rail',action='store_true',help='Left wrist IK, elbow poles and head, REPLACE frames 1-33.')
        profiles.add_argument('--carry',action='store_true',help='Right palm, fingers and native finger IK switches only, REPLACE frames 1-33.')
        profiles.add_argument('--reach',action='store_true',help='Chest control quaternion, optional right palm IK and torso translations, REPLACE frames 1-33.')
        profiles.add_argument('--pose-seed',action='store_true',help='Native pose REPLACE layer from the verified blank v006, including fractional exposure keys.')
        args=p.parse_args()
        validate(args.folder,args.step_side,palm_brace=args.palm_brace,terrain=args.terrain,carry=args.carry,reach=args.reach,pose_seed=args.pose_seed,rail=args.rail)
