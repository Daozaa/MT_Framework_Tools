from __future__ import annotations

import struct

import numpy as np

try:
    import bpy
except Exception:
    bpy = None

MAGIC = 0x00584554
VERSION_MHGU = 160

FORMATS = {
    0x07: ("RGBA8", 1, 1, 4),
    0x13: ("DXT1", 4, 4, 8),
    0x17: ("DXT5", 4, 4, 16),
    0x19: ("ATI1", 4, 4, 8),
    0x1F: ("ATI2", 4, 4, 16),
}

CONST_UNK1 = 8
CONST_UNUSED = 0
CONST_ALPHA_FLAGS = 2
CONST_UNK2 = 1
CONST_UNK3 = 1

GOB_PATTERNS = {16: "rcrrc", 8: "crcrrc", 4: "ccrcrrc"}

class TexInfo(object):

    def __init__(self):
        self.version = 0
        self.unk1 = CONST_UNK1
        self.unused = CONST_UNUSED
        self.alpha_flags = CONST_ALPHA_FLAGS
        self.unk2 = CONST_UNK2
        self.unk3 = CONST_UNK3
        self.width = 0
        self.height = 0
        self.format_id = 0
        self.mip_count = 0
        self.overall = 0
        self.header_size = 0
        self.mips = []

    @property
    def format_name(self):
        return FORMATS.get(self.format_id, ("?0x%02X" % self.format_id,))[0]

    def __str__(self):
        return ("%dx%d %s mip=%d overall=%d header=%d"
                % (self.width, self.height, self.format_name,
                   self.mip_count, self.overall, self.header_size))

def parse_tex(data):
    if len(data) < 20:
        raise ValueError("文件太小（%d 字节）" % len(data))
    if data[:4] != b"TEX\x00":
        raise ValueError("magic 不是 TEX\\0（实际 %r）" % data[:4])

    v1, v2, v3, overall = struct.unpack_from("<IIII", data, 4)
    info = TexInfo()
    info.version = v1 & 0xFFF
    info.unk1 = (v1 >> 12) & 0xFFF
    info.unused = (v1 >> 24) & 0xF
    info.alpha_flags = (v1 >> 28) & 0xF
    info.mip_count = v2 & 0x3F
    info.width = (v2 >> 6) & 0x1FFF
    info.height = (v2 >> 19) & 0x1FFF
    info.unk2 = v3 & 0xFF
    info.format_id = (v3 >> 8) & 0xFF
    info.unk3 = (v3 >> 16) & 0xFFFF
    info.overall = overall
    info.header_size = 20 + 4 * info.mip_count

    if info.version != VERSION_MHGU:
        raise ValueError("version=%d 不是 MHGU(160)，本工具不支持" % info.version)
    if info.format_id not in FORMATS:
        raise ValueError("未知像素格式 0x%02X" % info.format_id)
    if info.mip_count < 1:
        raise ValueError("mipCount=0")

    offs = list(struct.unpack_from("<%dI" % info.mip_count, data, 20))
    for i, off in enumerate(offs):
        nxt = offs[i + 1] if i + 1 < info.mip_count else info.overall
        size = nxt - off
        if size < 0:
            raise ValueError("mip%d 段大小为负" % i)
        start = info.header_size + off
        if start + size > len(data):
            raise ValueError("mip%d 数据越界（%d+%d > %d）"
                             % (i, start, size, len(data)))
        mw = max(1, info.width >> i)
        mh = max(1, info.height >> i)
        info.mips.append((mw, mh, data[start:start + size]))
    return info

def _pack_tex(width, height, mip_count, fmt_id, offsets, payload,
              unk1, unused, alpha_flags, unk2, unk3):
    v1 = ((VERSION_MHGU & 0xFFF) | ((unk1 & 0xFFF) << 12)
          | ((unused & 0xF) << 24) | ((alpha_flags & 0xF) << 28))
    v2 = ((mip_count & 0x3F) | ((width & 0x1FFF) << 6) | ((height & 0x1FFF) << 19))
    v3 = ((unk2 & 0xFF) | ((fmt_id & 0xFF) << 8) | ((unk3 & 0xFFFF) << 16))
    out = bytearray()
    out += struct.pack("<IIII", MAGIC, v1, v2, v3)
    out += struct.pack("<I", len(payload))
    for o in offsets:
        out += struct.pack("<I", o)
    out += payload
    return bytes(out)

def gob_dims(bytes_per_block):
    if 64 % bytes_per_block:
        raise ValueError("bytes_per_block=%d 无法整除 64" % bytes_per_block)
    return 64 // bytes_per_block, 8

def gob_pattern(bytes_per_block):
    p = GOB_PATTERNS.get(bytes_per_block)
    if p is None:
        raise ValueError("没有 %d 字节/块 的 GOB 位序" % bytes_per_block)
    return p

def _gob_local_index(pattern, iny, inx):
    iny, inx = np.broadcast_arrays(iny, inx)
    local = np.zeros_like(iny)
    ri = ci = 0
    for pos, ch in enumerate(pattern):
        if ch == "r":
            local |= ((iny >> ri) & 1) << pos
            ri += 1
        else:
            local |= ((inx >> ci) & 1) << pos
            ci += 1
    return local

def padded_block_dims(w, h, bw, bh, bpb):
    gw, gh = gob_dims(bpb)
    bx = max(1, (w + bw - 1) // bw)
    by = max(1, (h + bh - 1) // bh)
    bx = (bx + gw - 1) // gw * gw
    by = (by + gh - 1) // gh * gh
    return bx, by

def swizzle_k_for(padded_blocks_y):
    gobs_per_col = max(1, padded_blocks_y // 8)
    k = gobs_per_col.bit_length() - 1
    if (1 << k) != gobs_per_col:
        raise ValueError("GOB 行数 %d 不是 2 的幂（高度不合规）" % gobs_per_col)
    return min(k, 4)

def _gob_index_table(padded_bx, padded_by, bpb, k):
    gw, gh = gob_dims(bpb)
    pattern = gob_pattern(bpb)
    gx_n = padded_bx // gw
    gy_n = padded_by // gh
    if padded_bx % gw or padded_by % gh:
        raise ValueError("块网格 (%d,%d) 未补齐到 GOB(%d,%d)"
                         % (padded_bx, padded_by, gw, gh))
    if (1 << k) > gy_n or gy_n % (1 << k):
        raise ValueError("swizzle k=%d 与 GOB 行数 %d 不匹配" % (k, gy_n))

    bx = np.arange(padded_bx, dtype=np.int32)[None, :]
    by = np.arange(padded_by, dtype=np.int32)[:, None]
    gx = bx // gw
    gy = by // gh
    inx = bx % gw
    iny = by % gh
    gob_seq = (gy >> k) * (gx_n << k) + gx * (1 << k) + (gy & ((1 << k) - 1))
    gob_order = _gob_local_index(pattern, np.arange(gh, dtype=np.int32)[:, None],
                                 np.arange(gw, dtype=np.int32)[None, :])
    idx = gob_seq * (gw * gh) + gob_order[iny, inx]
    n = padded_bx * padded_by
    if idx.max() >= n or idx.min() < 0:
        raise ValueError("GOB 索引越界")
    return idx

def deswizzle_mip(raw, w, h, bw, bh, bpb, k=None, full=False):
    pbx, pby = padded_block_dims(w, h, bw, bh, bpb)
    need = pbx * pby * bpb
    if len(raw) < need:
        raise ValueError("mip 数据不足：需要 %d，实际 %d" % (need, len(raw)))
    if k is None:
        k = swizzle_k_for(pby)
    idx = _gob_index_table(pbx, pby, bpb, k)
    src = np.frombuffer(raw[:need], dtype=np.uint8).reshape(pbx * pby, bpb)
    out = src[idx.reshape(-1)].reshape(pby, pbx, bpb)
    if full:
        return out
    bx = (w + bw - 1) // bw
    by = (h + bh - 1) // bh
    return out[:by, :bx, :]

def swizzle_mip(blocks, w, h, bw, bh, bpb, k=None):
    pbx, pby = padded_block_dims(w, h, bw, bh, bpb)
    if k is None:
        k = swizzle_k_for(pby)
    buf = np.zeros((pby, pbx, bpb), dtype=np.uint8)
    blk = blocks if blocks.dtype == np.uint8 else blocks.astype(np.uint8)
    buf[:blk.shape[0], :blk.shape[1], :] = blk
    idx = _gob_index_table(pbx, pby, bpb, k)
    out = np.empty((pbx * pby, bpb), dtype=np.uint8)
    out[idx.reshape(-1)] = buf.reshape(pbx * pby, bpb)
    return out.tobytes()

def _rgb565_to_rgb(c):
    r = (c >> 11) & 0x1F
    g = (c >> 5) & 0x3F
    b = c & 0x1F
    r = (r << 3) | (r >> 2)
    g = (g << 2) | (g >> 4)
    b = (b << 3) | (b >> 2)
    return np.stack([r, g, b], axis=1).astype(np.int32)

def _unpack_index(bits, n, nbits, count, shift_step=None):
    out = np.zeros((n, count), dtype=np.int32)
    mask = (1 << nbits) - 1
    step = shift_step or nbits
    for p in range(count):
        out[:, p] = (bits >> (step * p)) & mask
    return out

def _bc1_colour_blocks(blocks):
    n = blocks.shape[0]
    c0 = blocks[:, 0].astype(np.uint32) | (blocks[:, 1].astype(np.uint32) << 8)
    c1 = blocks[:, 2].astype(np.uint32) | (blocks[:, 3].astype(np.uint32) << 8)
    p0 = _rgb565_to_rgb(c0)
    p1 = _rgb565_to_rgb(c1)
    gt = c0 > c1
    pal = np.zeros((n, 4, 3), dtype=np.int32)
    pal[:, 0] = p0
    pal[:, 1] = p1
    pal[:, 2] = np.where(gt[:, None], (2 * p0 + p1 + 1) // 3, (p0 + p1) // 2)
    pal[:, 3] = np.where(gt[:, None], (p0 + 2 * p1 + 1) // 3, 0)

    bits = (blocks[:, 4].astype(np.uint32) | (blocks[:, 5].astype(np.uint32) << 8)
            | (blocks[:, 6].astype(np.uint32) << 16)
            | (blocks[:, 7].astype(np.uint32) << 24))
    idx = _unpack_index(bits, n, 2, 16)
    rgba = np.zeros((n, 16, 4), dtype=np.uint8)
    rgba[:, :, :3] = pal[np.arange(n)[:, None], idx].astype(np.uint8)
    transparent = (~gt)[:, None] & (idx == 3)
    rgba[:, :, 3] = np.where(transparent, 0, 255)
    return rgba

def _bc4_channel_blocks(blocks):
    n = blocks.shape[0]
    a0 = blocks[:, 0].astype(np.int32)
    a1 = blocks[:, 1].astype(np.int32)
    bits = np.zeros(n, dtype=np.int64)
    for i in range(6):
        bits |= blocks[:, 2 + i].astype(np.int64) << (8 * i)
    idx = np.zeros((n, 16), dtype=np.int32)
    for p in range(16):
        idx[:, p] = (bits >> (3 * p)) & 7

    gt = a0 > a1
    pal = np.zeros((n, 8), dtype=np.int32)
    pal[:, 0] = a0
    pal[:, 1] = a1
    for i in range(2, 8):
        v8 = ((8 - i) * a0 + (i - 1) * a1 + 3) // 7
        if i <= 5:
            v6 = ((6 - i) * a0 + (i - 1) * a1 + 2) // 5
        else:
            v6 = np.full(n, 0 if i == 6 else 255, dtype=np.int32)
        pal[:, i] = np.where(gt, v8, v6)
    return pal[np.arange(n)[:, None], idx].astype(np.uint8)

def _finish(a, w, h):
    by_n, bx_n, bh, bw, ch = a.shape
    img = a.transpose(0, 2, 1, 3, 4).reshape(by_n * bh, bx_n * bw, ch)
    return img[:h, :w]

def decode_blocks(blocks, fmt_id, w, h):
    name, bw, bh, bpb = FORMATS[fmt_id]
    by_n, bx_n = blocks.shape[0], blocks.shape[1]
    flat = blocks.reshape(by_n * bx_n, bpb)

    if name == "RGBA8":
        v = flat.reshape(by_n, bx_n, 1, 1, 4)[:, :, :, :, [2, 1, 0, 3]]
        return v.reshape(by_n, bx_n, 4)[:h, :w]

    if name == "DXT1":
        v = _bc1_colour_blocks(flat)
    elif name == "DXT5":
        v = _bc1_colour_blocks(flat[:, 8:16])
        v[:, :, 3] = _bc4_channel_blocks(flat[:, 0:8])
    elif name == "ATI1":
        r = _bc4_channel_blocks(flat)
        v = np.empty((flat.shape[0], 16, 4), dtype=np.uint8)
        v[:, :, 0] = v[:, :, 1] = v[:, :, 2] = r
        v[:, :, 3] = 255
    elif name == "ATI2":
        v = np.empty((flat.shape[0], 16, 4), dtype=np.uint8)
        v[:, :, 0] = _bc4_channel_blocks(flat[:, 0:8])
        v[:, :, 1] = _bc4_channel_blocks(flat[:, 8:16])
        v[:, :, 2] = 0
        v[:, :, 3] = 255
    else:
        raise ValueError("未知格式 0x%02X" % fmt_id)

    return _finish(v.reshape(by_n, bx_n, bh, bw, 4), w, h)

def decode_mip(info, index=0):
    mw, mh, raw = info.mips[index]
    name, bw, bh, bpb = FORMATS[info.format_id]
    blocks = deswizzle_mip(raw, mw, mh, bw, bh, bpb)
    return decode_blocks(blocks, info.format_id, mw, mh)

def rebuild_raw(info):
    name, bw, bh, bpb = FORMATS[info.format_id]
    payload = bytearray()
    offsets = []
    for (mw, mh, raw) in info.mips:
        full = deswizzle_mip(raw, mw, mh, bw, bh, bpb, full=True)
        offsets.append(len(payload))
        payload += swizzle_mip(full, mw, mh, bw, bh, bpb)
    return _pack_tex(info.width, info.height, info.mip_count, info.format_id,
                     offsets, bytes(payload), info.unk1, info.unused,
                     info.alpha_flags, info.unk2, info.unk3)

def _rgb565(px):
    r = np.clip(px[:, 0].astype(np.int32), 0, 255)
    g = np.clip(px[:, 1].astype(np.int32), 0, 255)
    b = np.clip(px[:, 2].astype(np.int32), 0, 255)
    return (((r * 31 + 127) // 255) << 11) | (((g * 63 + 127) // 255) << 5) \
        | ((b * 31 + 127) // 255)

def _blockify(rgba, bw, bh):
    h, w = rgba.shape[:2]
    by = (h + bh - 1) // bh
    bx = (w + bw - 1) // bw
    ph, pw = by * bh, bx * bw
    pad = np.zeros((ph, pw, rgba.shape[2]), dtype=rgba.dtype)
    pad[:h, :w] = rgba
    if ph > h:
        pad[h:, :w] = rgba[h - 1:h, :w]
    if pw > w:
        pad[:h, w:] = pad[:h, w - 1:w]
        pad[h:, w:] = pad[h - 1:h, w - 1:w]
    return pad.reshape(by, bh, bx, bw, rgba.shape[2]).transpose(0, 2, 1, 3, 4), by, bx

def _principal_axis(px):
    d = px - px.mean(axis=1, keepdims=True)
    cov = np.einsum('npi,npj->nij', d, d)
    v = np.ones((px.shape[0], 3), dtype=np.float32) / np.sqrt(3.0)
    for _ in range(6):
        v = np.einsum('nij,nj->ni', cov, v)
        norm = np.linalg.norm(v, axis=1, keepdims=True)
        norm[norm < 1e-9] = 1.0
        v = v / norm
    return v, d

def _encode_bc1_blocks(px):
    n = px.shape[0]
    pf = px.astype(np.float32)
    v, d = _principal_axis(pf)
    t = np.einsum('npi,ni->np', d, v)
    t0 = t.min(axis=1)
    t1 = t.max(axis=1)
    mean = pf.mean(axis=1)
    c0 = np.clip(mean + v * t0[:, None], 0, 255)
    c1 = np.clip(mean + v * t1[:, None], 0, 255)

    q0 = _rgb565(c0)
    q1 = _rgb565(c1)
    swap = q0 < q1
    q0s = np.where(swap, q1, q0)
    q1s = np.where(swap, q0, q1)
    same = q0s == q1s
    q1s = np.where(same, np.maximum(q1s - 1, 0), q1s)

    p0 = _rgb565_to_rgb(q0s)
    p1 = _rgb565_to_rgb(q1s)
    pal = np.zeros((n, 4, 3), dtype=np.int32)
    pal[:, 0] = p0
    pal[:, 1] = p1
    pal[:, 2] = (2 * p0 + p1 + 1) // 3
    pal[:, 3] = (p0 + 2 * p1 + 1) // 3

    diff = px.astype(np.int32)[:, :, None, :] - pal[:, None, :, :]
    dist = np.einsum('npck,npck->npc', diff, diff)
    idx = dist.argmin(axis=2).astype(np.uint32)

    bits = np.zeros(n, dtype=np.uint32)
    for p in range(16):
        bits |= (idx[:, p] & 3) << (2 * p)

    out = np.empty((n, 8), dtype=np.uint8)
    out[:, 0] = q0s & 0xFF
    out[:, 1] = (q0s >> 8) & 0xFF
    out[:, 2] = q1s & 0xFF
    out[:, 3] = (q1s >> 8) & 0xFF
    for i in range(4):
        out[:, 4 + i] = (bits >> (8 * i)) & 0xFF
    return out

def _encode_bc4_variable(vals, a0, a1):
    n = vals.shape[0]

    pal = np.zeros((n, 8), dtype=np.int32)
    pal[:, 0] = a0
    pal[:, 1] = a1
    for i in range(2, 8):
        pal[:, i] = ((8 - i) * a0 + (i - 1) * a1 + 3) // 7

    diff = np.abs(vals.astype(np.int32)[:, :, None] - pal[:, None, :])
    idx = diff.argmin(axis=2).astype(np.int64)

    bits = np.zeros(n, dtype=np.int64)
    for p in range(16):
        bits |= (idx[:, p] & 7) << (3 * p)

    out = np.empty((n, 8), dtype=np.uint8)
    out[:, 0] = a0
    out[:, 1] = a1
    for i in range(6):
        out[:, 2 + i] = (bits >> (8 * i)) & 0xFF
    return out

def _encode_bc4_blocks(vals):
    hi = vals.max(axis=1).astype(np.int32)
    lo = vals.min(axis=1).astype(np.int32)
    solid = hi == lo
    out = np.zeros((len(vals), 8), dtype=np.uint8)
    out[solid, 0] = np.maximum(hi[solid], 1)
    out[solid, 1] = np.maximum(hi[solid] - 1, 0)

    out[solid & (hi == 0), 2:] = (73, 146, 36, 73, 146, 36)
    if not solid.all():
        varied = ~solid
        out[varied] = _encode_bc4_variable(vals[varied], hi[varied], lo[varied])
    return out

def _encode_bc1_batch(colours):
    solid = (colours == colours[:, :1]).all(axis=(1, 2))
    if not solid.any():
        return _encode_bc1_blocks(colours)
    out = np.empty((len(colours), 8), dtype=np.uint8)
    r, g, b = colours[solid, 0].astype(np.uint32).T
    distinct, inverse = np.unique(r | (g << 8) | (b << 16), return_inverse=True)
    rgb = np.stack((distinct, distinct >> 8, distinct >> 16), axis=1).astype(np.uint8)
    out[solid] = _encode_bc1_blocks(np.broadcast_to(rgb[:, None], (len(rgb), 16, 3)))[inverse]
    if not solid.all():
        out[~solid] = _encode_bc1_blocks(colours[~solid])
    return out

def encode_blocks(rgba, fmt_id):
    name, bw, bh, bpb = FORMATS[fmt_id]
    if name not in ("DXT1", "DXT5", "ATI1", "ATI2"):
        raise ValueError("不支持写入的格式 0x%02X" % fmt_id)
    blk, by, bx = _blockify(rgba, bw, bh)
    flat = blk.reshape(-1, 16, 4)
    out = np.empty((len(flat), bpb), dtype=np.uint8)

    batch = 32768
    for start in range(0, len(flat), batch):
        part = flat[start:start + batch]
        target = out[start:start + batch]
        if name in ("DXT1", "DXT5"):
            target[:, -8:] = _encode_bc1_batch(part[:, :, :3])
            if name == "DXT5":
                target[:, :8] = _encode_bc4_blocks(part[:, :, 3])
        else:
            target[:, :8] = _encode_bc4_blocks(part[:, :, 0])
            if name == "ATI2":
                target[:, 8:] = _encode_bc4_blocks(part[:, :, 1])
    return out.reshape(by, bx, bpb)

def resize_rgba(rgba, w, h):
    src_h, src_w = rgba.shape[:2]
    if (src_w, src_h) == (w, h):
        return rgba
    xs = (np.arange(w, dtype=np.float32) + 0.5) * (src_w / float(w)) - 0.5
    ys = (np.arange(h, dtype=np.float32) + 0.5) * (src_h / float(h)) - 0.5
    xs = np.clip(xs, 0, src_w - 1)
    ys = np.clip(ys, 0, src_h - 1)
    x0 = np.floor(xs).astype(np.int32)
    y0 = np.floor(ys).astype(np.int32)
    x1 = np.minimum(x0 + 1, src_w - 1)
    y1 = np.minimum(y0 + 1, src_h - 1)
    fx = (xs - x0)[None, :, None]
    fy = (ys - y0)[:, None, None]
    a = rgba.astype(np.float32)
    top = a[y0][:, x0] * (1 - fx) + a[y0][:, x1] * fx
    bot = a[y1][:, x0] * (1 - fx) + a[y1][:, x1] * fx
    out = top * (1 - fy) + bot * fy
    return np.clip(out + 0.5, 0, 255).astype(np.uint8)

def _downsample(rgba):
    h, w = rgba.shape[:2]
    nh, nw = max(1, h // 2), max(1, w // 2)
    y1, x1 = int(h > 1), int(w > 1)
    total = rgba[:2*nh:2, :2*nw:2].astype(np.uint16)
    total += rgba[y1:2*nh:2, :2*nw:2]
    total += rgba[:2*nh:2, x1:2*nw:2]
    total += rgba[y1:2*nh:2, x1:2*nw:2]
    return ((total + 2) // 4).astype(np.uint8)

def _build_mips(rgba, count):
    out = [rgba]
    for _ in range(1, count):
        out.append(_downsample(out[-1]))
    return out

def max_mip_count(w, h):
    return int(max(w, h)).bit_length()

def encode_tex(rgba, fmt_id=0x17, mip_count=None, **hdr):
    h, w = rgba.shape[:2]
    name, bw, bh, bpb = FORMATS[fmt_id]
    if w % bw or h % bh:
        raise ValueError("%s 要求宽高是 %d×%d 的整数倍（当前 %d×%d）"
                         % (name, bw, bh, w, h))
    if mip_count is None:
        mip_count = max_mip_count(w, h)
    mip_count = max(1, min(int(mip_count), max_mip_count(w, h)))
    mips = _build_mips(rgba, mip_count)
    payload = bytearray()
    offsets = []
    for (mw, mh, arr) in [(m.shape[1], m.shape[0], m) for m in mips]:
        blocks = encode_blocks(arr, fmt_id)
        blob = swizzle_mip(blocks, mw, mh, bw, bh, bpb)
        offsets.append(len(payload))
        payload += blob
    return _pack_tex(w, h, len(mips), fmt_id, offsets, bytes(payload),
                     hdr.get('unk1', CONST_UNK1), hdr.get('unused', CONST_UNUSED),
                     hdr.get('alpha_flags', CONST_ALPHA_FLAGS),
                     hdr.get('unk2', CONST_UNK2), hdr.get('unk3', CONST_UNK3))

def encode_like(template, rgba):
    info = template if isinstance(template, TexInfo) else parse_tex(template)
    name, bw, bh, bpb = FORMATS[info.format_id]
    rgba = resize_rgba(rgba, info.width, info.height)
    mip_count = max(1, min(info.mip_count, max_mip_count(info.width, info.height)))
    mips = _build_mips(rgba, mip_count)
    payload = bytearray()
    offsets = []
    for arr in mips:
        mh, mw = arr.shape[:2]
        blocks = encode_blocks(arr, info.format_id)
        blob = swizzle_mip(blocks, mw, mh, bw, bh, bpb)
        offsets.append(len(payload))
        payload += blob
    return _pack_tex(info.width, info.height, len(mips), info.format_id,
                     offsets, bytes(payload), info.unk1, info.unused,
                     info.alpha_flags, info.unk2, info.unk3)

def rgba_to_image(rgba, name, colorspace=None):
    if bpy is None:
        raise RuntimeError("没有 bpy")
    h, w = rgba.shape[:2]
    img = bpy.data.images.new(name, width=w, height=h, alpha=True)
    if colorspace:
        try:
            img.colorspace_settings.name = colorspace
        except Exception:
            pass
    buf = (rgba[::-1].astype(np.float32) / 255.0).reshape(-1)
    img.pixels.foreach_set(buf)
    img.update()
    return img

def _is_srgb_space(img):
    try:
        cs = (img.colorspace_settings.name or '').strip().lower()
    except Exception:
        return False
    return cs == 'srgb' or cs.startswith('srgb') or cs == 'filmic srgb'

def image_to_rgba(img):
    if bpy is None:
        raise RuntimeError("没有 bpy")

    pixels = img.pixels
    if not img.has_data:
        try:
            _ = pixels[0]
        except (IndexError, RuntimeError):
            pass
    w, h = img.size
    if not img.has_data or not w or not h or len(pixels) != w * h * 4:
        path = bpy.path.abspath(img.filepath, library=img.library) if img.filepath else img.name
        raise ValueError(f'无法读取贴图「{img.name}」的像素：{path}')
    buf = np.empty(w * h * 4, dtype=np.float32)
    pixels.foreach_get(buf)
    a = buf.reshape(h, w, 4)[::-1]
    if getattr(img, 'is_float', False) and _is_srgb_space(img):
        rgb = np.clip(a[..., :3], 0.0, None)
        a[..., :3] = np.where(rgb <= 0.0031308, rgb * 12.92,
                              1.055 * np.power(rgb, 1.0 / 2.4) - 0.055)
    a *= 255.0
    a += 0.5
    np.clip(a, 0, 255, out=a)
    return a.astype(np.uint8)

if bpy is not None:

    from bpy.props import (BoolProperty, EnumProperty, PointerProperty,
                           StringProperty)
    from bpy.types import Operator

    _SIZES = [('AUTO', "原图", "跟图片一样大（自动取 4 的倍数）"),
              ('128', "128", "缩放到最大边 128"),
              ('256', "256", "缩放到最大边 256"),
              ('512', "512", "缩放到最大边 512"),
              ('1024', "1024", "缩放到最大边 1024"),
              ('2048', "2048", "缩放到最大边 2048")]

    _FORMATS = [('AUTO', "自动", "有模板就沿用模板的格式，否则 DXT5"),
                ('DXT5', "DXT5", "带 alpha，防具主贴图 *_BM 用的就是它"),
                ('DXT1', "DXT1", "无 alpha，体积小一半"),
                ('ATI1', "ATI1", "单通道，用于遮罩/附加图 *_BM+A")]

    _FMT_IDS = {'DXT5': 0x17, 'DXT1': 0x13, 'ATI1': 0x19}

    def target_size(w, h, mode):
        if mode != 'AUTO':
            s = float(mode)
            k = s / float(max(w, h))
            w, h = int(round(w * k)), int(round(h * k))
        w = max(4, (int(w) // 4) * 4)
        h = max(4, (int(h) // 4) * 4)
        return w, h

    class MT_OT_ImportTex(Operator):
        bl_idname = "mt_framework.import_tex"
        bl_label = "导入 .tex"
        bl_options = {'REGISTER', 'UNDO'}

        filepath: StringProperty(subtype='FILE_PATH')
        filter_glob: StringProperty(default="*.tex", options={'HIDDEN'})

        def execute(self, context):
            path = self.filepath
            try:
                with open(path, 'rb') as f:
                    data = f.read()
                info = parse_tex(data)
                rgba = decode_mip(info, 0)
                name = path.replace('\\', '/').rsplit('/', 1)[-1]
                cs = 'Non-Color' if info.format_id in (0x19, 0x1F) else 'sRGB'
                img = rgba_to_image(rgba, name, colorspace=cs)
                img['mt_tex_template'] = path
                img['mt_tex_info'] = str(info)
                try:
                    img.pack()
                except Exception:
                    pass
                scene = context.scene
                scene.MT_TexLast = path
                scene.MT_TexActive = img.name
                scene.MT_TexImage = img
                self.report({'INFO'}, "已导入 %s（%s，mip %d）"
                            % (name, info.format_name, info.mip_count))
            except Exception as e:
                self.report({'ERROR'}, "导入失败: %s" % e)
                return {'CANCELLED'}
            return {'FINISHED'}

        def invoke(self, context, event):
            context.window_manager.fileselect_add(self)
            return {'RUNNING_MODAL'}

    class MT_OT_ExportTex(Operator):
        bl_idname = "mt_framework.export_tex"
        bl_label = "导出 .tex"
        bl_options = {'REGISTER'}

        filepath: StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
        filter_glob: StringProperty(default="*.tex", options={'HIDDEN'})
        atlas_settings: BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})

        def _pick_image(self, context):
            scene = context.scene
            img = getattr(scene, 'MT_TexImage', None)
            if img is not None:
                return img
            sp = getattr(context, 'space_data', None)
            if sp is not None and getattr(sp, 'image', None) is not None:
                return sp.image
            name = getattr(scene, 'MT_TexActive', '')
            if name:
                img = bpy.data.images.get(name)
                if img is not None:
                    return img
            for im in bpy.data.images:
                if im.get('mt_tex_template'):
                    return im
            return None

        def invoke(self, context, event):

            img = self._pick_image(context)
            base = 'texture'
            if img is not None:
                base = os.path.splitext(os.path.basename(img.name))[0] or 'texture'
            base = base.replace('/', '_').replace('\\', '_')
            last = context.scene.get('MT_TexLastExport', '') or ''
            d = os.path.dirname(last) if last else ''
            fn = base + '.tex'
            self.filepath = os.path.join(d, fn) if d else fn
            context.window_manager.fileselect_add(self)
            return {'RUNNING_MODAL'}

        def execute(self, context):
            scene = context.scene
            img = self._pick_image(context)
            if img is None:
                self.report({'ERROR'}, "先在面板里选一张图片")
                return {'CANCELLED'}
            if self.atlas_settings and not img.get('mt_atlas'):
                self.report({'ERROR'}, '先生成图集，或选择已生成的 MHGU 图集')
                return {'CANCELLED'}

            if not self.filepath:
                base = os.path.splitext(os.path.basename(img.name))[0] or 'texture'
                self.filepath = base + '.tex'

            path = self.filepath
            if not path.lower().endswith('.tex'):
                path += '.tex'

            try:
                rgba = image_to_rgba(img)
                src_h, src_w = rgba.shape[:2]

                tpl = img.get('mt_tex_template')
                info = None
                if tpl:
                    try:
                        with open(tpl, 'rb') as f:
                            info = parse_tex(f.read())
                    except Exception:
                        info = None

                w, h = ((src_w, src_h) if self.atlas_settings else
                        target_size(src_w, src_h, scene.MT_TexSize))
                fmt_mode = 'DXT5' if self.atlas_settings else scene.MT_TexFormat
                if fmt_mode == 'AUTO':
                    fmt_id = info.format_id if info is not None else 0x17
                else:
                    fmt_id = _FMT_IDS[fmt_mode]

                if (w, h) != (src_w, src_h):
                    rgba = resize_rgba(rgba, w, h)

                mips = max_mip_count(w, h) if self.atlas_settings or scene.MT_TexMips else 1
                blob = encode_tex(rgba, fmt_id, mips)

                with open(path, 'wb') as f:
                    f.write(blob)
                scene['MT_TexLastExport'] = path
                out = parse_tex(blob)
                self.report({'INFO'}, "已导出 %s（%d×%d %s mip%d，%d 字节）"
                            % (path.replace('\\', '/').rsplit('/', 1)[-1],
                               out.width, out.height, out.format_name,
                               out.mip_count, len(blob)))
            except Exception as e:
                self.report({'ERROR'}, "导出失败: %s" % e)
                return {'CANCELLED'}
            return {'FINISHED'}

    _classes = [MT_OT_ImportTex, MT_OT_ExportTex]

    _SCENE_PROPS = ('MT_TexLast', 'MT_TexActive', 'MT_TexImage',
                    'MT_TexSize', 'MT_TexFormat', 'MT_TexMips')

    def register():
        for c in _classes:
            bpy.utils.register_class(c)
        S = bpy.types.Scene
        S.MT_TexLast = StringProperty(name="上次导入的 .tex", default="")
        S.MT_TexActive = StringProperty(name="当前图像", default="")
        S.MT_TexImage = PointerProperty(type=bpy.types.Image, name="图片")
        S.MT_TexSize = EnumProperty(name="尺寸", items=_SIZES, default='AUTO')
        S.MT_TexFormat = EnumProperty(name="格式", items=_FORMATS, default='AUTO')
        S.MT_TexMips = BoolProperty(name="生成 mip", default=True)

    def unregister():
        for c in reversed(_classes):
            try:
                bpy.utils.unregister_class(c)
            except Exception:
                pass
        for attr in _SCENE_PROPS:
            try:
                delattr(bpy.types.Scene, attr)
            except Exception:
                pass

else:
    def register():
        pass

    def unregister():
        pass
