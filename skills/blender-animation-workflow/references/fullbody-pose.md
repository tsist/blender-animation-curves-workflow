# 全身摆姿、手部接触与道具交接（v0.8.0）

从「A·动画 → 姿态」可以拖动身体、点按或握住道具，再把一只手或两只手的握姿记录到时间线上。全身摆姿采用 0.7.1 的姿态先验权重，五指工具根据独立校准的指节与蒙皮求解。

## 一、骨架与校准

进入全身摆姿会话或调用 CLI 时，适配器自动识别以下骨架家族（按优先级匹配），并支持在 `A·动画 → 姿态 → 全身摆姿校准` 中手动指定自定义角色骨骼与 T-pose 校准：

- **C94 生产骨架**：自动识别 `躯干` / `腰椎控制器` / `胸腔控制器`（含三段叠加脊柱增益补偿）/ `颈椎控制器` / `头颅控制器` / `大臂FK` / `小臂FK` / `手掌FK` / `大腿FK` / `小腿FK` / `脚掌FK`，并识别四肢 FK-IK 开关与 IK 目标/极向骨。
- **Modular Human / Rigify / Auto-Rig Pro / CloudRig / Mixamo / BVH / VRM / MMD / 通用启发式 FK 骨架**：自动提取规范关节树、旋转模式、本地限位约束与父级跟随混合。
- 全身拖动、插键和复位会保护手指、面部及校准骨。使用独立的五指工具时，可以写入所选手的指节和掌骨。

## 二、三维视口双模式与快捷键

在姿态模式下打开侧栏 `A·动画 → 姿态`，点击 **「启动全身联动摆姿」** 进入交互会话。

| 操作 / 快捷键 | 行为说明 |
| --- | --- |
| `M` | 在**人偶模式**（直接点击拖拽角色网格表面，自动反查主导权重骨）与**控制柄模式**（显示关节球柄）之间切换 |
| 左键点选 / 左键直接拖拽 | 点选选中当前部位（金色高亮并同步激活对应 Blender 姿态骨）；按下直接拖动即可实时解算全身联动 |
| `G` / `GG` | `G` 进入视图平面移动；连按 `GG` 沿当前肢体/骨骼纵轴滑移（青色引导线） |
| `R` / `RR` | `R` 进入视图平面旋转；连按 `RR` 进入 3D 自由轨迹球旋转 |
| `L` | 注视模式（让头部或选定部位朝向光标目标点） |
| `X` / `Y` / `Z` 与 `XX` / `YY` / `ZZ` | 轴向锁定，自动遵循 Blender 当前变换坐标系（全局模式下首按锁全局轴、二按锁本地骨轴；局部模式下首按即锁本地骨轴） |
| `Shift + X / Y / Z` | 平面锁定（在全局平面、本地平面与取消之间循环） |
| 按住 `Shift` | 拖动时启用 0.22 倍精细微调灵敏度 |
| `Alt + X` 或视口右上角 X 镜像图标 | 开启/关闭左右对称摆姿，与 Blender 姿态模式 `rig.pose.use_mirror_x` 实时双向同步 |
| 按住 `Ctrl` 或勾选侧栏「表面触碰」 | 把手或脚拖到可见网格。识别到食指末节蒙皮时，松手会根据实际皮肤校正位置。蓝点记录本帧的位置，跨帧持物使用「持物与换手」。 |
| `F` / `Shift + F` / `C` | `F` 固定或释放所选部位的世界位置。`Shift + F` 锁定或解锁所选部位的变换通道。两脚落地模式分别在侧栏设置。`C` 清空本帧的位置、冻结和视线约束。 |
| `A + Alt+G / Alt+R / Alt+S` 或侧栏「一键复位全身姿态」 | 还原全身主控骨、中间膝盖/盆骨控制骨与 IK 控制器至默认静息姿态，同时恢复自动解锁的踏地状态（保留全部手指、面部与校准骨） |
| `K` / `Ctrl + Z` / 右键或 `Esc` | `K` 在当前帧写入关键帧（支持自动 FK/IK 或独立 NLA 层）；`Ctrl + Z` 会话内多步撤销；拖动中右键或 `Esc` 取消本次拖拽，空闲时退出会话 |

## 三、三种联动范围与脚底踏地规则

- **`SMART`（全身平滑联动，默认推荐）**：
  - 拖拽**手部/头部**时，先平滑驱动当前手臂或头颈，超出舒适范围后自然自上而下带动胸腔、骨盆与已踏地双腿；未触碰的另一侧手臂保持自然原姿不乱飞，且质心锚定在当前已摆姿态基准上，不会把非对称站姿强行拉偏。
  - 拖拽**脚部**时，自下而上自然带动骨盆与重心向支撑脚过渡；拖拽**小腿/大腿**时默认保持脚底踏地且骨盆更稳，便于微调膝盖朝向，只有向上提拉超过 `8 cm` 才自动解锁该脚踏地。
  - 放回脚部至地面 `2.5 cm` 内时自动恢复原先踏地模式；双脚均悬空时控手/控头自动锚定骨盆，避免角色在空中整体乱飘。
- **`LOCAL`（仅当前肢体）**：严格局部隔离（手只动单臂、头只动头颈与上半身、脚只动单腿），骨盆零漂移。
- **`FULLBODY`（全身深度先验）**：叠加可调强度（`0%–100%`）的轻量残差 MLP 神经姿态先验，适合大幅动态造型探索。

## 四、公共 CLI 自动化请求格式

在提供公共命令行的工作区中，通过 `blenderctl.ps1 animation production` 提交请求。提供 `--file`、`--expected-sha256` 和 `--manifest`，将生成的候选工程用于后续操作。

### 1. 单帧全身联动摆姿（`op: "fullbody_pose"`）

```json
{
  "op": "fullbody_pose",
  "object": "Character__Rig",
  "frame": 1,
  "write_mode": "AUTO_FK_IK",
  "use_com": true,
  "use_floor_collision": true,
  "use_self_collision": true,
  "neural_prior_strength": 0.45,
  "max_iters": 25,
  "constraints": [
    { "type": "foot_contact", "side": "L", "mode": "FLAT" },
    { "type": "foot_contact", "side": "R", "mode": "FLAT" },
    { "type": "position", "role": "hand.R", "delta": [0.06, -0.24, 0.20], "weight": 220.0 },
    { "type": "look_at", "role": "head", "target": [-0.20, -0.80, 1.35], "weight": 25.0 }
  ]
}
```

- `write_mode` 可选：`"FK"`、`"AUTO_FK_IK"`（自动检测启用的肢体 IK 并同步 IK 目标与极向骨）、`"NLA_LAYER"`（另传 `"layer_name"` 写入非破坏性 NLA 修正层）。
- 约束 `type` 支持：`foot_contact`（`FLAT` / `TOE_ROLL` / `HEEL_PIVOT`）、`position` / `anchor_position`、`rotation` / `anchor_rotation`、`look_at`、`freeze`。

### 2. 帧区间通用踩实防滑（`op: "foot_plant"`）

```json
{
  "op": "foot_plant",
  "object": "Rigify__Human",
  "sides": ["L", "R"],
  "frame_start": 4,
  "frame_end": 16,
  "mode": "FLAT",
  "blend_in": 3,
  "blend_out": 3,
  "write_mode": "AUTO_FK_IK"
}
```

- 从现有动作生成踩实动作，使用 `blend_in` 和 `blend_out` 平滑进出。回执从写键后的变形脚骨读取落点水平偏差、离地高度偏差和相对区间首帧的水平滑移。结合重开后的画面判断是否还需手调。

## 五、五指摆姿

选中角色骨架，在「A·动画 → 姿态 → 五指摆姿与表面接触」中点击「选择握法并拾取道具」。选手侧和握法，在道具表面按下左键，沿圆柄轴线或薄片边缘拖动，松手确认，按 `Esc` 撤销这一笔。可以用「锁定手指」保留已摆好的手指，再用「只调整一根手指」单独修正其他指节。其他骨架可用「校准指节」指定控制骨和变形骨。

需要在保留接触点的同时改变指向时，点击「固定指腹并调整指向」。可以从 5° 试起。超出关节活动范围时工具会恢复原姿，也可为成功的调整插入关键帧。

**5 毫米薄片侧捏需要手调。** 在本次两套校准角色的左右手上，自动初姿的皮肤穿入为 2.31–2.49 毫米。拍近景时转到能看到薄边的角度，锁住贴稳的一指，再单独移动另一指的指腹，复查夹住和松开两处的轮廓。

## 六、持物与换手

1. 在「持物与换手」选道具和角色骨架，填写预览起止帧。先给道具或主导手安排基础运动。
2. 跳到接住帧，摆好手形，选手侧并点「记录本帧握姿」。为每只手设置接住、松开和过渡帧。两手同时握住时，两段区间需要重叠。
3. 在重叠区间，将接手的一侧选为主导并点「本帧设为主导」。改抓点时点「用本帧更新握姿」，再点「重算预览」。
4. 预览或烘焙后使用「检查双手蒙皮相交」。需要交给其他动画师时，点「烘焙关键帧」生成角色和道具的普通动作，在未启用插件的 Blender 中重开检查。「恢复源动作」可返回编辑前的动作。

## 用命令行复现摆手和换手

在配有 `blenderctl.ps1` 的工作区运行 `blenderctl.ps1 discover --product animation --edition 0.8.0 --action animation.hand_pose` 查看入口。每个 JSON 文件只放一次操作。以下摆手示例取自第 12 帧的短圆筒镜头。使用其他工程时，把两个对象名以及抓点、法线、切向改为当前帧道具表面的实际值。抓点与方向使用世界坐标。

```json
{
  "op": "hand_pose",
  "object": "角色骨架",
  "prop": "交接短圆筒",
  "frame": 12,
  "side": "R",
  "mode": "WRAP",
  "point": [-0.01991858, -0.2625, 0.973],
  "normal": [-0.8660254, 0.5, 0],
  "tangent": [0, 0, 1]
}
```

`side` 取 `L` 或 `R`。六种握法依次为圆柄包握 `WRAP`、细柄勾握 `HOOK`、点按 `POINT`、扶掌 `PALM`、指腹捏取 `PINCH` 和薄片侧捏 `SIDE_PINCH`。可用 `fixed_digits` 指定需要保留的手指，例如 `["thumb"]` 保留拇指的指节姿势。摆好手腕后只改指节，可同时设 `place_wrist` 为 `false`。

道具交接的 `object` 填道具网格名。先给角色和道具安排基础动作，在接住帧把手摆好。以下各行分别是一份独立的 `prop_contact` 请求所需的字段。将字段与 `"op": "prop_contact"`、`"object": "交接短圆筒"` 放在同一个 JSON 对象中。交接使用整数帧。下面按新建交接的顺序填写。角色和道具需位于当前视图层，道具由自身动作驱动，先在工程副本中解除直接骨架父级和活动约束。已有交接的道具可从重算或检查开始。

| 操作 | 请求中的字段 |
|---|---|
| 设置角色和预览区间 | `"command": "configure", "rig": "角色骨架", "start": 1, "end": 84` |
| 读取接住帧的右手握姿 | `"command": "capture", "side": "R", "frame": 12, "start": 12, "end": 64, "blend": 6` |
| 读取起初双手托起时的左手握姿 | `"command": "capture", "side": "L", "frame": 12, "start": 12, "end": 28, "blend": 6` |
| 读取左手接回道具的握姿 | `"command": "capture", "side": "L", "frame": 47, "start": 47, "end": 79, "blend": 6` |
| 第 18 帧由右手带道具 | `"command": "driver", "frame": 18, "driver": "R"` |
| 第 57 帧换给左手 | `"command": "driver", "frame": 57, "driver": "L"` |
| 第 76 帧落桌后由道具自身的动作主导 | `"command": "driver", "frame": 76, "driver": "PROP"` |
| 重算、烘焙或恢复源动作 | `"command": "rebuild"`、`"command": "bake"` 或 `"command": "restore"` |

把摆手请求保存为 `hand.json`。在 PowerShell 中将 `$sceneFile` 指向自己的工程副本，按以下方式运行。每做完一步，下一步沿用回执中的工程路径和校验值。

```powershell
$sceneFile = (Resolve-Path './shot.blend').Path
$sourceHash = (Get-FileHash -LiteralPath $sceneFile -Algorithm SHA256).Hash.ToLowerInvariant()
$reply = & ./blenderctl.ps1 animation production --file $sceneFile --expected-sha256 $sourceHash --manifest ./hand.json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$reply.ok) { throw ($reply.error | ConvertTo-Json -Compress) }
$sceneFile = $reply.data.candidate.file
$sourceHash = $reply.data.candidate.expected_sha256
```

重算或烘焙后，用下面的完整请求检查两手。它会从道具设置的预览起止帧读取左右手蒙皮。半帧检查包含接近和撤手期间。请另外在近景中查看手与道具、手与桌面的接触。

```json
{
  "op": "prop_contact",
  "object": "交接短圆筒",
  "command": "check_hands",
  "half_frames": true
}
```
