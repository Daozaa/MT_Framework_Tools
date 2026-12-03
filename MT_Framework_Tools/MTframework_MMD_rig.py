import math
import re
import unicodedata

import bpy
from mathutils import Matrix, Quaternion, Vector

from .MTframework_MMD_body import (
    _linked_meshes, _name_key, _weight_slots, aligned_pelvis, mmd_body_bones, mt_body_bones,
)
from .MTframework_MMD import is_finger_name, mmd_name_to_mhgu_bone

MMD_BONE_MAP = "MT_MmdBoneMap"
MMD_BONE_SOURCE = "MT_MmdSourceArm"
_DIGITS = (
    ("thumb", ("親指", "拇指", "thumb")),
    ("index", ("人差し指", "人指", "食指", "index")),
    ("middle", ("中指", "middle")),
    ("ring", ("薬指", "無名指", "ring")),
    ("little", ("小指", "little", "pinky", "pinkie")),
)
_DIGIT_PREFIX = re.compile(r"^(?:左|右|(?:left|right)[._ -]*|j_bip_[lr]_)")
_FLEXION = {
    "index": (32, 44, 24),
    "middle": (36, 48, 26),
    "ring": (40, 50, 28),
    "little": (42, 52, 28),
}
_UP = Vector((0, 0, 1))

def _digit(bone):
    name = unicodedata.normalize("NFKC", bone.name).lower()
    name = _DIGIT_PREFIX.sub("", name)
    for digit, aliases in _DIGITS:
        if name.startswith(aliases):
            return digit
    return None

def _joint_number(bone, digit):
    name = _DIGIT_PREFIX.sub("", unicodedata.normalize("NFKC", bone.name).casefold())
    name = re.sub(r"[._ -][lr]$|[._ -](?:left|right)$", "", name)
    aliases = next(names for kind, names in _DIGITS if kind == digit)
    for alias in aliases:
        if name.startswith(alias):
            segment = name[len(alias):].strip("._ -")
            segment = re.sub(r"^finger[._ -]*", "", segment)
            if segment.isdecimal() and int(segment) <= 9:
                return int(segment)
            return {"": 0, "proximal": 1, "intermediate": 2, "distal": 3}.get(segment)
    return None

def _hand_digits(wrist):
    candidates = {}
    for bone in wrist.children_recursive:
        digit = _digit(bone)
        if digit and bone.use_deform:
            segment = _joint_number(bone, digit)
            if segment is not None:
                candidates.setdefault(digit, []).append((segment, bone))
    digits = {}
    for digit, entries in candidates.items():
        entries.sort(key=lambda entry: entry[0])
        chain = []
        for segment, bone in entries:
            if not chain or (segment > chain[-1][0] and chain[-1][1] in bone.parent_recursive
                             and (bone.head_local - chain[-1][1].head_local).length > 1e-6):
                chain.append((segment, bone))

        if digit != "thumb" and len(chain) >= 4 and chain[0][0] == 0:
            chain = chain[1:]
        digits[digit] = [bone for _, bone in chain]
    return digits

def _knuckles(digits):
    return {digit: bones[0].head_local for digit, bones in digits.items()
            if digit != "thumb"}

def _around_joint(head, rotation):
    transform = rotation.to_matrix().to_4x4()
    transform.translation = head - transform.to_3x3() @ head
    return transform

def _pitch(head, direction, toward, degrees):
    axis = direction.cross(toward)
    if axis.length_squared < 1e-12:
        return Matrix.Identity(4)
    return _around_joint(head, Quaternion(axis.normalized(), math.radians(degrees)))

def _finger_transforms(wrist, left, strength, wrist_lift, thumb_lower, up):
    digits = _hand_digits(wrist)
    roots = _knuckles(digits)
    if not {"index", "little"}.issubset(roots):
        return {}
    forward = sum(roots.values(), Vector()) / len(roots) - wrist.head_local
    across = roots["index"] - roots["little"]
    normal = forward.cross(across)
    if normal.length < 1e-7:
        return {}
    normal.normalize()
    if not left:
        normal.negate()

    hand = _pitch(wrist.head_local, forward, up, wrist_lift)
    transforms = {wrist.name: hand}
    turns = {}
    for digit, bones in digits.items():
        for step, bone in enumerate(bones):
            direction = (bones[step + 1].head_local - bone.head_local
                         if step + 1 < len(bones) else bone.tail_local - bone.head_local)
            if digit == "thumb":
                if step == 0:
                    down = hand.to_3x3().transposed() @ -up
                    turns[bone.name] = _pitch(bone.head_local, direction, down, thumb_lower)
            else:
                angle = _FLEXION[digit][min(step, 2)] * strength
                turns[bone.name] = _pitch(bone.head_local, direction, normal, angle)
    for bone in wrist.children_recursive:
        base = transforms[bone.parent.name]
        turn = turns.get(bone.name)
        transforms[bone.name] = base @ turn if turn is not None else base
    return transforms

def _edit_arm(context, arm, apply):
    active = context.view_layer.objects.active
    selected = tuple(context.selected_objects)
    hidden = arm.hide_get()
    arm.hide_set(False)
    for obj in selected:
        obj.select_set(False)
    arm.select_set(True)
    context.view_layer.objects.active = arm
    try:
        bpy.ops.object.mode_set(mode="EDIT")
        return apply(arm.data.edit_bones)
    finally:
        if arm.mode == "EDIT":
            bpy.ops.object.mode_set(mode="OBJECT")
        arm.select_set(False)
        for obj in selected:
            obj.select_set(True)
        context.view_layer.objects.active = active
        arm.hide_set(hidden)

def _bake_rest_rotations(context, mmd, transforms, axes=None):
    meshes = _linked_meshes(context, mmd)
    if mmd.library or mmd.data.library or mmd.data.users != 1:
        raise ValueError("MMD 骨架须为本地单用户")
    context.view_layer.update()
    arm_inverse = mmd.matrix_world.inverted()
    plans = []
    for obj in meshes:
        deform_groups = {g.index for g in obj.vertex_groups
                         if mmd.data.bones.get(g.name) and mmd.data.bones[g.name].use_deform}
        affected = [g for g in obj.vertex_groups if g.index in deform_groups and g.name in transforms]
        if not affected:
            continue
        to_arm = arm_inverse @ obj.matrix_world
        from_arm = to_arm.inverted()
        by_group = {g.index: from_arm @ transforms[g.name] @ to_arm for g in affected}
        vertices = []
        for vertex in obj.data.vertices:
            hits = [(by_group[g.group], g.weight) for g in vertex.groups
                    if g.group in by_group and g.weight > 0]
            if hits:
                total = sum(g.weight for g in vertex.groups if g.group in deform_groups)
                if total > 0:
                    vertices.append((vertex.index, hits, total))
        if vertices:
            if obj.library or obj.data.library or obj.data.users != 1:
                raise ValueError("请将这个 MMD 网格设为本地单用户：" + obj.name)
            plans.append((obj, vertices))

    def apply(bones):
        connected = [bone for bone in bones if bone.use_connect
                     and (bone.name in transforms or bone.parent.name in transforms)]
        for bone in connected:
            bone.use_connect = False
        for name, transform in transforms.items():
            bone = bones[name]
            head, tail = transform @ bone.head, transform @ bone.tail
            roll = transform.to_3x3() @ bone.z_axis
            direction = axes.get(name) if axes else None
            if direction is not None:

                original = tail - head
                roll = original.rotation_difference(direction) @ roll
                tail = head + direction * original.length
            bone.head, bone.tail = head, tail
            bone.align_roll(roll)
        for bone in connected:
            if (bone.head - bone.parent.tail).length < 1e-6:
                bone.use_connect = True

    _edit_arm(context, mmd, apply)
    for obj, vertices in plans:
        keys = obj.data.shape_keys
        positions = [block.data for block in keys.key_blocks] if keys else [obj.data.vertices]
        for key in positions:
            for index, influences, total in vertices:
                point = key[index].co.copy()
                delta = sum(((matrix @ point - point) * weight for matrix, weight in influences),
                            Vector())
                key[index].co = point + delta / total
        if keys:
            for index, _, _ in vertices:
                obj.data.vertices[index].co = keys.reference_key.data[index].co
        obj.data.update()
    context.view_layer.update()
    return sum(len(v) for _, v in plans)

def apply_t_pose(context, mmd):
    source = mmd_body_bones(mmd)
    joints = {}
    axes = {}
    for slots, sign in (((12, 13, 14, 15), -1), ((16, 17, 18, 19), 1)):
        chain = [source.get(slot) for slot in slots]
        if any(bone is None for bone in chain):
            raise ValueError("需要两侧的 MMD 肩、上臂、肘和手腕骨")
        direction = Vector((sign, 0, 0))
        for joint, child in zip(chain, chain[1:]):
            if joint not in child.parent_recursive or (child.head_local - joint.head_local).length < 1e-6:
                raise ValueError("检查 MMD 手臂的骨骼父子关系和关节位置：" + joint.name)
            joints[joint.name] = child.head_local - joint.head_local
            axes[joint.name] = direction

    if all((joints[name].normalized() - axis).length < 1e-5
           and ((mmd.data.bones[name].tail_local - mmd.data.bones[name].head_local).normalized()
                - axis).length < 1e-5 for name, axis in axes.items()):
        return 0

    transforms = {}
    identity = Matrix.Identity(4)
    for bone in mmd.data.bones:
        base = transforms.get(bone.parent.name) if bone.parent else None
        if bone.name in joints:
            base = base if base is not None else identity
            direction = (base.to_3x3() @ joints[bone.name]).normalized()
            target = axes[bone.name]
            pivot_axis = direction.cross(target)
            if pivot_axis.length > 1e-8:
                turn = Quaternion(pivot_axis, math.atan2(pivot_axis.length, direction.dot(target)))
            else:
                turn = direction.rotation_difference(target)
            transforms[bone.name] = _around_joint(base @ bone.head_local, turn) @ base
        elif base is not None:
            transforms[bone.name] = base
    return _bake_rest_rotations(context, mmd, transforms, axes)

def bake_grip(context, mmd, strength, wrist_lift, thumb_lower):
    if mmd.get("MT_GripBaked"):
        raise ValueError("这个 MMD 骨架已烘焙握持姿势。可撤销或从烘焙前的工程重做")
    source = mmd_body_bones(mmd)
    up = mmd.matrix_world.to_quaternion().inverted() @ _UP
    transforms = {}
    auxiliary = _body_auxiliary_weights(mmd, source)
    for slot in (15, 19):
        wrist = source.get(slot)
        if wrist:
            hand = _finger_transforms(wrist, slot == 19, strength, wrist_lift, thumb_lower, up)
            if not hand:
                continue
            transforms.update(hand)
            hand_rotation = hand[wrist.name].to_quaternion()
            ancestors = {bone.name for bone in wrist.parent_recursive}
            for name, blend in auxiliary.items():
                influence = dict(blend).get(slot, 0.0)
                if influence and name not in ancestors and name not in transforms:
                    turn = Quaternion().slerp(hand_rotation, influence)
                    transforms[name] = _around_joint(wrist.head_local, turn)
    if not transforms:
        raise ValueError("找不到可确定掌面方向的食指、小指和手腕骨")
    vertices = _bake_rest_rotations(context, mmd, transforms)
    mmd["MT_GripBaked"] = True
    return vertices

MMD_FACE_OVERRIDES = "MT_MmdFaceOverrides"
MMD_FOLD_OVERRIDES = "MT_MmdFoldOverrides"
MMD_HEAD_SURFACES = "MT_MmdHeadSurfaces"
MMD_KEEP_FRINGE = "MT_MmdKeepFringe"

_AUXILIARY_ARM = (
    (r"(?:腕(?:自動)?[捩捻]り?|(?:z ?)?(?:upper ?)?arm ?twist)\d*", 13, None, 0.0),
    (r"(?:手(?:自動)?[捩捻]り?|(?:z ?)?(?:hand|forearm|lower ?arm) ?twist)\d*", 14, None, 0.0),
    (r"(?:手首補助|wrist ?helper)\d*", 14, 15, 0.5),
    (r"(?:ひじ補助|elbow ?helper)\d*", 13, 14, 0.5),
    (r"(?:ひざ補助|knee ?helper)\d*", 2, 3, 0.5),
)

_LIMB_DRIVERS = (
    (r"(?:c )?(?:upper )?arm (?:stretch|twist offset)\d*", 13),
    (r"(?:c )?(?:forearm|lower arm) (?:stretch|twist offset)\d*", 14),
    (r"(?:c )?(?:thumb|index|middle|ring|little|pinky|pinkie)\d* base", 15),
    (r"(?:c )?thigh (?:stretch|twist(?: offset)?)\d*", 2),
    (r"(?:c )?(?:leg|lower leg|calf|shin) (?:stretch|twist(?: offset)?)\d*", 3),
)
_TRUNK_DRIVERS = (
    (r"duzi|vag|vagina(?:[ .](?:bone[ .])?\d+)?(?:[.][lr])?|anus[ .]control", (1,)),
    (r"spine(?:[ .]\d+)(?:[ .]x)?|上半身[3-9]\d*|(?:chest|spine) helper", (8, 9)),
    (r"首(?:部)?補助|neck (?:helper|aux)", (10,)),
    (r"頭(?:部)?(?:補助|辅助|輔助)|head(?: (?:helper|aux|deform|driver)|[.]x)", (11,)),
)

def _body_auxiliary_weights(mmd, source):
    from .MTframework_MMD import _SWAP_INDEX

    side_slots = {}
    for slot in (15, 19):
        wrist = source.get(slot)
        if wrist:
            key = _name_key(unicodedata.normalize("NFKC", wrist.name))
            side = re.search(r"(?:^right |[.]r$)|(?:^left |[.]l$)", key)
            if side:
                side_slots["r" if side[0].startswith("r") or side[0].endswith(".r") else "l"] = slot
    fixed = {bone.name: slot for slot, bone in source.items()}
    weights = {}
    for bone in mmd.data.bones:
        name = unicodedata.normalize("NFKC", bone.name).casefold()
        name = re.sub(r"^(?:_?(?:dummy|shadow)[._ -]+)+", "", name)
        name = re.sub(r"\.\d{3}$", "", name)
        key = _name_key(name)
        key = re.sub(r"^(left|right)[ .-]+(.+)$", lambda m: m[2] + "." + m[1][0], key)
        if bone.name in fixed:
            continue
        ancestor = next((fixed[parent.name] for parent in bone.parent_recursive
                         if parent.name in fixed), None)
        if any(ancestor in slots and re.fullmatch(pattern, key)
               for pattern, slots in _TRUNK_DRIVERS):
            weights[bone.name] = ((ancestor, 1.0),)
            continue
        palm = re.fullmatch(r"(?:def[- .])?palm(?:[. -][0-9]+)?[.]([lr])(?:[.][0-9]+)?", key)
        if palm:
            slot = side_slots.get(palm[1])
            if slot is not None and source[slot] in bone.parent_recursive:
                weights[bone.name] = ((slot, 1.0),)
            continue
        match = re.fullmatch(r"(.+)[.]([lr])", key)
        if not match or match[2] not in side_slots:
            continue
        left = side_slots[match[2]] == 19
        driver = re.sub(r"^def[- .]", "", match[1])
        for pattern, slot in _LIMB_DRIVERS:
            slot = _SWAP_INDEX[slot] if left else slot
            if ancestor == slot and re.fullmatch(pattern, driver):
                weights[bone.name] = ((slot, 1.0),)
                break
        for pattern, a, b, factor in _AUXILIARY_ARM:
            if not re.fullmatch(pattern, re.sub(r"[ .-]+(?=\d+$)", "", match[1])):
                continue
            if left:
                a = _SWAP_INDEX[a]
                b = _SWAP_INDEX[b] if b is not None else None
            if a in source and (b is None or b in source):
                weights[bone.name] = ((a, 1.0),) if b is None else ((a, 1.0-factor), (b, factor))
            break
    return weights

_FACE_PARTS = frozenset(
    "eye eyes eyeball eyelid lid eyelash eyelashes brow eyebrow iris pupil mouth "
    "jaw mandible lip lips tongue tooth teeth cheek nose nostril face facial irissd".split()
)
_FACE_LABELS = frozenset(
    "l r c left right both upper lower top bottom in out inner outer front back "
    "head j bip adj bone root ctrl control rig end tip corner lim ik parent dummy shadow "
    "joint rt lf md ot up dn line a b ctr skn above below def c m target aim twist offset "
    "white sclera helper aux driver return track".split()
)
_FACE_CJK = re.compile(
    r"(?:左右|左|右|両|双|雙|上|下|内|內|外|前|後|后|中|額|眉|面|顔|颜|脸|臉|控制|表情)*"
    r"(?:目|目玉|眼|眼球|眼睛|眼皮|眼睑|眼瞼|睑|瞼|まぶた|瞳|瞳孔|虹彩|虹膜|眼角|目光|"
    r"眉|眉毛|まゆ|睫毛|まつげ|口|嘴|嘴角|嘴唇|唇|舌|舌头|舌頭|歯|牙齿|牙齒|"
    r"顎|颚|颌|顎骨|下巴|頬|颊|鼻|鼻子|鼻孔)"
    r"(?:先|親|戻|端|骨|控制|关节|上|下|内|內|外|中)*"
)

def face_bone_name(name):
    name = unicodedata.normalize("NFKC", name)
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).casefold()
    words = set(re.findall(r"[a-z]+", name))
    cjk = "".join(re.findall(r"[ぁ-ヿ一-龯]+", name))
    if words - (_FACE_PARTS | _FACE_LABELS):
        return False
    return bool(_FACE_CJK.fullmatch(cjk) if cjk else words & _FACE_PARTS)

def motion_bone_region(names):
    text = " ".join(re.sub(r"(?<=[a-z])(?=[A-Z])", " ",
                           unicodedata.normalize("NFKC", name)).casefold()
                    for name in names)
    words = set(re.findall(r"[a-z]+", text))
    if words & {"butt", "buttock", "buttocks", "glute", "glutes", "breast", "bust", "pectoral"} or re.search(r"臀|胸部|乳房", text):
        return "body_soft"
    if (words & {"ponytail", "braid", "sidehair", "backhair"}
            or "hair" in words and words & {"side", "back"}
            or re.search(r"(?<![a-z])hair[_. -]+[sb](?![a-z])", text)
            or re.search(r"侧发|側髪|侧髪|側髮|后发|後ろ?髪|馬尾|马尾|(?:^|\s)[侧側][_.\d]", text)):
        return "hair"
    if (words & {"ear", "ears", "earring", "earrings", "earphone", "headphone", "headphones"}
            or re.search(r"耳先|耳机|耳機|耳饰|耳飾|(?:^|\s)耳(?:[_.\d ]|$)", text)):
        return "ribbon"
    if words & {"tail", "ribbon", "tassel", "skirt", "cape", "cloak"} or re.search(r"尾巴|裙[摆擺]|丝带|絲帶|披風|披风|流苏", text):
        if words & {"tail"} or "尾巴" in text:
            return "tail"
        return "cloth" if words & {"skirt", "cape", "cloak"} or re.search(r"裙[摆擺]|披風|披风", text) else "ribbon"
    return None

def bone_aliases(pb):
    meta = getattr(pb, "mmd_bone", None)
    return pb.name, getattr(meta, "name_j", ""), getattr(meta, "name_e", "")

def front_hair_bone_name(name):
    name = unicodedata.normalize("NFKC", name or "")
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).casefold()
    words = set(re.findall(r"[a-z]+", name))
    if (motion_bone_region((name,))
            or words & {"clip", "pin", "accessory", "ornament", "tie", "side", "back"}):
        return False
    if re.search(r"前[发髪髮]|刘海|瀏海|額髪", name):
        return True
    if words & {"bang", "bangs", "fringe", "forelock"}:
        return True
    return "hair" in words and bool(words & {"front", "f"})

def front_hair_bones(mmd, head):
    if head is None:
        return set()
    result = set()
    for pb in mmd.pose.bones:
        names = bone_aliases(pb)
        if (head in pb.bone.parent_recursive and not motion_bone_region(names)
                and any(map(front_hair_bone_name, names))):
            result.add(pb.name)
    return result

def head_surface_bones(meshes, mmd, head, *, fringe_only=False):
    if head is None:
        return set()
    import numpy as np

    candidates = {pb.name for pb in mmd.pose.bones if head in pb.bone.parent_recursive}
    candidates.update(pb.name for pb in mmd.pose.bones
                      if pb.bone != head and pb.bone not in head.parent_recursive
                      and face_bone_name(pb.name))
    on_head, elsewhere = set(), set()
    for obj in meshes:
        flags = []
        for slot in obj.material_slots:
            mat = slot.material
            names = ((mat.name, getattr(getattr(mat, "mmd_material", None), "name_j", ""))
                     if mat else ())
            facial = any(
                re.fullmatch(r"(?:eye(?: whites?| sclera)?|eyes|iris|pupil|sclera|mouth|lips?|tongue|teeth|oral)(?: [lr])?",
                             re.sub(r"[._ -]+", " ", re.sub(r"\.\d{3}$", "", name.casefold())))
                or re.fullmatch(r"(?:左|右|両|双)?(?:目|眼球|眼白|眼睛|白目|瞳|瞳孔|虹彩|虹膜|口|嘴|口舌|口腔|舌|歯|牙齿)", name)
                for name in names)
            fringe = any(map(front_hair_bone_name, names))
            flags.append(1 if fringe or (facial and not fringe_only) else 2)
        groups = {g.index: g.name for g in obj.vertex_groups if g.name in candidates}
        if not groups:
            continue
        if 1 in flags:
            mesh = obj.data
            counts = np.empty(len(mesh.polygons), dtype=np.int32)
            slots = np.empty_like(counts)
            vertices = np.empty(len(mesh.loops), dtype=np.int32)
            mesh.polygons.foreach_get("loop_total", counts)
            mesh.polygons.foreach_get("material_index", slots)
            mesh.loops.foreach_get("vertex_index", vertices)
            vertex_roles = np.zeros(len(mesh.vertices), dtype=np.uint8)
            face_roles = np.asarray([*flags, 2], dtype=np.uint8)[np.minimum(slots, len(flags))]
            np.bitwise_or.at(vertex_roles, vertices, np.repeat(face_roles, counts))
        else:
            vertex_roles = [2] * len(obj.data.vertices)
        for v, role in zip(obj.data.vertices, vertex_roles):
            for group in v.groups:
                name = groups.get(group.group)
                if name is not None and group.weight > 1e-6:
                    if role & 1:
                        on_head.add(name)
                    if role & 2:
                        elsewhere.add(name)
    return {name for name in on_head - elsewhere
            if not motion_bone_region(bone_aliases(mmd.pose.bones[name]))}

def prepare_head_surfaces(mt, mmd, source, meshes):
    names = head_surface_bones(meshes, mmd, source.get(11))
    names.difference_update(bone.name for bone in source.values())
    names.difference_update(mt.get(MMD_KEEP_FRINGE, {}).keys())
    mt[MMD_HEAD_SURFACES] = dict.fromkeys(sorted(names), 1)

def explicit_head_folds(mt):
    result = set()
    for key in (MMD_FACE_OVERRIDES, MMD_HEAD_SURFACES):
        names = mt.get(key, ())
        result.update(names.keys() if hasattr(names, "keys") else names)
    return result

def mmd_bone_folds(mmd, body, explicit=(), overrides=None, *, keep_fringe=()):
    fixed = {bone.name for bone in body.values()}
    explicit = set(explicit.keys() if hasattr(explicit, "keys") else explicit)
    invalid = (explicit - set(mmd.data.bones.keys())) | (explicit & fixed)
    if invalid:
        raise ValueError("无效的面部源骨名：" + "、".join(sorted(invalid)))
    head = body.get(11)
    if explicit and head is None:
        raise ValueError("请确认 MMD 头骨后再指定面部骨")
    if explicit and any(bone.name in explicit for bone in head.parent_recursive):
        raise ValueError("头骨的父级不能作为面部骨归并")
    mobile = {pb.name for pb in mmd.pose.bones if motion_bone_region(bone_aliases(pb))}
    keep_fringe = set(keep_fringe.keys() if hasattr(keep_fringe, "keys") else keep_fringe)
    face = front_hair_bones(mmd, head) - fixed - keep_fringe
    auxiliary = set()
    body_helpers = _body_auxiliary_weights(mmd, body)
    for pb in mmd.pose.bones:
        if pb.name in fixed or pb.parent is None:
            continue
        names = bone_aliases(pb)
        if (pb.name not in mobile and head is not None and head in pb.bone.parent_recursive
                and any(map(face_bone_name, names))):
            face.add(pb.name)
        name = unicodedata.normalize("NFKC", pb.name)
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).casefold()
        if pb.name not in body_helpers and (
                not pb.bone.use_deform or getattr(pb, "is_mmd_shadow_bone", False)
                or name.startswith(("_dummy_", "_shadow_"))
                or re.search(r"(?<![a-z])ik(?![a-z])", name)):
            auxiliary.add(pb.name)

    for bone in mmd.data.bones:
        if bone.name in fixed or bone.name in mobile:
            continue
        for parent in bone.parent_recursive:
            if parent.name in mobile or parent.name in fixed:
                break
            if parent.name in face:
                face.add(bone.name)
                break
    face.update(explicit)
    face.difference_update(keep_fringe)
    folds = {name: head.name for name in face}
    for name in auxiliary - face:
        parent = mmd.data.bones[name].parent
        while parent and parent.name in auxiliary and parent.name not in face:
            parent = parent.parent
        if parent is not None:
            folds[name] = folds.get(parent.name, parent.name)
    overrides = dict((overrides or {}).items())
    for name, target in overrides.items():
        if (name in fixed or name not in mmd.data.bones or target not in mmd.data.bones
                or name == target or mmd.data.bones[name] in mmd.data.bones[target].parent_recursive):
            raise ValueError(f"无效的骨骼归并：{name} → {target}")
    folds.update(overrides)
    for name in folds:
        target = folds[name]
        seen = {name}
        while target in folds:
            if target in seen:
                raise ValueError(f"骨骼归并计划存在循环：{name}")
            seen.add(target)
            target = folds[target]
        folds[name] = target
    return folds

def mmd_weight_targets(mt, mmd, source, target, swap_lr):
    slots = _weight_slots(mmd, source, swap_lr)
    resolved = {name: target[slot].name for name, slot in slots.items() if slot in target}
    previous = mt.get(MMD_BONE_SOURCE)
    if previous not in (None, mmd):
        return resolved
    resolved.update({src: dest for src, dest in dict(mt.get(MMD_BONE_MAP, {})).items()
                     if dest in mt.data.bones})
    for name, weights in _body_auxiliary_weights(mmd, source).items():
        slot = max(weights, key=lambda row: row[1])[0]
        if slot in target:
            resolved[name] = target[slot].name
    folds = mmd_bone_folds(mmd, source, explicit_head_folds(mt),
                           mt.get(MMD_FOLD_OVERRIDES), keep_fringe=mt.get(MMD_KEEP_FRINGE, ()))
    for name, parent in folds.items():
        if parent in resolved:
            resolved[name] = resolved[parent]
    return resolved

def mmd_skin_targets(mt, mmd, source, target, swap_lr):
    resolved = {name: ((dest, 1.0),) for name, dest in
                mmd_weight_targets(mt, mmd, source, target, swap_lr).items()}
    overrides = mt.get(MMD_FOLD_OVERRIDES, {})
    previous = mt.get(MMD_BONE_SOURCE)
    if previous in (None, mmd):
        for name, weights in _body_auxiliary_weights(mmd, source).items():
            if name not in overrides and all(slot in target for slot, _ in weights):
                resolved[name] = tuple((target[slot].name, weight) for slot, weight in weights)
    return resolved

def migrate_bones(context, mt, mmd, pelvis_name, swap_lr, *, target=None, roots=None):
    if mt.library or mt.data.library or mt.data.users != 1:
        raise ValueError("MT 骨架须为本地单用户")
    source = mmd_body_bones(mmd, pelvis_name, swap_lr)
    if target is None:
        target = mt_body_bones(mt)
    aligned_pelvis(mt, mmd, target, source)
    body_names = {bone.name: target[slot].name for slot, bone in source.items() if slot in target}
    previous = mt.get(MMD_BONE_SOURCE)
    if previous is not None and previous != mmd:
        raise ValueError("这副 MT 骨架已登记另一副 MMD 骨架的迁移关系")
    body_slots = _weight_slots(mmd, source, swap_lr)
    for bone in mmd.data.bones:
        if bone.name not in body_names and mmd_name_to_mhgu_bone(bone.name):
            slot = body_slots.get(bone.name)
            if slot in target:
                body_names[bone.name] = target[slot].name
    meshes = _linked_meshes(context, mmd)
    selected = [obj for obj in meshes if obj.select_get()] or meshes
    prepare_head_surfaces(mt, mmd, source, selected)
    folds = mmd_bone_folds(mmd, source, explicit_head_folds(mt),
                           mt.get(MMD_FOLD_OVERRIDES), keep_fringe=mt.get(MMD_KEEP_FRINGE, ()))
    drivers = _body_auxiliary_weights(mmd, source)
    for name, weights in drivers.items():
        slot = max(weights, key=lambda row: row[1])[0]
        if slot in target and name not in folds:
            body_names[name] = target[slot].name
    old_map = dict(mt.get(MMD_BONE_MAP, {}))
    registered = set(dict(mt.get("MT_PhysIdMap", {})).values())
    stale = sorted(name for name, dest in old_map.items()
                   if dest in registered and (name in drivers or folds.get(name) in body_names))
    if stale:
        raise ValueError("工程已有应归身体或头骨的骨被登记为 CTC：" + "、".join(stale[:12])
                         + "。请从源 MMD 工程与 body.arc 重建，避免留下旧物理节点。")
    mapped = {src: dest for src, dest in old_map.items()
              if dest in mt.data.bones and src not in folds}

    root_parents = {}
    scoped_names = None
    if roots is not None:
        roots = set(roots)
        valid = mmd.data.bones
        excluded = {name for name in roots if name not in valid or name in body_names or name in folds
                    or not valid[name].use_deform or is_finger_name(name)}
        if excluded:
            raise ValueError("这些链根不属于可动配件：" + "、".join(sorted(excluded)))
        for name in roots:
            parents = [b.name for b in valid[name].parent_recursive]
            if roots.intersection(parents):
                raise ValueError("所选链根有嵌套，请为每支只保留最上层链根：" + name)
            anchor = next((owner for candidate in parents if (owner := folds.get(candidate, candidate))
                           in body_names or owner in mapped), None)
            if anchor is None:
                raise ValueError("链根找不到原生身体挂点：" + name)
            root_parents[name] = anchor
        scoped_names = {bone.name for bone in valid if bone.name in roots or
                        any(parent.name in roots for parent in bone.parent_recursive)}

    def parent_name(bone):
        if bone.name in root_parents:
            return root_parents[bone.name]
        parent = bone.parent
        return folds.get(parent.name, parent.name) if parent else None
    weighted = set()
    for obj in selected:
        groups = {g.index: g.name for g in obj.vertex_groups}
        weighted.update(groups[g.group] for v in obj.data.vertices for g in v.groups
                        if g.weight > 1e-6)
    wanted = set()
    disconnected = {}
    for name in sorted(weighted):
        bone = mmd.data.bones.get(folds.get(name, name))
        if bone is None or not bone.use_deform or _digit(bone) or is_finger_name(bone.name):
            continue
        if scoped_names is not None and bone.name not in scoped_names:
            continue
        path = []
        while bone and bone.name not in body_names and bone.name not in mapped:
            if bone.name in path:
                raise ValueError(f"归并后的父子链存在循环：{name}")
            path.append(bone.name)
            bone = mmd.data.bones.get(parent_name(bone) or '')
        if bone is not None and not is_finger_name(bone.name):
            wanted.update(path)
        elif path:
            disconnected[name] = path[-1]
    if disconnected:
        detail = '、'.join(f'{name}（链顶 {root}）' for name, root in
                           list(disconnected.items())[:10])
        extra = f'等 {len(disconnected)} 根' if len(disconnected) > 10 else ''
        raise ValueError(f'有权重的骨骼没有连接到可识别的身体骨：{detail}{extra}。'
                         '请把链顶挂到实际带动它的身体骨，或将刚性部件并入对应骨后重试。')
    if roots is not None and (missing := roots - wanted - mapped.keys()):
        raise ValueError("这些链没有可导出的有效权重：" + "、".join(sorted(missing)))
    basis = mt.matrix_world.inverted() @ mmd.matrix_world
    records = [(bone.name, parent_name(bone), basis @ bone.head_local,
                basis @ bone.tail_local, basis.to_3x3() @ bone.matrix_local.col[2].xyz)
               for bone in mmd.data.bones if bone.name in wanted]

    def copy(bones):
        destinations = {**body_names, **mapped}
        for name, parent, head, tail, roll in records:
            if parent not in destinations:
                raise ValueError("找不到迁移骨的父骨：" + parent)
            bone = bones.new(name)
            bone.head, bone.tail = head, tail
            bone.align_roll(roll)
            bone.parent = bones[destinations[parent]]
            bone.use_connect = (bone.head - bone.parent.tail).length < 1e-6
            destinations[name] = mapped[name] = bone.name

    if records:
        _edit_arm(context, mt, copy)
    destinations = {**body_names, **mapped}
    mapped.update({name: destinations[owner] for name, owner in folds.items()
                   if owner in destinations})
    mt[MMD_BONE_MAP] = mapped
    mt[MMD_BONE_SOURCE] = mmd
    context.view_layer.update()
    return len(records), len(weighted & (folds.keys() | drivers.keys()))
