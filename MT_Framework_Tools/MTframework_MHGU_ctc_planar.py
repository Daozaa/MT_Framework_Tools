import math
import struct

def fringe_frames(ctc, mod, roots, angle, head_id=4, *, positions=None):
    from .MTframework_MHGU_physcustom import _parse, _split_ctc
    from .MTframework_MHGU_verify import _check_ctc

    if not 0 < angle <= 45:
        raise ValueError("Fringe angle must be greater than zero and at most 45 degrees.")
    if issues := _check_ctc(ctc):
        raise ValueError(" ".join(issues))
    _, groups, nodes, _ = _split_ctc(ctc)
    data = _parse(mod)
    records = data["bones"]
    bones = {bone["id"]: bone for bone in records}
    points = {bone["id"]: bone["world"] for bone in records}
    if positions:
        points.update(positions)
    owner = bones.get(head_id)
    if owner is None:
        raise ValueError(f"Head bone ID {head_id} is missing from MOD.")
    patched = bytearray(ctc)
    expected = {}
    cursor = 0
    for group in groups:
        size, = struct.unpack_from("<I", group)
        offset = 60 + 80 * len(groups) + 96 * cursor
        node = nodes[cursor]
        jid, = struct.unpack_from("<H", node)
        cursor += size
        if jid not in roots:
            continue
        if jid in expected or size != 2 or node[2] & 1 == 0 or node[3]:
            raise ValueError(f"Fringe ID {jid} needs one ordinary two-node CTC chain.")
        if struct.unpack_from("<f", node, 80)[0] <= 0:
            raise ValueError(f"Fringe ID {jid} is locked. Verify the selected bone.")
        tip, = struct.unpack_from("<H", nodes[cursor - 1])
        if (jid not in bones or tip not in bones or bones[jid]["parent"] != owner["slot"]
                or bones[tip]["parent"] != bones[jid]["slot"]):
            raise ValueError(f"Fringe chain {jid}→{tip} must attach directly to head ID {head_id}.")
        dx, dy, dz = (b - a for a, b in zip(points[jid], points[tip]))
        length = math.hypot(dx, dy)

        if not math.isfinite(length + dz) or length <= 1e-6 or abs(dz) > min(1.0, 0.2 * length):
            raise ValueError(f"Fringe chain {jid}→{tip} is angled too far in depth at rest "
                             f"({dz:.3f} game units). Refine its rest shape before limiting it.")
        x, y = dx / length, dy / length
        patched[offset + 4] = 2
        struct.pack_into("<12f", patched, offset + 16,
                         x, y, 0, 0, -y, x, 0, 0, 0, 0, 1, 0)
        struct.pack_into("<f", patched, offset + 80, math.radians(angle))
        expected[jid] = (patched[offset + 4], bytes(patched[offset+16:offset+64]),
                         struct.unpack_from("<f", patched, offset + 80)[0])
    if roots - expected.keys():
        raise ValueError(f"No CTC group rooted at game IDs {sorted(roots - expected.keys())}.")
    return bytes(patched), expected

def verify_fringe_frames(ctc, expected):
    from .MTframework_MHGU_physcustom import _split_ctc

    _, groups, nodes, _ = _split_ctc(ctc)
    checked = set()
    cursor = 0
    for group in groups:
        size, = struct.unpack_from("<I", group)
        node = nodes[cursor]
        cursor += size
        jid, = struct.unpack_from("<H", node)
        if jid in expected:
            actual = (node[4], bytes(node[16:64]), struct.unpack_from("<f", node, 80)[0])
            if size != 2 or actual != expected[jid] or jid in checked:
                raise ValueError(f"Export changed the fringe constraint for CTC root {jid}.")
            checked.add(jid)
    if expected.keys() - checked:
        raise ValueError("Export lost a fringe chain.")
