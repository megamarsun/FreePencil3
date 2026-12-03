"""書き出しの前の下ごしらえ(Blender の中で 1 回だけ。実行時の FPR は Blender を使わない)。
fpr_export.py が深度グラフを評価する前に呼ぶ。.blend には保存しない(書き出しの間だけ場面を変える)。

  1. 毛(パーティクルの毛・カーブの毛)-> 細い三角柱のメッシュ。うぶ毛(物の大きさの 1% より短い)は描かない
  2. カーブ・文字・面(CURVE / FONT / SURFACE / META)-> メッシュ
  3. 手続きの色(ノイズ・ボロノイ・グラデーション・ジオメトリ・シェーダーの混ぜなど)-> 物ごとに絵へ焼く(Cycles、UV の上)
     材質を写して、BSDF を「地の色をそのまま出す発光」に差し替えて EMIT で焼く = 光や陰に関係ない地の色だけが残る

どれも環境変数で切れる: FPR_HAIR=0 / FPR_CURVES=0 / FPR_BAKE=0。焼く絵の大きさ FPR_BAKE_SIZE(既定: 焼く物 16 個まで 1024・48 個まで 512・それより多いと 256)。
"""
import os
import time

import bpy
import numpy as np

LOG = []
HAIR_MATS = set()   # 毛にした材質(fpr_export が葉と同じ「かたまりの縁」で描く: 毛 1 本ずつの線は出さない)
HAIR_SEG = 6        # 毛 1 本の節の数(多いと三角形が増えるだけ)
HAIR_RMIN = float(os.environ.get("FPR_HAIR_RMIN", "0.0006"))   # 毛の太さの下限(物の対角線に対する割合)。細すぎると 1 画素に満たない
# ひげ: このパーティクルの毛(モディファイアの名前、カンマ区切り)は、太さの下限を使わず「画面で WHISKER_PX 画素」の細い線にし、
# 材質を写して線を出さない(fpr_export が WHISKER_MATS を線の段から外す)。モデルごとに sel.json の fpr.whisker で付ける
HAIR_WHISKER = set(x for x in os.environ.get("FPR_HAIR_WHISKER", "").split(",") if x)
WHISKER_PX = float(os.environ.get("FPR_WHISKER_PX", "1.5"))   # ひげの太さ(書き出す解像度の画素。2 倍レンダなら出す絵ではこの半分)
WHISKER_MATS = set()
HAIR_ROOT_UV = os.environ.get("FPR_HAIR_ROOT_UV", "1") != "0"   # 毛に根元の体の UV を持たせる(Blender の毛は生えている所の UV で絵を読む)


def log(*a):
    s = " ".join(str(x) for x in a)
    LOG.append(s)
    print("@@fpr_prep", s, flush=True)


def _link(sc, ob):
    sc.collection.objects.link(ob)


def _visible(ob):
    return not ob.hide_render and ob.visible_get() if hasattr(ob, "visible_get") else not ob.hide_render


# ---------------------------------------------------------------- 1. 毛
def _tube_mesh(name, strands, radii, sides=3, root_uv=None):
    """strands: [(P,3) 世界座標] -> 三角柱(sides 角)の帯のメッシュ。radii: 根元の半径(本ごと)。先は 35% に細る。
    root_uv: (本数, 2) 根元の体の UV。あれば 2 つ目の UV「fpr_root_uv」に 1 本ずつ同じ値で入れる"""
    vs, fs, uvs, ruvs = [], [], [], []
    base = 0
    ang = np.arange(sides) * (2 * np.pi / sides)
    rng = np.random.default_rng(1)
    for si, (P, r0) in enumerate(zip(strands, radii)):
        n = len(P)
        if n < 2:
            continue
        if n > HAIR_SEG + 1:                     # 節を減らす(長さに沿って等間隔に取り直す)
            L = np.r_[0, np.cumsum(np.linalg.norm(np.diff(P, axis=0), axis=1))]
            tt = np.linspace(0, L[-1], HAIR_SEG + 1)
            P = np.stack([np.interp(tt, L, P[:, k]) for k in range(3)], -1)
            n = len(P)
        d = np.gradient(P, axis=0)
        d /= np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-9)
        ref = np.array([0.0, 0.0, 1.0]) if abs(d[0, 2]) < 0.9 else np.array([1.0, 0.0, 0.0])
        u = np.cross(d, ref)
        u /= np.maximum(np.linalg.norm(u, axis=1, keepdims=True), 1e-9)
        v = np.cross(d, u)
        rr = r0 * np.linspace(1.0, 0.35, n)[:, None]
        ring = P[:, None, :] + rr[:, :, None] * (np.cos(ang)[None, :, None] * u[:, None, :] + np.sin(ang)[None, :, None] * v[:, None, :])
        vs.append(ring.reshape(-1, 3))
        i = np.arange(n - 1)[:, None] * sides + np.arange(sides)[None, :]
        j = np.arange(n - 1)[:, None] * sides + (np.arange(sides)[None, :] + 1) % sides
        q = np.stack([i, j, j + sides, i + sides], -1).reshape(-1, 4) + base
        fs.append(q)
        # 毛の UV: u = 根元 0 から先 1 への割合(Hair Info の Intercept)、v = 1 本ごとの乱数(Random)。
        # 書き出しが材質の「先へ透ける」などをこの UV の絵にして、画素ごとに切り抜く(ゲームの毛のカードと同じ)
        uvs.append(np.stack([np.repeat(np.linspace(0.0, 1.0, n), sides), np.full(n * sides, rng.random())], -1))
        if root_uv is not None:
            ruvs.append(np.broadcast_to(root_uv[si], (n * sides, 2)))
        base += n * sides
    if not vs:
        return None
    V = np.concatenate(vs).astype(np.float32)
    F = np.concatenate(fs).astype(np.int32)
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(V))
    me.vertices.foreach_set("co", V.reshape(-1))
    me.loops.add(len(F) * 4)
    me.loops.foreach_set("vertex_index", F.reshape(-1))
    me.polygons.add(len(F))
    me.polygons.foreach_set("loop_start", np.arange(0, len(F) * 4, 4, dtype=np.int32))
    me.polygons.foreach_set("loop_total", np.full(len(F), 4, np.int32))
    me.update(calc_edges=True)
    me.validate()
    U = np.concatenate(uvs).astype(np.float32)
    if len(me.loops) != len(F) * 4:      # validate で面が減ったら UV は付けない(切り抜かずに描く)
        return me
    uvl = me.uv_layers.new(name="fpr_hair_uv")
    uvl.data.foreach_set("uv", U[F.reshape(-1)].reshape(-1))
    if ruvs:
        RU = np.concatenate(ruvs).astype(np.float32)
        rl = me.uv_layers.new(name="fpr_root_uv")
        rl.data.foreach_set("uv", RU[F.reshape(-1)].reshape(-1))
        me.uv_layers.active = uvl
        uvl.active_render = True
    return me


def _root_uv(ob, roots):
    """毛の根元(世界座標 (N,3))-> 体(評価したメッシュ)のいちばん近い三角形の UV(重心の割合で補う)。描く UV が無ければ None"""
    from mathutils import Vector
    from mathutils.bvhtree import BVHTree
    dg = bpy.context.evaluated_depsgraph_get()
    ev = ob.evaluated_get(dg)
    me = ev.to_mesh()
    try:
        lay = next((l for l in me.uv_layers if l.active_render), None) or (me.uv_layers[0] if len(me.uv_layers) else None)
        if lay is None:
            return None
        me.calc_loop_triangles()
        nv, nl, nt = len(me.vertices), len(me.loops), len(me.loop_triangles)
        co = np.empty(nv * 3, np.float32)
        me.vertices.foreach_get("co", co)
        mw = np.array(ob.matrix_world)
        co = (np.c_[co.reshape(-1, 3), np.ones(nv)] @ mw.T)[:, :3]
        tv = np.empty(nt * 3, np.int32)
        me.loop_triangles.foreach_get("vertices", tv)
        tl = np.empty(nt * 3, np.int32)
        me.loop_triangles.foreach_get("loops", tl)
        tv, tl = tv.reshape(-1, 3), tl.reshape(-1, 3)
        uv = np.empty(nl * 2, np.float32)
        lay.data.foreach_get("uv", uv)
        uv = uv.reshape(-1, 2)
        bvh = BVHTree.FromPolygons([tuple(v) for v in co], [tuple(t) for t in tv])
        N = len(roots)
        idx = np.zeros(N, np.int32)
        loc = np.array(roots, np.float64)
        for i in range(N):
            r = bvh.find_nearest(Vector(roots[i]))
            if r[2] is not None:
                idx[i] = r[2]
                loc[i] = r[0]
        a, b, c = co[tv[idx, 0]], co[tv[idx, 1]], co[tv[idx, 2]]
        v0, v1, v2 = b - a, c - a, loc - a
        d00 = (v0 * v0).sum(1); d01 = (v0 * v1).sum(1); d11 = (v1 * v1).sum(1)
        d20 = (v2 * v0).sum(1); d21 = (v2 * v1).sum(1)
        den = np.maximum(d00 * d11 - d01 * d01, 1e-20)
        w1 = np.clip((d11 * d20 - d01 * d21) / den, 0, 1)
        w2 = np.clip((d00 * d21 - d01 * d20) / den, 0, 1)
        w0 = np.clip(1 - w1 - w2, 0, 1)
        out = uv[tl[idx, 0]] * w0[:, None] + uv[tl[idx, 1]] * w1[:, None] + uv[tl[idx, 2]] * w2[:, None]
        return out.astype(np.float32)
    finally:
        ev.to_mesh_clear()


def _px_size(sc, P):
    """世界座標の点(N,3)での 1 画素の大きさ(m)。カメラが無ければ None"""
    cam = sc.camera
    if cam is None or cam.type != "CAMERA":
        return None
    r = sc.render
    w = r.resolution_x * r.resolution_percentage / 100.0
    h = r.resolution_y * r.resolution_percentage / 100.0
    cd = cam.data
    if cd.type == "ORTHO":
        return np.full(len(P), cd.ortho_scale / max(w, h))
    fov = cd.angle_x if (cd.sensor_fit == "HORIZONTAL" or (cd.sensor_fit == "AUTO" and w >= h)) else cd.angle_y
    span = w if (cd.sensor_fit == "HORIZONTAL" or (cd.sensor_fit == "AUTO" and w >= h)) else h
    mw = np.array(cam.matrix_world)
    fwd = -mw[:3, 2]
    d = np.maximum(((np.asarray(P) - mw[:3, 3]) @ fwd), 1e-3)
    return 2.0 * d * np.tan(fov / 2.0) / span


def _chains(me):
    """辺だけのメッシュ(毛を変換した物)を 1 本ずつの点の列に。"""
    nv = len(me.vertices)
    co = np.empty(nv * 3, np.float32)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    ed = np.empty(len(me.edges) * 2, np.int32)
    me.edges.foreach_get("vertices", ed)
    ed = ed.reshape(-1, 2)
    adj = [[] for _ in range(nv)]
    for a, b in ed:
        adj[a].append(b)
        adj[b].append(a)
    seen = np.zeros(nv, bool)
    out = []
    for s in range(nv):
        if seen[s] or len(adj[s]) != 1:
            continue
        ch, p, c = [s], -1, s
        seen[s] = True
        while True:
            nx = [x for x in adj[c] if x != p and not seen[x]]
            if not nx:
                break
            p, c = c, nx[0]
            seen[c] = True
            ch.append(c)
        out.append(co[ch])
    return out


def hair_to_mesh(sc):
    made = []
    for ob in list(sc.objects):
        if ob.type != "MESH" or ob.hide_render:
            continue
        diag = float(np.linalg.norm(np.array(ob.dimensions)))
        for md in list(ob.modifiers):
            if md.type != "PARTICLE_SYSTEM" or not md.show_render:
                continue
            ps = md.particle_system
            st = ps.settings
            if st.type != "HAIR" or st.render_type != "PATH":
                continue
            scale = float(max(ob.matrix_world.to_scale()))
            length = st.hair_length * scale
            if diag > 0 and length < 0.01 * diag:
                log("hair skip (short)", ob.name, md.name, round(length / max(diag, 1e-9), 4))
                continue
            # 毛を辺のメッシュに(子も描く数で)。設定は書き出しの間だけ変える
            st.display_percentage = 100
            st.child_percent = st.rendered_child_count if st.child_type != "NONE" else st.child_percent
            st.display_step = st.render_step
            before = set(bpy.data.objects)
            with bpy.context.temp_override(object=ob, active_object=ob, selected_objects=[ob], selected_editable_objects=[ob]):
                try:
                    bpy.ops.object.modifier_convert(modifier=md.name)
                except Exception as e:
                    log("hair convert failed", ob.name, md.name, e)
                    continue
            new = [o for o in bpy.data.objects if o not in before]
            if not new:
                continue
            eo = new[0]
            mw = np.array(eo.matrix_world)
            strands = [(np.c_[c, np.ones(len(c))] @ mw.T)[:, :3] for c in _chains(eo.data)]
            bpy.data.objects.remove(eo, do_unlink=True)
            if not strands:
                continue
            # 太さ: Blender の毛の太さ(根元の半径 x 倍率)。細すぎると 1 画素に満たないので、物の大きさの 0.06% を下限に
            rb = st.root_radius * st.radius_scale * scale * 0.5
            whisker = md.name in HAIR_WHISKER
            radii = [max(rb, HAIR_RMIN * diag)] * len(strands)
            if whisker:        # ひげ: 下限で太らせず、画面で WHISKER_PX 画素の細い線(遠い所ほど太い)
                px = _px_size(sc, np.array([P_[0] for P_ in strands]))
                if px is not None:
                    radii = [float(max(rb, WHISKER_PX * 0.5 * q)) for q in px]
            ruv = None
            if HAIR_ROOT_UV:
                try:
                    ruv = _root_uv(ob, [tuple(P_[0]) for P_ in strands])
                except Exception as e:
                    log("hair root uv failed", ob.name, md.name, e)
            r0 = float(np.median(radii))
            me = _tube_mesh(f"fpr_hair_{ob.name}_{md.name}", strands, radii, root_uv=ruv)
            if me is None:
                continue
            mi = st.material_slot
            mat = ob.material_slots[mi].material if mi and mi in ob.material_slots else (ob.material_slots[st.material - 1].material if 0 < st.material <= len(ob.material_slots) else None)
            if mat is not None and whisker:     # ひげだけ線を外すので、材質を写して別の名前に
                mat = mat.copy()
                mat.name = mat.name + ".fpr_whisker"
                WHISKER_MATS.add(mat.name)
            if mat is not None:
                me.materials.append(mat)
                HAIR_MATS.add(mat.name)
            ho = bpy.data.objects.new(me.name, me)
            ho["fpr_hair"] = 1
            _link(sc, ho)
            md.show_render = False
            made.append(ho)
            log("hair", ob.name, md.name, "strands", len(strands), "tris", len(me.polygons) * 2, "r", round(r0, 5), "mat", mat.name if mat else None,
                "root_uv", ruv is not None, "whisker" if whisker else "")
    # カーブの毛(CURVES)
    for ob in list(sc.objects):
        if ob.type != "CURVES" or ob.hide_render:
            continue
        ev = ob.evaluated_get(bpy.context.evaluated_depsgraph_get())
        cv = ev.data
        n = len(cv.points)
        if n == 0:
            continue
        P = np.empty(n * 3, np.float32)
        cv.points.foreach_get("position", P)
        P = P.reshape(-1, 3)
        mw = np.array(ob.matrix_world)
        P = (np.c_[P, np.ones(n)] @ mw.T)[:, :3]
        off = np.empty(len(cv.curves), np.int32)
        cv.curves.foreach_get("first_point_index", off)
        ends = list(off[1:]) + [n]
        strands = [P[a:b] for a, b in zip(off, ends)]
        rad = np.empty(n, np.float32)
        try:
            cv.points.foreach_get("radius", rad)
            r_each = [float(rad[a]) * float(max(ob.matrix_world.to_scale())) for a in off]
        except Exception:
            r_each = [0.001] * len(strands)
        diag = float(np.linalg.norm(np.array(ob.dimensions))) or 1.0
        r_each = [max(r, HAIR_RMIN * diag) for r in r_each]
        me = _tube_mesh(f"fpr_hair_{ob.name}", strands, r_each)
        if me is None:
            continue
        for m in ob.data.materials:
            me.materials.append(m)
            if m is not None:
                HAIR_MATS.add(m.name)
        ho = bpy.data.objects.new(me.name, me)
        ho["fpr_hair"] = 1
        _link(sc, ho)
        ob.hide_render = True
        made.append(ho)
        log("curves hair", ob.name, "strands", len(strands))
    return made


# ---------------------------------------------------------------- 2. カーブ・文字 -> メッシュ
def curves_to_mesh(sc):
    made = []
    dg = bpy.context.evaluated_depsgraph_get()
    for ob in list(sc.objects):
        if ob.type not in {"CURVE", "FONT", "SURFACE", "META"} or ob.hide_render:
            continue
        ev = ob.evaluated_get(dg)
        try:
            me = bpy.data.meshes.new_from_object(ev, preserve_all_data_layers=True, depsgraph=dg)
        except Exception as e:
            log("curve convert failed", ob.name, e)
            continue
        if len(me.polygons) == 0:
            bpy.data.meshes.remove(me)
            continue
        mo = bpy.data.objects.new("fpr_curve_" + ob.name, me)
        mo.matrix_world = ob.matrix_world
        _link(sc, mo)
        ob.hide_render = True
        made.append(mo)
        log("curve", ob.name, "faces", len(me.polygons))
    return made


# ---------------------------------------------------------------- 3. 手続きの色を焼く
PROC = {"TEX_NOISE", "TEX_VORONOI", "TEX_GRADIENT", "TEX_WAVE", "TEX_MAGIC", "TEX_CHECKER", "TEX_BRICK", "TEX_MUSGRAVE",
        "TEX_WHITE_NOISE", "TEX_GABOR", "NEW_GEOMETRY", "LAYER_WEIGHT", "FRESNEL", "TEX_POINTDENSITY", "WIREFRAME", "BEVEL"}
BSDFS = {"BSDF_PRINCIPLED": "Base Color", "BSDF_DIFFUSE": "Color", "BSDF_GLOSSY": "Color", "BSDF_TOON": "Color",
         "BSDF_METALLIC": "Base Color", "BSDF_SHEEN": "Color", "SUBSURFACE_SCATTERING": "Color", "BSDF_HAIR_PRINCIPLED": "Color",
         "BSDF_HAIR": "Color", "BSDF_GLASS": "Color", "BSDF_REFRACTION": "Color", "BSDF_TRANSLUCENT": "Color"}


def _is_fp_node(n):
    return n.type == "OUTPUT_AOV" or (n.type == "GROUP" and n.node_tree is not None and n.node_tree.name.startswith("FreePencil"))


def _active_output(nt):
    return (next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output and n.target in {"ALL", "EEVEE"}), None)
            or next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output), None)
            or next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None))


def _has_image_upstream(sock):
    st, seen = [lk.from_node for lk in sock.links], set()
    while st:
        x = st.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type == "TEX_IMAGE" and x.image is not None:
            return True
        st += [lk.from_node for s_ in x.inputs for lk in s_.links]
    return False


def _cut_by_image(m):
    """透明の BSDF を絵の割合で混ぜるか、Principled の Alpha が絵から来る材質(fpr_export の「絵で抜く」と同じ見分け)。"""
    for n in m.node_tree.nodes:
        if n.type == "MIX_SHADER" and n.inputs[0].is_linked and \
                any(lk.from_node.type == "BSDF_TRANSPARENT" for s_ in n.inputs[1:] for lk in s_.links) and \
                _has_image_upstream(n.inputs[0]):
            return True
        if n.type == "BSDF_PRINCIPLED" and n.inputs["Alpha"].is_linked and _has_image_upstream(n.inputs["Alpha"]):
            return True
    return False


def needs_bake(m):
    """地の色が手続き(UV の絵だけでは決まらない)なら True。"""
    if m is None or not m.use_nodes or m.node_tree is None:
        return False
    out = _active_output(m.node_tree)
    if out is None or not out.inputs["Surface"].is_linked:
        return False
    if _cut_by_image(m):
        # 絵で形を抜く材質(葉の板)は焼かない。焼いた絵は透過を持たず、FPR は 1 つの UV(焼いた fpr_uv)で
        # 色も抜きも読むので、葉の板が四角のまま描かれた(柳: 木が黒い塊)。色は元の UV の絵で読む
        return False
    st = [lk.from_node for lk in out.inputs["Surface"].links]
    seen = set()
    color_srcs = []
    while st:   # シェーダーの木をたどって、色の入口を集める
        x = st.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type in ("MIX_SHADER", "ADD_SHADER"):
            if x.type == "MIX_SHADER" and x.inputs[0].is_linked:
                kinds = [lk.from_node.type for s in x.inputs[1:] for lk in s.links]
                if "BSDF_TRANSPARENT" not in kinds and len(kinds) == 2:
                    color_srcs.append(x.inputs[0])     # 2 つの色を手続きの割合で混ぜる(ロボットの体)
            st += [lk.from_node for s in x.inputs[1:] for lk in s.links]
        elif x.type in BSDFS:
            s = x.inputs.get(BSDFS[x.type])
            if s is not None and s.is_linked:
                color_srcs.append(s)
        elif x.type == "EMISSION":
            if x.inputs["Color"].is_linked:
                color_srcs.append(x.inputs["Color"])
        elif x.type == "GROUP":
            return False      # グループの殻(MToon など)は fpr_export が入口で読む
        elif x.type in PROC or x.type in ("VALTORGB", "MIX", "MIX_RGB"):
            return _upstream_has_proc(x)        # 色をそのまま面に(家の hp: Color Ramp <- Pointiness)
    return any(_upstream_has_proc(s) for s in color_srcs)


def _upstream_has_proc(start):
    nodes = [lk.from_node for lk in start.links] if hasattr(start, "links") else [start]
    seen = set()
    while nodes:
        x = nodes.pop()
        if x.name in seen:
            continue
        seen.add(x.name)
        if x.type in PROC:
            return True
        if x.type == "TEX_COORD":
            continue
        if x.type == "GROUP" and not _is_fp_node(x):
            if x.node_tree is not None and any(n.type in PROC for n in x.node_tree.nodes):
                return True
        nodes += [lk.from_node for s in x.inputs for lk in s.links]
    return False


def _albedo_copy(m):
    """材質の写し: BSDF を「地の色の発光」に差し替え、透明は黒。EMIT で焼くと地の色だけが出る。"""
    c = m.copy()
    c.name = m.name + "__fprbake_src"
    nt = c.node_tree
    for n in list(nt.nodes):
        if n.type in BSDFS:
            e = nt.nodes.new("ShaderNodeEmission")
            e.location = n.location
            src = n.inputs.get(BSDFS[n.type])
            if src is not None:
                if src.is_linked:
                    nt.links.new(src.links[0].from_socket, e.inputs["Color"])
                else:
                    e.inputs["Color"].default_value = list(src.default_value)[:3] + [1.0]
            e.inputs["Strength"].default_value = 1.0
            for o in n.outputs:
                for lk in list(o.links):
                    nt.links.new(e.outputs[0], lk.to_socket)
            nt.nodes.remove(n)
        elif n.type == "BSDF_TRANSPARENT":
            e = nt.nodes.new("ShaderNodeEmission")
            e.inputs["Strength"].default_value = 0.0
            for o in n.outputs:
                for lk in list(o.links):
                    nt.links.new(e.outputs[0], lk.to_socket)
            nt.nodes.remove(n)
        elif n.type == "EMISSION":
            n.inputs["Strength"].default_value = 1.0
        elif n.type == "AMBIENT_OCCLUSION":
            for lk in list(n.outputs["Color"].links):           # AO はかけない(ゲーム向けの地の色)
                if n.inputs["Color"].is_linked:
                    nt.links.new(n.inputs["Color"].links[0].from_socket, lk.to_socket)
                else:
                    lk.to_socket.default_value = n.inputs["Color"].default_value if hasattr(lk.to_socket, "default_value") else None
        elif n.type == "OUTPUT_MATERIAL" and n.inputs.get("Displacement") is not None:
            for lk in list(n.inputs["Displacement"].links):
                nt.links.remove(lk)
    # 出力につながらない物(FreePencil の AOV と頂点カラーを読むノード群など)は外す。
    # 残すと Cycles が要らない属性まで読みにいき、物の多い場面の同期で落ちた(渋谷・マスタング)
    out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL" and n.is_active_output), None) or         next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
    keep, st = set(), [out] if out else []
    while st:
        x = st.pop()
        if x.name in keep:
            continue
        keep.add(x.name)
        st += [lk.from_node for s_ in x.inputs for lk in s_.links]
    for n in list(nt.nodes):
        if n.name not in keep:
            nt.nodes.remove(n)
    return c


def _baked_material(m, img, uvname):
    """焼いた絵を地の色にした材質(Principled、FreePencil の AOV の物はそのまま写す)。"""
    b = bpy.data.materials.new(m.name + "__fprbake")
    b.use_nodes = True
    nt = b.node_tree
    for n in list(nt.nodes):
        if n.type != "OUTPUT_MATERIAL":
            nt.nodes.remove(n)
    out = next(n for n in nt.nodes if n.type == "OUTPUT_MATERIAL")
    p = nt.nodes.new("ShaderNodeBsdfPrincipled")
    t = nt.nodes.new("ShaderNodeTexImage")
    t.image = img
    uvn = nt.nodes.new("ShaderNodeUVMap")
    uvn.uv_map = uvname
    nt.links.new(uvn.outputs[0], t.inputs[0])
    nt.links.new(t.outputs["Color"], p.inputs["Base Color"])
    nt.links.new(p.outputs[0], out.inputs["Surface"])
    for n in m.node_tree.nodes:      # 葉の印(fp_leaf の AOV)などは写す
        if n.type == "OUTPUT_AOV" and n.aov_name == "fp_leaf":
            a = nt.nodes.new("ShaderNodeOutputAOV")
            a.aov_name = "fp_leaf"
    b.diffuse_color = m.diffuse_color
    for k in ("surface_render_method", "blend_method"):
        if hasattr(m, k):
            try:
                setattr(b, k, getattr(m, k))
            except Exception:
                pass
    return b


def bake_procedural(sc, size=1024):
    targets = []
    for ob in sc.objects:
        if ob.type != "MESH" or ob.hide_render or ob.get("fpr_hair"):
            continue
        slots = [i for i, s in enumerate(ob.material_slots) if needs_bake(s.material)]
        if slots:
            targets.append((ob, slots))
    if not targets:
        return []
    if len(targets) > 48 and os.environ.get("FPR_BAKE") != "1":
        # 大きな場面(渋谷: 276 個)は既定で焼かない。まとめて焼くと横断歩道・縁石が黒くなり(原因は未解決)、30 分かかった。
        # 背景の美術は焼かなくても単色で成り立つ。FPR_BAKE=1 で焼く
        log("bake skip (big scene)", len(targets))
        return []
    if size <= 0:   # 既定: 焼く物が多いほど小さく(FPR の地の色の絵も材質が多いと 256 まで下がる。渋谷は 250 個近い)
        size = 1024 if len(targets) <= 16 else (512 if len(targets) <= 48 else 256)
    r = sc.render
    keep = (r.engine, getattr(sc.cycles, "samples", 0), getattr(sc.cycles, "device", "CPU"))
    r.engine = "CYCLES"
    sc.cycles.samples = 8
    sc.cycles.device = "CPU"
    done = []
    r.use_persistent_data = False
    # 先に全部の UV を作ってから焼く(焼く間に編集モードを挟むと、3 つ目あたりの焼きで Cycles が落ちた: マスタング)
    prepped = []
    for ob, slots in targets:
        me = ob.data
        if me.users > 1:                       # 同じメッシュを使う物があれば、この物だけ別にする(UV を足すため)
            ob.data = me = me.copy()
        # 模様は元の UV(描く UV)で評価し、焼いた材質の面だけを詰め直した UV(fpr_uv)へ焼く。
        # 部品ごとに UV が重なっているモデル(ロボット)で、重なった島の模様が上書きし合うのを防ぐ
        src = next((l for l in me.uv_layers if l.active_render), None) or (me.uv_layers[0] if len(me.uv_layers) else None)
        src_name = src.name if src is not None else None
        if src is not None:
            me.uv_layers.active = src
        uvl = me.uv_layers.new(name="fpr_uv")
        uvname = uvl.name
        # new() のあとは前に取った層の参照が古くなる(古い参照で active_render を立てると、どの層も描く UV でなくなった。
        # 焼くときに模様が fpr_uv の上で評価され、島ごとに色がずれて多角形の斑になった: ロボット)。層は名前で取り直す
        uvl = me.uv_layers[uvname]
        me.uv_layers.active = uvl
        vl = bpy.context.view_layer
        hid = (ob.hide_viewport, ob.hide_get(view_layer=vl), ob.hide_select)
        ob.hide_viewport = False
        ob.hide_set(False, view_layer=vl)
        ob.hide_select = False
        vl.objects.active = ob
        keep_ai = ob.active_material_index
        with bpy.context.temp_override(object=ob, active_object=ob, selected_objects=[ob], selected_editable_objects=[ob]):
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_mode(type="FACE")
            bpy.ops.mesh.select_all(action="DESELECT")
            for i in slots:                      # 焼く材質の面だけ選ぶ
                ob.active_material_index = i
                bpy.ops.object.material_slot_select()
            bpy.ops.uv.smart_project(island_margin=0.004, scale_to_bounds=True)
            bpy.ops.object.mode_set(mode="OBJECT")
        ob.active_material_index = keep_ai
        ob.hide_viewport, ob.hide_select = hid[0], hid[2]
        ob.hide_set(hid[1], view_layer=vl)
        if src_name is not None:
            me.uv_layers[src_name].active_render = True       # 焼くときの Texture Coordinate の UV は元のまま
        prepped.append((ob, slots, uvname, src_name))
    # 全部の物を 1 回の焼きでまとめて焼く(物ごとに焼くと、そのたびの Cycles の同期がたまに落ちた: マスタング)
    t0 = time.time()
    dummy = bpy.data.images.new("fprbake_dummy", 8, 8)
    jobs = []
    for ob, slots, uvname, src_name in prepped:
        uvl = ob.data.uv_layers[uvname]
        img = bpy.data.images.new(f"fprbake_{ob.name}", size, size, alpha=False, float_buffer=True)
        img.colorspace_settings.name = "Linear Rec.709"
        orig = [s.material for s in ob.material_slots]
        # 焼くのはモディファイア無しの仮の写し(UV の上の色だけが要る。ミラー＋細分化の物の同期で Cycles がたまに落ちた: マスタング)
        tmp = bpy.data.objects.new("fprbake_tmp_" + ob.name, ob.data.copy())
        sc.collection.objects.link(tmp)
        tm = tmp.data
        for an in ("crease_edge", "crease_vert", "bevel_weight_edge", "bevel_weight_vert", "custom_normal"):   # 焼きに要らない辺の値を外す(付いた物の同期で Cycles が落ちた: 渋谷のモブ・マスタング)
            at = tm.attributes.get(an)
            if at is not None:
                tm.attributes.remove(at)
        # 描く UV・使う UV を名前で指定し直す(写しで描く UV の番号が宙に浮くと、Cycles が空の名前を読んで落ちる)
        rn = src_name or next((l.name for l in ob.data.uv_layers if l.active_render), None) or uvname
        for l in tm.uv_layers:
            l.active_render = False
        tm.uv_layers[rn].active_render = True
        tm.uv_layers.active = tm.uv_layers[uvname]
        if tm.shape_keys is not None:
            tmp.shape_key_clear()
        tmp.vertex_groups.clear()
        ca = tm.color_attributes
        if len(ca):    # 色の属性の既定・表示の名前を必ず有る物に(空だと Cycles の同期が名前を読んで落ちることがあった)
            nm = (ca.active_color_name if ca.active_color_name in ca else ca[0].name)
            tm.attributes.default_color_name = nm
            tm.attributes.active_color_name = nm
        tmp.matrix_world = ob.matrix_world.copy()
        for i, s in enumerate(tmp.material_slots):
            s.link = "OBJECT"
            if i in slots:
                c = _albedo_copy(orig[i])
            else:                                # 焼かない材質: 黒い発光(絵は捨てる側の小さな絵へ)
                c = bpy.data.materials.new("fprbake_black")
                c.use_nodes = True
                for n in list(c.node_tree.nodes):
                    if n.type != "OUTPUT_MATERIAL":
                        c.node_tree.nodes.remove(n)
                e = c.node_tree.nodes.new("ShaderNodeEmission")
                e.inputs["Strength"].default_value = 0.0
                c.node_tree.links.new(e.outputs[0], next(n for n in c.node_tree.nodes if n.type == "OUTPUT_MATERIAL").inputs["Surface"])
            tn = c.node_tree.nodes.new("ShaderNodeTexImage")
            tn.image = img if i in slots else dummy
            c.node_tree.nodes.active = tn
            s.material = c
        jobs.append((ob, slots, uvl, uvname, img, orig, tmp))
    tgt = {j[6] for j in jobs}
    others = [o for o in sc.objects if o not in tgt and not o.hide_render]   # 焼く物だけを描く(速い)
    for o in others:
        o.hide_render = True
    for o in sc.objects:
        o.select_set(False)
    for ob in tgt:
        ob.select_set(True)
    bpy.context.view_layer.objects.active = jobs[0][6]
    bpy.context.view_layer.update()
    ok = True
    if os.environ.get("FPR_BAKE_DRY"):      # 調べ用: 焼かずに仮の写しの中身を出す
        for t in tgt:
            me = t.data
            log("dry", t.name, "uv", [l.name for l in me.uv_layers], "keys", bool(me.shape_keys), "vg", len(t.vertex_groups),
                "attr", [(a.name, a.domain, a.data_type) for a in me.attributes if not a.name.startswith(".")][:12],
                "defcol", me.attributes.default_color_name, "polys", len(me.polygons))
        ok = False
    try:
        if not ok:
            raise RuntimeError("dry")
        sc.render.bake.margin = 8
        sc.render.bake.use_clear = True
        sc.render.bake.target = "IMAGE_TEXTURES"
        bpy.ops.object.bake(type="EMIT", margin=8, use_clear=True)
    except Exception as e:
        ok = False
        log("bake failed", e)
    for o in others:
        o.hide_render = False
    for ob, slots, uvl, uvname, img, orig, tmp in jobs:
        tm = tmp.data
        bpy.data.objects.remove(tmp)
        bpy.data.meshes.remove(tm)
        if ok:
            for i in slots:
                s = ob.material_slots[i]
                s.link = "OBJECT"
                s.material = _baked_material(orig[i], img, uvname)
            ob.data.uv_layers[uvname].active_render = True       # 描く UV = fpr_uv(焼いていない面は元の UV の写し)
            done.append(ob.name)
            log("baked", ob.name, [orig[i].name for i in slots], "uv", uvname)
    bpy.data.images.remove(dummy)
    log("bake all", len(jobs), f"{time.time() - t0:.1f}s")
    r.engine = keep[0]
    sc.cycles.samples = keep[1]
    sc.cycles.device = keep[2]
    return done


def run(sc, hair=True):
    t0 = time.time()
    res = {}
    if hair and os.environ.get("FPR_HAIR", "1") != "0":
        res["hair"] = [o.name for o in hair_to_mesh(sc)]
    if os.environ.get("FPR_CURVES", "1") != "0":
        res["curves"] = [o.name for o in curves_to_mesh(sc)]
    if os.environ.get("FPR_BAKE", "1") != "0":
        res["baked"] = bake_procedural(sc, int(os.environ.get("FPR_BAKE_SIZE", "0")))
    res["sec"] = round(time.time() - t0, 2)
    return res
