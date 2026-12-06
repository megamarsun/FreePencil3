FPR (FreePencil Render) — FreePencil 3 の配布 ZIP に同梱

FreePencil の頂点の塗り(mecha_color・bone_color)と線の設定を書き出して、Blender なしで
1 ライトのセル陰影 + 輪郭線 + テクスチャを GPU で速く描く別のレンダラーです。
FreePencil と同じ作者が作っています。Windows 10/11(Direct3D 12)専用です。

使い方は Blender の FreePencil パネルの「仕上げ: FPR で書き出す」から(書き出す・再生する・MP4)。

中身(FPR master 56a4be1、2026-12-04。AI の線の直し 4 つを読む .fprframe v7。絵の線で目の縁の切れ端を消す)
  fpr_render.exe        レンダラー本体(外部ライブラリなし。MP4 は Windows の Media Foundation)
  shaders/*.cso         コンパイル済みの HLSL(Windows Kits 10.0.26100 の DXC)
  data/smaa_*.bin       SMAA の表(Blender の smaa_textures.cc から。MIT、LICENSE-SMAA.txt)
  converter/*.py        Blender で .fprframe / .fpranim を書く変換器(背景の Blender で走る)
  tools/xcloth_prep.py  重く垂れる布(--xcloth)の表を作る

GitHub のリポジトリには converter と tools のコードだけを置いています。exe・shaders・data の表は
置いていないので、配布 ZIP を作るときに上の FPR の版のビルドからこのフォルダへ入れてください。

再生の窓のキー
  Space 再生・止める / ← → 1 コマ / Home 頭へ / F 最速 / C 場面のカメラ ⇔ 自由カメラ
  W A S D Q E + 右ドラッグ 自由カメラ / L 強弱線 / H 髪 / V 線 ⇔ 色 / P 今の絵を保存 / Esc 終わる
