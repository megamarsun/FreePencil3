"""高速クロス(FPR の --xcloth)の表を書く。布の頂点を全部は解かず、粗い代理の粒子(既定 3 cm)で解いて、頂点は近くの粒子に付けて運ぶ。
  blender -b <scene>.blend -P tools/xcloth_prep.py -- <out.fprxcloth> --mode mmd|garment [--obj 名前] [--body 名前] [--png 確かめ.png]

布として動かす所(頂点ごとの自由度 w、0 = 体に付いたまま・1 = いちばん自由):
  mmd    : 物理の鎖の骨(髪・三つ編み・スカート)のウェイト x 鎖の深さ。袖は腕の骨から離れた所(袖の袋)。
  garment: 着物など(tools/cloth_prep.py と同じ): 袖は腕の骨から離れた所、裾はひざより下。
  auto   : 骨の名前の決まりが違うモデル(VRoid・VRM・Mixamo・MMD)。人の骨の役(腰・脚・腕…)を名前の型で見分け、
           残りの骨のうち名前に skirt / hair / tail / sleeve(スカート・髪…)を含む鎖を布にする(鎖の深さ x ウェイト)。
           スカートの骨が無いモデル(Mixamo の重ね着など)は、腰とひざの間で脚の骨から離れた所をスカートにする。袖は腕の骨から離れた所。
粒子: 動く頂点と、そのまわり 2 つ先までの頂点(つなぎ目)を、格子(XCLOTH_H)の升ごとに「升の中でメッシュがつながっている塊」に分ける。
  重なった層(チュチュ・着物の合わせ)は升の中でつながっていないので別の粒子になり、層がつぶれない。
  粒子の休みの位置は塊の頂点の重心。毎コマの運動学の位置は、スキニングした頂点の重心(GPU で集める)。
拘束(FPR の shaders/xcloth.hlsl):
  形: 粒子ごとの近所(辺で 2 つ先まで + 同じ種類の近い粒子)を剛体として合わせ(shape matching)、その形へ寄せる。層も近所に入るので一緒に動く。
  長さ: 辺(メッシュの辺でつながる粒子)の長さを保つ。
  層: 休みで近いのに辺で 4 つ以上離れた粒子の組(別の層・別の布)は、運動学の向きの順を入れ替えない(突き抜けない)。
  つなぎ: 運動学の位置から w x dmax より離れない。w の小さい粒子(XCLOTH_PIN 未満)は運動学の位置に留める。
  体: 骨ごとのカプセルの外へ。
頂点: 塊の粒子と、辺の隣の粒子の近所の剛体の動きを、距離の重み(最大 4)で混ぜて動かす。
形式 "FPRXCLO2": u32 nv(スキンの頂点数), nP, nCV, nE, nR, nS, nEmb, nCap
  / P nP x 20 語(u32 vOff, vCnt, eOff, eCnt, rOff, rCnt, sOff, sCnt, f32 w, dmax, alpha, pull, grav, damp, u32 group, flags, 三角の頂点 a b c, pad)
    flags: 1 = 布の面(髪が当たる)、2 = 布の面に当たる(髪)
  / f32 休みの位置 nP x 4 / u32 塊の頂点 nCV / 辺 nE x (u32 j, f32 長さ) / 近所 nR x u32 / 層の組 nS x u32
  / 頂点 nEmb x (u32 v, u32 p[4], f32 w[4]) / カプセル nCap x (u32 骨, f32 r, f32 頭 xyz, f32 尻尾 xyz)(アーマチュアの休みの空間)
"""
import math
import os
import re
import struct
import sys
from collections import defaultdict

import bpy
import numpy as np

A = sys.argv[sys.argv.index("--") + 1:]
OUT = A[0]
arg = lambda n, d=None: A[A.index(n) + 1] if n in A else d  # noqa: E731
MODE = arg("--mode", "mmd")
PNG = arg("--png")
E = lambda k, d: float(os.environ.get(k, d))  # noqa: E731
H = E("XCLOTH_H", "0.03")          # 粒子の大きさ(m)
PIN = E("XCLOTH_PIN", "0.05")      # これより w の小さい粒子は留める
RPAIR = E("XCLOTH_RPAIR", "2.0")   # 層の組を見る距離(H の何倍)
RREG = E("XCLOTH_RREG", "1.3")     # 近所に入れる近い粒子の距離(H の何倍、同じ種類どうし)

sc = bpy.context.scene
if arg("--obj"):
    ob = bpy.data.objects[arg("--obj")]
else:
    ob = max((o for o in sc.objects if o.type == "MESH" and o.find_armature() is not None and not o.hide_render), key=lambda o: len(o.data.vertices))
arm = ob.find_armature()
me = ob.data
n = len(me.vertices)
co = np.empty(n * 3, np.float32)
me.vertices.foreach_get("co", co)
Mo = np.array(ob.matrix_world)
co = (co.reshape(-1, 3) @ Mo[:3, :3].T + Mo[:3, 3]).astype(np.float64)
Aw = np.array(arm.matrix_world)
Awi = np.linalg.inv(Aw)
W = lambda p: Aw[:3, :3] @ np.array(p) + Aw[:3, 3]  # noqa: E731
bone_ix = {b.name: i for i, b in enumerate(arm.data.bones)}   # .fpranim の骨の番号(アーマチュアの中)
zs = co[:, 2]
HT = float(zs.max() - zs.min())


def sstep(a, b, x):
    t = np.clip((x - a) / (b - a), 0, 1)
    return t * t * (3 - 2 * t)


def seg_dist(P, h, t):
    v = t - h
    s_ = np.clip((P - h) @ v / max(v @ v, 1e-12), 0, 1)
    return np.linalg.norm(P - (h + s_[:, None] * v), axis=1)


gname = {g.index: g.name for g in ob.vertex_groups}
# 頂点の骨のウェイト(骨の名前 -> ウェイト)
vw = []
for v in me.vertices:
    vw.append({gname[g.group]: g.weight for g in v.groups if g.weight > 0 and gname.get(g.group) in bone_ix and arm.data.bones[gname[g.group]].use_deform})

# ---------------- w と種類 ----------------
# 種類: 0 髪 1 三つ編み 2 スカート 3 袖 4 裾
GROUP_NAMES = ["hair", "braid", "skirt", "sleeve", "hem"]
w = np.zeros(n)
grp = np.full(n, -1)
_Z2H = str.maketrans("０１２３４５６７８９", "0123456789")
if MODE == "mmd":
    CH = [(re.compile(r"^髪([０-９0-9]+)\.[LR]$"), 0, 9, E("XCLOTH_HAIR_TIP", "1.0")),
          (re.compile(r"^三つ編み([０-９0-9]+)$"), 1, 5, E("XCLOTH_BRAID_TIP", "0.8")),
          (re.compile(r"^スカート[０-９0-9]+＿([０-９0-9]+)$"), 2, 2, E("XCLOTH_SKIRT_TIP", "1.0"))]

    def chain(nm):
        for rx, g, L, tip in CH:
            m = rx.match(nm)
            if m:
                k = int(m.group(1).translate(_Z2H))
                if g == 2:   # スカートは 2 本の鎖: 根元の骨でも少し動く
                    return g, tip * (0.45 + 0.55 * (k - 1))
                return g, tip * min(max((k - 1) / max(L - 1, 1), 0.0), 1.0)
        return None
    for i, d in enumerate(vw):
        s = sum(d.values())
        if s <= 0:
            continue
        acc = 0.0
        gw = defaultdict(float)
        for nm, wt in d.items():
            c = chain(nm)
            if c is not None:
                acc += wt * c[1]
                gw[c[0]] += wt
        w[i] = acc / s
        if gw:
            grp[i] = max(gw, key=gw.get)
    # 袖: いちばん近い骨が腕・ひじ・手首の家族で、骨から離れた所(袖の袋)
    ARMB = [nm for nm in bone_ix if re.match(r"^(腕|腕捩|ひじ|手捩|手首)\.[LR]$", nm)]
    segs = [(nm, W(arm.data.bones[nm].head_local), W(arm.data.bones[nm].tail_local)) for nm in ARMB]
    BODYB = [nm for nm in bone_ix if arm.data.bones[nm].use_deform and nm not in ARMB and not nm.startswith(("親指", "人指", "中指", "薬指", "小指"))]
    D_arm = np.min(np.stack([seg_dist(co, h, t) for _, h, t in segs], 1), 1)
    D_body = np.min(np.stack([seg_dist(co, W(arm.data.bones[nm].head_local), W(arm.data.bones[nm].tail_local)) for nm in BODYB], 1), 1)
    fing = np.array([sum(wt for nm, wt in d.items() if nm.startswith(("親指", "人指", "中指", "薬指", "小指"))) > 0.05 for d in vw])
    near_arm = (D_arm < D_body) & ~fing   # 指の頂点は袖にしない
    ws = np.where(near_arm & (grp < 0), sstep(E("XCLOTH_SLEEVE0", "0.035"), E("XCLOTH_SLEEVE1", "0.07"), D_arm) * E("XCLOTH_SLEEVE_TIP", "0.6"), 0)
    m = ws > w
    w[m] = ws[m]
    grp[m & (ws > 0)] = 3
elif MODE == "auto":
    # 人の骨の役(大文字小文字を見ない)。上から順に当てる。指・目・ねじりの補助は役なし
    ROLE_RX = [("fing", r"thumb|index|middle|ring|pinky|little|親指|人指|中指|薬指|小指|c_(thumb|index|middle|ring|pinky)"),
               ("eye", r"eye|目"),
               ("hips", r"^(mixamorig:)?hips$|^下半身$|^j_bip_c_hips$|^root\.x$|pelvis"),
               ("uleg", r"upleg|upperleg|thigh|^足\.[lr]$|^(left|right) leg$"),
               ("lleg", r"^(mixamorig:)?(left|right)leg$|knee|shin|calf|lowerleg|leg_stretch|^ひざ\.[lr]$"),
               ("foot", r"foot|ankle|toe|足首|つま先"),
               ("larm", r"forearm|lowerarm|elbow|^ひじ\.[lr]$"),
               ("uarm", r"^(mixamorig:)?(left|right)arm$|upperarm|upper_arm|arm_stretch|^腕\.[lr]$|^(left|right) arm$"),
               ("hand", r"hand|wrist|手首"),
               ("shoulder", r"shoulder|clavicle|^肩\.[lr]$"),
               ("head", r"^(mixamorig:)?head$|^頭$|^head\.x$|j_bip_c_head"),
               ("neck", r"^(mixamorig:)?neck$|^首$|^neck\.x$|j_bip_c_neck"),
               ("spine", r"^(mixamorig:)?spine[0-9]?$|^上半身2?$|^chest$|^upper chest$|^spine_0[0-9]\.x$|j_bip_c_(spine|chest|upperchest)")]
    def role(nm):
        lo = nm.lower()
        for r_, rx in ROLE_RX:
            if re.search(rx, lo):
                return r_
        return None
    ROLE = {nm: role(nm) for nm in bone_ix if arm.data.bones[nm].use_deform}
    # 布の鎖: 役の無い骨のうち名前で種類を決める。鎖の深さ = 同じ種類の祖先の数
    SEC_RX = [(2, r"skirt|スカート"), (0, r"hair|髪"), (1, r"tail|braid|三つ編み|しっぽ"), (3, r"sleeve|袖")]
    def sec(nm):
        if ROLE.get(nm):
            return None
        lo = nm.lower()
        for g, rx in SEC_RX:
            if re.search(rx, lo):
                return g
        return None
    SG = {nm: sec(nm) for nm in bone_ix}
    def depth(nm):
        g, k, b = SG[nm], 0, arm.data.bones[nm].parent
        while b is not None and SG.get(b.name) == g:
            k += 1
            b = b.parent
        return k
    DEP = {nm: depth(nm) for nm in bone_ix if SG[nm] is not None}
    LEN = defaultdict(int)       # 鎖の長さ(根の骨ごと): 葉からたどって最大の深さ + 1
    def root_of(nm):
        b = arm.data.bones[nm]
        while b.parent is not None and SG.get(b.parent.name) == SG[nm]:
            b = b.parent
        return b.name
    for nm in DEP:
        r_ = root_of(nm)
        LEN[r_] = max(LEN[r_], DEP[nm] + 1)
    TIP = {0: E("XCLOTH_HAIR_TIP", "1.0"), 1: E("XCLOTH_BRAID_TIP", "0.8"), 2: E("XCLOTH_SKIRT_TIP", "1.0"), 3: E("XCLOTH_SLEEVE_TIP", "0.6")}
    def chain_w(nm):
        g = SG[nm]
        L = LEN[root_of(nm)]
        t = (DEP[nm] + 1) / L if L > 0 else 1.0       # 根の骨でも少し動く(鎖の 1 本目の先は動く)
        if g == 2:   # スカート: 根の骨の w = SKIRT_BASE(既定 0。mmd は 0.45)。デルタもんは根が腰の輪で、0.45・0.2 では重力で下へ伸びて身頃との間が開き、下の短パンが見えた
            t2 = DEP[nm] / max(L - 1, 1)
            b_ = E("XCLOTH_SKIRT_BASE", "0")
            return g, TIP[g] * (b_ + (1 - b_) * t2)
        return g, TIP[g] * t
    for i, d in enumerate(vw):
        s_ = sum(d.values())
        if s_ <= 0:
            continue
        acc = 0.0
        gw = defaultdict(float)
        for nm, wt in d.items():
            if SG.get(nm) is not None:
                g, c = chain_w(nm)
                acc += wt * c
                gw[g] += wt
        w[i] = acc / s_
        if gw:
            grp[i] = max(gw, key=gw.get)
    nsk = sum(1 for nm in DEP if SG[nm] == 2)
    # 裏地: スカートの骨にウェイトの無い面(腰の骨だけ)がスカートのすぐ内にあると、垂れた外の布を突き抜けた(デルタもんの青緑)。
    # スカートの頂点から LAYER_D 以内の種類の無い頂点は、いちばん近いスカートの頂点と同じ w で動かす
    LD = E("XCLOTH_LAYER_D", "0.01") * HT
    skm0 = (grp == 2) & (w > 0.02)
    if LD > 0 and skm0.any():
        cs = np.floor(co / LD).astype(np.int64)
        bk = defaultdict(list)
        for i in np.nonzero(skm0)[0]:
            bk[tuple(cs[i])].append(i)
        nl = 0
        for i in np.nonzero(grp < 0)[0]:
            c_ = cs[i]
            bd, bj = LD, -1
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        for j in bk.get((c_[0] + dx, c_[1] + dy, c_[2] + dz), ()):
                            dd = float(np.linalg.norm(co[i] - co[j]))
                            if dd < bd:
                                bd, bj = dd, j
            if bj >= 0:
                w[i], grp[i] = w[bj], 2
                nl += 1
        print(f"@@xcloth_auto lining verts {nl} (within {LD:.4f} m of skirt)", flush=True)
    print("@@xcloth_auto roles", {r_: sum(1 for v in ROLE.values() if v == r_) for r_ in ("hips", "spine", "uleg", "lleg", "uarm", "larm", "hand", "head")},
          "chains", {GROUP_NAMES[g]: sum(1 for nm in DEP if SG[nm] == g) for g in range(4)}, flush=True)
    def segs_of(roles):
        return [(nm, W(arm.data.bones[nm].head_local), W(arm.data.bones[nm].tail_local)) for nm, r_ in ROLE.items() if r_ in roles]
    fing = np.array([sum(wt for nm, wt in d.items() if ROLE.get(nm) == "fing") > 0.05 for d in vw])
    # 袖: いちばん近い骨が腕の家族で、骨から離れた所(背の高さの割合。アリシア 1.5 m で 3.5〜7 cm)
    sa = segs_of(("uarm", "larm", "hand"))
    sb = segs_of(("hips", "spine", "neck", "head", "uleg", "lleg", "foot", "shoulder"))
    if sa and sb:
        D_arm = np.min(np.stack([seg_dist(co, h, t) for _, h, t in sa], 1), 1)
        D_body = np.min(np.stack([seg_dist(co, h, t) for _, h, t in sb], 1), 1)
        # 腕の骨のウェイトが半分より多い頂点だけ(腕を下ろすと腰の横の服も腕の骨に近くなる)
        armw = np.array([sum(wt for nm, wt in d.items() if ROLE.get(nm) in ("uarm", "larm", "hand")) / max(sum(d.values()), 1e-9) for d in vw])
        # 腕の付け根の側は留める: 腕の鎖(上腕 0〜1/3・前腕〜2/3・手〜1)のどこに近いか。デルタもんの離れた袖は留めないと腕から滑り落ちた
        RI = {"uarm": 0, "larm": 1, "hand": 2}
        TA = np.full(n, 1.0)
        best = np.full(n, np.inf)
        for nm, h, t in sa:
            v_ = t - h
            s_ = np.clip((co - h) @ v_ / max(v_ @ v_, 1e-12), 0, 1)
            dd = np.linalg.norm(co - (h + s_[:, None] * v_), axis=1)
            m_ = dd < best
            best[m_] = dd[m_]
            TA[m_] = (RI[ROLE[nm]] + s_[m_]) / 3
        near_arm = (D_arm < D_body) & ~fing & (armw > 0.5)
        ws = np.where(near_arm & (grp < 0), sstep(E("XCLOTH_SLEEVE0", "0.023") * HT, E("XCLOTH_SLEEVE1", "0.047") * HT, D_arm)
                      * sstep(E("XCLOTH_SLEEVE_T0", "0.3"), E("XCLOTH_SLEEVE_T1", "0.55"), TA) * TIP[3], 0)
        m = ws > w
        w[m] = ws[m]
        grp[m & (ws > 0)] = 3
    # スカートの骨が無い: 腰の高さとひざの間で、脚・腰の骨から離れた所(脚の間に張る布)
    if nsk == 0 and E("XCLOTH_GEO_SKIRT", "1") > 0:
        sl = segs_of(("uleg", "lleg"))
        hips_z = [h[2] for nm, h, _ in segs_of(("hips",))]
        knee_z = [t[2] for nm, h, t in segs_of(("uleg",))]
        if sl and hips_z and knee_z:
            zh, zk = float(np.mean(hips_z)), float(np.mean(knee_z))
            D_leg = np.min(np.stack([seg_dist(co, h, t) for _, h, t in sl], 1), 1)
            wsk = sstep(zh, zh - E("XCLOTH_GEO_SKIRT_Z", "0.6") * (zh - zk), zs) * sstep(E("XCLOTH_GEO_SKIRT0", "0.04") * HT, E("XCLOTH_GEO_SKIRT1", "0.08") * HT, D_leg) * TIP[2]
            m = (wsk > w) & (grp < 0) & ~fing
            w[m] = wsk[m]
            grp[m & (wsk > 0)] = 2
            print(f"@@xcloth_auto geo skirt z {zh:.3f}..{zk:.3f} verts {int((m & (wsk > 0.02)).sum())}", flush=True)
    # スカートの上(腰の側)は留める: 腰の帯から裾までの高さの上 SKIRT_TOP の間で 0 から上げる。
    # 骨の無いスカート(魔法使い)は重力で下へ伸び、ベルトとの間が開いた
    # つながった布の島ごとに、その島の上端から(重ね着をまとめた魔法使いは、花びらの層の上端が全体の上端より低く、留まらずに下へ伸びた)
    skm = grp == 2
    if skm.any():
        ia = np.nonzero(skm)[0]
        lab = {int(i): int(i) for i in ia}
        def fd(x):
            while lab[x] != x:
                lab[x] = lab[lab[x]]
                x = lab[x]
            return x
        ev_ = np.empty(len(me.edges) * 2, np.int64)
        me.edges.foreach_get("vertices", ev_)
        for a_, b_ in ev_.reshape(-1, 2):
            if skm[a_] and skm[b_]:
                ra, rb = fd(int(a_)), fd(int(b_))
                if ra != rb:
                    lab[ra] = rb
        isl = defaultdict(list)
        for i in ia:
            isl[fd(int(i))].append(i)
        span = E("XCLOTH_SKIRT_TOP", "0.25") * float(zs[ia].max() - zs[ia].min())   # 留める幅はスカート全体の高さで(背の低い島のベルトが下がった)
        for mem in isl.values():
            mem = np.array(mem)
            zt = float(zs[mem].max())
            w[mem] *= sstep(zt, zt - span, zs[mem])
        print(f"@@xcloth_auto skirt islands {len(isl)}", flush=True)
        # 重ね着の層をそろえる(XCLOTH_LAYER_UNIFY、既定は切る): 高さと腰まわりの向きが同じ所(重なった層)の w を
        # いちばん大きい値にそろえる。層ごとに w が違う(脚からの距離・島ごとの留め)と、同じ粒に乗っていても
        # 動く量が層で違い、下の黒いスカートが上掛けの縁から突き抜けた(2026-12-03 魔法使い)
        if E("XCLOTH_LAYER_UNIFY", "0") > 0:
            hp = [h for _, h, _ in segs_of(("hips",))]
            cx, cy = (float(np.mean([h[0] for h in hp])), float(np.mean([h[1] for h in hp]))) if hp else (0.0, 0.0)
            zb = np.floor(zs[ia] / (E("XCLOTH_LAYER_DZ", "0.03") * HT)).astype(np.int64)
            ab = np.floor((np.degrees(np.arctan2(co[ia, 1] - cy, co[ia, 0] - cx)) + 180.0) / E("XCLOTH_LAYER_DA", "10")).astype(np.int64)
            NA = int(np.ceil(360.0 / E("XCLOTH_LAYER_DA", "10")))
            # XCLOTH_LAYER_OP=min(既定): 小さい方へそろえる。max は腰の留めた所まで緩めて、ベルトの下に裏地が覗いた
            mn = os.environ.get("XCLOTH_LAYER_OP", "min") != "max"
            wm = {}
            for k_, (z_, a_) in enumerate(zip(zb, ab)):
                kk = (z_, a_ % NA); v_ = float(w[ia[k_]])
                wm[kk] = v_ if kk not in wm else (min(wm[kk], v_) if mn else max(wm[kk], v_))
            before = w[ia].copy()
            for k_, (z_, a_) in enumerate(zip(zb, ab)):
                vs = [wm[q] for q in ((z_ + dz, (a_ + da) % NA) for dz in (-1, 0, 1) for da in (-1, 0, 1)) if q in wm]
                w[ia[k_]] = min(vs) if mn else max(vs)
            print(f"@@xcloth_auto layer unify ({'min' if mn else 'max'}) bins {len(wm)} changed {int((np.abs(w[ia] - before) > 0.02).sum())} of {len(ia)}", flush=True)
else:
    FING = ("Thumb", "Index", "Middle", "Ring", "Pinky")
    segs = [(b.name, W(b.head_local), W(b.tail_local)) for b in arm.data.bones if b.use_deform and not any(k in b.name for k in FING)]
    DD = np.stack([seg_dist(co, h, t) for _, h, t in segs], 1)
    near = DD.argmin(1)
    d = DD.min(1)
    armb = np.array([any(x in segs[k][0] for x in ("Arm", "ForeArm", "Hand")) for k in near])
    w_s = np.where(armb, sstep(E("CLOTH_SLEEVE0", "0.04") * HT, E("CLOTH_SLEEVE1", "0.08") * HT, d), 0)
    knee = [h[2] for nm, h, _ in segs if nm.endswith(("LeftLeg", "RightLeg", "Leg.L", "shin.L", "calf_l"))]
    zk = float(np.mean(knee)) if knee else zs.min() + 0.28 * HT
    zb = float(zs.min())
    w_h = E("CLOTH_HEM", "0.7") * sstep(zk, zb, zs) if zk > zb else np.zeros(n)
    w = np.maximum(w_s, w_h)
    grp = np.where(w_s >= w_h, 3, 4)
    grp[w <= 0] = -1
w = np.clip(w, 0, 1)
# 縫い付けの小物(XCLOTH_ATTACH_R、既定は切る): 布の上に乗った小さな島(ポケット・飾り)は、島の中で動く所と
# 留まる所が混ざったり、下の布と w が違ったりすると、縁が布から飛び出した(2026-12-03 デルタもんの胸ポケットの横)。
# 頂点が ATTACH_N より少ない島は、いちばん近い大きな島の頂点と同じ w・種類で動かす(ATTACH_R*HT 以内)
if E("XCLOTH_ATTACH_R", "0") > 0:
    from mathutils.kdtree import KDTree
    ev0 = np.empty(len(me.edges) * 2, np.int64)
    me.edges.foreach_get("vertices", ev0)
    par = np.arange(n)
    def fa(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for a_, b_ in ev0.reshape(-1, 2):
        ra, rb = fa(int(a_)), fa(int(b_))
        if ra != rb:
            par[ra] = rb
    root = np.array([fa(i) for i in range(n)])
    _, rinv, rcnt = np.unique(root, return_inverse=True, return_counts=True)
    small = rcnt[rinv] < E("XCLOTH_ATTACH_N", "3000")
    big_i = np.nonzero(~small)[0]
    kd = KDTree(len(big_i))
    for k_, i in enumerate(big_i):
        kd.insert(co[i], k_)
    kd.balance()
    RA = E("XCLOTH_ATTACH_R", "0") * HT
    na = ni = 0
    for r_ in np.unique(root[small]):
        mem = np.nonzero(root == r_)[0]
        nb = [kd.find(co[i]) for i in mem]
        if max(d_ for _, _, d_ in nb) > RA:   # 布から離れた島(髪の房など)はそのまま
            continue
        src = big_i[[k_ for _, k_, _ in nb]]
        if (w[src] > 0.02).any() or (w[mem] > 0.02).any():
            w[mem], grp[mem] = w[src], grp[src]
            na += len(mem); ni += 1
    print(f"@@xcloth_attach islands {ni} verts {na} (within {RA:.4f} m)", flush=True)
print(f"@@xcloth_w free {(w > 0.02).sum()} of {n}  groups " + " ".join(f"{GROUP_NAMES[g]}:{int(((grp == g) & (w > 0.02)).sum())}" for g in range(5)), flush=True)

# ---------------- メッシュのつながり(辺 + 同じ位置の頂点) ----------------
ev = np.empty(len(me.edges) * 2, np.int64)
me.edges.foreach_get("vertices", ev)
ev = ev.reshape(-1, 2)
q = np.round(co / (1e-5 * HT)).astype(np.int64)
_, inv = np.unique(q, axis=0, return_inverse=True)
inv = inv.ravel()
order = np.argsort(inv, kind="stable")
weld = []
s_inv = inv[order]
st = 0
for k in range(1, len(order) + 1):
    if k == len(order) or s_inv[k] != s_inv[st]:
        g_ = order[st:k]
        for a in g_[1:]:
            weld.append((g_[0], a))
        st = k
edges = np.concatenate([ev, np.array(weld, np.int64).reshape(-1, 2)]) if weld else ev
adjv = [[] for _ in range(n)]
for a, b in edges:
    adjv[a].append(b)
    adjv[b].append(a)

# 使う頂点: 動く頂点 + 2 つ先まで(つなぎ目は留める粒子になる)
free = w > 0.02
use = free.copy()
fr = np.nonzero(free)[0]
for _ in range(2):
    nx = set()
    for i in fr:
        for j in adjv[i]:
            if not use[j]:
                nx.add(j)
    fr = np.array(sorted(nx), np.int64)
    use[fr] = True
print(f"@@xcloth_use {use.sum()} verts (free {free.sum()})", flush=True)

# ---------------- 粒子: 升の中のつながった塊 ----------------
par = np.arange(n)


def find(a):
    r = a
    while par[r] != r:
        r = par[r]
    while par[a] != r:
        par[a], a = r, par[a]
    return r


MAXP = int(E("XCLOTH_MAXP", "400"))   # FPR の共有メモリに入る数(shaders/xcloth.hlsl の MAXP)。超えるときは H を大きくする
SMALL = int(E("XCLOTH_SMALL", "6"))
CELL_MERGE = E("XCLOTH_CELL_MERGE", "0") > 0   # 1 = 同じ升・同じ種類の頂点を 1 つの粒子に(デルタもんで試して効かなかった。既定は切る)    # これ以下の頂点の塊は隣の塊へまとめる
ue = np.array([(a, b) for a, b in edges if use[a] and use[b]], np.int64)


def build(h):
    par[:] = np.arange(n)
    cell = np.floor(co / h).astype(np.int64)
    same = (cell[ue[:, 0]] == cell[ue[:, 1]]).all(1)
    for a, b in ue[same]:
        ra, rb = find(a), find(b)
        if ra != rb:
            par[ra] = rb
    if CELL_MERGE:   # 同じ升・同じ種類の頂点はつながっていなくても 1 つの粒子に(表と裏が別の面の布。デルタもんは裏の青緑が表を突き抜けた)
        key = {}
        for i in np.nonzero(use & (grp >= 0))[0]:
            k_ = (tuple(cell[i]), int(grp[i]))
            if k_ in key:
                ra, rb = find(i), find(key[k_])
                if ra != rb:
                    par[ra] = rb
            else:
                key[k_] = i
    rt = np.array([find(i) if use[i] else -1 for i in range(n)])
    # 小さい塊は、辺がいちばん多くつながる「小さくない」隣の塊へ(1 回だけ。小さい塊どうしが次々つながって大きな塊にならないように)
    ids_, cnt = np.unique(rt[use], return_counts=True)
    size = dict(zip(ids_.tolist(), cnt.tolist()))
    new = rt.copy()
    for r in [r for r, c in size.items() if c <= SMALL]:
        mem = np.nonzero(rt == r)[0]
        votes = defaultdict(int)
        for i in mem:
            for j in adjv[i]:
                if use[j] and rt[j] != r and size[rt[j]] > SMALL:
                    votes[rt[j]] += 1
        if votes:
            new[mem] = max(votes, key=votes.get)
    return new


el = np.linalg.norm(co[ue[:, 0]] - co[ue[:, 1]], axis=1)
H = max(H, 2.0 * float(np.median(el[el > 0])))   # 粗いメッシュは升を辺の長さに合わせる
while True:
    root = build(H)
    if len(np.unique(root[use])) <= MAXP or H > 0.2:
        break
    H *= 1.08
ids = np.unique(root[use])
if len(ids) > MAXP:
    raise SystemExit(f"@@xcloth too many particles {len(ids)} > {MAXP} (XCLOTH_H を大きく)")
pid = {r: k for k, r in enumerate(ids)}
vp = np.array([pid[r] if r >= 0 else -1 for r in root])
nP = len(ids)
members = [[] for _ in range(nP)]
for i in np.nonzero(use)[0]:
    members[vp[i]].append(i)
prest = np.array([co[m].mean(0) for m in members])
pw = np.array([w[m].mean() for m in members])
pg = np.zeros(nP, np.int64)
for k, m in enumerate(members):
    g_ = grp[m]
    g_ = g_[g_ >= 0]
    pg[k] = np.bincount(g_).argmax() if len(g_) else -1
pin = pw < PIN
# 粒子ごとの三角形(頂点 3 つ、面の向きのまま)。GPU がスキンの位置から運動学の法線を作る(布の表を決める)
vtri = {}
for poly in me.polygons:
    vs = list(poly.vertices)
    for v in vs:
        if use[v] and vp[v] >= 0 and vp[v] not in vtri:
            vtri[vp[v]] = (vs[0], vs[1], vs[2])
ptri = [vtri.get(k, (members[k][0],) * 3) for k in range(nP)]
print(f"@@xcloth_particles {nP} (pinned {pin.sum()}, free {(~pin).sum()}) H {H}", flush=True)

# 粒子の辺(メッシュの辺でつながる塊)
pe = defaultdict(set)
for a, b in edges:
    pa, pb = vp[a], vp[b]
    if pa >= 0 and pb >= 0 and pa != pb:
        pe[pa].add(pb)
        pe[pb].add(pa)
nbr = [sorted(pe[k]) for k in range(nP)]


def hops(k, lim):
    """辺で lim 回までにたどれる粒子 -> 回数"""
    seen = {k: 0}
    fr_ = [k]
    for d_ in range(1, lim + 1):
        nf = []
        for a in fr_:
            for b in nbr[a]:
                if b not in seen:
                    seen[b] = d_
                    nf.append(b)
        fr_ = nf
    return seen


# 近い粒子(格子で探す)
cellp = np.floor(prest / (H * max(RPAIR, RREG))).astype(np.int64)
buck = defaultdict(list)
for k, c in enumerate(map(tuple, cellp)):
    buck[c].append(k)


def near_p(k, r):
    c = cellp[k]
    out = []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for dz in (-1, 0, 1):
                for j in buck.get((c[0] + dx, c[1] + dy, c[2] + dz), ()):
                    if j != k and np.linalg.norm(prest[j] - prest[k]) < r:
                        out.append(j)
    return out


regs, pairs = [], []
for k in range(nP):
    hk = hops(k, 4)
    reg = set(j for j, d_ in hk.items() if d_ <= 2)
    pr = []
    for j in near_p(k, RPAIR * H):
        if j in hk:          # 辺で 4 つ以内 = 同じ布の続き
            continue
        pr.append(j)
        if np.linalg.norm(prest[j] - prest[k]) < RREG * H and pg[j] == pg[k] and not pin[j] and not pin[k]:
            reg.add(j)       # 同じ種類の近い層は近所に入れて一緒に動かす
    regs.append(sorted(reg))
    pairs.append(sorted(pr))
print(f"@@xcloth_constraints edges {sum(map(len, nbr))} region {sum(map(len, regs))} pairs {sum(map(len, pairs))}", flush=True)

# ---------------- 頂点を粒子に付ける ----------------
emb = []
for i in np.nonzero(use)[0]:
    k = vp[i]
    cand = [k] + nbr[k]
    if all(pin[c] for c in cand) or w[i] <= 0:
        continue
    d_ = np.linalg.norm(prest[cand] - co[i], axis=1)
    o = np.argsort(d_)[:4]
    ww = np.exp(-(d_[o] / H) ** 2)
    ww /= ww.sum()
    pp = [cand[x] for x in o] + [cand[o[0]]] * (4 - len(o))
    wv = list(ww) + [0.0] * (4 - len(o))
    emb.append((i, pp, wv))
print(f"@@xcloth_embed {len(emb)} verts", flush=True)

# ---------------- 体のカプセル ----------------
if MODE == "mmd":
    CAPB = ["下半身", "上半身", "上半身2", "首", "頭", "足.L", "足.R", "ひざ.L", "ひざ.R", "腕.L", "腕.R", "ひじ.L", "ひじ.R"]
elif MODE == "auto":
    # 腕のカプセル(XCLOTH_ARM_CAPS=1 で入れる): 腕を下ろすとスカートの横に重なり、粒子を腕の軸から体の側へ押し込んだ(デルタもんの短パンが出た)
    CAPB = [nm for nm, r_ in ROLE.items() if r_ in (("hips", "spine", "neck", "head", "uleg", "lleg") + (("uarm", "larm") if E("XCLOTH_ARM_CAPS", "0") > 0 else ()))]
else:
    CAPK = ("Hips", "Spine", "UpLeg", "Leg", "Arm", "ForeArm", "hips", "spine", "thigh", "shin", "upper_arm", "forearm")
    CAPX = ("Shoulder", "Hand", "Foot", "Toe", "Head", "Neck", "Eye", "shoulder", "hand", "foot", "toe", "head", "neck")
    CAPB = [b.name for b in arm.data.bones if b.use_deform and any(x in b.name for x in CAPK) and not any(x in b.name for x in CAPX)]
body = ~use
bos = [o for o in (bpy.data.objects.get(nm) for nm in arg("--body", "Body").split(",")) if o is not None and o.type == "MESH" and o is not ob]   # カンマ区切りで複数(デルタもん: 体 + 短パン)
if MODE != "mmd" and bos:
    bl_ = []
    for bo in bos:
        bc = np.empty(len(bo.data.vertices) * 3, np.float32)
        bo.data.vertices.foreach_get("co", bc)
        Mb = np.array(bo.matrix_world)
        bl_.append(bc.reshape(-1, 3) @ Mb[:3, :3].T + Mb[:3, 3])
    bodyco = np.concatenate(bl_)
else:
    bodyco = co[body]
CAP_SHRINK = E("XCLOTH_CAP_SHRINK", "0" if MODE == "auto" else "1") > 0
segc = [(nm, W(arm.data.bones[nm].head_local), W(arm.data.bones[nm].tail_local)) for nm in CAPB if nm in bone_ix]
BD = np.stack([seg_dist(bodyco, h, t) for _, h, t in segc], 1)
bnear = BD.argmin(1)
fp = prest[~pin]
PD = np.stack([seg_dist(fp, h, t) for _, h, t in segc], 1) if len(fp) else None
caps = []
for k, (nm, h, t) in enumerate(segc):
    mb = bnear == k
    if mb.sum() < 8:
        continue
    r = float(np.median(BD[mb, k]))
    if PD is not None:
        pm = PD.argmin(1) == k
        if pm.sum() >= 4:
            if CAP_SHRINK:   # auto は縮めない: 目標がカプセルの中の粒子は押さないので、体の太さのままでよい(縮めるとデルタもんのスカートがお尻に沈み、短パンが出た)
                r = min(r, 0.95 * float(np.percentile(PD[pm, k], 5)))
    r *= E("XCLOTH_CAP_SCALE", "1.0")
    if r <= 0.008:
        continue
    caps.append((bone_ix[nm], r, Awi[:3, :3] @ h + Awi[:3, 3], Awi[:3, :3] @ t + Awi[:3, 3], nm))
# 足すカプセル(XCLOTH_EXTRA_CAPS="骨:半径,骨:半径")。体の頂点が骨の近くに無いと上で作られない(着物の子は Body に太ももが無く、
# すねだけだった。歩き出しの 1 歩で裾の粒子が両脚の間へ入り、脛が両方とも外へ出た 2026-12-03)。静止形の粒子を押さないよう同じく縮める
have = {c[4] for c in caps}
for spec in [s for s in os.environ.get("XCLOTH_EXTRA_CAPS", "").split(",") if s]:
    nm, rs = spec.rsplit(":", 1)
    if nm in have or nm not in bone_ix:
        print("@@xcloth_extra_cap skip", nm, nm in have, nm in bone_ix, flush=True); continue
    h, t = W(arm.data.bones[nm].head_local), W(arm.data.bones[nm].tail_local)
    r = float(rs)
    if len(fp):
        dd = seg_dist(fp, h, t); near = dd < r * 1.6
        if near.sum() >= 4: r = min(r, 0.95 * float(np.percentile(dd[near], 5)))
    print("@@xcloth_extra_cap", nm, rs, "->", round(r, 4), flush=True)
    if r > 0.008: caps.append((bone_ix[nm], r, Awi[:3, :3] @ h + Awi[:3, 3], Awi[:3, :3] @ t + Awi[:3, 3], nm))
print("@@xcloth_caps", len(caps), " ".join(f"{c[4]}:{c[1]:.3f}" for c in caps), flush=True)

# ---------------- 種類ごとの値 ----------------
# dmax: つなぎの長さ(w = 1 のとき、m)/ alpha: 形へ寄せる強さ(1 回あたり)/ pull: 運動学の位置へ戻す強さ(刻みごと、x (1 - w))
# grav: 重力に掛ける / damp: 速さに掛ける(刻みごと)
# スカート・袖・裾は柔らかい布: 形へ寄せる力と戻りのばね(pull、スカートは w によらず効く)を弱め、体の動きとの差を強く減らす(flags 8、damp 0.9)。
# 止まったら揺れ返さずに落ち着く。前の「止まると 2〜3 回揺れ返す」(damp 0.997)は、ばねっぽくゆらゆらし続けると言われて取り消した。
# 空中の速さを強く減らすと(damp 0.85、flags 8 なし)裾が後ろへ引きずられて開き、後ろから下着が多く見えた。上と前は LIFT で締める
# 重力 1.0: 重さで裾が垂れる(0.4 は元の形のまま横に張り出して浮いて見えた)。1.0 以上は描くときの反復 2 回では内の層が背中で外の層を突き抜けた(FPR_XCLOTH_IT 既定 3)。
# 1.5 は反復 3 回でも背中に小さく突き抜けが残った
DEF = {"hair": (0.35, 0.15, 0.01, 1.0, 0.9), "braid": (0.08, 0.3, 0.02, 1.0, 0.9), "skirt": (0.40, 0.06, 0.002, 1.0, 0.90),
       "sleeve": (0.08, 0.5, 0.05, 1.0, 0.96), "hem": (0.10, 0.5, 0.03, 1.0, 0.97)}
if MODE != "mmd":   # 着物の大きい袖・裾: 硬いと揺れなしとほぼ同じで、裾に下の層が欠けて見えた。緩めると袖が腕の後ろへ流れる
    # 重い布(6fe28ef の後): 袖は重力 3・形へ寄せる力 0.08、裾は重力 2。上がりの上限(XCLOTH_G_LIFT)と合わせて、回転で袖が外へ跳ね上がらず腕から下へ垂れる。
    # 袖を重力 4〜5・形 0.06〜0.08 にすると袖が伸びて提灯のようにふくらんだ
    DEF["sleeve"] = (0.18, 0.08, 0.015, 3.0, 0.90)
    DEF["hem"] = (0.26, 0.2, 0.008, 2.0, 0.90)   # 歩きで裾が振れる。もっと緩めると(0.3, 0.12)裾が折れて後ろがめくれ、(0.26, 0.16)でもふくらはぎが出た
gp = {}
for g_, nm in enumerate(GROUP_NAMES):
    d0 = DEF[nm]
    gp[g_] = tuple(E(f"XCLOTH_{nm.upper()}_{k}", str(v)) for k, v in zip(("DMAX", "ALPHA", "PULL", "GRAV", "DAMP"), d0))
gp[-1] = gp[4]
# スカートの持ち上がりの上限(目標より w x dmax の何割まで上へ行けるか)。緩めた硬いチュチュは脚に押されて前がめくれ、下着が見えた
# 上: m(w = 1 のとき)。内: スカートの目標の重心へ寄れる量(m)。内を緩めると裾が前後に振れる(上は締めたまま)
# 内は前と後ろで分ける: 前の裾が体の方へ寄ると、前へ出た腿が裾の前へ出て下着が見えた。後ろ・横は寄ってよい(止まると前へ振れて戻る)
RELD = E("XCLOTH_RELDAMP", "1") > 0
DROOP = E("XCLOTH_SKIRT_DROOP", "0.9")          # スカートの骨を真下へ倒す割合(0 = 倒さない、1 = 真下)
DROOP_ROOT = E("XCLOTH_SKIRT_DROOP_ROOT", "0.3")   # 倒す角度のうち根の骨の分
DROOP_F = E("XCLOTH_SKIRT_DROOP_FRONT", "0.4")   # 前(真ん前から左右 60 度)の割合。負 = DROOP と同じ。脚が前へ振れると前の裾を突き抜けるので弱める
ZEN = str.maketrans("０１２３４５６７８９", "0123456789")
LIFT = E("XCLOTH_SKIRT_LIFT", "0.01")
LIFT_IN = E("XCLOTH_SKIRT_LIFT_IN", "0.05")              # 後ろ・横
LIFT_IN_F = E("XCLOTH_SKIRT_LIFT_IN_FRONT", "0.01")      # 前
FWD = Aw[:3, :3] @ np.array([float(v) for v in os.environ.get("XCLOTH_FRONT", "0,-1,0").split(",")])   # 体の前(アーマチュアの中、MMD は -Y)
FWD[2] = 0
FWD /= max(np.linalg.norm(FWD), 1e-9)
skc = prest[pg == 2].mean(0) if (pg == 2).any() else np.zeros(3)


# 着物(garment)の袖・裾を重い布に: 目標より上へ G_LIFT(m、w = 1 のとき)までしか上がらない。内への上限は実質なし(G_LIFT_IN)
GHEAVY = MODE != "mmd" and E("XCLOTH_G_HEAVY", "1") > 0
GLIFT_W = (lambda hv: int(hv[0]) | (int(hv[1]) << 16))(np.array([E("XCLOTH_G_LIFT", "0.01"), E("XCLOTH_G_LIFT_IN", "1.0")], np.float16).view(np.uint16))


def lift_word(k):
    d = prest[k] - skc
    d[2] = 0
    f = float(d @ FWD / max(np.linalg.norm(d), 1e-9))    # 1 = 真ん前、-1 = 真後ろ
    t = min(max((0.5 - f) / 0.5, 0.0), 1.0)              # 真ん前から左右 60 度までは前の量、真横から後ろは後ろの量(間はなめらかに)
    hv = np.array([LIFT, LIFT_IN_F + (LIFT_IN - LIFT_IN_F) * t], np.float16).view(np.uint16)
    return int(hv[0]) | (int(hv[1]) << 16)

# ---------------- 書く ----------------
cv, eo, ro, so = [], [], [], []
Pw = []
for k in range(nP):
    vo = len(cv)
    cv += members[k]
    e0 = len(eo)
    for j in nbr[k]:
        eo.append((j, float(np.linalg.norm(prest[j] - prest[k]))))
    r0 = len(ro)
    ro += regs[k]
    s0 = len(so)
    so += pairs[k]
    dm, al, pu, gr, da = gp[int(pg[k])]
    # flags: 1 = 面(当たられる: 髪・スカート・袖・裾)、2 = 面に当たる(髪・三つ編み)
    # 髪も面にする(三つ編みが当たる)。同じ種類どうしは当たらない(FPR が種類を比べる)
    # 4 = 持ち上がりの上限あり(スカート。上・内の上限は最後の語に f16 x 2 で入れる)
    # 8 = 体の動きとの差だけを減らす(柔らかい布: スカート・袖・裾。XCLOTH_RELDAMP=0 で前と同じ空中の減衰)
    heavy = GHEAVY and pg[k] in (3, 4)   # 着物の袖・裾: 上がりに上限(スカートと同じ flags 4)。回転で袖が外へ跳ね上がらず、止まって跳ねない
    fl = (1 if pg[k] in (0, 2, 3, 4) else 0) | (2 if pg[k] in (0, 1) and not pin[k] else 0) | (4 if pg[k] == 2 or heavy else 0) | (8 if RELD and pg[k] in (2, 3, 4) else 0)
    Pw.append((vo, len(members[k]), e0, len(nbr[k]), r0, len(regs[k]), s0, len(pairs[k]),
               0.0 if pin[k] else float(pw[k]), dm, al, pu, gr, da, int(max(pg[k], 0)), fl, *ptri[k],
               lift_word(k) if pg[k] == 2 else (GLIFT_W if heavy else 0)))
with open(OUT, "wb") as f:
    f.write(b"FPRXCLO2" + struct.pack("<8I", n, nP, len(cv), len(eo), len(ro), len(so), len(emb), len(caps)))
    for p in Pw:
        f.write(struct.pack("<8I6f6I", *p))
    f.write(np.concatenate([prest, np.zeros((nP, 1))], 1).astype(np.float32).tobytes())
    f.write(np.array(cv, np.uint32).tobytes())
    for j, L in eo:
        f.write(struct.pack("<If", j, L))
    f.write(np.array(ro, np.uint32).tobytes())
    f.write(np.array(so, np.uint32).tobytes())
    for i, pp, wv in emb:
        f.write(struct.pack("<5I4f", i, *pp, *wv))
    for bi, r, hd, tl, nm in caps:
        legc = nm.startswith(("足.", "ひざ.")) or (MODE == "auto" and ROLE.get(nm) in ("uleg", "lleg"))   # 脚のカプセルは半径を負で書く(FPR_XCLOTH_ALWAYS=1 のとき、スカートを目標が中でも押し出す)
        f.write(struct.pack("<If3f3f", bi, -r if legc else r, *hd, *tl))
    # スカートを垂らす(XCLOTH_SKIRT_DROOP = 0 で無し): 鎖ごとに、根の頭のまわりで鎖の向きを真下へ DROOP の割合だけ回す。
    # 骨の行列(休み→今、アーマチュアの空間)に右から掛けるので、層は骨の重みのまま一緒に垂れる(布の計算で垂らすと層がつぶれた)
    if DROOP > 0 and MODE in ("mmd", "auto"):
        chains = {}
        for b in arm.data.bones:
            m_ = re.match(r"^スカート([０-９0-9]+)＿([０-９0-9]+)$", b.name)
            if m_ and b.name in bone_ix:
                chains.setdefault(int(m_.group(1).translate(ZEN)), []).append((int(m_.group(2).translate(ZEN)), b))
        if MODE == "auto":   # 名前の番号の決まりが違う: 同じ種類の親でつながる骨を根から葉まで(枝分かれは葉ごとに 1 本)
            chains = {}
            for nm in DEP:
                if SG[nm] == 2 and not any(SG.get(c.name) == 2 for c in arm.data.bones[nm].children):
                    path, b = [], arm.data.bones[nm]
                    while b is not None and SG.get(b.name) == 2:
                        path.append(b)
                        b = b.parent
                    chains[len(chains)] = [(k, b_) for k, b_ in enumerate(reversed(path))]
            seen = set()   # 骨を分け合う鎖(枝分かれ)は 2 本目を倒さない(同じ骨に 2 回掛けない)
            for ci in list(chains):
                if any(b_.name in seen for _, b_ in chains[ci]):
                    print("@@xcloth_prep droop: shared chain skipped", chains[ci][-1][1].name, flush=True)
                    del chains[ci]
                    continue
                seen.update(b_.name for _, b_ in chains[ci])
        gdn = Awi[:3, :3] @ np.array([0.0, 0.0, -1.0]); gdn /= np.linalg.norm(gdn)
        drops = []
        for ci in sorted(chains):
            bs = [b for _, b in sorted(chains[ci], key=lambda t: t[0])]
            h0 = np.array(bs[0].head_local); d = np.array(bs[-1].tail_local) - h0
            d /= np.linalg.norm(d)
            dh = d.copy(); dh[2] = 0
            fdot = float(dh @ FWD / max(np.linalg.norm(dh), 1e-9))
            t_ = min(max((0.5 - fdot) / 0.5, 0.0), 1.0)          # lift_word と同じ: 前 60 度までは前の量、横から後ろは DROOP
            dr = DROOP if DROOP_F < 0 else DROOP_F + (DROOP - DROOP_F) * t_
            ang = math.acos(max(-1.0, min(1.0, float(d @ gdn)))) * dr
            ax_ = np.cross(d, gdn)
            if np.linalg.norm(ax_) < 1e-6 or ang < 1e-4:
                continue
            ax_ /= np.linalg.norm(ax_)
            K = np.array([[0, -ax_[2], ax_[1]], [ax_[2], 0, -ax_[0]], [-ax_[1], ax_[0], 0]])
            # 根の骨は少しだけ(DROOP_ROOT の割合)、残りを先の骨で倒す(根で全部倒すと腰のまわりが体に入り、下着の縁が見えた)
            Dm = np.eye(4)
            for j, b in enumerate(bs):
                aj = ang * (DROOP_ROOT if j == 0 else (1 - DROOP_ROOT) / max(len(bs) - 1, 1))
                Rm = np.eye(3) + math.sin(aj) * K + (1 - math.cos(aj)) * K @ K
                hj = np.array(b.head_local)
                Rj = np.eye(4); Rj[:3, :3] = Rm; Rj[:3, 3] = hj - Rm @ hj
                Dm = Dm @ Rj
                drops.append((bone_ix[b.name], Dm[:3].copy()))
        if drops:   # スカートの骨が無いモデル(着物など)は書かない
            f.write(b"DROP" + struct.pack("<I", len(drops)))
            for bi, Dm in drops:
                f.write(struct.pack("<I", bi) + Dm.astype(np.float32).tobytes())
        print(f"@@xcloth_prep droop {DROOP} chains {len(chains)} bones {len(drops)}", flush=True)
print(f"@@xcloth_prep {OUT} verts {n} particles {nP} embed {len(emb)} caps {len(caps)} bytes {os.path.getsize(OUT)}", flush=True)

if PNG:
    np.savez(PNG + ".npz", co=co[use], w=w[use], p=prest, pin=pin, g=pg)
    import subprocess
    subprocess.run(["python", "-I", "-c", """
import sys, numpy as np, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
z = np.load(sys.argv[1] + ".npz")
fig, ax = plt.subplots(1, 3, figsize=(21, 10))
for a_, (i, j), t in zip(ax[:2], ((0, 2), (1, 2)), ("front: w", "side: w")):
    o = np.argsort(z["w"])
    s = a_.scatter(z["co"][o, i], z["co"][o, j], c=z["w"][o], s=1, cmap="viridis", vmin=0, vmax=1)
    a_.set_aspect("equal"); a_.set_title(t)
p, pin, g = z["p"], z["pin"], z["g"]
ax[2].scatter(p[pin, 1], p[pin, 2], s=4, c="0.7")
ax[2].scatter(p[~pin, 1], p[~pin, 2], s=6, c=g[~pin], cmap="tab10", vmin=0, vmax=9)
ax[2].set_aspect("equal"); ax[2].set_title("side: particles (grey = pinned, color = group)")
fig.colorbar(s, ax=ax[:2], label="w")
fig.savefig(sys.argv[1], dpi=70)
""", PNG], check=False)
