"""Local sales dashboard and question history API."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import extract_final_text, run_agent
from .ecommerce import DEMO_DB, ROOT, build_demo_database, get_dashboard
from .history import HistoryStore, SessionChanged, SessionNotFound

STATIC_DIR = Path(__file__).parent / 'static'
HISTORY_DB = ROOT / 'data' / 'query_history.db'


class Question(BaseModel):
    question: str = Field(max_length=2000)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)


def create_app(data_path: Path = DEMO_DB, history_path: Path = HISTORY_DB, agent_runner=None) -> FastAPI:
    data_path, history_path = Path(data_path), Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)

    @asynccontextmanager
    async def lifespan(app):
        if not data_path.exists():
            build_demo_database(data_path)
        store.initialize()
        yield

    app = FastAPI(title='Sales Studio', lifespan=lifespan)

    @app.get('/api/dashboard')
    def dashboard():
        return get_dashboard(data_path)

    @app.get('/api/history')
    def history():
        return store.recent()

    @app.get('/api/conversations')
    def conversations():
        return store.sessions()

    @app.get('/api/conversations/{session_id}')
    def conversation(session_id: str, before_id: int | None = Query(default=None, gt=0)):
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    @app.delete('/api/conversations/{session_id}')
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}')
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    @app.post('/api/query')
    async def query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入销售数据问题。')
        try:
            revision, context = store.context(body.session_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        try:
            result = await runner(question, db_path=data_path, verbose=False, conversation_history=context)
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
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
