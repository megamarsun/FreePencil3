"""FreePencil Render 変換器(段階 1): 評価済み depsgraph から 1 コマ分を .fprframe に書き出す。

  blender -b <scene>.blend -P converter/fpr_export.py -- <out.fprframe> [--frame N] [--camera NAME]

書き出すもの(形式は docs/fprframe.md):
  メッシュ(位置・コーナー→頂点・三角形・コーナー法線)、色属性 mecha_color(CORNER / POINT)、
  インスタンス(メッシュ番号と行列)、カメラ(ビュー行列・Blender の投影行列・焦点距離・センサー・クリップ)、解像度。

頂点を 1 個ずつ Python で回さず、foreach_get の一括配列だけで取る。
レンダーと同じ形にするため、評価の前にモディファイアとオブジェクトの表示をレンダー側の設定へそろえる
(Python の depsgraph はビューポート用なので)。元の .blend は保存しない。
"""
import json
import math
import os
import struct
import sys
import time

import bpy
import mathutils
import numpy as np

T_START = time.perf_counter()
ARGV = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
OUT = ARGV[0]
FRAME = None
CAMERA = None
COLOR_NAME = "mecha_color"
i = 1
while i < len(ARGV):
    if ARGV[i] == "--frame":
        FRAME = int(ARGV[i + 1]); i += 2
    elif ARGV[i] == "--camera":
        CAMERA = ARGV[i + 1]; i += 2
    elif ARGV[i] == "--color":
        COLOR_NAME = ARGV[i + 1]; i += 2
    else:
        raise SystemExit(f"unknown arg {ARGV[i]}")

MAGIC = b"FPRFRM01"
VERSION = 7   # v7: 線の直しの節(材質の見出しの flags 2)。FPR は 3〜7 を読む
ALIGN = 16

sc = bpy.context.scene
times = {}


def lap(name, t0):
    times[name] = round(time.perf_counter() - t0, 4)
    return time.perf_counter()


t = time.perf_counter()
# ---- レンダーの設定へそろえる -------------------------------------------------
if CAMERA:
    sc.camera = bpy.data.objects[CAMERA]
if FRAME is not None:
    sc.frame_set(FRAME)


def _sync_layer(lc):
    c = lc.collection
    if c.hide_render:
        lc.exclude = True
    else:
        c.hide_viewport = False
        lc.hide_viewport = False
    for ch in lc.children:
        _sync_layer(ch)


_sync_layer(bpy.context.view_layer.layer_collection)
for o in sc.objects:
    o.hide_viewport = o.hide_render
    if not o.hide_render:
        try:
            o.hide_set(False)
        except RuntimeError:
            pass
    for m in getattr(o, "modifiers", []):
        if m.show_viewport != m.show_render:
            m.show_viewport = m.show_render
        if m.type in {"SUBSURF", "MULTIRES"}:
            if m.type == "SUBSURF" and m.levels != m.render_levels:
                m.levels = m.render_levels
# カメラへ引くジオメトリーノード(場面の FP_layer_pull: 位置 += (カメラ - 位置) x max(z, 0) x 割合)は
# カメラで形が変わる(カットごとに違う)。ここでは外して割合だけを書き、FPR が今のカメラで引く
PULL = {}


def _pull_factor(ng):
    if ng is None:
        return None
    types = {n.bl_idname for n in ng.nodes}
    if not {"GeometryNodeInputActiveCamera", "GeometryNodeSetPosition", "GeometryNodeObjectInfo"} <= types:
        return None
    mul = [n for n in ng.nodes if n.bl_idname == "ShaderNodeMath" and n.operation == "MULTIPLY"]
    if len(mul) != 1:
        return None
    return float(next(i.default_value for i in mul[0].inputs[:2] if not i.is_linked))


for o in sc.objects:
    for m in getattr(o, "modifiers", []):
        if m.type == "NODES" and m.show_render:
            k = _pull_factor(m.node_group)
            if k is not None:
                m.show_viewport = False
                PULL[o.name] = k
# 書き出しの前の下ごしらえ(毛・カーブ -> メッシュ、手続きの色 -> 絵)。動きの書き出し(__fpr_base__)では毛は作らない(骨に付かないため)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fpr_prep  # noqa: E402
PREP = fpr_prep.run(sc, hair=(__name__ != "__fpr_base__" or os.environ.get("FPR_HAIR") == "1"))   # 動きの書き出し(渋谷)は毛を FPR の毛で描くので既定で切る
t = lap("prep_sec", t)
dg = bpy.context.evaluated_depsgraph_get()
dg.update()
t = lap("eval_sec", t)

# ---- FreePencil のグループと、つながっている AOV ----------------------------
def _find_fp_group_node():
    tree = getattr(sc, "compositing_node_group", None) or sc.node_tree
    if tree is None:
        return None
    for n in tree.nodes:
        if n.bl_idname == "CompositorNodeGroup" and n.node_tree and n.node_tree.name.startswith("FreePencil_v1_1_0_pro"):
            return n
    return None


FP_NODE = _find_fp_group_node()
USE_BONE = bool(FP_NODE and FP_NODE.inputs.get("bone_color") and FP_NODE.inputs["bone_color"].is_linked)

# ---- 線の直し(v7): FreePencil2 の AI の erase_lines / fade_lines / line_width / texture_lines --------------
# Blender ではコンポジタのグループ(マスク・ライン)、物ごとの太さのノード(line_scale.py)、材質の AOV グループの
# line_texture で効く。ここで値を計算して書き、FPR が同じ順で線に掛ける(描くときに Blender は要らない)。
#   消す(mask_color): 角の色の明るさを 3·ss 画素ふくらませ、ColorRamp.005 -> Color Key(黒を抜く)-> 反転 = 線を残す割合
#   薄く(line_color): 同じくふくらませた明るさ v。線は灰色 v で描かれる(白地で 1 - 濃さ·(1 - v))
#   太さ(fp3_line_scale): 物ごとの倍率。1 以外の物があるときだけ掛ける(Blender と同じ)
#   絵の線(line_texture): AOV に出る前に頂点の色へ足す絵(Mix.002 ADD)。材質ごとに絵の座標で焼いて持つ


def _dilate_px(n):
    if hasattr(n, "distance"):
        return int(n.distance)
    s_ = n.inputs.get("Size")
    return int(s_.default_value) if s_ is not None else 0


def _fix_src(name):
    """グループの入力 name がつながっていれば、手前で広げる画素数(Dilate が無ければ 0)。つながっていなければ None。"""
    if FP_NODE is None:
        return None
    s_ = FP_NODE.inputs.get(name)
    if s_ is None or not s_.is_linked:
        return None
    n = s_.links[0].from_node
    return _dilate_px(n) if n.bl_idname == "CompositorNodeDilateErode" else 0


FIX_MASK_PX = _fix_src("mask_color")
FIX_FADE_PX = _fix_src("line_color")


def _mask_lut(n=16):
    """マスクの明るさ(広げた後, 0..1 を n 等分) -> 線を残す割合。グループの中の ColorRamp.005 -> Color Key -> 反転。"""
    g_ = FP_NODE.node_tree if FP_NODE is not None else None
    cr = g_.nodes.get("ColorRamp.005") if g_ is not None else None
    ck = g_.nodes.get("Color Key") if g_ is not None else None
    tv = 0.162
    if ck is not None:
        s_ = ck.inputs.get("Value")
        tv = float(s_.default_value) if s_ is not None else float(getattr(ck, "color_value", tv))
    out = []
    for i in range(n + 1):
        m = i / n
        if cr is not None:
            c = cr.color_ramp.evaluate(m)
            e = (c[0] + c[1] + c[2]) / 3.0
        else:
            e = min(1.0, m / 0.378)
        if e < tv:          # Color Key: 黒に近い(明度の差が許容より小さい)所は抜けて 0
            e = 0.0
        out.append(1.0 - max(0.0, min(1.0, e)))
    return out


FIX_MASK_LUT = _mask_lut() if FIX_MASK_PX is not None else [1.0] * 17
FIX_LOG = dict(mask_px=FIX_MASK_PX, fade_px=FIX_FADE_PX, lt=[], lt_skip=[], scale={})


def _gray_corner(me, name, nv, nc, cvert):
    """色属性の明るさ(RGB to BW)をコーナーごとに。無ければ None。"""
    ca = me.color_attributes.get(name)
    if ca is None or ca.domain not in {"CORNER", "POINT"}:
        return None
    n = nc if ca.domain == "CORNER" else nv
    c = _arr(ca.data, "color", n, 4, np.float32).reshape(-1, 4)
    g_ = c[:, 0] * 0.2126 + c[:, 1] * 0.7152 + c[:, 2] * 0.0722
    return g_ if ca.domain == "CORNER" else g_[cvert]


# 絵の線: 材質の AOV グループの line_texture に何かがつないである材質
def _aov_group(m):
    if m is None or not m.use_nodes or m.node_tree is None:
        return None
    for n in m.node_tree.nodes:
        if n.type == "GROUP" and n.node_tree is not None and "line_texture" in n.inputs and n.inputs["line_texture"].is_linked:
            return n
    return None


def _lt_size():
    if os.environ.get("FPR_LT_SIZE"):
        return int(os.environ["FPR_LT_SIZE"])
    best = 0
    for o in sc.objects:
        if o.type != "MESH" or o.hide_render:
            continue
        for s_ in o.material_slots:
            gn = _aov_group(s_.material)
            if gn is None:
                continue
            im, _ = _upstream_image(gn.inputs["line_texture"])
            if im is not None:
                best = max(best, *im.image.size)
    return int(min(2048, max(256, best))) if best else 0


lt_textures = []     # (u8 S x S x 4、sRGB、Blender の並び = 下の行から)
lt_mats = []         # (A r g b, 絵の番号, 範囲を使うか)
lt_cache = {}
_lt_pix = {}
LT_SIZE = None


def _lt_img(img, chan):
    key = (img.name, chan)
    if key in _lt_pix:
        return _lt_pix[key]
    w, h = img.size
    px = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(px)
    px = px.reshape(h, w, 4)
    ys = np.minimum(((np.arange(LT_SIZE) + 0.5) * h / LT_SIZE).astype(int), h - 1)
    xs = np.minimum(((np.arange(LT_SIZE) + 0.5) * w / LT_SIZE).astype(int), w - 1)
    a = px[ys][:, xs]
    if chan == "Alpha":
        a = a[..., 3:4].repeat(3, -1)
    else:
        a = a[..., :3].copy()
        if img.colorspace_settings.name == "sRGB" and not img.is_float:   # 材質の中の絵は線形の値を出す
            c = np.clip(a, 0, None)
            a = np.where(c <= 0.04045, c / 12.92, np.power((c + 0.055) / 1.055, 2.4))
    _lt_pix[key] = a
    return a


class _LtUnsupported(Exception):
    pass


def _lt_eval(sock, depth=0):
    """line_texture の手前を絵の座標の上で計算する。値は float3 か (S, S, 3)。"""
    if depth > 24:
        raise _LtUnsupported("deep")
    if not sock.is_linked:
        v = sock.default_value
        try:
            return np.array([float(v[0]), float(v[1]), float(v[2])], np.float32)
        except TypeError:
            return np.array([float(v)] * 3, np.float32)
    lk = sock.links[0]
    n, out = lk.from_node, lk.from_socket
    if n.type == "REROUTE":
        return _lt_eval(n.inputs[0], depth + 1)
    if n.type == "TEX_IMAGE" and n.image is not None:
        return _lt_img(n.image, "Alpha" if out.name == "Alpha" else "Color")
    if n.type in ("MIX", "MIX_RGB"):
        if n.type == "MIX":
            fac = next(i for i in n.inputs if i.type == "VALUE" and i.enabled)
            A = next(i for i in n.inputs if i.type == "RGBA" and i.name == "A")
            B = next(i for i in n.inputs if i.type == "RGBA" and i.name == "B")
            bt, clamp = n.blend_type, getattr(n, "clamp_result", False)
        else:
            fac, A, B, bt, clamp = n.inputs["Fac"], n.inputs["Color1"], n.inputs["Color2"], n.blend_type, n.use_clamp
        f = _lt_eval(fac, depth + 1)
        a, b = _lt_eval(A, depth + 1), _lt_eval(B, depth + 1)
        r_ = a * (1 - f) + _mix_blend(bt, a, b) * f
        return np.clip(r_, 0, 1) if clamp else r_
    if n.type == "RGBTOBW":
        c = _lt_eval(n.inputs[0], depth + 1)
        g_ = c[..., 0:1] * 0.2126 + c[..., 1:2] * 0.7152 + c[..., 2:3] * 0.0722
        return np.repeat(g_, 3, -1) if g_.ndim > 1 else np.array([float(g_[0])] * 3, np.float32)
    if n.type == "MAP_RANGE" and getattr(n, "data_type", "FLOAT") == "FLOAT":
        v = _lt_eval(n.inputs["Value"], depth + 1)
        f0, f1 = n.inputs["From Min"].default_value, n.inputs["From Max"].default_value
        t0, t1 = n.inputs["To Min"].default_value, n.inputs["To Max"].default_value
        t_ = (v - f0) / (f1 - f0) if abs(f1 - f0) > 1e-9 else v * 0
        if n.interpolation_type == "SMOOTHSTEP":
            t_ = np.clip(t_, 0, 1); t_ = t_ * t_ * (3 - 2 * t_)
        r_ = t0 + t_ * (t1 - t0)
        return np.clip(r_, min(t0, t1), max(t0, t1)) if n.clamp else r_
    raise _LtUnsupported(n.bl_idname)


def lt_mat(m):
    """絵の線の材質の番号(lt_mats の何番目)。絵の線が無い・読めない材質は -1。"""
    global LT_SIZE
    if m is None:
        return -1
    if m.name in lt_cache:
        return lt_cache[m.name]
    r_ = -1
    gn = _aov_group(m)
    if gn is not None:
        if LT_SIZE is None:
            LT_SIZE = _lt_size() or 512
        try:
            src = gn.inputs["line_texture"]
            n = src.links[0].from_node
            area = False
            Aval = np.zeros(3, np.float32)
            # texture_lines が範囲を絞ったとき: Mix(fac = 角の色 fp_tex_area)。範囲の外は A、中は B
            if n.type == "MIX" and n.data_type == "RGBA":
                fac = next(i for i in n.inputs if i.type == "VALUE" and i.enabled)
                if fac.is_linked and fac.links[0].from_node.type in ("VERTEX_COLOR", "ATTRIBUTE"):
                    area = True
                    Aval = _lt_eval(next(i for i in n.inputs if i.type == "RGBA" and i.name == "A"))
                    if Aval.ndim != 1:
                        raise _LtUnsupported("A is a picture")
                    tex = _lt_eval(next(i for i in n.inputs if i.type == "RGBA" and i.name == "B"))
            if not area:
                tex = _lt_eval(src)
            tex = np.broadcast_to(np.asarray(tex, np.float32), (LT_SIZE, LT_SIZE, 3))
            rgb = np.clip(tex, 0, 1)
            rgb = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * np.power(rgb, 1 / 2.4) - 0.055)
            u8 = np.empty((LT_SIZE, LT_SIZE, 4), np.uint8)
            u8[..., :3] = np.clip(rgb * 255 + 0.5, 0, 255).astype(np.uint8)
            u8[..., 3] = 255
            lt_textures.append(u8)
            lt_mats.append((float(Aval[0]), float(Aval[1]), float(Aval[2]), len(lt_textures) - 1, 1 if area else 0))
            r_ = len(lt_mats) - 1
            FIX_LOG["lt"].append(dict(mat=m.name, area=area, A=[round(float(x), 4) for x in Aval]))
        except (_LtUnsupported, StopIteration, KeyError) as e:
            FIX_LOG["lt_skip"].append([m.name, str(e)])
            print("@@fpr_lt_skip", m.name, e, flush=True)
    lt_cache[m.name] = r_
    return r_

# ---- 材質(v5): EEVEE が AOV に書かない面・絵で抜く面・葉の印 ----------------------
# FreePencil の線は AOV(mecha_color)から出る。EEVEE は BLENDED(半透明)の面を AOV に書かないので落とす
# (角膜・ガラス)。DITHERED で絵をアルファにつないだ面(まつ毛・葉の板)は絵で抜く。葉(fp_leaf の AOV を
# 書く材質)は印を付け、描画側で leaf_clump と同じ「かたまりの縁」にする。
TEX_SIZE = 512
textures = []        # (u8 TEX_SIZE x TEX_SIZE、Blender の並び = 下の行から)
tex_key = {}
mat_cache = {}
mat_stats = {"skip": [], "cut": [], "leaf": [], "glass": []}


def _upstream_image(sock):
    st, seen = [(lk.from_node, lk.from_socket) for lk in sock.links], set()
    while st:
        x, xs = st.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type == "TEX_IMAGE" and x.image is not None:
            return x, xs.name
        st += [(lk.from_node, lk.from_socket) for s_ in x.inputs for lk in s_.links]
    return None, None


def _view_dependent(sock):
    """透ける割合が見る向き・光の道(Layer Weight / Fresnel / Light Path)で決まるか。"""
    st, seen = [lk.from_node for lk in sock.links], set()
    while st:
        x = st.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type in ("LAYER_WEIGHT", "FRESNEL", "LIGHT_PATH"):
            return True
        if x.type == "TEX_COORD":
            return any(o.is_linked for o in x.outputs if o.name in ("Normal", "Reflection", "Window"))
        st += [lk.from_node for s_ in x.inputs for lk in s_.links]
    return False


def _is_glass(m):
    """ガラスらしい材質: Glass BSDF、または Principled の透過 >= 0.5 か定数のアルファ < 0.5。"""
    for n in m.node_tree.nodes:
        if n.type in ("BSDF_GLASS", "BSDF_REFRACTION") and n.outputs[0].is_linked:
            return True
        if n.type == "BSDF_PRINCIPLED" and n.outputs[0].is_linked:
            tw = n.inputs.get("Transmission Weight") or n.inputs.get("Transmission")
            if tw is not None and not tw.is_linked and tw.default_value >= 0.5:
                return True
            al = n.inputs.get("Alpha")
            if al is not None and not al.is_linked and al.default_value < 0.5:
                return True
    return False


def _textured_base(m):
    """Principled の Base Color に絵がつながっている(布・革など)。DITHERED の透過は Blender では不透明に見えるのでガラスにしない
    (19 の台所のランプの傘 Lamp Fabric: 透過 0.97・色と粗さが絵。Blender では灰色の不透明な傘)"""
    for n in m.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED" and n.outputs[0].is_linked:
            bc = n.inputs.get("Base Color")
            if bc is not None and bc.is_linked:
                im, _ = _upstream_image(bc)
                if im is not None:
                    return True
    return False


def _ramp_lut(cr):
    """ColorRamp(Fac → Color)を 256 段の表に(出力は明るさ。浮動小数の入力へつなぐと Blender は明るさにする)"""
    lut = np.empty(256, np.float32)
    for i in range(256):
        c = cr.color_ramp.evaluate(i / 255.0)
        lut[i] = 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    return lut


def _alpha_ramp(sock):
    """Alpha ← ColorRamp ← 絵(白地の葉の写真を抜く形)なら (絵のノード, ランプ)。それ以外は None"""
    if not sock.is_linked:
        return None
    cr = sock.links[0].from_node
    if cr.type != "VALTORGB" or not cr.inputs["Fac"].is_linked:
        return None
    im = cr.inputs["Fac"].links[0].from_node
    if im.type != "TEX_IMAGE" or im.image is None or cr.inputs["Fac"].links[0].from_socket.name != "Color":
        return None
    return im, cr


def _texture(node, chan, invert, ramp=None):
    img = node.image
    key = (img.name, chan, invert, ramp.name if ramp is not None else None)
    if key in tex_key:
        return tex_key[key]
    w, h = img.size
    if w == 0 or h == 0:
        return None
    px = np.empty(w * h * 4, np.float32)
    try:
        img.pixels.foreach_get(px)
    except Exception:
        return None
    px = px.reshape(h, w, 4)
    if chan == "Alpha":
        a = px[..., 3]
    elif ramp is not None:   # 色 → 明るさ → ランプ(Blender の Color から Fac への変換と同じく線形の明るさ)
        rgb = px[..., :3]
        if img.colorspace_settings.name == "sRGB":
            rgb = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4)
        lum = np.clip(rgb[..., 0] * 0.2126 + rgb[..., 1] * 0.7152 + rgb[..., 2] * 0.0722, 0, 1)
        a = _ramp_lut(ramp)[np.clip((lum * 255 + 0.5).astype(np.int32), 0, 255)]
    else:
        a = px[..., 0]
        if img.colorspace_settings.name == "sRGB":
            a = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    if invert:
        a = 1.0 - a
    ys = (np.arange(TEX_SIZE) + 0.5) * h / TEX_SIZE
    xs = (np.arange(TEX_SIZE) + 0.5) * w / TEX_SIZE
    if h >= TEX_SIZE and w >= TEX_SIZE and h % TEX_SIZE == 0 and w % TEX_SIZE == 0:
        a = a.reshape(TEX_SIZE, h // TEX_SIZE, TEX_SIZE, w // TEX_SIZE).mean((1, 3))
    else:
        a = a[np.minimum(ys.astype(int), h - 1)][:, np.minimum(xs.astype(int), w - 1)]
    textures.append(np.clip(a * 255 + 0.5, 0, 255).astype(np.uint8))
    tex_key[key] = len(textures) - 1
    return tex_key[key]


def _shader_opacity(sock, depth=0):
    """シェーダーの木の不透明さ(1 = 不透明)。Transparent = 0、混ぜは割合で、他の BSDF は 1。割合は _ev_val で(絵・毛の UV)。"""
    if not sock.is_linked or depth > 16:
        return 1.0
    n = sock.links[0].from_node
    if n.type == "REROUTE":
        return _shader_opacity(n.inputs[0], depth + 1)
    if n.type == "BSDF_TRANSPARENT":
        return 0.0
    if n.type == "MIX_SHADER":
        f = np.clip(np.asarray(_ev_val(n.inputs[0]), np.float32), 0, 1)
        a, b = _shader_opacity(n.inputs[1], depth + 1), _shader_opacity(n.inputs[2], depth + 1)
        return a * (1 - f) + b * f
    if n.type == "ADD_SHADER":
        return np.minimum(1.0, np.asarray(_shader_opacity(n.inputs[0], depth + 1)) + _shader_opacity(n.inputs[1], depth + 1))
    if n.type == "BSDF_PRINCIPLED":
        al = n.inputs["Alpha"]
        return np.clip(np.asarray(_ev_val(al), np.float32), 0, 1) if al.is_linked else float(al.default_value)
    return 1.0


def _eevee_output(nt):
    """EEVEE が使う材質の出力(Blender の ntreeShaderOutputNode と同じ選び方)。
    EEVEE 向けの出力があれば有効の印が無くてもそれ、無ければ「全部」向け(有効の印を先に)。
    カウボーイの眉は Cycles 向け(有効)と EEVEE 向けの 2 つを持ち、参考の絵(EEVEE)は EEVEE 向けで描いている。"""
    outs = [n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"]
    for tg in ("EEVEE", "ALL"):
        c = [n for n in outs if n.target == tg]
        if c:
            return next((n for n in c if n.is_active_output), c[0])
    return next((n for n in outs if n.is_active_output), outs[0] if outs else None)


def _hair_opacity(m):
    out = _eevee_output(m.node_tree)
    if out is None:
        return None
    try:
        return _shader_opacity(out.inputs["Surface"])
    except Exception as e:
        print("@@fpr hair opacity failed", m.name, e, flush=True)
        return None


def _push_alpha(a):
    """不透明さ(CEL_TEX x CEL_TEX、下の行から)を抜きの絵(TEX_SIZE)に足す。"""
    a = np.asarray(a, np.float32)
    ix = np.minimum(((np.arange(TEX_SIZE) + 0.5) * a.shape[0] / TEX_SIZE).astype(int), a.shape[0] - 1)
    textures.append(np.clip(a[ix][:, ix] * 255 + 0.5, 0, 255).astype(np.uint8))
    return len(textures) - 1


HAIR_NOLINE = set(x for x in os.environ.get("FPR_HAIR_NOLINE", "").split(",") if x)
mat_noline = set()   # 線を出さない材質(線の段で描かない。0x20000)


FINE_CUT = float(os.environ.get("FPR_FINE_CUT", "0.8"))   # 絵で抜く材質のうち、不透明な所がこの割合以上なら抜かない


GLASS = os.environ.get("FPR_GLASS", "1") != "0"   # 0 = ガラスを前のように描かない


_EYE_WORDS = ("eye", "cornea", "meniscus", "iris", "pupil")
_eye_users = None


def _eye_glass(m):
    """目の外側の膜(角膜・涙の層): ガラスにすると目に灰色がかかるので、前のとおり描かない。
    材質か、それを使う物の名前に eye などがあるもの(犬の outer eye・猫の Eye1・渋谷のモブの Eyes_Outer_Refraction)"""
    global _eye_users
    if _eye_users is None:
        _eye_users = set()
        for o in bpy.data.objects:
            if any(w in o.name.lower() for w in _EYE_WORDS):
                for sl in getattr(o, "material_slots", []):
                    if sl.material is not None:
                        _eye_users.add(sl.material.name)
    return any(w in m.name.lower() for w in _EYE_WORDS) or m.name in _eye_users


def _const_alpha(m):
    for n in m.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED" and n.outputs[0].is_linked:
            al = n.inputs.get("Alpha")
            if al is not None and not al.is_linked:
                return float(al.default_value)
    return 1.0


def _glass_alpha(m):
    """ガラス・薄いアルファの材質の濃さ(0..1、正面から見たとき)。縁は描く側で映り込みとして濃くする"""
    # 透き通るガラスは 0.55(Blender の EEVEE の窓は灰色に映り込み、中はうっすら)、粗い(すりガラス・ランプの笠)ほど濃く。透過の割合が低いほど濃く
    for n in m.node_tree.nodes:
        if n.type == "BSDF_PRINCIPLED" and n.outputs[0].is_linked:
            al = n.inputs.get("Alpha")
            if al is not None and not al.is_linked and al.default_value < 0.999:
                return float(al.default_value)
            tw = n.inputs.get("Transmission Weight") or n.inputs.get("Transmission")
            ro = n.inputs.get("Roughness")
            r_ = float(ro.default_value) if ro is not None and not ro.is_linked else 0.0
            if tw is not None and not tw.is_linked:
                return float(min(0.85, 1.0 - 0.45 * tw.default_value + 0.5 * r_))
        if n.type in ("BSDF_GLASS", "BSDF_REFRACTION") and n.outputs[0].is_linked:
            ro = n.inputs.get("Roughness")
            r_ = float(ro.default_value) if ro is not None and not ro.is_linked else 0.0
            return float(min(0.85, 0.55 + 0.5 * r_))
    return 0.55


def _glass(m, leaf, noline=True):
    """ガラス(種類 3、絵の番号の代わりに 濃さ 0..255 | 256 = 線の段で描かない)。薄すぎる物と FPR_GLASS=0 は前のとおり描かない。
    DITHERED の透過のガラス(車の窓)は、Blender の FreePencil では線の段で不透明の面(中の座席の線は出ない)なので noline=False。
    BLENDED・アルファで透ける物は線の段に出ない(前は描かなかった)ので noline=True"""
    if not GLASS or _eye_glass(m):
        return (1, None, leaf)
    a = _glass_alpha(m)
    if a < 0.03:
        return (1, None, leaf)
    return (3, int(round(min(a, 1.0) * 255)) | (256 if noline else 0), False)


def _mmd_cut(m):
    """mmd_tools の材質(MMDShaderDev のグループ)。Alpha の入口が 0 に近ければ描かない、Base Alpha に絵のアルファが
    じかにつながっていれば、その絵で抜く(種類 2)。前は Principled しか見ず、前髪の影(hairShadow)や照れ(tere)の
    半透明の板が不透明に描かれて、額に赤茶の板が出た。Math を通す物(顔・髪のアルファの手直し)は今までどおり不透明"""
    if m.name in _mmd_cache:
        return _mmd_cache[m.name]
    r = None
    for n in m.node_tree.nodes:
        # VRM / VRoid の MToon(VRM アドオンのグループ): 絵のアルファ(> CutoffRate)を MainTextureAlpha に通して切り抜く。
        # 前は読まず不透明で描き、抜く所の色(黒)が襟・裾のレース・袖口の縁に出た(2026-12-02 赤い髪の子)
        if n.type == "GROUP" and n.node_tree is not None and n.node_tree.name.startswith("MToon"):
            ma = n.inputs.get("MainTextureAlpha")
            if ma is not None and ma.is_linked:
                im, sn = _upstream_image(ma)
                if im is not None and sn == "Alpha":
                    t_ = _texture(im, "Alpha", False)
                    if t_ is not None:
                        r = (2, t_, False)
                        print("@@fpr_mtoon_cut", m.name, im.image.name, flush=True)
            break
        if n.type != "GROUP" or n.node_tree is None or not n.node_tree.name.startswith("MMDShader"):
            continue
        al = n.inputs.get("Alpha")
        if al is not None and not al.is_linked and al.default_value < 0.03:
            r = (1, None, False)
            break
        ba = n.inputs.get("Base Alpha")
        if ba is not None and ba.is_linked:
            lk = ba.links[0]
            if lk.from_node.type == "TEX_IMAGE" and lk.from_node.image is not None and lk.from_socket.name == "Alpha":
                t_ = _texture(lk.from_node, "Alpha", False)
                if t_ is not None:
                    r = (2, t_, False)
                    print("@@fpr_mmd_cut", m.name, lk.from_node.image.name, flush=True)
        break
    _mmd_cache[m.name] = r
    return r


_mmd_cache = {}


def mat_class(m):
    """(種類, 絵の番号, 葉か)。種類 0 = 不透明, 1 = 描かない, 2 = 絵で抜く, 3 = ガラス(絵の番号 = 濃さ 0..255)"""
    if m is None:
        return (0, None, False)
    if m.name in mat_cache:
        return mat_cache[m.name]
    r = (0, None, False)
    if m.use_nodes and m.node_tree is not None:
        nodes = m.node_tree.nodes
        leaf = any(n.type == "OUTPUT_AOV" and n.aov_name == "fp_leaf" for n in nodes) or m.name in fpr_prep.HAIR_MATS   # 毛も葉と同じかたまりの縁(葉の材質が別にある場面では、葉のかたまりの切り替えは場面の設定のまま)
        blended = getattr(m, "surface_render_method", None) == "BLENDED" or getattr(m, "blend_method", "") == "BLEND"
        r = (0, None, leaf)
        hop = _hair_opacity(m) if m.name in fpr_prep.HAIR_MATS else None
        if hop is not None:
            print("@@fpr_hair_alpha", m.name, round(float(np.min(hop)), 3), round(float(np.mean(hop)), 3), round(float(np.max(hop)), 3), flush=True)
        if hop is not None:          # 毛(fpr_prep で三角柱にした物): 透ける割合を毛の UV(u 根元から先、v 1 本ごとの乱数)の絵で切り抜く
            # 割合を「その毛が出る確からしさ」にする: 1 本ごとの乱数の値 t が割合より小さい所だけ描く。
            # 半分透ける眉(EEVEE で 0.43)は毛の 4 割だけが出て間から肌が見え、根元で薄れる毛は 1 本ずつ違う所から出る。
            # 毛の色の乱数(v)と揃わないよう、t は v を混ぜ直した値
            hv = np.broadcast_to(np.asarray(hop, np.float32), (CEL_TEX, CEL_TEX))
            v = (np.arange(CEL_TEX, dtype=np.float32) + 0.5) / CEL_TEX
            t = np.modf(np.sin(v * 12.9898 + 4.1414) * 43758.5453)[0]
            t = np.abs(t)[:, None]
            cut = (hv > t).astype(np.float32)
            if cut.max() < 0.5:
                r = (1, None, leaf)
            elif cut.min() < 0.5:
                r = (2, _push_alpha(cut), leaf)
            # 眉・まつ毛の毛(FreePencil が顔の部品と見る材質): 線を出さない。かたまりの縁で囲むと薄い色の塊に見え、
            # 毛ごとに線を出すと真っ黒になる。線は下の肌から出し、毛はセルの色だけで描く(Blender の眉にも縁は無い)
            fm = False
            if _FP is not None:
                try:
                    fm = bool(_FP.is_face_material(m))
                except Exception:
                    fm = False
            if r[0] == 2 and (fm or m.name in HAIR_NOLINE):
                mat_noline.add(m.name)
                print("@@fpr_hair_noline", m.name, flush=True)
        elif (blended or (GLASS and not _textured_base(m))) and _is_glass(m):   # DITHERED の透過 1 のガラス(車の窓など)も。絵の色の布(ランプの傘)は除く
            r = _glass(m, leaf, noline=blended or _const_alpha(m) < 0.5)      # ガラス(透過・薄いアルファ): 後ろが透けて見える半透明(描く側で最後に重ねる)
        elif _mmd_cut(m) is not None:   # MMD(mmd_tools): 絵のアルファを MMDShaderDev の Base Alpha に通して透かす重ね(前髪の影・照れ・涙)
            r = _mmd_cut(m)
        else:                        # 髪・まゆげなどの半透明: 絵のアルファがあれば切り抜き、なければ不透明
            for n in nodes:
                if n.type == "BSDF_PRINCIPLED" and n.inputs["Alpha"].is_linked:
                    ar = _alpha_ramp(n.inputs["Alpha"])
                    if ar is not None:   # 白地の写真をランプで抜く葉(19 の台所の Leaves): 前はランプを通さず葉が抜けて白地が残った
                        t_ = _texture(ar[0], "Color", False, ar[1])
                        if t_ is not None:
                            r = (2, t_, leaf)
                        break
                    im, sn = _upstream_image(n.inputs["Alpha"])
                    if im is not None:
                        t_ = _texture(im, "Alpha" if sn == "Alpha" else "Color", False)
                        if t_ is not None:
                            r = (2, t_, leaf)
                    break
                if n.type == "BSDF_PRINCIPLED" and n.inputs["Alpha"].default_value < 0.5:
                    r = _glass(m, leaf)
            if r[0] == 0:
                for n in nodes:
                    if n.type != "BSDF_TRANSPARENT":
                        continue
                    outs = [lk.to_node for lk in n.outputs[0].links]
                    mix = [o for o in outs if o.type == "MIX_SHADER"]
                    if not mix:
                        if outs:
                            r = (1, None, leaf)   # 透明だけ: 描かない
                        continue
                    mx = mix[0]
                    fac = mx.inputs[0]
                    im, sn = _upstream_image(fac) if fac.is_linked else (None, None)
                    if im is not None:
                        slot1 = any(lk.from_node == n for lk in mx.inputs[1].links)
                        t_ = _texture(im, "Alpha" if sn == "Alpha" else "Color", not slot1)
                        if t_ is not None:
                            r = (2, t_, leaf)
                    elif fac.is_linked and _view_dependent(fac):
                        r = _glass(m, leaf)       # 向き(Facing)などで透ける HASHED のガラス
                    # 中身の無い絵・毛の根元から先への割合などで透けるもの: 不透明で描く(Blender も空の絵はアルファ 1)
                    break
    if m.name in fpr_prep.WHISKER_MATS:     # ひげ: 線を出さない(細い線そのものを色で描く。縁やかたまりの線は付けない)
        mat_noline.add(m.name)
        print("@@fpr_whisker_noline", m.name, flush=True)
    if r[0] == 2 and r[1] is not None and not r[2] and m.name not in fpr_prep.HAIR_MATS:
        # ほとんど抜けない絵(敷物の編み目の小さな穴): 不透明で描く。穴 1 つずつに線が出て黒い斑になった。
        # Blender でも小さな穴は床がほとんど見えず、編み目の陰に見える
        op = float((textures[r[1]] >= 128).mean())
        if op >= FINE_CUT:
            print("@@fpr_fine_cut_opaque", m.name, round(op, 3), flush=True)
            r = (0, None, r[2])
    mat_cache[m.name] = r
    mat_stats[["opaque", "skip", "cut", "glass"][r[0]]].append(m.name) if r[0] else None
    if r[2]:
        mat_stats["leaf"].append(m.name)
    return r


# ---- セル(v6): 材質の地の色・顔の印。FreePencil のセルは「拡散の色 + 発光 + 金属」のパス = Principled の地の色 + 発光 ----
def _cel_tex_size():
    if os.environ.get("FPR_CEL_TEX"):
        return int(os.environ["FPR_CEL_TEX"])
    mats = {s_.material.name for o in sc.objects if o.type == "MESH" and not o.hide_render for s_ in o.material_slots if s_.material}
    n = len(mats)
    return 1024 if n <= 48 else (512 if n <= 160 else 256)


CEL_TEX = _cel_tex_size()
print("@@fpr_cel_tex", CEL_TEX, flush=True)
cel_textures = []    # RGBA8(sRGB で詰める。描画側は _SRGB で読んで線形に)、Blender の並び = 下の行から
cel_tex_key = {}
cel_mats = [dict(color=(0.8, 0.8, 0.8), emit=(0.0, 0.0, 0.0), tex=0xFFFF, face=0, name="(none)")]   # 0 = 材質なし(Blender の既定)
cel_key = {}
_FP = next((m for n, m in sys.modules.items() if n.endswith(("freepencil3.cel_shade", "freepencil2.cel_shade"))), None)
if _FP is not None:
    try:
        _FP.mark_face_objects(bpy.context.scene)   # 材質の名前で分からない顔の物に fp_face(FreePencil がセルを立てるときと同じ)
    except Exception as e:
        print("@@cel mark_face_objects failed", e)


_cel_lin = {}


def _img_linear(img):
    """絵を CEL_TEX x CEL_TEX の線形 RGBA(float)に縮める(Blender の並び = 下の行から)。"""
    if img is None:
        return None
    if img.name in _cel_lin:
        return _cel_lin[img.name]
    w, h = img.size
    if w == 0 or h == 0:
        _cel_lin[img.name] = None
        return None
    px = np.empty(w * h * 4, np.float32)
    try:
        img.pixels.foreach_get(px)
    except Exception:
        _cel_lin[img.name] = None
        return None
    px = px.reshape(h, w, 4)
    ys = np.minimum(((np.arange(CEL_TEX) + 0.5) * h / CEL_TEX).astype(int), h - 1)
    xs = np.minimum(((np.arange(CEL_TEX) + 0.5) * w / CEL_TEX).astype(int), w - 1)
    if h >= CEL_TEX and w >= CEL_TEX and h % CEL_TEX == 0 and w % CEL_TEX == 0:
        a = px.reshape(CEL_TEX, h // CEL_TEX, CEL_TEX, w // CEL_TEX, 4).mean((1, 3))
    else:
        a = px[ys][:, xs]
    a = a.copy()
    # Blender の pixels は sRGB の絵でも線形に直した値(float の絵以外は「表示の値」なので直す)
    if img.colorspace_settings.name == "sRGB" and not img.is_float:
        c = np.clip(a[..., :3], 0, None)
        a[..., :3] = np.where(c <= 0.04045, c / 12.92, np.power((c + 0.055) / 1.055, 2.4))
    _cel_lin[img.name] = a
    return a


def _pack_cel_tex(key, rgba):
    """線形 RGBA を sRGB の 8 ビットにして絵の表に足す。"""
    if key in cel_tex_key:
        return cel_tex_key[key]
    rgb = np.clip(rgba[..., :3], 0, None)
    rgb = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * np.power(rgb, 1 / 2.4) - 0.055)
    out = np.concatenate([rgb, rgba[..., 3:4]], -1)
    cel_textures.append(np.clip(out * 255 + 0.5, 0, 255).astype(np.uint8))
    cel_tex_key[key] = len(cel_textures) - 1
    return cel_tex_key[key]


def _cel_texture(node):
    a = _img_linear(node.image)
    return None if a is None else _pack_cel_tex(node.image.name, a)


# ---- 地の色を絵の座標の上で計算する(Mix・反転・ガンマ・明るさ・色相彩度・グループの入口)----
# 値は (色 float3 または (N,N,3), alpha) 。UV 以外に頼る入力(属性・ノイズ等)は 0.5 / 既定値で近似する
def _mix_blend(bt, A, B):
    if bt == "MULTIPLY":
        return A * B
    if bt == "ADD":
        return A + B
    if bt == "SUBTRACT":
        return A - B
    if bt == "SCREEN":
        return 1 - (1 - A) * (1 - B)
    if bt == "DARKEN":
        return np.minimum(A, B)
    if bt == "LIGHTEN":
        return np.maximum(A, B)
    if bt == "DIFFERENCE":
        return np.abs(A - B)
    if bt == "OVERLAY":
        return np.where(A < 0.5, 2 * A * B, 1 - 2 * (1 - A) * (1 - B))
    if bt == "DIVIDE":
        return np.where(np.abs(B) > 1e-6, A / np.where(np.abs(B) > 1e-6, B, 1), 0)
    return B


def _ev_val(sock, depth=0):
    """数の入力。絵の明るさ・定数。その他は既定値。"""
    if not sock.is_linked:
        v = getattr(sock, "default_value", 0.5)
        try:
            return float(v)
        except TypeError:
            return float(np.mean(list(v)[:3]))
    lk = sock.links[0]
    n, os_ = lk.from_node, lk.from_socket
    if n.type == "REROUTE":
        return _ev_val(n.inputs[0], depth + 1)
    if n.type == "TEX_IMAGE":
        a = _img_linear(n.image)
        if a is not None:
            return a[..., 3] if os_.name == "Alpha" else a[..., :3].mean(-1)
    if n.type == "VALUE":
        return float(n.outputs[0].default_value)
    if n.type == "HAIR_INFO":     # 毛のメッシュの UV(fpr_prep): u = 根元から先への割合、v = 1 本ごとの乱数
        g = (np.arange(CEL_TEX, dtype=np.float32) + 0.5) / CEL_TEX
        if os_.name == "Intercept":
            return np.broadcast_to(g[None, :], (CEL_TEX, CEL_TEX)).copy()
        if os_.name == "Random":
            return np.broadcast_to(g[:, None], (CEL_TEX, CEL_TEX)).copy()
        return 0.5
    if n.type in ("VALTORGB", "MIX", "MIX_RGB", "INVERT", "GAMMA", "BRIGHTCONTRAST", "HUE_SAT") and depth < 8:   # 色を数として使う(ランプの白黒・絵のガンマなど)
        c, _a = _ev_col(sock, depth + 1)
        return np.asarray(c, np.float32).mean(-1) if np.ndim(c) == 3 else float(np.mean(c))
    if n.type in ("TEX_NOISE", "TEX_VORONOI", "TEX_WAVE", "TEX_MUSGRAVE"):
        return 0.5
    if n.type == "AMBIENT_OCCLUSION":     # AO はかけない = 1
        return 1.0
    if n.type == "MATH" and depth < 8:
        x = _ev_val(n.inputs[0], depth + 1)
        y = _ev_val(n.inputs[1], depth + 1)
        op = n.operation
        r = {"MULTIPLY": lambda: x * y, "ADD": lambda: x + y, "SUBTRACT": lambda: x - y,
             "GREATER_THAN": lambda: (np.asarray(x) > y).astype(np.float32), "LESS_THAN": lambda: (np.asarray(x) < y).astype(np.float32),
             "MINIMUM": lambda: np.minimum(x, y), "MAXIMUM": lambda: np.maximum(x, y)}.get(op)
        if r is not None:
            v = r()
            return np.clip(v, 0, 1) if n.use_clamp else v
    return 0.5


def _ev_col(sock, depth=0):
    """色の入力 -> (rgb, alpha)。rgb は float3 か (N,N,3)。"""
    if not sock.is_linked:
        v = getattr(sock, "default_value", (0.8, 0.8, 0.8, 1.0))
        try:
            v = list(v)
        except TypeError:
            v = [float(v)] * 3
        return np.array((v + [1.0, 1.0, 1.0])[:3], np.float32), 1.0
    if depth > 12:
        return np.array((0.8, 0.8, 0.8), np.float32), 1.0
    lk = sock.links[0]
    n, os_ = lk.from_node, lk.from_socket
    t = n.bl_idname
    if t == "NodeReroute":
        return _ev_col(n.inputs[0], depth + 1)
    if t == "ShaderNodeTexImage":
        a = _img_linear(n.image)
        if a is None:
            return np.array((0.8, 0.8, 0.8), np.float32), 1.0
        if os_.name == "Alpha":
            return np.repeat(a[..., 3:4], 3, -1), 1.0
        return a[..., :3], a[..., 3]
    if t == "ShaderNodeRGB":
        return np.array(list(n.outputs[0].default_value)[:3], np.float32), 1.0
    if t == "ShaderNodeValue":
        return np.array([n.outputs[0].default_value] * 3, np.float32), 1.0
    if t in ("ShaderNodeMix", "ShaderNodeMixRGB"):
        if t == "ShaderNodeMix":
            if n.data_type != "RGBA":
                return _ev_col(n.inputs[6] if n.data_type == "RGBA" else [i for i in n.inputs if i.enabled][1], depth + 1)
            fs, As, Bs = n.inputs["Factor"] if n.inputs[0].enabled else n.inputs[1], n.inputs[6], n.inputs[7]
            bt, clamp = n.blend_type, n.clamp_result
        else:
            fs, As, Bs = n.inputs[0], n.inputs[1], n.inputs[2]
            bt, clamp = n.blend_type, n.use_clamp
        f = np.clip(np.asarray(_ev_val(fs, depth + 1), np.float32), 0, 1)
        (A, aa), (B, _ba) = _ev_col(As, depth + 1), _ev_col(Bs, depth + 1)
        f3 = f[..., None] if np.ndim(f) == 2 else f
        r = A * (1 - f3) + _mix_blend(bt, A, B) * f3 if bt != "MIX" else A * (1 - f3) + B * f3
        if clamp:
            r = np.clip(r, 0, 1)
        return r.astype(np.float32), aa
    if t == "ShaderNodeInvert":
        (c, a), f = _ev_col(n.inputs["Color"], depth + 1), _ev_val(n.inputs["Fac"], depth + 1)
        f3 = f[..., None] if np.ndim(f) == 2 else f
        return c * (1 - f3) + (1 - c) * f3, a
    if t == "ShaderNodeGamma":
        c, a = _ev_col(n.inputs["Color"], depth + 1)
        return np.power(np.clip(c, 0, None), float(_ev_val(n.inputs["Gamma"]) if np.ndim(_ev_val(n.inputs["Gamma"])) == 0 else 1.0)), a
    if t == "ShaderNodeBrightContrast":
        c, a = _ev_col(n.inputs["Color"], depth + 1)
        br, ct = float(np.mean(_ev_val(n.inputs["Bright"]))), float(np.mean(_ev_val(n.inputs["Contrast"])))
        aa_, bb_ = 1 + ct, br - ct * 0.5
        return np.maximum(aa_ * c + bb_, 0), a
    if t == "ShaderNodeHueSaturation":
        c, a = _ev_col(n.inputs["Color"], depth + 1)
        hue, sat, val = (float(np.mean(_ev_val(n.inputs[k]))) for k in ("Hue", "Saturation", "Value"))
        fac = float(np.mean(_ev_val(n.inputs["Fac"])))
        import colorsys
        cc = np.broadcast_to(c, (CEL_TEX, CEL_TEX, 3)) if np.ndim(c) == 1 else c
        mx, mn = cc.max(-1), cc.min(-1)
        v = mx
        s_ = np.where(mx > 1e-6, (mx - mn) / np.maximum(mx, 1e-6), 0)
        d = np.maximum(mx - mn, 1e-6)
        r_, g_, b_ = cc[..., 0], cc[..., 1], cc[..., 2]
        h = np.where(mx == r_, ((g_ - b_) / d) % 6, np.where(mx == g_, (b_ - r_) / d + 2, (r_ - g_) / d + 4)) / 6
        h = (h + hue - 0.5) % 1.0
        s_ = np.clip(s_ * sat, 0, 1)
        v = v * val
        i = np.floor(h * 6)
        ff = h * 6 - i
        p_, q_, t_ = v * (1 - s_), v * (1 - s_ * ff), v * (1 - s_ * (1 - ff))
        i = i.astype(int) % 6
        out = np.stack([np.choose(i, [v, q_, p_, p_, t_, v]), np.choose(i, [t_, v, v, q_, p_, p_]), np.choose(i, [p_, p_, t_, v, v, q_])], -1)
        return (cc * (1 - fac) + out * fac).astype(np.float32), a
    if t == "ShaderNodeSeparateColor" or t == "ShaderNodeRGBToBW":
        c, a = _ev_col(n.inputs[0], depth + 1)
        l = (c * np.array((0.2126, 0.7152, 0.0722), np.float32)).sum(-1)
        return np.repeat(np.asarray(l)[..., None], 3, -1) if np.ndim(l) else np.array([l] * 3, np.float32), a
    if t == "ShaderNodeValToRGB":   # カラーランプ: 入力が絵なら点ごと、定数(ノイズ等は 0.5)なら 1 つ
        f = _ev_val(n.inputs[0], depth + 1)
        cr = n.color_ramp
        if np.ndim(f) == 0:
            c = cr.evaluate(min(max(float(f), 0.0), 1.0))
            return np.array(list(c)[:3], np.float32), 1.0
        el = sorted(cr.elements, key=lambda e: e.position)
        xs = np.array([e.position for e in el], np.float32)
        cs = np.array([list(e.color)[:3] for e in el], np.float32)
        f = np.clip(np.asarray(f, np.float32), 0, 1)
        if cr.interpolation == "CONSTANT":
            k = np.clip(np.searchsorted(xs, f, side="right") - 1, 0, len(xs) - 1)
            return cs[k], 1.0
        return np.stack([np.interp(f, xs, cs[:, i]) for i in range(3)], -1).astype(np.float32), 1.0
    if t == "ShaderNodeAmbientOcclusion":   # AO はかけない(地の色だけ)
        return _ev_col(n.inputs["Color"], depth + 1)
    if t == "ShaderNodeVertexColor" or t == "ShaderNodeAttribute":
        return np.array((1.0, 1.0, 1.0), np.float32), 1.0
    # 分からないノード: 上流の最初の絵(あれば)。なければ 0.8 の灰色
    im, _sn = _upstream_image(sock)
    if im is not None:
        a = _img_linear(im.image)
        if a is not None:
            return a[..., :3], a[..., 3]
    return np.array((0.8, 0.8, 0.8), np.float32), 1.0


# グループの殻(MMD・MToon・車の塗装など)で地の色になる入口。(色の入口, 掛ける色の入口)
_GROUP_BASE = (("Base Tex", None), ("MainTexture", "DiffuseColor"), ("Base Color", None), ("Color", None),
               ("BaseColor", None), ("Albedo", None), ("Diffuse", None), ("Diffuse Color", None))


def _sss_weight(b):
    """肌(Subsurface)の重み 0..1。絵でつないであれば、絵の中の肌の所(0.05 より上)の平均。"""
    ws = b.inputs.get("Subsurface Weight") if b.type == "BSDF_PRINCIPLED" else None
    if b.type == "SUBSURFACE_SCATTERING":
        return 1.0
    if ws is None:
        return 0.0
    if not ws.is_linked:
        return min(float(ws.default_value), 1.0)
    v = np.asarray(_ev_val(ws), np.float32)
    on = v[v > 0.05] if np.ndim(v) else (v if v > 0.05 else np.zeros(0, np.float32))
    return min(float(np.mean(on)), 1.0) if np.size(on) else 0.0


SSS_DESAT = float(os.environ.get("FPR_SSS_DESAT", "0.25"))
SSS_LIFT = float(os.environ.get("FPR_SSS_LIFT", "0.10"))


def _sss_albedo(b, rgb):
    """肌(Subsurface)の地の色: 中で散った光で明るく見えるのを、絵に先に入れておく(ゲームの肌と同じ)。
    影は肌の印(face の 2)を見て、紫に寄せず肌の色のまま暗くする(cel_cs.hlsl)。灰へ寄せすぎると
    影の紫と合わさって赤紫の肌になった(カウボーイ)ので、淡くするのは少しだけ。明るくは掛け算で(白を足すと桃色に寄る)。"""
    w = _sss_weight(b)
    if w < 0.05:
        return rgb
    rgb = np.asarray(rgb, np.float32)
    lum = rgb[..., :3] @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    out = rgb.copy()
    out[..., :3] = rgb[..., :3] + (lum[..., None] - rgb[..., :3]) * (SSS_DESAT * w)   # 少し淡く
    out[..., :3] = np.minimum(out[..., :3] * (1.0 + SSS_LIFT * 4.0 * w), 1.0)          # 明るく(色合いは変えない)
    return out


def _uv_of(sock):
    """地の色の絵が読む UV の名前(UV Map ノード)。無ければ ""(描く UV)。"""
    im, _sn = _upstream_image(sock)
    if im is None:
        return ""
    st, seen = [lk.from_node for lk in im.inputs["Vector"].links], set()
    while st:
        x = st.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type == "UVMAP":
            return x.uv_map
        if x.type in ("TEX_COORD", "ATTRIBUTE"):
            return ""
        st += [lk.from_node for s_ in x.inputs for lk in s_.links]
    return ""


def _uses_hair_info(sock):
    """地の色が毛の情報(Curves Info / Hair Info)を読むか。読むなら毛の UV(根元から先・1 本ごとの乱数)で焼いた絵のまま"""
    st, seen = [lk.from_node for lk in sock.links], set()
    while st:
        x = st.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type in ("HAIR_INFO", "PARTICLE_INFO"):
            return True
        st += [lk.from_node for s_ in x.inputs for lk in s_.links]
    return False


def _surface_bsdf(m):
    out = _eevee_output(m.node_tree)
    st = [lk.from_node for lk in out.inputs["Surface"].links] if out else []
    seen = set()
    while st:
        x = st.pop(0)
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type in ("BSDF_PRINCIPLED", "BSDF_DIFFUSE", "EMISSION", "BSDF_TOON", "BSDF_GLOSSY", "BSDF_GLASS",
                      "BSDF_METALLIC", "BSDF_HAIR_PRINCIPLED", "BSDF_HAIR", "BSDF_SHEEN", "SUBSURFACE_SCATTERING"):
            return x
        if x.type == "GROUP" and any(x.inputs.get(k) is not None for k, _m in _GROUP_BASE):
            return x
        if x.type == "MIX_SHADER":
            # 混ぜる割合の大きい側を先に見る(割合の絵の平均)。前から順に見ると、ほとんど混ざらない側の BSDF を拾った
            # (キッチンの壁: 黒い Diffuse をコンクリートの絵の割合でわずかに混ぜる材質で、壁が真っ黒)
            try:
                f = float(np.mean(_ev_val(x.inputs[0])))
            except Exception:
                f = 0.5
            sh = [lk.from_node for lk in x.inputs[1].links], [lk.from_node for lk in x.inputs[2].links]
            od = (sh[1] + sh[0]) if f > 0.5 else (sh[0] + sh[1])
            # 透ける側(ガラス・透過 1 の Principled)は後回し: 地の色は見えない(車の窓: 白い透過ガラス 9 割 + 灰色の Glossy で、Blender は灰色)
            def _thru(y):
                if y.type in ("BSDF_GLASS", "BSDF_REFRACTION", "BSDF_TRANSPARENT"):
                    return True
                if y.type == "BSDF_PRINCIPLED":
                    tw = y.inputs.get("Transmission Weight") or y.inputs.get("Transmission")
                    return tw is not None and not tw.is_linked and tw.default_value >= 0.5
                return False
            st += [y for y in od if not _thru(y)] + [y for y in od if _thru(y)]
            continue
        st += [lk.from_node for s_ in x.inputs for lk in s_.links]
    return None


# 場面専用の色の手直し: 環境変数 FPR_COLOR_MUL = JSON ファイル {"材質名の頭": 倍率}(例: 渋谷のアスファルトを暗く)
COLOR_MUL = {}
if os.environ.get("FPR_COLOR_MUL"):
    COLOR_MUL = json.load(open(os.environ["FPR_COLOR_MUL"], encoding="utf-8"))
    print("@@fpr_color_mul", COLOR_MUL, flush=True)


def cel_mat(m, ob):
    """セルの材質の番号。地の色(絵があれば絵)・発光・顔の印。"""
    face_ob = 1 if (ob is not None and float(ob.get("fp_face", 0) or 0) > 0.5) else 0
    key = (m.name if m is not None else None, face_ob)
    if key in cel_key:
        return cel_key[key]
    d = dict(color=(0.8, 0.8, 0.8), emit=(0.0, 0.0, 0.0), tex=0xFFFF, face=face_ob, name=m.name if m else "(none)")
    if m is not None:
        if _FP is not None:
            try:
                d["face"] = 1 if (face_ob or (_FP.is_face_material(m) and m.name not in fpr_prep.HAIR_MATS)) else 0   # 毛(三角柱にした眉・ひげ)は肌でないので影を受ける
            except Exception:
                pass
        d["color"] = tuple(m.diffuse_color[:3])
        if m.use_nodes and m.node_tree is not None:
            b = _surface_bsdf(m)
            if b is not None:
                cs, mul = None, None
                if b.type == "GROUP":
                    for k, mk in _GROUP_BASE:
                        if b.inputs.get(k) is not None:
                            cs, mul = b.inputs[k], (b.inputs.get(mk) if mk else None)
                            break
                else:
                    cs = b.inputs.get("Base Color") or b.inputs.get("Color")
                if cs is not None:
                    d["uv"] = _uv_of(cs)
                    d["hair_info"] = _uses_hair_info(cs)
                    rgb, alpha = _ev_col(cs)
                    if mul is not None:
                        rgb = rgb * _ev_col(mul)[0]
                    rgb = _sss_albedo(b, rgb)
                    if not (d["face"] & 1) and (_sss_weight(b) >= 0.05 or CEL_SKIN):   # FPR_CEL_SKIN: 写真から作った体など、全部の材質を肌の影に
                        d["face"] |= 2       # 肌の印: 影を肌の色のまま暗く(cel_cs.hlsl の CSCelCompose)
                    if np.ndim(rgb) == 3 or np.ndim(alpha) == 2:
                        rgba = np.concatenate([np.broadcast_to(rgb, (CEL_TEX, CEL_TEX, 3)),
                                               np.broadcast_to(np.asarray(alpha, np.float32)[..., None] if np.ndim(alpha) else np.float32(alpha), (CEL_TEX, CEL_TEX, 1))], -1)
                        d["tex"] = _pack_cel_tex(("mat", m.name), rgba)
                        d["color"] = (1.0, 1.0, 1.0)
                    else:
                        d["color"] = tuple(float(x) for x in rgb[:3])
                if b.type == "GROUP":
                    pass
                elif b.type == "EMISSION":
                    # 光る物(看板・画面): 色(絵なら絵)をそのまま、いつも日なた(顔の印 = 影を付けない)
                    st = b.inputs.get("Strength")
                    k = float(st.default_value) if (st is not None and not st.is_linked) else 1.0
                    rgb, alpha = _ev_col(b.inputs["Color"])
                    rgb = np.clip(rgb, 0, 1)   # 強さは掛けない(掛けると白く飛ぶ)。色そのもの
                    d["emit"] = (0.0, 0.0, 0.0)
                    if np.ndim(rgb) == 3:
                        rgba = np.concatenate([rgb, np.broadcast_to(np.asarray(alpha, np.float32)[..., None] if np.ndim(alpha) else np.float32(1.0), (CEL_TEX, CEL_TEX, 1))], -1)
                        d["tex"], d["color"] = _pack_cel_tex(("emit", m.name), rgba), (1.0, 1.0, 1.0)
                    else:
                        d["color"] = tuple(float(x) for x in rgb[:3])
                    d["face"] = 1
                else:
                    ec_, es_ = b.inputs.get("Emission Color"), b.inputs.get("Emission Strength")
                    if ec_ is not None and es_ is not None and ec_.is_linked and not es_.is_linked and es_.default_value > 0.5:
                        rgb, alpha = _ev_col(ec_)
                        rgb = np.clip(rgb, 0, 1)
                        if np.ndim(rgb) == 3:
                            rgba = np.concatenate([rgb, np.ones((CEL_TEX, CEL_TEX, 1), np.float32)], -1)
                            d["tex"], d["color"] = _pack_cel_tex(("emit", m.name), rgba), (1.0, 1.0, 1.0)
                        else:
                            d["color"] = tuple(float(x) for x in rgb[:3])
                        d["face"] = 1
                    ec, es = b.inputs.get("Emission Color"), b.inputs.get("Emission Strength")
                    if ec is not None and es is not None and not ec.is_linked and not es.is_linked and es.default_value > 0:
                        d["emit"] = tuple(c * es.default_value for c in ec.default_value[:3])
    for pre, mul in COLOR_MUL.items():   # 場面ごとの色の手直し(名前の頭が合う材質の色に掛ける)
        if d["name"].startswith(pre):
            d["color"] = tuple(float(c) * float(mul) for c in d["color"])
            break
    cel_mats.append(d)
    cel_key[key] = len(cel_mats) - 1
    return cel_key[key]


# ---- メッシュとインスタンス --------------------------------------------------
meshes = []          # dict(arrays)
mesh_key = {}        # 評価済みオブジェクトのポインタ -> 番号
instances = []       # (mesh_index, matrix 4x4 float32)
inst_obj = []        # インスタンスの元の物の名前(カットごとに隠す物を引く)
inst_keys = []       # コマが変わっても同じインスタンスを引けるキー(アニメの書き出しが使う)
skipped = {}
stats = {"tris": 0, "verts": 0, "corners": 0, "no_color": 0, "point_color": 0, "corner_color": 0}


def _arr(coll, attr, n, comps, dtype):
    a = np.empty(n * comps, dtype=dtype)
    if n:
        coll.foreach_get(attr, a)
    return a


def _is_char(o):
    """light_split のキャラ = 骨で動く物(humanoid.armature_of と同じ)。"""
    for m in getattr(o, "modifiers", ()):
        if m.type == "ARMATURE" and m.object is not None:
            return True
    p_ = o.parent
    while p_ is not None:
        if p_.type == "ARMATURE":
            return True
        p_ = p_.parent
    return False


CEL_SKIN = os.environ.get("FPR_CEL_SKIN", "0") == "1"   # 全部の材質を肌の影(色合いを変えずに暗く)。写真から作ったモデル(sel.json の fpr.skin)
NSMOOTH = float(os.environ.get("FPR_NSMOOTH", "0"))   # 陰影の法線をならす範囲(物の対角線に対する割合)。0 = ならさない
NSMOOTH_LOG = []


def _smooth_normals(me, ob, pos, cvert, nrm, nv, nc):
    """陰影に使う法線を、表面に沿って近くの頂点と平均してならす(スキャン・毛皮の細かい凸凹で影が斑になるのを防ぐ)。
    向きが大きく違う隣とは混ぜない(角は残す)。顔(FreePencil の顔の印)と、角ばった面(ローポリ)には触らない。"""
    name = ob.name if ob is not None else me.name
    if nv < 200 or len(me.edges) == 0:
        return nrm
    if ob is not None and float(ob.get("fp_face", 0) or 0) > 0.5:     # 顔(影の形を法線で作り込んでいる)
        NSMOOTH_LOG.append((name, "skip face"))
        return nrm
    vn = _arr(me.vertex_normals, "vector", nv, 3, np.float32).reshape(-1, 3)
    cn = nrm.reshape(-1, 3)
    cv = cvert.astype(np.int64)
    smooth_c = (cn * vn[cv]).sum(1) > 0.95          # 頂点の法線と同じ角(なめらかな面)だけ差し替える
    if smooth_c.mean() < 0.5:
        NSMOOTH_LOG.append((name, "skip faceted"))
        return nrm
    ed = _arr(me.edges, "vertices", len(me.edges), 2, np.int32).reshape(-1, 2).astype(np.int64)
    P = pos.reshape(-1, 3)
    diag = float(np.linalg.norm(P.max(0) - P.min(0))) + 1e-9
    el = float(np.linalg.norm(P[ed[:, 0]] - P[ed[:, 1]], axis=1).mean()) + 1e-12
    k = int(min(80, max(1, round((NSMOOTH * diag / el) ** 2))))
    a, b_ = ed[:, 0], ed[:, 1]
    w = np.clip(((vn[a] * vn[b_]).sum(1) - 0.6) / 0.4, 0, 1)   # 50 度ほどより違う隣とは混ぜない
    deg = np.bincount(a, w, nv) + np.bincount(b_, w, nv)
    n = vn.astype(np.float64)
    for _ in range(k):
        acc = np.empty_like(n)
        for j in range(3):
            acc[:, j] = np.bincount(a, w * n[b_, j], nv) + np.bincount(b_, w * n[a, j], nv)
        n = (n + acc) / (1.0 + deg)[:, None]
        n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
    out = cn.copy()
    out[smooth_c] = n[cv[smooth_c]].astype(np.float32)
    NSMOOTH_LOG.append((name, k))
    return out.reshape(-1)


# ---- 目の部品(白目の縁にも中にも線を出さない。線の段で目の近くの線を消す印 0x80000) ----
EYE_MASK = os.environ.get("FPR_EYE_MASK", "1") != "0"
_EYE_NAME = ("eye", "sclera", "iris", "pupil", "cornea", "白目", "瞳")
_EYE_NOT = ("brow", "bros", "lash", "lid", "shadow", "line", "socket", "眉", "まつ")
EYE_LOG = []


def _eye_name(nm):
    n = (nm or "").lower()
    return any(w in n for w in _EYE_NAME) and not any(w in n for w in _EYE_NOT)


def _eye_tris(ob, slots, cm, celmat, uv, tri, cvert, pos):
    """三角形ごとの「目の部品」(bool)。
    1) 材質か物の名前が目(sclera / iris / eye など。眉・まつ毛は除く)
    2) 顔の材質の中で、小さな島(つながった面のかたまり)のうち絵の色が白に近く彩度が低い面が 3 割以上のもの(白目)と、
       その白目の囲みの中にある小さな島(瞳・ハイライト)。目と肌が 1 つのメッシュ・1 つの材質でも選べる"""
    nt = len(celmat)
    eye = np.zeros(nt, bool)
    if not EYE_MASK or nt == 0:
        return eye
    obj_eye = ob is not None and _eye_name(ob.name)
    mi = None
    if len(slots):
        si_eye = np.array([obj_eye or (s_.material is not None and _eye_name(s_.material.name)) for s_ in slots], bool)
        if si_eye.any():
            # celmat は材質の番号(cm[slot])。番号から名前の目を引く
            eye_cm = set(int(cm[i]) for i in np.nonzero(si_eye)[0])
            eye |= np.isin(celmat, list(eye_cm))
            EYE_LOG.append((ob.name if ob is not None else "?", "name", int(eye.sum()), nt))
    elif obj_eye:
        eye[:] = True
    face_ob = ob is not None and float(ob.get("fp_face", 0) or 0) > 0.5
    _hair = ("hair", "髪", "bang", "fringe", "ahoge", "tail")
    facem = np.array([(bool(cel_mats[int(c)]["face"] & 1) or face_ob) and not any(w in cel_mats[int(c)]["name"].lower() for w in _hair)
                      for c in range(len(cel_mats))], bool)[celmat]   # 髪の材質は目にしない(房の白いハイライトを白目と取り違えた)
    if ob is not None and any(w in ob.name.lower() for w in _hair):
        facem[:] = False
    if not facem.any():
        return eye
    # 面の色(絵の UV の重心で読む。sRGB 0..1)
    t3 = tri.reshape(-1, 3)
    col = np.zeros((nt, 3), np.float32)
    for c in np.unique(celmat[facem]):
        d = cel_mats[int(c)]
        sel = np.nonzero(facem & (celmat == c))[0]
        if d["tex"] != 0xFFFF and uv is not None:
            u = uv.astype(np.float32).reshape(-1, 2)[t3[sel]].mean(1)
            tx = cel_textures[d["tex"]]
            ix = (np.mod(u[:, 0], 1.0) * CEL_TEX).astype(np.int32).clip(0, CEL_TEX - 1)
            iy = (np.mod(u[:, 1], 1.0) * CEL_TEX).astype(np.int32).clip(0, CEL_TEX - 1)
            col[sel] = tx[iy, ix, :3].astype(np.float32) / 255.0
        else:
            cc = np.clip(np.asarray(d["color"], np.float32), 0, 1)
            col[sel] = np.where(cc <= 0.0031308, cc * 12.92, 1.055 * np.power(cc, 1 / 2.4) - 0.055)
    mx, mn = col.max(1), col.min(1)
    white = facem & (mx > 0.72) & ((mx - mn) / np.maximum(mx, 1e-4) < 0.16)
    # 島: 同じ位置の頂点をつないだ面のかたまり
    vp = pos.reshape(-1, 3)
    _, wid = np.unique(np.round(vp / max(float(np.ptp(vp, 0).max()), 1e-6) * 2e5).astype(np.int64), axis=0, return_inverse=True)
    wid = wid.reshape(-1)
    fidx = np.nonzero(facem)[0]   # 顔の材質の面だけで島を作る
    tv = wid[cvert[t3[fidx]]]
    par = np.arange(int(wid.max()) + 1)

    def root(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for a_, b_ in ((0, 1), (1, 2)):
        for x, y in zip(tv[:, a_], tv[:, b_]):
            rx, ry = root(x), root(y)
            if rx != ry:
                par[rx] = ry
    comp = np.array([root(x) for x in tv[:, 0]])
    nface = len(fidx)
    ids, inv, cnt = np.unique(comp, return_inverse=True, return_counts=True)
    wcnt = np.bincount(inv, white[fidx].astype(np.int32), len(ids))
    small = cnt <= max(0.2 * nface, 1)
    is_w = small & (wcnt >= 0.3 * cnt)
    if os.environ.get("FPR_EYE_DEBUG"):
        cm_ = np.zeros((len(ids), 3)); np.add.at(cm_, inv, col[fidx]); cm_ /= cnt[:, None]
        cz = np.zeros((len(ids), 3)); np.add.at(cz, inv, vp[cvert[t3[fidx]]].mean(1)); cz /= cnt[:, None]
        for k in np.argsort(-cnt)[:40]:
            print("@@eyedbg", ob.name if ob is not None else "?", int(cnt[k]), int(wcnt[k]), np.round(cm_[k], 2).tolist(), np.round(cz[k], 3).tolist(), bool(is_w[k]), flush=True)
    # 白目 = 白い面のかたまり(白い面どうしだけでつなぐ)のうち、囲みの中に白くない小さな島(瞳)があるもの。
    # 白目が顔の肌と同じ島の一部でも選べる。歯(白いだけで中に瞳が無い)は選ばない
    cen = vp[cvert[t3[fidx]]].mean(1)
    lo = np.full((len(ids), 3), np.inf); hi = np.full((len(ids), 3), -np.inf)
    np.minimum.at(lo, inv, cen); np.maximum.at(hi, inv, cen)
    mid = (lo + hi) * 0.5
    iris = small & (wcnt < 0.3 * cnt)
    wf = white[fidx]
    wl = np.nonzero(wf)[0]
    par2 = np.arange(int(wid.max()) + 1)

    def root2(x):
        while par2[x] != x:
            par2[x] = par2[par2[x]]
            x = par2[x]
        return x
    for a_, b_ in ((0, 1), (1, 2)):
        for x, y in zip(tv[wl, a_], tv[wl, b_]):
            rx, ry = root2(x), root2(y)
            if rx != ry:
                par2[rx] = ry
    wc = np.array([root2(x) for x in tv[wl, 0]])
    fx0, fx1 = cen[:, 0].min(), cen[:, 0].max()
    fmid, fw = (fx0 + fx1) * 0.5, max(float(fx1 - fx0), 1e-6)   # 顔の材質の左右の中心と幅(物の座標。キャラは x で左右対称)
    mark_c = np.zeros(len(ids), bool)
    mark_t = np.zeros(len(fidx), bool)
    nw = 0
    for g in np.unique(wc):
        ti = wl[wc == g]
        if len(ti) > 0.2 * nface or len(ti) < 6:   # 白い面が少なすぎる(爪の先など)のは目にしない
            continue
        c0, c1 = cen[ti].min(0), cen[ti].max(0)
        # 目は左右に 1 対: 中心から外れた所にあり、顔の幅の 1/4 より小さい(口・歯は真ん中)
        if abs((c0[0] + c1[0]) * 0.5 - fmid) < 0.12 * fw or (c1 - c0).max() > 0.25 * fw:
            continue
        pad_ = (c1 - c0) * 0.1 + 1e-6
        inside = iris & np.all((mid >= c0 - pad_) & (mid <= c1 + pad_), 1) & np.all((hi - lo) <= (c1 - c0) * 1.5 + 1e-6, 1)
        own = np.unique(inv[ti])
        self_iris = any(small[k] and cnt[k] - wcnt[k] >= 0.1 * cnt[k] for k in own)   # 瞳も同じ小さな島(目玉)
        if os.environ.get("FPR_EYE_DEBUG"):
            print("@@eyecl", ob.name if ob is not None else "?", len(ti), np.round(c1 - c0, 4).tolist(), np.round((c0 + c1) / 2, 3).tolist(), int(inside.sum()), [int(cnt[k]) for k in np.nonzero(inside)[0]][:8], self_iris, flush=True)
        if inside.any() or self_iris:
            mark_t[ti] = True
            mark_c |= inside
            if self_iris:
                for k in own:
                    if small[k]:
                        mark_c[k] = True
            nw += 1
    if nw == 0:
        return eye
    eye[fidx] |= mark_t | mark_c[inv]
    EYE_LOG.append((ob.name if ob is not None else "?", nw, int(mark_c.sum()), int(eye.sum()), nt))
    return eye


def grab(me, ob=None):
    nv = len(me.vertices)
    nc = len(me.loops)
    tris = me.loop_triangles
    nt = len(tris)
    pos = _arr(me.vertices, "co", nv, 3, np.float32)
    cvert = _arr(me.loops, "vertex_index", nc, 1, np.uint32)
    tri = _arr(tris, "loops", nt, 3, np.uint32)
    uv = None
    tritex = None
    keep = None
    slots = getattr(ob, "material_slots", []) if ob is not None else []
    if nt and len(slots):
        cls = [mat_class(s_.material) for s_ in slots]
        if any(c[0] or c[2] for c in cls):
            # 0x40000 = ガラス(線の段と影では描かず、セルの段の最後に半透明で重ねる。20 ビットめから濃さ)
            mi = np.clip(_arr(tris, "material_index", nt, 1, np.int32), 0, len(cls) - 1)
            kind = np.array([c[0] for c in cls], np.int32)[mi]
            code = np.array([(0xFFFF | (0x20000 if c[1] & 256 else 0) | 0x40000 | ((c[1] & 255) << 20)) if c[0] == 3 else
                             ((c[1] if c[0] == 2 else 0xFFFF) | (0x10000 if c[2] else 0)
                              | (0x20000 if (s_.material is not None and s_.material.name in mat_noline) else 0)) if (c[0] == 2 or c[2]) else 0xFFFFFFFF
                             for c, s_ in zip(cls, slots)], np.uint64).astype(np.uint32)[mi]
            keep = kind != 1
            tri = tri.reshape(-1, 3)[keep].reshape(-1)
            code = code[keep]
            nt = int(keep.sum())
            stats["tris_skipped"] = stats.get("tris_skipped", 0) + int((~keep).sum())
            if (code != 0xFFFFFFFF).any():
                tritex = code
                lay = next((l for l in me.uv_layers if l.active_render), None) or (me.uv_layers[0] if len(me.uv_layers) else None)
                if lay is not None:
                    uv = _arr(lay.uv, "vector", nc, 2, np.float32).astype(np.float16)
                else:
                    uv = np.zeros(nc * 2, np.float16)
    # セル: 三角形ごとの材質(u16)、絵を使う材質があれば UV
    if len(slots):
        cm = np.array([cel_mat(s_.material, ob) for s_ in slots], np.uint16)
        mi_all = np.clip(_arr(me.loop_triangles, "material_index", len(me.loop_triangles), 1, np.int32), 0, len(cm) - 1)
        if keep is not None:          # 描かない三角形を除いた後に合わせる
            mi_all = mi_all[keep]
        celmat = cm[mi_all]
    else:
        celmat = np.full(nt, cel_mat(None, ob), np.uint16)
    if uv is None and len(celmat) and any(cel_mats[int(c)]["tex"] != 0xFFFF for c in np.unique(celmat)):
        lay = next((l for l in me.uv_layers if l.active_render), None) or (me.uv_layers[0] if len(me.uv_layers) else None)
        uv = _arr(lay.uv, "vector", nc, 2, np.float32).astype(np.float16) if lay is not None else np.zeros(nc * 2, np.float16)
    # 材質の絵が別の UV(UV Map ノード)を読むなら、その材質の面の角だけその UV に差し替える
    if uv is not None and len(slots) and len(me.uv_layers) > 1:
        want = {}
        for si, s_ in enumerate(slots):
            nm = cel_mats[int(cm[si])].get("uv", "") if len(cm) > si else ""
            if nm and nm in me.uv_layers and not me.uv_layers[nm].active_render:
                want[si] = nm
            # 毛(fpr_prep の三角柱): 地の色が体の絵(UV)なら、根元の体の UV で読む。絵で抜く毛(抜きの絵は毛の UV)と、
            # 色が毛の情報を読む材質はそのまま
            elif ("fpr_root_uv" in me.uv_layers and len(cm) > si and cel_mats[int(cm[si])]["tex"] != 0xFFFF
                  and not cel_mats[int(cm[si])].get("hair_info") and mat_class(s_.material)[0] == 0):
                want[si] = "fpr_root_uv"
        if want:
            np_ = len(me.polygons)
            pmi = _arr(me.polygons, "material_index", np_, 1, np.int32)
            ls = _arr(me.polygons, "loop_start", np_, 1, np.int32)
            lt = _arr(me.polygons, "loop_total", np_, 1, np.int32)
            lmi = np.repeat(pmi, lt)
            u = uv.astype(np.float32).reshape(-1, 2)
            for si, nm in want.items():
                alt = _arr(me.uv_layers[nm].uv, "vector", nc, 2, np.float32).reshape(-1, 2)
                sel = lmi == si
                u[sel] = alt[sel]
            uv = u.reshape(-1).astype(np.float16)
    # 目の部品: 線の段で目の近くの線を消す印(0x80000)。印のある物は抜く物と同じ道(三角形ごとの表)で描く
    eye = _eye_tris(ob, slots, cm if len(slots) else [], celmat, uv, tri, cvert, pos) if (nt and EYE_MASK) else None
    if eye is not None and eye.any():
        if tritex is None:
            tritex = np.full(nt, 0xFFFFFFFF, np.uint32)
        tritex = np.where(eye, np.where(tritex == 0xFFFFFFFF, np.uint32(0xFFFF), tritex) | np.uint32(0x80000), tritex).astype(np.uint32)
        if uv is None:
            lay = next((l for l in me.uv_layers if l.active_render), None) or (me.uv_layers[0] if len(me.uv_layers) else None)
            uv = _arr(lay.uv, "vector", nc, 2, np.float32).astype(np.float16) if lay is not None else np.zeros(nc * 2, np.float16)
    # 線の直し(v7)・絵の線: その材質の三角形に、20 ビットめから絵の線の番号 + 1(ガラス 0x40000 は除く。ガラスはそこに濃さを持つ)
    if nt and len(slots):
        ltm = np.array([lt_mat(s_.material) for s_ in slots], np.int64)
        if (ltm >= 0).any():
            mi_l = np.clip(_arr(me.loop_triangles, "material_index", len(me.loop_triangles), 1, np.int32), 0, len(slots) - 1)
            if keep is not None:
                mi_l = mi_l[keep]
            li = ltm[mi_l]
            if tritex is None:
                tritex = np.full(nt, 0xFFFFFFFF, np.uint32)
            none_ = tritex == 0xFFFFFFFF
            sel = (li >= 0) & (none_ | ((tritex & 0x40000) == 0))
            base = np.where(none_, np.uint32(0xFFFF), tritex).astype(np.uint32)
            tritex = np.where(sel, base | (np.clip(li + 1, 0, 0x7FF).astype(np.uint32) << 20), tritex).astype(np.uint32)
            if uv is None:
                lay = next((l for l in me.uv_layers if l.active_render), None) or (me.uv_layers[0] if len(me.uv_layers) else None)
                uv = _arr(lay.uv, "vector", nc, 2, np.float32).astype(np.float16) if lay is not None else np.zeros(nc * 2, np.float16)
    # 線の直し(v7): コーナーごとに (マスク, ライン, 絵の線の範囲, 0) の明るさ。どれも 0 なら持たない
    fix = None
    chans = [_gray_corner(me, "mask_color", nv, nc, cvert) if FIX_MASK_PX is not None else None,
             _gray_corner(me, "line_color", nv, nc, cvert) if FIX_FADE_PX is not None else None,
             _gray_corner(me, "fp_tex_area", nv, nc, cvert) if lt_mats else None]
    if any(c_ is not None and float(np.max(c_)) > 1e-4 for c_ in chans):
        fix = np.zeros((nc, 4), np.float16)
        for k_, c_ in enumerate(chans):
            if c_ is not None:
                fix[:, k_] = np.clip(c_, 0, 1)
        fix = fix.reshape(-1)
    nrm = _arr(me.corner_normals, "vector", nc, 3, np.float32)
    if NSMOOTH > 0:
        nrm = _smooth_normals(me, ob, pos, cvert, nrm, nv, nc)
    col, dom = color_layer(me, COLOR_NAME, nv, nc)
    col2, dom2 = color_layer(me, "bone_color", nv, nc) if USE_BONE else (np.zeros(0, np.float16), 0)
    return dict(nv=nv, nc=nc, nt=nt, pos=pos, cvert=cvert, tri=tri,
                nrm=nrm.astype(np.float16), col=col, dom=dom, col2=col2, dom2=dom2, uv=uv, tritex=tritex, celmat=celmat, fix=fix)


def color_layer(me, name, nv, nc):
    """色属性を half4 の一括配列で。無ければ (空, 0)。描画側は 0 = 黒(Blender の AOV も属性が無いと黒)。"""
    ca = me.color_attributes.get(name)
    if ca is None or ca.domain not in {"CORNER", "POINT"}:
        return np.zeros(0, np.float16), 0
    n = nc if ca.domain == "CORNER" else nv
    col = _arr(ca.data, "color", n, 4, np.float32)   # color は線形(BYTE でも線形に直って返る)
    return col.astype(np.float16), (2 if ca.domain == "CORNER" else 1)


def inst_key(inst):
    if inst.is_instance:
        return ("I", inst.parent.original.name, inst.object.original.name, tuple(inst.persistent_id))
    return ("O", inst.object.original.name)


# たくさん並べる物(柳の葉 2 万 9 千枚 x 3 種類など)のメッシュを間引く(Decimate)。三角形の数で重い木を軽くする。
# FPR_INST_DECIMATE = 残す割合(0 = しない)、FPR_INST_DECIMATE_MODE = COLLAPSE / PLANAR(角度 = FPR_INST_DECIMATE_ANGLE 度)、
# FPR_INST_DECIMATE_MIN 回より多く並ぶ物だけ。sel.json の fpr.inst_decimate で付ける
INST_DEC = float(os.environ.get("FPR_INST_DECIMATE") or 0.0)
INST_DEC_MODE = os.environ.get("FPR_INST_DECIMATE_MODE", "COLLAPSE").upper()
INST_DEC_ANGLE = float(os.environ.get("FPR_INST_DECIMATE_ANGLE") or 10.0)
INST_DEC_MIN = int(os.environ.get("FPR_INST_DECIMATE_MIN") or 1000)
inst_dec = {}      # 元の物の名前 -> 間引いたメッシュ
if INST_DEC > 0:      # PLANAR でも 0 より大きい値で入れる(割合は使わない)
    cnt_ = {}
    for inst in dg.object_instances:
        if inst.is_instance and inst.object.type == "MESH":
            nm_ = inst.object.original.name
            cnt_[nm_] = cnt_.get(nm_, 0) + 1
    for nm_, c_ in cnt_.items():
        if c_ <= INST_DEC_MIN:
            continue
        src = bpy.data.objects[nm_]
        tmp = src.copy()
        tmp.modifiers.clear()
        sc.collection.objects.link(tmp)
        md = tmp.modifiers.new("fpr_dec", "DECIMATE")
        if INST_DEC_MODE == "PLANAR":
            md.decimate_type = "DISSOLVE"
            md.angle_limit = math.radians(INST_DEC_ANGLE)
            md.delimit = {"UV", "MATERIAL", "SEAM"}
        else:
            md.ratio = INST_DEC
            md.use_collapse_triangulate = True
        dg.update()
        me_ = bpy.data.meshes.new_from_object(tmp.evaluated_get(dg))
        bpy.data.objects.remove(tmp)
        inst_dec[nm_] = me_
        print("@@fpr_inst_decimate", nm_, c_, len(src.data.polygons), "->", len(me_.polygons), INST_DEC_MODE, flush=True)
    dg.update()

for inst in dg.object_instances:
    ob = inst.object
    if ob.type != "MESH":
        if ob.type not in {"CAMERA", "LIGHT", "EMPTY", "ARMATURE"}:
            skipped[ob.type] = skipped.get(ob.type, 0) + 1
        continue
    key = ob.as_pointer()
    idx = mesh_key.get(key)
    if idx is None:
        me = inst_dec.get(ob.original.name, ob.data) if inst.is_instance else ob.data
        if len(me.polygons) == 0:
            continue
        d = grab(me, ob)
        d["name"] = ob.name
        d["pull"] = PULL.get(ob.original.name, 0.0)
        d["char"] = 1 if _is_char(ob.original) else 0
        d["lscale"] = float(getattr(ob.original, "fp3_line_scale", 1.0))   # 物ごとの線の太さ(line_scale.py)
        idx = len(meshes)
        meshes.append(d)
        mesh_key[key] = idx
        stats["verts"] += d["nv"]
        stats["corners"] += d["nc"]
        stats["tris"] += d["nt"]
        stats[["no_color", "point_color", "corner_color"][d["dom"]]] += 1
        stats["bone_color_meshes"] = stats.get("bone_color_meshes", 0) + (1 if d["dom2"] else 0)
    m = np.array(inst.matrix_world, dtype=np.float32)
    instances.append((idx, m))
    inst_keys.append(inst_key(inst))
    inst_obj.append(ob.original.name)
t = lap("extract_sec", t)


def push_coplanar():
    """大きな平面(壁・床)とぴったり同じ面にある別の物の頂点を、少しだけ自分の側へ逃がす。
    キッチンでは戸棚の背面が壁と同じ x、敷物が床と同じ高さにあり、どちらが手前かが画素ごとに入れ替わって
    (深度の取り合い)右の壁に黒いギザギザ、敷物に斑の線が出た。1 回しか置かれないメッシュだけ動かす。"""
    cnt = {}
    for idx, _ in instances:
        cnt[idx] = cnt.get(idx, 0) + 1
    one = {idx: m for idx, m in instances if cnt[idx] == 1}
    if len(one) < 2:
        return 0
    W_ = {}
    for idx, m in one.items():
        p = meshes[idx]["pos"].reshape(-1, 3).astype(np.float64)
        W_[idx] = p @ m[:3, :3].T.astype(np.float64) + m[:3, 3]
    allp = np.concatenate([w for w in W_.values() if len(w)])
    lo, hi = allp.min(0), allp.max(0)
    diag = float(np.linalg.norm(hi - lo)) or 1.0
    tol, eps, amin = 2e-5 * diag, 3e-4 * diag, (0.05 * diag) ** 2
    planes = []      # (n, d, owner, 2D の枠, 持ち主の中心)
    for idx, w in W_.items():
        d_ = meshes[idx]
        if d_["nt"] == 0 or d_["nt"] > 20000:
            continue
        cv = d_["cvert"].astype(np.int64)
        t3 = cv[d_["tri"].astype(np.int64).reshape(-1, 3)]
        a, b, c = w[t3[:, 0]], w[t3[:, 1]], w[t3[:, 2]]
        cr = np.cross(b - a, c - a)
        ar = np.linalg.norm(cr, axis=1)
        big = np.nonzero(ar * 0.5 >= amin)[0]
        if not len(big):
            continue
        n = cr[big] / ar[big, None]
        dd = np.einsum("ij,ij->i", n, a[big])
        cen = (w.min(0) + w.max(0)) * 0.5
        used = np.zeros(len(big), bool)
        for i in range(len(big)):
            if used[i]:
                continue
            same = (~used) & (np.abs(np.abs(n @ n[i]) - 1) < 1e-6)
            same &= np.abs(dd * np.sign(n @ n[i]) - dd[i]) < tol
            used |= same
            pts = np.concatenate([a[big[same]], b[big[same]], c[big[same]]])
            u = np.cross(n[i], [1.0, 0, 0] if abs(n[i][0]) < 0.9 else [0, 1.0, 0])
            u /= np.linalg.norm(u)
            v = np.cross(n[i], u)
            q = np.stack([pts @ u, pts @ v], 1)
            planes.append((n[i], dd[i], idx, q.min(0) - tol, q.max(0) + tol, u, v, cen))
    if not planes:
        return 0
    moved = 0
    for idx, w in W_.items():
        if not len(w):
            continue
        wl, wh = w.min(0), w.max(0)
        cen = (wl + wh) * 0.5
        delta = np.zeros_like(w)
        hit = np.zeros(len(w), bool)
        for n, dd, own, qlo, qhi, u, v, ocen in planes:
            if own == idx or meshes[idx]["nt"] <= meshes[own]["nt"]:   # 簡単な物(壁・床)は動かさず、込み入った方を逃がす
                continue
            ext = np.abs(n) @ (wh - wl) * 0.5
            if abs(n @ cen - dd) > ext + tol:      # この平面に触れていない
                continue
            on = np.abs(w @ n - dd) < tol
            if on.sum() < 3:
                continue
            q = np.stack([w[on] @ u, w[on] @ v], 1)
            ins = np.all((q >= qlo) & (q <= qhi), 1)
            if not ins.any():
                continue
            sel = np.nonzero(on)[0][ins]
            s = np.sign(n @ cen - dd)              # 物の中身の側へ(戸棚は部屋の中へ)
            if s == 0:                              # 平たい物(敷物): 平面の持ち主の反対側へ
                s = -np.sign(n @ ocen - dd)
            if s == 0:
                s = np.sign(n @ np.array(cam_pos) - dd)
            if s == 0:
                continue
            delta[sel] += s * n * eps
            hit[sel] = True
        if hit.any():
            m = one[idx].astype(np.float64)
            loc = delta[hit] @ np.linalg.inv(m[:3, :3]).T
            p = meshes[idx]["pos"].reshape(-1, 3)
            p[hit] += loc.astype(np.float32)
            meshes[idx]["pos"] = p.reshape(meshes[idx]["pos"].shape)
            moved += int(hit.sum())
    return moved


FACE_SDF_HEAD = None   # (前の向き xyz)。SDF の顔の影の頭の向き(cel_params の 28..31)


SDF_MODE = int(os.environ.get("FPR_FACE_SDF", "0") or 0)   # 1 = 頭を楕円の玉と見た角度 / 2 = 顔の形から(鼻・頬の影)
FACE_SDF_OBJ = None
SDF_HI = os.environ.get("FPR_FACE_SDF_HI", "1") != "0"   # しきい値を 16 ビットで持つ(下の桁を別の絵に)


def _sdf_from_shape(P, cv, T, sel, UV, F, R, wdt, S):
    """顔の形から SDF のしきい値を焼く(FPR_FACE_SDF=2)。光を頭のまわりに -90〜+90 度(右が +、高さ FPR_FACE_SDF_ELEV 度)
    回し、角度ごとに「なめらかにした法線で光が当たる かつ 顔のほかの所(鼻など)に遮られない」を調べる。
    右の光でだけ明るい所は「明るくなり始める角度」、左の光でだけ明るい所は「暗くなる角度」を、描画側と同じ式
    (light = cos(phi - 光の角度) > 0)の phi に直す。返すのは S x S の phi(覆っていない所は 0)。"""
    from mathutils import Vector
    from mathutils.bvhtree import BVHTree
    S2 = int(os.environ.get("FPR_FACE_SDF_RES", "512"))   # 256 だと焼いた形が波打つ
    elev = np.radians(float(os.environ.get("FPR_FACE_SDF_ELEV", "20")))
    tv = cv[T[sel]]                                        # 三角形の頂点番号
    used, inv = np.unique(tv, return_inverse=True)
    tl = inv.reshape(-1, 3)
    V = P[used]
    fn = np.cross(V[tl[:, 1]] - V[tl[:, 0]], V[tl[:, 2]] - V[tl[:, 0]])
    vn = np.zeros_like(V)
    for j in range(3):
        np.add.at(vn, tl[:, j], fn)
    e0 = np.concatenate([tl[:, 0], tl[:, 1], tl[:, 2], tl[:, 1], tl[:, 2], tl[:, 0]])
    e1 = np.concatenate([tl[:, 1], tl[:, 2], tl[:, 0], tl[:, 0], tl[:, 1], tl[:, 2]])
    vn /= np.linalg.norm(vn, axis=1, keepdims=True) + 1e-12
    for _ in range(int(os.environ.get("FPR_FACE_SDF_SMOOTH", "30"))):   # 法線をならす(口・目のまわりの細かい凹凸を消す)
        acc = np.zeros_like(vn)
        np.add.at(acc, e0, vn[e1])
        vn = vn + acc / (np.bincount(e0, minlength=len(V))[:, None] + 1e-9)
        vn /= np.linalg.norm(vn, axis=1, keepdims=True) + 1e-12
    # UV に描く(S2 x S2): 位置と法線
    pos = np.zeros((S2, S2, 3)); nrm = np.zeros((S2, S2, 3)); cov = np.zeros((S2, S2), bool)
    sp = np.zeros((S2, S2), bool); sn = np.zeros((S2, S2), bool)   # 左右どちらの面が描いたか(UV を左右で重ねて使う所を見分ける)
    vc = V.mean(0)
    hc0 = vc - F * 0.3 * wdt
    far_ = np.full((S2, S2), -1.0)                          # 同じ画素に重なる面はいちばん外側(頭の中心から遠い)を採る。隠れた部品が見える肌と UV を共有していた
    for k, t in enumerate(sel):
        uv = UV[T[t]] * S2
        x0, y0 = np.floor(uv.min(0)).astype(int); x1, y1 = np.ceil(uv.max(0)).astype(int)
        x0, y0 = max(x0, 0), max(y0, 0); x1, y1 = min(x1, S2 - 1), min(y1, S2 - 1)
        if x1 < x0 or y1 < y0:
            continue
        gx, gy = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
        (ax, ay), (bx, by), (cx_, cy_) = uv
        den = (by - cy_) * (ax - cx_) + (cx_ - bx) * (ay - cy_)
        if abs(den) < 1e-12:
            continue
        w0 = ((by - cy_) * (gx - cx_) + (cx_ - bx) * (gy - cy_)) / den
        w1 = ((cy_ - ay) * (gx - cx_) + (ax - cx_) * (gy - cy_)) / den
        w2 = 1 - w0 - w1
        ins = (w0 >= -0.02) & (w1 >= -0.02) & (w2 >= -0.02)
        if not ins.any():
            continue
        ww = np.stack([w0[ins], w1[ins], w2[ins]], 1)
        ys, xs = np.nonzero(ins)
        pk = ww @ V[tl[k]]
        dk = np.linalg.norm(pk - hc0, axis=1)
        keep = dk > far_[ys + y0, xs + x0]
        if not keep.any():
            continue
        ys, xs, ww, pk, dk = ys[keep], xs[keep], ww[keep], pk[keep], dk[keep]
        far_[ys + y0, xs + x0] = dk
        pos[ys + y0, xs + x0] = pk
        nn = ww @ vn[tl[k]]
        nrm[ys + y0, xs + x0] = nn / (np.linalg.norm(nn, axis=1, keepdims=True) + 1e-12)
        cov[ys + y0, xs + x0] = True
        sd_ = (V[tl[k]].mean(0) - vc) @ R
        if sd_ > 0.02 * wdt:
            sp[ys + y0, xs + x0] = True
        elif sd_ < -0.02 * wdt:
            sn[ys + y0, xs + x0] = True
    bvh = BVHTree.FromPolygons([tuple(x) for x in V], [tuple(int(i) for i in x) for x in tl])
    ang = np.radians(np.arange(-90, 90.1, float(os.environ.get("FPR_FACE_SDF_STEP", "1.0"))))
    Ls = np.cos(elev) * (np.cos(ang)[:, None] * F[None] + np.sin(ang)[:, None] * R[None]) + np.sin(elev) * np.array([0, 0, 1.0])
    ys, xs = np.nonzero(cov)
    pp, nn = pos[ys, xs], nrm[ys, xs]
    hc = vc - F * 0.3 * wdt                                # 頭の中心。顔に重ねた板(まつ毛・眉の影など)は法線が内向きのことがあり、どの光でも暗くなった
    nn = np.where(((pp - hc) * nn).sum(1, keepdims=True) < 0, -nn, nn)
    lit = (nn @ Ls.T) > 0.0
    eps, far = float(os.environ.get("FPR_FACE_SDF_EPS", "0.03")) * wdt, 2.0 * wdt   # 肌のすぐ上に浮いた眉・まつ毛の板では遮らない(鼻の影は遠い)
    for i in range(len(pp)):
        o = Vector(pp[i] + nn[i] * eps)
        for k in np.nonzero(lit[i])[0]:
            if bvh.ray_cast(o, Vector(Ls[k]), far)[0] is not None:
                lit[i, k] = False
    # 明るい角度の数から決める(右の光で明るい所は「明るい範囲が +90 度から n 段」とみなす)。1 本の光の誤り
    # (まつ毛に当たった等)で境が飛ばない。真ん中(どちらの光でも明るい)は 0 で、右と左の間でつながる
    K = len(ang)
    n = lit.sum(1).astype(float)
    right = lit[:, K // 2 + 1:].sum(1) >= lit[:, :K // 2].sum(1)
    ph = (np.pi - n * np.pi / K) * np.where(right, 1.0, -1.0)
    shared = (sp & sn)[ys, xs]                             # 左右で同じ UV: 右と左で違うしきい値を持てないので、正面寄りの光ではいつも明るく
    ph[shared] = 0.0
    print("@@fpr_face_sdf_shape shared_uv_texels", int(shared.sum()), flush=True)
    g = np.zeros((S2, S2)); g[ys, xs] = ph
    if os.environ.get("FPR_FACE_SDF_DUMP"):                # 調べ用: しきい値・明るい数・左右の面の印
        np.savez(os.environ["FPR_FACE_SDF_DUMP"], g=g, cov=cov, sp=sp, sn=sn, n=np.bincount(ys * S2 + xs, n, S2 * S2).reshape(S2, S2))
    cv2 = cov.copy()
    for _ in range(6):                                     # 縁を広げる
        nb = np.zeros_like(g); nc = np.zeros_like(g)
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb += np.roll(np.roll(np.where(cv2, g, 0), dy, 0), dx, 1)
            nc += np.roll(np.roll(cv2.astype(float), dy, 0), dx, 1)
        grow = (~cv2) & (nc > 0)
        g[grow] = nb[grow] / nc[grow]
        cv2 |= grow
    for _ in range(int(os.environ.get("FPR_FACE_SDF_BLUR", "4"))):   # 少しならす(まつ毛などの小さな影の点を消す)
        nb = np.where(cv2, g, 0) * 4; nc = cv2.astype(float) * 4
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nb += np.roll(np.roll(np.where(cv2, g, 0), dy, 0), dx, 1)
            nc += np.roll(np.roll(cv2.astype(float), dy, 0), dx, 1)
        g = np.where(cv2, nb / np.maximum(nc, 1e-9), g)
    x = np.clip((np.arange(S) + 0.5) * S2 / S - 0.5, 0, S2 - 1)   # 双線形で S x S へ
    i0 = np.minimum(np.floor(x).astype(int), S2 - 2); fr = x - i0
    gy_ = g[i0] * (1 - fr)[:, None] + g[i0 + 1] * fr[:, None]
    big = gy_[:, i0] * (1 - fr)[None] + gy_[:, i0 + 1] * fr[None]
    print("@@fpr_face_sdf_shape texels", len(pp), "angles", K, flush=True)
    if os.environ.get("FPR_FACE_SDF_DUMP2"):               # 調べ用: 書き込む前の phi(S x S、量子化の前)
        np.save(os.environ["FPR_FACE_SDF_DUMP2"], big.astype(np.float32))
    return big


def face_sdf():
    """顔の SDF 陰影(しきい値の絵): 顔の材質の絵のアルファに「頭を楕円の玉と見た向きの角度」を焼く。
    描画側(cel_cs.hlsl CSCelLight)は日の向きの角度と比べて影を切る。法線を使わないので、
    メッシュの法線の乱れ(鼻・口のまわりの斑)が影に出ず、光を回すと影の境が顔の上をきれいに横切る。
    材質の名前が FPR_FACE_SDF_MAT(正規表現、既定 face)に合い、絵のある物だけ。1 回しか置かれないメッシュだけ。"""
    import re
    global FACE_SDF_HEAD, FACE_SDF_OBJ
    pat = re.compile(os.environ.get("FPR_FACE_SDF_MAT", r"(?i)face"))
    cnt = {}
    for idx, _ in instances:
        cnt[idx] = cnt.get(idx, 0) + 1
    done = 0
    for idx, mtx in instances:
        d_ = meshes[idx]
        if cnt[idx] != 1 or d_.get("uv") is None or not len(d_["celmat"]):
            continue
        cm = d_["celmat"].astype(np.int64)
        fm = [c for c in np.unique(cm) if pat.search(cel_mats[c]["name"]) and cel_mats[c]["tex"] != 0xFFFF]
        if not fm:
            continue
        m4 = mtx.astype(np.float64)
        P = d_["pos"].reshape(-1, 3).astype(np.float64) @ m4[:3, :3].T + m4[:3, 3]
        cv = d_["cvert"].astype(np.int64)
        T = d_["tri"].astype(np.int64).reshape(-1, 3)
        UV = d_["uv"].astype(np.float32).reshape(-1, 2)
        for c in fm:
            sel = np.nonzero(cm == c)[0]
            a, b, cc = P[cv[T[sel, 0]]], P[cv[T[sel, 1]]], P[cv[T[sel, 2]]]
            cr = np.cross(b - a, cc - a)
            F = cr.sum(0)
            F[2] = 0.0                                     # 頭の前(水平)
            if np.linalg.norm(F) < 1e-9:
                continue
            F /= np.linalg.norm(F)
            R = np.cross(F, [0.0, 0.0, 1.0]); R /= np.linalg.norm(R)
            vp = np.concatenate([a, b, cc])
            ctr = vp.mean(0)
            wdt = float((vp @ R).max() - (vp @ R).min())
            ctr = ctr - F * float(os.environ.get("FPR_FACE_SDF_DEPTH", "0.3")) * wdt   # 頭の玉の中心(顔の面より奥。浅いほど斜めの光で影が早く入る)
            S = CEL_TEX
            phi = np.zeros((S, S), np.float32)
            cov = np.zeros((S, S), bool)
            if SDF_MODE == 2:                              # 顔の形から焼く(鼻・頬の影)
                phi_g = _sdf_from_shape(P, cv, T, sel, UV, F, R, wdt, S)
            for t in sel:
                q = (np.stack([P[cv[T[t, j]]] for j in range(3)]) - ctr)
                f3 = np.arctan2(q @ R, q @ F)              # 角の向きの角度(右が +)
                uv = UV[T[t]] * S
                x0, y0 = np.floor(uv.min(0)).astype(int)
                x1, y1 = np.ceil(uv.max(0)).astype(int)
                x0, y0 = max(x0, 0), max(y0, 0)
                x1, y1 = min(x1, S - 1), min(y1, S - 1)
                if x1 < x0 or y1 < y0:
                    continue
                gx, gy = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
                (ax, ay), (bx, by), (cx_, cy_) = uv
                den = (by - cy_) * (ax - cx_) + (cx_ - bx) * (ay - cy_)
                if abs(den) < 1e-12:
                    continue
                w0 = ((by - cy_) * (gx - cx_) + (cx_ - bx) * (gy - cy_)) / den
                w1 = ((cy_ - ay) * (gx - cx_) + (ax - cx_) * (gy - cy_)) / den
                w2 = 1 - w0 - w1
                ins = (w0 >= -0.01) & (w1 >= -0.01) & (w2 >= -0.01)
                if not ins.any():
                    continue
                val = w0 * f3[0] + w1 * f3[1] + w2 * f3[2]
                sub = phi[y0:y1 + 1, x0:x1 + 1]
                sc_ = cov[y0:y1 + 1, x0:x1 + 1]
                sub[ins] = val[ins]
                sc_[ins] = True
            for _ in range(4):                             # 縁を 4 画素広げる(絵の補間で外の値を拾わない)
                nb = np.zeros_like(phi); nc = np.zeros_like(phi)
                for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nb += np.roll(np.roll(np.where(cov, phi, 0), dy, 0), dx, 1)
                    nc += np.roll(np.roll(cov.astype(np.float32), dy, 0), dx, 1)
                grow = (~cov) & (nc > 0)
                phi[grow] = nb[grow] / nc[grow]
                cov |= grow
            if SDF_MODE == 2:
                phi = np.where(cov, phi_g, phi).astype(np.float32)
            src = cel_textures[cel_mats[c]["tex"]].copy()
            v = np.clip(phi / np.pi * 0.5 + 0.5, 0, 1) * 255
            hi = np.floor(v)
            lo = np.clip(np.round((v - hi) * 255), 0, 255)
            if not SDF_HI:
                hi, lo = np.round(v), np.zeros_like(v)
            src[..., 3] = hi.astype(np.uint8)
            cel_textures.append(src)
            nd = dict(cel_mats[c]); nd["tex"] = len(cel_textures) - 1; nd["face"] = int(nd["face"]) | 4; nd["name"] = nd["name"] + " (SDF)"
            if SDF_HI:   # 8 ビットのアルファだけだと 1 段が 1.4 度で、角度がゆっくり変わる頬では影の境が段々になる。
                #          下の桁を別の絵のアルファに置き、描く側で 足す(双線形は線形なので、2 枚を別々に補っても足せば同じ)
                lo_t = np.full_like(src, 255)
                lo_t[..., 3] = lo.astype(np.uint8)
                cel_textures.append(lo_t)
                nd["face"] = nd["face"] | 8 | ((len(cel_textures) - 1) << 16)
            cel_mats.append(nd)
            cm[sel] = len(cel_mats) - 1
            FACE_SDF_HEAD = tuple(float(x) for x in F)
            FACE_SDF_OBJ = d_["name"]
            done += 1
            print("@@fpr_face_sdf", d_["name"], cel_mats[c]["name"], len(sel), "F", [round(x, 3) for x in F], flush=True)
        d_["celmat"] = cm.astype(np.uint16)
    return done


if os.environ.get("FPR_FACE_SDF", "0") != "0":
    try:
        stats["face_sdf"] = face_sdf()
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("@@fpr_face_sdf failed", repr(e), flush=True)
    t = lap("face_sdf_sec", t)

if os.environ.get("FPR_COPLANAR", "1") != "0":
    cam_pos = tuple(sc.camera.matrix_world.translation) if sc.camera else (0.0, 0.0, 0.0)
    try:
        stats["coplanar_moved"] = push_coplanar()
    except Exception as e:
        print("@@fpr_coplanar failed", repr(e), flush=True)
    t = lap("coplanar_sec", t)


def write_hide():
    """カットごとに描かない物(渋谷のモブの骨の "sb_hide_cuts")を <out>.hide に書く。
    1 行 = カットの名前 TAB インスタンスの番号(空白区切り)。FPR は同じ場所にあれば読む。"""
    hide = {}
    groups = {}
    for o in sc.objects:
        if o.type == "ARMATURE" and o.get("sb_hide_cuts"):
            try:
                cs = json.loads(o["sb_hide_cuts"]) if isinstance(o["sb_hide_cuts"], str) else list(o["sb_hide_cuts"])
            except Exception:
                continue
            groups[o.name[:8]] = cs
    if not groups:
        return 0
    for i, nm in enumerate(inst_obj):
        cs = groups.get(nm[:8])
        if cs:
            for c in cs:
                hide.setdefault(str(c), []).append(i)
    with open(OUT + ".hide", "w", encoding="utf-8", newline="\n") as f:
        for c in sorted(hide):
            f.write(c + "\t" + " ".join(str(i) for i in hide[c]) + "\n")
    return sum(len(v) for v in hide.values())


try:
    print("@@fpr_hide", write_hide(), flush=True)
except Exception as e:
    print("@@fpr_hide failed", repr(e), flush=True)

# ---- カメラ ------------------------------------------------------------------
r = sc.render
W = int(r.resolution_x * r.resolution_percentage / 100)
H = int(r.resolution_y * r.resolution_percentage / 100)
ss = bool(getattr(sc, "fp3_supersample", False)) and r.resolution_percentage >= 200
cam = sc.camera
cam_eval = cam.evaluated_get(dg)
view = np.array(cam_eval.matrix_world.inverted(), dtype=np.float32)
proj = np.array(cam_eval.calc_matrix_camera(dg, x=W, y=H, scale_x=r.pixel_aspect_x, scale_y=r.pixel_aspect_y),
                dtype=np.float32)
cd = cam_eval.data
cam_type = {"PERSP": 0, "ORTHO": 1, "PANO": 2}[cd.type]
fit = {"AUTO": 0, "HORIZONTAL": 1, "VERTICAL": 2}[cd.sensor_fit]

# ---- FreePencil の線の設定(コンポジタのグループから読む。場面ごとに測られている) ----
LINE = dict(color_thr=0.14, depth_thr=0.15, key_h=0.0767, key_s=0.175, key_v=0.2167, ramp4=0.828, has_fp=0)


def _find_fp_group():
    tree = getattr(sc, "compositing_node_group", None) or sc.node_tree
    if tree is None:
        return None
    for n in tree.nodes:
        if n.bl_idname == "CompositorNodeGroup" and n.node_tree and n.node_tree.name.startswith("FreePencil_v1_1_0_pro"):
            return n.node_tree
    return None


g = _find_fp_group()
if g is not None:
    LINE["has_fp"] = 1
    def ramp_pos(name):
        nd = g.nodes.get(name)
        return float(nd.color_ramp.elements[1].position) if nd else None
    LINE["color_thr"] = ramp_pos("ColorRamp") or LINE["color_thr"]
    LINE["depth_thr"] = ramp_pos("ColorRamp.001") or LINE["depth_thr"]
    LINE["ramp4"] = ramp_pos("ColorRamp.004") or LINE["ramp4"]
    def interp(name):
        nd = g.nodes.get(name)
        return nd.color_ramp.interpolation if nd else "LINEAR"
    # ランプの補間(色・深度は CONSTANT = しきい値で 0/1 の二値化、ColorRamp.004 は EASE)
    LINE["interp"] = [interp("ColorRamp"), interp("ColorRamp.001"), interp("ColorRamp.004")]
    nb = g.nodes.get("ColorRamp.002")
    if nb is not None:
        LINE["bone_thr"] = float(nb.color_ramp.elements[1].position)
        LINE["bone_rgb"] = [float(x) for x in nb.color_ramp.elements[1].color[:3]]
        LINE["bone_interp"] = nb.color_ramp.interpolation
    LINE["flags"] = (1 | (2 if LINE["interp"][0] == "CONSTANT" else 0) | (4 if LINE["interp"][1] == "CONSTANT" else 0)
                     | (8 if LINE["interp"][2] == "EASE" else 0)
                     | (16 if USE_BONE else 0) | (32 if LINE.get("bone_interp") == "CONSTANT" else 0))
    ck = g.nodes.get("Color Key.001")
    if ck is not None:
        def inp(n, k, d):
            s_ = n.inputs.get(k)
            return float(s_.default_value) if s_ is not None else float(getattr(n, d))
        LINE["key_h"] = inp(ck, "Hue", "color_hue")
        LINE["key_s"] = inp(ck, "Saturation", "color_saturation")
        LINE["key_v"] = inp(ck, "Value", "color_value")

# 線の間引き(モデルごとの値): 色の線のしきい値を何倍か。スキャンのような細かい凸凹で出る短い線が消え、輪郭は残る。
# 値は書き出した .fprframe に入る(描くときに Blender は要らない)
LINE["thin"] = float(os.environ.get("FPR_LINE_THIN", "1") or 1)
if LINE["thin"] != 1.0:
    LINE["color_thr"] = min(0.99, LINE["color_thr"] * LINE["thin"])

# ---- 強弱線(FreePencil の line_weight.py が組んだノード)。値はノードから読む --------------
# lw[24]: 0 フラグ(1 あり, 2 SMAA あり, 8 対応していない枝あり), 1 芯のしきい値, 2 芯のぼかし後のしきい値, 3 芯のぼかし,
#   4 AO のぼかし, 5 reach(Feather の距離), 6 Feather 後のぼかし, 7 詰まりのぼかし, 8 hw_min, 9 hw の幅, 10 e1, 11 e4-e1,
#   12 gain, 13 0.6*tone, 14 仕上げのぼかし, 15 線の濃さの倍率, 16 soft の膨張, 17 孤立点のぼかし, 18 AO の距離(gtao_distance),
#   19 密度(fp3_lw_density), 20 詰まりの重み, 21 e4(FreePencil が測った値), 22 hw_max(密度で下げる前), 23 予備
LW = [0.0] * 24
LWINFO = dict(enabled=False)


def _read_lw():
    tree = getattr(sc, "compositing_node_group", None) or sc.node_tree
    if tree is None or not getattr(sc, "fp3_line_weight", False):
        return
    nodes = [n for n in tree.nodes if n.label == "FreePencil_line_weight"]
    tap = {n.get("fp_tap"): n for n in nodes if n.get("fp_tap")}
    if "inv" not in tap or "out" not in tap:
        return

    def src(n, i):
        s_ = n.inputs[i]
        return s_.links[0].from_node if s_.is_linked else None

    def val(n, i):
        return float(n.inputs[i].default_value)

    def size(n):
        return float(getattr(n, "size_x", 0) or 0)
    b = tap["binz"]
    hard, solid = src(b, 0), src(b, 1)
    fe_blur = tap["feather"]
    fe = src(fe_blur, 0)
    hw2 = tap["hw"]
    hwma = hw2            # 詰まり・奥の縮め(MULTIPLY)を重ねた下に MULTIPLY_ADD(hw_min + span*s)がある
    while hwma is not None and getattr(hwma, "operation", "") == "MULTIPLY":
        hwma = src(hwma, 0)
    flip = src(hwma, 0)
    sdiv = src(flip, 1)
    ssub = src(sdiv, 0)
    crowd = tap.get("crowd")
    cb = src(src(crowd, 0), 0) if crowd is not None else None
    ink = tap["ink"]
    ib = src(src(ink, 1), 0)
    gained = tap["gained"]
    g_ = src(gained, 0)
    tone = 0.0
    if "shade" in tap:
        fade = src(src(tap["shade"], 1), 1)
        fade = src(fade, 0)
        tone = val(fade, 1)
    flags = 1 | (2 if "aa" in tap else 0)
    if any(k in tap for k in ("far", "far_fade", "dense_fade", "stripe")):
        flags |= 8
    dens = float(getattr(sc, "fp3_lw_density", 0.0))
    t = max(0.0, min(1.0, (dens - 0.05) / 0.45))
    hw_min, hw_span = val(hwma, 2), val(hwma, 1)
    LW[:] = [float(flags), val(hard, 1), val(solid, 1), size(src(solid, 0)),
             size(src(tap["dep"], 1)), float(fe.distance), size(fe_blur), size(cb) if cb is not None else 0.0,
             hw_min, hw_span, val(ssub, 1), val(sdiv, 1),
             val(g_, 1), tone, size(tap["soften"]) if "soften" in tap else 0.0,
             val(tap["ink_dark"], 1) if "ink_dark" in tap else 1.0,
             float(tap["soft"].distance), size(ib),
             float(getattr(sc.eevee, "gtao_distance", 0.2)), dens, val(crowd, 1) if crowd is not None else 0.0,
             float(getattr(sc, "fp3_lw_e4", 0.0)), hw_min + hw_span / max(1e-6, 1.0 - 0.75 * t), 0.0]
    LWINFO.update(enabled=True, flags=flags, values=LW[:], style=getattr(sc, "fp3_auto_style", ""))


try:
    _read_lw()
except Exception as e:   # 読めないときは強弱なしで描く(線そのものは変わらない)
    LWINFO.update(enabled=False, error=repr(e))
    LW[:] = [0.0] * 24
print("@@fpr_lw", json.dumps(LWINFO), flush=True)

# ---- 書き出し ----------------------------------------------------------------
CEL_TINT = [float(x) for x in (os.environ.get("FPR_CEL_TINT") or "").split(",") if x.strip()]   # 影の色(r,g,b)。冷たい影・暖かい影の両方を置き換える(sel.json の fpr.cel_tint。白い車の濃い紫の影を淡く)
CEL_BAND = float(os.environ.get("FPR_CEL_BAND") or 0.0)   # 影の境をなだらかにする幅(光のしきい値の前後)。0 = くっきり。写実の毛皮など(sel.json の fpr.cel_band)


def cel_params():
    """セルの設定(FreePencil の fp_cel_* と日の向き)。32 個の float。"""
    g = lambda k, d: getattr(sc, k, d)
    face = {"SHADOW": 0, "NO_CAST": 1, "LIT": 2}.get(g("fp3_cel_face", "SHADOW"), 0)
    sun = None
    if _FP is not None:
        try:
            sun = _FP.key_sun(sc)
        except Exception:
            sun = None
    fixed = (0.0, 0.0, 1.0)
    if sun is not None:
        v = sun.matrix_world.to_3x3() @ mathutils.Vector((0.0, 0.0, 1.0))
        fixed = tuple(v.normalized())
    cam_mode = 0 if g("fp3_light_mode", "CAMERA") == "CAMERA" else 1
    v = [g("fp3_cel_threshold", 0.55), g("fp3_cel_pale", 0.15), g("fp3_cel_shadow_rich", 0.5), float(os.environ.get("FPR_CEL_SOFT") or g("fp3_cel_softness", 3.0)),   # FPR_CEL_SOFT: モデルごとの影の境のぼかし(書き出しに入れる)
         g("fp3_cel_cast_smooth", 60.0), float(face), float(bool(g("fp3_cel_sky", True))), float(cam_mode),
         g("fp3_light_amount", 0.3), g("fp3_light_height", 0.6109), 0.0 if g("fp3_light_side", "LEFT") == "LEFT" else 1.0,
         0.0 if g("fp3_cel_shadow_style", "ANIME") == "ANIME" else 1.0,
         *g("fp3_cel_shadow_color", (0.62, 0.62, 0.80)), *g("fp3_cel_shadow_warm", (0.72, 0.56, 0.82)),
         *g("fp3_cel_sky_color", (0.6, 0.76, 0.93)), *fixed, 2.0 if ss else 1.0, 1.0 if sun is not None else 0.0,
         # 26.. 背景の美術(art_bg): 入/切, 線の濃さ, 光で白く, 筆の大きさ, 絵の線
         1.0 if (g("fp_bg_art", False) and g("fp3_light_split", False)) else 0.0, g("fp_bg_line", 0.9), g("fp_bg_line_lost", 0.7),
         g("fp_bg_paint", 2.5), g("fp_bg_tex_line", 0.0)]
    v = [float(x) for x in v] + [0.0] * (32 - len(v))
    if len(CEL_TINT) == 3:          # 12..14 冷たい影の色, 15..17 暖かい影の色
        v[12:15] = CEL_TINT
        v[15:18] = CEL_TINT
    if FACE_SDF_HEAD is not None:   # 28..30 頭の前の向き, 31 = 1: 顔の SDF 陰影あり
        v[28:31] = list(FACE_SDF_HEAD)
        v[31] = 1.0
    elif CEL_BAND > 0:              # 31 が負 = 影の境の幅(-値)。SDF と一緒には使えない(SDF が勝つ)
        v[31] = -min(CEL_BAND, 1.0)
    return v


HDR = struct.Struct("<8sIIIIII16f16f8fIIIIQQ8f4fQII24f")
MESH = struct.Struct("<IIIIQQQQQIfQ")
INST = struct.Struct("<II16f")


def bake_world():
    """場面の World を Cycles でパノラマに撮る(色と、向きを色にしたもの)。向きの表から写し方 M を合わせ、
    拡散の放射照度 / pi を SH9 にする(EEVEE の World の拡散光)。"""
    w = sc.world
    if w is None:
        return None
    PW, PH = 1024, 512
    tmp = bpy.data.scenes.new("_fpr_world")
    try:
        tmp.world = w
        tmp.render.engine = "CYCLES"
        tmp.cycles.samples = 16
        tmp.cycles.use_denoising = False
        tmp.cycles.filter_width = 0.01
        tmp.render.resolution_x, tmp.render.resolution_y, tmp.render.resolution_percentage = PW, PH, 100
        tmp.render.film_transparent = False
        tmp.view_settings.view_transform = "Standard"
        tmp.render.image_settings.file_format = "OPEN_EXR"
        tmp.render.image_settings.color_depth = "32"
        cd_ = bpy.data.cameras.new("_fpr_pano")
        cd_.type = "PANO"
        if hasattr(cd_, "panorama_type"):
            cd_.panorama_type = "EQUIRECTANGULAR"
        else:
            cd_.cycles.panorama_type = "EQUIRECTANGULAR"
        co = bpy.data.objects.new("_fpr_pano", cd_)
        tmp.collection.objects.link(co)
        tmp.camera = co
        co.location = sc.camera.matrix_world.translation if sc.camera else (0, 0, 0)
        co.rotation_euler = (np.pi / 2, 0.0, 0.0)     # パノラマの極を世界の上(Z)に。地平線がつぶれない
        import tempfile
        out = {}
        dw = bpy.data.worlds.new("_fpr_dirworld")
        dw.use_nodes = True
        nt = dw.node_tree
        for n in list(nt.nodes):
            nt.nodes.remove(n)
        tc = nt.nodes.new("ShaderNodeTexCoord")
        geo = nt.nodes.new("ShaderNodeNewGeometry")
        vm = nt.nodes.new("ShaderNodeVectorMath"); vm.operation = "SCALE"; vm.inputs[3].default_value = -1.0
        nt.links.new(geo.outputs["Incoming"], vm.inputs[0])
        bg = nt.nodes.new("ShaderNodeBackground"); bg.inputs[1].default_value = 1.0
        nt.links.new(vm.outputs[0], bg.inputs[0])
        wo = nt.nodes.new("ShaderNodeOutputWorld")
        nt.links.new(bg.outputs[0], wo.inputs[0])
        for tag, world in (("col", w), ("dir", dw)):
            tmp.world = world
            fp_ = os.path.join(tempfile.gettempdir(), f"_fpr_world_{tag}.exr")
            tmp.render.filepath = fp_
            bpy.ops.render.render(write_still=True, scene=tmp.name)
            im = bpy.data.images.load(fp_, check_existing=False)
            a = np.empty(PW * PH * 4, np.float32)
            im.pixels.foreach_get(a)
            out[tag] = a.reshape(PH, PW, 4)
            bpy.data.images.remove(im)
        bpy.data.worlds.remove(dw)
        bpy.data.objects.remove(co)
        bpy.data.cameras.remove(cd_)
    finally:
        bpy.data.scenes.remove(tmp)
    col, dirs = out["col"][..., :3], out["dir"][..., :3]
    dl = np.linalg.norm(dirs, axis=-1, keepdims=True)
    dirs = dirs / np.maximum(dl, 1e-6)
    # 写し方: dir = M @ (cos(phi)cos(th), sin(phi)cos(th), sin(th)), phi = (u-0.5)*2pi, th = (v-0.5)*pi(v は下の行から)
    v_ = (np.arange(PH) + 0.5) / PH
    u_ = (np.arange(PW) + 0.5) / PW
    th = (v_[:, None] - 0.5) * np.pi + 0 * u_[None, :]
    ph = (u_[None, :] - 0.5) * 2 * np.pi + 0 * v_[:, None]
    q = np.stack([np.cos(ph) * np.cos(th), np.sin(ph) * np.cos(th), np.sin(th)], -1).reshape(-1, 3)
    D = dirs.reshape(-1, 3)
    ok = (dl.reshape(-1) > 0.5)
    Mt, *_ = np.linalg.lstsq(q[ok], D[ok], rcond=None)    # D = q @ Mt
    M = Mt.T
    err = float(np.median(np.linalg.norm(q[ok] @ Mt - D[ok], axis=-1)))
    # SH9(実数、Ramamoorthi)。立体角 = cos(th) dth dphi
    x, y, z = D[:, 0], D[:, 1], D[:, 2]
    Y = np.stack([0.282095 * np.ones_like(x), 0.488603 * y, 0.488603 * z, 0.488603 * x,
                  1.092548 * x * y, 1.092548 * y * z, 0.315392 * (3 * z * z - 1), 1.092548 * x * z, 0.546274 * (x * x - y * y)], -1)
    dA = (np.cos(th) * (np.pi / PH) * (2 * np.pi / PW)).reshape(-1)
    C = col.reshape(-1, 3)
    L = (Y * dA[:, None]).T @ C                    # (9,3)
    Ah = np.array([1.0, 2 / 3, 2 / 3, 2 / 3, 0.25, 0.25, 0.25, 0.25, 0.25], np.float64)   # A_l / pi
    E = L * Ah[:, None]
    pano = np.concatenate([col, np.ones((PH, PW, 1), np.float32)], -1)
    print("@@fpr_world", json.dumps(dict(pw=PW, ph=PH, map_err=round(err, 4), M=[round(float(t), 4) for t in M.reshape(-1)],
                                         ambient_up=[round(float(t), 4) for t in (E.T @ np.array([0.282095, 0, 0.488603, 0, 0, 0, 0.630783, 0, 0]))],
                                         sky_mean=[round(float(t), 4) for t in C.mean(0)])), flush=True)
    return dict(pw=PW, ph=PH, sh=[float(t) for t in E.reshape(-1)], M=[float(t) for t in M.reshape(-1)], pano=pano)


try:
    WORLD = bake_world() if os.environ.get("FPR_WORLD", "1") != "0" else None
except Exception as e:
    import traceback
    traceback.print_exc()
    print("@@fpr_world failed", repr(e), flush=True)
    WORLD = None


def pad(f):
    p = (-f.tell()) % ALIGN
    if p:
        f.write(b"\0" * p)


tmp = OUT + ".tmp"
os.makedirs(os.path.dirname(os.path.abspath(OUT)), exist_ok=True)
with open(tmp, "wb") as f:
    f.write(b"\0" * HDR.size)
    pad(f)
    blobs = []
    for d in meshes:
        offs = []
        for k in ("pos", "cvert", "tri", "col", "nrm", "col2"):
            pad(f)
            offs.append(f.tell())
            a = d[k]
            if a.size:
                f.write(memoryview(np.ascontiguousarray(a)))
        blobs.append(offs)
    pad(f)
    mesh_off = f.tell()
    for d, offs in zip(meshes, blobs):
        f.write(MESH.pack(d["nv"], d["nc"], d["nt"], d["dom"], *offs[:5], d["dom2"], d.get("pull", 0.0), offs[5]))
    pad(f)
    inst_off = f.tell()
    for idx, m in instances:
        f.write(INST.pack(idx, 0, *m.reshape(-1).tolist()))
    # セル(v6): メッシュごとの UV(絵の材質があるとき)と三角形ごとの材質(u16)
    cel_ents = []
    for i, d in enumerate(meshes):
        ou = 0
        if d.get("uv") is not None and any(cel_mats[int(c)]["tex"] != 0xFFFF for c in np.unique(d["celmat"])):
            pad(f); ou = f.tell(); f.write(memoryview(np.ascontiguousarray(d["uv"])))
        pad(f); ot = f.tell()
        cmat = np.ascontiguousarray(d["celmat"].astype(np.uint16))
        if cmat.size:
            f.write(memoryview(cmat))
        cel_ents.append((i, ou, ot, (1 if d.get("char") else 0)))
    pad(f)
    cel_off = f.tell()
    CP = cel_params()
    f.write(struct.pack("<IIII", len(cel_mats), CEL_TEX, len(cel_textures), len(cel_ents)))
    f.write(struct.pack("<32f", *CP))
    for c in cel_mats:
        f.write(struct.pack("<6fII", *c["color"], *c["emit"], c["tex"], c["face"]))
    for a in cel_textures:
        f.write(memoryview(np.ascontiguousarray(a)))
    pad(f)
    for i, ou, ot, fl in cel_ents:
        f.write(struct.pack("<IIQQ", i, fl, ou, ot))
    # 空(場面の World): パノラマ(half RGBA)と環境光(拡散の放射照度 / pi の SH9)
    world_off = 0
    if WORLD is not None:
        pad(f)
        world_off = f.tell()
        pw_, ph_ = WORLD["pw"], WORLD["ph"]
        f.write(struct.pack("<IIII", pw_, ph_, 1, 0))
        f.write(struct.pack("<27f", *WORLD["sh"]))
        f.write(struct.pack("<9f", *WORLD["M"]))
        f.write(struct.pack("<4f", 0, 0, 0, 0))
        f.write(memoryview(np.ascontiguousarray(WORLD["pano"].astype(np.float16))))
    # 線の直し(v7): 物ごとの太さ・角の明るさ(マスク・ライン・絵の線の範囲)・絵の線の材質と絵(docs/fprframe.md)
    fix_off = 0
    fix_ents = [(i, d) for i, d in enumerate(meshes) if d.get("fix") is not None or abs(d.get("lscale", 1.0) - 1.0) > 1e-4]
    any_scale = any(abs(d.get("lscale", 1.0) - 1.0) > 1e-4 for d in meshes)
    if fix_ents or lt_mats:
        fix_arr = []
        for i, d in fix_ents:
            of = 0
            if d.get("fix") is not None:
                pad(f); of = f.tell(); f.write(memoryview(np.ascontiguousarray(d["fix"])))
            fix_arr.append((i, d.get("lscale", 1.0), of))
            FIX_LOG["scale"][d["name"]] = round(d.get("lscale", 1.0), 4)
        pad(f)
        fix_off = f.tell()
        fss = 2 if r.resolution_percentage == 200 else 1      # line_scale.py と同じ ss
        params = [float(FIX_MASK_PX if FIX_MASK_PX is not None else -1), float(FIX_FADE_PX if FIX_FADE_PX is not None else -1),
                  float(max(2, int(round(3 * fss)))), float(max(1, int(round(1 * fss)))), float(max(1, int(round(2 * fss)))),
                  1.0 if any_scale else 0.0] + [0.0] * 10
        lts = LT_SIZE if lt_textures else 0
        f.write(struct.pack("<IIII", len(fix_arr), lts, len(lt_textures), len(lt_mats)))
        f.write(struct.pack("<16f", *params))
        f.write(struct.pack("<16f", *FIX_MASK_LUT[:16]))
        f.write(struct.pack("<16f", FIX_MASK_LUT[16], *([0.0] * 15)))
        for a_r, a_g, a_b, ti, ar in lt_mats:
            f.write(struct.pack("<3fIIIII", a_r, a_g, a_b, ti, ar, 0, 0, 0))
        for a in lt_textures:
            f.write(memoryview(np.ascontiguousarray(a)))
        pad(f)
        for i, ls_, of in fix_arr:
            f.write(struct.pack("<IfQ", i, ls_, of))
        FIX_LOG.update(meshes=len(fix_arr), any_scale=any_scale, lt_size=lts, mask_lut=[round(x, 3) for x in FIX_MASK_LUT])
    # 材質(v6): u32 texSize, numTex, numMeshMat, flags, Q offCel, Q pad / 絵(u8 texSize^2 x numTex) / 表(u32 mesh, pad, Q offUV, Q offTriTex)
    # v7: flags 2 = 見出しは 48 バイトで、続けて Q offFix, Q pad(線の直しの節)
    mm = [(i, d) for i, d in enumerate(meshes) if d.get("tritex") is not None]
    ents = []
    for i, d in mm:
        pad(f); ou = f.tell(); f.write(memoryview(np.ascontiguousarray(d["uv"])))
        pad(f); ot = f.tell(); f.write(memoryview(np.ascontiguousarray(d["tritex"])))
        ents.append((i, ou, ot))
    pad(f)
    mat_off = f.tell()
    if fix_off:
        f.write(struct.pack("<IIIIQQQQ", TEX_SIZE, len(textures), len(ents), 1 | 2, cel_off, world_off, fix_off, 0))
    else:
        f.write(struct.pack("<IIIIQQ", TEX_SIZE, len(textures), len(ents), 1, cel_off, world_off))
    for a in textures:
        f.write(memoryview(np.ascontiguousarray(a)))
    pad(f)
    for i, ou, ot in ents:
        f.write(struct.pack("<IIQQ", i, 0, ou, ot))
    f.seek(0)
    f.write(HDR.pack(MAGIC, VERSION, 0, W, H, 2 if ss else 1, int(round(r.filter_size * 1000)),
                     *view.reshape(-1).tolist(), *proj.reshape(-1).tolist(),
                     cd.clip_start, cd.clip_end, cd.lens, cd.sensor_width, cd.sensor_height,
                     cd.shift_x, cd.shift_y, cd.ortho_scale,
                     cam_type, fit, len(meshes), len(instances), mesh_off, inst_off,
                     LINE["color_thr"], LINE["depth_thr"], LINE["key_h"], LINE["key_s"], LINE["key_v"],
                     LINE["ramp4"], float(int(LINE.get("flags", 0)) | (64 if (getattr(sc, "fp3_leaf_clump", False) or (fpr_prep.HAIR_MATS and set(mat_stats["leaf"]) <= set(fpr_prep.HAIR_MATS))) else 0)), float(bool(sc.render.film_transparent)),
                     LINE.get("bone_thr", 0.14), *LINE.get("bone_rgb", [0.3, 0.0, 0.0]), mat_off, len(textures), len(mm), *LW))
os.replace(tmp, OUT)
t = lap("write_sec", t)
times["convert_total_sec"] = round(time.perf_counter() - T_START, 4)

info = dict(file=bpy.data.filepath, frame=sc.frame_current, camera=cam.name, width=W, height=H,
            supersample=ss, meshes=len(meshes), instances=len(instances), skipped_types=skipped,
            bytes=os.path.getsize(OUT), times=times, nsmooth=dict(r=NSMOOTH, meshes=NSMOOTH_LOG[:40]), eye=EYE_LOG[:80], materials=dict(textures=len(textures), mesh_mats=len(mm), cel_mats=len(cel_mats), cel_textures=len(cel_textures), cel_params=CP, cel_list=[(c['name'], [round(x, 3) for x in c['color']], c['tex'], c['face']) for c in cel_mats], skip=sorted(set(mat_stats["skip"])), glass=sorted(set(mat_stats["glass"])), cut=sorted(set(mat_stats["cut"])), leaf=sorted(set(mat_stats["leaf"]))), mesh_names=[d["name"] for d in meshes], camera_pull=PULL, line=LINE, line_weight=LWINFO, line_fix=FIX_LOG, film_transparent=bool(sc.render.film_transparent), filter_size=r.filter_size, **stats)
with open(OUT + ".json", "w", encoding="utf-8") as f:
    json.dump(info, f, ensure_ascii=False, indent=1)
print("@@fpr_export", json.dumps(info, ensure_ascii=False), flush=True)
