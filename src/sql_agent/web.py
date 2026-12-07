"""Local sales dashboard and question history API."""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import extract_final_text, run_agent
from .ecommerce import DEMO_DB, ROOT, build_demo_database, get_dashboard

STATIC_DIR = Path(__file__).parent / 'static'
HISTORY_DB = ROOT / 'data' / 'query_history.db'


class Question(BaseModel):
    question: str = Field(max_length=2000)


def create_app(data_path: Path = DEMO_DB, history_path: Path = HISTORY_DB, agent_runner=None) -> FastAPI:
    data_path, history_path = Path(data_path), Path(history_path)
    runner = agent_runner or run_agent

    @asynccontextmanager
    async def lifespan(app):
        if not data_path.exists():
            build_demo_database(data_path)
        history_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(history_path) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS query_history (
                id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
                question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL,
                query_results_json TEXT NOT NULL DEFAULT '[]')''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(query_history)')}
            if 'query_results_json' not in columns:
                # Upgrade existing local history without rewriting or dropping rows.
                db.execute("ALTER TABLE query_history ADD COLUMN query_results_json TEXT NOT NULL DEFAULT '[]'")
        yield

    app = FastAPI(title='Sales Studio', lifespan=lifespan)

    @app.get('/api/dashboard')
    def dashboard():
        return get_dashboard(data_path)

    @app.get('/api/history')
    def history():
        with sqlite3.connect(history_path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute('SELECT * FROM query_history ORDER BY id DESC LIMIT 50').fetchall()
        return [{'id': row['id'], 'created_at': row['created_at'], 'question': row['question'],
                 'answer': row['answer'], 'sql': json.loads(row['sql_json']),
                 'query_results': json.loads(row['query_results_json'])} for row in rows]

    @app.delete('/api/history/{entry_id}')
    def delete_history(entry_id: int):
        with sqlite3.connect(history_path) as db:
            deleted = db.execute('DELETE FROM query_history WHERE id = ?', (entry_id,)).rowcount
        if not deleted:
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    @app.post('/api/query')
    async def query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入销售数据问题。')
        try:
            result = await runner(question, db_path=data_path, verbose=False)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请检查本地 .env 文件。') from exc
            raise HTTPException(502, '模型调用失败，请检查服务配置并重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请检查服务配置并重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        with sqlite3.connect(history_path) as db:
            db.execute('INSERT INTO query_history(question,answer,sql_json,query_results_json) VALUES(?,?,?,?)',
                       (question, answer, json.dumps(sql, ensure_ascii=False),
                        json.dumps(query_results, ensure_ascii=False, allow_nan=False)))
        return {'answer': answer, 'sql': sql, 'query_results': query_results}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
