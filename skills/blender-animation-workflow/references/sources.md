# 动画工作流的公开资料

本技能对应 Windows x64 的 Blender 5.3.0 与动画曲线工作台 0.12.2。扩展提供侧栏和 Blender Python 入口。仓库主分支可能继续更新，使用前先在偏好设置中核对扩展版本。

- [0.12.2 扩展与技能包](https://github.com/tsist/blender-animation-curves-workflow/releases/tag/v0.12.2)
- [重心浮标、支撑分析与修正示例](balance.md)
- [功能说明与实测范围](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.12.2/README.md)
- [缓动面板和轨迹检查](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.12.2/animation_curves_workflow_addon/README-EASING.zh-CN.md)
- [预设与曲线回归测试](https://github.com/tsist/blender-animation-curves-workflow/tree/v0.12.2/tests)
- [版本记录](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.12.2/CHANGELOG.md)
- [插件许可和第三方组件](https://github.com/tsist/blender-animation-curves-workflow/blob/v0.12.2/THIRD_PARTY_NOTICES.md)
- [可选命令行 tsist/blenderctl](https://github.com/tsist/blenderctl)
- [工作台 Python 入口、动作槽、接触与按段恢复](workbench.md)
- [快速调键、运动轨迹、空间改道与原生副本](quick-route.md)
- [全身摆姿、手部接触和道具交接](fullbody-pose.md)
- [选段缓动与命令行请求](easing.md)

## 自行复核

保留工程副本，记录起止帧、动作槽与受保护的关键姿势。调速后重新打开工程，对照原动作核对邻段、接触和脚底。拍点复用时比较插键前后的曲线值，并单独核对属性范围。
