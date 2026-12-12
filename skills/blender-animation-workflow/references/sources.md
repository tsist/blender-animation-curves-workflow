# 动画工作流的公开资料

以下资料对应 Blender 5.3.0 与动画曲线工作台 0.9.0。扩展包提供侧栏操作。使用工作区命令前先运行 `./blenderctl.ps1 discover --product animation`，核对本地提供的版本和动作。

- [插件与技能下载](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.9.0)
- [功能说明与实测范围](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.9.0/README.md)
- [缓动面板和轨迹检查](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.9.0/animation_curves_workflow_addon/README-EASING.zh-CN.md)
- [预设与曲线回归测试](https://github.com/tsist/blender-animation-curves-workflow/tree/v0.9.0/tests)
- [版本记录](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.9.0/CHANGELOG.md)
- [插件许可和第三方组件](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.9.0/THIRD_PARTY_NOTICES.md)
- [全身摆姿、手部接触和道具交接](fullbody-pose.md)
- [选段缓动与命令行请求](easing.md)

## 自行复核

保留工程副本，记录起止帧、动作槽与受保护的关键姿势。调速后重新打开工程，对照原动作核对邻段、接触和脚底。拍点复用时比较插键前后的曲线值，并单独核对属性范围。
