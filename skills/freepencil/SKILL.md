---
name: freepencil
description: FreePencil 3(Blender で塗り分けを作り、FPR で絵を出すアドオン)で、3D モデルから線画とセルの絵・動画を作る・直すとき。STEP0 の全自動、線の消去や追加などの手直し、FPR での書き出し・1 コマ・MP4 を AI が行うときに使う
---

# FreePencil 3 を AI が使うとき

FreePencil 3 は **Blender で塗り分け(頂点の塗り・線の直し)を作り、絵は FPR(FreePencil Render)で出す**。
Blender の F12 で撮るのは過渡期のおまけ。中身(進め方・各ボタンの使いどころ・次の一手)は**アドオンの中**にある。
版がずれないよう、ここには入口だけを書く。

1. **仕上げは FPR。** 流れは `fp.auto()` → `fp.render()`(既定で FPR で撮る)→ 直す → `fp.fpr('export')` → `fp.fpr('mp4')`。
   1 コマを確かめるのは `fp.fpr('still')`、窓で再生するのは `fp.fpr('play')`。FPR は Windows だけ。
2. Blender の Python で AI 用のボタンを押し、出てきた指示に従う:
   ```python
   import bpy, sys
   bpy.ops.freepencil.ai_guide()
   fp = next(m for n, m in sys.modules.items() if n.endswith(("freepencil3.ai", "freepencil2.ai")))
   print(fp.guide())
   ```
3. 以後は `fp.auto()` / `fp.render()` / `fp.erase_lines()` / `fp.add_lines()` / `fp.fpr()` などを使う。
   どの関数もボタン(`bpy.ops.freepencil*`)も、押した後に `[FreePencil AI]` で始まる行で
   「何が変わったか・何を見るか・次に何をするか」を出す。`fp.last()` でも読める。
4. **判断は必ず絵で行う。** `fp.render()` / `fp.fpr('still')` が返す画像(`image` と目盛り付きの `grid_image`)を開いて見る。
   線の量などの数値は補助。数値が良くても絵が破綻していれば破綻している。
5. 筆は使えないので、直す場所は `where` で言葉にする:
   `{'objects': [...]}` / `{'material': '名前の一部'}` / `{'vertex_group': '名前'}` /
   `{'rect': (x0, y0, x1, y1)}`(カメラ画面の割合、左上が 0,0、見えている面だけ)。
   rect で線を消す・薄めるときは、残したい輪郭の少し内側に置く(輪郭も一緒に薄くなる)。
   直し(erase_lines / fade_lines / line_width / texture_lines)は FPR にも届く。
   AI 生成モデルの刻印・傷・浮き彫りでの手は `fp.guide()` の 4 にある。
6. 1 手直すたびに別の名前で撮り、前後を見比べる。悪くなったら `fp.undo()`。
7. Blender の F12 で撮るのは `fp.render(engine='blender')` だけ。FPR に無い物を確かめるときに限る。
