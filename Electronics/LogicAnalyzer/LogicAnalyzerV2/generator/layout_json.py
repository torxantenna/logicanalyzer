"""Convert KiCad API (protobuf) messages to compact JSON and back.

The layout file stores board items as the KiCad API describes them, in a form a person
can read and edit:

- Coordinates and sizes (Vector2) are [x, y] in mm, distances in mm, angles in degrees.
  Millimetres are written with up to 6 decimals, which is KiCad's 1 nm resolution, so
  converting back gives exactly the same integer nanometres.
- Board layers are KiCad layer names ("F.Cu", "User.1") instead of enum names.
- A net is its name ("/DIN1"), a UUID is its string.
- Polygon outlines are lists of points; arc nodes are {"arc": {"start", "mid", "end"}}.
- A MinOptMax (a tuning pattern's target length or skew) is {"min", "opt", "max"} in mm.
- Other enums are their protobuf names, other messages are objects.

Fields left at their protobuf default are not written; a message that is present but
empty is written as {}, so presence survives the round trip.

`common_part` and `merge` move values shared by every item of a kind into one
"defaults" object, so that items only show what varies between them.
"""
import copy

from google.protobuf.descriptor import FieldDescriptor as FD

NM_PER_MM = 1_000_000

VECTOR2 = 'kiapi.common.types.Vector2'
VECTOR3 = 'kiapi.common.types.Vector3'  # integer nm; Vector3D (doubles) stays as is
DISTANCE = 'kiapi.common.types.Distance'
ANGLE = 'kiapi.common.types.Angle'
KIID = 'kiapi.common.types.KIID'
NET = 'kiapi.board.types.Net'
POLYLINE_NODE = 'kiapi.common.types.PolyLineNode'
BOARD_LAYER = 'kiapi.board.types.BoardLayer'
MIN_OPT_MAX = 'kiapi.common.types.MinOptMax'  # integer nm on board items


def mm(nm):
    """Integer nanometres -> mm as a JSON number with at most 6 decimals."""
    nm = int(nm)
    if nm % NM_PER_MM == 0:
        return nm // NM_PER_MM
    return round(nm / NM_PER_MM, 6)


def nm(value):
    """mm (JSON number) -> integer nanometres."""
    return int(round(float(value) * NM_PER_MM))


def layer_name(enum_name):
    """BL_F_Cu -> F.Cu, BL_User_1 -> User.1, BL_UNKNOWN -> UNKNOWN"""
    return enum_name[3:].replace('_', '.')


def layer_enum_name(name):
    return 'BL_' + name.replace('.', '_')


def _scalar_to_json(field, value):
    if field.type == FD.TYPE_ENUM:
        enum_value = field.enum_type.values_by_number.get(value)
        name = enum_value.name if enum_value else value
        if field.enum_type.full_name == BOARD_LAYER and isinstance(name, str):
            return layer_name(name)
        return name
    if field.type == FD.TYPE_BYTES:
        return value.hex()
    return value


def _scalar_from_json(field, value):
    if field.type == FD.TYPE_ENUM:
        if isinstance(value, int):
            return value
        if field.enum_type.full_name == BOARD_LAYER:
            value = layer_enum_name(value)
        return field.enum_type.values_by_name[value].number
    if field.type == FD.TYPE_BYTES:
        return bytes.fromhex(value)
    if field.type in (FD.TYPE_FLOAT, FD.TYPE_DOUBLE):
        return float(value)
    return value


def to_json(msg):
    """Protobuf message -> JSON-compatible value (see module docstring)."""
    name = msg.DESCRIPTOR.full_name
    if name == VECTOR2:
        return [mm(msg.x_nm), mm(msg.y_nm)]
    if name == VECTOR3:
        return [mm(msg.x_nm), mm(msg.y_nm), mm(msg.z_nm)]
    if name == DISTANCE:
        return mm(msg.value_nm)
    if name == ANGLE:
        return msg.value_degrees
    if name == KIID:
        return msg.value
    if name == NET:
        return msg.name
    if name == MIN_OPT_MAX:
        return {f.name: mm(v) for f, v in msg.ListFields()}
    if name == POLYLINE_NODE:
        if msg.WhichOneof('geometry') == 'point':
            return to_json(msg.point)
        return {'arc': to_json(msg.arc)}
    out = {}
    for field, value in msg.ListFields():
        if field.type == FD.TYPE_MESSAGE:
            if field.message_type.GetOptions().map_entry:
                value_field = field.message_type.fields_by_name['value']
                out[field.name] = {
                    k: (to_json(v) if value_field.type == FD.TYPE_MESSAGE
                        else _scalar_to_json(value_field, v))
                    for k, v in value.items()}
            elif field.label == FD.LABEL_REPEATED:
                out[field.name] = [to_json(v) for v in value]
            else:
                out[field.name] = to_json(value)
        elif field.label == FD.LABEL_REPEATED:
            out[field.name] = [_scalar_to_json(field, v) for v in value]
        else:
            out[field.name] = _scalar_to_json(field, value)
    return out


def from_json(value, msg):
    """Fill protobuf message `msg` from a value written by `to_json`. Returns `msg`."""
    name = msg.DESCRIPTOR.full_name
    if name == VECTOR2:
        msg.x_nm, msg.y_nm = nm(value[0]), nm(value[1])
        return msg
    if name == VECTOR3:
        msg.x_nm, msg.y_nm, msg.z_nm = nm(value[0]), nm(value[1]), nm(value[2])
        return msg
    if name == DISTANCE:
        msg.value_nm = nm(value)
        return msg
    if name == ANGLE:
        msg.value_degrees = float(value)
        return msg
    if name == KIID:
        msg.value = value
        return msg
    if name == NET:
        msg.name = value
        return msg
    if name == MIN_OPT_MAX:
        for k, v in value.items():
            setattr(msg, k, nm(v))
        return msg
    if name == POLYLINE_NODE:
        if isinstance(value, dict):
            from_json(value['arc'], msg.arc)
        else:
            from_json(value, msg.point)
        return msg
    fields = msg.DESCRIPTOR.fields_by_name
    for key, val in value.items():
        if key not in fields:
            raise KeyError(f'{name} has no field {key!r}')
        field = fields[key]
        target = getattr(msg, key)
        if field.type == FD.TYPE_MESSAGE:
            if field.message_type.GetOptions().map_entry:
                value_field = field.message_type.fields_by_name['value']
                for k, v in val.items():
                    if value_field.type == FD.TYPE_MESSAGE:
                        from_json(v, target[k])
                    else:
                        target[k] = _scalar_from_json(value_field, v)
            elif field.label == FD.LABEL_REPEATED:
                for v in val:
                    from_json(v, target.add())
            else:
                target.SetInParent()
                from_json(val, target)
        elif field.label == FD.LABEL_REPEATED:
            target.extend(_scalar_from_json(field, v) for v in val)
        else:
            setattr(msg, key, _scalar_from_json(field, val))
    return msg


# ------------------------------------------------------------------ shared defaults

def common_part(items):
    """The part of the dicts in `items` that all of them share: keys present in every
    item with the same value, recursing into nested objects. None if nothing is shared."""
    if not items or not all(isinstance(i, dict) for i in items):
        return None
    common = {}
    for key in items[0]:
        values = [i.get(key, _MISSING) for i in items]
        if any(v is _MISSING for v in values):
            continue
        if all(v == values[0] for v in values):
            common[key] = copy.deepcopy(values[0])
        elif all(isinstance(v, dict) for v in values):
            sub = common_part(values)
            if sub:
                common[key] = sub
    return common or None


def remove_part(item, part):
    """Remove from `item` (in place) what `part` describes."""
    for key, val in part.items():
        if key not in item:
            continue
        if item[key] == val:
            del item[key]
        elif isinstance(val, dict) and isinstance(item[key], dict):
            remove_part(item[key], val)
            if not item[key]:
                del item[key]  # `merge` brings it back from the defaults


def merge(defaults, item):
    """Item with the defaults filled in (a new dict; values in `item` win)."""
    out = copy.deepcopy(defaults) if defaults else {}
    for key, val in item.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


class _Missing:
    pass


_MISSING = _Missing()
