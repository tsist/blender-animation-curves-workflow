# Animation Curves Workflow 0.7.0

面向 **Blender 5.3.0** 的动画曲线与全身联动摆姿工作台（`animation_curves_workflow_addon`）及配套 AI 技能（`blender-animation-workflow`）：内置纯 C99 差分二次规划全身联动内核（静态链接 MIT `daqp`，附纯 NumPy 透明回退）、零外部依赖轻量残差 MLP 神经姿态先验、三维视口人偶/控制柄双模式实时交互、通用三模式防滑踩实、复杂曲面指尖贴面防穿插，以及完整的姿态曲线编辑、多事件音乐卡点、动作片段复用与实体视口预览体系。

**v0.7.0 · GPL-3.0-or-later · Blender 5.3.0 (Windows x64)**。[配套技能](skills/blender-animation-workflow/SKILL.md) · [全身摆姿参考](skills/blender-animation-workflow/references/fullbody-pose.md) · [变更记录](CHANGELOG.md) · [第三方声明](THIRD_PARTY_NOTICES.md) · [v0.5.0](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.5.0) · [v0.4.4 (Blender 5.2.1 LTS)](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.4.4)

## 下载与安装

从 [Releases 页面](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.7.0) 下载发行包：

| 文件 | 用途 |
| --- | --- |
| `animation_curves_workflow_0.7.0_windows.zip` | **Blender 5.3 Windows x64 完整离线插件包**：内置预编译 C99/DAQP 原生内核（`fbik_kernel_win64.dll`）、轻量神经姿态先验权重（`pose_prior_v1.bin`，1.84 MB）与全部源码，零 PyTorch/ONNX 依赖 |
| `blender-animation-workflow-skill-0.7.0.zip` | 配套 `blender-animation-workflow` 技能主文档与 7 份专项参考手册 |
| `SHA256SUMS` | 发行包 SHA-256 校验清单 |

### 1. 安装插件
1. 若之前装过旧版 `0.5.0` 或更早版本，建议先在偏好设置中停用并卸载旧版本，避免同名模块冲突。
2. 打开 Blender 5.3.0，进入 **编辑 → 偏好设置 → 插件 / 扩展 → 从磁盘安装（Install from Disk）**，选择 `animation_curves_workflow_0.7.0_windows.zip` 安装并启用 **动画曲线工作台**。
3. 选中角色骨架进入姿态模式，在三维视口按 `N` 打开 **A·动画** 侧栏即可使用全身联动摆姿、通用防滑踩实、日常姿态补间、曲线修正与事件卡点工作流。

### 2. 安装配套技能
解压 `blender-animation-workflow-skill-0.7.0.zip`，将 `skills/blender-animation-workflow` 整个目录复制到你的 AI 代理技能目录（如 `~/.agents/skills/blender-animation-workflow` 或 `~/.codex/skills/blender-animation-workflow`），保留 `references/` 下的全部 7 份参考手册。

## v0.7.0 核心能力

- **纯 C99 + MIT DAQP 全身差分 QP-IK 与轻量神经姿态先验**：
  - 静态编译 `fbik_kernel_win64.dll`（并保留纯 NumPy 透明回退），在 2,333 骨 C94 生产角色上叠加神经先验交互求解 + 快速写回单帧仅约 **2.57 ms（~389 FPS）**。
  - 内置 `weights/pose_prior_v1.bin`（1.84 MB 残差 MLP，基于商用无障碍的 CMU Mocap 与 CC-BY-4.0 100STYLE 离线训练，纯 C99 AVX2 推理），提供 0%–100% 实时先验强度调节；删除或关闭权重时自动退回纯数值解算。
- **跨骨架自动适配与手指/面部零误伤**：
  - 自动识别 C94 生产骨架（含三段叠加脊柱增益与中间膝盖骨处理）、Modular Human / Rigify、Auto-Rig Pro、CloudRig、Mixamo / BVH、VRM / MMD 及任意自定义 FK 骨架，并支持在侧栏手动指定角色骨骼映射与 T-pose 校准。
  - 全流程保护手指、面部与校准骨不被触碰，自动检测并双向同步已开启的四肢 IK 目标骨与极向骨。
- **三维视口双模式、原生快捷键与复杂曲面指尖贴面**：
  - `M` 切换**人偶点击模式**（直接抓取角色表面反查主导权重骨）与**控制柄模式**；完整支持点选后使用 `G`（移动）、`GG`（沿骨轴滑移）、`R`（视图旋转）、`RR`（自由轨迹球）、`L`（注视）、`X/Y/Z` 与 `XX/YY/ZZ`（自动对齐当前全局/局部变换坐标系）、`Shift+X/Y/Z` 平面锁、`Shift` 精细微调、`Alt+X` 与 Blender 姿态模式 `rig.pose.use_mirror_x` 双向同步镜像、`A + Alt+G/R/S` 与侧栏一键全身复位、`F` 冻结、`Shift+F` 切脚底模式、`K` 插键与 `Ctrl+Z` 多步撤销。
  - 提供 **全身平滑联动（`SMART`）**、**仅当前肢体（`LOCAL`）**、**全身深度先验（`FULLBODY`）** 三种联动范围：头/手自上而下自然带动胸腔、骨盆与踏地双腿，脚自下而上带动骨盆与重心；零位基准对齐原生本地 `LIMIT_ROTATION` 与膝肘防反屈限位，消除深蹲屈膝串轴与多步连续摆姿跳变；按住 `Ctrl`（或启用表面贴合）可通过 Blender 原生 C BVH 实现食指指尖精准防穿插贴合复杂三维曲面。
- **通用三模式防滑踩实与日常姿态/表演工具**：
  - 支持平脚（`FLAT`）、脚尖翻滚（`TOE_ROLL`）、脚跟枢轴（`HEEL_PIVOT`）三模式踩实与自动复踏，帧区间防滑滑移误差 ≤ 1 mm；侧栏集成中间过渡（Breakdown）、夸张推姿（Push）、柔化松弛（Relax）、左右镜像粘贴、本地姿态资产与运动轨迹开关。
- **完整保留既有 5.3 生产管线**：
  - 继续支持 `correction` 非破坏性 NLA 修正层、`slot` 指定槽位编辑、`transfer` / `rotate`、`graph` 曲线滤波、`pose` / `pose_asset`、简形 FK 角色与支撑诊断、双人/四人多事件音乐卡点、动作片段复用及 1080p 原生实体视口录屏。
  - 公共 CLI（`blenderctl` `animation production`）新增 `op: "fullbody_pose"` 与 `op: "foot_plant"`，支持 `FK` / `AUTO_FK_IK` / `NLA_LAYER` 三种写回模式。

## 仓库结构

```text
animation_curves_workflow_addon/           Blender 5.3 插件完整源码
  ├── fullbody_pose/                       v0.7.0 全身联动摆姿、神经先验、脚底接地、BVH 避障与 CLI 模块
  │   ├── _native/                         C99 求解内核源码、build_native.py、预编译 win64 DLL 与 MIT DAQP
  │   └── weights/pose_prior_v1.bin        1.84 MB 轻量残差 MLP 神经姿态先验权重
  ├── _ui_kit/                             统一侧栏布局、图标与 HUD 组件
  └── review_core/                         动作发现、状态读取与只读核验核心
skills/blender-animation-workflow/         配套 AI 技能主文档与 7 份专项参考手册
CHANGELOG.md                               版本演进记录
LICENSE                                    GPL-3.0-or-later 完整许可文本
THIRD_PARTY_NOTICES.md                     MIT DAQP 及 CMU Mocap / CC-BY-4.0 100STYLE 训练数据归属声明
```

## 验证概况（Blender 5.3.0 Windows x64）

- **四类骨架全量 CLI 与独立冷重开验收（10/10）**：覆盖 C94（2,333 骨 FK/IK/NLA，严格保护 1,138 根手指与面部骨）、标准 Rigify 混合 FK/IK 与平脚/脚尖翻滚防滑踩实（最大滑移 `≤ 0.10 mm`）、Mixamo/BVH、CesiumMan 通用 FK 脚跟枢轴踩实，以及 0.5.0 既有修正层零回归。
- **神经姿态先验 A/B 对照与性能基准（7/7）**：在 C94 / Rigify / Mixamo / CesiumMan 上验证开启先验后的自然联动响应、独立冷重开一致性，以及 C94 实测 `2.57 ms/帧`。
- **交互稳定性与复杂曲面贴面验证**：通过 15 轮小腿/骨盆/手/头混合连续压力测试（`0 mm` 原地回归误差 `0.00 mm`，`小腿FK` Z 轴偏差 `0.00°`，膝盖零反屈）、10 点多步稳定性、头/手/脚上下联动与复杂曲面指尖贴面、本地坐标系旋转与原生 `A + Alt+G/R/S` 复位、以及离线 ZIP 独立隔离安装冷启动验证。

## 许可与声明

本仓库插件源码、C99 求解内核、配套技能与文档按 **GPL-3.0-or-later** 分发，见 [LICENSE](LICENSE)。内嵌二次规划求解器 `DAQP` 遵循 **MIT License**；轻量神经先验权重 `pose_prior_v1.bin` 基于商用无障碍的 CMU Mocap 与 **CC-BY-4.0** 100STYLE 数据集独立训练（不包含原始动捕文件或外部角色网格）。完整归属与声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
