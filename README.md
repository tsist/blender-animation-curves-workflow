# Animation Curves Workflow 0.8.0

面向 **Blender 5.3.0** 的动画曲线与全身摆姿工作台。0.8.0 加入五指摆姿、逐指调整和双手道具交接。选定道具表面和握法即可生成手形。可以编辑接住、松开和切换主导者的帧，也可以把手和道具烘焙为普通关键帧。

**v0.8.0 · GPL-3.0-or-later · Blender 5.3.0（Windows x64）**。[配套技能](skills/blender-animation-workflow/SKILL.md) · [全身摆姿、手部接触与道具交接](skills/blender-animation-workflow/references/fullbody-pose.md) · [变更记录](CHANGELOG.md) · [第三方声明](THIRD_PARTY_NOTICES.md) · [旧版发行包](https://github.com/tsist/blender-animation-curves-workflow/releases)

## 下载与安装

插件 0.8.0 对应配套技能 0.8.1。两个发行页分别提供下载和 SHA-256 校验清单。[插件发行页](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.8.0) · [技能发行页](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/skill-v0.8.1)

| 文件 | 用途 |
| --- | --- |
| `animation-0.8.0.zip` | Blender 5.3 Windows x64 离线扩展包，内置 C99/DAQP 原生内核、神经姿态先验权重与 Python 源码 |
| `blender-animation-workflow-skill-0.8.1.zip` | `blender-animation-workflow` 技能与七份参考手册，包含摆手、接触区间和交接检查的请求示例 |
| `SHA256SUMS` | 发行包 SHA-256 校验清单 |

### 1. 安装插件

1. 若此前通过旧版插件 ZIP 安装过同名插件，先在偏好设置中停用并卸载旧版。
2. 打开 Blender 5.3.0，在 **编辑 → 偏好设置** 的扩展菜单里选 **从磁盘安装（Install from Disk）**。选择 `animation-0.8.0.zip`，启用 **动画曲线工作台**。
3. 选中角色骨架，在三维视口按 `N`，打开 **A·动画 → 姿态**。进入姿态模式可启动全身联动摆姿。使用 **五指摆姿与表面接触 → 选择握法并拾取道具** 摆手，用 **持物与换手** 编辑道具接触区间和烘焙动作。

### 2. 安装配套技能

解压 `blender-animation-workflow-skill-0.8.1.zip`，将 `skills/blender-animation-workflow` 目录复制到你的 AI 代理技能目录，例如 `~/.agents/skills/` 或 `~/.codex/skills/`。

## 核心能力

- **全身摆姿与脚底支撑。** 纯 C99 内核静态链接 MIT DAQP，附 NumPy 回退。全身模型采用 0.7.1 的姿态先验权重。支持人偶和控制柄两种视口模式、肩胸与骨盆联动、平脚踩实、前掌支撑和脚跟支撑。
- **五指与皮肤接触。** 支持圆柄包握、细柄勾握、拇食指捏取、点按、扶掌和薄边侧捏。手部求解用指节与实际蒙皮校准，可锁住个别手指，或在保持接触的同时调整指向。其他骨架可在侧栏校准指节。
- **持物与换手。** 记录左右手相对道具的握姿和接触区间，按帧把主导者设为左手、右手或道具。支持检查整帧与半帧的双手蒙皮相交，烘焙后可在未启用插件的 Blender 中播放。
- **姿态和曲线工具。** 支持中间过渡、夸张推姿、柔化松弛、姿态镜像、非线性动画修正层、曲线滤波、动作片段、事件与音乐卡点，以及实体视口录屏。工作流支持有项目命令行环境时通过 `blenderctl.ps1 animation production` 调用。[操作参考](skills/blender-animation-workflow/references/fullbody-pose.md)

## 仓库结构

```text
animation_curves_workflow_addon/           Blender 5.3 插件完整源码
  ├── fullbody_pose/                       全身联动摆姿、脚底接地、五指接触和道具交接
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

- 平板、球面、斜板和板边样例松开鼠标后的指腹离点为 0.10–1.93 毫米。全身摆姿拖动的第一笔预览在三个板面仍可偏离 28–35 毫米，松手后实测才贴近目标。
- 在两套已校准角色上测试 39 毫米圆柄，四只手距指定接触点最远 1.11 毫米。16 毫米细柄的一个左手样例为 2.07 毫米。**5 毫米薄片侧捏只提供自动初姿，近景需要手调。** 实测皮肤穿入 2.31–2.49 毫米。
- 两段圆筒换手样例各检查 167 个整帧和半帧，均未发现手与手或手与桌面相交。三次切换主导者时道具连续。手对道具仍有局部间隙与穿入，近景也要观察腕部和逐指发力。
- 在本次两套角色的五指点按样例中，完整蒙皮刷新约 87–128 和 149–208 毫秒。一个细柄样例松手精算约 1.31 秒。安装包已在独立 Blender 配置中验证启用与运行，交接工程另起进程复查了烘焙播放结果。

## 许可与声明

本仓库插件源码、C99 求解内核、配套技能与文档按 **GPL-3.0-or-later** 分发，见 [LICENSE](LICENSE)。内嵌二次规划求解器 `DAQP` 遵循 **MIT License**；轻量神经先验权重 `pose_prior_v1.bin` 基于商用无障碍的 CMU Mocap 与 **CC-BY-4.0** 100STYLE 数据集独立训练（不包含原始动捕文件或外部角色网格）。完整归属与声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
