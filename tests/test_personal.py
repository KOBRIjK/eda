"""Only disposable PostgreSQL schemas, synthetic identities and intercepted HTTP."""
import asyncio
import json
import threading
from urllib.parse import parse_qs
from unittest.mock import patch

import anyio
import httpx
import psycopg
import pytest
import requests
from psycopg.types.json import Jsonb

from eda_access import METADATA, create_mcp
from eda_fatsecret_setup import enable_fatsecret
from eda_invites import enable_data
from eda_state import fatsecret_profile, load_state, save_fatsecret_token, save_state
from eda_users import as_user
from mcp_contract import assert_tools, text_result
from test_access import CONFIG, MAIL, RESOURCE, access, database, offline_signer
from test_menu_contract import menu_examples, menu_schema
from test_menu_preferences import install_preview, preview

ORIGIN = RESOURCE.removesuffix('/mcp')
SCOPES = 'eda:access eda:data eda:fatsecret'
OWNER = 'owner@example.invalid'


def grant(label):
    return {'oauth_token': label, 'oauth_token_secret': 'fixture-only'}


@pytest.fixture
def personal(access, monkeypatch):
    d = access
    d.manage('invite')
    d.manage('invite-owner', OWNER)
    save_state('fatsecret_credentials', {'consumer_key': 'fixture', 'consumer_secret': 'fixture'})
    save_state('fatsecret_token', grant('fixture-owner'))
    save_state('fatsecret_weight_defaults', {'goal_weight_kg': 77})
    save_state('lavka_config', {'unrelated': 'not-for-sharing'})
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_fatsecret(c, d.oauth_role)
        enable_fatsecret(c, d.oauth_role)
    d.app = create_mcp(CONFIG, data_dsn=d.login, connect_path='/test/connect')
    d.sign = offline_signer(d.app, monkeypatch)
    d.friend = d.sign(scope=SCOPES)
    d.local = d.sign(scope=SCOPES, email=OWNER, sub='owner')
    return d


async def call(client, headers, name, fail=False, **args):
    response = await client.post('/mcp', headers=headers, json={
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': name, 'arguments': args}})
    assert response.status_code == 200
    assert all(value not in response.text for value in
               ['fixture-owner', 'fixture-friend', 'fixture-only', 'not-for-sharing', 'oauth_token'])
    result = response.json()['result']
    assert result['isError'] is fail, name
    if not fail:
        return text_result(result)


def exercise(d, test):
    async def run():
        async with d.app.app.router.lifespan_context(d.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=d.app), base_url=ORIGIN,
                                         headers={'Accept': 'application/json, text/event-stream'}) as client:
                await test(client)
    asyncio.run(run())


def response(body):
    reply = requests.Response()
    reply.status_code = 200
    reply._content = body.encode()
    return reply


def test_catalog_choices_require_sharing_and_follow_current_names(personal):
    from psycopg import sql
    from eda_products import enable_products
    from eda_users import bind_user

    d = personal

    async def check(client):
        tool = 'get_food_preferences'
        # Admit both profiles. The real form and schema are tested in eda-web.
        for headers in (d.friend, d.local):
            assert await call(client, headers, tool) == {'available': False}
        with psycopg.connect(d.admin) as c:
            c.execute(sql.SQL("""
                CREATE TABLE eda_food_preferences(user_id uuid PRIMARY KEY, allergies text[],
                    preferences text[], unwanted text[], share_mcp boolean);
                ALTER TABLE eda_food_preferences ENABLE ROW LEVEL SECURITY;
                CREATE POLICY own ON eda_food_preferences USING (user_id=current_setting('eda.user_id')::uuid);
                GRANT SELECT ON eda_food_preferences TO {};
                INSERT INTO eda_food_preferences SELECT id, ARRAY['Ручной пункт'], ARRAY[]::text[],
                    ARRAY[]::text[], local_owner FROM users
            """).format(sql.Identifier(d.oauth_role)))
            enable_products(c, d.oauth_role)
        with as_user(d.owner), psycopg.connect(d.login) as c:
            bind_user(c)
            c.execute("""INSERT INTO eda_food_choices(list_name, category_id)
                         SELECT 'allergies', category_id FROM food_categories WHERE name='Сыры'""")
            c.execute("""INSERT INTO eda_food_choices(list_name, food_id)
                         SELECT 'preferences', food_id FROM catalog_foods WHERE name='Банан'""")
            with pytest.raises(psycopg.errors.UniqueViolation), c.transaction():
                c.execute("""INSERT INTO eda_food_choices(list_name, food_id)
                             SELECT 'unwanted', food_id FROM catalog_foods WHERE name='Банан'""")
            with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
                c.execute("INSERT INTO eda_food_choices(list_name) VALUES ('allergies')")
        with psycopg.connect(d.admin) as c:
            enable_products(c, d.oauth_role)
            c.execute("UPDATE catalog_foods SET name='Банан новый' WHERE name='Банан'")
            c.execute("UPDATE food_categories SET name='Все сыры' WHERE name='Сыры'")
        result = await call(client, d.local, tool)
        assert result['preferences'] == ['Банан новый']
        assert result['allergies'] == ['Ручной пункт', 'Вся категория «Молочные продукты и яйца › Все сыры» с подкатегориями']
        assert [x['kind'] for x in result['catalog']] == ['category', 'food']
        assert all(set(x) == {'id', 'kind', 'name', 'list_name', 'path'} for x in result['catalog'])
        assert await call(client, d.friend, tool) == {'available': False}
        with psycopg.connect(d.admin) as c:
            c.execute('UPDATE eda_food_preferences SET share_mcp = NOT share_mcp')
        assert await call(client, d.local, tool) == {'available': False}
        assert 'catalog' not in await call(client, d.friend, tool)

    exercise(d, check)


def test_menu_reloads_current_profile_and_consent(personal, preview):
    from psycopg import sql
    from eda_menu_preferences import Goals
    from eda_menu_profile import check_account_menu, check_mcp_menu, optimize_account_menu, optimize_mcp_menu
    from eda_products import enable_products
    from meals.optimizer import optimize_meal
    from test_access import ISSUER

    d = personal
    catalog, cases, _, facts = preview
    request = cases['select']['request']
    replacement = cases['replace']['request']
    with psycopg.connect(d.login) as c:
        guest, = c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'friend', MAIL)).fetchone()
        assert c.execute('SELECT eda_admit_data(%s,%s,%s)', (ISSUER, 'owner', OWNER)).fetchone() == (d.owner,)
    with as_user(guest, data_dsn=d.login):
        private = check_mcp_menu(catalog, request, facts)
        assert private['status'] == 'missing_data' and private['goals'] is None
    with psycopg.connect(d.admin) as c:
        c.execute(sql.SQL("""
            CREATE TABLE eda_food_preferences(user_id uuid PRIMARY KEY, allergies text[], preferences text[],
                unwanted text[], share_mcp boolean, fixture_kcal text);
            ALTER TABLE eda_food_preferences ENABLE ROW LEVEL SECURITY;
            CREATE POLICY own ON eda_food_preferences USING (user_id=current_setting('eda.user_id')::uuid);
            GRANT SELECT ON eda_food_preferences TO {};
            INSERT INTO eda_food_preferences SELECT id, ARRAY['Золотое зерно', 'Яйца'], ARRAY['Рис сухой'],
                ARRAY[]::text[], true, CASE WHEN local_owner THEN '370' ELSE '330' END FROM users
        """).format(sql.Identifier(d.oauth_role)))
        enable_products(c, d.oauth_role)
        root, child, other = install_preview(c, catalog)
        c.execute("""INSERT INTO products(user_id, name, alias_of) VALUES (%s, 'Золотое зерно', 'my-rice')""",
                  (d.owner,))
        c.execute("""INSERT INTO eda_food_choices(user_id, list_name, category_id)
                     VALUES (%s, 'unwanted', %s)""", (guest, root))

    def saved_goals(c):
        row = c.execute('SELECT fixture_kcal FROM eda_food_preferences').fetchone()
        return Goals(targets={'calories_kcal': row['fixture_kcal']})

    inherited = request.copy()
    del inherited['targets']
    with as_user(d.owner, data_dsn=d.login):
        result = check_mcp_menu(catalog, inherited, facts, read_goals=saved_goals)
        assert result['status'] == 'infeasible' and 'Золотое зерно' in result['reason']
        assert not result['favorites'] and result['goals']['targets']['calories_kcal'] == '370'
        assert check_mcp_menu(catalog, replacement, facts)['status'] == 'ok'
    with as_user(guest, data_dsn=d.login):
        result = check_mcp_menu(catalog, request, facts, read_goals=saved_goals)
        assert result['status'] == 'ok' and result['favorites'] == ['Рис сухой']
        assert result['goals']['targets']['calories_kcal'] == '375'
        egg = catalog['options'][2]
        for revision, decision in enumerate(('confirmed', 'rejected'), start=1):
            with psycopg.connect(d.admin) as c:
                c.execute("""INSERT INTO culinary_decisions(user_id, food_id, food_revision, form_id,
                             decision, revision) VALUES (%s, %s, %s, 'fdc-171287', %s, %s)""",
                          (guest, egg['food_id'], egg['food_revision'], decision, revision))
            fresh = check_mcp_menu(catalog, request, facts)
            if decision == 'confirmed':
                assert fresh['status'] == 'infeasible' and 'Яйца' in fresh['reason']
                assert fresh['issues'][0]['line_id'] == 'protein'
                with as_user(d.owner, data_dsn=d.login):
                    assert check_account_menu(catalog, replacement, facts)['status'] == 'ok'
            else:
                assert fresh['status'] == 'ok'
        saved = check_mcp_menu(catalog, inherited, facts, read_goals=saved_goals)
        assert saved['goals']['targets'] == {'calories_kcal': '330'}
        result = check_mcp_menu(catalog, replacement, facts, dish=cases['replace']['response']['dish'])
        assert result['status'] == 'infeasible' and 'Тест замены' in result['reason']
        with patch('meals.optimizer.optimize_meal', side_effect=AssertionError('excluded option')):
            denied = optimize_mcp_menu(catalog, replacement, facts)
        assert denied.search_status == 'infeasible' and 'dish' not in denied.response
        # A profile cap must reach the solver, not just reject its unconstrained optimum.
        bounded = optimize_account_menu(catalog, request, facts,
                                        read_goals=lambda c: Goals(maximum={'calories_kcal': '360'}))
        assert bounded.response['dish']['nutrition']['calories_kcal'] == '354.0'
        assert optimize_mcp_menu(catalog, inherited, facts, read_goals=saved_goals).search_status == 'missing_data'
        with psycopg.connect(d.admin) as c:
            c.execute('UPDATE food_categories SET parent_id=%s WHERE category_id=%s', (other, child))
        assert check_mcp_menu(catalog, replacement, facts)['status'] == 'ok'
        allowed = optimize_mcp_menu(catalog, replacement, facts, name=cases['replace']['response']['dish']['name'])
        assert allowed.response == cases['replace']['response']

        def revoke_during_solve(*args, **kwargs):
            solved = optimize_meal(*args, **kwargs)
            assert solved.response['status'] == 'ok'
            with psycopg.connect(d.admin) as c:
                c.execute('UPDATE eda_food_preferences SET share_mcp=false WHERE user_id=%s', (guest,))
            return solved

        with patch('meals.optimizer.optimize_meal', side_effect=revoke_during_solve):
            revoked = optimize_mcp_menu(catalog, request, facts)
        assert revoked.search_status == 'missing_data' and 'dish' not in revoked.response
        assert revoked.response['issues'] == private['issues'] and revoked.objective is None
        assert check_mcp_menu(catalog, request, facts, read_goals=lambda c: pytest.fail('private')) == private
        assert check_account_menu(catalog, request, facts)['status'] == 'ok'
        with psycopg.connect(d.admin) as c:
            c.execute('ALTER TABLE eda_food_choices DISABLE ROW LEVEL SECURITY')
        assert check_account_menu(catalog, request, facts) == private


def test_personal_tool_contract_excludes_lavka(personal):
    d = personal

    async def check(client):
        assert (await client.get(METADATA)).json()['scopes_supported'] == ['eda:access', 'eda:data', 'eda:fatsecret']
        # Discovery stays the same when the caller lacks the optional FatSecret scope.
        for headers in (d.friend, d.local, d.sign(scope='eda:access eda:data'), d.sign(scope=SCOPES + ' eda:lavka')):
            result = await client.post('/mcp', headers=headers, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
            assert result.status_code == 200
            assert_tools('personal', result.json()['result']['tools'])
            await call(client, headers, 'lavka_status', fail=True)
            assert (await client.get('/lavka/mcp', headers=headers)).status_code == 404

    exercise(d, check)
    with psycopg.connect(d.admin) as c:
        guest = c.execute('SELECT id FROM users WHERE email=%s', (MAIL,)).fetchone()[0]
    for profile in (guest, d.owner):
        with as_user(profile, data_dsn=d.login), patch('eda_state.psycopg.connect') as connect:
            with pytest.raises(PermissionError):
                load_state('lavka_config')
            with pytest.raises(PermissionError):
                save_state('lavka_config', {})
            connect.assert_not_called()
    assert load_state('lavka_config') == {'unrelated': 'not-for-sharing'}


def test_personal_mcp(personal):
    d = personal

    async def check(client):
        old = d.sign(scope='eda:access eda:data')
        assert (await call(client, old, 'pantry_status'))['stock_batches'] == 0
        assert await call(client, old, 'fatsecret_status') == {'authorized': False, 'required_scope': 'eda:fatsecret'}
        with patch('requests.sessions.Session.send') as send:
            await call(client, old, 'get_diary', fail=True, date='2026-12-01')
            limited = d.sign(scope='eda:access eda:data', email=OWNER, sub='owner')
            await call(client, limited, 'update_weight', fail=True, date='2026-12-01', current_weight_kg=72)
            await call(client, d.friend, 'get_diary', fail=True, date='2026-12-01')
            send.assert_not_called()
        assert await call(client, d.friend, 'fatsecret_status') == {
            'authorized': True, 'connected': False, 'connect_url': ORIGIN + '/test/connect'}
        assert await call(client, d.local, 'fatsecret_status') == {'authorized': True, 'connected': True}
        with psycopg.connect(d.admin) as c:
            uid = c.execute('SELECT id FROM users WHERE email=%s', (MAIL,)).fetchone()[0]
            c.execute('INSERT INTO connector_state(user_id,key,value) VALUES (%s,%s,%s)',
                      (uid, 'fatsecret_weight_defaults', Jsonb({'goal_weight_kg': 68})))
        with as_user(uid, data_dsn=d.login):
            save_fatsecret_token(grant('fixture-friend'))
            with pytest.raises(ValueError):
                save_fatsecret_token(grant('replacement'))
            assert set(fatsecret_profile()) == {'token', 'credentials', 'defaults'}
        with psycopg.connect(d.login) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute('SELECT * FROM connector_state')

        # Both signed profiles must be in flight together, including on writes.
        concurrent = threading.Barrier(2, timeout=5)

        def fake_send(request, **kwargs):
            concurrent.wait()
            assert not kwargs.get('allow_redirects')
            auth = request.headers['Authorization']
            owner = b'fixture-owner' in auth
            assert owner or b'fixture-friend' in auth
            if request.method == 'POST':
                body = request.body
                if isinstance(body, bytes):
                    body = body.decode()
                assert float(parse_qs(body)['goal_weight_kg'][0]) == (77 if owner else 68)
            return response(json.dumps({'record': 'a' if owner else 'b'}))

        with patch('requests.sessions.Session.send', side_effect=fake_send) as send:
            for name, args in [('get_diary', {}), ('update_weight', {'current_weight_kg': 80})]:
                results = await asyncio.gather(*(call(client, h, name, date='2026-12-01', **args)
                                                 for h in (d.local, d.friend)))
                assert results == [{'record': 'a'}, {'record': 'b'}]
            assert send.call_count == 4
        with patch('requests.sessions.Session.send', side_effect=requests.Timeout('fixture-only')) as send:
            await call(client, d.friend, 'update_weight', fail=True, date='2026-12-01', current_weight_kg=72)
            assert send.call_count == 1

    exercise(d, check)


def test_busy_tools_leave_other_groups_and_account_responsive(personal):
    from meals import server as meals
    from pantry import server as pantry

    d = personal

    async def check(client):
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        started = asyncio.Queue()
        release = threading.Event()

        def delayed(group, operation):
            def wait(*args, **kwargs):
                assert threading.get_ident() != loop_thread
                loop.call_soon_threadsafe(started.put_nowait, group)
                assert release.wait(15)
                return operation(*args, **kwargs)
            return wait

        def reply(*args, **kwargs):
            return response('{"ok": true}')

        with patch.object(pantry, 'connect', delayed('pantry', pantry.connect)), \
                patch.object(meals, 'connect', delayed('meals', meals.connect)), \
                patch('requests.sessions.Session.send', delayed('fatsecret', reply)):
            async with asyncio.TaskGroup() as tasks:
                try:
                    async with asyncio.timeout(10):
                        # Saturate one group before starting the next. No worker
                        # can return until an unrelated request has completed.
                        for group, name, args in [('fatsecret', 'get_diary', {'date': '2026-12-01'}),
                                                  ('pantry', 'pantry_status', {}),
                                                  ('meals', 'meals_status', {})]:
                            for _ in range(4):
                                tasks.create_task(call(client, d.local, name, **args))
                            for _ in range(4):
                                assert await started.get() == group
                        assert (await call(client, d.friend, 'account_status'))['authenticated']
                finally:
                    release.set()

    exercise(d, check)


@pytest.mark.asyncio
async def test_cancelled_fatsecret_write_waiting_for_capacity():
    from fatsecret_connector.config import WeightDefaults
    from fatsecret_connector.server import register_personal_tools
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP('test')
    register_personal_tools(mcp, ORIGIN + '/test/connect')
    loop = asyncio.get_running_loop()
    started = asyncio.Queue()
    release = threading.Event()

    def read(path, params, **kwargs):
        assert not kwargs.get('write')
        loop.call_soon_threadsafe(started.put_nowait, path)
        assert release.wait(10)
        return {}

    with patch('fatsecret_connector.personal.current') as current:
        client = current.return_value
        client.settings.weight_defaults = WeightDefaults()
        client.api.side_effect = read
        async with asyncio.TaskGroup() as tasks:
            try:
                async with asyncio.timeout(5):
                    for _ in range(4):
                        tasks.create_task(mcp.call_tool('get_diary', {'date': '2026-12-01'}))
                    for _ in range(4):
                        await started.get()
                    queued = tasks.create_task(mcp.call_tool('update_weight', {
                        'date': '2026-12-01', 'current_weight_kg': 73}))
                    await anyio.wait_all_tasks_blocked()
                    assert not queued.done()
                    queued.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await queued
            finally:
                release.set()
        assert client.api.call_count == 4
