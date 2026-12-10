/* SPDX-License-Identifier: GPL-3.0-or-later */
/*
 * Native C99 Whole-Body Differential QP-IK Kernel (Pink-style multi-task SQP)
 * statically linked against MIT-licensed DAQP (darnstrom/daqp).
 *
 * Supports:
 *   - Topology-agnostic articulated trees (humanoid, C94, Rigify, generic FK, quadruped)
 *   - Free-floating 6-DOF root (position + quaternion exponential map, gimbal-free)
 *   - Analytical spatial Jacobians for XYZ Euler joints (1..3 active axes)
 *   - Multi-task L3 objectives: Frame (Pos/Rot/6D), LookAt (roll-free 2D), CoM balance,
 *     nullspace posture regularization + M2 neural prior blending slot, stiffness damping
 *   - Three-tier L1 > L2 > L3 constraints via DAQP hard bounds + per-row soft weights:
 *       L1 Hard wall: anatomical joint limits + floor half-space barriers (auto emergency soft fallback)
 *       L2 High-weight soft constraints: frozen DOFs, spatial/foot anchors, body capsule CBF self-collision
 *       L3 Weighted tasks: active drag > pinned targets > CoM > posture/prior
 *   - Built-in C99 ProtoRes-style residual MLP forward pass reserved for M2 (v0.7.0)
 */

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "api.h"

#ifdef _WIN32
#define FBIK_EXPORT __declspec(dllexport)
#else
#define FBIK_EXPORT __attribute__((visibility("default")))
#endif

#define FBIK_ABI_VERSION 1
#define FBIK_EPS 1e-12
#define FBIK_PI 3.14159265358979323846

enum {
    FBIK_JOINT_FREE_6DOF = 0,
    FBIK_JOINT_EULER_XYZ = 1
};

enum {
    FBIK_TASK_POS_L3 = 0,
    FBIK_TASK_ROT_L3 = 1,
    FBIK_TASK_FRAME6D_L3 = 2,
    FBIK_TASK_LOOKAT_L3 = 3,
    FBIK_TASK_POS_L2_ANCHOR = 4,
    FBIK_TASK_ROT_L2_ANCHOR = 5,
    FBIK_TASK_FRAME6D_L2_ANCHOR = 6
};

static inline double huber_val(double d, double delta) {
    return (d <= delta) ? (0.5 * d * d) : (delta * (d - 0.5 * delta));
}

/* ---------------- Vector / Quaternion / SO(3) math helpers ---------------- */

static inline double clamp_d(double v, double lo, double hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline void v3_sub(const double a[3], const double b[3], double out[3]) {
    out[0] = a[0] - b[0];
    out[1] = a[1] - b[1];
    out[2] = a[2] - b[2];
}

static inline void v3_cross(const double a[3], const double b[3], double out[3]) {
    out[0] = a[1] * b[2] - a[2] * b[1];
    out[1] = a[2] * b[0] - a[0] * b[2];
    out[2] = a[0] * b[1] - a[1] * b[0];
}

static inline double v3_dot(const double a[3], const double b[3]) {
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
}

static inline double v3_norm(const double a[3]) {
    return sqrt(v3_dot(a, a));
}

static inline void v3_clamp_norm(double v[3], double max_len) {
    double n = v3_norm(v);
    if (n > max_len && n > FBIK_EPS) {
        double s = max_len / n;
        v[0] *= s;
        v[1] *= s;
        v[2] *= s;
    }
}

static inline void quat_normalize(double q[4]) {
    double n = sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3]);
    if (n > FBIK_EPS) {
        double inv = 1.0 / n;
        q[0] *= inv;
        q[1] *= inv;
        q[2] *= inv;
        q[3] *= inv;
    } else {
        q[0] = 1.0;
        q[1] = q[2] = q[3] = 0.0;
    }
}

static inline void quat_mul(const double a[4], const double b[4], double out[4]) {
    double w = a[0] * b[0] - a[1] * b[1] - a[2] * b[2] - a[3] * b[3];
    double x = a[0] * b[1] + a[1] * b[0] + a[2] * b[3] - a[3] * b[2];
    double y = a[0] * b[2] - a[1] * b[3] + a[2] * b[0] + a[3] * b[1];
    double z = a[0] * b[3] + a[1] * b[2] - a[2] * b[1] + a[3] * b[0];
    out[0] = w;
    out[1] = x;
    out[2] = y;
    out[3] = z;
}

static inline void quat_exp(const double w[3], double out[4]) {
    double ang = v3_norm(w);
    double half = 0.5 * ang;
    double s = (ang > 1e-8) ? (sin(half) / ang) : (0.5 - ang * ang / 48.0);
    out[0] = cos(half);
    out[1] = w[0] * s;
    out[2] = w[1] * s;
    out[3] = w[2] * s;
    quat_normalize(out);
}

static inline void quat_to_mat3(const double q[4], double R[9]) {
    double w = q[0], x = q[1], y = q[2], z = q[3];
    double xx = x * x, yy = y * y, zz = z * z;
    double xy = x * y, xz = x * z, yz = y * z;
    double wx = w * x, wy = w * y, wz = w * z;
    R[0] = 1.0 - 2.0 * (yy + zz);
    R[1] = 2.0 * (xy - wz);
    R[2] = 2.0 * (xz + wy);
    R[3] = 2.0 * (xy + wz);
    R[4] = 1.0 - 2.0 * (xx + zz);
    R[5] = 2.0 * (yz - wx);
    R[6] = 2.0 * (xz - wy);
    R[7] = 2.0 * (yz + wx);
    R[8] = 1.0 - 2.0 * (xx + yy);
}

static inline void mat3_to_quat(const double R[9], double q[4]) {
    double tr = R[0] + R[4] + R[8];
    if (tr > 0.0) {
        double s = sqrt(tr + 1.0) * 2.0;
        q[0] = 0.25 * s;
        q[1] = (R[7] - R[5]) / s;
        q[2] = (R[2] - R[6]) / s;
        q[3] = (R[3] - R[1]) / s;
    } else if (R[0] > R[4] && R[0] > R[8]) {
        double s = sqrt(1.0 + R[0] - R[4] - R[8]) * 2.0;
        q[0] = (R[7] - R[5]) / s;
        q[1] = 0.25 * s;
        q[2] = (R[1] + R[3]) / s;
        q[3] = (R[2] + R[6]) / s;
    } else if (R[4] > R[8]) {
        double s = sqrt(1.0 + R[4] - R[0] - R[8]) * 2.0;
        q[0] = (R[2] - R[6]) / s;
        q[1] = (R[1] + R[3]) / s;
        q[2] = 0.25 * s;
        q[3] = (R[5] + R[7]) / s;
    } else {
        double s = sqrt(1.0 + R[8] - R[0] - R[4]) * 2.0;
        q[0] = (R[3] - R[1]) / s;
        q[1] = (R[2] + R[6]) / s;
        q[2] = (R[5] + R[7]) / s;
        q[3] = 0.25 * s;
    }
    quat_normalize(q);
}

static inline void mat3_mul(const double A[9], const double B[9], double C[9]) {
    for (int r = 0; r < 3; ++r) {
        const double a0 = A[r * 3 + 0], a1 = A[r * 3 + 1], a2 = A[r * 3 + 2];
        C[r * 3 + 0] = a0 * B[0] + a1 * B[3] + a2 * B[6];
        C[r * 3 + 1] = a0 * B[1] + a1 * B[4] + a2 * B[7];
        C[r * 3 + 2] = a0 * B[2] + a1 * B[5] + a2 * B[8];
    }
}

static inline void mat3_mul_v3(const double R[9], const double v[3], double out[3]) {
    out[0] = R[0] * v[0] + R[1] * v[1] + R[2] * v[2];
    out[1] = R[3] * v[0] + R[4] * v[1] + R[5] * v[2];
    out[2] = R[6] * v[0] + R[7] * v[1] + R[8] * v[2];
}

/* R = Rz(ez) * Ry(ey) * Rx(ex) matching Blender XYZ Euler convention */
static inline void euler_xyz_to_mat3(double ex, double ey, double ez, double R[9]) {
    double cx = cos(ex), sx = sin(ex);
    double cy = cos(ey), sy = sin(ey);
    double cz = cos(ez), sz = sin(ez);
    R[0] = cz * cy;
    R[1] = cz * sy * sx - sz * cx;
    R[2] = cz * sy * cx + sz * sx;
    R[3] = sz * cy;
    R[4] = sz * sy * sx + cz * cx;
    R[5] = sz * sy * cx - cz * sx;
    R[6] = -sy;
    R[7] = cy * sx;
    R[8] = cy * cx;
}

/* World-space rotation error log(R_target * R_cur^T) as axis-angle vector */
static inline void rot_error_world(const double q_target[4], const double q_cur[4], double out[3]) {
    double q_cur_inv[4] = {q_cur[0], -q_cur[1], -q_cur[2], -q_cur[3]};
    double dq[4];
    quat_mul(q_target, q_cur_inv, dq);
    if (dq[0] < 0.0) {
        dq[0] = -dq[0];
        dq[1] = -dq[1];
        dq[2] = -dq[2];
        dq[3] = -dq[3];
    }
    double vn = sqrt(dq[1] * dq[1] + dq[2] * dq[2] + dq[3] * dq[3]);
    if (vn < 1e-10) {
        out[0] = 2.0 * dq[1];
        out[1] = 2.0 * dq[2];
        out[2] = 2.0 * dq[3];
    } else {
        double ang = 2.0 * atan2(vn, clamp_d(dq[0], -1.0, 1.0));
        double s = ang / vn;
        out[0] = dq[1] * s;
        out[1] = dq[2] * s;
        out[2] = dq[3] * s;
    }
}

/* Shortest rotation vector mapping unit d_cur -> unit d_tar */
static inline void lookat_rot_error(const double d_cur[3], const double d_tar[3], double out[3]) {
    double c[3];
    v3_cross(d_cur, d_tar, c);
    double s = v3_norm(c);
    double d = clamp_d(v3_dot(d_cur, d_tar), -1.0, 1.0);
    if (s < 1e-9) {
        if (d > 0.0) {
            out[0] = out[1] = out[2] = 0.0;
        } else {
            double ref[3] = {1.0, 0.0, 0.0};
            if (fabs(d_cur[0]) > 0.9) {
                ref[0] = 0.0;
                ref[1] = 1.0;
            }
            v3_cross(d_cur, ref, c);
            double cn = v3_norm(c);
            double inv = (cn > FBIK_EPS) ? (FBIK_PI / cn) : 0.0;
            out[0] = c[0] * inv;
            out[1] = c[1] * inv;
            out[2] = c[2] * inv;
        }
    } else {
        double ang = atan2(s, d);
        double scale = ang / s;
        out[0] = c[0] * scale;
        out[1] = c[1] * scale;
        out[2] = c[2] * scale;
    }
}

/* Orthonormal tangent basis (u1, u2) orthogonal to unit vector d */
static inline void tangent_basis(const double d[3], double u1[3], double u2[3]) {
    double ref[3] = {1.0, 0.0, 0.0};
    if (fabs(d[0]) > 0.9) {
        ref[0] = 0.0;
        ref[1] = 1.0;
    }
    v3_cross(d, ref, u1);
    double n1 = v3_norm(u1);
    if (n1 > FBIK_EPS) {
        u1[0] /= n1;
        u1[1] /= n1;
        u1[2] /= n1;
    }
    v3_cross(d, u1, u2);
}

/* Closest point on segment AB to point P */
static inline void closest_pt_segment(
    const double P[3], const double A[3], const double B[3], double Q[3]
) {
    double ab[3], ap[3];
    v3_sub(B, A, ab);
    v3_sub(P, A, ap);
    double ab2 = v3_dot(ab, ab);
    double t = (ab2 > FBIK_EPS) ? clamp_d(v3_dot(ap, ab) / ab2, 0.0, 1.0) : 0.0;
    Q[0] = A[0] + ab[0] * t;
    Q[1] = A[1] + ab[1] * t;
    Q[2] = A[2] + ab[2] * t;
}

/* ---------------- Forward kinematics & analytical Jacobians ---------------- */

static void compute_fk(
    int n_bones,
    const int32_t *parent_idx,
    const int32_t *joint_type,
    const int32_t *dof_offset,
    const int32_t *dof_count,
    const int32_t *dof_axis,
    const double *rest_pos,
    const double *rest_quat,
    const double root_pos[3],
    const double root_quat[4],
    const double *q,
    double *w_pos,   /* n_bones * 3 */
    double *w_rot,   /* n_bones * 9 */
    double *w_quat,  /* n_bones * 4 */
    double *dof_u    /* n_dofs * 3: world angular axis for each rotational DOF */
) {
    for (int i = 0; i < n_bones; ++i) {
        int p = parent_idx[i];
        int off = dof_offset[i];
        int cnt = dof_count[i];

        if (joint_type[i] == FBIK_JOINT_FREE_6DOF && p < 0) {
            w_pos[i * 3 + 0] = root_pos[0];
            w_pos[i * 3 + 1] = root_pos[1];
            w_pos[i * 3 + 2] = root_pos[2];
            w_quat[i * 4 + 0] = root_quat[0];
            w_quat[i * 4 + 1] = root_quat[1];
            w_quat[i * 4 + 2] = root_quat[2];
            w_quat[i * 4 + 3] = root_quat[3];
            quat_to_mat3(&w_quat[i * 4], &w_rot[i * 9]);
            for (int k = 0; k < cnt; ++k) {
                int ax = dof_axis[off + k];
                double *u = &dof_u[(off + k) * 3];
                u[0] = u[1] = u[2] = 0.0;
                if (ax >= 0 && ax < 3) {
                    u[ax] = 1.0; /* linear axis */
                } else if (ax >= 3 && ax < 6) {
                    u[ax - 3] = 1.0; /* world angular axis */
                }
            }
            continue;
        }

        double R_rest[9];
        quat_to_mat3(&rest_quat[i * 4], R_rest);

        double R_base[9];
        if (p >= 0) {
            double dp[3];
            mat3_mul_v3(&w_rot[p * 9], &rest_pos[i * 3], dp);
            w_pos[i * 3 + 0] = w_pos[p * 3 + 0] + dp[0];
            w_pos[i * 3 + 1] = w_pos[p * 3 + 1] + dp[1];
            w_pos[i * 3 + 2] = w_pos[p * 3 + 2] + dp[2];
            mat3_mul(&w_rot[p * 9], R_rest, R_base);
        } else {
            w_pos[i * 3 + 0] = rest_pos[i * 3 + 0];
            w_pos[i * 3 + 1] = rest_pos[i * 3 + 1];
            w_pos[i * 3 + 2] = rest_pos[i * 3 + 2];
            memcpy(R_base, R_rest, 9 * sizeof(double));
        }

        double ex = 0.0, ey = 0.0, ez = 0.0;
        for (int k = 0; k < cnt; ++k) {
            int ax = dof_axis[off + k];
            double val = q[off + k];
            if (ax == 0) ex = val;
            else if (ax == 1) ey = val;
            else if (ax == 2) ez = val;
        }

        double R_loc[9];
        euler_xyz_to_mat3(ex, ey, ez, R_loc);
        mat3_mul(R_base, R_loc, &w_rot[i * 9]);
        mat3_to_quat(&w_rot[i * 9], &w_quat[i * 4]);

        /* Exact analytical spatial rotation axes in R_base frame for R = Rz(ez) * Ry(ey) * Rx(ex) */
        double cz = cos(ez), sz = sin(ez);
        double cy = cos(ey), sy = sin(ey);
        double ax_local[3] = {cz * cy, sz * cy, -sy};   /* Rz * Ry * e_x */
        double ay_local[3] = {-sz, cz, 0.0};            /* Rz * e_y */
        double az_local[3] = {0.0, 0.0, 1.0};           /* e_z */

        for (int k = 0; k < cnt; ++k) {
            int ax = dof_axis[off + k];
            double *u = &dof_u[(off + k) * 3];
            if (ax == 0) mat3_mul_v3(R_base, ax_local, u);
            else if (ax == 1) mat3_mul_v3(R_base, ay_local, u);
            else if (ax == 2) mat3_mul_v3(R_base, az_local, u);
            else {
                u[0] = u[1] = u[2] = 0.0;
            }
        }
    }
}

/* Fill 3 x n_dofs position Jacobian and optional 3 x n_dofs rotation Jacobian for a world point attached to bone b */
static void point_jacobian(
    int b,
    const double p_eff[3],
    int n_dofs,
    const int32_t *parent_idx,
    const int32_t *joint_type,
    const int32_t *dof_offset,
    const int32_t *dof_count,
    const int32_t *dof_axis,
    const double *w_pos,
    const double *dof_u,
    double *Jp, /* 3 * n_dofs, row-major */
    double *Jr  /* optional 3 * n_dofs, row-major (may be NULL) */
) {
    memset(Jp, 0, (size_t)(3 * n_dofs) * sizeof(double));
    if (Jr) memset(Jr, 0, (size_t)(3 * n_dofs) * sizeof(double));

    int cur = b;
    while (cur >= 0) {
        int off = dof_offset[cur];
        int cnt = dof_count[cur];
        double r[3];
        v3_sub(p_eff, &w_pos[cur * 3], r);

        if (joint_type[cur] == FBIK_JOINT_FREE_6DOF && parent_idx[cur] < 0) {
            for (int k = 0; k < cnt; ++k) {
                int j = off + k;
                int ax = dof_axis[j];
                const double *u = &dof_u[j * 3];
                if (ax >= 0 && ax < 3) {
                    Jp[0 * n_dofs + j] = u[0];
                    Jp[1 * n_dofs + j] = u[1];
                    Jp[2 * n_dofs + j] = u[2];
                } else if (ax >= 3 && ax < 6) {
                    double c[3];
                    v3_cross(u, r, c);
                    Jp[0 * n_dofs + j] = c[0];
                    Jp[1 * n_dofs + j] = c[1];
                    Jp[2 * n_dofs + j] = c[2];
                    if (Jr) {
                        Jr[0 * n_dofs + j] = u[0];
                        Jr[1 * n_dofs + j] = u[1];
                        Jr[2 * n_dofs + j] = u[2];
                    }
                }
            }
        } else {
            for (int k = 0; k < cnt; ++k) {
                int j = off + k;
                const double *u = &dof_u[j * 3];
                double c[3];
                v3_cross(u, r, c);
                Jp[0 * n_dofs + j] = c[0];
                Jp[1 * n_dofs + j] = c[1];
                Jp[2 * n_dofs + j] = c[2];
                if (Jr) {
                    Jr[0 * n_dofs + j] = u[0];
                    Jr[1 * n_dofs + j] = u[1];
                    Jr[2 * n_dofs + j] = u[2];
                }
            }
        }
        cur = parent_idx[cur];
    }
}

/* Accumulate H += w * J^T J, f -= w * J^T e for an r x n row-major Jacobian */
static void accum_task_normal_eq(
    int r, int n, double w, const double *J, const double *e, double *H, double *f
) {
    if (w <= 0.0) return;
    for (int row = 0; row < r; ++row) {
        const double *jr = &J[row * n];
        const double we = w * e[row];
        for (int i = 0; i < n; ++i) {
            double ji = jr[i];
            if (ji == 0.0) continue;
            f[i] -= we * ji;
            double wji = w * ji;
            double *Hi = &H[i * n];
            for (int j = i; j < n; ++j) {
                double jj = jr[j];
                if (jj != 0.0) Hi[j] += wji * jj;
            }
        }
    }
}

/* Solve one QP via DAQP with per-row soft weights and emergency hard-wall softening fallback */
static int solve_daqp_step(
    int n,
    int m,
    int ms,
    const double *H,
    const double *f,
    const double *A,
    const double *bu,
    const double *bl,
    int *sense,
    const double *rho_row, /* per-constraint reciprocal quadratic soft weight (len m) */
    double *x_out,
    int *out_iters,
    int *out_soft_fallback
) {
    DAQPSettings settings;
    daqp_default_settings(&settings);
    settings.iter_limit = 2000;
    settings.primal_tol = 1e-6;
    settings.rho_soft = 1e-5;
    settings.w_soft = 0.0;
    settings.eq_reduction = DAQP_EQ_REDUCTION_OFF;

    DAQPProblem qp;
    memset(&qp, 0, sizeof(qp));
    qp.n = n;
    qp.m = m;
    qp.ms = ms;
    qp.H = H;
    qp.f = f;
    qp.A = (m > ms) ? A : NULL;
    qp.bupper = bu;
    qp.blower = bl;
    qp.sense = sense;

    double *lam = (double *)calloc((size_t)(m > 0 ? m : 1), sizeof(double));
    DAQPResult res;
    memset(&res, 0, sizeof(res));
    res.x = x_out;
    res.lam = lam;

    for (int attempt = 0; attempt < 2; ++attempt) {
        DAQPWorkspace work;
        memset(&work, 0, sizeof(work));
        work.settings = &settings;
        int setup_flag = setup_daqp_main(&qp, &work, NULL, DAQP_UPDATE_unconstrained);
        if (setup_flag >= 0) {
            if (rho_row != NULL && daqp_allocate_soft_weights(&work)) {
                daqp_set_soft_weights(&work, rho_row, rho_row, NULL, NULL);
            }
            daqp_solve(&res, &work);
            work.settings = NULL;
            free_daqp_workspace(&work);
            free_daqp_ldp(&work);
        } else {
            res.exitflag = setup_flag;
        }

        if (res.exitflag > 0) {
            if (out_iters) *out_iters += res.iter;
            free(lam);
            return res.exitflag;
        }

        /* Emergency fallback: soften any hard general inequality (e.g. deep initial floor penetration) */
        if (attempt == 0) {
            int softened = 0;
            for (int i = ms; i < m; ++i) {
                if (!(sense[i] & DAQP_SOFT)) {
                    sense[i] |= DAQP_SOFT;
                    softened = 1;
                }
            }
            if (!softened) break;
            if (out_soft_fallback) (*out_soft_fallback)++;
        }
    }

    if (out_iters) *out_iters += res.iter;
    free(lam);
    return res.exitflag;
}

/* ---------------- Public C ABI ---------------- */

FBIK_EXPORT int fbik_kernel_abi_version(void) {
    return FBIK_ABI_VERSION;
}

FBIK_EXPORT int fbik_has_daqp(void) {
    return 1;
}

FBIK_EXPORT int fbik_solve_qp_raw(
    int n,
    int m,
    int ms,
    const double *H,
    const double *f,
    const double *A,
    const double *bu,
    const double *bl,
    int *sense,
    const double *rho_row,
    double *x_out,
    int *iter_out
) {
    if (n <= 0 || m < ms || !H || !f || !bu || !bl || !sense || !x_out) return -100;
    int iters = 0, fb = 0;
    int flag = solve_daqp_step(n, m, ms, H, f, A, bu, bl, sense, rho_row, x_out, &iters, &fb);
    if (iter_out) *iter_out = iters;
    return flag;
}

FBIK_EXPORT int fbik_solve_fullbody(
    /* Skeleton topology */
    int n_bones,
    int n_dofs,
    const int32_t *parent_idx,
    const int32_t *joint_type,
    const int32_t *dof_offset,
    const int32_t *dof_count,
    const int32_t *dof_axis,
    const double *rest_pos,
    const double *rest_quat,
    const double *bone_mass,
    const double *bone_com_local,
    /* State (in/out) */
    double *root_pos,
    double *root_quat,
    double *q,
    /* Joint limits, stiffness, posture & M2 neural prior */
    const double *q_min,
    const double *q_max,
    const double *q_ref,
    const double *q_prior,
    double prior_strength,
    const double *stiffness,
    const double *posture_weight,
    const uint8_t *dof_frozen,
    /* L3 / L2 spatial tasks */
    int n_tasks,
    const int32_t *task_bone,
    const int32_t *task_type,
    const double *task_local_offset,
    const double *task_target_pos,
    const double *task_target_quat,
    const double *task_weight_pos,
    const double *task_weight_rot,
    /* CoM balance task */
    int use_com,
    const double *com_target,
    double com_weight_xy,
    double com_weight_z,
    /* L1 floor collision points */
    int n_floor_pts,
    const int32_t *floor_bone,
    const double *floor_local_offset,
    const double *floor_radius,
    double floor_z,
    /* L2 body capsule self-collision */
    int n_capsules,
    const int32_t *cap_bone,
    const double *cap_a_local,
    const double *cap_b_local,
    const double *cap_radius,
    int n_col_pairs,
    const int32_t *col_point_bone,
    const double *col_point_local,
    const double *col_point_radius,
    const int32_t *col_capsule_idx,
    /* Solver parameters */
    int max_iters,
    double damping,
    double max_pos_step,
    double max_rot_step,
    double tol_pos,
    double tol_rot,
    /* Outputs */
    double *out_world_pos,
    double *out_world_quat,
    double *out_stats /* len 8 */
) {
    if (n_bones <= 0 || n_dofs <= 0 || !parent_idx || !joint_type || !dof_offset ||
        !dof_count || !dof_axis || !rest_pos || !rest_quat || !root_pos || !root_quat || !q) {
        return -1;
    }

    if (max_iters < 1) max_iters = 1;
    if (max_iters > 100) max_iters = 100;
    if (damping < 1e-6) damping = 1e-6;
    if (max_pos_step <= 0.0) max_pos_step = 0.25;
    if (max_rot_step <= 0.0) max_rot_step = 0.35;
    prior_strength = clamp_d(prior_strength, 0.0, 1.0);

    /* Upper bound on general constraint rows:
     * L1 floor pts + L2 spatial anchor rows (up to 6 per task) + L2 self-collision pairs */
    int max_gen_rows = n_floor_pts + n_tasks * 6 + n_col_pairs + 8;
    int max_m = n_dofs + max_gen_rows;

    double *w_pos = (double *)malloc((size_t)(n_bones * 3) * sizeof(double));
    double *w_rot = (double *)malloc((size_t)(n_bones * 9) * sizeof(double));
    double *w_quat = (double *)malloc((size_t)(n_bones * 4) * sizeof(double));
    double *dof_u = (double *)malloc((size_t)(n_dofs * 3) * sizeof(double));

    double *H = (double *)malloc((size_t)(n_dofs * n_dofs) * sizeof(double));
    double *f = (double *)malloc((size_t)n_dofs * sizeof(double));
    double *Jp = (double *)malloc((size_t)(3 * n_dofs) * sizeof(double));
    double *Jr = (double *)malloc((size_t)(3 * n_dofs) * sizeof(double));
    double *Jcom = (double *)malloc((size_t)(3 * n_dofs) * sizeof(double));
    double *Jlook = (double *)malloc((size_t)(2 * n_dofs) * sizeof(double));

    double *A = (double *)malloc((size_t)(max_gen_rows * n_dofs) * sizeof(double));
    double *bu = (double *)malloc((size_t)max_m * sizeof(double));
    double *bl = (double *)malloc((size_t)max_m * sizeof(double));
    int *sense = (int *)malloc((size_t)max_m * sizeof(int));
    double *rho_row = (double *)malloc((size_t)max_m * sizeof(double));
    double *dq = (double *)malloc((size_t)n_dofs * sizeof(double));

    double *cap_a_w = (n_capsules > 0) ? (double *)malloc((size_t)(n_capsules * 3) * sizeof(double)) : NULL;
    double *cap_b_w = (n_capsules > 0) ? (double *)malloc((size_t)(n_capsules * 3) * sizeof(double)) : NULL;

    if (!w_pos || !w_rot || !w_quat || !dof_u || !H || !f || !Jp || !Jr || !Jcom || !Jlook ||
        !A || !bu || !bl || !sense || !rho_row || !dq) {
        free(w_pos); free(w_rot); free(w_quat); free(dof_u);
        free(H); free(f); free(Jp); free(Jr); free(Jcom); free(Jlook);
        free(A); free(bu); free(bl); free(sense); free(rho_row); free(dq);
        free(cap_a_w); free(cap_b_w);
        return -2;
    }

    double total_mass = 0.0;
    if (bone_mass) {
        for (int i = 0; i < n_bones; ++i) {
            if (bone_mass[i] > 0.0) total_mass += bone_mass[i];
        }
    }

    quat_normalize(root_quat);

    int iters_done = 0;
    int daqp_total_iters = 0;
    int soft_fallback_count = 0;
    double max_l2_pos_err = 0.0;
    double max_l3_pos_err = 0.0;
    double max_rot_err = 0.0;
    double min_floor_clear = 1e6;
    double min_self_col_clear = 1e6;

    for (int iter = 0; iter < max_iters; ++iter) {
        compute_fk(
            n_bones, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
            rest_pos, rest_quat, root_pos, root_quat, q,
            w_pos, w_rot, w_quat, dof_u
        );

        memset(H, 0, (size_t)(n_dofs * n_dofs) * sizeof(double));
        memset(f, 0, (size_t)n_dofs * sizeof(double));

        /* 1. Damping + Nullspace Posture Regularization (with M2 neural prior slot) */
        for (int j = 0; j < n_dofs; ++j) {
            double stiff = stiffness ? stiffness[j] : 1.0;
            if (stiff < 1e-4) stiff = 1e-4;
            H[j * n_dofs + j] += damping * stiff;

            double pw = posture_weight ? posture_weight[j] : 0.0;
            if (pw > 0.0 && q_ref) {
                double target_q = q_ref[j];
                if (q_prior && prior_strength > 0.0) {
                    target_q = (1.0 - prior_strength) * target_q + prior_strength * q_prior[j];
                }
                double eq = clamp_d(target_q - q[j], -max_rot_step, max_rot_step);
                H[j * n_dofs + j] += pw;
                f[j] -= pw * eq;
            }
        }

        /* 2. Simple bounds (0..n_dofs-1): L1 anatomical joint limits + L2 frozen DOFs */
        for (int i = 0; i < n_bones; ++i) {
            int off = dof_offset[i];
            int cnt = dof_count[i];
            int is_free = (joint_type[i] == FBIK_JOINT_FREE_6DOF && parent_idx[i] < 0);
            for (int k = 0; k < cnt; ++k) {
                int j = off + k;
                int ax = dof_axis[j];
                double smax = (is_free && ax < 3) ? max_pos_step : max_rot_step;
                int frozen = dof_frozen ? (dof_frozen[j] != 0) : 0;

                if (frozen) {
                    bl[j] = 0.0;
                    bu[j] = 0.0;
                    sense[j] = DAQP_SOFT;
                    rho_row[j] = 1e-6; /* L2 high-weight soft freeze (penalty ~1e6) */
                } else if (is_free) {
                    bl[j] = -smax;
                    bu[j] = smax;
                    sense[j] = 0; /* L1 hard step limit */
                    rho_row[j] = 1e-7;
                } else {
                    double lo = q_min ? (q_min[j] - q[j]) : -DAQP_INF;
                    double hi = q_max ? (q_max[j] - q[j]) : DAQP_INF;
                    /* Guard against initial out-of-range pose making lb > ub */
                    if (lo > hi) {
                        double mid = 0.5 * (lo + hi);
                        lo = hi = mid;
                    }
                    if (lo > smax) {
                        bl[j] = 0.0;
                        bu[j] = smax;
                    } else if (hi < -smax) {
                        bl[j] = -smax;
                        bu[j] = 0.0;
                    } else {
                        bl[j] = clamp_d(lo, -smax, smax);
                        bu[j] = clamp_d(hi, -smax, smax);
                        if (bl[j] > bu[j]) bl[j] = bu[j];
                    }
                    sense[j] = 0; /* L1 strict anatomical limit */
                    rho_row[j] = 1e-7;
                }
            }
        }

        int m_gen = 0;
        max_l2_pos_err = 0.0;
        max_l3_pos_err = 0.0;
        max_rot_err = 0.0;

        /* 3. Spatial Tasks: L3 objectives + L2 high-weight soft equality constraints */
        for (int t = 0; t < n_tasks; ++t) {
            int b = task_bone[t];
            if (b < 0 || b >= n_bones) continue;
            int tt = task_type[t];
            double wp = task_weight_pos ? task_weight_pos[t] : 0.0;
            double wr = task_weight_rot ? task_weight_rot[t] : 0.0;

            double p_eff[3];
            if (tt == FBIK_TASK_LOOKAT_L3) {
                p_eff[0] = w_pos[b * 3 + 0];
                p_eff[1] = w_pos[b * 3 + 1];
                p_eff[2] = w_pos[b * 3 + 2];
            } else {
                double off_w[3];
                mat3_mul_v3(&w_rot[b * 9], &task_local_offset[t * 3], off_w);
                p_eff[0] = w_pos[b * 3 + 0] + off_w[0];
                p_eff[1] = w_pos[b * 3 + 1] + off_w[1];
                p_eff[2] = w_pos[b * 3 + 2] + off_w[2];
            }

            point_jacobian(
                b, p_eff, n_dofs, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
                w_pos, dof_u, Jp, Jr
            );

            if (tt == FBIK_TASK_POS_L3 || tt == FBIK_TASK_FRAME6D_L3) {
                double ep[3];
                v3_sub(&task_target_pos[t * 3], p_eff, ep);
                double err_n = v3_norm(ep);
                if (err_n > max_l3_pos_err) max_l3_pos_err = err_n;
                v3_clamp_norm(ep, max_pos_step);
                accum_task_normal_eq(3, n_dofs, wp, Jp, ep, H, f);
            }
            if (tt == FBIK_TASK_ROT_L3 || tt == FBIK_TASK_FRAME6D_L3) {
                double er[3];
                rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
                double err_n = v3_norm(er);
                if (err_n > max_rot_err) max_rot_err = err_n;
                v3_clamp_norm(er, max_rot_step);
                accum_task_normal_eq(3, n_dofs, wr, Jr, er, H, f);
            }
            if (tt == FBIK_TASK_LOOKAT_L3) {
                double d_cur[3], to_tar[3];
                mat3_mul_v3(&w_rot[b * 9], &task_local_offset[t * 3], d_cur);
                double dn = v3_norm(d_cur);
                if (dn > FBIK_EPS) {
                    d_cur[0] /= dn; d_cur[1] /= dn; d_cur[2] /= dn;
                }
                v3_sub(&task_target_pos[t * 3], p_eff, to_tar);
                double tn = v3_norm(to_tar);
                if (tn > 1e-6) {
                    to_tar[0] /= tn; to_tar[1] /= tn; to_tar[2] /= tn;
                    double er[3], u1[3], u2[3];
                    lookat_rot_error(d_cur, to_tar, er);
                    double err_n = v3_norm(er);
                    if (err_n > max_rot_err) max_rot_err = err_n;
                    v3_clamp_norm(er, max_rot_step);
                    tangent_basis(d_cur, u1, u2);
                    double e2[2] = {v3_dot(u1, er), v3_dot(u2, er)};
                    for (int j = 0; j < n_dofs; ++j) {
                        double jx = Jr[0 * n_dofs + j];
                        double jy = Jr[1 * n_dofs + j];
                        double jz = Jr[2 * n_dofs + j];
                        Jlook[0 * n_dofs + j] = u1[0] * jx + u1[1] * jy + u1[2] * jz;
                        Jlook[1 * n_dofs + j] = u2[0] * jx + u2[1] * jy + u2[2] * jz;
                    }
                    accum_task_normal_eq(2, n_dofs, wr > 0.0 ? wr : wp, Jlook, e2, H, f);
                }
            }
            if (tt == FBIK_TASK_POS_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
                double ep[3];
                v3_sub(&task_target_pos[t * 3], p_eff, ep);
                double err_n = v3_norm(ep);
                if (err_n > max_l2_pos_err) max_l2_pos_err = err_n;
                v3_clamp_norm(ep, max_pos_step);
                /* L2 high-priority soft equality via DAQP (penalty ~1e7 >> L3 ~200) */
                double w_l2 = (wp > 1e7) ? wp : 1e7;
                double rho_p = 1.0 / w_l2;
                for (int r = 0; r < 3; ++r) {
                    int row_id = n_dofs + m_gen;
                    memcpy(&A[m_gen * n_dofs], &Jp[r * n_dofs], (size_t)n_dofs * sizeof(double));
                    bl[row_id] = ep[r];
                    bu[row_id] = ep[r];
                    sense[row_id] = DAQP_SOFT;
                    rho_row[row_id] = rho_p;
                    m_gen++;
                }
            }
            if (tt == FBIK_TASK_ROT_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
                double er[3];
                rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
                double err_n = v3_norm(er);
                if (err_n > max_rot_err) max_rot_err = err_n;
                v3_clamp_norm(er, max_rot_step);
                double w_l2r = (wr > 1e6) ? wr : 2e6;
                double rho_r = 1.0 / w_l2r;
                for (int r = 0; r < 3; ++r) {
                    int row_id = n_dofs + m_gen;
                    memcpy(&A[m_gen * n_dofs], &Jr[r * n_dofs], (size_t)n_dofs * sizeof(double));
                    bl[row_id] = er[r];
                    bu[row_id] = er[r];
                    sense[row_id] = DAQP_SOFT;
                    rho_row[row_id] = rho_r;
                    m_gen++;
                }
            }
        }

        /* 4. Center of Mass Balance Task (L3) */
        if (use_com && com_target && total_mass > FBIK_EPS && (com_weight_xy > 0.0 || com_weight_z > 0.0)) {
            double com[3] = {0.0, 0.0, 0.0};
            memset(Jcom, 0, (size_t)(3 * n_dofs) * sizeof(double));
            for (int i = 0; i < n_bones; ++i) {
                double mi = bone_mass[i];
                if (mi <= 0.0) continue;
                double wi = mi / total_mass;
                double pc[3];
                if (bone_com_local) {
                    double off_w[3];
                    mat3_mul_v3(&w_rot[i * 9], &bone_com_local[i * 3], off_w);
                    pc[0] = w_pos[i * 3 + 0] + off_w[0];
                    pc[1] = w_pos[i * 3 + 1] + off_w[1];
                    pc[2] = w_pos[i * 3 + 2] + off_w[2];
                } else {
                    pc[0] = w_pos[i * 3 + 0];
                    pc[1] = w_pos[i * 3 + 1];
                    pc[2] = w_pos[i * 3 + 2];
                }
                com[0] += wi * pc[0];
                com[1] += wi * pc[1];
                com[2] += wi * pc[2];
                point_jacobian(
                    i, pc, n_dofs, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
                    w_pos, dof_u, Jp, NULL
                );
                for (int k = 0; k < 3 * n_dofs; ++k) Jcom[k] += wi * Jp[k];
            }
            double ecom[3];
            v3_sub(com_target, com, ecom);
            v3_clamp_norm(ecom, max_pos_step);
            if (com_weight_xy > 0.0) {
                accum_task_normal_eq(2, n_dofs, com_weight_xy, Jcom, ecom, H, f);
            }
            if (com_weight_z > 0.0) {
                accum_task_normal_eq(1, n_dofs, com_weight_z, &Jcom[2 * n_dofs], &ecom[2], H, f);
            }
        }

        /* 5. L1 Floor Half-Space Barriers (strict hard unless emergency fallback triggered) */
        min_floor_clear = 1e6;
        for (int fp = 0; fp < n_floor_pts; ++fp) {
            int b = floor_bone[fp];
            if (b < 0 || b >= n_bones) continue;
            double off_w[3], pw[3];
            mat3_mul_v3(&w_rot[b * 9], &floor_local_offset[fp * 3], off_w);
            pw[0] = w_pos[b * 3 + 0] + off_w[0];
            pw[1] = w_pos[b * 3 + 1] + off_w[1];
            pw[2] = w_pos[b * 3 + 2] + off_w[2];
            double rad = floor_radius ? floor_radius[fp] : 0.0;
            double clear = pw[2] - (floor_z + rad);
            if (clear < min_floor_clear) min_floor_clear = clear;

            /* Activate barrier when within 8 cm of floor or penetrating */
            if (clear < 0.08) {
                point_jacobian(
                    b, pw, n_dofs, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
                    w_pos, dof_u, Jp, NULL
                );
                /* Check row norm is non-degenerate */
                double rn2 = 0.0;
                for (int j = 0; j < n_dofs; ++j) {
                    double v = Jp[2 * n_dofs + j];
                    rn2 += v * v;
                }
                if (rn2 > 1e-12) {
                    int row_id = n_dofs + m_gen;
                    memcpy(&A[m_gen * n_dofs], &Jp[2 * n_dofs], (size_t)n_dofs * sizeof(double));
                    double req_dz = (clear < 0.0) ? clamp_d(-0.95 * clear, 0.0, max_pos_step) : (-0.98 * clear);
                    bl[row_id] = req_dz;
                    bu[row_id] = DAQP_INF;
                    sense[row_id] = 0; /* L1 strict hard wall */
                    rho_row[row_id] = 1e-8; /* Ultra-high L1 priority if emergency fallback runs */
                    m_gen++;
                }
            }
        }

        /* 6. L2 Body Proxy Capsule Self-Collision CBF Barriers */
        min_self_col_clear = 1e6;
        if (n_capsules > 0 && n_col_pairs > 0) {
            for (int c = 0; c < n_capsules; ++c) {
                int cb = cap_bone[c];
                if (cb < 0 || cb >= n_bones) continue;
                double oa[3], ob[3];
                mat3_mul_v3(&w_rot[cb * 9], &cap_a_local[c * 3], oa);
                mat3_mul_v3(&w_rot[cb * 9], &cap_b_local[c * 3], ob);
                for (int k = 0; k < 3; ++k) {
                    cap_a_w[c * 3 + k] = w_pos[cb * 3 + k] + oa[k];
                    cap_b_w[c * 3 + k] = w_pos[cb * 3 + k] + ob[k];
                }
            }

            for (int cp = 0; cp < n_col_pairs; ++cp) {
                int pb = col_point_bone[cp];
                int ci = col_capsule_idx[cp];
                if (pb < 0 || pb >= n_bones || ci < 0 || ci >= n_capsules) continue;
                int cb = cap_bone[ci];
                if (cb < 0 || cb >= n_bones || pb == cb) continue;

                double op[3], pw[3], qw[3], diff[3];
                mat3_mul_v3(&w_rot[pb * 9], &col_point_local[cp * 3], op);
                pw[0] = w_pos[pb * 3 + 0] + op[0];
                pw[1] = w_pos[pb * 3 + 1] + op[1];
                pw[2] = w_pos[pb * 3 + 2] + op[2];

                closest_pt_segment(pw, &cap_a_w[ci * 3], &cap_b_w[ci * 3], qw);
                v3_sub(pw, qw, diff);
                double dist = v3_norm(diff);
                double r_safe = cap_radius[ci] + (col_point_radius ? col_point_radius[cp] : 0.0);
                double clear = dist - r_safe;
                if (clear < min_self_col_clear) min_self_col_clear = clear;

                if (clear < 0.05) {
                    double nrm[3];
                    if (dist > 1e-6) {
                        nrm[0] = diff[0] / dist;
                        nrm[1] = diff[1] / dist;
                        nrm[2] = diff[2] / dist;
                    } else {
                        nrm[0] = 0.0; nrm[1] = -1.0; nrm[2] = 0.0;
                    }
                    /* Relative velocity Jacobian: n^T (J_point - J_capsule_closest) */
                    point_jacobian(
                        pb, pw, n_dofs, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
                        w_pos, dof_u, Jp, NULL
                    );
                    point_jacobian(
                        cb, qw, n_dofs, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
                        w_pos, dof_u, Jr, NULL
                    );
                    double *row_a = &A[m_gen * n_dofs];
                    double rn2 = 0.0;
                    for (int j = 0; j < n_dofs; ++j) {
                        double dx = Jp[0 * n_dofs + j] - Jr[0 * n_dofs + j];
                        double dy = Jp[1 * n_dofs + j] - Jr[1 * n_dofs + j];
                        double dz = Jp[2 * n_dofs + j] - Jr[2 * n_dofs + j];
                        double val = nrm[0] * dx + nrm[1] * dy + nrm[2] * dz;
                        row_a[j] = val;
                        rn2 += val * val;
                    }
                    if (rn2 > 1e-12) {
                        int row_id = n_dofs + m_gen;
                        double req_dn = (clear < 0.0) ? clamp_d(-0.80 * clear, 0.0, max_pos_step) : (-0.75 * clear);
                        bl[row_id] = req_dn;
                        bu[row_id] = DAQP_INF;
                        sense[row_id] = DAQP_SOFT;
                        rho_row[row_id] = 2e-5; /* L2 high-weight soft CBF barrier */
                        m_gen++;
                    }
                }
            }
        }

        /* Symmetrize H (upper -> lower) */
        for (int i = 0; i < n_dofs; ++i) {
            for (int j = i + 1; j < n_dofs; ++j) {
                H[j * n_dofs + i] = H[i * n_dofs + j];
            }
        }

        /* Early convergence exit check */
        if (iter > 0 &&
            max_l2_pos_err <= tol_pos &&
            max_l3_pos_err <= tol_pos &&
            max_rot_err <= tol_rot &&
            min_floor_clear >= -1e-4 &&
            min_self_col_clear >= -1e-3) {
            break;
        }

        memset(dq, 0, (size_t)n_dofs * sizeof(double));
        int flag = solve_daqp_step(
            n_dofs, n_dofs + m_gen, n_dofs,
            H, f, A, bu, bl, sense, rho_row,
            dq, &daqp_total_iters, &soft_fallback_count
        );
        iters_done = iter + 1;

        if (flag <= 0) {
            break;
        }

        /* Integrate step with nonlinear merit-function backtracking line search
         * so second-order arc chord errors never pull L2 foot anchors off the ground
         * or push L1 floor points below Z_floor during extreme over-stretching. */
        double max_dq_abs = 0.0;
        for (int j = 0; j < n_dofs; ++j) {
            if (!isfinite(dq[j])) dq[j] = 0.0;
            double a = fabs(dq[j]);
            if (a > max_dq_abs) max_dq_abs = a;
        }
        if (max_dq_abs < 1e-7) {
            break;
        }

        /* Compute current nonlinear merit score before stepping */
        double cur_merit = 0.0;
        for (int t = 0; t < n_tasks; ++t) {
            int b = task_bone[t];
            if (b < 0 || b >= n_bones) continue;
            int tt = task_type[t];
            double off_w[3], p_eff[3];
            mat3_mul_v3(&w_rot[b * 9], &task_local_offset[t * 3], off_w);
            p_eff[0] = w_pos[b * 3 + 0] + off_w[0];
            p_eff[1] = w_pos[b * 3 + 1] + off_w[1];
            p_eff[2] = w_pos[b * 3 + 2] + off_w[2];
            if (tt == FBIK_TASK_POS_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
                double ep[3]; v3_sub(&task_target_pos[t * 3], p_eff, ep);
                double w_l2 = (task_weight_pos && task_weight_pos[t] > 1e7) ? task_weight_pos[t] : 1e7;
                cur_merit += 0.5 * w_l2 * v3_dot(ep, ep);
            } else if (tt == FBIK_TASK_POS_L3 || tt == FBIK_TASK_FRAME6D_L3) {
                double ep[3]; v3_sub(&task_target_pos[t * 3], p_eff, ep);
                double wp = task_weight_pos ? task_weight_pos[t] : 0.0;
                cur_merit += wp * huber_val(v3_norm(ep), max_pos_step);
            }
            if (tt == FBIK_TASK_ROT_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
                double er[3]; rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
                double w_l2r = (task_weight_rot && task_weight_rot[t] > 1e6) ? task_weight_rot[t] : 2e6;
                cur_merit += 0.5 * w_l2r * v3_dot(er, er);
            } else if (tt == FBIK_TASK_ROT_L3 || tt == FBIK_TASK_FRAME6D_L3) {
                double er[3]; rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
                double wr = task_weight_rot ? task_weight_rot[t] : 0.0;
                cur_merit += wr * huber_val(v3_norm(er), max_rot_step);
            }
        }
        for (int fp = 0; fp < n_floor_pts; ++fp) {
            int b = floor_bone[fp];
            if (b < 0 || b >= n_bones) continue;
            double off_w[3];
            mat3_mul_v3(&w_rot[b * 9], &floor_local_offset[fp * 3], off_w);
            double clear = (w_pos[b * 3 + 2] + off_w[2]) - (floor_z + (floor_radius ? floor_radius[fp] : 0.0));
            if (clear < 0.0) cur_merit += 0.5 * 1e8 * clear * clear;
        }
        if (n_capsules > 0 && n_col_pairs > 0) {
            for (int cp = 0; cp < n_col_pairs; ++cp) {
                int pb = col_point_bone[cp], ci = col_capsule_idx[cp];
                if (pb < 0 || pb >= n_bones || ci < 0 || ci >= n_capsules) continue;
                double op[3], pw[3], qw[3], diff[3];
                mat3_mul_v3(&w_rot[pb * 9], &col_point_local[cp * 3], op);
                for (int k = 0; k < 3; ++k) pw[k] = w_pos[pb * 3 + k] + op[k];
                closest_pt_segment(pw, &cap_a_w[ci * 3], &cap_b_w[ci * 3], qw);
                v3_sub(pw, qw, diff);
                double clear = v3_norm(diff) - (cap_radius[ci] + (col_point_radius ? col_point_radius[cp] : 0.0));
                if (clear < 0.0) cur_merit += 0.5 * 5e5 * clear * clear;
            }
        }

        double saved_rpos[3] = {root_pos[0], root_pos[1], root_pos[2]};
        double saved_rquat[4] = {root_quat[0], root_quat[1], root_quat[2], root_quat[3]};
        double *saved_q = (double *)malloc((size_t)n_dofs * sizeof(double));
        if (saved_q) memcpy(saved_q, q, (size_t)n_dofs * sizeof(double));

        double best_alpha = 0.0;
        double best_merit = cur_merit;
        double alpha = 1.0;

        for (int ls = 0; ls < 6; ++ls) {
            memcpy(root_pos, saved_rpos, 3 * sizeof(double));
            memcpy(root_quat, saved_rquat, 4 * sizeof(double));
            if (saved_q) memcpy(q, saved_q, (size_t)n_dofs * sizeof(double));

            for (int i = 0; i < n_bones; ++i) {
                int off = dof_offset[i];
                int cnt = dof_count[i];
                if (joint_type[i] == FBIK_JOINT_FREE_6DOF && parent_idx[i] < 0) {
                    double dw[3] = {0.0, 0.0, 0.0};
                    for (int k = 0; k < cnt; ++k) {
                        int j = off + k;
                        int ax = dof_axis[j];
                        if (ax >= 0 && ax < 3) root_pos[ax] += alpha * dq[j];
                        else if (ax >= 3 && ax < 6) dw[ax - 3] += alpha * dq[j];
                    }
                    double dq_quat[4], q_new[4];
                    quat_exp(dw, dq_quat);
                    quat_mul(dq_quat, root_quat, q_new);
                    quat_normalize(q_new);
                    memcpy(root_quat, q_new, 4 * sizeof(double));
                } else {
                    for (int k = 0; k < cnt; ++k) {
                        int j = off + k;
                        double nq = q[j] + alpha * dq[j];
                        if (q_min && q_max && q_min[j] <= q_max[j]) {
                            nq = clamp_d(nq, q_min[j], q_max[j]);
                        }
                        q[j] = nq;
                    }
                }
            }

            /* Only run line-search FK evaluation when nonlinear L1/L2 constraints or large steps exist */
            if (ls == 0 && max_dq_abs < 0.05 && m_gen == 0) {
                best_alpha = 1.0;
                break;
            }

            compute_fk(
                n_bones, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
                rest_pos, rest_quat, root_pos, root_quat, q,
                w_pos, w_rot, w_quat, dof_u
            );

            double trial_merit = 0.0;
            for (int t = 0; t < n_tasks; ++t) {
                int b = task_bone[t];
                if (b < 0 || b >= n_bones) continue;
                int tt = task_type[t];
                double off_w[3], p_eff[3];
                mat3_mul_v3(&w_rot[b * 9], &task_local_offset[t * 3], off_w);
                p_eff[0] = w_pos[b * 3 + 0] + off_w[0];
                p_eff[1] = w_pos[b * 3 + 1] + off_w[1];
                p_eff[2] = w_pos[b * 3 + 2] + off_w[2];
                if (tt == FBIK_TASK_POS_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
                    double ep[3]; v3_sub(&task_target_pos[t * 3], p_eff, ep);
                    double w_l2 = (task_weight_pos && task_weight_pos[t] > 1e7) ? task_weight_pos[t] : 1e7;
                    trial_merit += 0.5 * w_l2 * v3_dot(ep, ep);
                } else if (tt == FBIK_TASK_POS_L3 || tt == FBIK_TASK_FRAME6D_L3) {
                    double ep[3]; v3_sub(&task_target_pos[t * 3], p_eff, ep);
                    double wp = task_weight_pos ? task_weight_pos[t] : 0.0;
                    trial_merit += wp * huber_val(v3_norm(ep), max_pos_step);
                }
                if (tt == FBIK_TASK_ROT_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
                    double er[3]; rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
                    double w_l2r = (task_weight_rot && task_weight_rot[t] > 1e6) ? task_weight_rot[t] : 2e6;
                    trial_merit += 0.5 * w_l2r * v3_dot(er, er);
                } else if (tt == FBIK_TASK_ROT_L3 || tt == FBIK_TASK_FRAME6D_L3) {
                    double er[3]; rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
                    double wr = task_weight_rot ? task_weight_rot[t] : 0.0;
                    trial_merit += wr * huber_val(v3_norm(er), max_rot_step);
                }
            }
            for (int fp = 0; fp < n_floor_pts; ++fp) {
                int b = floor_bone[fp];
                if (b < 0 || b >= n_bones) continue;
                double off_w[3];
                mat3_mul_v3(&w_rot[b * 9], &floor_local_offset[fp * 3], off_w);
                double clear = (w_pos[b * 3 + 2] + off_w[2]) - (floor_z + (floor_radius ? floor_radius[fp] : 0.0));
                if (clear < 0.0) trial_merit += 0.5 * 1e8 * clear * clear;
            }
            if (n_capsules > 0 && n_col_pairs > 0) {
                for (int c = 0; c < n_capsules; ++c) {
                    int cb = cap_bone[c];
                    if (cb < 0 || cb >= n_bones) continue;
                    double oa[3], ob[3];
                    mat3_mul_v3(&w_rot[cb * 9], &cap_a_local[c * 3], oa);
                    mat3_mul_v3(&w_rot[cb * 9], &cap_b_local[c * 3], ob);
                    for (int k = 0; k < 3; ++k) {
                        cap_a_w[c * 3 + k] = w_pos[cb * 3 + k] + oa[k];
                        cap_b_w[c * 3 + k] = w_pos[cb * 3 + k] + ob[k];
                    }
                }
                for (int cp = 0; cp < n_col_pairs; ++cp) {
                    int pb = col_point_bone[cp], ci = col_capsule_idx[cp];
                    if (pb < 0 || pb >= n_bones || ci < 0 || ci >= n_capsules) continue;
                    double op[3], pw[3], qw[3], diff[3];
                    mat3_mul_v3(&w_rot[pb * 9], &col_point_local[cp * 3], op);
                    for (int k = 0; k < 3; ++k) pw[k] = w_pos[pb * 3 + k] + op[k];
                    closest_pt_segment(pw, &cap_a_w[ci * 3], &cap_b_w[ci * 3], qw);
                    v3_sub(pw, qw, diff);
                    double clear = v3_norm(diff) - (cap_radius[ci] + (col_point_radius ? col_point_radius[cp] : 0.0));
                    if (clear < 0.0) trial_merit += 0.5 * 5e5 * clear * clear;
                }
            }

            if (trial_merit < best_merit + 1e-9) {
                best_merit = trial_merit;
                best_alpha = alpha;
                break;
            }
            alpha *= 0.5;
        }

        if (best_alpha == 0.0) {
            /* No descent step improved the nonlinear merit: cleanly saturate at current pose */
            memcpy(root_pos, saved_rpos, 3 * sizeof(double));
            memcpy(root_quat, saved_rquat, 4 * sizeof(double));
            if (saved_q) memcpy(q, saved_q, (size_t)n_dofs * sizeof(double));
            free(saved_q);
            break;
        }
        free(saved_q);

        if (best_alpha * max_dq_abs < 1e-6) {
            break;
        }
    }

    /* Final FK & exact post-solve residual measurement */
    compute_fk(
        n_bones, parent_idx, joint_type, dof_offset, dof_count, dof_axis,
        rest_pos, rest_quat, root_pos, root_quat, q,
        w_pos, w_rot, w_quat, dof_u
    );

    max_l2_pos_err = 0.0;
    max_l3_pos_err = 0.0;
    max_rot_err = 0.0;
    for (int t = 0; t < n_tasks; ++t) {
        int b = task_bone[t];
        if (b < 0 || b >= n_bones) continue;
        int tt = task_type[t];
        double off_w[3], p_eff[3];
        mat3_mul_v3(&w_rot[b * 9], &task_local_offset[t * 3], off_w);
        p_eff[0] = w_pos[b * 3 + 0] + off_w[0];
        p_eff[1] = w_pos[b * 3 + 1] + off_w[1];
        p_eff[2] = w_pos[b * 3 + 2] + off_w[2];

        if (tt == FBIK_TASK_POS_L3 || tt == FBIK_TASK_FRAME6D_L3) {
            double ep[3];
            v3_sub(&task_target_pos[t * 3], p_eff, ep);
            double en = v3_norm(ep);
            if (en > max_l3_pos_err) max_l3_pos_err = en;
        }
        if (tt == FBIK_TASK_POS_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
            double ep[3];
            v3_sub(&task_target_pos[t * 3], p_eff, ep);
            double en = v3_norm(ep);
            if (en > max_l2_pos_err) max_l2_pos_err = en;
        }
        if (tt == FBIK_TASK_ROT_L3 || tt == FBIK_TASK_FRAME6D_L3 ||
            tt == FBIK_TASK_ROT_L2_ANCHOR || tt == FBIK_TASK_FRAME6D_L2_ANCHOR) {
            double er[3];
            rot_error_world(&task_target_quat[t * 4], &w_quat[b * 4], er);
            double en = v3_norm(er);
            if (en > max_rot_err) max_rot_err = en;
        }
    }

    min_floor_clear = 1e6;
    for (int fp = 0; fp < n_floor_pts; ++fp) {
        int b = floor_bone[fp];
        if (b < 0 || b >= n_bones) continue;
        double off_w[3];
        mat3_mul_v3(&w_rot[b * 9], &floor_local_offset[fp * 3], off_w);
        double pz = w_pos[b * 3 + 2] + off_w[2];
        double clear = pz - (floor_z + (floor_radius ? floor_radius[fp] : 0.0));
        if (clear < min_floor_clear) min_floor_clear = clear;
    }

    min_self_col_clear = 1e6;
    if (n_capsules > 0 && n_col_pairs > 0) {
        for (int c = 0; c < n_capsules; ++c) {
            int cb = cap_bone[c];
            if (cb < 0 || cb >= n_bones) continue;
            double oa[3], ob[3];
            mat3_mul_v3(&w_rot[cb * 9], &cap_a_local[c * 3], oa);
            mat3_mul_v3(&w_rot[cb * 9], &cap_b_local[c * 3], ob);
            for (int k = 0; k < 3; ++k) {
                cap_a_w[c * 3 + k] = w_pos[cb * 3 + k] + oa[k];
                cap_b_w[c * 3 + k] = w_pos[cb * 3 + k] + ob[k];
            }
        }
        for (int cp = 0; cp < n_col_pairs; ++cp) {
            int pb = col_point_bone[cp], ci = col_capsule_idx[cp];
            if (pb < 0 || pb >= n_bones || ci < 0 || ci >= n_capsules) continue;
            double op[3], pw[3], qw[3], diff[3];
            mat3_mul_v3(&w_rot[pb * 9], &col_point_local[cp * 3], op);
            for (int k = 0; k < 3; ++k) pw[k] = w_pos[pb * 3 + k] + op[k];
            closest_pt_segment(pw, &cap_a_w[ci * 3], &cap_b_w[ci * 3], qw);
            v3_sub(pw, qw, diff);
            double clear = v3_norm(diff) - (cap_radius[ci] + (col_point_radius ? col_point_radius[cp] : 0.0));
            if (clear < min_self_col_clear) min_self_col_clear = clear;
        }
    }

    if (out_world_pos) memcpy(out_world_pos, w_pos, (size_t)(n_bones * 3) * sizeof(double));
    if (out_world_quat) memcpy(out_world_quat, w_quat, (size_t)(n_bones * 4) * sizeof(double));
    if (out_stats) {
        out_stats[0] = (double)iters_done;
        out_stats[1] = (double)daqp_total_iters;
        out_stats[2] = max_l2_pos_err;
        out_stats[3] = max_l3_pos_err;
        out_stats[4] = max_rot_err;
        out_stats[5] = min_floor_clear;
        out_stats[6] = min_self_col_clear;
        out_stats[7] = (double)soft_fallback_count;
    }

    free(w_pos); free(w_rot); free(w_quat); free(dof_u);
    free(H); free(f); free(Jp); free(Jr); free(Jcom); free(Jlook);
    free(A); free(bu); free(bl); free(sense); free(rho_row); free(dq);
    free(cap_a_w); free(cap_b_w);
    return 1;
}

/* ---------------- Reserved M2 (v0.7.0) Pure C99 Residual MLP Inference ---------------- */

static inline float fast_gelu(float x) {
    /* Tanh approximation of GELU for fast AVX2 vectorization */
    const float c = 0.7978845608f;
    float x3 = x * x * x;
    return 0.5f * x * (1.0f + tanhf(c * (x + 0.044715f * x3)));
}

/*
 * Evaluate a stacked residual MLP (in -> hidden -> N residual blocks -> out) in pure C99.
 * Zero external runtime dependencies (no ONNX / PyTorch required at runtime).
 */
FBIK_EXPORT int fbik_mlp_forward(
    int in_dim,
    int hidden_dim,
    int out_dim,
    int n_blocks,
    const float *x_in,
    const float *w_in,    /* hidden_dim x in_dim */
    const float *b_in,    /* hidden_dim */
    const float *w_blk1,  /* n_blocks x hidden_dim x hidden_dim */
    const float *b_blk1,  /* n_blocks x hidden_dim */
    const float *w_blk2,  /* n_blocks x hidden_dim x hidden_dim */
    const float *b_blk2,  /* n_blocks x hidden_dim */
    const float *w_out,   /* out_dim x hidden_dim */
    const float *b_out,   /* out_dim */
    float *y_out          /* out_dim */
) {
    if (in_dim <= 0 || hidden_dim <= 0 || out_dim <= 0 || n_blocks < 0 ||
        !x_in || !w_in || !b_in || !w_out || !b_out || !y_out) {
        return -1;
    }
    float *h = (float *)malloc((size_t)hidden_dim * sizeof(float));
    float *tmp = (float *)malloc((size_t)hidden_dim * sizeof(float));
    if (!h || !tmp) {
        free(h);
        free(tmp);
        return -2;
    }

    for (int i = 0; i < hidden_dim; ++i) {
        const float *row = &w_in[i * in_dim];
        float s = b_in[i];
        for (int j = 0; j < in_dim; ++j) s += row[j] * x_in[j];
        h[i] = fast_gelu(s);
    }

    size_t mat_sz = (size_t)hidden_dim * (size_t)hidden_dim;
    for (int blk = 0; blk < n_blocks; ++blk) {
        const float *w1 = &w_blk1[(size_t)blk * mat_sz];
        const float *b1 = &b_blk1[(size_t)blk * (size_t)hidden_dim];
        const float *w2 = &w_blk2[(size_t)blk * mat_sz];
        const float *b2 = &b_blk2[(size_t)blk * (size_t)hidden_dim];
        for (int i = 0; i < hidden_dim; ++i) {
            const float *row = &w1[i * hidden_dim];
            float s = b1[i];
            for (int j = 0; j < hidden_dim; ++j) s += row[j] * h[j];
            tmp[i] = fast_gelu(s);
        }
        for (int i = 0; i < hidden_dim; ++i) {
            const float *row = &w2[i * hidden_dim];
            float s = b2[i];
            for (int j = 0; j < hidden_dim; ++j) s += row[j] * tmp[j];
            h[i] += s;
        }
    }

    for (int i = 0; i < out_dim; ++i) {
        const float *row = &w_out[i * hidden_dim];
        float s = b_out[i];
        for (int j = 0; j < hidden_dim; ++j) s += row[j] * h[j];
        y_out[i] = s;
    }

    free(h);
    free(tmp);
    return 1;
}
