"""Offline classification of measured surface probes, in metres and seconds.

frames[i].active contains *candidate* load-bearing probes.  Only the subset in
declared has an explicit load-bearing instruction corroborated by measurements.
Neither set measures force. A near-ground hand, swinging foot or moving shoe
does not by itself establish support. Geometry tolerances here are detection
parameters and must not replace the stricter workbench contact audit.
"""
import math


_PARTS = ('heel', 'forefoot', 'toe_pad')
_FEET = {s: tuple(p+'.'+s for p in _PARTS) for s in ('L','R')}
_AUTO = frozenset(_FEET['L'] + _FEET['R'])
_MODES = {'plant', 'roll', 'slide', 'grip', 'brace', 'sit', 'kneel', 'release'}


def _number(x):
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise ValueError('expected a finite number')
    return float(x)


def _vec(v, n):
    if len(v) != n:
        raise ValueError('invalid vector length')
    return tuple(_number(x) for x in v)


def _expand(part):
    if part in ('foot.L', 'foot.R'):
        return _FEET[part[-1]]
    if part in ('toe.L', 'toe.R'):
        return ('toe_pad.'+part[-1],)
    if not isinstance(part, str) or not part:
        raise ValueError('missing contact part')
    return (part,)


def _instructions(rows, source, probe_map):
    result = []
    for r in rows:
        part = r.get('part', r.get('site'))
        if part is None and source == 'marker':
            part = probe_map.get(r.get('bone'))
        if part is None:
            raise ValueError('unmapped contact: pass part or an explicit probe_map')
        parts = [part] if isinstance(part,str) else part
        names = {name for p in parts for name in _expand(p)}
        a, b = _vec(r.get('span', [r.get('start'), r.get('end')]), 2)
        mode = r.get('mode',r.get('intent'))
        surface = r.get('surface',r.get('target'))
        # Workbench records normally specify intent but not load transfer.
        # Only a sole plant/roll is eligible for automatic support in that case.
        bearing = r.get('bearing')
        if mode=='release' and bearing is not False:
            raise ValueError('release must explicitly declare bearing=false')
        if type(r.get('open_start',False)) is not bool:
            raise ValueError('open_start must be boolean')
        if r.get('open_start'):
            a=math.nextafter(a,math.inf)
        if (not names or a>b or mode not in _MODES or not isinstance(surface,str)
                or not surface or (type(bearing) is not bool and
                (source == 'override' or 'bearing' in r))):
            raise ValueError('invalid contact interval, surface, intent or bearing')
        result.append((a,b,names,(source,surface,mode,bearing)))
    return result


def _probe(site):
    if not site or site.get('occluded') or site.get('visible') is False or site.get('valid') is False:
        return None
    if site.get('visibility') in ('hidden','outside','missing') or site.get('point') is None:
        return None
    p = _vec(site['point'], 3)
    surface = site.get('surface','ground')
    if not isinstance(surface,str) or not surface:
        raise ValueError('invalid surface name')
    if surface != 'ground' and not ('gap_m' in site and 'tangent_xy' in site):
        raise ValueError('custom surfaces require gap_m and tangent_xy in surface coordinates')
    gap = _number(site.get('gap_m',p[2]))
    xy = _vec(site.get('tangent_xy',p[:2]),2)
    return surface, gap, xy


def _edge(a, b, dt):
    return ((b[1]-a[1])/dt, math.dist(b[2],a[2])/dt)


def _runs(values):
    i = 0
    while i < len(values):
        j = i+1
        while j < len(values) and values[j] == values[i]:
            j += 1
        yield i,j,values[i]
        i = j


def find_spans(samples, *, overrides=(), markers=(), probe_map=None,
               enter_m=.003, exit_m=.006, penetration_m=.002,
               enter_normal_mps=.055, exit_normal_mps=.095,
               enter_tangent_mps=.045, exit_tangent_mps=.08,
               min_duration_s=.060, max_step_s=.125):
    """Infer foot contacts or validate supplied contact spans, never writing keys.

    A sample has frame, seconds and sites, with optional cut (begins a new
    shot), hold (repeated pose) and flight (known flight). Each site has
    world point plus surface, gap_m and tangent_xy relative to a fixed surface.
    Default ground is world Z=0. Use a stable surface-local tangent basis.
    Missing or hidden probes split runs. One untimed pose is accepted.
    Override rows use {part, surface, span:[first,last], mode, bearing}.
    open_start=True excludes the first instant. A release (bearing=False)
    suppresses automatic support even when the probe lingers near the floor.
    Workbench markers can use {bone,target,start,end,intent} with an explicit
    probe_map from bone to site name(s). Map object names to surface IDs first.
    Explicit nonbearing or physically inconsistent instructions are retained
    in diagnostics and block automatic replacement for the named probes.
    """
    samples = list(samples)
    if not samples:
        raise ValueError('no samples')
    params = dict(enter_m=enter_m,exit_m=exit_m,penetration_m=penetration_m,
                  enter_normal_mps=enter_normal_mps,exit_normal_mps=exit_normal_mps,
                  enter_tangent_mps=enter_tangent_mps,exit_tangent_mps=exit_tangent_mps,
                  min_duration_s=min_duration_s,max_step_s=max_step_s)
    if (any(_number(x)<0 for x in params.values()) or not max_step_s or
            enter_m>exit_m or enter_normal_mps>exit_normal_mps or
            enter_tangent_mps>exit_tangent_mps):
        raise ValueError('invalid contact thresholds')
    rules = (_instructions(overrides,'override',probe_map or {}) +
             _instructions(markers,'marker',probe_map or {}))
    names = set().union(*(set(row['sites']) for row in samples))
    for a,b,parts,_ in rules:
        names.update(parts)
    names = sorted(names)
    frames, selected, chunks = [], [], []
    chunk = 0
    for i,row in enumerate(samples):
        f = _number(row['frame'])
        t = row.get('seconds')
        if t is not None or len(samples)>1:
            t = _number(t)
        warnings = []
        if i:
            dt = t-frames[-1]['seconds']
            if dt<=0 or f<=frames[-1]['frame']:
                raise ValueError('frame and seconds must increase')
            if row.get('cut') or bool(row.get('hold')) != frames[-1]['hold'] or dt>max_step_s:
                chunk += 1
                if dt>max_step_s:
                    warnings.append('clock_gap')
        chunks.append(chunk)
        chosen = {}
        for a,b,parts,rule in rules:
            if a<=f<=b:
                for name in parts:
                    prior = chosen.get(name)
                    if prior and prior[0]==rule[0] and prior!=rule:
                        raise ValueError(f'conflicting {rule[0]} for {name} at frame {f}')
                    chosen.setdefault(name,rule)
        selected.append(chosen)
        frames.append(dict(frame=f,seconds=t,cut=bool(row.get('cut')),hold=bool(row.get('hold')),
                           flight=bool(row.get('flight')),sites={},active=[],declared=[],feet={},
                           warnings=warnings))
    spans = []
    for name in names:
        probes = [_probe(row['sites'].get(name)) for row in samples]
        decisions = [d.get(name) for d in selected]
        blocks = [(chunks[i],p[0] if p else None,decisions[i],frames[i]['flight'])
                  for i,p in enumerate(probes)]
        for start,stop,block in _runs(blocks):
            surface = block[1]
            source,target,mode,bearing = block[2] or ('inferred',surface,None,None)
            touching = False
            flags = []
            for i in range(start,stop):
                row, p = frames[i], probes[i]
                speed = []
                if p:
                    # Use a contiguous chord on either side at touchdown or lift.
                    for j in (i-1,i+1):
                        if start<=j<stop:
                            speed.append(_edge(p,probes[j],frames[j]['seconds']-row['seconds'])
                                         if j>i else _edge(probes[j],p,row['seconds']-frames[j]['seconds']))
                # Within a declared brace every edge must stay put. A jump
                # followed by a hold would pass the usual touchdown heuristic.
                choose = max if name.startswith('palm.') and mode=='brace' and bearing else min
                vn,vt = choose(speed,key=lambda x:max(abs(x[0])/max(enter_normal_mps,1e-10),
                                                   x[1]/max(enter_tangent_mps,1e-10))) if speed else (None,None)
                # A discontinuity between two stationary floor spans can hide
                # behind the one-sided touchdown estimate at both endpoints.
                # Attribute it once, to arrival. Never bridge a cut, hold,
                # missing probe, change of surface/intent, lift or landing.
                if (name in _AUTO and touching and not row['flight'] and
                    start+1 < i < stop-1 and mode not in ('release','roll') and
                    all(-penetration_m <= probes[j][1] <= exit_m for j in range(i-2,i+2))):
                    incoming,following = speed
                    prior = _edge(probes[i-2],probes[i-1],frames[i-1]['seconds']-frames[i-2]['seconds'])
                    if (incoming[1]>exit_tangent_mps and
                        max(prior[1],following[1])<=exit_tangent_mps and
                        max(abs(v[0]) for v in (prior,incoming,following))<=exit_normal_mps):
                        vn,vt = incoming
                slow_n = vn is not None and abs(vn)<=(exit_normal_mps if touching else enter_normal_mps)
                slow_t = vt is not None and vt<=(exit_tangent_mps if touching else enter_tangent_mps)
                gap = p[1] if p else None
                if p is None:
                    state = 'missing'
                elif surface != target:
                    state = 'surface_mismatch'
                elif gap < -penetration_m:
                    state = 'penetrating'
                elif row['flight'] or gap>(exit_m if touching else enter_m):
                    state = 'off'
                elif speed and not slow_n:
                    state = 'transient'
                elif speed and not slow_t:
                    state = 'slide'
                elif mode:
                    state = mode
                elif not speed:
                    state = 'unverified'
                else:
                    state = 'plant' if name in _AUTO else 'near'
                touching = state in _MODES
                consistent = (touching and state==mode) if mode else None
                if mode=='release':
                    consistent=state in ('release','transient','off')
                if mode and not consistent:
                    row['warnings'].append(f'{name}:expected_{mode}_saw_{state}')
                if state=='penetrating' or (state=='slide' and mode!='slide'):
                    row['warnings'].append(f'{name}:{state}')
                data = dict(state=state,source=source,mode=mode,bearing=bearing,
                            surface=surface,target=target,gap_m=gap,
                            normal_mps=vn,tangent_mps=vt,active=False,
                            consistent=consistent)
                row['sites'][name] = data
                if consistent and bearing is True and (not name.startswith('palm.') or mode=='brace'):
                    flags.append('declared')
                elif (name in _AUTO and bearing is None and state in ('plant','roll')
                      and speed and (not mode or consistent)):
                    flags.append('candidate')
                else:
                    flags.append(None)
            for a,b,flag in _runs(flags):
                a += start
                b += start
                if flag is None:
                    continue
                duration = frames[b-1]['seconds']-frames[a]['seconds'] if b-a>1 else 0.
                if (flag=='candidate' or name.startswith('palm.')) and (b-a<2 or duration+1e-9<min_duration_s):
                    for j in range(a,b):
                        frames[j]['sites'][name]['state'] = 'short'
                    continue
                for j in range(a,b):
                    frames[j]['active'].append(name)
                    frames[j]['sites'][name]['active'] = True
                    if flag=='declared':
                        frames[j]['declared'].append(name)
            states = [(frames[i]['sites'][name]['state'],frames[i]['sites'][name]['active'])
                      for i in range(start,stop)]
            for a,b,(state,active) in _runs(states):
                if state not in _MODES and not mode:
                    continue
                a += start
                b += start
                drift = None
                if surface:
                    drift = max(math.dist(probes[a][2],p[2]) for p in probes[a:b])
                spans.append(dict(site=name,surface=surface,start=frames[a]['frame'],
                                  end=frames[b-1]['frame'],mode=mode or state,state=state,
                                  source=source,active=active,bearing=bearing,
                                  duration_s=(frames[b-1]['seconds']-frames[a]['seconds']
                                              if b-a>1 else 0.),tangent_drift_m=drift))
    for row in frames:
        for side,parts in _FEET.items():
            active = set(row['active']).intersection(parts)
            states = {row['sites'][n]['state'] for n in parts if n in row['sites']}
            if 'slide' in states:
                status = 'slide'
            elif not active:
                status = 'off' if states=={'off'} else 'unconfirmed'
            elif 'roll' in states:
                status = 'roll'
            elif len(active)==len(parts):
                status = 'plant'
            elif 'off' in states and (parts[0] not in active or not active.intersection(parts[1:])):
                status = 'roll_candidate'
            else:
                status = 'partial'
            row['feet'][side] = status
    return dict(frames=frames,spans=sorted(spans,key=lambda item:(item['start'],item['site'])),
                thresholds=params,semantics='active is a support candidate, not measured loading')
