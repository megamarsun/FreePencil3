"""FPR(FreePencil Render)とのつなぎ。FreePencil 3 では絵を出すのは FPR(Blender の F12 は過渡期のおまけ)。

FPR は FreePencil の頂点の塗り(mecha_color・bone_color)と線の設定を書き出して、Blender なしで
1 ライトのセル陰影 + 輪郭線 + テクスチャを GPU(Windows / Direct3D 12)で速く描く別のレンダラー。
同じ作者の別リポジトリ(23_FreePencilRender)で作り、exe とシェーダーとデータをアドオンの fpr/ に同梱する。

流れ(ボタン):
  1. 書き出す   今の .blend の写しを背景の Blender で開き、fpr/converter/fpr_export_anim.py で
                .fprframe(1 コマ目の形・色・カメラ・線の設定)と .fpranim(全コマの動き)を書く。
                布を使うなら fpr/tools/xcloth_prep.py で布の表(.fprxcloth)も作る。
                写しを開くので、開いている場面は何も変わらない。
  2. 再生する   fpr_render.exe --view 1 の窓で再生(Space・← →・F・C・P は FPR の README のとおり)。
  3. MP4 に出す fpr_render.exe --mp4(H.264、Windows の Media Foundation。ffmpeg は要らない)。
  4. 1 コマ撮る 確かめ用に頭のコマの PNG を書く(AI の窓口 ai.fpr() もこれを使う)。

中核(mesh_islands / vertex_color / utils / fp_core / external_resources)には触らない。
FPR は Windows 専用なので、ほかの OS では理由だけ出してボタンを出さない。
"""
import os
import subprocess
import sys
from pathlib import Path

import bpy
from bpy.props import (BoolProperty, EnumProperty, FloatProperty,
                       FloatVectorProperty, IntProperty, PointerProperty,
                       StringProperty)

FPR_DIR = Path(__file__).resolve().parent / "fpr"
EXE = FPR_DIR / "fpr_render.exe"
EXPORT_PY = FPR_DIR / "converter" / "fpr_export_anim.py"
XCLOTH_PY = FPR_DIR / "tools" / "xcloth_prep.py"
PREFIX_NAME = "scene"          # 書き出しの名前(<出力先>/scene.fprframe ほか)

_t = bpy.app.translations.pgettext


# ---------------------------------------------------------------- 使えるか
def unavailable_reason() -> str:
    """FPR が使えない理由。使えるなら空。"""
    if sys.platform != "win32":
        return "FPR runs on Windows only (Direct3D 12)"
    if not EXE.exists():
        return "fpr/fpr_render.exe is missing from the add-on"
    return ""


def out_dir(scene) -> Path:
    s = scene.fp_fpr
    p = bpy.path.abspath(s.out_dir) if s.out_dir else ""
    if not p or (s.out_dir.startswith("//") and not bpy.data.filepath):
        # 保存していない場面は // が決まらないので一時フォルダへ
        import tempfile
        p = os.path.join(tempfile.gettempdir(), "freepencil_fpr")
    return Path(p)


def prefix(scene) -> Path:
    return out_dir(scene) / PREFIX_NAME


def exported(scene) -> bool:
    pre = prefix(scene)
    return pre.with_suffix(".fprframe").exists() and pre.with_suffix(".fpranim").exists()


def xcloth_path(scene) -> Path | None:
    s = scene.fp_fpr
    if not s.xcloth:
        return None
    if s.xcloth_file:
        return Path(bpy.path.abspath(s.xcloth_file))
    return out_dir(scene) / "cloth.fprxcloth"


# ---------------------------------------------------------------- 引数
def render_args(scene, extra=()) -> list[str]:
    """fpr_render.exe の引数(<prefix>.fprframe <出力の頭> の後ろ)。"""
    s = scene.fp_fpr
    pre = prefix(scene)
    a = ["--anim", str(pre.with_suffix(".fpranim"))]
    if s.cel or s.lineart:
        a += ["--cel", "1"]
    xc = xcloth_path(scene)
    if xc is not None and xc.exists():
        a += ["--xcloth", str(xc)]
    if s.lineart:
        # 線画モードは塗り・陰影・縁ライトを出さない(FPR が切る)
        a += ["--lineart", f"{s.lineart_threshold:.3f}"]
    elif s.rim:
        a += ["--rim", f"{s.rim_strength:.3f}", "--rim-width", f"{s.rim_width:.2f}",
              "--rim-color", ",".join(f"{c:.3f}" for c in s.rim_color),
              "--rim-side", "1" if s.rim_side == "LIGHT" else "-1"]
        if s.rim_depth > 0:
            a += ["--rim-depth", f"{s.rim_depth:.3f}"]
    return a + list(extra)


def _fps(scene) -> int:
    return max(1, round(scene.render.fps / (scene.render.fps_base or 1.0)))


def mp4_path(scene) -> Path:
    name = bpy.path.basename(bpy.data.filepath).rsplit(".", 1)[0] or "fpr"
    tag = "_lineart" if scene.fp_fpr.lineart else ""
    return out_dir(scene) / f"{name}{tag}.mp4"


def _no_window():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


# ---------------------------------------------------------------- 仕事の並び
def export_jobs(context) -> list[tuple[list[str], dict, Path]]:
    """書き出しの手順(コマンド・環境・ログ)。写しの .blend を保存してから返す。"""
    sc = context.scene
    s = sc.fp_fpr
    od = out_dir(sc)
    od.mkdir(parents=True, exist_ok=True)
    src = od / "_fpr_source.blend"
    # 写しを保存(開いている場面とファイル名はそのまま。相対パスは写しの場所に合わせて直る)
    bpy.ops.wm.save_as_mainfile(filepath=str(src), copy=True, check_existing=False)
    env = dict(os.environ)
    env["FPR_HAIR"] = "1" if s.hair else "0"
    env["FPR_WORLD"] = "1" if s.world else "0"
    blender = bpy.app.binary_path
    jobs = [([blender, "-b", str(src), "-P", str(EXPORT_PY), "--", str(prefix(sc)),
              "--frames", str(sc.frame_start), str(sc.frame_end)], env, od / "export.log")]
    if s.xcloth and not s.xcloth_file:
        cmd = [blender, "-b", str(src), "-P", str(XCLOTH_PY), "--", str(xcloth_path(sc)),
               "--mode", s.xcloth_mode.lower()]
        if s.xcloth_obj is not None:
            cmd += ["--obj", s.xcloth_obj.name]
        if s.xcloth_body.strip():
            cmd += ["--body", s.xcloth_body.strip()]
        jobs.append((cmd, env, od / "xcloth.log"))
    return jobs


def mp4_job(context) -> tuple[list[str], dict, Path]:
    sc = context.scene
    s = sc.fp_fpr
    od = out_dir(sc)
    cmd = [str(EXE), str(prefix(sc).with_suffix(".fprframe")), str(od / "png" / "f")] + render_args(
        sc, ["--mp4", str(mp4_path(sc)), "--mp4-fps", str(_fps(sc)), "--mp4-kbps", str(s.mp4_kbps)])
    (od / "png").mkdir(parents=True, exist_ok=True)
    return cmd, dict(os.environ), od / "mp4.log"


def still_job(context, every: int = 0) -> tuple[list[str], dict, Path]:
    """頭のコマ(every > 0 なら every コマごと)を PNG に。"""
    sc = context.scene
    od = out_dir(sc)
    (od / "still").mkdir(parents=True, exist_ok=True)
    for old in (od / "still").glob("s_*.png"):
        old.unlink()
    cmd = [str(EXE), str(prefix(sc).with_suffix(".fprframe")), str(od / "still" / "s")] + render_args(
        sc, ["--save-every", str(every if every > 0 else 1_000_000)])
    return cmd, dict(os.environ), od / "still.log"


def still_images(scene) -> list[Path]:
    return sorted((out_dir(scene) / "still").glob("s_*.png"))


def run_blocking(jobs) -> tuple[bool, str]:
    """手順を順に回して待つ(Python から押したとき)。"""
    for cmd, env, log in jobs:
        with open(log, "w", encoding="utf-8", errors="replace") as f:
            r = subprocess.run(cmd, env=env, stdout=f, stderr=subprocess.STDOUT, **_no_window())
        if r.returncode != 0:
            return False, f"{Path(cmd[0]).name} -> {r.returncode} ({log})"
    return True, ""


# ---------------------------------------------------------------- 設定
class FP_FPRSettings(bpy.types.PropertyGroup):
    out_dir: StringProperty(
        name="FPR output folder", subtype="DIR_PATH", default="//fpr/",
        description="Folder for the FPR export, the MP4 and the check images")
    cel: BoolProperty(
        name="Cel shading", default=True,
        description="Draw FreePencil's cel colors and one-light shading under the lines (off: lines only)")
    hair: BoolProperty(
        name="Hair curves", default=True,
        description="Export hair curves as meshes (FPR_HAIR)")
    world: BoolProperty(
        name="World background", default=False,
        description="Bake the world into the background (off: white paper)")
    # 縁ライト(--rim)
    rim: BoolProperty(
        name="Rim light", default=False,
        description="2D rim light: a light band along the silhouette on the side the light comes from")
    rim_strength: FloatProperty(name="Rim strength", default=1.0, min=0.0, soft_max=2.0)
    rim_width: FloatProperty(name="Rim width (px)", default=4.0, min=0.5, soft_max=12.0)
    rim_color: FloatVectorProperty(name="Rim color", subtype="COLOR", size=3, min=0.0, max=1.0,
                                   default=(1.0, 1.0, 1.0))
    rim_side: EnumProperty(name="Rim side", default="LIGHT", items=[
        ("LIGHT", "Light side", "On the side the light comes from"),
        ("BACK", "Opposite side", "On the side away from the light")])
    rim_depth: FloatProperty(
        name="Rim depth steps", default=0.0, min=0.0, soft_max=0.1,
        description="Also put the rim on depth steps inside the silhouette (0 = silhouette only)")
    # 線画モード(--lineart)
    lineart: BoolProperty(
        name="Line art mode", default=False,
        description="Black lines on white paper: no fills, shading or rim. Dark texture edges become lines too")
    lineart_threshold: FloatProperty(
        name="Texture edges", default=0.2, min=0.0, max=1.0,
        description="How strong a texture edge (in grayscale) must be to become a line. Higher = fewer lines")
    # 布(--xcloth)
    xcloth: BoolProperty(
        name="Heavy cloth", default=False,
        description="Hang skirts, sleeves and hair as heavy cloth in FPR (coarse proxy particles, no bounce)")
    xcloth_mode: EnumProperty(name="Cloth bones", default="AUTO", items=[
        ("AUTO", "Auto", "Find skirt / hair / sleeve chains by bone names (VRoid, VRM, Mixamo, MMD)"),
        ("MMD", "MMD", "MMD physics chains (hair, braids, skirt)"),
        ("GARMENT", "Garment (kimono)", "Kimono-like garments: sleeves away from the arm bones, hem below the knees")])
    xcloth_obj: PointerProperty(
        name="Cloth mesh", type=bpy.types.Object,
        poll=lambda self, o: o.type == "MESH",
        description="Mesh that holds the cloth (empty: the largest skinned mesh)")
    xcloth_body: StringProperty(
        name="Cloth body", default="",
        description="Body mesh names the cloth must stay outside of, comma separated (optional)")
    xcloth_file: StringProperty(
        name="Cloth table", subtype="FILE_PATH", default="",
        description="Use this .fprxcloth instead of making one (optional)")
    mp4_kbps: IntProperty(name="MP4 kbps", default=16000, min=1000, soft_max=60000)

    @classmethod
    def register(cls):
        bpy.types.Scene.fp_fpr = PointerProperty(type=cls)

    @classmethod
    def unregister(cls):
        if hasattr(bpy.types.Scene, "fp_fpr"):
            del bpy.types.Scene.fp_fpr


# ---------------------------------------------------------------- ボタン
def _ready(cls, context, need_export: bool) -> bool:
    why = unavailable_reason()
    if why:
        cls.poll_message_set(_t(why))
        return False
    if need_export and not exported(context.scene):
        cls.poll_message_set(_t("Export for FPR first"))
        return False
    return True


class _FPRJob:
    """手順を背景で回す。パネルから押したときは待たずに進み(Esc で止める)、Python からは待つ。"""
    _timer = None
    _proc = None
    _jobs: list = []
    _log = None

    need_export = True

    @classmethod
    def poll(cls, context):
        return _ready(cls, context, cls.need_export)

    def jobs(self, context):            # 中身は子が決める
        raise NotImplementedError

    def done(self, context):            # 終わったときの知らせ
        pass

    def execute(self, context):
        ok, err = run_blocking(self.jobs(context))
        if not ok:
            self.report({"ERROR"}, err)
            return {"CANCELLED"}
        self.done(context)
        return {"FINISHED"}

    def invoke(self, context, event):
        self._jobs = list(self.jobs(context))
        if not self._jobs:
            return {"CANCELLED"}
        self._next()
        wm = context.window_manager
        self._timer = wm.event_timer_add(0.5, window=context.window)
        wm.modal_handler_add(self)
        context.workspace.status_text_set(_t("FPR: working... (Esc to stop)"))
        return {"RUNNING_MODAL"}

    def _next(self):
        cmd, env, log = self._jobs.pop(0)
        self._log = open(log, "w", encoding="utf-8", errors="replace")
        self._logpath = log
        self._proc = subprocess.Popen(cmd, env=env, stdout=self._log, stderr=subprocess.STDOUT,
                                      **_no_window())

    def _finish(self, context):
        context.window_manager.event_timer_remove(self._timer)
        context.workspace.status_text_set(None)
        if self._log:
            self._log.close()

    def modal(self, context, event):
        if event.type == "ESC":
            self._proc.kill()
            self._finish(context)
            self.report({"WARNING"}, _t("FPR: stopped"))
            return {"CANCELLED"}
        if event.type != "TIMER" or self._proc.poll() is None:
            return {"PASS_THROUGH"}
        rc = self._proc.returncode
        self._log.close()
        self._log = None
        if rc != 0:
            self._finish(context)
            self.report({"ERROR"}, f"FPR: {rc} ({self._logpath})")
            return {"CANCELLED"}
        if self._jobs:
            self._next()
            return {"PASS_THROUGH"}
        self._finish(context)
        self.done(context)
        return {"FINISHED"}


class FP_OT_FPR_EXPORT(_FPRJob, bpy.types.Operator):
    """Export this scene (all frames) for FPR"""
    bl_idname = "freepencil.fpr_export"
    bl_label = "Export for FPR"
    bl_description = ("Save a copy of this file and export it for FPR in a background Blender: shapes, "
                      "FreePencil colors, line settings and the motion of every frame (and the cloth table)")
    bl_options = {"REGISTER"}
    need_export = False

    # ai.py の install_hooks は execute がクラスに直に有るものだけ包む
    execute = _FPRJob.execute

    def jobs(self, context):
        return export_jobs(context)

    def done(self, context):
        self.report({"INFO"}, _t("FPR: exported to") + f" {out_dir(context.scene)}")


class FP_OT_FPR_MP4(_FPRJob, bpy.types.Operator):
    """Render all frames with FPR to an MP4"""
    bl_idname = "freepencil.fpr_mp4"
    bl_label = "Render MP4 with FPR"
    bl_description = "Render every exported frame with FPR into an H.264 MP4 (no ffmpeg needed)"
    bl_options = {"REGISTER"}

    # ai.py の install_hooks は execute がクラスに直に有るものだけ包む
    execute = _FPRJob.execute

    def jobs(self, context):
        return [mp4_job(context)]

    def done(self, context):
        self.report({"INFO"}, _t("FPR: wrote") + f" {mp4_path(context.scene)}")


class FP_OT_FPR_STILL(_FPRJob, bpy.types.Operator):
    """Render the first frame with FPR to a PNG"""
    bl_idname = "freepencil.fpr_still"
    bl_label = "FPR check image"
    bl_description = "Render the first exported frame with FPR to a PNG (to check the look)"
    bl_options = {"REGISTER"}

    every: IntProperty(name="Every N frames", default=0, min=0,
                       description="0 = first frame only, N = every N frames", options={"SKIP_SAVE"})

    # ai.py の install_hooks は execute がクラスに直に有るものだけ包む
    execute = _FPRJob.execute

    def jobs(self, context):
        return [still_job(context, self.every)]

    def done(self, context):
        ims = still_images(context.scene)
        if ims:
            # 画像エディタで見られるように読み込む(同じ名前は読み直す)
            im = bpy.data.images.get("FPR check") or bpy.data.images.load(str(ims[0]), check_existing=False)
            im.name = "FPR check"
            im.filepath = str(ims[0])
            im.reload()
        self.report({"INFO"}, _t("FPR: wrote") + f" {ims[0] if ims else out_dir(context.scene)}")


class FP_OT_FPR_PLAY(bpy.types.Operator):
    """Play the export in the FPR window"""
    bl_idname = "freepencil.fpr_play"
    bl_label = "Play in FPR"
    bl_description = ("Open the FPR window and play the export. Space: play/stop, arrows: step, "
                      "F: as fast as possible, C: free camera, P: save the frame, Esc: close")
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return _ready(cls, context, True)

    def execute(self, context):
        sc = context.scene
        od = out_dir(sc)
        (od / "view").mkdir(parents=True, exist_ok=True)
        cmd = [str(EXE), str(prefix(sc).with_suffix(".fprframe")), str(od / "view" / "v")] + render_args(
            sc, ["--view", "1", "--view-fps", str(_fps(sc))])
        # 窓は FPR のもの。待たずに戻る(Blender は止まらない)
        log = open(od / "view.log", "w", encoding="utf-8", errors="replace")
        subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=str(od))
        self.report({"INFO"}, _t("FPR: playing in its own window"))
        return {"FINISHED"}


class FP_OT_FPR_OPEN_FOLDER(bpy.types.Operator):
    """Open the FPR output folder"""
    bl_idname = "freepencil.fpr_open_folder"
    bl_label = "Open FPR folder"
    bl_options = {"REGISTER"}

    def execute(self, context):
        od = out_dir(context.scene)
        od.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.path_open(filepath=str(od))
        return {"FINISHED"}


# ---------------------------------------------------------------- パネル
class FP_PT_FPR(bpy.types.Panel):
    # FreePencil 3: 絵を出すのは FPR。STEP3 のすぐ後(STEP4 の前)に置き、最初から開いておく
    bl_label = "Finish: Export with FPR"
    bl_idname = "FREEPENCIL_PT_FPR"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "FreePencil"
    bl_parent_id = "FREEPENCIL_PT_LINE"
    bl_order = 4
    bl_options = set()

    def draw(self, context):
        layout = self.layout
        sc = context.scene
        why = unavailable_reason()
        if why:
            # ほかの OS ではボタンを出さず、理由だけ
            col = layout.column(align=True)
            col.label(text=_t(why), icon="INFO")
            col.label(text=_t("The rest of FreePencil works as usual"))
            return
        s = sc.fp_fpr
        layout.label(text=_t("The final picture is drawn by FPR"), icon="INFO")
        # 既定の幅だと欄の名前が切れるので、名前は上の行に出す
        layout.label(text=_t("FPR output folder"))
        layout.prop(s, "out_dir", text="")
        col = layout.column(align=True)
        col.scale_y = 1.3
        col.operator(FP_OT_FPR_EXPORT.bl_idname, text=_t("Export", "FPR"), icon="EXPORT")
        row = col.row(align=True)
        row.operator(FP_OT_FPR_PLAY.bl_idname, text=_t("Play", "FPR"), icon="PLAY")
        row.operator(FP_OT_FPR_MP4.bl_idname, text=_t("MP4", "FPR"), icon="FILE_MOVIE")
        row = layout.row(align=True)
        row.operator(FP_OT_FPR_STILL.bl_idname, text=_t("Check image", "FPR"), icon="IMAGE_DATA")
        row.operator(FP_OT_FPR_OPEN_FOLDER.bl_idname, text="", icon="FILE_FOLDER")
        layout.label(text=_t("Frames", "FPR") + f" {sc.frame_start}-{sc.frame_end}  "
                     + (_t("exported", "FPR") if exported(sc) else _t("not exported yet", "FPR")))

        box = layout.box()
        box.prop(s, "lineart")
        if s.lineart:
            box.prop(s, "lineart_threshold")
        else:
            box.prop(s, "cel")
            box.prop(s, "rim")
            if s.rim:
                col = box.column(align=True)
                col.prop(s, "rim_strength")
                col.prop(s, "rim_width")
                col.prop(s, "rim_color")
                col.prop(s, "rim_side")
                col.prop(s, "rim_depth")

        box = layout.box()
        box.prop(s, "xcloth")
        if s.xcloth:
            col = box.column(align=True)
            col.prop(s, "xcloth_mode")
            col.prop(s, "xcloth_obj")
            col.prop(s, "xcloth_body")
            col.prop(s, "xcloth_file")
            box.label(text=_t("Export again after changing the cloth"), icon="INFO")

        col = layout.column(align=True)
        col.prop(s, "hair")
        col.prop(s, "world")
        col.prop(s, "mp4_kbps")
