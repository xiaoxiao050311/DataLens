"""E6: imported SQLite files retain relational structure and use the shared source registry."""
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from datalens.sources import SourceStore, SourceError, import_byte_limit
from datalens.sqlite_import import SQLITE_MAX_BYTES
from datalens.web import create_app

JOIN = 'SELECT SUM(c.amount) FROM child c JOIN parent p ON c.parent_id=p.id'


def database(path, extra=''):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE parent(id INTEGER PRIMARY KEY, name VARCHAR(20));
            CREATE TABLE child(code TEXT PRIMARY KEY, parent_id INTEGER REFERENCES parent(id),
                               amount DECIMAL(8,2), mixed TEXT);
            CREATE INDEX child_parent ON child(parent_id);
            INSERT INTO parent VALUES(1,'alpha'),(2,'beta');
            INSERT INTO child VALUES('001',1,2.5,'001'),('002',2,7.5,'unknown');
        """ + extra)
    return path.read_bytes()


@pytest.mark.parametrize('suffix', ['.db', '.sqlite', '.SQLITE3'])
def test_sqlite_copy_preserves_relations(tmp_path, suffix):
    original = tmp_path / 'original.db'
    data = database(original)
    store = SourceStore(tmp_path / 'sources')
    source = store.import_file('relational'+suffix, data, 'Relational')
    path, meta = store.resolve(source['id'])
    assert path.read_bytes() == original.read_bytes() == data
    assert path != original
    assert source['table_count'] == 2 and source['row_count'] == 4
    assert source['kind'] == suffix[1:].lower()
    child = next(t for t in meta['tables'] if t['name'] == 'child')
    assert child['foreign_keys'][0][2:5] == ['parent', 'parent_id', 'id']
    assert child['columns'][2]['declared_type'] == 'DECIMAL(8,2)'
    assert child['columns'][2]['type'] == 'REAL'
    assert child['columns'][0]['primary_key'] == 1
    profile = next(t for t in store.profile(source['id'])['tables'] if t['name'] == 'child')
    assert profile['columns'][0]['semantic']['role'] == 'identifier'
    assert store.preview(source['id'], 'child')['rows'][0] == ['001', 1, 2.5, '001']
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        assert db.execute(JOIN).fetchone() == (10.0,)
        assert db.execute("SELECT name FROM sqlite_schema WHERE name='child_parent'").fetchone()
    assert len(store.list()) == 1
    assert import_byte_limit('a.sqlite') == SQLITE_MAX_BYTES
    assert import_byte_limit('a.csv') == 10*1024*1024


@pytest.mark.parametrize('extra', [
    'CREATE VIEW v AS SELECT * FROM child;',
    'CREATE TRIGGER t AFTER INSERT ON child BEGIN SELECT 1; END;',
    "INSERT INTO child VALUES('003',1,3,x'ff');",
    'CREATE TABLE generated(a INT,b INT GENERATED ALWAYS AS (a+1));',
    'CREATE TABLE big(n INTEGER); INSERT INTO big VALUES(9007199254740992);',
])
def test_unsupported_schema_or_values_roll_back(tmp_path, extra):
    store = SourceStore(tmp_path / 'sources')
    data = database(tmp_path/'bad.db', extra)
    with pytest.raises(SourceError):
        store.import_file('bad.db', data)
    assert store.list() == []
    assert list(store.root.iterdir()) == []


def test_bad_header_truncated_wal_and_virtual(tmp_path):
    store = SourceStore(tmp_path/'sources')
    p = tmp_path/'original.db'
    good = database(p)
    for bad in [b'not sqlite', good[:-1], good[:18]+b'\x02\x02'+good[20:]]:
        with pytest.raises(SourceError):
            store.import_file('bad.db', bad)
    with closing(sqlite3.connect(p)) as db, db:
        try:
            db.execute('CREATE VIRTUAL TABLE virtual USING fts5(body)')
        except sqlite3.OperationalError:
            pytest.skip('SQLite build has no FTS5')
    with pytest.raises(SourceError):
        store.import_file('virtual.db', p.read_bytes())
    assert store.list() == []


def test_sqlite_api_analysis_and_evaluation(tmp_path):
    data = database(tmp_path/'original.db')
    calls = []
    async def runner(question, **kwargs):
        calls.append(kwargs['db_path'])
        with closing(sqlite3.connect(kwargs['db_path'].resolve().as_uri()+'?mode=ro', uri=True)) as db:
            answer = str(db.execute(JOIN).fetchone()[0])
        return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text', text=answer)]}],
                'executed_sql':[], 'query_results':[]}
    with TestClient(create_app(tmp_path/'history.db', agent_runner=runner), base_url='http://127.0.0.1') as c:
        h = {'Content-Type':'application/octet-stream'}
        assert c.post('/api/sources/import?filename=bad.db', content=b'bad', headers=h).status_code == 400
        imported = c.post('/api/sources/import?filename=relations.sqlite', content=data, headers=h)
        assert imported.status_code == 201, imported.text
        sid = imported.json()['id']
        assert c.get('/api/sources').json()[0]['id'] == sid
        answer = c.post('/api/query', json={'question':'sum by relation','source_id':sid})
        assert answer.status_code == 200, answer.text
        assert answer.json()['answer'] == '10.0'
        assert calls[0].read_bytes() == data
        created = c.post('/api/evaluation/datasets', json={'source_id':sid,'name':'Relational benchmark'})
        assert created.status_code == 201, created.text
        dsid = created.json()['dataset']['id']
        preview = c.post(f'/api/evaluation/datasets/{dsid}/cases/preview',
                         json={'question':'sum','reference_sql':JOIN})
        assert preview.status_code == 200, preview.text
        body = preview.json()['preview']
        assert body['expected_result']['rows'] == [[10.0]]
        confirmed = c.post(f'/api/evaluation/datasets/{dsid}/cases/confirm',
                           json={'preview_id':body['preview_id'],"business_reviewed": True, 'confirmed':True,'answer_format':'scalar'})
        assert confirmed.status_code == 200, confirmed.text
        assert calls[0].read_bytes() == data


async def test_sqlite_real_mcp_readonly(tmp_path):
    from datalens.agent import mcp_tool_runner
    from datalens.sql_result import decode_sql_result
    data = database(tmp_path/'original.db')
    store = SourceStore(tmp_path/'sources')
    src = store.import_file('original.db', data)
    path, _ = store.resolve(src['id'])
    schema = await mcp_tool_runner('get_schema', {}, path)
    assert 'REFERENCES parent' in schema and 'DECIMAL(8,2)' in schema
    result = decode_sql_result(await mcp_tool_runner('run_sql', {'query':JOIN}, path))
    assert result['status'] == 'success' and result['rows'] == [[10.0]]
    rejected = decode_sql_result(await mcp_tool_runner('run_sql', {'query':'DELETE FROM child'}, path))
    assert rejected['status'] == 'error'
    assert path.read_bytes() == data


def test_sqlite_long_identifiers_can_be_confirmed(tmp_path):
    table = ' table::name '
    field = ' ' + 'a' * 80 + '::field '
    p = tmp_path / 'quoted.db'
    with closing(sqlite3.connect(p)) as db, db:
        db.execute(f'CREATE TABLE "{table}" ("{field}" INTEGER)')
        db.execute(f'INSERT INTO "{table}" VALUES (8)')
    with TestClient(create_app(tmp_path/'history.db'), base_url='http://127.0.0.1') as c:
        r = c.post('/api/sources/import?filename=quoted.db', content=p.read_bytes(),
                   headers={'Content-Type':'application/octet-stream'})
        assert r.status_code == 201, r.text
        sid = r.json()['id']
        saved = c.put(f'/api/sources/{sid}/semantics', json={'updates': [
            {'table': table, 'column': field, 'role': 'measure', 'aggregation': 'sum'}]})
        assert saved.status_code == 200, saved.text
        assert saved.json()['tables'][0]['columns'][0]['name'] == field
