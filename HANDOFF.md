# FreePencil 3 引き継ぎ（2026-12-04）

FreePencil2 から分かれて、FPR（FreePencil Render）中心で作り直す新しいプロジェクトの引き継ぎです。
このフォルダ（`E:/10_cowork/00_code/49_FreePencil3`）が FreePencil 3 の置き場です。まだ中身はこの文書だけです。

---

## 1. 決まったこと（ユーザーの言葉）

| 日 | ユーザーの言葉 | 意味 |
|---|---|---|
| 11/29 | 「シンプルな1ライトの陰影と輪郭線とテクスチャーベタ貼り」「Blenderがベストとは思ってない」 | 欲しい絵。Blender の絵に寄せない |
| 11/29 | 「ゲームレベルの簡易計算にすべき　精度も限界まで下げる高速化」「最終的にこの描画エンジンはゲームに使いたい」 | 1 コマ 16 ms 級。実行時に Blender 不要 |
| 11/29 | 「FreePencil2の頂点の塗りなどはBlender無しでも動かせる書き出し可能なものに」「デモも即座にでるように」 | 計算済みの値を全部書き出す。exe＋データで同じ線 |
| 12/03 | 「渋谷デモは…ほとんどレンダリングの重さを待ってるだけだった。なので、FPRを思いついて今はそれが最適解」 | FPR 中心。Blender の重さをしのぐ仕組みは取り込まない |
| 12/03 | 「FPR以前のものはFPRに最適なものだけを採用して新バージョンとして」 | 機能の表で残す・外すを決めた（§4） |
| 12/04 | 「blenderでレンダリングする事をやめる過渡期になるためblender側のナーフはあり。FPR推奨で全部塗り替えて」 | Blender の F12 の絵が悪くなるのは可。案内・既定は FPR 推奨 |
| 12/04 | 「FreePencil 3にしてdata.fpと言うバイナリファイルをエスクポートしても良い / FreePencil 2はバグ対応のみにして / Gitもノート記事も分ける」 | 別アドオン・別 git・別 note。書き出しは data.fp |
| 12/04 | FPR は別アプリ・データ作りは Blender に残す（こちらの提案に「では引き継ぎドキュメントをまとめて / プロジェクト作り直してGitHubも新しくつくる」） | 下の §2 の 3 つに分ける |

## 2. 構成（3 つに分ける）

| | 中身 | 置き場 |
|---|---|---|
| **FPR（別アプリ）** | data.fp を読んで描く・再生する・MP4 に出す。後でゲームの描画部分 | `E:/10_cowork/00_code/23_FreePencilRender`（git あり、**リモート無し**）。自分の版番号で出す |
| **FreePencil 3（Blender アドオン）** | 頂点の塗りなどの下ごしらえ・線の直し・data.fp の書き出し・FPR を呼ぶボタン | このフォルダ。新しい git・新しい GitHub |
| **data.fp の仕様** | 2 つをつなぐ約束。版番号を入れ、合わないときは案内を出す | FPR の `docs/`（今の `.fprframe` の仕様は `docs/fprframe.md`、v7） |

- データ作り（FBX/VRM/PMX/glTF の読み込み、MotionBricks の読み替え、布、カメラ、島分け・頂点の塗り）は当面 Blender。
- FPR は Blender の無い PC で exe＋data.fp だけで同じ線を出す。
- 配布は「アドオンの ZIP に FPR の exe を同梱した全部入り」を 1 つ用意する。アドオンの git には exe を入れず、ZIP を作るときに入れる。
- FreePencil2（`megamarsun/FreePencil2`）は v3.0.x のまま、**バグ対応だけ**。main に新機能を入れない。

## 3. 今ある物

### FreePencil2 側の準備ブランチ（FreePencil 3 の元）
- worktree: `E:/10_cowork/00_code/22_FreePencil/.claude/worktrees/v31-fpr-bundle-5cfa23`
- ブランチ: `claude/v31-fpr-bundle-5cfa23`（main から 6 コミット先。push していない）

| コミット | 中身 |
|---|---|
| 96398e5 | v3.1.0: FPR を同梱。パネル「FPR: 速いレンダー」（書き出す・再生・MP4・1 コマ）。**v3.1.0 は出さない** |
| 161fe12 | v4.0.0: Blender で撮る機能と FPR が読まない機能を外す（§4） |
| 3fba760 | AI の線の直し 4 つ（消す・薄く・太さ・絵の線）が FPR に届く。FPR 3bf389f（.fprframe v7） |
| 65df5a7 | 絵の線で目の縁を線にしたときの切れ端を FPR でも消す。FPR 56a4be1 |
| 8ca7518 | 見え方の監査の基準を更新（葉の隙間埋めを外した背景の場面） |
| 6aad77f | 「細かすぎる縞を薄く」のつまみを外す（STEP3 の詳細。開いたら 0 にする） |

- 作業中（12/04 13 時の時点、準備のセッションが進めている）: 「細かすぎる縞を薄く」のつまみを外す・FPR 推奨に塗り替える場所の一覧・data.fp の設計案・リポジトリを分ける手順の案。
- 報告: `dist/v3.1.0_報告/機能の表.html`、`dist/v4.0.0_報告/index.html`、`dist/v4.0.0_線の直し_報告/index.html`
- 配布一式の試作: `dist/FreePencil2_v4.0.0_配布一式/`（名前は FreePencil 3 に変わる）
- テスト: 125 本、Blender 4.2.3 / 4.3.2 / 4.5.2 / 5.2.0 / 5.3.0 で全部通る。

### FPR（`23_FreePencilRender`、master、66 コミット）
- 使い方は `README.md`。変換は Blender の `converter/fpr_export.py`（1 コマ）・`fpr_export_anim.py`（動き）。
- 主な機能: セル陰影＋縁ライト・輪郭線（色・深度・bone_color の Sobel）・強弱線・SMAA・スキニング・`--xcloth`（布）・ビューア（`--view 1`）・カット・`--mp4`・`--lineart`（線画だけ、7219bfd）。
- 最新: 56a4be1（目の縁の切れ端を消す）。未追跡: `assets/feat/`・`build_demo/`。
- リールのデモ（9:16・3 分・5 人・音楽つき）: `E:/10_cowork/00_code/22_FreePencil/.claude/worktrees/funny-edison-896904/out/reel/`（`reel_music.mp4`、`reel_lineart_music.mp4`、報告 `index.html`）。

### 歩きの読み替え（FreePencil2 のブランチ `claude/quirky-pike-e63dd7` の `retarget_terrain.py`）
MotionBricks G1 → 女の子。素で要ったもの: `--hip-roll 0 --upper-roll 0 --lean 0 --head-level 0`、`--leg-align`（脚全体の線でそろえる）、`--toe-in 1`、`--leg-align-stop 0`（57972a3）、`--arm-out 6 --palm-in 1 --fingers-close 1 --thumb-in 1`（デルタもんは 0.5、533ad54）。

## 4. 機能の表（残す・外す・直す）

- **外した:** STEP5 カメラ一括レンダー・ファイル出力のパネル・白黒の光のプレビューと影の床・アンチエイリアスのチェック・葉の隙間埋め・2 つ目の影と影の線・影の形のボタン・セルのリム（FPR の縁ライト 1 つにまとめた）
- **FPR 向けに直した:** `ai.render()` は既定で FPR。AI の線の直し 4 つを FPR が読む。
- **取り込んだ（作業ブランチ funny-edison の 109 本のうち）:** 8e11096（VRM の取り違え）、compat.order_aovs ＋ d520175（5.2 の AOV の並び）。ほかの渋谷・NY のデモ用の変更は入れない。
- **保留:** f53ab77（リムのちらつき）

## 5. 未決・残作業

> 1〜3 の案は [準備からの案.md](準備からの案.md) にある（2026-12-04、準備のセッション。まだ実行していない）。
> 先に決めること: FreePencil2 と同時に有効にするか（案 1 は「並べて入れて、有効は片方」で中核を変えない）。

1. **data.fp の設計**（案を見せてから作る）: 頂点の塗り・物ごとの値・場面の設定・コマ・テクスチャ・線の直しを 1 つのバイナリに。`.fprframe` / `.fpranim` との関係、ゲームでの読み方。
2. **リポジトリを分ける**: 準備ブランチから切り出す。名前・id を FreePencil 3 に変え、FreePencil2 と並べて入れられるように。
3. **FPR 推奨への塗り替え**: パネルの並び・既定・ボタンの説明・`ai.py` / `skills/freepencil/SKILL.md` / BUTTON_SKILLS・マニュアル・README・note。
4. **手を付けていない**: 2 倍レンダの扱い（`render_size.py`。FPR は線の太さの計算に使っている。外すなら絵で比べてから）・内側の線（FPR で読むか外すか）・STEP2 の AOV（中核。相談と前後の画像が要る）・shade_normal（顔の寄りで比べてから）。
5. **ユーザーが決めること**: 赤い髪の子の VRM（作者 rito さんの明示の許可が要る）・デルタもんのクレジット・FPR のライセンス・全身の絵で奥の目の下まぶたに残る小さな印 1 つ。
6. **GitHub**: このパソコンに `gh` が無い。新しいリポジトリ（FreePencil 3、FPR）は Web で作ってもらうか、`gh` を入れる（ダウンロードは許可が要る、ログインはユーザー）。GitHub の Web にログインできなかった時期があった（push は Git Credential Manager で通る）。
7. **出すとき**: タグ・push・GitHub Release・note の公開は、ユーザーの許可を取ってから。note は FreePencil 3 用に新しい記事。

## 6. 守る決まり

- **返事は日本語**（ボタン・転送文も）。**X には絶対にアクセスしない。**
- **検証は画像で。** 数字だけの確認は禁止。変更したらレンダして目で見て、画像をユーザーに見せる。報告は HTML で画像を大きく、クリックで原寸。
- **中核ファイルは相談なしに変えない**: `mesh_islands.py` / `vertex_color.py` / `utils.py` / `fp_core.py` / `external_resources/`（と `aov_node.py`）。変えるなら前後を画像で比べる。テストが通るのは必要条件にすぎない。
- アドオンを変えたら `python scripts/install_all.py --test`（線に関わるなら `--audit` も。基準の更新は絵を見て意図どおりのときだけ）。
- **push・タグ・Release・note は許可を取ってから。** ダウンロードも許可が要る。新しいモデルは落とさない。水着や露出の多いモデルは使わない。
- Python で書き換えるときは `newline=""`（CRLF に化けないように）。コミットの最後に `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`。
- 無駄なレンダを回さない。解像度 % を書き換えない。
- 動きは MotionBricks だけ。歩きで腰・上体・頭を左右に傾けない。読み替えは素から、要るものだけ足す。大きな値を要らない所に入れない。
- 顔の光は正面から。白目に線を出さない。布は重く垂れて跳ねない（FPR 6fe28ef の垂れ方）。
- ファイルは相対パスの Markdown リンクで出す。

## 7. 新しいプロジェクトで最初にやること

1. 準備のセッション（FreePencil2 の worktree `v31-fpr-bundle-5cfa23`）から、data.fp の設計案・リポジトリを分ける手順の案・塗り替えの一覧を受け取り、ユーザーに見せて決める。
2. GitHub に新しいリポジトリを作る（§5-6）。FPR のリポジトリにもリモートを付けるか決める。
3. 準備ブランチの中身をこのフォルダへ切り出し、名前・id・manifest を FreePencil 3 に。`install_all.py --test` を FreePencil 3 用に直して 5 版で通す。
4. FPR を data.fp を読むように直し、アリシアの 1 コマ目で `.fprframe` の絵と画素まで同じか確かめる（画像で）。
