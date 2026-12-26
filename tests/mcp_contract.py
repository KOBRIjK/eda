"""Public MCP contracts. Only names, schemas and hints, never settings or user data."""
import json
from pathlib import Path


# One reviewed tools/list input per name, including nested definitions and defaults.
# Compare every registration against the file, never against another running server.
INPUTS = json.loads(Path(__file__).with_name('mcp_inputs.json').read_text(encoding='utf-8'))
READ = dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
RECEIVE = dict(READ, readOnlyHint=False)
EDIT = dict(RECEIVE, destructiveHint=True)
EXTERNAL_READ = dict(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
ADD = dict(EXTERNAL_READ, readOnlyHint=False, idempotentHint=False)
REPLACE = dict(ADD, destructiveHint=True)

PANTRY = {
    'pantry_status': READ, 'list_stock': READ, 'stock_history': READ,
    'calculate_stock_nutrition': READ, 'receive_stock': RECEIVE,
    'change_stock': EDIT, 'set_stock_nutrition': EDIT,
}
MEALS = {
    'meals_status': READ, 'get_meal': READ, 'list_meals': READ, 'save_meals': EDIT,
    'get_recipe': READ, 'list_recipes': READ, 'preview_recipe': READ,
    'save_recipe': EDIT, 'save_recipe_portion': EDIT,
    'get_nutrition_goals': READ, 'set_nutrition_goals': EDIT,
}
FATSECRET = {
    'search_foods': EXTERNAL_READ, 'get_food': EXTERNAL_READ, 'get_diary': EXTERNAL_READ,
    'get_weights': EXTERNAL_READ, 'add_food': ADD, 'delete_food': REPLACE, 'update_weight': REPLACE,
}
LAVKA = dict.fromkeys((
    'lavka_status', 'set_location', 'list_addresses', 'use_address', 'set_delivery_address',
    'search_products', 'get_product', 'list_categories', 'get_category_group', 'get_category_products',
    'view_cart', 'add_to_cart', 'update_cart_item', 'clear_cart', 'active_orders',
    'order_history', 'get_order',
))
ACCESS = {'account_status': None}
DATA = {**ACCESS, **PANTRY, **MEALS, 'get_food_preferences': READ, 'preview_recipe_variants': READ}
TOOLS = {
    'pantry': dict.fromkeys([*PANTRY, 'backup_pantry']),
    'meals': dict.fromkeys(MEALS),
    'fatsecret': FATSECRET,
    'lavka': LAVKA,
    'access': ACCESS,
    'data': DATA,
    'personal': {**DATA, **FATSECRET, 'fatsecret_status': EXTERNAL_READ},
}


def assert_tools(mode, tools):
    expected = TOOLS[mode]
    names = sorted(t['name'] for t in tools)
    assert names == sorted(expected), f'{mode} tools/list got {names}, expected {sorted(expected)}'
    for tool in tools:
        name = tool['name']
        assert tool['inputSchema'] == INPUTS[name], f'{mode} {name} inputSchema'
        assert tool.get('annotations') == expected[name], f'{mode} {name} annotations'
        output = None
        if mode == 'lavka':
            output = dict(additionalProperties=True, title=name + 'DictOutput', type='object')
        assert tool.get('outputSchema') == output, f'{mode} {name} outputSchema'


def text_result(result):
    """Unpack the single JSON text block returned by the shared Eda tools."""
    assert set(result) == {'content', 'isError'} and result['isError'] is False
    block, = result['content']
    assert set(block) == {'type', 'text'} and block['type'] == 'text'
    return json.loads(block['text'])
