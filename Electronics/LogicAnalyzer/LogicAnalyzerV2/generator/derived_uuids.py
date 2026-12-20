"""UUIDs derived from what an item is, so that generating the board twice gives the
same file and the layout file doesn't have to store them.

- A footprint's UUID comes from its reference, a pad's from the footprint reference,
  pad number and occurrence of that number, and the footprint's other drawings and
  texts from the reference, item type and index among items of that type. Fields come
  from the reference and the field name.
- Other board items (tracks, arcs, vias, drawings, texts, zones) get theirs from
  their content: everything the layout file has for them except the UUID and zone
  fills. Identical items are told apart by their order. Changing an item gives it a
  new UUID; adding or removing one doesn't change any other.

An "id" written in the layout file is used as is.
"""
import collections
import hashlib
import uuid

from kipy.proto.board import board_types_pb2 as BT

NAMESPACE = uuid.UUID('6c0a0b3e-5d1f-4f0e-9a51-4c6f67696341')  # LogicAnalyzerV2 board


def from_name(name):
    return str(uuid.uuid5(NAMESPACE, name))


def footprint_uuid(ref):
    return from_name(f'footprint/{ref}')


def field_uuid(ref, field_name):
    return from_name(f'footprint/{ref}/field/{field_name}')


def child_uuids(ref, children):
    """UUIDs for a footprint's children with UUIDs (pads, drawings, texts), in order."""
    seen = collections.Counter()
    out = []
    for child in children:
        if isinstance(child, BT.Pad):
            base = f'footprint/{ref}/pad/{child.number}'
        else:
            base = f'footprint/{ref}/{type(child).__name__}'
        out.append(from_name(f'{base}/{seen[base]}'))
        seen[base] += 1
    return out


def _content_digest(msg):
    m = type(msg)()
    m.CopyFrom(msg)
    for name in ('id', 'parent', 'filled_polygons'):
        if name in m.DESCRIPTOR.fields_by_name:
            m.ClearField(name)
    return hashlib.sha256(m.SerializeToString(deterministic=True)).hexdigest()


def item_uuids(section, messages):
    """UUIDs for the board items of one layout section, in order."""
    seen = collections.Counter()
    out = []
    for msg in messages:
        digest = _content_digest(msg)
        out.append(from_name(f'{section}/{digest}/{seen[digest]}'))
        seen[digest] += 1
    return out
