import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from openpyxl import Workbook
from sql_agent.sources import SourceStore, SourceError, SourceNotFound
from sql_agent.history import HistoryStore, SessionChanged


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.demo = self.root / 'demo.db'
        with closing(sqlite3.connect(self.demo)) as db, db:
            db.execute('CREATE TABLE demo (id INTEGER)')
        self.store = SourceStore(self.root / 'sources', self.demo)

    def test_csv(self):
        data = '城市,数量,金额,编码,城市\n长沙,3,2.5,001,湖南\n深圳,4,,002,广东\n'.encode('gb18030')
        source = self.store.import_file('销售.csv', data, '我的销售')
        self.assertEqual(source['row_count'], 2)
        table = source['tables'][0]
        self.assertEqual([c['type'] for c in table['columns']], ['TEXT','INTEGER','REAL','TEXT','TEXT'])
        self.assertEqual(table['columns'][-1]['name'], '城市_2')
        self.assertEqual(self.store.preview(source['id'],table['name'])['rows'][0], ['长沙',3,2.5,'001','湖南'])
        self.assertEqual(len(self.store.list()), 2)
        self.store.update(source['id'], name='改名', archived=True)
        self.assertRaises(SourceError, self.store.resolve, source['id'])
        self.assertEqual(self.store.resolve(source['id'], allow_archived=True)[1]['name'], '改名')
        self.store.update(source['id'], archived=False)
        self.assertEqual(self.store.resolve(source['id'])[1]['archived'], False)
        self.assertEqual(self.store.preview('demo','demo')['rows'], [])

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

    def test_reject_and_rollback(self):
        for filename, data in [('bad.csv', b'a,b\n1,2,3'), ('bad.xlsx',b'not a workbook'), ('bad.exe',b'1'), ('bad.csv',b'')]:
            with self.assertRaises(SourceError):
                self.store.import_file(filename,data)
        self.assertEqual(len(self.store.list()),1)
        with self.assertRaises(SourceNotFound):
            self.store.resolve('../demo')
        with self.assertRaises(SourceNotFound):
            self.store.preview('demo','demo; DROP TABLE demo')
        with self.assertRaises(SourceError):
            self.store.update('demo',archived=True)

    def test_history_binding_and_migration(self):
        history = HistoryStore(self.root / 'history.db')
        with closing(sqlite3.connect(history.path)) as db, db:
            db.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')), updated_at TEXT NOT NULL DEFAULT (datetime('now')), revision INTEGER NOT NULL DEFAULT 0)")
        history.initialize()
        original = history.append(None,None,'old','answer',[],[])
        history.initialize()
        self.assertEqual(history.source(original['session_id'])[0],'demo')
        entry = history.append(None,None,'q','a',[],[],source_id='a'*32,source_name='销售')
        sid = entry['session_id']
        self.assertEqual(history.detail(sid)['source_id'],'a'*32)
        rev, _ = history.context(sid)
        with self.assertRaises(SessionChanged):
            history.append(sid,rev,'q','a',[],[],source_id='demo')
        history.append(sid,rev,'next','a',[],[],source_id='a'*32)
        self.assertEqual(history.detail(sid)['turn_count'],2)
