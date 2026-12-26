"""Read the active profile in one request-scoped snapshot, never from preview input."""
from collections import defaultdict

import psycopg

from eda_menu_preferences import Food, Profile, check_menu
from eda_nutrition_goals import read_portion
from eda_products import diet_catalog_available, diet_choices, diet_lists
from eda_users import bind_user, storage_connection


def _foods(c, ids):
    # Only the canonical personal product determines the food. An alias can still
    # carry a previous food_id after a merge, which must not grant a second match.
    aliases, products = defaultdict(list), defaultdict(dict)
    for row in c.execute("""
            SELECT p.food_id::text, p.product_id, p.revision, a.name
            FROM products p JOIN products a ON a.user_id=p.user_id AND coalesce(a.alias_of, a.product_id)=p.product_id
            WHERE p.user_id=current_setting('eda.user_id')::uuid AND p.alias_of IS NULL
              AND p.food_id=ANY(%s::uuid[])
            """, (ids,)):
        aliases[row['food_id']].append(row['name'])
        products[row['food_id']][row['product_id']] = row['revision']
    # K1 is optional. Only current, confirmed links in this profile supply aliases.
    # A name such as "pepper" that denotes several concepts is not an alias proof.
    if c.execute("""SELECT to_regclass(format('%I.culinary_links', current_schema())) IS NOT NULL
                    AS installed""").fetchone()['installed']:
        for row in c.execute("""
                SELECT l.food_id::text, n.name
                FROM culinary_links l JOIN culinary_forms f USING (form_id)
                JOIN culinary_names n USING (ingredient_id)
                WHERE l.status='confirmed' AND l.food_id=ANY(%s::uuid[]) AND NOT EXISTS (
                    SELECT 1 FROM culinary_names other
                    WHERE other.name_key=n.name_key AND other.ingredient_id<>n.ingredient_id
                )
                """, (ids,)):
            aliases[row['food_id']].append(row['name'])
    rows = c.execute("""
        WITH RECURSIVE tree AS (
            SELECT category_id, ARRAY[category_id::text] AS ids FROM food_categories WHERE parent_id IS NULL
            UNION ALL
            SELECT ch.category_id, tree.ids || ch.category_id::text
            FROM food_categories ch JOIN tree ON ch.parent_id=tree.category_id
        )
        SELECT f.food_id::text, f.name, f.revision, tree.ids
        FROM catalog_foods f JOIN tree USING (category_id) WHERE f.food_id=ANY(%s::uuid[])
    """, (ids,))
    return {row['food_id']: Food(row['name'], row['revision'], tuple(row['ids']),
                                 tuple(aliases[row['food_id']]), products[row['food_id']]) for row in rows}


def current_profile(c, ids, for_mcp, read_goals=None):
    lists = diet_lists(c, for_mcp=for_mcp)
    if not lists or not diet_catalog_available(c):
        return None
    if not c.execute("""
            SELECT row_security_active(to_regclass(format('%I.products', current_schema())))
               AND row_security_active(to_regclass(format('%I.catalog_foods', current_schema())))
               AND row_security_active(to_regclass(format('%I.food_categories', current_schema())))
               AND (to_regclass(format('%I.culinary_links', current_schema())) IS NULL OR
                    row_security_active(to_regclass(format('%I.culinary_decisions', current_schema())))) AS ready
            """).fetchone()['ready']:
        return None
    try:
        goals = (read_goals or read_portion)(c)
    except (ValueError, PermissionError):
        # Never propose an unconstrained portion when saved limits cannot be verified.
        return None
    return Profile(lists, diet_choices(c), _foods(c, ids), goals)


def _check_current(catalog, request, compositions, *, for_mcp, read_goals, dish, tags, ratios, scale_recipe):
    ids = {option['food_id'] for option in catalog['options']}
    ids.update(key[0] for key in compositions)
    ids.update(key[0] for composition in compositions.values() for key in composition.parts)
    try:
        with storage_connection(None, None, snapshot=True) as c:
            bind_user(c)
            profile = current_profile(c, sorted(ids), for_mcp, read_goals)
    except psycopg.Error:
        # Never pass database diagnostics or a partially checked profile to the client.
        profile = None
    return check_menu(profile, catalog, request, compositions, dish=dish, tags=tags,
                      ratios=ratios, scale_recipe=scale_recipe)


def check_mcp_menu(catalog, request, compositions, *, read_goals=None, dish=None, tags=(),
                   ratios=(), scale_recipe=False):
    """Internal MCP adapter. Recheck consent on every call, including after optimization."""
    return _check_current(catalog, request, compositions, for_mcp=True, read_goals=read_goals,
                          dish=dish, tags=tags, ratios=ratios, scale_recipe=scale_recipe)


def check_account_menu(catalog, request, compositions, *, read_goals=None, dish=None, tags=(),
                       ratios=(), scale_recipe=False):
    """Authenticated cabinet only. Its own profile is readable independently of MCP sharing."""
    return _check_current(catalog, request, compositions, for_mcp=False, read_goals=read_goals,
                          dish=dish, tags=tags, ratios=ratios, scale_recipe=scale_recipe)


def _optimize(check, catalog, request, compositions, *, read_goals=None, name=None,
              ratios=(), scale_recipe=False, tolerances=None, previous_request=None):
    # Keep CP-SAT out of account startup and never hold a transaction while solving.
    from meals.optimizer import OptimizationResult, optimize_meal

    def refusal(status, issues):
        header = {key: request[key] for key in ('schema_version', 'input_version', 'request_id')}
        return OptimizationResult(dict(header, status=status, issues=issues), status)

    before = check(catalog, request, compositions, read_goals=read_goals)
    if before['status'] != 'ok':
        return refusal(before['status'], before['issues'])

    goals = before['goals']
    low, high = goals['minimum'], goals['maximum']
    bounds = {key: (low.get(key), high.get(key)) for key in low.keys() | high.keys()}
    ratios = tuple(ratios)
    prepared = dict(request, targets=goals['targets'])
    result = optimize_meal(prepared, catalog, name=name, ratios=ratios, scale_recipe=scale_recipe,
                           bounds=bounds, tolerances={**goals['tolerances'], **(tolerances or {})},
                           previous_request=previous_request)

    after = check(catalog, request, compositions, read_goals=read_goals, dish=result.response.get('dish'),
                  ratios=ratios, scale_recipe=scale_recipe)
    if after['status'] != 'ok':
        return refusal(after['status'], after['issues'])
    if after['goals'] != goals:
        return refusal('missing_data', [dict(field='targets', message='Цели изменились во время расчёта.',
                                             suggestion='Повторите подбор с актуальными целями.')])
    return result


def optimize_mcp_menu(catalog, request, compositions, **options):
    """Apply MCP consent and exclusions before and after the O1 calculation."""
    return _optimize(check_mcp_menu, catalog, request, compositions, **options)


def optimize_account_menu(catalog, request, compositions, **options):
    """Optimize a personal selection or replacement in the authenticated cabinet."""
    return _optimize(check_account_menu, catalog, request, compositions, **options)
