# 全身联动摆姿与通用防滑踩实（v0.7.0）

本参考说明 `animation_curves_workflow_addon` v0.7.0 中 `fullbody_pose` 模块的视口交互快捷键、联动范围、脚底接地与复杂曲面指尖贴面机制，以及公共 CLI 自动化请求格式。

## 一、支持骨架与零误伤保护

进入全身摆姿会话或调用 CLI 时，适配器自动识别以下骨架家族（按优先级匹配），并支持在 `A·动画 → 姿态 → 全身摆姿校准` 中手动指定自定义角色骨骼与 T-pose 校准：

- **C94 生产骨架**：自动识别 `躯干` / `腰椎控制器` / `胸腔控制器`（含三段叠加脊柱增益补偿）/ `颈椎控制器` / `头颅控制器` / `大臂FK` / `小臂FK` / `手掌FK` / `大腿FK` / `小腿FK` / `脚掌FK`，并识别四肢 FK-IK 开关与 IK 目标/极向骨。
- **Modular Human / Rigify / Auto-Rig Pro / CloudRig / Mixamo / BVH / VRM / MMD / 通用启发式 FK 骨架**：自动提取规范关节树、旋转模式、本地限位约束与父级跟随混合。
- **保护边界**：所有手指骨、面部控制骨及校准骨（如 C94 `绑定零点-*` / `绑定校准-*`）均被列入只读保护集，求解、插键与复位全程零改动。

## 二、三维视口双模式与快捷键

在姿态模式下打开侧栏 `A·动画 → 姿态`，点击 **「启动全身摆姿」** 进入交互会话：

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
| 按住 `Ctrl`（或勾选侧栏「表面贴合」） | 拖动手掌/脚掌时发射射线贴合场景中的复杂三维物体表面，自动对齐食指指尖并调用 Blender 原生 C BVH 防止胸腔、头与前臂穿模 |
| `F` / `Shift + F` / `C` | `F` 冻结/解冻当前部位；`Shift + F` 循环切换双脚落地模式；`C` 清空全部冻结钉与注视目标 |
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

通过 `blenderctl.ps1 animation production`（指定 `--file`、`--expected-sha256`、`--manifest`）提交以下两类操作：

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

- 支持在既有贝塞尔或线性动作曲线上锁死单脚或双脚防滑（`FLAT` / `TOE_ROLL` / `HEEL_PIVOT`），通过 `blend_in` / `blend_out` 平滑出入，区间水平与垂直滑移误差均控制在 1 毫米以内。
