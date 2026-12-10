# Changelog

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
