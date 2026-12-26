"""Explicit, offline import and read-only analysis of a pinned UniTools snapshot."""
import argparse
import hashlib
import json
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from eda_recipes import SCHEMA, check_login

SOURCE = 'unitools'
VERSION = '2.0.0'
REVISION = '2f554073f7e730b18d707fe1164d18308f6ec16c'
URL = f'https://raw.githubusercontent.com/farcrak/unitools-recipes/{REVISION}/unitools-recipes-v1.json'
SHA256 = '41fdc0572b7272ca557d2df22a0fac1cc1f18146e97ebd2c8258c395daf87d8a'
SIZE_BYTES = 2_733_812
COUNTS = {'recipes': 501, 'countries': 127, 'ingredients': 755, 'steps': 3242}
LINES = 5404
INPUT = Path('/input/unitools-recipes-v1.json')


class ImportFailure(Exception):
    """Only fixed error codes and positions may reach the operator."""

    def __init__(self, code, **positions):
        super().__init__(code)
        self.report = dict(error=code, **positions)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _russian(value):
    return isinstance(value, dict) and _text(value.get('ru'))


def parse(data):
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ImportFailure('checksum_mismatch')
    try:
        doc = json.loads(data.decode('utf-8'))
    except json.JSONDecodeError as error:
        raise ImportFailure('invalid_json', line=error.lineno, column=error.colno) from None
    except (UnicodeError, RecursionError, ValueError):
        raise ImportFailure('invalid_json') from None
    if (not isinstance(doc, dict) or doc.get('version') != VERSION
            or doc.get('name') != 'UniTools World Recipes'
            or doc.get('license') != 'CC BY-SA 4.0'
            or doc.get('licenseUrl') != 'https://creativecommons.org/licenses/by-sa/4.0/'
            or doc.get('attribution') != 'UniTools — theunitools.com'
            or doc.get('landingPage') != 'https://theunitools.com/en/data'
            or not isinstance(doc.get('recipes'), list) or not isinstance(doc.get('countries'), list)):
        raise ImportFailure('invalid_metadata')

    recipes = doc.pop('recipes')
    slugs, ingredients = set(), set()
    lines = steps = 0
    for number, recipe in enumerate(recipes, 1):
        if (not isinstance(recipe, dict) or not _text(recipe.get('slug'))
                or not _russian(recipe.get('name')) or not isinstance(recipe.get('steps'), list)
                or type(recipe.get('baseServings')) is not int or recipe['baseServings'] <= 0
                or not isinstance(recipe.get('ingredients'), list) or not recipe['ingredients']):
            raise ImportFailure('invalid_recipe', recipe_no=number)
        if recipe['slug'] in slugs:
            raise ImportFailure('duplicate_recipe', recipe_no=number)
        slugs.add(recipe['slug'])
        steps += len(recipe['steps'])
        for line, item in enumerate(recipe['ingredients'], 1):
            if (not isinstance(item, dict) or not _text(item.get('id'))
                    or not _russian(item.get('name')) or not _text(item.get('unit'))
                    or not _text(item.get('scaling')) or 'quantity' not in item
                    or (item['quantity'] is not None and type(item['quantity']) not in (int, float))
                    or 'note' not in item or (item['note'] is not None and not _russian(item['note']))):
                raise ImportFailure('invalid_ingredient', recipe_no=number, line_no=line)
            ingredients.add(item['id'])
            lines += 1
    counts = dict(recipes=len(slugs), countries=len(doc['countries']), ingredients=len(ingredients), steps=steps)
    if counts != COUNTS or doc.get('counts') != counts or lines != LINES:
        raise ImportFailure('count_mismatch')
    return doc, recipes


def _read(path):
    # Read once. The bytes checked here are the only bytes sent to PostgreSQL.
    try:
        with path.open('rb') as f:
            data = f.read(SIZE_BYTES + 1)
    except OSError:
        raise ImportFailure('input_unavailable') from None
    header, recipes = parse(data)
    return data, header, recipes


def _verify(c, key, header, recipes):
    stored = c.execute("""
        SELECT revision, source_url, sha256, metadata, line_count FROM sources
        WHERE source_id=%s AND version=%s
    """, key).fetchone()
    if stored != (REVISION, URL, SHA256, header, LINES):
        raise ImportFailure('version_conflict')
    rows = c.execute("""
        SELECT recipe_no, raw FROM recipes WHERE source_id=%s AND version=%s ORDER BY recipe_no
    """, key).fetchall()
    if rows != list(enumerate(recipes, 1)):
        raise ImportFailure('stored_data_mismatch')
    return rows


def load(path, dsn='', schema=SCHEMA):
    data, header, recipes = _read(path)
    key = SOURCE, VERSION
    with psycopg.connect(dsn) as c:
        check_login(c, schema)
        # A conflicting insert waits for a concurrent publication to commit or roll back.
        inserted = c.execute("""
            INSERT INTO sources(source_id, version, revision, source_url, sha256, metadata, line_count)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_id, version) DO NOTHING RETURNING source_id
        """, (*key, REVISION, URL, SHA256, Jsonb(header), LINES)).fetchone()
        if inserted:
            c.execute("""
                INSERT INTO recipes(source_id, version, recipe_no, raw)
                SELECT %s, %s, ordinality, value
                  FROM json_array_elements(%s::json->'recipes') WITH ORDINALITY
            """, (*key, data.decode('utf-8')))
        rows = _verify(c, key, header, recipes)
        lines = c.execute("""
            SELECT count(*) FROM ingredient_lines WHERE source_id=%s AND version=%s
        """, key).fetchone()[0]
        if lines != LINES:
            raise ImportFailure('stored_data_mismatch')
    return dict(status='imported' if inserted else 'already_imported', recipes=len(rows), lines=lines)


def _analyze(path, dsn, schema):
    from eda_recipe_lines import analyze_lines

    _, header, recipes = _read(path)
    key = SOURCE, VERSION
    with psycopg.connect(dsn) as c:
        c.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        check_login(c, schema)
        rows = _verify(c, key, header, recipes)
        originals = c.execute("""
            SELECT recipe_no, line_no, raw::text FROM ingredient_lines
            WHERE source_id=%s AND version=%s ORDER BY recipe_no, line_no
        """, key).fetchall()
    if len(originals) != LINES:
        raise ImportFailure('stored_data_mismatch')
    source = dict(source_id=SOURCE, version=VERSION, revision=REVISION, sha256=SHA256, source_url=URL,
                  attribution=header['attribution'], license=header['license'], license_url=header['licenseUrl'])
    try:
        return analyze_lines(source, rows, originals)
    except ValueError:
        raise ImportFailure('stored_data_mismatch') from None


def _export(export, report, samples):
    from eda_recipe_lines import write_archive

    if export is not None:
        try:
            write_archive(export, report, samples)
        except FileExistsError:
            raise ImportFailure('export_exists') from None
        except OSError:
            raise ImportFailure('export_unavailable') from None
    return report


def analyze(path, dsn='', schema=SCHEMA, export=None):
    return _export(export, *_analyze(path, dsn, schema))


def match(path, dsn='', schema=SCHEMA, export=None, *, expected_version=None):
    from eda_recipe_mapping import match as review

    source, samples = _analyze(path, dsn, schema)
    try:
        report, audit, verified = review(source, samples['lines'])
    except (OSError, ValueError, KeyError) as error:
        raise ImportFailure('invalid_mapping_snapshot') from error
    if expected_version is None:
        return _export(export, report, audit)
    if expected_version != report['mapping_version']:
        raise ImportFailure('mapping_version_conflict')
    if export is None:
        raise ImportFailure('export_required')
    return _export(export, dict(report, status='published'), verified)


def main(argv=()):
    cli = argparse.ArgumentParser()
    commands = cli.add_subparsers(dest='command')
    commands.add_parser('analyze').add_argument('--export', type=Path)
    commands.add_parser('match').add_argument('--export', type=Path)
    publish = commands.add_parser('publish')
    publish.add_argument('--expected-version', required=True)
    publish.add_argument('--export', type=Path, required=True)
    args = cli.parse_args(argv)
    report = dict(source=SOURCE, version=VERSION, status='failed')
    try:
        if args.command == 'analyze':
            report = analyze(INPUT, export=args.export)
        elif args.command in ('match', 'publish'):
            report = match(INPUT, export=args.export, expected_version=getattr(args, 'expected_version', None))
        else:
            report.update(load(INPUT))
    except ImportFailure as error:
        report.update(error.report)
    except (psycopg.Error, PermissionError):
        report.update(error='database_error')
    print(json.dumps(report))
    return int(report['status'] == 'failed')


if __name__ == '__main__':
    raise SystemExit(main(None))
