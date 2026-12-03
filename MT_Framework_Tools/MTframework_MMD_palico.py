from pathlib import Path
from fnmatch import fnmatchcase
import re
import struct
from tempfile import TemporaryDirectory

from .MTframework_MHGU_phys import arc_entries

def palico_archive(path, part):
    entries = arc_entries(Path(path).read_bytes())
    models = [entry for entry in entries if entry["body"].startswith(b"MOD\0")]
    stem = {"b": "body", "h": "helm"}[part]
    match = re.fullmatch(rf"otomo\\mod\\ot(\d{{3}})\\o_{stem}\1", models[0]["name"],
                         re.IGNORECASE) if len(models) == 1 else None
    if not match:
        raise ValueError(f'需要一份原生随从猫 {part}.arc：{path}')
    return match[1], entries, models[0]

_BODY_IDS = {
    1: 0, 8: 1, 9: 1, 10: 3, 11: 3,
    12: 7, 13: 7, 14: 8, 15: 9, 16: 4, 17: 4, 18: 5, 19: 6,
    2: 12, 3: 13, 4: 13, 5: 10, 6: 11, 7: 11,
}

_JOINTS = {0: 1, 1: 9, 3: 11, 4: 17, 5: 18, 6: 19, 7: 13, 8: 14, 9: 15,
           10: 5, 11: 6, 12: 2, 13: 3}
_LINKS = ((1, 3), (4, 5), (5, 6), (7, 8), (8, 9), (10, 11), (12, 13))

def palico_bones(context, arm):
    from .MTframework_MHGU import get_armature_bone_name_map
    from .MTframework_MHGU_bones import read_bone_section
    from .MTframework_MHGU_tpl import sync

    palico_archive(context.scene.get("MT_ArcPath", ""), "b")
    path = sync(context) or context.scene.get("MT_LastImportPath", "")
    if not path:
        raise ValueError("请先导入随从猫 b.arc")
    model = Path(path).read_bytes()
    count = struct.unpack_from("<H", model, 6)[0]
    start = struct.unpack_from("<I", model, 36)[0]
    records = read_bone_section(model, start, count)["infos"]
    result = {records[index]["ID"]: arm.data.bones[name]
              for name, index in get_armature_bone_name_map(arm).items()
              if 0 <= index < count and name in arm.data.bones}
    if not set(range(14)).issubset(result):
        raise ValueError("找不到随从猫原生 0–13 骨 ID，请从 b.arc 重新导入骨架")
    return result

def align_palico(context, mt, mmd, meshes, pelvis_name="", swap_lr=False):
    from mathutils import Matrix
    from .MTframework_MHGU import get_object_center_offset
    from .MTframework_MMD_body import _ground_z, _weight_slots, apply_body_alignment, mmd_body_bones

    context.view_layer.update()
    target = palico_bones(context, mt)
    source = mmd_body_bones(mmd, pelvis_name, swap_lr)
    missing = sorted((set(_JOINTS.values()) | {4, 7}) - source.keys())
    if missing:
        raise ValueError(f"随从猫映射缺少 MMD 身体骨位：{missing}")
    if not meshes or mt.data.users != 1 or mt.library or mt.data.library or mmd.library:
        raise ValueError("需要本地猫骨架和带蒙皮的 MMD 网格")
    root = mt.matrix_world @ target[0].head_local
    pelvis = mmd.matrix_world @ source[1].head_local
    sole = _ground_z(meshes, _weight_slots(mmd, source, swap_lr))
    ground = get_object_center_offset(mt, context.scene).z
    if pelvis.z - sole <= 1e-6 or root.z - ground <= 1e-6:
        raise ValueError("请核对模型朝向、盆骨和实际鞋底")
    scale = (root.z - ground) / (pelvis.z - sole)
    transform = Matrix.Translation(root) @ Matrix.Scale(scale, 4) @ Matrix.Translation(-pelvis)
    basis = mt.matrix_world.inverted() @ transform @ mmd.matrix_world
    desired = {target[jid].name: basis @ source[role].head_local
               for jid, role in _JOINTS.items() if jid != 0}
    links = {target[parent].name: target[child].name for parent, child in _LINKS
             if target[child].parent == target[parent]}
    apply_body_alignment(context, mt, mmd, meshes, transform, desired, links)
    return scale, root

def bind_palico(context, mt, mmd, meshes, pelvis_name="", swap_lr=False):
    from .MTframework_MMD_body import aligned_pelvis, mmd_body_bones, transfer_mesh_weights
    from .MTframework_MMD_rig import MMD_BONE_MAP, mmd_skin_targets, prepare_head_surfaces

    native = palico_bones(context, mt)
    mapping = {role: native[jid] for role, jid in _BODY_IDS.items()}
    source = mmd_body_bones(mmd, pelvis_name, swap_lr)
    aligned_pelvis(mt, mmd, mapping, source)
    prepare_head_surfaces(mt, mmd, source, meshes)
    remap = mmd_skin_targets(mt, mmd, source, mapping, swap_lr)
    tail = {bone for bone in mmd.data.bones
            if re.fullmatch(r'(?:tail|尻尾|しっぽ|尾巴|尾)(?:[ _.-]*\d+)?', bone.name, re.IGNORECASE)}
    migrated = mt.get(MMD_BONE_MAP, {})
    physical_names = set(dict(mt.get("MT_PhysIdMap", {})).values())
    for bone in mmd.data.bones:
        if (bone in tail or tail.intersection(bone.parent_recursive)) and (
                migrated.get(bone.name) not in physical_names):
            remap[bone.name] = ((native[2].name, 1.0),)
    transfer_mesh_weights(context, mt, mmd, meshes, remap, None)

def migrate_palico_physics(context, mt, mmd, patterns, pelvis_name="", swap_lr=False):
    from .MTframework_MMD_rig import migrate_bones

    native = palico_bones(context, mt)
    roots = set()
    for pattern in patterns:
        matches = set()
        for item in mmd.pose.bones:
            meta = getattr(item, "mmd_bone", None)
            aliases = item.name, getattr(meta, "name_j", ""), getattr(meta, "name_e", "")
            if any(name and fnmatchcase(name, pattern) for name in aliases):
                matches.add(item.name)
        if not matches:
            raise ValueError(f"找不到指定的物理链根：{pattern}")
        roots.update(matches)
    if not roots:
        raise ValueError("请输入实际需要物理的链根，可用逗号或换行分隔")
    mapping = {role: native[jid] for role, jid in _BODY_IDS.items()}
    return migrate_bones(context, mt, mmd, pelvis_name, swap_lr, target=mapping, roots=roots)

def blank_palico_head(context, source, output):
    from .MTframework_MHGU_atlas_bind import _replace_body
    from .MTframework_MHGU_export import export_mod_file
    from .MTframework_MHGU_helmd import CAT_PRESETS, write_disp
    from .MTframework_MHGU_phys import arc_build, find_entry
    from .MTframework_MHGU_verify import write_arc_verified

    _, entries, model = palico_archive(source, "h")
    xfs = find_entry(entries, b"XFS\0")
    if xfs is None or any(obj.type == "MESH" for obj in context.selected_objects):
        raise ValueError("藏原版猫头需要含 XFS 的 h.arc，并取消选择全部网格")
    with TemporaryDirectory(prefix="mt_cat_head_") as folder:
        template = Path(folder) / "head.mod"
        template.write_bytes(model["body"])
        path = export_mod_file(str(Path(folder) / "empty.mod"), template_path=str(template),
                               preserve_template_bones=True)
        if not path:
            raise ValueError("随从猫空头 MOD 导出失败")
        _replace_body(model, Path(path).read_bytes())
    _, disp0, disp1 = CAT_PRESETS["cat_hide2"]
    _replace_body(xfs, write_disp(xfs["body"], disp0, disp1)[0])
    data = arc_build([entry for entry in entries if entry["body"][:4] not in {b"CTC\0", b"CCL\0"}])
    write_arc_verified(str(output), data)
