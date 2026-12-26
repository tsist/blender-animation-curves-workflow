"""Public S06 contract validator and dispatcher for animation production op=balance.

Pure stdlib + internal balance modules (no scipy dependency so Blender's bundled
Python can execute it directly inside production_worker.py).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from .. import native

SCHEMA = 'animation.balance.v1'
COMMANDS = ('inspect', 'refine', 'compose', 'verify')
PARTS = ('heel.L', 'heel.R', 'toe.L', 'toe.R', 'foot.L', 'foot.R',
         'toe_pad.L', 'toe_pad.R', 'forefoot.L', 'forefoot.R',
         'palm.L', 'palm.R', 'knee.L', 'knee.R', 'seat', 'seat.L', 'seat.R')
MODES = ('plant', 'grip', 'roll', 'slide', 'brace', 'sit', 'kneel', 'release')
STYLE_INTENTS = ('natural', 'lean', 'hold', 'slide', 'flight', 'accent')
MEDIA_KINDS = ('gif', 'animated_webp', 'video')
OUTPUT_KINDS = ('layer', 'action')
ALTERNATIVES = ('none', 'separate')


@dataclass(frozen=True)
class BalanceContext:
    """Trusted sidecar context supplied exclusively by production_worker.py."""
    job_dir: Path
    source_file: str
    source_sha256: str
    resources: tuple[dict[str, str], ...]
    verified_poses: dict[str, Any] | None = None
    prior_receipt: dict[str, Any] | None = None
    prior_role: str | None = None
    # None means no host inventory. Shared scene dependencies need fresh sampling.
    external_paths: tuple[str, ...] | None = None


def _require(ok: bool, message: str, code: str = 'INVALID_REQUEST', details: dict | None = None) -> None:
    if not ok:
        native.fail(code, message, details)


def _exact_keys(obj: dict, required: set[str], optional: set[str], label: str) -> None:
    _require(isinstance(obj, dict), f'{label} must be an object')
    missing = required - obj.keys()
    extra = obj.keys() - required - optional
    _require(not missing and not extra, f'Invalid fields for {label}',
             details={'missing': sorted(missing), 'extra': sorted(extra)})


def _num(value: Any, label: str) -> float:
    _require(type(value) in (int, float) and math.isfinite(value), f'{label} must be a finite number')
    return float(value)


def _pos_num(value: Any, label: str) -> float:
    x = _num(value, label)
    _require(x > 0.0, f'{label} must be positive')
    return x


def _text(value: Any, label: str) -> str:
    _require(isinstance(value, str) and len(value) > 0, f'{label} must be a non-empty string')
    return value


def _span(value: Any, label: str) -> tuple[float, float]:
    _require(isinstance(value, list) and len(value) == 2, f'{label} must be a [start, end] pair')
    lo, hi = _num(value[0], f'{label}[0]'), _num(value[1], f'{label}[1]')
    _require(lo <= hi, f'{label} must be ordered (start <= end)')
    return lo, hi


def _vec3(value: Any, label: str) -> tuple[float, float, float]:
    _require(isinstance(value, list) and len(value) == 3, f'{label} must be a 3-element numeric array')
    return (_num(value[0], f'{label}[0]'), _num(value[1], f'{label}[1]'), _num(value[2], f'{label}[2]'))


def validate_request(request: Any, *, resource_count: int | None = None) -> dict[str, Any]:
    """Validate both JSON Schema shape and cross-field semantic invariants."""
    _exact_keys(
        request,
        required={'op', 'schema', 'command', 'target', 'frames', 'intent', 'surfaces'},
        optional={'body_mass_kg', 'contacts', 'loads', 'protected_frames',
                  'styles', 'input', 'output', 'reuse', 'flights', 'verify_job'},
        label='balance request',
    )
    _require(request['op'] == 'balance', 'op must be "balance"')
    _require(request['schema'] == SCHEMA, f'schema must be "{SCHEMA}"')
    cmd = request['command']
    _require(cmd in COMMANDS, f'command must be one of {COMMANDS}')
    _text(request['intent'], 'intent')

    f_lo, f_hi = _span(request['frames'], 'frames')

    surfaces = request['surfaces']
    _require(isinstance(surfaces, list) and len(surfaces) >= 1, 'surfaces must be a non-empty array')
    surface_names = [_text(s, 'surfaces[]') for s in surfaces]
    _require(len(set(surface_names)) == len(surface_names), 'surfaces must be unique')
    surface_set = set(surface_names)

    # target & base
    target = request['target']
    _exact_keys(target, {'object', 'rig'}, {'base'}, 'target')
    _text(target['object'], 'target.object')
    _require(target['rig'] == 'C94', 'target.rig must be "C94"')
    if 'base' in target:
        base = target['base']
        _exact_keys(base, {'action', 'slot'}, {'track', 'strip', 'cycle'}, 'target.base')
        _text(base['action'], 'target.base.action')
        _text(base['slot'], 'target.base.slot')
        if 'track' in base or 'strip' in base or 'cycle' in base:
            _require('track' in base and 'strip' in base, 'track and strip must be provided together')
            _text(base['track'], 'target.base.track')
            _text(base['strip'], 'target.base.strip')
            if 'cycle' in base:
                _require(type(base['cycle']) is int and base['cycle'] >= 0, 'target.base.cycle must be >= 0 integer')

    # Command-specific top-level requirements
    if cmd == 'compose':
        _require('input' in request and 'output' in request, 'compose requires input and output')
        _require(request['output']['kind'] == 'action', 'compose output.kind must be "action"')
    else:
        _require('base' in target, f'{cmd} requires target.base')
        _require('input' not in request, f'{cmd} must not include input')

    if cmd == 'refine':
        _require('output' in request, 'refine requires output')
        _require(request['output']['kind'] == 'layer', 'refine output.kind must be "layer"')

    if cmd in ('inspect', 'verify'):
        _require('output' not in request and 'reuse' not in request,
                 f'{cmd} must not include output or reuse')

    if cmd == 'verify':
        _require('verify_job' in request, 'verify requires verify_job')
        _text(request['verify_job'], 'verify_job')
    else:
        _require('verify_job' not in request, f'{cmd} must not include verify_job')

    if 'reuse' in request:
        _require(cmd == 'refine', 'reuse is only valid for refine')
        reuse = request['reuse']
        _exact_keys(reuse, {'from_job', 'affected'}, set(), 'reuse')
        _text(reuse['from_job'], 'reuse.from_job')
        a_lo, a_hi = _span(reuse['affected'], 'reuse.affected')
        _require(f_lo <= a_lo and a_hi <= f_hi, 'reuse.affected must stay inside frames')

    if 'output' in request:
        out = request['output']
        _exact_keys(out, {'kind', 'name', 'alternative', 'bake_copy'}, set(), 'output')
        _require(out['kind'] in OUTPUT_KINDS, 'output.kind must be layer or action')
        _text(out['name'], 'output.name')
        _require(out['alternative'] in ALTERNATIVES, 'output.alternative must be none or separate')
        _require(type(out['bake_copy']) is bool, 'output.bake_copy must be a boolean')

    if 'body_mass_kg' in request:
        _pos_num(request['body_mass_kg'], 'body_mass_kg')

    # loads
    load_objects = {}
    if 'loads' in request:
        _require('body_mass_kg' in request, 'loads requires body_mass_kg')
        loads = request['loads']
        _require(isinstance(loads, list) and len(loads) >= 1, 'loads must be a non-empty array')
        for item in loads:
            _exact_keys(item, {'object', 'mass_kg', 'center_local_m', 'carried'}, set(), 'loads[]')
            name = _text(item['object'], 'loads[].object')
            _require(name not in surface_set, f'load object {name} cannot also be a fixed support surface')
            _require(name != target['object'], f'load object cannot be the target rig itself: {name}')
            _require(name not in load_objects, f'duplicate load object: {name}')
            _pos_num(item['mass_kg'], 'loads[].mass_kg')
            _vec3(item['center_local_m'], 'loads[].center_local_m')
            c_lo, c_hi = _span(item['carried'], 'loads[].carried')
            _require(f_lo <= c_lo and c_hi <= f_hi, 'loads[].carried must stay inside frames')
            load_objects[name] = (c_lo, c_hi)

    # protected_frames
    if 'protected_frames' in request:
        pf = request['protected_frames']
        _require(isinstance(pf, list) and len(pf) >= 1, 'protected_frames must be a non-empty array')
        vals = [_num(v, 'protected_frames[]') for v in pf]
        _require(len(set(vals)) == len(vals), 'protected_frames must be unique')
        _require(all(f_lo <= v <= f_hi for v in vals), 'protected_frames must stay inside frames')

    # styles
    if 'styles' in request:
        styles = request['styles']
        _require(isinstance(styles, list) and len(styles) >= 1, 'styles must be a non-empty array')
        for st in styles:
            _exact_keys(st, {'span', 'intent', 'strength'}, set(), 'styles[]')
            s_lo, s_hi = _span(st['span'], 'styles[].span')
            _require(f_lo <= s_lo and s_hi <= f_hi, 'styles[].span must stay inside frames')
            _require(st['intent'] in STYLE_INTENTS, 'invalid styles[].intent')
            strength = _num(st['strength'], 'styles[].strength')
            _require(0.0 <= strength <= 1.0, 'styles[].strength must be within [0, 1]')

    # contacts
    if 'contacts' in request:
        contacts = request['contacts']
        _require(isinstance(contacts, list) and len(contacts) >= 1, 'contacts must be a non-empty array')
        for ct in contacts:
            _exact_keys(ct, {'part', 'surface', 'span', 'mode', 'bearing'}, {'open_start'}, 'contacts[]')
            _require(ct['part'] in PARTS, f'invalid contact part: {ct["part"]}')
            surf = _text(ct['surface'], 'contacts[].surface')
            _require(ct['mode'] in MODES, f'invalid contact mode: {ct["mode"]}')
            _require(type(ct['bearing']) is bool, 'contacts[].bearing must be a boolean')
            _require(type(ct.get('open_start', False)) is bool, 'open_start must be a boolean')
            _require(ct['mode'] != 'release' or not ct['bearing'], 'release is non-bearing')
            c_lo, c_hi = _span(ct['span'], 'contacts[].span')
            _require(not ct.get('open_start') or c_lo < c_hi, 'open_start requires a non-empty interval')
            _require(f_lo <= c_lo and c_hi <= f_hi, 'contacts[].span must stay inside frames')
            if ct['mode'] == 'grip' and surf in load_objects:
                _require(ct['bearing'] is False, 'grip contact on a carried load must have bearing=false')
                l_lo, l_hi = load_objects[surf]
                _require(l_lo <= c_lo and c_hi <= l_hi, 'grip span must lie within load carried span')
            else:
                _require(surf in surface_set, f'contact surface {surf} must be declared in surfaces')

    # flights
    if 'flights' in request:
        flights = request['flights']
        _require(isinstance(flights, list) and len(flights) >= 1, 'flights must be a non-empty array')
        seen_spans = []
        for fl in flights:
            _exact_keys(fl, {'flight_frames', 'axis_world', 'turns'}, set(), 'flights[]')
            fl_lo, fl_hi = _span(fl['flight_frames'], 'flights[].flight_frames')
            _require(fl_lo < fl_hi, 'flight_frames must satisfy start < end')
            _require(f_lo <= fl_lo and fl_hi <= f_hi, 'flight_frames must stay inside frames')
            ax = _vec3(fl['axis_world'], 'flights[].axis_world')
            _require(math.hypot(*ax) > 1e-6, 'flights[].axis_world must be non-zero')
            _num(fl['turns'], 'flights[].turns')
            for p_lo, p_hi in seen_spans:
                _require(fl_hi <= p_lo or fl_lo >= p_hi, 'overlapping flight_frames are unsupported')
            seen_spans.append((fl_lo, fl_hi))

    # input (compose only)
    if 'input' in request:
        inp = request['input']
        _require(isinstance(inp, dict) and 'kind' in inp, 'input requires kind')
        kind = inp['kind']
        if kind == 'poses':
            _exact_keys(inp, {'kind', 'keys'}, set(), 'input')
            keys = inp['keys']
            _require(isinstance(keys, list) and len(keys) >= 1, 'input.keys must be a non-empty array')
            for key in keys:
                _exact_keys(key, {'frame', 'beat'}, {'resource_index', 'pose_asset', 'source_frame'}, 'input.keys[]')
                kf = _num(key['frame'], 'input.keys[].frame')
                _require(f_lo <= kf <= f_hi, 'input.keys[].frame must stay inside frames')
                _text(key['beat'], 'input.keys[].beat')
                present = [k for k in ('resource_index', 'pose_asset', 'source_frame') if k in key]
                _require(len(present) == 1, 'input.keys[] must supply exactly one of resource_index, pose_asset, source_frame')
                if 'resource_index' in key:
                    idx = key['resource_index']
                    _require(type(idx) is int and idx >= 0, 'resource_index must be a >= 0 integer')
                    if resource_count is not None:
                        _require(idx < resource_count, f'resource_index {idx} out of range (count={resource_count})')
                elif 'pose_asset' in key:
                    _text(key['pose_asset'], 'pose_asset')
                else:
                    _num(key['source_frame'], 'source_frame')
                    _require('base' in target, 'source_frame pose reference requires target.base')
        elif kind in MEDIA_KINDS:
            _exact_keys(inp, {'kind', 'resource_index', 'clock', 'start_frame'}, set(), 'input')
            idx = inp['resource_index']
            _require(type(idx) is int and idx >= 0, 'input.resource_index must be a >= 0 integer')
            if resource_count is not None:
                _require(idx < resource_count, f'resource_index {idx} out of range (count={resource_count})')
            _require(inp['clock'] == 'source', 'continuous media input.clock must be "source"')
            _num(inp['start_frame'], 'input.start_frame')
        else:
            native.fail('INVALID_REQUEST', f'Unsupported input.kind: {kind!r}')

    return request


def apply(context, request: dict[str, Any], *, balance_context: BalanceContext | None = None) -> dict[str, Any]:
    """Validate and execute one animation.balance.v1 request in the active Blender scene."""
    resource_count = len(balance_context.resources) if balance_context is not None else None
    validate_request(request, resource_count=resource_count)

    from . import batch
    return batch.execute(context, request, balance_context=balance_context)
