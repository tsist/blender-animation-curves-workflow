# 选段缓动、拍点与独立副本

适用于 Windows x64 的 Blender 5.3.0 和动画曲线工作台 0.12.2。[查看面板与参数说明](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.12.2/animation_curves_workflow_addon/README-EASING.zh-CN.md)。需要单独修改 NLA 条带、检查实际表面接触或按版本恢复时，见[动画工作台](workbench.md)。

## 用一个方块试缓入

1. 在新工程中把方块命名为 `Cube`。在第 8 帧把 X 位置设为 0，在第 48 帧设为 4，分别插入位置关键帧。先设为线性插值，另存工作副本。
2. 在曲线编辑器只选 X 位置的两个键。在「A·动画 → 缓动与节奏」选择「只调贝塞尔手柄」和「缓入」，点击「预览选段」。
3. 观察第 28 帧的方块。原动作的 X 位置应为 2，缓入后应小于 2。切换「看原动作」检查差别。切回预览，点「确认缓动」并另存新文件。重新打开，检查第 8 和 48 帧的数值保持不变。
4. 递接道具时，先摆好两人的动作并分别标记握持区间。让递出方与道具一起变速，单独调整接手方靠近的节奏，复核共同握持和松手时的指腹、掌面与道具。

握持检查会核对新增偏差和修改后仍存在的绝对滑移，位移上限为 1 毫米，角度上限为 0.5°。原动作已经滑手时，按实际测点检查再修正。烘焙副本的世界位置和朝向误差上限分别为 0.1 毫米和 0.02°。

## 在 Blender 中预览后恢复原动作

打开未改动的线性方块副本，使用[工作台 Python 入口](workbench.md)中的 `api` 和 `bpy`。这段代码在第 28 帧读取预览值，随后取消预览并返回原帧。

```python
scene = bpy.context.scene
frame, sub = scene.frame_current, scene.frame_subframe
def easing(command, **fields):
    return api.apply(bpy.context, dict(op="easing", command=command, **fields))

if easing("status")["active"]:
    raise RuntimeError("请先确认或取消已有预览")
try:
    easing("preview", mode="handles", preset="ease_in",
           channels=[dict(object="Cube", path="location", index=0, frames=[8, 48])])
    scene.frame_set(28)
    print(bpy.data.objects["Cube"].location.x)
finally:
    easing("cancel")
    scene.frame_set(frame, subframe=sub)
```

## 可选的项目命令行

以下命令仅适用于配套的 0.11.0 旧版环境。0.12.2 请使用上面的侧栏或 Python 入口。旧版需另装支持动画工作台 0.11.0 的 [tsist/blenderctl](https://github.com/tsist/blenderctl) 和配套清单。在工作区根目录执行 `./blenderctl.ps1 discover --product animation --edition 0.11.0 --actions`，核对 `animation.easing` 可用。将线性方块副本保存为该目录中的 `cube.blend`。下例假定系统能找到 Blender 5.3.0，若有多个版本，请把 `$blender` 指向对应的可执行文件。

```powershell
$root = (Get-Location).Path
$ctl = Join-Path $root 'blenderctl.ps1'
$blender = (Get-Command blender -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$example = $root
$source = Join-Path $example 'cube.blend'
$sha = (Get-FileHash -LiteralPath $source).Hash.ToLowerInvariant()
$request = Join-Path $example ('preview-' + [guid]::NewGuid().ToString('N') + '.json')
@{
    op = 'easing'
    command = 'preview'
    mode = 'handles'
    preset = 'ease_in'
    channels = @(@{object='Cube';path='location';index=0;frames=@(8,48)})
} | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $request -Encoding utf8
& $ctl --blender $blender --timeout 300 animation production --release 0.11.0 --file $source --expected-sha256 $sha --manifest $request
```

将 `command` 改为 `apply` 后再生成请求，按回执找到独立工程和检查报告。保留源工程。用新进程打开结果，核对动作、实际槽、手调和相邻段。界面未确认的临时预览不能跨进程继续。

| 字段 | 填写方式 |
|---|---|
| `command` | `preview` 临时切到预览动作，`capture`、`capture_timing`、`status` 只读。`apply` 应用。`batch` 以 `requests` 顺序应用多组明确选段，有一组失败就回退整批。独立组需要另行预览确认。`reopen` 默认读取最近方案，可按 `object` 选择，冲突时显式用 `basis=source` 或 `basis=current`。`bake` 用 `object,start,end` 和可选的 `bones,substeps,tolerance` 烘焙最终变换。 |
| `channels` | 每条给出 `object,path,index`。可指定 `owner_type` 为 `OBJECT`、`CAMERA`、`LIGHT`、`MATERIAL`、`MATERIAL_NODETREE` 或 `KEY`。相机和灯光填数据块名，材质节点树填所属材质名，形态键填键数据块名。可附 `action,slot` 限定源。共享属性先单独复制。 |
| 选段 | 在通道内给 `frames`，或统一给顶层 `start,end`。前者以相邻选择为准。重建和密集模式取所选首尾。保护帧写在 `locks`。接触用 `contacts` 列表，每项含 `object,bone,prop,start,end`，已有单人握持记录自动合并。 |
| `mode` | `path` 联动变速，`handles` 改内侧手柄，`add` 补动作，`rebuild` 重建，`dense` 重排密集采样，`stamp` 保形补键，`retime` 移动转折。末两项用 `timing` 传严格递增的帧列表。 |
| `preset` | `linear, ease_in, ease_out, ease_in_out, quick_stop, anticipate, overshoot, anticipate_overshoot, spring, bounce`，也可填 `capture` 返回的 `shape`。需要越界动作时改用 `add` 并显式设置 `allow_overshoot=true`。 |
| `options` | `strength`、`reverse`、`amplitude`、`duration`、`count`、`start`、`end`。后两项是手柄宽度比例，顶层同名字段才表示选段帧号。`mapping` 填在顶层，例 `[[1,10]]` 将预设第二个点对应到第 10 帧。面板从 1 数，命令行索引从 0 数。 |


命令行预览在作业结束时恢复。直接在 Blender 中使用面板时，临时预览会持续到确认、取消或保存前。确认后有手调冲突时，先请动画师确定采用原版或当前版。
