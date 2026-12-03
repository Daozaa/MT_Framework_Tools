from collections import defaultdict
from pathlib import Path
import struct

from .MTframework_MHGU_atlas_bind import BASE_COLOR_SAMPLER, TEX_MAGIC
from .MTframework_MHGU_verify import MRL_MAT_SZ, MRL_TEX_SZ, MRL_VER, _mat_hash, _read_mod_mat_names, _tex_key

_BLEND_STATES = {0x23BAF188, 0xD3B1D18E}

def base_colors(mod, mrl):
    if len(mrl) < 28:
        raise ValueError('MRL 文件头不完整')
    version, materials, textures, _, tex_start, mat_start = struct.unpack_from('<6I', mrl, 4)
    mat_end = mat_start + MRL_MAT_SZ * materials
    if version != MRL_VER or not 28 <= tex_start <= tex_start + textures * MRL_TEX_SZ <= mat_start <= mat_end <= len(mrl):
        raise ValueError('MRL 贴图表或材质表越界')
    paths = [mrl[offset+12:offset+MRL_TEX_SZ].split(b'\0', 1)[0].decode('utf-8', 'replace')
             for offset in range(tex_start, tex_start + textures * MRL_TEX_SZ, MRL_TEX_SZ)]
    table = defaultdict(list)
    for offset in range(mat_start, mat_end, MRL_MAT_SZ):
        _, name_hash, size, blend = struct.unpack_from('<4I', mrl, offset)
        count = struct.unpack_from('<I', mrl, offset + 24)[0] & 0xFFF
        start, = struct.unpack_from('<I', mrl, offset + 52)
        if not mat_end <= start <= start + count * 12 <= start + size <= len(mrl):
            continue
        slots = []
        for cmd in range(start, start + count * 12, 12):
            kind, slot, sampler = struct.unpack_from('<3I', mrl, cmd)
            if kind & 15 == 3 and sampler & 0xFFF == BASE_COLOR_SAMPLER:
                slots.append(slot)
        binding = paths[slots[0] - 1] if len(slots) == 1 and 1 <= slots[0] <= textures else None
        table[name_hash].append((binding, blend))
    result = {}
    for index, name in enumerate(_read_mod_mat_names(mod)):
        matches = table[_mat_hash(name)]
        if len(matches) == 1 and matches[0][0]:
            result[index] = name, *matches[0]
    return result

def bind_arc_preview(entries, meshes, arc_path):
    import bpy
    from .MTframework_MHGU_tex import decode_mip, parse_tex, rgba_to_image
    from .MTframework_MHGU_ui import parse_mesh_name

    model = next(entry for entry in entries if entry['body'].startswith(b'MOD\0'))
    mrls = [entry for entry in entries if entry['body'].startswith(b'MRL\0')]
    if not mrls:
        return 0, []
    key = _tex_key(model['name'])
    directory = key.rpartition('/')[0]
    mrls = ([entry for entry in mrls if _tex_key(entry['name']) == key]
            or [entry for entry in mrls if _tex_key(entry['name']).rpartition('/')[0] == directory] or mrls)
    if len(mrls) != 1:
        return 0, ['没有唯一的 MRL 对应当前模型']
    bindings = base_colors(model['body'], mrls[0]['body'])
    textures = defaultdict(list)
    for entry in entries:
        if entry['body'].startswith(TEX_MAGIC):
            textures[_tex_key(entry['name'])].append(entry['body'])
    native = next((parent for parent in Path(arc_path).resolve().parents
                   if parent.name.lower() == 'nativenx'), None)
    images, materials = {}, {}
    missing = set()
    count = 0
    for mesh in meshes:
        info = parse_mesh_name(mesh.name)
        if info is None or not mesh.data.uv_layers:
            continue
        slot = int(info['matid'])
        if slot not in bindings:
            continue
        name, path, blend = bindings[slot]
        key = _tex_key(path)
        if key not in images:
            matches = textures.get(key, [])
            if not matches and '/' not in key:
                matches = [body for entry_path, members in textures.items()
                           if entry_path.rsplit('/', 1)[-1] == key for body in members]
            try:
                if not matches and native and all(x not in ('', '..') and ':' not in x for x in key.split('/')):
                    loose = native.joinpath(*(key + '.tex').split('/'))
                    if loose.is_file():
                        matches = [loose.read_bytes()]
                if len(matches) != 1:
                    raise ValueError('找不到唯一 TEX')
                data = decode_mip(parse_tex(matches[0]))
                image = rgba_to_image(data, key.rsplit('/', 1)[-1] + '.tex', 'sRGB')
                image.pack()
                images[key] = image
            except (ValueError, KeyError, RuntimeError, struct.error, OSError) as exc:
                images[key] = None
                missing.add(f'{path}（{exc}）')
        image = images[key]
        if image is None:
            continue
        if slot not in materials:
            display = bpy.data.materials.new(name)
            display.use_nodes = True
            tree = display.node_tree
            bsdf = next(node for node in tree.nodes if node.type == 'BSDF_PRINCIPLED')
            texture = tree.nodes.new('ShaderNodeTexImage')
            texture.image = image
            texture.location = (-290, 190)
            tree.links.new(texture.outputs['Color'], bsdf.inputs['Base Color'])
            tree.nodes.active = texture
            if blend in _BLEND_STATES:
                tree.links.new(texture.outputs['Alpha'], bsdf.inputs['Alpha'])
                if hasattr(display, 'surface_render_method'):
                    display.surface_render_method = 'DITHERED'
                else:
                    display.blend_method = 'BLEND'
            materials[slot] = display
        mesh.data.materials.append(materials[slot])
        count += 1
    return count, sorted(missing)
