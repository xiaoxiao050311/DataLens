import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook
from sql_agent.sources import SourceStore, SourceError, SourceNotFound, SourceDeleted, SourceInUse
from sql_agent.history import HistoryStore, SessionChanged


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = SourceStore(self.root / 'sources')

    def _recompute_profile(self, source_id):
        cached = self.store.profile(source_id)
        path, _ = self.store.resolve(source_id, allow_archived=True)
        cached['version'] = -1
        cached['signature'] = self.store._signature(path)
        self.store._write_profile(self.store._profile_path(source_id), cached)
        return self.store.profile(source_id)

    def test_csv(self):
        data = '城市,数量,金额,编码,城市\n长沙,3,2.5,001,湖南\n深圳,4,,002,广东\n'.encode('gb18030')
        source = self.store.import_file('销售.csv', data, '我的销售')
        self.assertEqual(source['row_count'], 2)
        table = source['tables'][0]
        self.assertEqual([c['type'] for c in table['columns']], ['TEXT','INTEGER','REAL','TEXT','TEXT'])
        self.assertEqual(table['columns'][-1]['name'], '城市_2')
        self.assertEqual(self.store.preview(source['id'],table['name'])['rows'][0], ['长沙',3,2.5,'001','湖南'])
        self.assertEqual(len(self.store.list()), 1)
        self.store.update(source['id'], name='改名', archived=True)
        self.assertRaises(SourceError, self.store.resolve, source['id'])
        self.assertEqual(self.store.resolve(source['id'], allow_archived=True)[1]['name'], '改名')
        self.store.update(source['id'], archived=False)
        self.assertEqual(self.store.resolve(source['id'])[1]['archived'], False)

    def test_excel(self):
        book = Workbook()
        sheet = book.active
        sheet.title = '订单'
        sheet.append(['日期','金额'])
        sheet.append(['2025-01-01',12.3])
        sheet2 = book.create_sheet('库存')
        sheet2.append(['商品','库存'])
        sheet2.append(['茶叶',3])
        stream = io.BytesIO()
        book.save(stream)
        source = self.store.import_file('销售.xlsx', stream.getvalue())
        self.assertEqual(source['table_count'],2)
        self.assertEqual(source['row_count'],2)
        self.assertEqual(self.store.preview(source['id'],'库存')['rows'],[['茶叶',3]])
        profile = self.store.profile(source['id'])
        inventory = next(table for table in profile['tables'] if table['name'] == '库存')
        stock = next(column for column in inventory['columns'] if column['name'] == '库存')
        self.assertEqual(inventory['row_count'], 1)
        self.assertEqual(stock['semantic']['role'], 'measure')
        updated = self.store.update_semantics(source['id'], [{
            'table': '库存', 'column': '库存', 'role': 'measure', 'aggregation': 'sum'
        }])
        inventory = next(table for table in updated['tables'] if table['name'] == '库存')
        stock = next(column for column in inventory['columns'] if column['name'] == '库存')
        self.assertEqual(stock['semantic']['aggregation'], 'sum')
        self.assertEqual(stock['semantic']['status'], 'confirmed')

    def test_reject_and_rollback(self):
        for filename, data in [('bad.csv', b'a,b\n1,2,3'), ('bad.xlsx',b'not a workbook'), ('bad.exe',b'1'), ('bad.csv',b'')]:
            with self.assertRaises(SourceError):
                self.store.import_file(filename,data)
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(SourceNotFound):
            self.store.resolve('../demo')
        with self.assertRaises(SourceNotFound):
            self.store.resolve('demo')
        with self.assertRaises(SourceNotFound):
            self.store.preview('demo','demo; DROP TABLE demo')
        with self.assertRaises(SourceNotFound):
            self.store.update('demo',archived=True)

    def test_profile_and_semantic_confirmation_persist(self):
        data = (
            'request_id,endpoint,latency_ms,status_code,created_at,amount,region,is_active\n'
            'req-001,/v1/chat,120,200,2026-12-01T10:00:00Z,19.9,US,1\n'
            'req-002,/v1/chat,80,500,2026-12-02T10:00:00Z,25.0,CA,0\n'
            'req-003,/v1/embed,95,200,2026-12-03T10:00:00Z,,US,1\n'
        ).encode()
        source = self.store.import_file('events.csv', data)
        profile = self.store.profile(source['id'])
        table = profile['tables'][0]
        fields = {column['name']: column for column in table['columns']}

        self.assertEqual(table['row_count'], 3)
        self.assertEqual(table['column_count'], 8)
        self.assertEqual(fields['amount']['null_count'], 1)
        self.assertEqual(fields['amount']['minimum'], 19.9)
        self.assertEqual(fields['amount']['maximum'], 25.0)
        self.assertEqual(fields['amount']['semantic']['suggested_role'], 'measure')
        self.assertEqual(fields['request_id']['semantic']['role'], 'identifier')
        self.assertEqual(fields['endpoint']['semantic']['suggested_role'], 'dimension')
        self.assertEqual(fields['latency_ms']['semantic']['role'], 'measure')
        self.assertEqual(fields['latency_ms']['semantic']['inferred_unit'], 'ms')
        self.assertIsNone(fields['amount']['semantic']['inferred_unit'])
        self.assertEqual(fields['status_code']['semantic']['role'], 'status')
        self.assertEqual(fields['created_at']['semantic']['role'], 'time')
        self.assertEqual(fields['created_at']['date_parse_count'], 3)
        self.assertEqual(fields['created_at']['date_parse_ratio'], 1.0)
        self.assertEqual(fields['region']['semantic']['role'], 'geo')
        self.assertEqual(fields['is_active']['semantic']['role'], 'boolean')

        updated = self.store.update_semantics(source['id'], [{
            'table': 'events',
            'column': 'amount',
            'role': 'measure',
            'aggregation': 'avg',
            'unit': 'USD',
        }])
        amount = next(c for c in updated['tables'][0]['columns'] if c['name'] == 'amount')
        self.assertEqual(amount['semantic']['status'], 'confirmed')
        self.assertEqual(amount['semantic']['source'], 'user')
        self.assertEqual(amount['semantic']['aggregation'], 'avg')
        self.assertEqual(amount['semantic']['unit'], 'USD')

        reopened = SourceStore(self.root / 'sources')
        persisted = reopened.profile(source['id'])
        amount = next(c for c in persisted['tables'][0]['columns'] if c['name'] == 'amount')
        self.assertEqual(amount['semantic']['role'], 'measure')
        self.assertEqual(amount['semantic']['aggregation'], 'avg')
        self.assertEqual(amount['semantic']['unit'], 'USD')

    def test_uci_bike_sharing_schema_uses_confirmation_for_ambiguous_fields(self):
        from sql_agent.semantic_context import build_semantic_context
        import json

        fixture = Path(__file__).parent / 'fixtures' / 'uci_bike_sharing_hour_sample.csv'
        source = self.store.import_file('bike-sharing.csv', fixture.read_bytes())
        table_name = source['tables'][0]['name']
        profile = self.store.profile(source['id'])
        table = profile['tables'][0]
        fields = {column['name']: column for column in table['columns']}

        self.assertEqual(table['row_count'], 80)
        self.assertEqual(table['column_count'], 17)
        self.assertIsNone(fields['dteday']['semantic']['role'])
        self.assertEqual(fields['dteday']['semantic']['suggested_role'], 'time')
        self.assertEqual(fields['dteday']['semantic']['status'], 'needs_confirmation')
        self.assertEqual(fields['workingday']['semantic']['role'], 'boolean')
        # The sampled rows contain only holiday=0, so a binary role cannot be inferred safely.
        self.assertIsNone(fields['holiday']['semantic']['role'])
        self.assertIsNone(fields['holiday']['semantic']['suggested_role'])
        self.assertEqual(fields['holiday']['semantic']['status'], 'unclassified')
        self.assertEqual(fields['season']['semantic']['suggested_role'], 'dimension')
        self.assertEqual(fields['cnt']['semantic']['suggested_role'], 'measure')
        # A unique numeric row index is not silently accepted as a business measure.
        self.assertIsNone(fields['instant']['semantic']['role'])
        self.assertEqual(fields['instant']['semantic']['status'], 'needs_confirmation')

        updated = self.store.update_semantics(source['id'], [
            {'table': table_name, 'column': 'dteday', 'role': 'time'},
            {'table': table_name, 'column': 'season', 'role': 'dimension'},
            {'table': table_name, 'column': 'cnt', 'role': 'measure',
             'aggregation': 'sum', 'unit': 'rentals'},
        ])
        context = build_semantic_context(updated)
        payload = json.loads(context.split('\n', 1)[1])
        by_name = {field['column']: field for field in payload['fields']}

        self.assertEqual(by_name['dteday']['status'], 'user_confirmed')
        self.assertEqual(by_name['dteday']['role'], 'time')
        self.assertEqual(by_name['season']['role'], 'dimension')
        self.assertEqual(by_name['cnt']['role'], 'measure')
        self.assertEqual(by_name['cnt']['aggregation'], 'sum')
        self.assertEqual(by_name['cnt']['unit'], 'rentals')
        self.assertNotIn('2011-01-01', context)

    def test_phone_number_is_identifier_not_measure(self):
        source = self.store.import_file(
            'contacts.csv',
            b'phone_number,number\n13800138000,1\n13900139000,2\n13700137000,3'
        )
        profile = self.store.profile(source['id'])
        fields = {column['name']: column for column in profile['tables'][0]['columns']}
        self.assertEqual(fields['phone_number']['semantic']['role'], 'identifier')
        self.assertIsNone(fields['phone_number']['minimum'])
        self.assertIsNone(fields['phone_number']['maximum'])
        self.assertIsNone(fields['number']['semantic']['role'])
        self.assertEqual(fields['number']['semantic']['suggested_role'], 'dimension')
        self.assertIsNone(fields['number']['minimum'])
        self.assertIsNone(fields['number']['maximum'])

        updated = self.store.update_semantics(source['id'], [{
            'table': 'contacts', 'column': 'number', 'role': 'measure', 'aggregation': 'avg'
        }])
        number = next(c for c in updated['tables'][0]['columns'] if c['name'] == 'number')
        self.assertEqual(number['minimum'], 1)
        self.assertEqual(number['maximum'], 3)

    def test_single_binary_value_does_not_imply_boolean(self):
        source = self.store.import_file('constant.csv', b'quantity\n0\n0')
        profile = self.store.profile(source['id'])
        semantic = profile['tables'][0]['columns'][0]['semantic']
        self.assertEqual(semantic['role'], 'measure')
        self.assertNotEqual(semantic['suggested_role'], 'boolean')

    def test_ambiguous_state_field_requires_confirmation(self):
        source = self.store.import_file('states.csv', '\n'.join(['state', 'CA', 'NY']).encode())
        profile = self.store.profile(source['id'])
        semantic = profile['tables'][0]['columns'][0]['semantic']
        self.assertIsNone(semantic['role'])
        self.assertEqual(semantic['suggested_role'], 'geo')
        self.assertEqual(semantic['status'], 'needs_confirmation')

    def test_metadata_only_update_does_not_confirm_suggested_role(self):
        source = self.store.import_file('states.csv', '\n'.join(['state', 'CA', 'NY']).encode())
        self.assertEqual(source['row_count'], 2, source)
        table_name = source['tables'][0]['name']
        column_name = source['tables'][0]['columns'][0]['name']
        self.assertEqual(column_name, 'state', source)
        updated = self.store.update_semantics(source['id'], [{
            'table': table_name, 'column': column_name, 'unit': 'state code'
        }])
        semantic = updated['tables'][0]['columns'][0]['semantic']
        self.assertIsNone(semantic['role'])
        self.assertEqual(semantic['suggested_role'], 'geo')
        self.assertEqual(semantic['status'], 'needs_confirmation')
        self.assertEqual(semantic['source'], 'none')
        self.assertEqual(semantic['unit'], 'state code')

        refreshed = self._recompute_profile(source['id'])
        refreshed_semantic = refreshed['tables'][0]['columns'][0]['semantic']
        self.assertEqual(refreshed_semantic['status'], 'needs_confirmation')
        self.assertEqual(refreshed_semantic['unit'], 'state code')

        with self.assertRaises(SourceError):
            self.store.update_semantics(source['id'], [{
                'table': table_name, 'column': column_name, 'aggregation': 'count'
            }])

    def test_metadata_only_updates_preserve_auto_applied_role(self):
        source = self.store.import_file('amount.csv', b'amount\n12\n18\n25')
        profile = self.store.profile(source['id'])
        field = profile['tables'][0]['columns'][0]
        self.assertEqual(field['semantic']['role'], 'measure')
        self.assertEqual(field['semantic']['status'], 'auto')

        updated = self.store.update_semantics(source['id'], [{
            'table': 'amount', 'column': 'amount', 'unit': 'USD', 'aggregation': 'avg'
        }])
        field = updated['tables'][0]['columns'][0]
        self.assertEqual(field['semantic']['role'], 'measure')
        self.assertEqual(field['semantic']['status'], 'auto')
        self.assertEqual(field['semantic']['source'], 'auto')
        self.assertFalse(field['semantic']['confirmed'])
        self.assertEqual(field['semantic']['unit'], 'USD')
        self.assertEqual(field['semantic']['aggregation'], 'avg')

        refreshed = self._recompute_profile(source['id'])
        refreshed_field = refreshed['tables'][0]['columns'][0]
        self.assertEqual(refreshed_field['semantic']['status'], 'auto')
        self.assertEqual(refreshed_field['semantic']['unit'], 'USD')
        self.assertEqual(refreshed_field['semantic']['aggregation'], 'avg')

    def test_mixed_type_and_partial_date_columns_are_profiled_conservatively(self):
        data = (
            'record_id,amount,event_at,empty_field\n'
            '001,12,2026-12-01T10:00:00Z,\n'
            '002,unknown,2026-12-02T10:00:00Z,\n'
            '003,15,not-a-date,\n'
            '004,,2026-12-04T10:00:00Z,\n'
        ).encode()
        source = self.store.import_file('mixed.csv', data)
        profile = self.store.profile(source['id'])
        fields = {column['name']: column for column in profile['tables'][0]['columns']}

        self.assertEqual(fields['record_id']['storage_type'], 'TEXT')
        self.assertEqual(fields['record_id']['semantic']['role'], 'identifier')
        self.assertEqual(fields['amount']['storage_type'], 'TEXT')
        self.assertEqual(fields['amount']['non_null_count'], 3)
        self.assertEqual(fields['amount']['null_count'], 1)
        self.assertNotEqual(fields['amount']['semantic']['role'], 'measure')
        self.assertEqual(fields['event_at']['date_parse_count'], 3)
        self.assertEqual(fields['event_at']['date_parse_ratio'], 0.75)
        self.assertNotEqual(fields['event_at']['semantic']['role'], 'time')
        self.assertEqual(fields['empty_field']['non_null_count'], 0)
        self.assertEqual(fields['empty_field']['null_count'], 4)
        self.assertEqual(fields['empty_field']['semantic']['status'], 'unclassified')

        rows = self.store.preview(source['id'], 'mixed')['rows']
        self.assertEqual(rows[0], ['001', '12', '2026-12-01T10:00:00Z', None])
        self.assertEqual(rows[1][1], 'unknown')

    def test_semantic_update_rejects_unknown_column(self):
        source = self.store.import_file('inventory.csv', b'item,quantity\nTea,4')
        with self.assertRaises(SourceError):
            self.store.update_semantics(source['id'], [{
                'table': 'inventory', 'column': 'missing', 'role': 'measure'
            }])

    def test_history_binding_and_migration(self):
        history = HistoryStore(self.root / 'history.db')
        with closing(sqlite3.connect(history.path)) as db, db:
            db.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')), revision INTEGER NOT NULL DEFAULT 0)")
        history.initialize()
        original = history.append(None,None,'old','answer',[],[],source_id='a'*32,source_name='测试数据源')
        history.initialize()
        self.assertEqual(history.source(original['session_id'])[0],'a'*32)
        entry = history.append(None,None,'q','a',[],[],source_id='a'*32,source_name='销售')
        sid = entry['session_id']
        self.assertEqual(history.detail(sid)['source_id'],'a'*32)
        rev, _ = history.context(sid)
        with self.assertRaises(SessionChanged):
            history.append(sid,rev,'q','a',[],[],source_id='demo')
        history.append(sid,rev,'next','a',[],[],source_id='a'*32)
        self.assertEqual(history.detail(sid)['turn_count'],2)



    def test_csv_delimiter_detection_preserves_original_text_and_quoting(self):
        for delimiter in (',', ';', '\t', '|'):
            data = f'name{delimiter} notes\nA{delimiter} hello\nB{delimiter} world\n'
            imported = self.store.import_file('spaces.csv', data.encode())
            table = imported['tables'][0]
            self.assertEqual(self.store.preview(imported['id'], table['name'])['rows'],
                             [['A', ' hello'], ['B', ' world']])
            quoted = f'name{delimiter}notes\nA{delimiter}"say ""hi"""\nB{delimiter}"line 1\nline 2"\n'
            imported = self.store.import_file('quoted.csv', quoted.encode())
            table = imported['tables'][0]
            self.assertEqual(self.store.preview(imported['id'], table['name'])['rows'],
                             [['A', 'say "hi"'], ['B', 'line 1\nline 2']])

    def test_numeric_missing_markers_do_not_rewrite_text_categories(self):
        imported = self.store.import_file(
            'markers.csv', b'measure,category\n1.5,NA\nNA,Namibia\nN/A,NA\nNULL,CA\nNaN,US\n'
        )
        table = imported['tables'][0]
        self.assertEqual([c['type'] for c in table['columns']], ['REAL', 'TEXT'])
        self.assertEqual(self.store.preview(imported['id'], table['name'])['rows'],
                         [[1.5, 'NA'], [None, 'Namibia'], [None, 'NA'], [None, 'CA'], [None, 'US']])


    def test_uci_bank_marketing_semicolon_csv_preserves_17_column_schema(self):
        fixture = Path(__file__).parent / 'fixtures' / 'uci_bank_marketing_sample.csv'
        source = self.store.import_file('bank-marketing.csv', fixture.read_bytes())
        table = source['tables'][0]
        fields = {column['name']: column for column in table['columns']}

        self.assertEqual(source['row_count'], 200)
        self.assertEqual(source['table_count'], 1)
        self.assertEqual(len(table['columns']), 17)
        self.assertEqual(fields['age']['type'], 'INTEGER')
        self.assertEqual(fields['job']['type'], 'TEXT')
        self.assertEqual(fields['balance']['type'], 'INTEGER')
        self.assertEqual(fields['y']['type'], 'TEXT')
        self.assertEqual(
            self.store.preview(source['id'], table['name'])['rows'][0],
            [58, 'management', 'married', 'tertiary', 'no', 2143, 'yes', 'no',
             'unknown', 5, 'may', 261, 1, -1, 0, 'unknown', 'no'],
        )

    def test_uci_wine_quality_full_semicolon_csv_imports_numeric_schema(self):
        fixture = Path(__file__).parent / 'fixtures' / 'uci_winequality_white.csv'
        source = self.store.import_file('winequality-white.csv', fixture.read_bytes())
        table = source['tables'][0]
        fields = {column['name']: column for column in table['columns']}

        self.assertEqual(source['row_count'], 4898)
        self.assertEqual(len(table['columns']), 12)
        self.assertEqual(fields['fixed_acidity']['type'], 'REAL')
        self.assertEqual(fields['volatile_acidity']['type'], 'REAL')
        self.assertEqual(fields['quality']['type'], 'INTEGER')
        profile = self.store.profile(source['id'])
        quality = next(c for c in profile['tables'][0]['columns'] if c['name'] == 'quality')
        self.assertEqual(quality['null_count'], 0)

    def test_palmer_penguins_numeric_missing_markers_become_null_but_text_na_is_preserved(self):
        fixture = Path(__file__).parent / 'fixtures' / 'palmer_penguins.csv'
        source = self.store.import_file('penguins.csv', fixture.read_bytes())
        table = source['tables'][0]
        fields = {column['name']: column for column in table['columns']}
        profile = self.store.profile(source['id'])
        profiled = {column['name']: column for column in profile['tables'][0]['columns']}

        self.assertEqual(source['row_count'], 344)
        self.assertEqual(len(table['columns']), 8)
        self.assertEqual(fields['bill_length_mm']['type'], 'REAL')
        self.assertEqual(fields['flipper_length_mm']['type'], 'INTEGER')
        self.assertEqual(fields['sex']['type'], 'TEXT')
        self.assertEqual(profiled['bill_length_mm']['null_count'], 2)
        self.assertEqual(profiled['bill_depth_mm']['null_count'], 2)
        self.assertEqual(profiled['flipper_length_mm']['null_count'], 2)
        self.assertEqual(profiled['body_mass_g']['null_count'], 2)
        self.assertEqual(profiled['sex']['null_count'], 0)
        self.assertEqual(
            self.store.preview(source['id'], table['name'])['rows'][3],
            ['Adelie', 'Torgersen', None, None, None, None, 'NA', 2007],
        )



def test_permanent_delete_removes_source_bytes_and_keeps_metadata_tombstone(tmp_path):
    store = SourceStore(tmp_path / 'sources')
    source = store.import_file('inventory.csv', b'amount\n4\n7', 'Inventory')
    source_id = source['id']
    source_dir = store.root / source_id
    assert (source_dir / 'data.db').is_file()
    assert (source_dir / 'meta.json').is_file()
    assert (source_dir / 'profile.json').is_file()

    with store.lease(source_id, purpose='analysis'):
        with unittest.TestCase().assertRaises(SourceInUse):
            store.delete(source_id)
        assert store.resolve(source_id)[1]['name'] == 'Inventory'

    tombstone = store.delete(source_id, preserved_dependencies={
        'conversations': {'conversations': 1, 'turns': 2}
    })
    assert tombstone['name'] == 'Inventory'
    assert tombstone['preserved_dependencies']['conversations']['turns'] == 2
    assert not source_dir.exists()
    assert store.list() == []
    assert store.deleted_meta(source_id)['deleted_at']
    with unittest.TestCase().assertRaises(SourceDeleted):
        store.resolve(source_id, allow_archived=True)

    reopened = SourceStore(store.root)
    assert reopened.deleted_meta(source_id)['name'] == 'Inventory'
    assert reopened.list() == []


def test_interrupted_delete_never_restores_partial_source(tmp_path, monkeypatch):
    from sql_agent import sources as module
    store = SourceStore(tmp_path / 'sources')
    source_id = store.import_file('values.csv', b'amount\n4\n7')['id']
    original = module.shutil.rmtree

    def partial_failure(path):
        (path / 'data.db').unlink()
        raise PermissionError('simulated lock')

    with monkeypatch.context() as patch:
        patch.setattr(module.shutil, 'rmtree', partial_failure)
        with unittest.TestCase().assertRaises(SourceError):
            store.delete(source_id)
    assert not (store.root / source_id).exists()
    assert store.deleted_meta(source_id)['cleanup_pending'] is True
    with unittest.TestCase().assertRaises(SourceDeleted):
        store.resolve(source_id, allow_archived=True)
    reopened = SourceStore(store.root)
    assert reopened.deleted_meta(source_id)['cleanup_pending'] is False
    assert not (store.root / ('.deleting-' + source_id)).exists()
    assert reopened.list() == []



def test_managed_source_rejects_linked_internal_files(tmp_path):
    import pytest

    store = SourceStore(tmp_path / "sources")
    for filename in ("data.db", "meta.json", "profile.json"):
        source = store.import_file("metrics.csv", b"value\n1\n2\n")
        internal = store.root / source["id"] / filename
        outside = tmp_path / (source["id"] + "-" + filename)
        internal.rename(outside)
        original = outside.read_bytes()
        try:
            internal.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("Creating symlinks is unavailable in this environment")
        with pytest.raises(SourceNotFound):
            store.resolve(source["id"], allow_archived=True)
        with pytest.raises(SourceNotFound):
            store.profile(source["id"])
        with pytest.raises(SourceNotFound):
            store.delete(source["id"])
        assert outside.read_bytes() == original
        assert source["id"] not in {item["id"] for item in store.list()}
