# 重心浮标、换重与分层修正

适用版本为 Blender 5.3.0 Windows x64 和动画曲线工作台 0.12.2。重心测量依赖已校准的 C94 骨架与对应蒙皮，不能只凭角色名套用。其他角色可先用[工作台接触测点](workbench.md)。扩展包不提供角色、动作或外部提姿模型。

## 在视口检查

1. 另存工作副本，保留手调姿态。暂停播放，退出 NLA 调整与独奏。重复审看时复用同一个观察窗口。工作区提供隔离桌面时，优先在隔离桌面保持窗口打开。公开扩展在现有 Blender 视口绘制，不另起桌面。
2. 选中角色骨架，按 `N` 打开「A·动画」，向下滚动找到独立的「重心与支撑」面板。点击「检测当前帧」，已知承重侧时可直接点「左脚」「右脚」「双脚」。脚靠近地面不等于已经承重。未指定支撑时允许显示未知。
3. 橙色圆标表示质心，蓝点是投影，轮廓标出支撑范围。正余量表示投影在区域内，负值表示越界。粉色菱形是趋势参考。单帧没有速度记录，点、线、腾空或接触不明时不要补造余量。
4. 用「载入检测缓存」选择下文生成的 `analysis.json`。拖动时间线，按「上一疑点」「下一疑点」看接触、滑移与交接。修改动作、槽、图层、场景时钟或相关支撑物后重新取样。旧读数、错工程或过期缓存不能作为修正依据。「清除当前读数与浮标」只清显示。
5. 查看未遮挡的线框和实际接触面，正常速度播放，再按帧检查相邻姿势和落脚前后的半帧。浮标不会往场景里添加道具，也不会替你判断表演意图。

## 从 Blender Python 检测

在已启用扩展的 Blender 中运行。以下三段共享变量，按顺序使用。第一段只读当前帧，在平地上示范。`support=None` 可替换为已确认的 `"R"`、`"L"` 或 `"LR"`。程序调用返回数据，点侧栏按钮才会显示当前帧浮标。

```python
import bpy
from importlib import import_module

enabled = [k for k in bpy.context.preferences.addons.keys()
           if k.split(".")[-1] == "animation_curves_workflow_addon"]
if len(enabled) != 1:
    raise RuntimeError("请只启用一份动画曲线工作台")
balance = import_module(enabled[0] + ".balance")
api = import_module(enabled[0] + ".balance.api")
playback = import_module(enabled[0] + ".balance.action_eval").playback
ctx = bpy.context
rig = ctx.active_object
if rig is None or rig.type != "ARMATURE":
    raise RuntimeError("请先让已校准的 C94 骨架成为活动对象")
row = balance.measure_current(ctx, support=None, rig_name=rig.name)
print(row["com_world"], row["projected_com"], row["support"]["margin_m"])
state = playback(rig, curves=False)
print(state)
```

第二段以第 1–96 帧和名为 `Floor` 的地面网格为例。核对刚才打印的播放状态，把 `base_track` 和 `base_strip` 改成现场的基础轨道与条带名。使用活动动作时将两者都设为 `None`。动作槽从实际绑定读取。不要选参考层、静音层或修正层冒充原始动作。循环、倒放或动画时间重映射需要先在副本中烘焙。指定基础绑定不会屏蔽其他正在播放的层。

```python
from pathlib import Path
import hashlib
import tempfile

base_track = "Performance Correction"
base_strip = "Performance Correction"
if base_track is None and base_strip is None:
    base = dict(action=state["action"], slot=state["slot"])
else:
    matches = [s for t in state["tracks"] if t["track"] == base_track
               for s in t["strips"] if s["name"] == base_strip]
    if len(matches) != 1:
        raise RuntimeError("请从播放状态明确选中一条基础动作")
    base = dict(track=base_track, strip=base_strip,
                action=matches[0]["action"], slot=matches[0]["slot"])
request = dict(op="balance", schema=api.SCHEMA, command="inspect",
               target=dict(rig="C94", object=rig.name, base=base),
               frames=[1, 96], intent="检查走停和转身换重", surfaces=["Floor"])
if not bpy.data.filepath or bpy.data.is_dirty:
    raise RuntimeError("请保存工作副本并重新打开，再从第一段执行")
source = Path(bpy.data.filepath).resolve(strict=True)
with source.open("rb") as f:
    checksum = hashlib.file_digest(f, "sha256").hexdigest()
job = Path(tempfile.mkdtemp(prefix="balance-", dir=source.parent))
context = api.BalanceContext(job, str(source), checksum, ())
report = api.apply(ctx, request, balance_context=context)
print(report["review"]["summary"], report["review"]["issue_spans"])
print(report["artifacts"]["analysis"])
```

以上代码在工作副本旁创建独立分析目录，需要写入权限。在已保存的副本上用外部脚本执行，避免新建内嵌文本把工程标成已改动。只需要摘要时，可在构造 `request` 后直接用 `api.apply(ctx, request)`，无需写目录。实际地面改成对应网格名。仅当世界原点水平面就是地面时才用 `surfaces=["ground"]`，若有同名对象则读取它的网格。

## 在副本中尝试可静音精修

第三段会改动**当前工作副本的内存状态**。先看过上一步的原动作和疑点，再单独执行。示例保护首尾帧，实际使用时补入不可改的接触和表演关键帧。腿部处于 FK 时先在独立动作上匹配原生 IK 并检查脚位。只通过角色原生控制器写入，禁止直接操作变形骨、传递骨和驱动机制。

```python
edit = dict(request, command="refine", protected_frames=[1, 96],
            output=dict(kind="layer", name="Balance.Walk",
                        alternative="none", bake_copy=False))
result = api.apply(ctx, edit)
print(result["status"], result["edit"]["layer"], result["verification"])
print(result["review"].get("before_summary"), result["review"]["summary"])
```

- 只有 `committed` 才代表生成了修正。检查静音还原、锁帧和选段外结果。切换新增层的静音，比较重心、足底、手部接触和节奏，检查上层手调有没有被改变。保留原动作，把满意的版本另存新文件，重新打开再从第一段取样。不要把第一次检测的缓存当作改后的结果。
- 走路时静态投影可以短暂出界。结合 `xcom`、`xmargin_m`、下一次落脚和滑移看趋势。有 `next_support` 时可分别查看 `xcom_vs_next_hull_m`（下一支撑区）和 `xcom_vs_new_foot_m`（新脚接触区）。浮标上的“对下一帧落脚区”显示合并区域的余量，不能当成新脚单独的可承重范围。坡阶上可用的 `landing_trend` 用当前及过去的速度外推到记录的着地时刻，预测与实测分列。缺历史、切镜、载荷突变或接触不明时允许缺值。
- 多点支撑使用 `contacts` 明确部位、表面、时段、模式和是否承重。例如 `dict(part="knee.L", surface="Floor", span=[24, 40], mode="kneel", bearing=True)`。手掌、膝、坐面分别用 `palm.L`、`knee.L`、`seat` 等部位配合 `brace`、`kneel`、`sit`。坐面与地面分开声明。手持物需要真实物体、质量、局部质心、携带时段和身体质量。握住被携带物体的手不能同时借它支撑身体。
- 几何接触、外推和摩擦可行区间是近似判断，不能证明真实地面反力、肌肉发力或必然恢复平衡。缺少 SciPy 时载荷估计使用 NumPy 回退。保留有意前倾、腾空和风格化停顿。

## 宿主集成边界

`production_operations.apply` 和 `balance.api.apply` 接受 `op="balance"`、`schema="animation.balance.v1"`。完整字段见 [请求校验](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.12.2/animation_curves_workflow_addon/balance/api.py)。`inspect` 只读，`refine` 生成独立修正层。`reuse` 局部修订和 `verify` 要求宿主核验之前的作业与候选文件，不能凭一个作业名构造可信记录。`compose` 的外部图像或视频输入需要由宿主提供已验证的姿态观测。公开包不附带项目命令行、外部媒体处理环境或私有作业记录。
