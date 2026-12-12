# Animation Curves Workflow 0.9.0

在 Blender 5.3.0 中选一段动作，试出合适的节奏，再把结果保留为可编辑的关键帧。0.9.0 加入 **缓动与节奏** 面板。可以让手和道具沿原来的路径一起变速，也可以只调整一条曲线、复用转折或把拍点传给灯光和表情。

**Windows x64 · Blender 5.3.0 · GPL-3.0-or-later**　[发行页](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.9.0) · [缓动操作](animation_curves_workflow_addon/README-EASING.zh-CN.md) · [配套技能](skills/blender-animation-workflow/SKILL.md) · [变更记录](CHANGELOG.md) · [第三方声明](THIRD_PARTY_NOTICES.md)

## 下载与安装

| 文件 | 用途 |
| --- | --- |
| [animation-0.9.0.zip](https://github.com/tsist/blender-animation-curves-workflow/releases/download/v0.9.0/animation-0.9.0.zip) | Blender 离线扩展，含原生内核、姿态先验权重和完整插件源码 |
| [blender-animation-workflow-skill-0.9.0.zip](https://github.com/tsist/blender-animation-curves-workflow/releases/download/v0.9.0/blender-animation-workflow-skill-0.9.0.zip) | 配套技能与八份参考文档，含缓动、拍点、五指摆姿和交接示例 |
| [SHA256SUMS](https://github.com/tsist/blender-animation-curves-workflow/releases/download/v0.9.0/SHA256SUMS) | 两份压缩包的 SHA-256 校验值 |

在 Blender 的「编辑 → 偏好设置」扩展菜单选择「从磁盘安装」，选择 `animation-0.9.0.zip` 并启用动画曲线工作台。已有同名扩展时，先备份自定义内容，避免同时启用两个版本。请使用上表的扩展包，GitHub 自动打包的整个仓库含其他目录。

配套技能按需安装。解压技能包，将 `skills/blender-animation-workflow` 文件夹复制到代理的技能目录，例如 `~/.agents/skills/` 或 `~/.codex/skills/`。两个压缩包都不包含项目命令行 `blenderctl.ps1`，侧栏可单独使用。录屏时请明确指定 FFmpeg 路径，或通过 `ANIMATION_FFMPEG`、系统 `PATH` 提供。

## 第一次试缓动

1. 给方块的 X 位置插入两个关键帧。在曲线编辑器选中它们，按 `N` 打开「A·动画 → 缓动与节奏」。也可以在三维视图侧栏快速试预设。
2. 选择「只调贝塞尔手柄」和「缓入」，点击「预览选段」。拖动强度，用「看原动作」对照。松手后查看检查结果。
3. 取消可恢复原动作。点击「确认缓动」保留源动作和可编辑结果。保存并重新打开工程后，选中物体并点击「读取所选物体的方案」继续调整。

[方块练习和可选命令行请求](skills/blender-animation-workflow/references/easing.md) · [全身摆姿与交接操作](skills/blender-animation-workflow/references/fullbody-pose.md)

## 核心能力

- **选段与路径。** 十种预设覆盖缓入缓出、快起急停、蓄力、过冲、弹簧回稳和落地弹跳。默认保留已有姿势，允许在空档补键。重建与密集动作调速需明确选择，接触和锁定点受保护。
- **接触与复用。** 对已经摆好的双人动作分别标记握持区间，检查世界轨迹与手指相对道具的变化。可以导入导出预设、指定多段转折的对应位置、按拍点保形补键，或把已有转折移到拍点。支持相机、灯光、材质、形态键数值曲线。
- **全身摆姿与脚底支撑。** 纯 C99 内核静态链接 MIT DAQP，附 NumPy 回退。全身模型采用 0.7.1 的姿态先验权重。支持人偶和控制柄两种视口模式、肩胸与骨盆联动、平脚踩实、前掌支撑和脚跟支撑。
- **五指与皮肤接触。** 支持圆柄包握、细柄勾握、拇食指捏取、点按、扶掌和薄边侧捏。手部求解用指节与实际蒙皮校准，可锁住个别手指，或在保持接触的同时调整指向。其他骨架可在侧栏校准指节。
- **持物与换手。** 记录左右手相对道具的握姿和接触区间，按帧把主导者设为左手、右手或道具。支持检查整帧与半帧的双手蒙皮相交，烘焙后可在未启用插件的 Blender 中播放。
- **姿态和曲线工具。** 支持中间过渡、夸张推姿、柔化松弛、姿态镜像、非线性动画修正层、曲线滤波、动作片段、事件与音乐卡点，以及实体视口录屏。工作流支持有项目命令行环境时通过 `blenderctl.ps1 animation production` 调用。[操作参考](skills/blender-animation-workflow/references/fullbody-pose.md)

## 仓库结构

```text
animation_curves_workflow_addon/           Blender 5.3 插件完整源码
  ├── easing*.py                           缓动、预设、轨迹检查、握持保护、烘焙与预览面板
  ├── fullbody_pose/                       全身联动摆姿、脚底接地、五指接触和道具交接
  │   ├── _native/                         C99 求解内核源码、build_native.py、预编译 win64 DLL 与 MIT DAQP
  │   └── weights/pose_prior_v1.bin        1.84 MB 轻量残差 MLP 神经姿态先验权重
  ├── _ui_kit/                             统一侧栏布局、图标与 HUD 组件
  └── review_core/                         动作发现、状态读取与只读核验核心
skills/blender-animation-workflow/         配套 AI 技能主文档与 8 份参考文档
tests/                                     缓动预设和 Blender 动作回归测试
CHANGELOG.md                               版本演进记录
LICENSE                                    GPL-3.0-or-later 完整许可文本
THIRD_PARTY_NOTICES.md                     MIT DAQP 及 CMU Mocap / CC-BY-4.0 100STYLE 训练数据归属声明
```

## 验证概况（Blender 5.3.0 Windows x64）

### 缓动与节奏

短圆筒递接样例中，调整递出与接手节奏后，保留 135 个原键并新增 87 个键。两版都在第 44–54 帧共同握持，按四分之一帧抽样测得最大腕部滑移约 0.084 毫米。插件检查已有动作的变化，不自动生成双人抓握。手部网格与筒身的距离另行测量，近景仍需核对指尖和筒沿。角色工程与素材未随包分发。

在仓库根目录运行测试。第二条命令需要 Blender 5.3.0 可执行文件在系统搜索路径中，或替换为它的完整路径。

```powershell
python -B tests/test_animation_easing_presets.py
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python tests/blender_animation_easing.py
```

### 全身与五指摆姿（0.8.0 实测）

- 平板、球面、斜板和板边样例松开鼠标后的指腹离点为 0.10–1.93 毫米。全身摆姿拖动的第一笔预览在三个板面仍可偏离 28–35 毫米，松手后实测才贴近目标。
- 在两套已校准角色上测试 39 毫米圆柄，四只手距指定接触点最远 1.11 毫米。16 毫米细柄的一个左手样例为 2.07 毫米。**5 毫米薄片侧捏只提供自动初姿，近景需要手调。** 实测皮肤穿入 2.31–2.49 毫米。
- 两段圆筒换手样例各检查 167 个整帧和半帧，均未发现手与手或手与桌面相交。三次切换主导者时道具连续。手对道具仍有局部间隙与穿入，近景也要观察腕部和逐指发力。
- 在本次两套角色的五指点按样例中，完整蒙皮刷新约 87–128 和 149–208 毫秒。一个细柄样例松手精算约 1.31 秒。安装包已在独立 Blender 配置中验证启用与运行，交接工程另起进程复查了烘焙播放结果。

## 许可与声明

本仓库插件源码、C99 求解内核、配套技能与文档按 **GPL-3.0-or-later** 分发，见 [LICENSE](LICENSE)。内嵌二次规划求解器 `DAQP` 遵循 **MIT License**；轻量神经先验权重 `pose_prior_v1.bin` 基于商用无障碍的 CMU Mocap 与 **CC-BY-4.0** 100STYLE 数据集独立训练（不包含原始动捕文件或外部角色网格）。完整归属与声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
