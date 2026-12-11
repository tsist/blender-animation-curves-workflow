# Third-Party Notices (`fullbody_pose`)

This subpackage bundles permissive open-source solver code and independently trained lightweight neural pose prior weights (`weights/pose_prior_v1.bin`).

## 1. DAQP (Dual Active-Set Quadratic Programming Solver)
- **Upstream Repository**: https://github.com/darnstrom/daqp
- **Pinned Commit**: `f38fb91454c0d729efa0aa85d67bd004ed7f32a2`
- **License**: MIT License
- **Copyright**: Copyright (c) 2022 Daniel Arnström
- **Vendored Path**: `_native/vendor/daqp/` (full license text preserved in `_native/vendor/daqp/LICENSE`)
- **Usage**: Statically compiled with `fbik_kernel.c` into the local native shared library (`fbik_kernel_win64.dll` etc.) to solve bounded and soft-constrained differential quadratic programs for whole-body inverse kinematics.

## 2. Training Data Attribution for `weights/pose_prior_v1.bin`
The compact residual MLP weights (`weights/pose_prior_v1.bin`, FBP1 format) were trained from scratch on two commercially permissible human motion capture datasets (no raw motion capture files or non-commercial character meshes are redistributed in this addon):

In 0.7.1 these weights were fine-tuned on pairs of frames from the original training clips. The model retains the FBP1 layout and predicts the change from an existing pose under sparse positional controls. The supervised targets for unobserved joints come from the motion capture data listed below.

### 2.1 100STYLE Motion Capture Dataset
- **Authors**: Ian Mason, Sebastian Starke, and Taku Komura (*"Real-Time Style Modelling of Human Locomotion via Feature-Wise Transformations and Local Motion Phases"*, PACMCGIT 2022, DOI: `10.1145/3522618`)
- **Retargeted BVH Distribution**: Daniel Holden (`orangeduck/100style-retarget`, BVH skeletal motion archive only; excluded `Geno.fbx` mesh)
- **License**: Creative Commons Attribution 4.0 International (**CC-BY-4.0**, https://creativecommons.org/licenses/by/4.0/)

### 2.2 Carnegie Mellon University Motion Capture Database (CMU Mocap)
- **Source**: Carnegie Mellon University Graphics Lab Motion Capture Database (BVH mirror: `una-dinosauria/cmu-mocap`)
- **Notice**: The data used in training was obtained from `mocap.cs.cmu.edu`. The database was created with funding from NSF EIA-0196217. Free for all uses (including commercial use) with acknowledgment.
