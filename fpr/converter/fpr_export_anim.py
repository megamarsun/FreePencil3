"""FreePencil Render 変換器(段階 2: 動き): 1 コマ目を .fprframe に、全コマの動きを .fpranim に書く。

  blender -b <scene>.blend -P converter/fpr_export_anim.py -- <out_prefix> --frames F0 F1 [--step S] [--camera NAME]
      [--tol 0.001] [--validate N] [--reuse <前の .fpranim.json>] [--cuts auto]

書くもの:
  <out_prefix>.fprframe  1 コマ目(F0)。形・色・カメラ・線の設定(fpr_export.py と同じ)
  <out_prefix>.fpranim   コマごとのカメラ・全インスタンスの行列・骨の変形行列・シェイプキーの値と、
                         スキニングの静止形(アーマチュアを切って評価した形)・骨のウェイト・シェイプキーの差分、
                         スキニングで合わない物の「コマごとの形」(形キャッシュ)
  <out_prefix>.fpranim.json  時間・物ごとの方式と誤差

方式(物ごと):
  STATIC  変形しない。インスタンスの行列だけコマごと
  SKIN    アーマチュア 1 個(最初のモディファイア)。GPU で LBS / デュアルクォータニオン + シェイプキー
  CACHE   上で合わない物(後ろのモディファイアが効く・形が変わる等)。コマごとの位置を書く

確かめ: --validate N 個のコマで、Blender が実際に評価した位置と、FPR と同じ式を numpy で計算した位置を比べ、
最大誤差が --tol(メートル)を超える物は CACHE に回す。
--cuts auto: 場面のカット(場面の値 sb_cuts = [[名前, カメラ, 始め, 終わり], ...]、無ければカメラ付きのマーカー)を全部書く。
         動き(骨・行列・形キャッシュ)は全カットを合わせた範囲で 1 回だけ、カメラはカットごと(.fpranim v3 のカットの表)。
         --frames を省くと全カットの範囲。
--reuse: 前の書き出しの .fpranim.json の物ごとの方式をそのまま使い、確かめを飛ばす(物の並びが同じときだけ。
         違えば普通に確かめる)。このとき形キャッシュは骨・行列の通しと同じ通しで取る。
"""
import json
import os
import runpy
import struct
import sys
import time

import bpy
import numpy as np

T0 = time.perf_counter()
ARGV = sys.argv[sys.argv.index("--") + 1:]
PREFIX = ARGV[0]
F0 = F1 = None
STEP = 1
CAMERA = None
TOL = 0.001
NVAL = 3
REUSE = None
CUTS = None
i = 1
while i < len(ARGV):
    a = ARGV[i]
    if a == "--frames":
        F0, F1 = int(ARGV[i + 1]), int(ARGV[i + 2]); i += 3
    elif a == "--step":
        STEP = int(ARGV[i + 1]); i += 2
    elif a == "--camera":
        CAMERA = ARGV[i + 1]; i += 2
    elif a == "--tol":
        TOL = float(ARGV[i + 1]); i += 2
    elif a == "--validate":
        NVAL = int(ARGV[i + 1]); i += 2
    elif a == "--reuse":
        REUSE = ARGV[i + 1]; i += 2
    elif a == "--cuts":
        CUTS = ARGV[i + 1]; i += 2
    else:
        raise SystemExit(f"unknown arg {a}")


def scene_cuts(sc_):
    """[(名前, カメラ名, 始め, 終わり)]: sb_cuts > カメラ付きマーカー > 場面のカメラ 1 本"""
    if "sb_cuts" in sc_.keys():
        raw = sc_["sb_cuts"]
        raw = json.loads(raw) if isinstance(raw, str) else [list(x) for x in raw]
        out_ = [(str(r[0]), str(r[1]), int(r[2]), int(r[3]) - 1) for r in raw]   # sb_cuts の終わりは含まない(ink_sb.py は f0..f1-1 を撮る)
    else:
        ms = sorted([m for m in sc_.timeline_markers if m.camera], key=lambda m: m.frame)
        out_ = [(m.name, m.camera.name, m.frame, (ms[k + 1].frame - 1) if k + 1 < len(ms) else sc_.frame_end) for k, m in enumerate(ms)]
        if not out_ and sc_.camera:
            out_ = [(sc_.camera.name, sc_.camera.name, sc_.frame_start, sc_.frame_end)]
    return [c for c in out_ if c[1] in bpy.data.objects and bpy.data.objects[c[1]].type == "CAMERA" and c[3] >= c[2]]


cut_list = []
if CUTS:
    cut_list = scene_cuts(bpy.context.scene)
    if F0 is None:
        F0, F1 = min(c[2] for c in cut_list), max(c[3] for c in cut_list)
    if STEP != 1:
        raise SystemExit("--cuts needs --step 1")
    cut_list = [(n, cm, max(a, F0), min(b, F1)) for n, cm, a, b in cut_list if b >= F0 and a <= F1]
    print("@@cuts", len(cut_list), F0, F1, flush=True)
FRAMES = list(range(F0, F1 + 1, STEP))
times = {}
_t = [time.perf_counter()]


def lap(name):
    now = time.perf_counter()
    times[name] = round(now - _t[0], 3)
    _t[0] = now
    print("@@lap", name, times[name], flush=True)


# ---- 1 コマ目(fpr_export.py をそのまま使う) ---------------------------------
here = os.path.dirname(os.path.abspath(__file__))
argv_save = sys.argv
sys.argv = ["blender", "--", PREFIX + ".fprframe", "--frame", str(F0)] + (["--camera", CAMERA] if CAMERA else [])
G = runpy.run_path(os.path.join(here, "fpr_export.py"), run_name="__fpr_base__")
sys.argv = argv_save
meshes, instances, inst_keys = G["meshes"], G["instances"], G["inst_keys"]
W, H = G["W"], G["H"]
sc = bpy.context.scene
lap("base_sec")

# ---- 物の分類 -----------------------------------------------------------------
# メッシュ番号 -> インスタンス番号(1 個だけ・インスタンスでない物がスキニングの候補)
mesh_insts = {}
for k, (mi, _m) in enumerate(instances):
    mesh_insts.setdefault(mi, []).append(k)
cand = {}       # メッシュ番号 -> dict
reasons = {}
for mi, d in enumerate(meshes):
    ks = mesh_insts.get(mi, [])
    if len(ks) != 1 or inst_keys[ks[0]][0] != "O":
        continue
    ob = bpy.data.objects.get(d["name"])
    if ob is None or ob.type != "MESH":
        continue
    mods = [m for m in ob.modifiers if m.show_render]
    sk = ob.data.shape_keys
    sk_anim = bool(sk and sk.animation_data and (sk.animation_data.action or len(sk.animation_data.drivers)))
    arms = [m for m in mods if m.type == "ARMATURE"]
    other_def = any(m.type == "NODES" for m in mods)
    if not arms and not sk_anim and not other_def:
        continue                      # STATIC(行列だけ)
    if os.environ.get("FPR_ANIM_STATIC") == "1":
        continue                      # カメラだけ動く書き出し(形は 1 コマ目のまま。書き出しの法線をそのまま使う)
    c = dict(mi=mi, ob=ob, inst=ks[0], sk_anim=sk_anim, mode="CACHE", arm=None, dq=False)
    if arms:
        am = arms[0]
        ok = (len(arms) == 1 and mods[0] == am and am.object is not None and am.use_vertex_groups
              and not am.use_bone_envelopes and not am.use_multi_modifier and not am.vertex_group
              and (not sk or sk.use_relative))
        if ok:
            c["mode"] = "SKIN"
            c["arm"] = am.object
            c["dq"] = bool(am.use_deform_preserve_volume)
        else:
            reasons[ob.name] = "armature_setup"
    else:
        reasons[ob.name] = "no_armature_deform"
    cand[mi] = c
print("@@classify", len(cand), sum(c["mode"] == "SKIN" for c in cand.values()), flush=True)

# 描画と同じ状態(fpr_export がそろえた show_viewport)を覚える
render_state = {}
for c in cand.values():
    for m in c["ob"].modifiers:
        render_state[(c["ob"].name, m.name)] = m.show_viewport


def set_mods(c, mode):
    """mode: 'render' = 描画どおり, 'off' = 全部切る, 'noarm' = アーマチュアだけ切る"""
    for m in c["ob"].modifiers:
        want = render_state[(c["ob"].name, m.name)]
        if mode == "off" or (mode == "noarm" and m.type == "ARMATURE"):
            want = False
        if m.show_viewport != want:
            m.show_viewport = want


# ---- 骨(アーマチュアごとに通し番号) ------------------------------------------
arm_list = []
arm_index = {}
for c in cand.values():
    a = c["arm"]
    if a is not None and a.name not in arm_index:
        arm_index[a.name] = len(arm_list)
        arm_list.append(a)
bone_base = []
nb_total = 0
arm_bones = []
for a in arm_list:
    names = [b.name for b in a.data.bones]
    bone_base.append(nb_total)
    arm_bones.append(names)
    nb_total += len(names)
rest_inv = []
for a in arm_list:
    n = len(a.data.bones)
    ml = np.empty(n * 16, np.float32)
    a.data.bones.foreach_get("matrix_local", ml)
    ml = ml.reshape(n, 4, 4).transpose(0, 2, 1)      # foreach_get の行列は列優先
    rest_inv.append(np.linalg.inv(ml.astype(np.float64)))

# アニメの入っているシェイプキー(値がコマで変わる物)は後で決める
key_objs = [c for c in cand.values() if c["sk_anim"] and c["ob"].data.shape_keys]


def mat_of(m):
    return np.array(m, dtype=np.float64)


def cam_mats(dg, cam_ob=None):
    cam = (cam_ob or sc.camera).evaluated_get(dg)
    r = sc.render
    view = np.array(cam.matrix_world.inverted(), dtype=np.float32)
    proj = np.array(cam.calc_matrix_camera(dg, x=W, y=H, scale_x=r.pixel_aspect_x, scale_y=r.pixel_aspect_y), dtype=np.float32)
    return view, proj


key_of_inst = {k: n for n, k in enumerate(inst_keys)}


def inst_mats(dg, prev):
    """全インスタンスの行列。今のコマで見つからない物は前の値のまま(数を数える)"""
    out = prev.copy()
    seen = 0
    for inst in dg.object_instances:
        if inst.object.type != "MESH":
            continue
        if inst.is_instance:
            k = ("I", inst.parent.original.name, inst.object.original.name, tuple(inst.persistent_id))
        else:
            k = ("O", inst.object.original.name)
        n = key_of_inst.get(k)
        if n is not None:
            out[n] = np.array(inst.matrix_world, dtype=np.float32)
            seen += 1
    return out, len(inst_keys) - seen


def bone_mats(dg):
    """骨の変形行列(アーマチュア空間、pose @ rest^-1)を 3x4 で"""
    out = np.zeros((nb_total, 3, 4), np.float32)
    for ai, a in enumerate(arm_list):
        ae = a.evaluated_get(dg)
        n = len(ae.pose.bones)
        pm = np.empty(n * 16, np.float32)
        ae.pose.bones.foreach_get("matrix", pm)
        pm = pm.reshape(n, 4, 4).transpose(0, 2, 1).astype(np.float64)
        dm = pm @ rest_inv[ai]
        out[bone_base[ai]:bone_base[ai] + n] = dm[:, :3, :].astype(np.float32)
    return out


def arm_world(dg):
    return np.array([np.array(a.evaluated_get(dg).matrix_world, dtype=np.float64) for a in arm_list]).reshape(-1, 4, 4) \
        if arm_list else np.zeros((0, 4, 4))


def key_values(dg):
    out = []
    for c in key_objs:
        k = c["ob"].data.shape_keys
        ke = k.evaluated_get(dg)
        n = len(ke.key_blocks)
        v = np.empty(n, np.float32)
        ke.key_blocks.foreach_get("value", v)
        out.append(v)
    return out


# --reuse: 前の書き出しの物ごとの方式(物の並びが同じときだけ)
reuse = None
if REUSE:
    po = json.load(open(REUSE, encoding="utf-8")).get("per_object", {})
    names = [c["ob"].name for c in cand.values()]
    if names and all(n in po for n in names) and len(po) == len(names):
        reuse = po
        print("@@reuse", REUSE, len(names), flush=True)
    else:
        print("@@reuse: object list differs, validating", flush=True)
early_cache = [] if reuse is None else [c for c in cand.values() if reuse[c["ob"].name]["mode"] == "CACHE"]

# ---- A. 軽い通し: リグ付きメッシュのモディファイアを切って全コマの骨・行列・カメラ・キーの値 ----
# (--reuse のときは CACHE の物だけモディファイアを入れて、形キャッシュもこの通しで取る)
for c in cand.values():
    set_mods(c, "off")
for c in early_cache:
    set_mods(c, "render")
inst0 = np.array([m for _i, m in instances], dtype=np.float32).reshape(-1, 4, 4)
F = len(FRAMES)
cams = np.zeros((F, 2, 4, 4), np.float32)
insts = np.zeros((F, len(instances), 4, 4), np.float32)
bones = np.zeros((F, nb_total, 3, 4), np.float32)
armw = np.zeros((F, len(arm_list), 4, 4), np.float64)
keyvals = [np.zeros((F, len(c["ob"].data.shape_keys.key_blocks)), np.float32) for c in key_objs]
missing = 0
prev = inst0
frame_sec = []
cut_cams = [np.zeros((b - a + 1, 2, 4, 4), np.float32) for _n, _c, a, b in cut_list]
cut_obs = [bpy.data.objects[c] for _n, c, _a, _b in cut_list]
# 顔の SDF の頭の向き(fpr_export.py の face_sdf): 頭の骨の回りの変化を毎コマ取り、<out>.fpranim.head に書く
head_cap = None
if G.get("FACE_SDF_OBJ") and G.get("FACE_SDF_HEAD"):
    import re as _re
    _fo = bpy.data.objects.get(G["FACE_SDF_OBJ"])
    _ha = _fo.find_armature() if _fo else None
    if _ha is not None:
        _hum = _ha.data.get("fp_humanoid")
        _nm = _hum.get("頭") if _hum else None
        if not _nm or _nm not in _ha.pose.bones:
            _c = [b.name for b in _ha.pose.bones if b.name == "頭" or _re.search(r"(?i)(^|[^a-z])head$", b.name)]
            _nm = _c[0] if _c else None
        if _nm:
            head_cap = (_ha, _ha.pose.bones[_nm], np.zeros((len(FRAMES), 3, 3)))
            print("@@sdf_head bone", _ha.name, _nm, flush=True)
for fi, f in enumerate(FRAMES):
    tf = time.perf_counter()
    sc.frame_set(f)
    if head_cap is not None:
        head_cap[2][fi] = np.array((head_cap[0].matrix_world @ head_cap[1].matrix).to_3x3().normalized())
    dg = bpy.context.evaluated_depsgraph_get()
    v, p = cam_mats(dg)
    cams[fi, 0], cams[fi, 1] = v, p
    for ci, (_n, _c, a, b) in enumerate(cut_list):
        if a <= f <= b:
            cut_cams[ci][f - a, 0], cut_cams[ci][f - a, 1] = cam_mats(dg, cut_obs[ci])
    prev, miss = inst_mats(dg, prev)
    insts[fi] = prev
    missing = max(missing, miss)
    bones[fi] = bone_mats(dg)
    armw[fi] = arm_world(dg)
    for kv, vals in zip(keyvals, key_values(dg)):
        kv[fi] = vals
    for c in early_cache:
        me = c["ob"].evaluated_get(dg).data
        if fi == 0:
            c["frames"] = np.zeros((len(FRAMES), meshes[c["mi"]]["nv"], 3), np.float32)
        if len(me.vertices) != meshes[c["mi"]]["nv"]:
            continue
        co = np.empty(len(me.vertices) * 3, np.float32)
        me.vertices.foreach_get("co", co)
        c["frames"][fi] = co.reshape(-1, 3)
    frame_sec.append(time.perf_counter() - tf)
times["light_frame_sec_median"] = round(float(np.median(frame_sec)), 4)
for c in early_cache:   # 次の段(静止形・ウェイト)は前と同じく全部切った状態から
    set_mods(c, "off")
lap("light_pass_sec")

# アニメの入っているキー(コマで値が変わる)
anim_keys = []    # key_objs と同じ並び: 変わるキーの番号のリスト
for c, kv in zip(key_objs, keyvals):
    var = np.nonzero(kv.max(0) - kv.min(0) > 1e-6)[0]
    anim_keys.append([int(j) for j in var])
    c["const_vals"] = kv[0]

# ---- B. 静止形・ウェイト・キーの差分(アーマチュアを切り、キーのアニメを止めて評価) --------
sc.frame_set(F0)
saved_anim = []
for c, ak in zip(key_objs, anim_keys):
    k = c["ob"].data.shape_keys
    ad = k.animation_data
    saved_anim.append((ad.action, [(fc, fc.mute) for fc in ad.drivers], [kb.value for kb in k.key_blocks]))
    ad.action = None
    for fc in ad.drivers:
        fc.mute = True
    for j, kb in enumerate(k.key_blocks):
        kb.value = 0.0 if j in ak else float(c["const_vals"][j])
skin = [c for c in cand.values() if c["mode"] == "SKIN"]
for c in cand.values():
    set_mods(c, "noarm" if c["mode"] == "SKIN" else "off")
# パーティクルの髪: 描画と同じ段数・子の数でビューポートも評価させる
for c in skin:
    for m in c["ob"].modifiers:
        if m.type == "PARTICLE_SYSTEM" and m.show_render and m.particle_system.settings.type == "HAIR":
            st = m.particle_system.settings
            if st.display_step != st.render_step:
                st.display_step = st.render_step
            if st.child_percent != st.rendered_child_count:
                st.child_percent = st.rendered_child_count

# ウェイトを属性へ写すジオメトリノード(名前の入力を 32 個ずつ)
CH = 32


def weight_group(ci):
    name = f"FPRW_c{ci}"
    ng = bpy.data.node_groups.get(name)
    if ng:
        return ng
    ng = bpy.data.node_groups.new(name, "GeometryNodeTree")
    ng.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    ng.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    for k in range(CH):
        ng.interface.new_socket(f"n{k}", in_out="INPUT", socket_type="NodeSocketString")
    gi = ng.nodes.new("NodeGroupInput")
    go = ng.nodes.new("NodeGroupOutput")
    prevs = gi.outputs[0]
    for k in range(CH):
        na = ng.nodes.new("GeometryNodeInputNamedAttribute")
        na.data_type = "FLOAT"
        ng.links.new(gi.outputs[k + 1], na.inputs["Name"])
        st = ng.nodes.new("GeometryNodeStoreNamedAttribute")
        st.data_type = "FLOAT"
        st.domain = "POINT"
        st.inputs["Name"].default_value = f"fprw{ci}_{k}"
        ng.links.new(prevs, st.inputs["Geometry"])
        ng.links.new(na.outputs["Attribute"], st.inputs["Value"])
        prevs = st.outputs["Geometry"]
    ng.links.new(prevs, go.inputs[0])
    return ng


added = []
for c in skin:
    ob = c["ob"]
    ai = arm_index[c["arm"].name]
    deform = {b.name: j for j, b in enumerate(c["arm"].data.bones) if b.use_deform}
    groups = [(vg.name, deform[vg.name]) for vg in ob.vertex_groups if vg.name in deform]
    c["groups"] = groups
    c["ai"] = ai
    for ci in range((len(groups) + CH - 1) // CH):
        ng = weight_group(ci)
        md = ob.modifiers.new(f"__fprw{ci}", "NODES")
        md.node_group = ng
        ids = [it.identifier for it in ng.interface.items_tree if getattr(it, "in_out", "") == "INPUT"
               and it.socket_type == "NodeSocketString"]
        for k in range(CH):
            gk = ci * CH + k
            md[ids[k]] = groups[gk][0] if gk < len(groups) else ""
        added.append((ob, md))
dg = bpy.context.evaluated_depsgraph_get()
dg.update()
lap("rest_eval_sec")
K = 8
for c in skin:
    me = c["ob"].evaluated_get(dg).data
    nv = len(me.vertices)
    if nv != meshes[c["mi"]]["nv"]:
        c["mode"] = "CACHE"; reasons[c["ob"].name] = f"topology {nv}!={meshes[c['mi']]['nv']}"
        continue
    rest = np.empty(nv * 3, np.float32)
    me.vertices.foreach_get("co", rest)
    c["rest"] = rest.reshape(nv, 3)
    ng_ = len(c["groups"])
    w = np.zeros((nv, max(ng_, 1)), np.float32)
    for gk in range(ng_):
        at = me.attributes.get(f"fprw{gk // CH}_{gk % CH}")
        if at is not None:
            at.data.foreach_get("value", w[:, gk])
    w[w < 0] = 0
    kk = min(K, w.shape[1])
    if w.shape[1] > kk:
        top = np.argpartition(-w, kk - 1, axis=1)[:, :kk]
    else:
        top = np.tile(np.arange(w.shape[1]), (nv, 1))
    tw = np.take_along_axis(w, top, 1)
    order = np.argsort(-tw, axis=1)                  # 重い順(デュアルクォータニオンの符号の基準 = 先頭)
    top = np.take_along_axis(top, order, 1)
    tw = np.take_along_axis(tw, order, 1)
    lost = (w.sum(1) - tw.sum(1)).max() if ng_ else 0.0
    gb = np.array([g[1] for g in c["groups"]] or [0], np.int64)
    bidx = gb[top] + bone_base[c["ai"]]
    ii = np.zeros((nv, K), np.uint32)
    ww = np.zeros((nv, K), np.float32)
    ii[:, :kk] = bidx
    ww[:, :kk] = tw
    c["infl_i"], c["infl_w"], c["infl_lost"] = ii, ww, float(lost)
for ob, md in added:
    ob.modifiers.remove(md)
lap("weights_sec")


# ---- 髪: 静止形で Curves に変え、毛ごとに根元の頂点のウェイトと色をもらう -----------
def corner_of_vertex(cv, nv):
    idx = np.zeros(nv, np.int64)
    idx[cv[::-1]] = np.arange(len(cv) - 1, -1, -1)
    return idx


def convert_hair(ob):
    """評価済みの髪(子を含む)を全部。[(点 nx3, 毛の区切り)]。点はエミッターのオブジェクト空間"""
    out = []
    for k, ps in enumerate(ob.particle_systems):
        md = next((m for m in ob.modifiers if m.type == "PARTICLE_SYSTEM" and m.particle_system == ps), None)
        if md is None or not md.show_render or ps.settings.type != "HAIR" or ps.settings.render_type != "PATH":
            continue
        ob.particle_systems.active_index = k
        mi_ = ps.settings.material - 1
        mat_ = ob.material_slots[mi_].material if 0 <= mi_ < len(ob.material_slots) else None
        # 眉・まつ毛の毛(FreePencil の leaf_clump が fp_brow の AOV を足した材質): 描画側で小さく閉じて塗る
        brow = bool(mat_ and mat_.use_nodes and mat_.node_tree and any(
            n.type == "OUTPUT_AOV" and n.aov_name == "fp_brow" for n in mat_.node_tree.nodes))
        before = set(bpy.data.objects)
        with bpy.context.temp_override(active_object=ob, object=ob, selected_objects=[ob], selected_editable_objects=[ob]):
            bpy.ops.curves.convert_from_particle_system()
        for o in [o for o in bpy.data.objects if o not in before]:
            cvs = o.data
            n = len(cvs.points)
            if n:
                pts = np.empty(n * 3, np.float32)
                cvs.points.foreach_get("position", pts)
                off = np.empty(len(cvs.curves) + 1, np.int32)
                cvs.curve_offset_data.foreach_get("value", off)
                out.append((pts.reshape(n, 3), off, brow))
            bpy.data.objects.remove(o)
            bpy.data.hair_curves.remove(cvs)
    return out


class only_visible:
    """変換の間だけ、指定した物(とそのアーマチュア)以外をビューポートから隠す。毎回の評価を小さくする"""
    def __init__(self, obs):
        self.keep = set(obs) | {m.object for o in obs for m in o.modifiers if m.type == "ARMATURE" and m.object}
    def __enter__(self):
        self.saved = [(o, o.hide_viewport) for o in sc.objects if o not in self.keep and not o.hide_viewport]
        for o, _h in self.saved:
            o.hide_viewport = True
    def __exit__(self, *a):
        for o, h in self.saved:
            o.hide_viewport = h


def hair_key(c):
    """同じ髪になる物: メッシュ・粒子の設定と種・静止形が同じ"""
    ob = c["ob"]
    ps = tuple((m.particle_system.settings.name, m.particle_system.seed, m.particle_system.child_seed)
               for m in ob.modifiers if m.type == "PARTICLE_SYSTEM" and m.show_render)
    return (ob.data.name, ps, hash(np.round(c["rest"], 5).tobytes()))


hair_objs = [c for c in skin if "rest" in c and any(m.type == "PARTICLE_SYSTEM" and m.show_render for m in c["ob"].modifiers)]
reps = {}
for c in hair_objs:
    reps.setdefault(hair_key(c), c)
hair_cache = {}
_th = time.perf_counter()
with only_visible([c["ob"] for c in reps.values()]):
    times["hair_hide_sec"] = round(time.perf_counter() - _th, 3)
    for k, c in reps.items():
        hair_cache[k] = convert_hair(c["ob"])
    times["hair_convert_sec"] = round(time.perf_counter() - _th, 3)
times["hair_unhide_sec"] = round(time.perf_counter() - _th - times["hair_convert_sec"], 3)
times["hair_unique"] = len(reps)
hair_n = 0
bind_cache = {}      # 髪のキー -> (点, 線分, 点 -> 頂点, 根元の最大距離)。同じ髪の物は結び付けも同じ
_tb = time.perf_counter()
for c in hair_objs:
    hk = hair_key(c)
    c["hair_rep"] = reps[hk]["ob"].name
    groups = sorted(hair_cache[hk], key=lambda g_: g_[2])   # 眉の毛を後ろに(点の番号で見分ける)
    if not groups:
        continue
    nbrow = int(sum(len(g_[0]) for g_ in groups if g_[2]))
    if hk not in bind_cache:
        pts = np.concatenate([g[0] for g in groups])
        roots, lines = [], []
        base = 0
        for g_pts, off, _b in groups:
            cnt = np.diff(off)
            first = off[:-1] + base
            roots.append(np.repeat(first, cnt))                       # 点 -> 根元の点
            seg = np.arange(len(g_pts)) + base
            last = np.zeros(len(g_pts), bool)
            last[off[1:] - 1] = True
            a_ = seg[~last]
            lines.append(np.stack([a_, a_ + 1], 1))
            base += len(g_pts)
        roots = np.concatenate(roots)
        lines = np.concatenate(lines).astype(np.uint32)
        # 根元 -> 一番近い静止形の頂点(力まかせ、塊ごと)
        rest = c["rest"]
        uniq, inv = np.unique(roots, return_inverse=True)
        near = np.empty(len(uniq), np.int64)
        rr = (rest.astype(np.float64) ** 2).sum(1)
        rt = rest.T.astype(np.float64)
        for i0 in range(0, len(uniq), 2048):
            q = pts[uniq[i0:i0 + 2048]].astype(np.float64)
            near[i0:i0 + 2048] = (rr[None, :] - 2 * q @ rt).argmin(1)
        rd = float(np.sqrt(np.maximum(((pts[uniq] - rest[near]) ** 2).sum(1), 0)).max())
        bind_cache[hk] = (pts, lines, near[inv], rd)
    pts, lines, pv, rd = bind_cache[hk]
    md_ = meshes[c["mi"]]
    def colr(col, dom):
        if dom == 2:
            return col.reshape(-1, 4)[corner_of_vertex(md_["cvert"], md_["nv"])[pv]]
        if dom == 1:
            return col.reshape(-1, 4)[pv]
        return np.zeros((len(pv), 4), np.float16)
    c["hair"] = dict(rest=pts, infl_i=c["infl_i"][pv], infl_w=c["infl_w"][pv], lines=lines,
                     col=colr(md_["col"], md_["dom"]).astype(np.float16), col2=colr(md_["col2"], md_["dom2"]).astype(np.float16),
                     root_dist=rd, nbrow=nbrow)
    hair_n += len(pts)
times["hair_points"] = hair_n
times["hair_bind_sec"] = round(time.perf_counter() - _tb, 3)
lap("hair_sec")

# キーの差分: j 番目の「変わるキー」を各物いっせいに 1 へ
kobj = {c["mi"]: (c, ak) for c, ak in zip(key_objs, anim_keys) if c["mode"] == "SKIN" and "rest" in c}
for c, ak in kobj.values():
    c["kdelta"] = np.zeros((len(ak), len(c["rest"]), 3), np.float32)
maxk = max([len(ak) for c, ak in kobj.values()] or [0])
for j in range(maxk):
    probe = {}
    for c, ak in kobj.values():
        k = c["ob"].data.shape_keys
        for jj, kj in enumerate(ak):
            kb = k.key_blocks[kj]
            if jj == j:
                v = min(max(1.0, kb.slider_min), kb.slider_max) or 1.0
                kb.value = v
                probe[c["mi"]] = v
            else:
                kb.value = 0.0
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    for c, ak in kobj.values():
        if c["mi"] not in probe:
            continue
        me = c["ob"].evaluated_get(dg).data
        co = np.empty(len(c["rest"]) * 3, np.float32)
        me.vertices.foreach_get("co", co)
        c["kdelta"][j] = (co.reshape(-1, 3) - c["rest"]) / probe[c["mi"]]
lap("key_delta_sec")

# アニメを戻す
for (act, drv, vals), c in zip(saved_anim, key_objs):   # キーの値も戻す(戻さないと後の確かめ・形キャッシュの形が数 mm ずれた)
    ad = c["ob"].data.shape_keys.animation_data
    ad.action = act
    for fc, mu in drv:
        fc.mute = mu
    for kb, v in zip(c["ob"].data.shape_keys.key_blocks, vals):
        kb.value = v


# ---- FPR と同じ式(numpy) -----------------------------------------------------
def mat_to_quat(m):
    """3x3(正規直交)-> (w,x,y,z)。Blender の mat3_normalized_to_quat と同じ分岐"""
    tr = m[0, 0] + m[1, 1] + m[2, 2]
    if tr > 0:
        s = 2.0 * np.sqrt(1.0 + tr)
        return np.array([0.25 * s, (m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s])
    if m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = 2.0 * np.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2])
        return np.array([(m[2, 1] - m[1, 2]) / s, 0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s])
    if m[1, 1] > m[2, 2]:
        s = 2.0 * np.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2])
        return np.array([(m[0, 2] - m[2, 0]) / s, (m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s])
    s = 2.0 * np.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1])
    return np.array([(m[1, 0] - m[0, 1]) / s, (m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s])


def dq_of(b34):
    """骨の行列(3x4)-> 8 個(実部 w,x,y,z / 双対部)。拡大縮小がある骨は scale=True"""
    m = b34[:, :3].astype(np.float64)
    sx = np.linalg.norm(m, axis=0)
    scaled = bool(np.abs(sx - 1).max() > 1e-3 or np.linalg.det(m) < 0)
    q = mat_to_quat(m / sx)
    t = b34[:, 3]
    w, x, y, z = q
    d = np.array([-0.5 * (t[0] * x + t[1] * y + t[2] * z),
                  0.5 * (t[0] * w + t[1] * z - t[2] * y),
                  0.5 * (-t[0] * z + t[1] * w + t[2] * x),
                  0.5 * (t[0] * y - t[1] * x + t[2] * w)])
    return np.concatenate([q, d]), scaled


def skin_np(c, fi):
    """1 物・1 コマの世界座標(FPR の skin.hlsl と同じ式)"""
    p = c["rest"].astype(np.float64)
    if "kdelta" in c:
        ki = list(kobj[c["mi"]][1])
        kv = keyvals[key_objs.index(c)][fi, ki]
        p = p + np.tensordot(kv, c["kdelta"], axes=(0, 0))
    obw = insts[fi, c["inst"]].astype(np.float64)
    aw = armw[fi, c["ai"]]
    pre = np.linalg.inv(aw) @ obw
    q = p @ pre[:3, :3].T + pre[:3, 3]
    ii, ww = c["infl_i"], c["infl_w"].astype(np.float64)
    tot = ww.sum(1)
    B = bones[fi].astype(np.float64)
    if not c["dq"]:
        M = np.einsum("vk,vkij->vij", ww, B[ii])                   # nv x 3 x 4
        r = np.einsum("vij,vj->vi", M[:, :, :3], q) + M[:, :, 3]
        ok = tot > 1e-4
        r[ok] /= tot[ok, None]
        r[~ok] = q[~ok]
    else:
        dqs = np.array([dq_of(b)[0] for b in B])                    # nb x 8
        D = dqs[ii]                                                 # nv x K x 8
        # 足す前に符号をそろえる(Blender: 合計との内積が負なら重みを反転。最初の骨が基準)
        ref = D[:, 0, :4]
        sign = np.where(np.einsum("vkq,vq->vk", D[:, :, :4], ref) < 0, -1.0, 1.0)
        S = np.einsum("vk,vkq->vq", ww * sign, D)
        w_, x_, y_, z_ = S[:, 0], S[:, 1], S[:, 2], S[:, 3]
        t0, t1, t2, t3 = S[:, 4], S[:, 5], S[:, 6], S[:, 7]
        len2 = w_ * w_ + x_ * x_ + y_ * y_ + z_ * z_
        inv = np.where(len2 > 0, 1.0 / np.maximum(len2, 1e-30), 0)
        R = np.empty((len(q), 3, 3))
        R[:, 0, 0] = w_ * w_ + x_ * x_ - y_ * y_ - z_ * z_
        R[:, 1, 0] = 2 * (x_ * y_ + w_ * z_)
        R[:, 2, 0] = 2 * (x_ * z_ - w_ * y_)
        R[:, 0, 1] = 2 * (x_ * y_ - w_ * z_)
        R[:, 1, 1] = w_ * w_ + y_ * y_ - x_ * x_ - z_ * z_
        R[:, 2, 1] = 2 * (y_ * z_ + w_ * x_)
        R[:, 0, 2] = 2 * (x_ * z_ + w_ * y_)
        R[:, 1, 2] = 2 * (y_ * z_ - w_ * x_)
        R[:, 2, 2] = w_ * w_ + z_ * z_ - x_ * x_ - y_ * y_
        T = np.stack([2 * (-t0 * x_ + w_ * t1 - t2 * z_ + y_ * t3),
                      2 * (-t0 * y_ + t1 * z_ - x_ * t3 + w_ * t2),
                      2 * (-t0 * z_ + x_ * t2 + w_ * t3 - t1 * y_)], 1)
        r = (np.einsum("vij,vj->vi", R, q) + T) * inv[:, None]
        ok = tot > 1e-4
        r[~ok] = q[~ok]
    return r @ aw[:3, :3].T + aw[:3, 3]


# ---- C. 確かめ: 何コマかで Blender の実際の形と比べる -------------------------
for c in cand.values():
    set_mods(c, "render")
if reuse is not None:
    NVAL = 0
val_frames = sorted(set([0, F - 1] + [int(round(x)) for x in np.linspace(0, F - 1, max(NVAL, 2))]))[:max(NVAL, 2)]
err = {c["mi"]: 0.0 for c in cand.values()}
moved = {c["mi"]: 0.0 for c in cand.values()}
base_pos = {}
for fi in (val_frames if reuse is None else []):
    sc.frame_set(FRAMES[fi])
    dg = bpy.context.evaluated_depsgraph_get()
    for c in cand.values():
        me = c["ob"].evaluated_get(dg).data
        nv = len(me.vertices)
        if nv != meshes[c["mi"]]["nv"]:
            if c["mode"] == "SKIN":
                reasons[c["ob"].name] = "topology_changes"
            c["mode"] = "BAD"
            continue
        co = np.empty(nv * 3, np.float32)
        me.vertices.foreach_get("co", co)
        obw = np.array(c["ob"].evaluated_get(dg).matrix_world, dtype=np.float64)
        wpos = co.reshape(-1, 3) @ obw[:3, :3].T + obw[:3, 3]
        if c["mi"] not in base_pos:
            base_pos[c["mi"]] = co.reshape(-1, 3).copy()
        else:
            moved[c["mi"]] = max(moved[c["mi"]], float(np.abs(co.reshape(-1, 3) - base_pos[c["mi"]]).max()))
        if c["mode"] == "SKIN" and "rest" in c:
            e = float(np.linalg.norm(skin_np(c, fi) - wpos, axis=1).max())
            err[c["mi"]] = max(err[c["mi"]], e)
# 髪: 最後の確かめのコマで、Blender の評価した毛(動いた形)とスキニングの予測を比べる(先頭 8 物)
hair_err = {}
fiv = val_frames[-1]
hv = [c for c in cand.values() if "hair" in c and c["mode"] == "SKIN"] if reuse is None else []
hv = ([c for c in hv if c["hair_rep"] != c["ob"].name][:3] + [c for c in hv if c["hair_rep"] == c["ob"].name][:1])
for c in hv:
    with only_visible([c["ob"]]):
        g = sorted(convert_hair(c["ob"]), key=lambda g_: g_[2])
    pts = np.concatenate([x[0] for x in g]) if g else np.zeros((0, 3), np.float32)
    h_ = c["hair"]
    if len(pts) != len(h_["rest"]):
        hair_err[c["ob"].name] = f"count {len(pts)} != {len(h_['rest'])}"
        continue
    hc = dict(rest=h_["rest"], infl_i=h_["infl_i"], infl_w=h_["infl_w"], inst=c["inst"], ai=c["ai"], dq=c["dq"], mi=-1)
    obw = np.array(c["ob"].matrix_world, dtype=np.float64)
    wpos = pts.astype(np.float64) @ obw[:3, :3].T + obw[:3, 3]
    e = np.linalg.norm(skin_np(hc, fiv) - wpos, axis=1)
    hair_err[c["ob"].name] = [round(float(np.median(e)), 5), round(float(e.max()), 5)]
times["hair_err_median_max"] = hair_err
lap("validate_sec")
if reuse is not None:   # 前の判定をそのまま
    for c in cand.values():
        r = reuse[c["ob"].name]
        c["mode"] = r["mode"] if not (r["mode"] == "SKIN" and "rest" not in c) else "CACHE"
        err[c["mi"]] = r.get("err", 0.0)
        if r.get("why"):
            reasons[c["ob"].name] = r["why"]
    times["hair_err_median_max"] = "reused"
for c in (cand.values() if reuse is None else []):
    if c["mode"] == "SKIN" and ("rest" not in c or err[c["mi"]] > TOL):
        if "rest" in c:
            reasons[c["ob"].name] = f"err {err[c['mi']]:.4f}"
        c["mode"] = "CACHE"
    if c["mode"] == "CACHE" and moved[c["mi"]] < 1e-6 and not c["sk_anim"] and c["arm"] is None:
        c["mode"] = "STATIC"           # 動かない(形が変わらない)
cache = [c for c in cand.values() if c["mode"] == "CACHE"]
skin = [c for c in cand.values() if c["mode"] == "SKIN"]

# ---- D. 形キャッシュ: CACHE の物だけモディファイアを入れて全コマ ------------------
for c in cand.values():
    set_mods(c, "render" if c["mode"] == "CACHE" else "off")
done_early = reuse is not None and {c["ob"].name for c in cache} == {c["ob"].name for c in early_cache}
for c in ([] if done_early else cache):
    c["frames"] = np.zeros((F, meshes[c["mi"]]["nv"], 3), np.float32)
if cache and not done_early:
    for fi, f in enumerate(FRAMES):
        sc.frame_set(f)
        dg = bpy.context.evaluated_depsgraph_get()
        for c in cache:
            me = c["ob"].evaluated_get(dg).data
            if len(me.vertices) != meshes[c["mi"]]["nv"]:
                continue
            co = np.empty(len(me.vertices) * 3, np.float32)
            me.vertices.foreach_get("co", co)
            c["frames"][fi] = co.reshape(-1, 3)
lap("cache_pass_sec")

# スキニングする物はインスタンスの行列を単位行列に(GPU が世界座標を書く)。元の行列は pre に入れる
for c in skin:
    c["obw"] = insts[:, c["inst"]].astype(np.float64).copy()
    insts[:, c["inst"]] = np.eye(4, dtype=np.float32)

# ---- 書き出し -------------------------------------------------------------------
# 形式(リトルエンディアン、16 バイト境界):
#  header: 8s magic "FPRANM01", u32 version=1, u32 numFrames, u32 numInst, u32 numBones, u32 numSkin, u32 numCache,
#          u32 numArm, u32 K, Q offFrames(u32 F), Q offCam(F*32 f32), Q offInst(F*numInst*16 f32), Q offBones(F*numBones*12 f32),
#          Q offArmW(F*numArm*16 f32), Q offSkin(SkinRec*numSkin), Q offCache(CacheRec*numCache),
#          v2: u32 numHair, u32 pad, Q offHair(HairRec*numHair)
#  HairRec: u32 skin(スキン表の番号: pre/post・骨の方式を共有), npts, nlines, hasCol2(bit0、v3: 上の 31 ビット = 後ろの眉の毛の点の数); Q offRest(npts*3 f32), offInflI(npts*K u32),
#           offInflW(npts*K f32), offLines(nlines*2 u32、点の番号), offCol(npts half4 mecha_color), offCol2(npts half4 bone_color)
#  SkinRec: u32 mesh, nverts, flags(1=dq), arm, inst, nkeys, boneBase, hasBase(1); Q offRest(nv*3 f32), offInflI(nv*K u32), offInflW(nv*K f32),
#           offKeyDelta(nkeys*nv*3 f32), offKeyVal(F*nkeys f32), offPrePost(F*2*16 f32: pre = arm^-1 @ ob, post = arm)
#  CacheRec: u32 mesh, nverts; Q offPos(F*nv*3 f32)
HDR = struct.Struct("<8sIIIIIIIIQQQQQQQIIQIIQ")   # v3: カットの数・表の位置
CUT = struct.Struct("<48sIIQ")
HAIR = struct.Struct("<IIIIQQQQQQ")
SKIN = struct.Struct("<IIIIIIIIQQQQQQ")
CACHE = struct.Struct("<IIQ")
out = PREFIX + ".fpranim"
tmp = out + ".tmp"


def pad(f):
    p_ = (-f.tell()) % 16
    if p_:
        f.write(b"\0" * p_)


def put(f, a):
    pad(f)
    o = f.tell()
    a = np.ascontiguousarray(a)
    if a.size:
        f.write(memoryview(a))
    return o


with open(tmp, "wb") as f:
    f.write(b"\0" * HDR.size)
    oF = put(f, np.array(FRAMES, np.uint32))
    oC = put(f, cams)
    oI = put(f, insts)
    oB = put(f, bones)
    oA = put(f, armw.astype(np.float32))
    srec = []
    for c in skin:
        nv = len(c["rest"])
        kd = c.get("kdelta", np.zeros((0, nv, 3), np.float32))
        if "kdelta" in c:
            ki = list(kobj[c["mi"]][1])
            kvv = keyvals[key_objs.index(c)][:, ki]
        else:
            kvv = np.zeros((F, 0), np.float32)
        pp = np.zeros((F, 2, 4, 4), np.float32)
        for fi in range(F):
            aw = armw[fi, c["ai"]]
            pp[fi, 0] = np.linalg.inv(aw) @ c["obw"][fi]
            pp[fi, 1] = aw
        offs = [put(f, c["rest"]), put(f, c["infl_i"]), put(f, c["infl_w"]), put(f, kd), put(f, kvv.astype(np.float32)),
                put(f, pp)]
        srec.append((c["mi"], nv, 1 if c["dq"] else 0, c["ai"], c["inst"], kd.shape[0], bone_base[c["ai"]] if c["ai"] >= 0 else 0, 1, *offs))   # pad0 = その体の骨の始まり, pad1 = 1(pad0 が入っている印)
    crec = []
    for c in cache:
        crec.append((c["mi"], meshes[c["mi"]]["nv"], put(f, c["frames"])))
    pad(f)
    oS = f.tell()
    for r_ in srec:
        f.write(SKIN.pack(*r_))
    pad(f)
    oK = f.tell()
    for r_ in crec:
        f.write(CACHE.pack(*r_))
    hrec = []
    for si, c in enumerate(skin):
        h_ = c.get("hair")
        if h_ is None:
            continue
        offs = [put(f, h_["rest"]), put(f, h_["infl_i"]), put(f, h_["infl_w"]), put(f, h_["lines"]), put(f, h_["col"]), put(f, h_["col2"])]
        hrec.append((si, len(h_["rest"]), len(h_["lines"]), (1 if len(h_["col2"]) else 0) | (h_.get("nbrow", 0) << 1), *offs))
    pad(f)
    oH = f.tell()
    for r_ in hrec:
        f.write(HAIR.pack(*r_))
    curec = [(n.encode("utf-8")[:47], a - F0, b - a + 1, put(f, cc)) for (n, _c, a, b), cc in zip(cut_list, cut_cams)]
    pad(f)
    oU = f.tell()
    for r_ in curec:
        f.write(CUT.pack(*r_))
    f.seek(0)
    f.write(HDR.pack(b"FPRANM01", 3, F, len(instances), nb_total, len(skin), len(cache), len(arm_list), K,
                     oF, oC, oI, oB, oA, oS, oK, len(hrec), 0, oH, len(curec), 0, oU))
os.replace(tmp, out)
lap("write_sec")
times["total_sec"] = round(time.perf_counter() - T0, 3)
dq_scaled = 0
info = dict(frames=[F0, F1, STEP], num_frames=F, cuts=[list(c) for c in cut_list], instances=len(instances), missing_instances=missing,
            bones=nb_total, armatures=len(arm_list), skin=len(skin), cache=len(cache),
            skin_verts=int(sum(len(c["rest"]) for c in skin)), cache_verts=int(sum(meshes[c["mi"]]["nv"] for c in cache)),
            skin_dq=sum(1 for c in skin if c["dq"]), skin_keys=sum(1 for c in skin if "kdelta" in c),
            hair_objects=sum(1 for c in skin if "hair" in c), hair_points=int(sum(len(c["hair"]["rest"]) for c in skin if "hair" in c)),
            hair_lines=int(sum(len(c["hair"]["lines"]) for c in skin if "hair" in c)),
            hair_root_dist_max=max([c["hair"]["root_dist"] for c in skin if "hair" in c] or [0]),
            bytes=os.path.getsize(out), times=times, tol=TOL, val_frames=[FRAMES[x] for x in val_frames],
            per_object={c["ob"].name: dict(mode=c["mode"], err=round(err.get(c["mi"], 0), 6), dq=c["dq"],
                                           keys=len(kobj[c["mi"]][1]) if c["mi"] in kobj else 0,
                                           lost=round(c.get("infl_lost", 0), 4), why=reasons.get(c["ob"].name, ""))
                        for c in cand.values()})
with open(out + ".json", "w", encoding="utf-8") as f:
    json.dump(info, f, ensure_ascii=False, indent=1)
if head_cap is not None:   # 頭の前(水平)をコマごとに: 1 コマ目の向き(書き出しで焼いた向き)を頭の骨の回りの変化で回す
    _F0 = np.array(G["FACE_SDF_HEAD"], np.float64)
    _R0 = head_cap[2][0]
    _hf = np.zeros((len(FRAMES), 3), np.float32)
    for fi in range(len(FRAMES)):
        v = head_cap[2][fi] @ _R0.T @ _F0
        v[2] = 0.0
        _hf[fi] = v / max(np.linalg.norm(v), 1e-9)
    with open(out + ".head", "wb") as f:
        f.write(b"FPRHEAD1" + struct.pack("<I", len(FRAMES)) + _hf.tobytes())
    _yaw = np.degrees(np.arctan2(_hf[:, 1], _hf[:, 0]))
    print("@@sdf_head frames", len(FRAMES), "yaw min/max", round(float(_yaw.min()), 1), round(float(_yaw.max()), 1), flush=True)
print("@@fpr_anim", json.dumps({k: v for k, v in info.items() if k != "per_object"}, ensure_ascii=False), flush=True)
