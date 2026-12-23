"""Shared entry for Blender 5.3 production animation operations."""

from . import fullbody_pose, native, production_graph, production_layers, production_motion, production_pose, production_rotation, production_slot


def _object(context, name):
    if not isinstance(name, str) or not name:
        native.fail('INVALID_REQUEST', 'An explicit object name is required')
    obj = context.view_layer.objects.get(name)
    if obj is None:
        native.fail('NOT_FOUND', 'Object is outside the active view layer', {'object': name})
    return obj


def apply(context, request, *, balance_context=None):
    if not isinstance(request, dict):
        native.fail('INVALID_REQUEST', 'Animation production request must be an object')
    if request.get('op') == 'balance':
        from .balance import api as balance_api
        return balance_api.apply(context, request, balance_context=balance_context)
    if request.get('op') == 'workbench':
        from . import workbench
        return workbench.apply(context, request)
    if request.get("op") == "easing":
        from . import easing
        return easing.apply(context, request)
    fields = {
        'slot': ({'manifest', 'action_name', 'slot_identifier'}, {'base_track'}),
        'correction': ({'object', 'start', 'end', 'channels'}, {'layer_name', 'blend_type'}),
        'layer_state': ({'object', 'layer_name'}, {'mute', 'influence'}),
        'transfer': ({'source', 'target', 'start', 'end'},
                     {'offset', 'source_bone', 'target_bone', 'layer_name', 'tolerance'}),
        'rotate': ({'object', 'mode'}, {'bone_name', 'tolerance', 'substeps'}),
        'graph': ({'object', 'tool', 'channels'}, {'options'}),
        'pose': ({'object', 'tool', 'bones'}, {'frame', 'options'}),
        'motion_paths': ({'object', 'bones', 'enabled'}, {'options'}),
        'pose_asset': ({'object', 'tool', 'bones', 'asset_name'}, {'frame'}),
        'fullbody_pose': (
            {'object', 'constraints'},
            {'frame', 'write_mode', 'layer_name', 'use_com', 'com_target',
             'use_floor_collision', 'floor_z', 'use_self_collision', 'capsule_scale',
             'neural_prior_strength', 'max_iters', 'mapping_override'},
        ),
        'foot_plant': (
            {'object', 'sides', 'frame_start', 'frame_end'},
            {'mode', 'floor_z', 'blend_in', 'blend_out', 'write_mode',
             'layer_name', 'use_self_collision', 'mapping_override'},
        ),
        'hand_pose': ({'object', 'prop', 'side', 'mode', 'point', 'normal'},
                      {'tangent', 'frame', 'place_wrist', 'strength', 'fixed_digits'}),
        'prop_contact': ({'object', 'command'}, {'rig', 'side', 'start', 'end', 'blend', 'frame', 'driver', 'half_frames'}),
    }
    operation = request.get('op')
    if not isinstance(operation, str) or operation not in fields:
        native.fail('INVALID_REQUEST', 'Unknown animation production operation')
    required, optional = fields[operation]
    params = {key: value for key, value in request.items() if key != 'op'}
    if required - params.keys() or params.keys() - required - optional:
        native.fail('INVALID_REQUEST', 'Wrong fields for animation production operation',
                    {'required': sorted(required), 'optional': sorted(optional)})
    if operation == 'slot':
        return production_slot.apply(**params)
    if operation == 'transfer':
        params['source'] = _object(context, params['source'])
        params['target'] = _object(context, params['target'])
        return production_motion.transfer(context, **params)
    target = _object(context, params.pop('object'))
    if operation == 'correction':
        return production_layers.apply(target, **params)
    if operation == 'layer_state':
        return production_layers.configure(target, **params)
    if operation == 'graph':
        return production_graph.apply(context, target, **params)
    if operation == 'pose':
        return production_pose.apply(context, target, **params)
    if operation == 'motion_paths':
        return production_pose.motion_paths(context, target, **params)
    if operation == 'pose_asset':
        return production_pose.pose_asset(context, target, **params)
    if operation == 'fullbody_pose':
        return fullbody_pose.cli_ops.apply_fullbody_pose(context, target, **params)
    if operation == 'foot_plant':
        return fullbody_pose.cli_ops.apply_foot_plant(context, target, **params)
    if operation == 'hand_pose':
        params['prop'] = _object(context, params['prop'])
        return fullbody_pose.cli_ops.apply_hand_pose(context, target, **params)
    if operation == 'prop_contact':
        if 'rig' in params:
            params['rig'] = _object(context, params['rig'])
        return fullbody_pose.cli_ops.edit_prop_contact(context, target, **params)
    return production_rotation.convert(context, target, **params)
