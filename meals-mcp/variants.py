"""Read-only, deterministic compositions for the three reviewed T1 templates."""
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from typing import Literal

import psycopg

from eda_culinary import MissingFactor, recipe_cards, recipe_option
from eda_menu_preferences import Composition, check_menu
from eda_menu_profile import current_profile
from eda_users import bind_user, storage_connection
from meals.nutrition import describe_portion, portion_totals
from meals.recipes import Option, Recipe, Role, Selection
from meals.verification import PortionCheck

RULES = json.loads(Path(__file__).with_name('variant_rules.json').read_text(encoding='utf-8'))
Template = Literal['oatmeal', 'omelet', 'poultry']


def _issue(field, message, suggestion, line_id=None):
    item = dict(field=field, message=message, suggestion=suggestion)
    if line_id:
        item['line_id'] = line_id
    return item


def _failure(status, issue):
    return dict(status=status, issues=[issue], variants=[])


def _rules(template_id, product_id):
    definition = deepcopy(RULES[template_id])
    for role in definition['roles']:
        weighed = role.pop('weighed', {})
        if product_id is None:
            role.update(weighed)
    return definition


def _check(profile, lines, version, roles):
    """Check P1 on the actual selection. No optimization or per-meal targets at this stage."""
    options = [line['option'] for line in lines]
    catalog = dict(input_version=version, options=options)
    requested = []
    for line in lines:
        role = roles[line['line_id']]
        requested.append(dict(line_id=role.line_id, option_id=line['option']['option_id'],
                              grams=line['grams'], quantity=line['quantity'], unit=line['unit'],
                              pinned=role.pinned, min=role.min, max=role.max, step=role.step))
    request = dict(input_version=version, ingredients=requested)
    # Only the reviewed, single-ingredient SR Legacy cards reach this point.
    facts = {(o['food_id'], o['food_revision']): Composition() for o in options}
    return check_menu(profile, catalog, request, facts)


def _bind(rules, cards, profile):
    """Build a validated T1 template, keeping missing roles and exclusions visible."""
    options, roles, issues = {}, [], []
    missing = []
    for role in rules['roles']:
        allowed = []
        line_id = role['line_id']
        fields = {k: v for k, v in role.items() if k in Role.model_fields}
        for form in role['forms']:
            try:
                option = recipe_option(cards.get(form), role)
            except ValueError as exc:
                if isinstance(exc, MissingFactor):
                    field, hint = 'grams', 'Уточните массу единицы или выберите взвешивание в граммах.'
                else:
                    field, hint = 'form_id', 'Проверьте связь в кулинарных группах и выберите подходящую форму.'
                issues.append(_issue(field, f'{form} · {exc}', hint, line_id))
                continue
            # Reuse T1 decimal, unit and step validation even for the first candidate.
            candidate = Option(group=role['group'], **{k: option[k] for k in Option.model_fields if k != 'group'})
            single = Role(**fields, options=[candidate])
            line = single.select(single.base())
            line['option'] = option
            decision = _check(profile, [line], 'candidate', {line_id: single})
            if decision['status'] != 'ok':
                issues.extend(decision['issues'])
                continue
            allowed.append(candidate)
            options[option['option_id']] = option
        if allowed:
            roles.append(Role(**fields, options=allowed))
        elif role['required']:
            missing.append(line_id)
    template = None if missing else Recipe.model_validate(dict(rules, roles=roles))
    return template, options, issues, missing


def _selections(template):
    # All combinations at base quantities, including omission of optional ingredients.
    groups = []
    for role in template.roles:
        choices = [role.base().model_copy(update={'option_id': o.option_id}) for o in role.options]
        if not role.required:
            choices.append(None)
        groups.append(choices)
    for combination in product(*groups):
        yield [item for item in combination if item is not None]


def _replace(template, items, replacement):
    template.compose(items)
    role = next((r for r in template.roles if r.line_id == replacement.line_id), None)
    if role is None or role.pinned:
        raise ValueError('Неизвестная или закреплённая роль')
    return [item for item in items if item.line_id != replacement.line_id] + [replacement]


def preview(c, template_id, *, for_mcp, product_id=None, items=None, input_version=None, replacement=None):
    """Use one bound, read-only snapshot for K1, profile constraints and each complete composition."""
    if product_id is not None and (not product_id.strip() or template_id == 'poultry'):
        raise ValueError('Личная карточка нужна только для молока в мл или яйца в штуках.')
    rules = _rules(template_id, product_id)
    forms = [form for role in rules['roles'] for form in role['forms']]
    ready = c.execute("""
        SELECT to_regclass(format('%I.culinary_links', current_schema())) IS NOT NULL
            AND row_security_active(to_regclass(format('%I.culinary_decisions', current_schema())))
            AND row_security_active(to_regclass(format('%I.products', current_schema())))
            AND row_security_active(to_regclass(format('%I.catalog_foods', current_schema()))) AS ready
    """).fetchone()['ready']
    if not ready:
        return _failure('missing_data', _issue('catalog', 'Недоступен кулинарный справочник.',
                                               'Проверьте настройку справочника и доступ профиля.'))
    cards = recipe_cards(c, forms, product_id)
    ids = [str(row['food_id']) for row in cards.values() if row['food_id']]
    profile = current_profile(c, ids, for_mcp)
    if not profile:
        return _failure('missing_data', _issue('preferences', 'Правила питания профиля недоступны.',
                                               'Проверьте настройки в разделе «Моё питание».'))
    template, options, issues, missing = _bind(rules, cards, profile)
    if template is None:
        unresolved = any(i['line_id'] in missing and i['field'] not in ('allergies', 'unwanted') for i in issues)
        return dict(status='missing_data' if unresolved else 'infeasible', unfilled_roles=missing,
                    template_id=template_id, issues=issues, variants=[])
    snapshot = json.dumps([rules, options, profile.goals.revision], ensure_ascii=False, separators=(',', ':'))
    version = sha256(snapshot.encode()).hexdigest()
    if (items is not None or replacement is not None or input_version is not None) and input_version != version:
        return _failure('missing_data', _issue('input_version', 'Нужна актуальная версия состава.',
                                               'Получите варианты заново без параметров замены.'))
    if replacement is not None:
        if items is None:
            raise ValueError('Для замены нужен полный исходный состав.')
        items = _replace(template, items, replacement)

    variants = []
    roles = {role.line_id: role for role in template.roles}
    selections = _selections(template) if items is None else [items]
    for selection in selections:
        lines = template.compose(selection)
        for line in lines:
            line['option'] = deepcopy(options[line['option']['option_id']])
        decision = _check(profile, lines, version, roles)
        if decision['status'] != 'ok':
            issues.extend(decision['issues'])
            continue
        # T2 has no target deviations. Apply the same exact limits as O2 to the full portion.
        result = portion_totals([dict(grams=line['grams'], nutrition=line['option']['nutrition']) for line in lines])
        if result is None:
            return _failure('missing_data', _issue('nutrition', 'Неизвестны КБЖУ порции.', 'Проверьте состав.'))
        totals, estimated = result
        check = PortionCheck()
        check.check_bounds(totals, profile.goals.bounds())
        if check.violations:
            issues.extend(check.violations)
            continue
        variants.append(dict(name=template.name, ingredients=lines, nutrition=describe_portion(totals, estimated)))
    return dict(schema_version=1, input_version=version, template_id=template_id, rules=rules,
                status='ok' if variants else 'infeasible', variants=variants, issues=issues, unfilled_roles=[])


def preview_recipe_variants(template_id: Template, product_id: str | None = None,
                            items: list[Selection] | None = None, input_version: str | None = None,
                            replacement: Selection | None = None) -> dict:
    """Составы и КБЖУ без записи. По умолчанию взвешивать в граммах. Для мл молока или штук яиц нужен
    точный product_id с массой единицы. Для проверки передать input_version и полный items с line_id,
    option_id, quantity, unit из варианта. Для замены добавить одну строку replacement."""
    try:
        with storage_connection(None, None, snapshot=True) as c:
            bind_user(c)
            return preview(c, template_id, for_mcp=True, product_id=product_id, items=items,
                           input_version=input_version, replacement=replacement)
    except (psycopg.Error, PermissionError):
        return _failure('missing_data', _issue('catalog', 'Не удалось прочитать данные профиля.',
                                               'Проверьте доступ и повторите предпросмотр.'))
