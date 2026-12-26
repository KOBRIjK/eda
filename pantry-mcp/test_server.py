import asyncio
import concurrent.futures
import json
import hashlib
import os
import psycopg
from psycopg import sql
import tempfile
import sys
import unittest
from uuid import uuid4
from pathlib import Path

from pantry import server as s
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class PantryTests(unittest.TestCase):
    def setUp(self):
        self.old = s.SCHEMA
        s.SCHEMA = 'test_' + uuid4().hex
        with psycopg.connect(s.DATABASE_URL, autocommit=True) as c:
            c.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(s.SCHEMA)))
        self.tmp = tempfile.TemporaryDirectory()
        self.old_backup = os.environ.get('PANTRY_BACKUP_DIR')
        os.environ['PANTRY_BACKUP_DIR'] = self.tmp.name
        s.initialize()

    def tearDown(self):
        with psycopg.connect(s.DATABASE_URL, autocommit=True) as c:
            c.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(s.SCHEMA)))
        s.SCHEMA = self.old
        if self.old_backup is None:
            os.environ.pop('PANTRY_BACKUP_DIR', None)
        else:
            os.environ['PANTRY_BACKUP_DIR'] = self.old_backup
        self.tmp.cleanup()

    def receive(self, quantity='10', key='initial'):
        return s.receive_stock([s.StockInput(name='Яйца', quantity=quantity, unit='pcs')], key, 'сверка')

    def test_retry_conflict_and_unknown(self):
        first = self.receive()
        self.assertEqual(first['items'], self.receive()['items'])
        self.assertTrue(self.receive()['already_applied'])
        with self.assertRaises(ValueError):
            self.receive('20')
        self.assertEqual(len(s.stock_history()['events']), 1)
        item = self.receive(None, 'unknown')['items'][0]
        with self.assertRaises(ValueError):
            s.change_stock([s.StockChange(stock_id=item['id'], action='consume', quantity='1')], 'consume', 'еда')
        s.change_stock([s.StockChange(stock_id=item['id'], action='set', quantity='3', expected_revision=1)], 'count', 'сверка')
        with self.assertRaises(ValueError):
            s.change_stock([s.StockChange(stock_id=item['id'], action='set', quantity='5', expected_revision=1)], 'stale', 'сверка')

    def test_atomicity_precision_and_validation(self):
        a = self.receive('1.2')['items'][0]['id']
        b = self.receive('2', 'second')['items'][0]['id']
        with self.assertRaises(ValueError):
            s.change_stock([s.StockChange(stock_id=a, action='consume', quantity='0.2'),
                            s.StockChange(stock_id=b, action='consume', quantity='3')], 'bad', 'еда')
        self.assertEqual({r['id']: r['quantity'] for r in s.list_stock()['items']}[a], '1.2')
        s.change_stock([s.StockChange(stock_id=a, action='consume', quantity='0.2')], 'good', 'еда')
        self.assertEqual({r['id']: r['quantity'] for r in s.list_stock()['items']}[a], '1.0')
        self.assertEqual(len(s.stock_history()['events']), 3)
        for bad in ['NaN', 'Infinity', '-1', '0.0000001']:
            with self.assertRaises(ValueError):
                self.receive(bad, bad)
        self.assertEqual(s.list_stock('ЯЙЦА')['count'], 2)

    def test_concurrent_spend_and_backup(self):
        item = self.receive('1')['items'][0]
        def consume(key):
            try:
                s.change_stock([s.StockChange(stock_id=item['id'], action='consume', quantity='1')], key, 'еда')
                return True
            except ValueError:
                return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(consume, ['one', 'two'])), 1)
        self.assertEqual(s.list_stock()['count'], 0)
        path = s.backup_pantry()['backup']
        backup = json.loads(Path(path).read_text(encoding='utf-8'))
        self.assertEqual(backup['stock'][0]['quantity'], '0')
        self.assertEqual(len(backup['events']), 2)

    def test_nutrition_portion_remaining_and_history(self):
        nutrition = s.Nutrition(basis_quantity='100', calories_kcal='120', protein_g='8',
                                fat_g='4', carbs_g='13', source='этикетка')
        item = s.StockInput(name='Блюдо', quantity='500', unit='g', nutrition=nutrition)
        first = s.receive_stock([item], 'dish', 'приготовлено')['items'][0]
        self.assertEqual(first['remaining_nutrition']['calories_kcal'], '600.000000')
        self.assertEqual(s.calculate_stock_nutrition(first['id'], '150')['portion_nutrition']['protein_g'], '12.000000')
        result = s.change_stock([s.StockChange(stock_id=first['id'], action='consume', quantity='150')], 'eat', 'еда')
        self.assertEqual(result['items'][0]['remaining_nutrition']['calories_kcal'], '420.000000')
        self.assertEqual(result['items'][0]['nutrition'], nutrition.model_dump())
        partial = s.Nutrition(basis_quantity='100', calories_kcal='100', source='уточнение')
        with self.assertRaises(ValueError):
            s.set_stock_nutrition(first['id'], partial, 1, 'stale-nutrition', 'уточнение')
        updated = s.set_stock_nutrition(first['id'], partial, 2, 'edit', 'уточнение')
        self.assertEqual(updated['items'][0]['revision'], 3)
        self.assertIsNone(updated['items'][0]['remaining_nutrition']['protein_g'])
        self.assertTrue(s.set_stock_nutrition(first['id'], partial, 2, 'edit', 'уточнение')['already_applied'])
        with self.assertRaises(ValueError):
            s.set_stock_nutrition(first['id'], None, 2, 'edit', 'уточнение')
        event = s.stock_history(first['id'])['events'][0]
        self.assertEqual(event['before_nutrition'], nutrition.model_dump())
        self.assertEqual(event['after_nutrition'], partial.model_dump())
        backup = json.loads(Path(s.backup_pantry()['backup']).read_text(encoding='utf-8'))
        self.assertEqual(backup['stock'][0]['nutrition'], partial.model_dump())
        cleared = s.set_stock_nutrition(first['id'], None, 3, 'clear', 'убрать ошибочные данные')
        self.assertIsNone(cleared['items'][0]['remaining_nutrition'])
        self.assertIsNone(s.calculate_stock_nutrition(first['id'], '100')['portion_nutrition'])

    def test_nutrition_unknown_validation_and_concurrency(self):
        nutrition = s.Nutrition(basis_quantity='1', calories_kcal='80', protein_g='0', source='этикетка')
        item = s.receive_stock([s.StockInput(name='Порции', unit='pack', nutrition=nutrition)], 'packs', 'сверка')['items'][0]
        self.assertIsNone(item['remaining_nutrition'])
        self.assertEqual(s.calculate_stock_nutrition(item['id'], '2')['portion_nutrition']['calories_kcal'], '160.000000')
        self.assertEqual(s.calculate_stock_nutrition(item['id'], '0')['portion_nutrition']['protein_g'], '0.000000')
        extreme = s.Nutrition(basis_quantity='0.000001', calories_kcal='1000000000', source='тест')
        self.assertEqual(s.scaled_nutrition(extreme.model_dump(), '1000000000', 'g')['calories_kcal'],
                         '1000000000000000000000000.000000')
        for field in ('basis_quantity', 'calories_kcal', 'protein_g', 'fat_g', 'carbs_g'):
            for value in ('NaN', 'Infinity', '-1', '0.0000001', '1000000001'):
                with self.assertRaises(ValueError):
                    s.Nutrition(**{**nutrition.model_dump(), field: value})
        with self.assertRaises(ValueError):
            s.Nutrition(basis_quantity='0', source='этикетка')
        with self.assertRaises(ValueError):
            s.Nutrition(basis_quantity='1', source=' ')
        def update(key):
            try:
                s.set_stock_nutrition(item['id'], nutrition, 1, key, 'сверка')
                return True
            except ValueError:
                return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(update, ['edit-one', 'edit-two'])), 1)

    def test_gram_label_preserves_count_and_does_not_scale_other_units(self):
        labels = dict(basis_quantity='100', calories_kcal='89', protein_g='1.1',
                      fat_g='0.3', carbs_g='23', source='label')
        # Backwards compatibility includes the nested receive_stock fingerprint.
        original = s.Nutrition(**labels)
        self.assertEqual(original.model_dump(), labels)
        self.assertEqual(s.StockInput(name='A', unit='g', nutrition=original).model_dump()['nutrition'], labels)
        label = s.Nutrition(**labels, unit='g', estimated=True)
        counted = self.receive('4')['items'][0]
        result = s.set_stock_nutrition(counted['id'], label, 1, 'grams', 'label')['items'][0]
        self.assertEqual((result['quantity'], result['unit'], result['revision']), ('4', 'pcs', 2))
        self.assertEqual(result['nutrition'], dict(labels, unit='g', estimated=True))
        self.assertIsNone(result['remaining_nutrition'])
        self.assertIsNone(s.calculate_stock_nutrition(counted['id'], '1')['portion_nutrition'])
        self.assertTrue(s.set_stock_nutrition(counted['id'], label, 1, 'grams', 'label')['already_applied'])
        event = s.stock_history(counted['id'])['events'][0]
        self.assertEqual(event['after_nutrition'], result['nutrition'])
        self.assertEqual(event['before_quantity'], event['after_quantity'])
        for unit in ('g', 'ml', 'pack'):
            item = s.StockInput(name='B', unit=unit, quantity='50', nutrition=label)
            saved = s.receive_stock([item], unit, 'label')['items'][0]
            remaining = saved['remaining_nutrition']
            if unit == 'g':
                self.assertEqual(remaining['calories_kcal'], '44.500000')
            else:
                self.assertIsNone(remaining)
            self.assertEqual(s.calculate_stock_nutrition(saved['id'], '50')['portion_nutrition'], remaining)

    def test_batch_nutrition_rolls_back_on_stale_revision(self):
        first, second = s.receive_stock([s.StockInput(name=name, quantity='4', unit='pcs')
                                         for name in ('A', 'B')], 'seed', 'test')['items']
        label = s.Nutrition(basis_quantity='100', unit='g', source='label', calories_kcal='100',
                            protein_g='4', fat_g='0', carbs_g='21')

        def save(revision):
            def apply(c):
                return [s.update_nutrition(c, row['id'], label, rev, 'batch', 'test')
                        for row, rev in ((first, 1), (second, revision))]
            return s.transaction('batch', {'label': label.model_dump(), 'revision': revision}, apply)

        with self.assertRaises(ValueError):
            save(2)
        self.assertEqual(s.list_stock()['items'], [first, second])
        self.assertEqual(len(s.stock_history()['events']), 2)
        self.assertEqual(len(save(1)['items']), 2)
        self.assertTrue(save(1)['already_applied'])
        self.assertEqual(len(s.stock_history()['events']), 4)

    def test_upgrade_preserves_old_retry_and_data(self):
        # A pre-nutrition receipt, independent of today's model defaults and result builder.
        item = dict(name='Яйца', quantity='10', unit='pcs', location='не уточнено',
                    expires_on=None, note='', external_ids={})
        payload = {'kind': 'receive', 'items': [item], 'reason': 'сверка'}
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        stamp = '2024-01-01T00:00:00+00:00'
        batch = dict(item, id='old', revision=1, updated_at=stamp)
        result = dict(operation_key='initial', already_applied=False, items=[batch])
        with s.connect(True) as c:
            c.execute('ALTER TABLE stock DROP COLUMN nutrition')
            c.execute('ALTER TABLE events DROP COLUMN before_nutrition, DROP COLUMN after_nutrition')
            c.execute("""INSERT INTO stock(id,name,quantity,unit,location,note,external_ids,updated_at)
                         VALUES ('old','Яйца','10','pcs','не уточнено','','{}',%s)""", (stamp,))
            c.execute("""INSERT INTO operations(key,fingerprint,result,created_at)
                         VALUES ('initial',%s,%s,%s)""", (fingerprint, json.dumps(result), stamp))
            c.execute("""INSERT INTO events(operation_key,stock_id,action,after_quantity,reason,created_at)
                         VALUES ('initial','old','receive','10','сверка',%s)""", (stamp,))
        s.initialize()
        s.initialize()
        self.assertEqual(self.receive(), dict(result, already_applied=True))
        with self.assertRaisesRegex(ValueError, 'operation_key'):
            self.receive('20')
        with self.assertRaisesRegex(ValueError, 'operation_key'):
            label = s.Nutrition(basis_quantity='1', source='этикетка')
            s.receive_stock([s.StockInput(**item, nutrition=label)], 'initial', 'сверка')
        self.assertEqual(s.list_stock(), {'count': 1, 'items': [
            dict(batch, nutrition=None, remaining_nutrition=None)]})
        self.assertEqual(s.stock_history(), {'next_before_event_id': None, 'events': [
            dict(id=1, operation_key='initial', stock_id='old', action='receive', reason='сверка',
                 name='Яйца', unit='pcs', before_quantity=None, after_quantity='10', created_at=stamp,
                 before_nutrition=None, after_nutrition=None)]})
        with s.connect() as c:
            self.assertEqual(c.execute('SELECT key,fingerprint,result::jsonb FROM operations').fetchall(),
                             [dict(key='initial', fingerprint=fingerprint, result=result)])

    def test_stdio_two_sessions_persistence(self):
        async def run():
            env = dict(os.environ, PANTRY_SCHEMA=s.SCHEMA, MCP_TRANSPORT='stdio', PYTHONIOENCODING='utf-8')
            params = StdioServerParameters(command=sys.executable, args=[str(s.ROOT / 'server.py')], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as client:
                    init = await client.initialize()
                    self.assertIn('постоянное', init.instructions)
                    names = {t.name for t in (await client.list_tools()).tools}
                    self.assertEqual(len(names), 8)
                    self.assertTrue({'set_stock_nutrition', 'calculate_stock_nutrition'} <= names)
                    result = await client.call_tool('receive_stock', {'items': [{'name': 'Молоко', 'quantity': '1000', 'unit': 'ml', 'nutrition': {'basis_quantity': '100', 'calories_kcal': '60', 'source': 'этикетка'}}], 'operation_key': 'lavka:order:test', 'reason': 'получено'})
                    self.assertFalse(result.isError)
                    error = await client.call_tool('change_stock', {'changes': [{'stock_id': 'missing', 'action': 'consume', 'quantity': '1'}], 'operation_key': 'invalid', 'reason': 'еда'})
                    self.assertTrue(error.isError)
            # A fresh process, just like a different chat, reads the same database.
            params = StdioServerParameters(command=sys.executable, args=['-m', 'pantry.server'], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as client:
                    await client.initialize()
                    result = await client.call_tool('list_stock', {'query': 'МОЛОКО'})
                    data = json.loads(next(x.text for x in result.content if x.type == 'text'))
                    self.assertEqual(data['items'][0]['quantity'], '1000')
                    self.assertEqual(data['items'][0]['remaining_nutrition']['calories_kcal'], '600.000000')
                    result = await client.call_tool('calculate_stock_nutrition', {'stock_id': data['items'][0]['id'], 'quantity': '250'})
                    portion = json.loads(next(x.text for x in result.content if x.type == 'text'))
                    self.assertEqual(portion['portion_nutrition']['calories_kcal'], '150.000000')
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
