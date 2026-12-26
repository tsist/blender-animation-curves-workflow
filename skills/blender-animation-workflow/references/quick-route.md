# 快速调键、运动轨迹和空间改道

适用于 Windows x64 的 Blender 5.3.0 和动画曲线工作台 0.12.2。界面步骤只需安装扩展。Python 示例沿用[工作台的 `wb` 入口](workbench.md)，请按项目替换对象名、骨骼名和帧号。

## 用三个键试姿势推拉

1. 新建一个场景，把方块命名为 `Cube`。第 1、13、25 帧的 X 位置依次设为 0、3、4，分别插键。设预览范围为 1 至 25 帧，停在第 13 帧。保存工作副本。
2. 在曲线编辑器取消所有选择，再只选 X 位置的中间键。回到三维视图，按 `N` 打开「A·动画 → 调键与运动轨迹 → 动画快速调节」。关闭「使用选择集」，清空锁帧。
3. 点「姿势推拉」后横移鼠标。按住 `Shift` 微调，左键或回车确认，右键或 `Esc` 取消。先试取消，确认 X 仍为 3。再把「强度 / 帧」设为 0.5，点工具右边的勾号一次应用。
4. 首尾两键的直线在第 13 帧经过 X = 2。原来偏离 1，推拉后偏离 1.5，因此 X 应为 3.5。复核首尾仍为 0 和 4。点「恢复上一版」回到原动作。

也可在原工作副本上直接运行以下代码。`frames` 指定每条通道要改的键，省略或给空列表时会处理范围内全部内部键。

```python
edit = wb("adjust", object="Cube", start=1, end=25,
          tool="push_pull", amount=0.5,
          channels=[dict(path="location", index=0, frames=[13])])
print(edit["version"], edit["channels"])
```

浮动面板编辑活动动作，优先取预览范围，否则取场景范围。普通选键模式在该范围内取目标通道的共同键区间，优先使用已选键，其次用已选通道，均未选时可能处理多个变换通道。要限定 NLA 条带时，给 `adjust` 传入与 [`ease`](workbench.md) 相同的 `track`、`strip`、`cycle`、`action` 和 `slot`。

## 16 项调键工具

首尾和 `locks` 划分出多个子段。通常 `amount` 为 −1 至 1，开启 `overshoot=True` 后可到 ±4，`rebound` 为 0 至 1。时间工具以场景帧计，全局偏移以对应分量的单位计。时间偏移不能越过锁帧、撞上邻键或造成倒序。

| 面板工具 | `tool` | 效果 |
|---|---|---|
| 补间 | `tween` | −1、0、1 分别取子段左端值、两端均值、右端值 |
| 邻键混合 | `blend_neighbor` | 负向靠近上一键，正向靠近下一键 |
| 连接邻键 | `bridge` | 靠近两端之间对应时刻的直线值，负向远离 |
| 缓动混合 | `ease_blend` | 正向混入加速，负向混入减速 |
| 向默认值混合 | `blend_default` | 正向靠近默认分量，通道可给 `default` |
| 向外推混合 | `blend_offset` | 负向远离上一键，正向远离下一键 |
| 左端缩放、右端缩放 | `scale_left`、`scale_right` | 以对应端点值为基准，按 `1 + amount` 缩放 |
| 平均缩放、默认缩放 | `scale_average`、`scale_default` | 以子段键值均值或默认值为基准缩放 |
| 姿势推拉 | `push_pull` | 放大或缩小相对两端连线的偏差 |
| 时间偏移 | `time_offset` | 将指定内部键移动给定帧数 |
| 依次错帧 | `stagger` | 首通道不动，按列表顺序逐通道增加帧差 |
| 波形噪声 | `noise` | 叠加扰动，可指定 `amplitude`、`period`、`seed` |
| 平滑锐化 | `smooth_sharpen` | 正向靠近相邻两键的线性插值，负向强化起伏 |
| 简化与烘焙 | `simplify_bake` | 正向移除误差内的冗余键，负向按整数场景帧补键，并复核世界变换 |

### 选择集、镜像与全局偏移

在「选择集与镜像」保存骨骼和通道，下次激活同一对象后点「选中」。在「收藏与键位」可换四个常用工具，当前会话的快捷键默认未绑定。

```python
wb("selection", operation="save", name="左腕", object="Rig", bones=["Wrist.L"],
   channels=[dict(path='pose.bones["Wrist.L"].location', index=0)])
print(wb("selection", operation="list")["selections"])
```

「镜像到对侧」`mirror` 要求左右骨名能配对，局部轴对称，两侧都有可写的目标曲线。确认后可用 `wb("adjust", object="Rig", selection="左腕", tool="mirror", start=1, end=25, amount=1)`。镜像翻转位置 X 以及欧拉或四元数旋转的 Y、Z。整段满量且无回弹时连同手柄镜像，目标锁点保留原值。

「全局偏移」`global_offset` 对指定分量增加 `amount × factor`，每条通道的 `factor` 默认为 1。覆盖同名选择集需明确给 `replace=True`，`operation="remove"` 只移除选择集记录。

## 对照原版轨迹

暂停播放，多选骨骼或物体，点「所选轨迹」。工具先取当前帧前后各 24 帧，再补其余帧。蓝色是原版，绿色是当前版，黄色是接触，红色是超差。原版可指定同场景中的另一对象，也可沿用改道前的轨迹。点「取消 / 清除」停止显示。

```python
trail = wb("trail", frame=13, start=1, end=25, targets=[dict(object="Cube")])
print(trail["order"], trail["points"][0]["samples"][12])
```

起止帧和当前帧都用整数，当前帧须在范围内。`samples` 按帧号排序，位置用场景单位。给目标加 `original` 后可读 `delta_mm`，另可用 `limit_mm` 标红超差。后台进程还能按 `version` 对比旧动作。轨迹显示整数帧。检查帧间滑移时，另用 [`check` 测实际表面](workbench.md)。

## 让道具绕过障碍

1. 在独立副本上选活动道具或控制骨骼。若有握持或支撑，用 `check` 核对已有测点。处理滑移时先用 `contact` 联动修正，保留接触标记和锁帧。
2. 在「调键与运动轨迹」选障碍网格、方向、净距和偏移，点「空间改道」。保留可编辑版。移动球形空物体后选控制柄或主对象，点「按柄重算」。重算以原路径为基准。同段原生键已被手调时先核对差异。
3. 复查轨迹、最小净距和锁帧。需要明确限定多个测距网格时，可在未改道的副本上用下例。`Parcel` 是有位移动画的道具网格，`Gate` 是障碍网格，二者都在当前视图层。第 1、10、63、73 帧须已有足够净距。

```python
route = wb("route", object="Parcel", start=1, end=73, locks=[10, 63],
           obstacles=["Gate"], meshes=["Parcel"], direction=[0, 0, 1],
           offset_mm=128, clearance_mm=20)
print(route["handles"], route["minimum"], route["mesh_minima"])
```

`direction` 是世界方向。有障碍时按所需抬升量和 `offset_mm` 中较大的值避让。也可给 `controls=[{"frame": 36, "offset_mm": [0, 0, 180]}]`，表示第 36 帧沿世界 Z 正向相对原位抬高 180 毫米。移动控制柄后调用 `route = wb("recompute", object="Parcel")`，保存重算后的版本号。撤回整次改道用 `wb("restore", object="Parcel", version=route["version"])`。

`meshes` 填实际测距的网格对象名，关联的握持测点网格会加入全程检查。空物体或骨骼没有可推断的网格时需手动补齐。查看 `meshes`、`clearance_samples`、`contact_check`、`locks` 和 `switches`。净距按求值后的网格自适应取样，范围限于参与网格和采样时刻。未指定障碍时只改变路径，不测障碍净距。

## 后台生成原生副本

`native` 仅接受已保存的工程和独立后台进程。先保留可继续调节的文件。将[工作台入口](workbench.md)中从 `import bpy` 到 `return api.apply(...)` 的定义与下段代码依次放入独立脚本 `export_native.py`。不要复制 `Cube` 的检查语句。将 `objects` 换成需要转换的全部对象名。

```python
from pathlib import Path

source = Path(bpy.data.filepath)
if not bpy.app.background or not source.is_file():
    raise RuntimeError("请在独立后台进程中打开已保存的工作副本")
output = source.with_name(source.stem + "-native.blend")
if output.exists():
    raise FileExistsError(output)
result = wb("native", objects=["Parcel"], start=1, end=73, include_muted=False)
if not result["passed"]:
    raise RuntimeError("原生动作复核未通过")
print(result["included"], result["excluded"], result["peak_mm"], result["peak_deg"])
if "FINISHED" not in bpy.ops.wm.save_as_mainfile(filepath=str(output), copy=True):
    raise RuntimeError("未能保存原生副本")
```

在工程和脚本所在目录运行下列命令。使用已启用扩展的 Blender 5.3.0 配置，若系统找不到 `blender`，改用可执行文件的完整路径。示例输入 `parcel.blend`，另存 `parcel-native.blend`。

```powershell
blender --background --disable-autoexec ./parcel.blend --python-exit-code 1 --python ./export_native.py
```

简单原生曲线可直接复制，复杂合成按求值结果烘焙。默认保留可见合成，检查未参与的轨道是否因静音、独奏、权重为零或超出范围被排除。`include_muted=True` 会启用 NLA、取消独奏和静音，需要对照时从可编辑版另开进程并使用新输出名。原生副本隐藏控制柄，移除工作台版本历史与改道配方。请在未启用插件的独立 Blender 中重新打开，回放首尾、交接和绕行段，并复核参与网格的实际间距。
