"""Synthetic UniTools data only. Real logins and disposable PostgreSQL schemas."""
import hashlib
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

import eda_recipes as corpus
import eda_unitools as job
from test_users import database, db


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
    item = dict(id='seed', name={'ru': 'Семена'}, unit='g', quantity=None, scaling='fixed', note=None)
    recipe = dict(slug='z', name={'ru': 'Смесь'}, baseServings=2, steps=[],
                  ingredients=[item, dict(item, quantity=1.5, note={'ru': 'для подачи'})])
    counts = dict(recipes=2, countries=1, ingredients=1, steps=0)
    doc = dict(name='UniTools World Recipes', version='2.0.0', license='CC BY-SA 4.0',
               licenseUrl='https://creativecommons.org/licenses/by-sa/4.0/',
               attribution='UniTools — theunitools.com', landingPage='https://theunitools.com/en/data',
               counts=counts, countries=[{'code': 'XX'}], recipes=[recipe, dict(recipe, slug='a', ingredients=[item])])
    path = tmp_path / 'fixture.json'
    monkeypatch.setattr(job, 'COUNTS', counts)
    monkeypatch.setattr(job, 'LINES', 3)
    monkeypatch.setattr(job, 'INPUT', path)

    def pin(value):
        data = value
        if isinstance(value, dict):
            data = json.dumps(value, ensure_ascii=False).replace('1.5', '1.50').encode()
        path.write_bytes(data)
        monkeypatch.setattr(job, 'SHA256', hashlib.sha256(data).hexdigest())

    pin(doc)
    return SimpleNamespace(doc=doc, path=path, pin=pin)


@pytest.fixture
def target(database):
    schema = 'recipes_test_' + uuid4().hex
    name = corpus.login(schema)
    password = secrets.token_hex(24)
    with psycopg.connect(database.admin) as c:
        corpus.setup(c, password, schema)
        corpus.setup(c, password, schema)
    database.extra_roles.append(name)
    try:
        dsn = make_conninfo(database.admin, user=name, password=password, options=f'-csearch_path={schema}')
        admin = make_conninfo(database.admin, options=f'-csearch_path={schema}')
        yield SimpleNamespace(schema=schema, dsn=dsn, admin=admin, name=name)
    finally:
        with psycopg.connect(database.admin) as c:
            c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


def test_integrity_and_safe_report_before_connect(snapshot, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail('must validate the entire file before connecting')

    monkeypatch.setattr(psycopg, 'connect', unexpected)

    def failed(code, **positions):
        assert job.main() == 1
        output = capsys.readouterr()
        assert not output.err
        assert json.loads(output.out) == dict(source='unitools', version='2.0.0', status='failed',
                                              error=code, **positions)

    snapshot.path.write_bytes(snapshot.path.read_bytes() + b' ')
    failed('checksum_mismatch')
    snapshot.pin(b'{"private-value":}')
    failed('invalid_json', line=1, column=18)
    snapshot.pin(dict(snapshot.doc, version='private-value'))
    failed('invalid_metadata')
    snapshot.pin(dict(snapshot.doc, recipes=snapshot.doc['recipes'][:1]))
    failed('count_mismatch')
    first = snapshot.doc['recipes'][0]
    snapshot.pin(dict(snapshot.doc, recipes=[first, first]))
    failed('duplicate_recipe', recipe_no=2)
    first['ingredients'][1]['quantity'] = 'private-value'
    snapshot.pin(snapshot.doc)
    failed('invalid_ingredient', recipe_no=1, line_no=2)


def test_safe_connection_error(snapshot, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise psycopg.OperationalError('private-value')

    monkeypatch.setattr(psycopg, 'connect', fail)
    assert job.main() == 1
    result = capsys.readouterr()
    assert not result.err
    assert json.loads(result.out) == dict(source='unitools', version='2.0.0', status='failed',
                                          error='database_error')


def test_concurrent_replay_preserves_source_and_lines(snapshot, target):
    def run(_):
        return job.load(snapshot.path, target.dsn, target.schema)

    with ThreadPoolExecutor(2) as pool:
        reports = list(pool.map(run, range(2)))
    assert sorted(r['status'] for r in reports) == ['already_imported', 'imported']
    assert all(r['recipes'] == 2 and r['lines'] == 3 for r in reports)
    with psycopg.connect(target.dsn) as c:
        assert c.execute("""SELECT source_id, version, revision, sha256, metadata->>'attribution'
                            FROM sources""").fetchall() == [
            (job.SOURCE, job.VERSION, job.REVISION, job.SHA256, snapshot.doc['attribution'])]
        rows = c.execute("""SELECT recipe_id, line_no, raw FROM ingredient_lines
                            ORDER BY recipe_no, line_no""").fetchall()
        assert rows == [(r['slug'], n, i) for r in snapshot.doc['recipes']
                        for n, i in enumerate(r['ingredients'], 1)]
        assert '1.50' in c.execute('SELECT raw::text FROM ingredient_lines WHERE line_no=2').fetchone()[0]
    snapshot.path.write_bytes(b'broken')
    with pytest.raises(job.ImportFailure, match='checksum_mismatch'):
        run(0)
    snapshot.pin(dict(snapshot.doc, generatedAt='different'))
    with pytest.raises(job.ImportFailure, match='version_conflict'):
        run(0)
    with psycopg.connect(target.admin) as c:
        assert c.execute('SELECT count(*) FROM ingredient_lines').fetchone() == (3,)


def test_failed_write_rolls_back_source_and_rows(snapshot, target):
    with psycopg.connect(target.admin) as c:
        c.execute('ALTER TABLE recipes ADD CHECK (recipe_no < 2)')
    with pytest.raises(psycopg.errors.CheckViolation):
        job.load(snapshot.path, target.dsn, target.schema)
    with psycopg.connect(target.admin) as c:
        for table in ('sources', 'recipes', 'ingredient_lines'):
            assert not c.execute(sql.SQL('SELECT 1 FROM {}').format(sql.Identifier(table))).fetchone()


def test_analysis_requires_matching_import_and_read_only_login(snapshot, target, monkeypatch, tmp_path):
    args = snapshot.path, target.dsn, target.schema
    with pytest.raises(job.ImportFailure, match='version_conflict'):
        job.analyze(*args)
    assert job.load(*args)['status'] == 'imported'
    with pytest.raises(PermissionError):
        job.analyze(snapshot.path, target.admin, target.schema)

    def check(c, schema):
        assert c.execute('SHOW transaction_read_only').fetchone() == ('on',)
        corpus.check_login(c, schema)

    monkeypatch.setattr(job, 'check_login', check)
    first, second = tmp_path / 'one.zip', tmp_path / 'two.zip'
    report = job.analyze(*args, export=first)
    assert report == job.analyze(*args, export=second)
    assert report['samples']['lines']['lines'] == 3 and report['sha256'] == job.SHA256
    assert first.read_bytes() == second.read_bytes()
    with ZipFile(first) as export:
        assert json.loads(export.read('report.json')) == report
        rows = [json.loads(line) for line in export.read('lines.jsonl').splitlines()]
        assert [(r['recipe_id'], r['line_no']) for r in rows] == [('z', 1), ('z', 2), ('a', 1)]
        assert '1.50' in rows[1]['raw'] and rows[1]['section'] == 'для подачи'
    with pytest.raises(job.ImportFailure, match='export_exists'):
        job.analyze(*args, export=first)
    assert first.read_bytes() == second.read_bytes()
    with psycopg.connect(target.admin) as c:
        c.execute("UPDATE recipes SET raw=jsonb_set(raw::jsonb, '{baseServings}', '4')::json")
    with pytest.raises(job.ImportFailure, match='stored_data_mismatch'):
        job.analyze(*args)


def test_analyze_command_never_falls_back_to_import(snapshot, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail('must not import or connect with an unverified input')

    monkeypatch.setattr(job, 'load', unexpected)
    monkeypatch.setattr(psycopg, 'connect', unexpected)
    snapshot.path.write_bytes(b'private-value')
    for command in [['analyze'], ['match'], ['publish', '--expected-version', 'x', '--export', 'x.zip']]:
        assert job.main(command) == 1
        result = capsys.readouterr()
        assert not result.err and 'private-value' not in result.out
        assert json.loads(result.out)['error'] == 'checksum_mismatch'


def test_mapping_rechecks_snapshot_and_version_before_publishing(snapshot, target, monkeypatch, tmp_path):
    import eda_recipe_mapping as mapping

    args = snapshot.path, target.dsn, target.schema
    with pytest.raises(job.ImportFailure, match='version_conflict'):
        job.match(*args)
    job.load(*args)
    with pytest.raises(job.ImportFailure, match='invalid_mapping_snapshot'):
        job.match(*args)

    def check(c, schema):
        assert c.execute('SHOW transaction_read_only').fetchone() == ('on',)
        corpus.check_login(c, schema)

    rules = [dict(ingredient_id='seed', names='Семена', note='', status='confirmed',
                  concept_id='sesame', form_id='', reason='Проверено в фикстуре')]
    monkeypatch.setattr(mapping, 'REVIEWED', (job.SOURCE, job.VERSION, job.SHA256, 1))
    monkeypatch.setattr(mapping, '_read', lambda f: rules if f == 'decisions.csv' else [])
    monkeypatch.setattr(job, 'check_login', check)
    audit, published = tmp_path / 'audit.zip', tmp_path / 'verified.zip'
    version = job.match(*args, export=audit)['mapping_version']
    rules[0]['reason'] = 'Изменённая сверка'
    with pytest.raises(job.ImportFailure, match='mapping_version_conflict'):
        job.match(*args, export=published, expected_version=version)
    assert not published.exists()
    current = job.match(*args)['mapping_version']
    assert current != version
    report = job.match(*args, export=published, expected_version=current)
    assert report['status'] == 'published'
    with ZipFile(audit) as z:
        assert 'review.jsonl' in z.namelist() and 'combinations.jsonl' not in z.namelist()
    with ZipFile(published) as z:
        assert set(z.namelist()) == {'report.json', 'recipes.jsonl', 'combinations.jsonl',
                                    'measured.jsonl', 'proportions.jsonl'}
        assert len(z.read('combinations.jsonl').splitlines()) == 3
        assert not z.read('proportions.jsonl')
    with pytest.raises(job.ImportFailure, match='export_exists'):
        job.match(*args, export=published, expected_version=current)


def test_importer_isolated_from_personal_data(db, target, snapshot):
    role = sql.Identifier(target.name)
    with psycopg.connect(db.admin) as c:
        app = sql.Identifier(c.execute('SELECT current_schema()').fetchone()[0])
        c.execute('CREATE TABLE diary(id int); CREATE TABLE orders(id int); CREATE TABLE calendar(id int)')
        # As in public, USAGE alone must never expose application data.
        c.execute(sql.SQL('GRANT USAGE ON SCHEMA {} TO {}').format(app, role))
    with psycopg.connect(target.dsn) as c:
        corpus.check_login(c, target.schema)
        for table in ('users', 'connector_state', 'meals', 'meal_ingredients', 'stock', 'events',
                      'operations', 'diary', 'orders', 'calendar'):
            for query in ('SELECT * FROM {}.{}', 'DELETE FROM {}.{}'):
                with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                    c.execute(sql.SQL(query).format(app, sql.Identifier(table)))
        for query in ('CREATE TABLE extra(id int)', 'DELETE FROM recipes', 'UPDATE sources SET version=NULL',
                      'TRUNCATE sources CASCADE', 'SET ROLE eda'):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), c.transaction():
                c.execute(query)
    with pytest.raises(PermissionError):
        job.load(snapshot.path, target.admin, target.schema)
    with psycopg.connect(db.admin) as c:
        c.execute(sql.SQL('GRANT SELECT (id) ON users TO {}').format(role))
    with pytest.raises(PermissionError):
        job.load(snapshot.path, target.dsn, target.schema)
