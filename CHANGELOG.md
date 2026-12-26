# Changelog

## v0.12.2 (2026-12-26)

- **重心浮标与读数。** 按真实动作槽和参与播放的图层核对缓存。读取时检查角色、来源、时钟及支撑面，防止其他版本的分析误用于当前场景。
- **连续换重。** 补入换重路径、落脚趋势、坡阶恢复、坐面与多点承重、持物和足底相对滑移分析。预测值与后续观察结果分开保留。
- **可编辑修正。** 通过原生控制器生成修正层。局部修订保留原位置通道在选段外各自的键，复核静音恢复、锁帧及邻段。全身摆姿排除 C94 内部传递骨，处理手部 IK 目标与实际掌心的偏移。
- **多目标兼容。** 轨迹采样直接接受 `targets`，导出原生副本直接接受 `objects`。单物体请求支持 `object` 或 `target.object`。
- **独立使用。** 保留公开版骨架探测和校准文件换行兼容。独立图层检查脚本可通过 BLENDER_BIN 或 PATH 定位 Blender。配套技能增加侧栏读图、生成整段分析和静音复核的 Blender Python 示例，区分独立功能与宿主集成。
- **回归。** 补充落脚预测不借用未来速度、载荷切换后停止外推、受保护帧、接触区间与分轴保键用例。

## v0.12.1 (2026-12-23)

### 修复
- 修复 `scripts/build.py` 使用 `git archive` 按 LF 换行打包 `balance/calibration.json` 后，与 `balance/sole-map.json` 内原 CRLF 字节摘要不一致导致的 `unexpected sole map or calibration` 错误。`balance/capture.py` 现兼容原始、LF 与 CRLF 三种规范化摘要，`sole-map.json` 同步更新为 LF 规范摘要，并补充 `test_calibration_sole_map_line_ending_invariance` 回归测试。

## v0.12.0 (2026-12-23)

### 新增
- 新增「A·动画 → 重心与支撑」轻量侧栏面板（`ACW_PT_balance_current`）与四个操作：`acw.balance_measure`、`acw.balance_load_analysis`、`acw.balance_jump_issue`、`acw.balance_clear`，支持当前帧检测、只读载入 `analysis.json` 缓存、疑点帧前后跳转与显式过期提示。
- 新增 `balance/` 核心求解与批处理模块（`mass`、`support`、`trend`、`contacts`、`multicontact`、`loads`、`terrain`、`flight`、`spin`、`analyze`、`batch`、`writeback`、`api`、`buoy_draw`、`c94`、`capture`、`sample`、`validate_layer`），在无 `scipy` 的 Blender 5.3 内置 Python 中自动回退纯 NumPy 两阶段单纯形求解器。
- `production_operations.apply` 新增 `op="balance"`（`animation.balance.v1`）分发，支持 `inspect`、`refine`（独立 `COMBINE` 层、受边界约束二次规划精修、`reuse` 局部修订窗外曲线精确保留）、`compose` 与 `verify`。
- 新增配套技能参考 `skills/blender-animation-workflow/references/balance.md`，并更新 `SKILL.md` 与 `agents/openai.yaml` 至 `0.12.0`。
- 新增零外部素材测试 `tests/test_balance_core.py` 与 `tests/blender_balance_ui.py`。

### 独立化与兼容性
- `balance/c94.py` 增加内置 `probe`/`skins` 回退，无外部动捕依赖即可独立加载运行。
- 保持 `0.11.0` 所有工作台、缓动、全身/五指摆姿与录屏功能不变；`recording_core.py` 不含任何本机私有路径。

## v0.11.0 (2026-12-18)

- 新增动画快速调节面板和 16 项调键工具，可配置收藏与键位。增加多目标分段取样、轨迹对照、空间路径控制柄及原生副本导出。
- 支持用场景帧、动作槽和循环定位 NLA 选段。编辑与恢复时核对原动作、锁帧、其他使用者及手调冲突。
- 检查手、道具与脚底的指定表面测点。可联动调整交接时间、目标与跟随对象。烘焙按世界位置和旋转误差自适应加密。
- 更新配套技能，加入工作台与快速调键示例。增加可重复构建扩展和技能包的脚本，以及循环隔离、调键、保形烘焙的 Blender 测试。
- 升级前保留旧工程。需交给没有工作台的环境时，在独立副本上导出所需对象的原生曲线并重新打开验收。复杂约束或不可隔离的循环需先处理上游控制器。

## v0.9.0 (2026-12-13)

适配 Windows x64 上的 Blender 5.3.0。插件与配套技能同步更新至 0.9.0。

### 缓动与节奏

- 在曲线编辑器或三维视图打开「A·动画 → 缓动与节奏」，预览十种预设，切回原动作对照。确认后保留源动作、可编辑关键帧和参数，重开遇到手调冲突时可选择基准。
- 联动通道沿原路径变速，默认保留已有姿势。可标记两名角色各自的握持区间，检查手掌、手指与道具的相对运动。另提供显式重建、密集动作调速和最终变换副本烘焙。
- 支持复用单段或多段曲线、对齐转折、复制拍点，以及相机、灯光、材质和形态键的常用数值曲线。跨工程预设可导入导出。

### 技能和使用范围

- 配套技能增加方块练习、选段与接触检查方法、拍点和烘焙请求示例。面板可直接使用。命令行示例需另有提供 `animation.easing` 的项目工作区。
- 双人接触检查依赖已摆好的动作。请另看指腹与道具的间隙。最终变换烘焙仅处理支持的物体和骨架，复杂变形、动态数据及模拟需另行处理。
- 录屏支持显式指定 FFmpeg 路径，也可以使用 `ANIMATION_FFMPEG` 或系统 `PATH`。

## v0.8.0 (2026-12-11)

这次发布包含 0.7.0 以来的身体与手部改进。全身摆姿采用 0.7.1 的姿态先验权重，五指根据独立校准的指节与实际蒙皮求解。

### 新增

- 支持圆柄包握、细柄勾握、点按、扶掌、指腹捏取和薄边侧捏。可以锁定或移动单根手指，也可固定指腹接触点后调整指向。
- 可记录每只手的道具抓点、接住帧和松开帧，并指定左手、右手或道具主导。在整帧和半帧检查双手蒙皮相交，可烘焙角色和道具的普通关键帧。
- 在 `animation production` 增加 `hand_pose` 与 `prop_contact`，支持摆手、记录接触、切换主导、重算预览、烘焙及检查双手蒙皮相交。

### 修正

- 全身摆姿的表面触碰在松手时用实际食指蒙皮校正。重新调整跨身伸手时的躯干与空闲手联动，改善另一只手的意外位移和固定腕的稳定性。
- 修正混合 FK/IK 动作的脚底支撑和姿态补间。踩实回执使用写键后的变形骨求值结果，补间按各通道的实际相邻关键帧计算。

### 已知限制

- 5 毫米薄片侧捏可生成初姿。两套已校准角色的四只手实测穿入 2.31–2.49 毫米，近景需要逐指手调。
- 全身拖动的板面触碰预览可能与松手结果相差数厘米。实际蒙皮刷新与部分复杂握法松手精算耗时受角色和场景影响。

## v0.7.0 (2026-12-10)

### Added
- **全身联动摆姿引擎（`fullbody_pose`）**：
  - 新增纯 C99 差分二次规划求解内核（静态链接 MIT `daqp`，内置 `fbik_kernel_win64.dll` 与纯 NumPy 透明回退），在 2,333 骨 C94 生产角色上交互求解与写回仅约 2.57 ms/帧。
  - 新增轻量级残差 MLP 神经姿态先验（`weights/pose_prior_v1.bin`，1.84 MB，纯 C99 AVX2 推理，零 PyTorch/ONNX 外部依赖，基于 CMU Mocap 与 CC-BY-4.0 100STYLE 离线训练），支持 0%–100% 实时强度调节。
  - 新增自动跨骨架适配（C94、Modular Human / Rigify、Auto-Rig Pro、CloudRig、Mixamo / BVH、VRM / MMD 与自定义映射 + T-pose 校准），严格保护手指、面部与校准骨。
- **三维视口双模式与原生快捷键交互**：
  - 支持 `M` 切换人偶表面点击模式与控制柄模式，支持直接拖拽以及原生点选后 `G/GG/R/RR/L`、`X/Y/Z` 与 `XX/YY/ZZ`（同步当前全局/局部变换坐标系）、`Shift+X/Y/Z` 平面锁、`Shift` 精细微调、`Alt+X` 与 `rig.pose.use_mirror_x` 双向同步对称编辑、`F`/`Shift+F`/`C`、`K` 插键、`Ctrl+Z` 撤销及 `A + Alt+G/R/S` / 侧栏一键全身复位。
  - 新增 `SMART`（默认推荐）/ `LOCAL` / `FULLBODY` 三种联动范围：支持头/手自上而下带动胸腔骨盆与踏地腿、脚自下而上带动骨盆与重心、未触碰手臂保持自然。
  - 新增按住 `Ctrl`（或侧栏表面贴合）触发的复杂三维曲面食指指尖精准贴面与 Blender 原生 C BVH 避障。
- **通用三模式防滑踩实与日常姿态工具**：
  - 新增平脚（`FLAT`）、脚尖翻滚（`TOE_ROLL`）、脚跟枢轴（`HEEL_PIVOT`）三模式脚底接地、拖小腿默认保踏地与放回地面自动复踏机制。
  - 侧栏 `A·动画 → 姿态` 直接集成 Breakdown / Push / Relax（可选骨盆跟随）、左右镜像粘贴、本地姿态资产保存/套用与运动轨迹开关；公共 CLI 新增 `op: "fullbody_pose"` 与 `op: "foot_plant"`（支持 `FK` / `AUTO_FK_IK` / `NLA_LAYER` 写回）。
- **配套技能升级**：更新 `skills/blender-animation-workflow/SKILL.md` 并新增 `references/fullbody-pose.md`。

### Fixed
- 修复屈膝/屈肘后关节基准朝向与 Blender 本地 `LIMIT_ROTATION` 错轴导致的脚底偏移，并对膝盖与手肘叠加解剖防反屈限位，消除反向过伸死点单帧跳变。
- 修复多步连续摆姿后残留脚锚参考、膝盖预弯硬阈值突变、预截断越界欧拉角回灌、双脚悬空控手带飞全身、非对称腿姿后重心把角色往单脚猛拉以及冻结手臂视口手柄漂移问题。
- 修复全选复位遗漏中间膝盖骨（`膝盖FK.L/R`）、`盆骨控制器` 与 `根骨骼` 的问题，同时严格跳过校准骨。

## v0.5.0 (2026-11-26)
- 新增 Blender 5.3 表演修正与转换（`correction` NLA 修正层、`slot`、`transfer`、`rotate`、`graph`、`pose`、`pose_asset`）与统一 `_ui_kit` 侧栏界面。

## v0.4.4 (2026-11-19)
- 适配 Blender 5.3.0 宿主环境，保持与 Blender 5.2.1 LTS 基础能力兼容。
