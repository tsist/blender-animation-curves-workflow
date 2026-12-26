# 动画曲线工作台 0.12.2 · 动作槽、接触检查与按段恢复

适用于 Windows x64 的 Blender 5.3.0。先另存工作副本，暂停播放，退出非线性动画（NLA）调整模式。需要保留的手调值先记下，在副本中给相应通道插键。切帧、预览和取样都会触发重新求值。

## 从 Blender 读取当前动作

启用扩展后，在 Blender 的「脚本」工作区新建文本，运行下面的代码。示例从当前配置查找扩展，兼容不同扩展仓库的模块前缀。方块命名为 `Cube`，并让它出现在当前视图层。输出可在系统控制台查看。

```python
import bpy
from importlib import import_module

enabled = [key for key in bpy.context.preferences.addons.keys()
           if key.split(".")[-1] == "animation_curves_workflow_addon"]
if len(enabled) != 1:
    raise RuntimeError("请在偏好设置中启用且只启用一个动画曲线工作台")
api = import_module(enabled[0] + ".production_operations")

def wb(command, **fields):
    request = dict(op="workbench", command=command, **fields)
    return api.apply(bpy.context, request)

state = wb("inspect", object="Cube")
print(state["active"], state["tracks"], state["versions"], state["contacts"])
```

下文与[快速调键和空间改道](quick-route.md)中的 Python 片段共用上面的 `wb`。每次只把要试的一段加到入口代码下方。换场景时把 `Cube` 和示例中的对象、骨名换成现场名称。写操作直接修改当前进程里的工程，成功后另存新文件。`inspect` 和 `check` 不写入动作，`check` 的 `passed` 可能为 `False`。

## 只改第二次循环

1. 在非线性动画编辑器中只选活动物体的一条动作条带。先完成或取消当前缓动预览。
2. 在三维视图或曲线编辑器的「A·动画 → 缓动与节奏 → 转折、保护与烘焙」设置保护帧，点「指定条带选段缓动」。核对弹窗中的对象、轨道、条带、动作和槽。
3. 填写数据路径、分量、第几次循环、场景起止帧和预设。循环从 1 数，分量从 0 数。更换循环时同时修改起止帧。确认后检查前后循环、锁帧和过渡。

例如一个从场景第 1 帧开始、每次持续 24 帧、完整重复三次的条带，第二次循环为 25 至 49 帧。下面只改其中 27 至 47 帧的 X 位移。示例要求 X 通道在选段内有运动，轨道和条带名称以 `inspect` 为准。

```python
track = next(t for t in state["tracks"] if t["name"] == "NlaTrack")
strip = next(s for s in track["strips"] if s["name"] == "Move")
edit = wb("ease", object="Cube", track=track["name"], strip=strip["name"],
          action=strip["action"], slot=strip["slot"], cycle=2,
          start=27, end=47, locks=[37], preset="ease_in",
          channels=[{"path": "location", "index": 0}])
print(edit["version"], edit["parts"], edit["changed_motion"])
```

- `start`、`end` 和 `locks` 都用场景帧，可给小数。`slot` 用带类型前缀的标识符。省略 `track` 和 `strip` 时改活动动作。`channels` 可列多个分量，姿态骨骼的路径形如 `pose.bones["Wrist.L"].location`。
- `ease` 默认 `mode="path"`，可选 `handles`、`dense` 或 `rebuild`。反向播放以场景时间前进方向解释缓入。选段必须在单次循环内。重叠驱动、锁定或静音的轨道、回绕或停顿的时间曲线会阻止编辑。带淡变或非整次重复的条带不能安全拆分。受管修正层不能拆分，参考层不可写。
- 重复条带拆分后，再次运行 `inspect` 获取新名称。保留返回的 `version`。用 `wb("restore", object="Cube", version=edit["version"])` 恢复本次编辑，也可指定原选段内的 `start` 和 `end`，切口数值须与原动作相符。若同段有新手调，保留现状并核对差异。涉及接触标记的联动修改整组恢复。

## 先用方块测贴地

在空白工程中放一个默认边长为 2 的方块 `Cube`，位置设为 `(0, 0, 1)`，不旋转，不加动画或修改器。在原点添加边长为 6 的水平平面 `Floor`，法线朝上。以下代码取方块底面两个顶点，模拟鞋底测点。

```python
cube = bpy.data.objects["Cube"]
bottom = [v.index for v in cube.data.vertices if v.co.z < 0]
foot = dict(object="Cube", target="Floor", intent="plant", start=5, end=15,
            probes=[dict(mesh="Cube", vertex=i) for i in bottom[:2]])
report = wb("check", contacts=[foot])
print(report["passed"], report["contacts"][0]["peaks"])
```

场景单位比例为 1 时，贴地应通过。把方块的 Z 位置改为 1.003 再检查，应看到 `passed=False`，`gap_mm` 约为 3。先把方块放回原位。这个试验只验证两个测点的离地距离。

### 换成角色和道具

- `object` 填控制器对象名，骨骼另加 `bone`。`target` 是道具或地面网格。`probes` 至少提供两个不同的求值后网格顶点，建议选鞋跟和前掌，或指腹和掌面。可给测点补充 `patch`，填包含该点的三个不共线表面顶点以检查局部朝向。拓扑改变后重新选点。
- `grip` 表示握紧，`plant` 表示踩实。位置、滑移、间隙和穿入上限为 1 毫米，角度上限为 0.5°。`roll` 只选支点并给出目标局部滚动轴 `axis`，`slide` 允许沿表面滑动。检查各段 `peaks`、`worst` 和 `failed_frames`，再回放相应帧段。通过仅代表指定测点和采样时刻符合要求。
- 省略 `contacts` 时 `check` 读取已保存的工作台标记。提供测点却缺少区间时，先匹配已有标记。若还需按表面距离和运动推断，给出顶层 `start` 和 `end`。有多个候选区间时手动指定。旧握持标记用于找到时间段，仍需补充实际测点。

下面以已准备好的脚部控制器 `Foot` 和对应鞋底网格 `Sole` 为例。先把 `0`、`1` 换成真实测点，并确认第 36 至 58 帧应踩实。将接触提前，观察第 32 至 55 帧的变化。

```python
plant = dict(object="Foot", target="Floor", intent="plant", start=36, end=58,
             probes=[dict(mesh="Sole", vertex=i) for i in (0, 1)])
before = wb("check", contacts=[plant])
print(before["passed"], before["contacts"][0]["worst"])
```

核实意图后再运行写入段。保留上面的 `plant` 变量。

```python
after = wb("contact", contacts=[plant], start=1, end=73, locks=[8, 72],
           timing=[[36, 32], [58, 55]])
print(after["passed"], after["version"], after["contacts"][0]["peaks"])
```

`timing` 按顺序填「源帧、目标帧」，首尾和 `locks` 固定。`followers` 可列联动物体，或给 `object`、可选的 `bone`、`driver` 和 `weight`。权重为 0 时只跟随改时。双人递物时，对同一道具设置两个 `grip` 区间，`role` 分别为 `giver` 和 `receiver`。递出方先握，接手方握住后递出方再松手。共握期间以道具为准，核对 `authority` 和 `switches` 中的交接时刻、位置与速度差。

`contact` 和 `route` 需要可直接写入的变换通道。先检查约束、驱动、变换锁和 NLA 叠层，必要时在独立烘焙对象上继续。重开工程后再用 `wb("check")` 检查已保存的标记。

## 烘焙可编辑对象

在「缓动与节奏 → 转折、保护与烘焙」点「烘焙复杂动画副本」，或对已有动画的对象运行以下代码。

```python
baked = wb("bake", object="Cube", start=1, end=25, substeps=1,
           max_substeps=128, position_mm=0.1, angle_deg=0.02)
print(baked["objects"], baked["peak_mm"], baked["peak_deg"])
```

选填 `bones` 指定骨骼并纳入祖先，其余骨骼仍参与核验。省略或传空列表时烘焙全部。烘焙会按关键帧、条带边界和曲线极值等加密采样。世界位置误差上限为 0.1 毫米，朝向误差上限为 0.02°。`tolerance` 单独约束矩阵残差。检查 `position_peak`、`angle_peak`、`iterations` 和 `source_events`。需要独立文件时，见[后台生成原生副本](quick-route.md)。

## 可选的命令行和未打键手调

以下命令仅适用于配套的 0.11.0 旧版环境，请勿用旧清单运行 0.12.2。另装支持 0.11.0 的 [tsist/blenderctl](https://github.com/tsist/blenderctl) 和配套清单后，先用 `./blenderctl.ps1 discover --product animation --edition 0.11.0 --actions` 核对 `animation.workbench`。可沿用[方块预览的命令行步骤](easing.md)，将请求内容换为以下 JSON，查询动作绑定。

```json
{"op":"workbench","command":"inspect","object":"Cube"}
```

命令行调用 `animation production` 时显式指定 `--release 0.11.0`，每次从磁盘副本重新计算 SHA-256。写入后保留新文件，继续操作前重新检查绑定。

已配置 `animation.live` 时，按命令行项目的说明在已确认的窗口挂接会话，明确指定对象并暂停播放。用 `animation live status` 核对会话、窗口、场景、视图层、帧和对象。`capture` 与 `detach` 使用相同的 `--session-dir`、`--session-id` 和最新的 `--expected-context`。捕获后核对快照与未打键差异，在独立副本中继续。窗口状态变化时重新读取，若复杂叠层妨碍还原则保留现场，避免强制写键。
