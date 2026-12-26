# Animation Curves Workflow 0.12.2

用 Blender 5.3.0 的视口浮标观察重心与支撑，定位换重、落脚或接触问题。通过原生控制器在独立图层修正，保留原动作，随时静音对照。也支持调键、缓动与轨迹编辑。

**Windows x64 · Blender 5.3.0 · GPL-3.0-or-later**　[重心与动态平衡](skills/blender-animation-workflow/references/balance.md) · [快速调键](skills/blender-animation-workflow/references/quick-route.md) · [动作槽与接触](skills/blender-animation-workflow/references/workbench.md) · [缓动与节奏](animation_curves_workflow_addon/README-EASING.zh-CN.md) · [配套技能](skills/blender-animation-workflow/SKILL.md) · [版本记录](CHANGELOG.md)

## 下载与安装

从 [v0.12.2 发布页](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.12.2) 下载下表对应的附件。Blender 使用扩展包，代理使用技能包。请勿直接安装 GitHub 自动生成的源码压缩包。

| 输出 | 用法 |
| --- | --- |
| `animation-0.12.2.zip` | 在 Blender「编辑 → 偏好设置」的扩展菜单选「从磁盘安装」，再启用动画曲线工作台。请先备份自定义内容，避免同时启用两份同名扩展。 |
| `blender-animation-workflow-skill-0.12.2.zip` | 解压后将 `skills/blender-animation-workflow` 复制到代理的技能目录，如 `~/.agents/skills/`。内含技能主文档、代理配置和十一份参考。 |
| `SHA256SUMS` | 比对本次生成的两个压缩包，传输后再次核验。 |

侧栏只需安装扩展。录屏需要 FFmpeg，可指定程序路径或通过 `ANIMATION_FFMPEG`、系统 `PATH` 提供。如需配合 [blenderctl](https://github.com/tsist/blenderctl)，先核对该工作区提供的扩展版本和命令。旧版清单仅适用于对应的旧扩展。

### 从源码构建

用 Git 和 Python 3.11 或更高版本构建当前提交的扩展与技能。脚本读取 Git 中的文件，忽略工作目录里的未提交改动。输出目录需要是新目录。

```powershell
git clone --branch v0.12.2 https://github.com/tsist/blender-animation-curves-workflow.git
cd blender-animation-curves-workflow
python -B scripts/build.py --output dist
Get-FileHash dist/*.zip -Algorithm SHA256
Get-Content dist/SHA256SUMS
```

## 第一次试快速调键

1. 在工作副本里给方块的 X 位置插三个键。第 1、13、25 帧分别设成 0、3、4，预览范围设为 1 到 25 帧。
2. 只选中间键，在三维视图按 `N`，打开「A·动画 → 调键与运动轨迹 → 动画快速调节」。把强度设为 0.5，点「姿势推拉」旁的勾号。
3. 第 13 帧的 X 应为 3.5。首尾仍为 0 和 4。点「恢复上一版」后复查中间键回到 3。[操作和 Python 示例](skills/blender-animation-workflow/references/quick-route.md)

## 0.12.2 在动画里检查重量转移

1. **先看当前帧。** 选中已校准的 C94 骨架，在三维视图按 `N` 打开「A·动画 → 重心与支撑」。已知承重足时点「左脚」「右脚」或「双脚」。橙色标记是全身质心，蓝点是投影。区域内余量为正，越界为负，未确认支撑时保留未知。
2. **再看连续变化。** 按[可运行的 Blender Python 示例](skills/blender-animation-workflow/references/balance.md)分析实际动作槽和播放中的图层，加载生成的 `analysis.json`。拖动时间线或跳转疑点，区分当前支撑、趋势点、下一落脚区和新脚接触。动作槽、图层或支撑物改变后重新检测。
3. **用独立层修正。** 在工作副本上保护表演关键帧，通过原生控制器调整。将新增层静音对照原动作，检查换脚前后的半帧、脚底滑移和选段外的曲线。满意后另存，重新打开再复测。

掌撑、膝撑、坐面、坡阶和持物需要按实际场景声明支撑面、承重时段或载荷。判断来自求值网格和运动学估算，单帧不推算速度。行走中短暂越界可能是有意的前冲，结合下一步和整体节奏判断。重心模块可用 Blender 自带 NumPy 运行。

本仓库提供独立扩展与配套技能。角色、动作、外部提姿模型、桌面会话宿主和项目命令行不随包分发。`inspect` 与 `refine` 可直接在 Blender Python 调用。跨作业复用、复验及外部媒体导入需要匹配的宿主记录或已核验观测，详见[使用边界](skills/blender-animation-workflow/references/balance.md#宿主集成边界)。

## 工作台调键与轨迹

- **16 项调键工具。** 默认显示补间、邻键混合、姿势推拉和时间偏移。可换位、收藏并配置快捷键。另有镜像、选择集、全局偏移和过冲。
- **只改一次循环。** 按场景帧、非线性动画条带、动作槽和循环定位。遇到无法隔离的共享数据或同段手调冲突时停止，保留原动作和版本。
- **接触与保形。** 可明确指定掌面、指腹、鞋跟和前掌的网格测点，区分握持、踩实、滚脚和主动滑动。握持和踩实按 1 毫米及 0.5° 检查，保形烘焙按世界位置 0.1 毫米及旋转 0.02° 检查。结果限于选定测点和采样时刻。
- **运动轨迹与空间改道。** 优先计算当前帧前后各 24 帧，随后补齐选段，可中途取消。在工作副本中指定绕行方向和障碍，调整控制柄后重新求值。保留可编辑工程，在后台另存原生关键帧副本并核对参与的对象和图层。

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
  ├── balance_ui.py & balance/             C94 重心浮标、多点支撑、动态平衡与 op=balance 接口
  ├── workbench*.py                        分层编辑、调键、接触、轨迹、改道和原生副本
  ├── easing*.py                           缓动、预设、轨迹检查、握持保护、烘焙与预览面板
  ├── fullbody_pose/                       全身联动摆姿、脚底接地、五指接触和道具交接
  │   ├── _native/                         C99 求解内核源码、build_native.py、预编译 win64 DLL 与 MIT DAQP
  │   └── weights/pose_prior_v1.bin        1.84 MB 轻量残差 MLP 神经姿态先验权重
  ├── _ui_kit/                             统一侧栏布局、图标与 HUD 组件
  └── review_core/                         动作发现、状态读取与只读核验核心
skills/blender-animation-workflow/         配套 AI 技能主文档与 11 份参考文档
scripts/build.py                           从 Git 提交构建扩展和技能包
tests/                                     缓动、分层、精度、调键与重心动态平衡回归测试
CHANGELOG.md                               版本演进记录
LICENSE                                    GPL-3.0-or-later 完整许可文本
THIRD_PARTY_NOTICES.md                     MIT DAQP 及 CMU Mocap / CC-BY-4.0 100STYLE 训练数据归属声明
```

## 验证概况（Blender 5.3.0 Windows x64）

### 重心与支撑

在干净配置中安装 0.12.2 两个包，按技能示例检查一段 24 fps、96 帧的走停回身。第 18 帧，外推点已经进入下一帧双脚的合并支撑区，却仍在新落脚的接触区外约 0.85 厘米。加入独立修正层后，外推点进入新脚的区域约 1.90 厘米。全段静态投影越界从 58 帧降到 50 帧，最深越界从 9.0 厘米降到 6.4 厘米。保存副本并在独立 Blender 中重新测量，结果一致。这是单段动作的观察，仍需结合落脚时机和速度判断，不能用静态越界计数判定走路成败。测试工程不随包分发。

在仓库根目录运行以下检查。第一项需要带 NumPy 的 Python，第二项使用 Blender 内置环境。测试覆盖接触区域、落脚外推、载荷求解、分层局部保键和界面注册，不需要外部角色素材。

```powershell
python -B tests/test_balance_core.py
blender --background --factory-startup --offline-mode --disable-autoexec --python-exit-code 1 --python tests/blender_balance_ui.py
```

### 工作台回归

`blender_workbench_layers.py` 使用三次循环、变化的权重和共用动作槽检查范围外运动及撤回。`blender_workbench_bake.py` 测试非米制场景中的位置与朝向上限。`blender_workbench_adjust.py` 分别用正、负强度调键，检查共用者和源动作。

```powershell
foreach ($case in 'layers', 'bake', 'adjust') {
    blender --background --factory-startup --offline-mode --disable-autoexec --python-exit-code 1 --python "tests/blender_workbench_$case.py"
    if ($LASTEXITCODE) { throw $case }
}
```

### 缓动与节奏（0.9.0 实测）

短圆筒递接样例中，调整递出与接手节奏后，保留 135 个原键并新增 87 个键。两版都在第 44–54 帧共同握持，按四分之一帧抽样测得最大腕部滑移约 0.084 毫米。插件检查已有动作的变化，不自动生成双人抓握。手部网格与筒身的距离另行测量，近景仍需核对指尖和筒沿。角色工程与素材未随包分发。

在仓库根目录运行测试。Blender 测试需要 Blender 5.3.0 可执行文件在系统搜索路径中，或替换为它的完整路径。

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
