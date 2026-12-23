"""Frozen-pose equilibrium for selected external contacts (world metres).

Normals point toward the body. A patch replaces its representative point.
Each patch vertex can push and exert friction. There are no free contact
torques, tensile forces, joint strength constraints or assumed load splits.
"""
import math
from collections.abc import Mapping
import numpy as np

if __package__:
    from .support import _contact, _unit, _vec
else:
    from support import _contact, _unit, _vec


SIDES = 8
LIMIT = ("Gravity-only static snapshot of selected contacts. Ranges are independent "
         "extrema in body weights, not measured forces or a simultaneous load split. "
         "Nonplanar bounds use an inscribed friction pyramid. No motion inference.")


def _prepare(contacts):
    selected = []
    for raw in contacts:
        if not isinstance(raw, Mapping) or type(raw.get('bearing', True)) is not bool:
            raise ValueError('invalid_contact')
        if not raw.get('bearing', True):
            continue
        if raw.get('mode', raw.get('intent')) in ('slide', 'grip'):
            raise ValueError('sliding_or_grasp_force_unsupported')
        contact = _contact(raw)
        key = contact.get('id')
        if not isinstance(key, str) or not key:
            raise ValueError('missing_contact_id')
        mu = raw.get('mu')
        if (not isinstance(mu, (float, int, np.floating, np.integer)) or isinstance(mu, bool)
                or not math.isfinite(mu) or mu < 0):
            raise ValueError('missing_or_invalid_mu')
        selected.append((key, np.asarray(contact['patch'] or [contact['point']]),
                         np.asarray(contact['normal']), float(mu)))
    return selected


def _rays(n, up, mu, outer, sides=SIDES):
    if mu == 0:
        return n[None, :]
    # Align one edge with the tangential component of gravity on a slope.
    u = up - (up @ n) * n
    if np.linalg.norm(u) < 1.e-10:
        u = np.cross(n, np.eye(3)[np.argmin(abs(n))])
    u = u / np.linalg.norm(u)
    theta = np.arange(sides)[:, None] * (2 * np.pi / sides)
    if outer:
        # Put the outer facets through the inner vertices. The slope's
        # downhill direction then has the same limit in both tests.
        theta += np.pi / sides
        mu /= math.cos(math.pi / sides)
    return n + mu * (np.cos(theta) * u + np.sin(theta) * np.cross(n, u))


def _system(com, contacts, up, flat, outer=False, sides=SIDES):
    columns = []
    labels = []
    for key, points, n, mu in contacts:
        # With one horizontal plane, net tangent force and its moments
        # about both horizontal axes vanish. Every feasible normal split
        # can use zero friction, so vertical rays alone give exact bounds.
        rays = up[None, :] if flat else _rays(n, up, mu, outer, sides)
        forces = np.tile(rays, (len(points), 1))
        arms = np.repeat(points - com, len(rays), axis=0)
        columns.append(np.column_stack((forces, np.cross(arms, forces))))
        labels.extend([key] * len(forces))
    return np.vstack(columns).T, np.r_[up, np.zeros(3)], np.asarray(labels)


def _linprog_numpy(c, A_eq, b_eq, *, tol=1e-9):
    """Exact pure-NumPy two-phase simplex (Bland's anti-cycling rule) for min c^T x s.t. A_eq x = b_eq, x >= 0.

    Returns an object with .success, .status (0 optimal, 2 infeasible, 3 unbounded, 4 indeterminate),
    .x and .fun matching scipy.optimize.linprog conventions.
    """
    class _Res:
        def __init__(self, status, x=None, fun=None):
            self.status = status
            self.success = status == 0
            self.x = x
            self.fun = fun

    A = np.array(A_eq, dtype=float, copy=True)
    b = np.array(b_eq, dtype=float, copy=True)
    c = np.array(c, dtype=float, copy=True)
    m, n = A.shape
    if m == 0:
        if np.any(c < -tol):
            return _Res(3)
        return _Res(0, np.zeros(n), 0.0)
    for i in range(m):
        if b[i] < 0.0:
            A[i] = -A[i]
            b[i] = -b[i]

    def _pivot(tab, row, col):
        piv = tab[row, col]
        tab[row] /= piv
        for r in range(tab.shape[0]):
            if r != row and abs(tab[r, col]) > 0.0:
                tab[r] -= tab[r, col] * tab[row]

    def _run_simplex(tab, basis, n_vars, max_iter):
        rows = tab.shape[0] - 1
        for _ in range(max_iter):
            # Bland's rule: first strictly negative reduced cost enters
            rc = tab[-1, :n_vars]
            enter_cands = np.flatnonzero(rc < -1e-9)
            if len(enter_cands) == 0:
                return 0
            col = int(enter_cands[0])
            col_vals = tab[:rows, col]
            pos = np.flatnonzero(col_vals > 1e-10)
            if len(pos) == 0:
                return 3
            ratios = tab[pos, -1] / col_vals[pos]
            min_ratio = float(np.min(ratios))
            ties = pos[ratios <= min_ratio + 1e-10]
            leave_row = int(min(ties, key=lambda r: basis[r]))
            _pivot(tab, leave_row, col)
            basis[leave_row] = col
        return 4

    # Phase I: minimize sum of artificial variables
    tab = np.zeros((m + 1, n + m + 1), dtype=float)
    tab[:m, :n] = A
    tab[:m, n:n + m] = np.eye(m)
    tab[:m, -1] = b
    tab[-1, n:n + m] = 1.0
    basis = list(range(n, n + m))
    for i in range(m):
        tab[-1] -= tab[i]
    max_iter = max(250, 20 * (m + n))
    st1 = _run_simplex(tab, basis, n + m, max_iter)
    if st1 != 0:
        return _Res(st1)
    if tab[-1, -1] < -1e-6:
        return _Res(2)

    # Remove artificial variables from basis (or drop redundant zero rows)
    keep_rows = []
    for i in range(m):
        if basis[i] >= n:
            cands = np.flatnonzero(np.abs(tab[i, :n]) > 1e-9)
            if len(cands) > 0:
                col = int(cands[0])
                _pivot(tab, i, col)
                basis[i] = col
                keep_rows.append(i)
            elif abs(tab[i, -1]) > 1e-6:
                return _Res(2)
        else:
            keep_rows.append(i)

    m2 = len(keep_rows)
    if m2 == 0:
        if np.any(c < -tol):
            return _Res(3)
        return _Res(0, np.zeros(n), 0.0)

    tab2 = np.zeros((m2 + 1, n + 1), dtype=float)
    for new_i, old_i in enumerate(keep_rows):
        tab2[new_i, :n] = tab[old_i, :n]
        tab2[new_i, -1] = max(0.0, tab[old_i, -1])
    basis2 = [basis[i] for i in keep_rows]
    tab2[-1, :n] = c
    for i in range(m2):
        cb = c[basis2[i]]
        if abs(cb) > 0.0:
            tab2[-1] -= cb * tab2[i]

    st2 = _run_simplex(tab2, basis2, n, max_iter)
    if st2 != 0:
        return _Res(st2)
    x = np.zeros(n, dtype=float)
    for i in range(m2):
        x[basis2[i]] = max(0.0, float(tab2[i, -1]))
    return _Res(0, x, float(c @ x))


def assess_loads(com, contacts, gravity=(0., 0., -9.81), *, dynamic=False):
    """Check force and moment balance. Pass the *combined* system COM.

    Supply bearing contacts only, each with string id, point, normal and
    explicit nonnegative mu. Optional patch vertices lie on the fixed support.
    Repeated ids sum normal loads across patches. An unbounded maximum is None.
    Dynamic equilibrium requires inertial data unavailable in this interface.
    A feasible pose can still be at its tipping limit or physically unreachable.
    """
    def result(status, reason, bounds=None):
        return dict(status=status, reason=reason, normal_ranges_bw=bounds or {},
                    model=model, limitation=LIMIT)

    model = 'static_gravity'
    if dynamic is not False:
        return result('unknown', 'dynamic_inertia_unavailable')
    try:
        center = _vec(com, 'com')
        up = -_unit(gravity, 'gravity')
        selected = _prepare(contacts)
    except (ValueError, OverflowError, TypeError) as exc:
        return result('unknown', str(exc))
    if not selected:
        return result('unknown', 'no_selected_support')
    try:
        from scipy.optimize import linprog
        solver_fn = lambda obj, A_eq, b_eq: linprog(obj, A_eq=A_eq, b_eq=b_eq, bounds=(0., None), method='highs')
    except ImportError:
        solver_fn = lambda obj, A_eq, b_eq: _linprog_numpy(obj, A_eq, b_eq)
    flat = (all(np.linalg.norm(n - up) < 1.e-12 for _, _, n, _ in selected)
            and np.ptp(np.vstack([p for _, p, _, _ in selected]) @ up) < 1.e-10)
    # Refine only when inner and outer approximations disagree. Never
    # interpret an outer-cone solution alone as feasible.
    for sides in (SIDES, 2*SIDES, 4*SIDES):
        model = 'horizontal_static' if flat else f'static_friction_pyramid_{sides}'
        answer = _equilibrium(center, selected, up, flat, sides, solver_fn, result)
        if answer['reason'] != 'friction_boundary':
            break
    return answer


def _equilibrium(center, selected, up, flat, sides, solver_fn, result):
    A, b, labels = _system(center, selected, up, flat, sides=sides)

    def solve(objective):
        answer = solver_fn(objective, A, b)
        if answer.success and (not np.isfinite(answer.x).all() or answer.x.min() < -1.e-7 or
                               np.max(abs(A @ answer.x - b)) > 1.e-6):
            raise ValueError('unverified_equilibrium')
        return answer

    try:
        # Coefficients are normal forces, because each ray has n dot ray = 1.
        bounds = {}
        for key in dict.fromkeys(k for k, _, _, _ in selected):
            objective = (labels == key).astype(float)
            low = solve(objective)
            if low.status == 2:
                if not flat:
                    # Reject only if even a circumscribed pyramid cannot work.
                    A, b, labels = _system(center, selected, up, False, outer=True, sides=sides)
                    outer = solve(np.zeros(A.shape[1]))
                    if outer.status != 2:
                        return result('unknown', 'friction_boundary' if outer.success else 'solver_indeterminate')
                return result('infeasible', 'no_static_equilibrium')
            if not low.success:
                return result('unknown', 'solver_indeterminate')
            high = solve(-objective)
            if not high.success and high.status != 3:
                return result('unknown', 'solver_indeterminate')
            bounds[key] = [max(0., float(low.fun)), None if high.status == 3 else max(0., -float(high.fun))]
    except (ValueError, FloatingPointError, RuntimeError):
        return result('unknown', 'solver_indeterminate')
    return result('feasible', None, bounds)
