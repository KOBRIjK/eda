"""Exercise the actual catalog, restricted DB login and profile policies in a fresh schema."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import psycopg
import pytest
from psycopg.rows import dict_row

from eda_culinary import decide, menu_options, resolve_name
from eda_invites import enable_data
from eda_products import enable_products
from eda_users import as_user, bind_user
from meals.nutrition import portion
from test_access import ISSUER, MAIL, access, database
from test_menu_contract import menu_schema


@pytest.fixture
def directory(access):
    d = access
    d.manage('invite')
    d.manage('invite-owner', 'owner@example.invalid')
    with psycopg.connect(d.admin) as c:
        enable_data(c, d.oauth_role)
        enable_products(c, d.oauth_role)
    with psycopg.connect(d.login) as c:
        assert not c.execute('SELECT * FROM culinary_links').fetchall()
        assert c.execute("SELECT eda_admit_data(%s,'owner','owner@example.invalid')", (ISSUER,)).fetchone()[0] == d.owner
        d.guest = c.execute("SELECT eda_admit_data(%s,'friend',%s)", (ISSUER, MAIL)).fetchone()[0]
    return d


@contextmanager
def session(d, guest=False):
    with as_user(d.guest if guest else d.owner), psycopg.connect(d.login, row_factory=dict_row) as c:
        bind_user(c)
        yield c


def review(c, form_id, scope='shared', decision='confirmed'):
    fields = c.execute("""SELECT food_id, food_revision, shared_revision, personal_revision
                          FROM culinary_links WHERE form_id=%s""", (form_id,)).fetchone()
    return dict(fields, scope=scope, form_id=form_id, decision=decision)


def yogurt(c, group='dressing'):
    return menu_options(c, group=group, ingredient_id='yogurt', state='ready', method='Смешивание')


def test_pepper_and_vocabulary(directory):
    with session(directory) as c:
        counts = c.execute("""SELECT (SELECT count(*) FROM culinary_groups) AS groups,
            (SELECT count(*) FROM culinary_forms) AS forms,
            (SELECT count(*) FROM culinary_links WHERE form_id IS NOT NULL AND status='candidate') AS candidates,
            (SELECT count(DISTINCT form_id) FROM culinary_form_groups) AS grouped""").fetchone()
        assert counts == dict(groups=61, forms=164, candidates=164, grouped=164)
        assert resolve_name(c, '  черный   ПЕРЕЦ ')['matches'][0]['ingredient_id'] == 'black-pepper'
        assert resolve_name(c, 'сладкий перец')['matches'][0]['ingredient_id'] == 'bell-pepper'
        assert resolve_name(c, 'black pepper')['status'] == 'unique'
        assert resolve_name(c, '???') == dict(status='review', matches=[])
        decide(c, **review(c, 'fdc-170931'))
        ambiguous = resolve_name(c, 'Pepper')
        assert ambiguous['status'] == 'review'
        assert {r['ingredient_id'] for r in ambiguous['matches']} == {'black-pepper', 'bell-pepper'}
        assert resolve_name(c, 'перец')['status'] == 'review'


def test_rice_forms_and_sources(directory, menu_schema):
    with session(directory) as c:
        for form in ('fdc-169756', 'fdc-169757'):
            decide(c, **review(c, form))
        role = dict(ingredient_id='rice', group='side_grain')
        dry, = menu_options(c, **role, state='dry', method='варка')
        boiled, = menu_options(c, **role, state='boiled', method='Разогрев')
        assert dry['food_id'] != boiled['food_id']
        assert not menu_options(c, **role, state='dry', method='Разогрев')
        assert not menu_options(c, **role, state='dry', method='Варка', weighing_basis='after_cooking')
        assert not menu_options(c, **role, state='unknown', method='Варка')
        assert not menu_options(c, **role, state='dry', method='Варка', form_id='fdc-169757')
        for option, basis, source, calories in [(dry, 'before_cooking', '169756', '182.5'),
                                                (boiled, 'after_cooking', '169757', '65.0')]:
            menu_schema.evolve(schema=menu_schema.schema['$defs']['option']).validate(option)
            assert option['weighing_basis'] == basis
            assert option['nutrition']['source'] == 'USDA SR Legacy · FDC ' + source
            assert portion([dict(grams='50', nutrition=option['nutrition'])])['calories_kcal'] == calories


def test_decisions_are_versioned_and_never_edit_the_food(directory):
    with session(directory) as c:
        initial = c.execute('SELECT * FROM catalog_foods ORDER BY food_id').fetchall()
        tree = c.execute('SELECT * FROM food_categories ORDER BY category_id').fetchall()
        assert not yogurt(c)
        rejected = review(c, 'fdc-171304', decision='rejected')
        decide(c, **rejected)
        assert not yogurt(c)
        with pytest.raises(ValueError):
            decide(c, **dict(rejected, decision='confirmed'))
        decide(c, **review(c, 'fdc-171304'))
        item, = yogurt(c)
        assert [item] == yogurt(c, 'plain_yogurt') == yogurt(c, 'spread')
        assert not yogurt(c, 'whole_egg')
        assert c.execute('SELECT * FROM catalog_foods ORDER BY food_id').fetchall() == initial
        assert c.execute('SELECT * FROM food_categories ORDER BY category_id').fetchall() == tree
        stale = review(c, 'fdc-171304')
        c.execute("UPDATE catalog_foods SET source='Новая этикетка', revision=revision+1 WHERE food_id=%s",
                  (item['food_id'],))
        assert not yogurt(c)
        with pytest.raises(ValueError):
            decide(c, **stale)
        decide(c, **review(c, 'fdc-171304'))
        assert yogurt(c)[0]['nutrition']['source'] == 'Новая этикетка'
        assert item['nutrition']['source'] != 'Новая этикетка'


def test_profile_isolation_and_repeat_install(directory):
    d = directory
    with session(d, guest=True) as c:
        link = review(c, 'fdc-171304', scope='personal')
        with pytest.raises(ValueError):
            decide(c, **dict(link, scope='shared'))
        for target in (d.owner, None):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute("""INSERT INTO culinary_decisions
                    (user_id, food_id, food_revision, form_id, decision, revision)
                    VALUES (%s,%s,1,'fdc-171304','confirmed',1)""", (target, link['food_id']))
        decide(c, **link)
        product = c.execute("""INSERT INTO products(name) VALUES ('Мой йогурт')
                               RETURNING product_id""").fetchone()['product_id']
        c.execute("UPDATE products SET food_id=%s, revision=revision+1", (link['food_id'],))
    with as_user(d.guest, data_dsn=d.login):
        d.p.receive_stock([d.p.StockInput(name='Мой йогурт', unit='g')], 'one', 'test')
        before = d.p.stock_history()['events']
    with session(d, guest=True) as c:
        option, = yogurt(c)
        assert option['product_id'] == product and option['product_revision'] == 2
        lot, = option['lots']
        assert lot['quantity'] is None
        decide(c, **review(c, 'fdc-171304', 'personal', 'rejected'))
    with psycopg.connect(d.admin) as c:
        enable_products(c, d.oauth_role)
        enable_products(c, d.oauth_role)
    with session(d) as c:
        assert not c.execute('SELECT * FROM culinary_decisions').fetchall()
        assert not yogurt(c)
        decide(c, **review(c, 'fdc-171304'))
        public, = yogurt(c)
        assert public['product_id'] is None and public['lots'] == []
    with session(d, guest=True) as c:
        assert not yogurt(c)  # Personal rejection still wins over a public confirmation.
        history = c.execute("""SELECT decision FROM culinary_decisions
                               WHERE user_id IS NOT NULL ORDER BY revision""").fetchall()
        assert history == [dict(decision='confirmed'), dict(decision='rejected')]
        with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
            c.execute("DELETE FROM culinary_decisions")
        reset = review(c, 'fdc-171304', 'personal', 'inherit')
        decide(c, **dict(reset, form_id=None))
        assert yogurt(c)[0]['lots'] == [lot]
    with as_user(d.guest, data_dsn=d.login):
        assert d.p.stock_history()['events'] == before


def test_two_reviewers_cannot_overwrite_the_same_revision(directory):
    ready = Barrier(2, timeout=10)

    def attempt(decision):
        with session(directory) as c:
            link = review(c, 'fdc-171304', decision=decision)
            ready.wait()
            try:
                decide(c, **link)
            except ValueError:
                return False
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(attempt, ('confirmed', 'rejected'))) == 1
    with session(directory) as c:
        assert len(c.execute('SELECT * FROM culinary_decisions').fetchall()) == 1
