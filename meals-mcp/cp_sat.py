"""Bounded CP-SAT search for one portion. Quantities, labels and targets use millionths."""
from dataclasses import dataclass
from math import gcd
from time import monotonic

from ortools.sat.python import cp_model

from .nutrition import NUTRIENTS

SCALE = 10**6
TENTH = SCALE // 10
WEIGHTS = {'calories_kcal': 1, 'protein_g': 4, 'fat_g': 9, 'carbs_g': 4}


@dataclass(frozen=True)
class Ingredient:
    line_id: str
    minimum: int
    maximum: int
    step: int
    initial: int
    pinned: bool
    whole: bool
    grams_per_unit: int
    label: dict[str, int]

    @property
    def initial_grams(self):
        return self.initial * self.grams_per_unit // SCALE

    @property
    def maximum_grams(self):
        return self.maximum * self.grams_per_unit // SCALE


@dataclass(frozen=True)
class Solution:
    status: str
    quantities: dict[str, int]
    objective: tuple[int, int] | None = None


def _search(model, primary, secondary, time_limit_ms):
    """Never discard an incumbent or spend a second full budget breaking ties."""
    deadline = monotonic() + time_limit_ms / 1000
    best = None
    for objective in (primary, secondary):
        model.minimize(objective)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        remaining = deadline - monotonic()
        status = cp_model.UNKNOWN
        if remaining > 0:
            solver.parameters.max_time_in_seconds = remaining
            status = solver.solve(model)
        if status == cp_model.UNKNOWN:
            return ('feasible', best) if best is not None else ('timeout', None)
        if status == cp_model.INFEASIBLE and best is None:
            return 'infeasible', None
        if status == cp_model.FEASIBLE:
            return 'feasible', solver
        if status != cp_model.OPTIMAL:
            raise ValueError('Некорректная модель CP-SAT. Проверьте диапазоны и точность величин.')
        if best is None:
            model.add(primary == solver.value(primary))
        best = solver
    return 'optimal', best


def _amount(model, line):
    # The grid starts at min, not zero. Intersect it with the whole-unit grid
    # and with masses representable in the v1 response (six decimal places).
    last = max(0, (line.maximum - line.minimum) // line.step)
    steps = model.new_int_var(0, last, 'steps_' + line.line_id)
    quantity = line.minimum + line.step * steps
    model.add(quantity <= line.maximum)
    if line.pinned:
        model.add(quantity == line.initial)
    if line.whole:
        units = model.new_int_var(0, line.maximum // SCALE, 'units_' + line.line_id)
        model.add(quantity == units * SCALE)
    factor = line.grams_per_unit
    divisor = gcd(factor, SCALE)
    upper = line.maximum_grams
    grams = model.new_int_var(0, upper, 'mass_' + line.line_id)
    model.add(grams * (SCALE // divisor) == quantity * (factor // divisor))
    change = model.new_int_var(0, max(upper, line.initial_grams), 'change_' + line.line_id)
    model.add_abs_equality(change, grams - line.initial_grams)
    return quantity, grams, change


def _proportions(model, lines, masses, ratios, scale_recipe):
    for left, right, low, high in ratios:
        for factor, lower in ((low, True), (high, False)):
            divisor = gcd(SCALE, factor)
            a = masses[left] * (SCALE // divisor)
            b = masses[right] * (factor // divisor)
            model.add(a >= b if lower else a <= b)
    if scale_recipe:
        anchor = next((line for line in lines if line.initial_grams), None)
        for line in lines:
            if not line.initial_grams:
                model.add(masses[line.line_id] == 0)
            elif line is not anchor:
                divisor = gcd(line.initial_grams, anchor.initial_grams)
                model.add(masses[line.line_id] * (anchor.initial_grams // divisor)
                          == masses[anchor.line_id] * (line.initial_grams // divisor))


def _target(model, key, lines, masses, target, tolerance, lower, upper):
    # Reduce common powers of ten before multiplying. The numerator represents
    # the complete portion, so there is no rounding per gram, step or ingredient.
    divisor = gcd(SCALE, *(line.label[key] for line in lines))
    coefficients = {line.line_id: line.label[key] // divisor for line in lines}
    maximum = sum(line.maximum_grams * coefficients[line.line_id] for line in lines)
    if maximum > cp_model.INT_MAX // 2:
        raise ValueError('Слишком широкий диапазон КБЖУ для точного расчёта CP-SAT.')
    numerator = sum(masses[i] * c for i, c in coefficients.items())
    denominator = 100 * (SCALE // divisor)  # ratio gives millionths of kcal or g
    if lower is not None:
        model.add(numerator >= lower * denominator if lower * denominator <= maximum else False)
    if upper is not None and upper * denominator < maximum:
        model.add(numerator <= upper * denominator)

    # ROUND_HALF_UP on nonnegative totals, exactly as in nutrition.portion.
    step = TENTH * denominator
    last = (maximum + step // 2) // step
    tenths = model.new_int_var(0, last, key)
    model.add_linear_constraint(numerator - tenths * step, -(step // 2), step // 2 - 1)
    error = model.new_int_var(0, max(target, last * TENTH), 'error_' + key)
    delta = tenths * TENTH - target
    model.add_max_equality(error, [0, delta - tolerance, -delta - tolerance])
    return error * WEIGHTS[key]


def solve_portion(lines, targets, bounds, tolerances, ratios, scale_recipe, time_limit_ms):
    model = cp_model.CpModel()
    quantities, masses, changes = {}, {}, []
    for line in lines:
        quantity, grams, change = _amount(model, line)
        quantities[line.line_id] = quantity
        masses[line.line_id] = grams
        changes.append(change)
    model.add(sum(masses.values()) > 0)
    _proportions(model, lines, masses, ratios, scale_recipe)
    primary = sum(_target(model, key, lines, masses, targets[key], tolerances.get(key, 0),
                          *bounds.get(key, (None, None))) for key in NUTRIENTS)
    secondary = sum(changes)
    status, solver = _search(model, primary, secondary, time_limit_ms)
    if solver is None:
        return Solution(status, {})
    return Solution(status, {key: solver.value(q) for key, q in quantities.items()},
                    (solver.value(primary), solver.value(secondary)))
