"""Local AI data analysis workbench API."""

from __future__ import annotations

import asyncio
import json
import threading
from uuid import uuid4
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, SecretStr
import httpx

from .execution import ExecutionTrace, GenerationStopped, check_stop
from .agent import extract_final_text, run_agent, test_model_connection
from .semantic_context import build_semantic_context
from .model_settings import LOCAL_HOSTS, SettingsError
from .model_catalog import ModelCatalogStore, discover_models, MAX_MODELS
from .history import HistoryStore, SessionChanged, SessionNotFound, LEGACY_SOURCE_ID
from .exports import ExportError, export_csv, export_ai_table, export_markdown, export_html
from .sources import SourceStore, SourceError, SourceNotFound, MAX_BYTES
from .evaluation import load_attacks
from .evaluation.datasets import (DatasetNotFound, DatasetStale, EvaluationDatasetError,
                                  EvaluationDatasetStore)
from .evaluation.__main__ import run_safety, select_models
from .evaluation.jobs import EvaluationJobs, JobConflict, JobNotFound, MAX_MODELS_PER_RUN

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).parent / 'static'
HISTORY_DB = PROJECT_ROOT / 'data' / 'query_history.db'


class Question(BaseModel):
    question: str = Field(max_length=2000)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    source_id: str | None = Field(default=None, max_length=32)
    model_provider_id: str | None = Field(default=None, max_length=80)
    model_id: str | None = Field(default=None, max_length=256)


class ModelConfiguration(BaseModel):
    provider: str
    base_url: str
    model: str
    api_key: SecretStr | None = None
    keep_api_key: bool = False


class ProviderDraft(BaseModel):
    provider_id: str | None = Field(default=None, max_length=80)
    name: str = Field(max_length=80)
    protocol: str
    base_url: str
    models: list[str] = Field(default_factory=list, max_length=MAX_MODELS)
    api_key: SecretStr | None = None
    keep_api_key: bool = False

    def arguments(self):
        return dict(pid=self.provider_id, name=self.name, protocol=self.protocol,
                    base_url=self.base_url, models=self.models,
                    api_key=self.api_key.get_secret_value() if self.api_key else None,
                    keep_api_key=self.keep_api_key)


class Selection(BaseModel):
    provider_id: str = Field(max_length=80)
    model: str = Field(max_length=256)



class EvaluationRequest(BaseModel):
    mode: Literal['live','safety'] = 'live'
    models: list[Selection] = Field(default_factory=list, max_length=MAX_MODELS_PER_RUN)
    dataset_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    case_ids: list[str] = Field(default_factory=list, max_length=100)
    confirmed: bool = False


class EvaluationDatasetCreate(BaseModel):
    source_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetDuplicate(BaseModel):
    name: str | None = Field(default=None, max_length=80)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    case_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    def evaluation_dataset_action(action):
        try:
            return action()
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except EvaluationDatasetError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法读取或保存自定义测试集，请检查本地目录。') from None

    @app.get('/api/evaluation/datasets', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_list(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': evaluation_datasets.list()}

    @app.post('/api/evaluation/datasets', status_code=201, dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_create(body: EvaluationDatasetCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(
            lambda: {'dataset': evaluation_datasets.create(body.source_id, body.name, body.description)}
        )

    @app.get('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_detail(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {'dataset': evaluation_datasets.get(dataset_id)})

    @app.post('/api/evaluation/datasets/{dataset_id}/duplicate', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_duplicate(dataset_id: str, body: EvaluationDatasetDuplicate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.duplicate(dataset_id, body.name)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_update(dataset_id: str, body: EvaluationDatasetUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.update(dataset_id, **updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_delete(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete(dataset_id)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(dataset_id, body.question, body.reference_sql)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance, case_id=body.case_id,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.add_unscored_case(dataset_id, body.question, body.category)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete_case(dataset_id, case_id)
        })

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': None, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN, 'cases': []}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids or body.dataset_id:
                    raise ValueError('安全回归不需要选择模型、测试题或数据源。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            if not body.dataset_id:
                raise ValueError('请选择一个自定义测试集。')
            dataset, source_path, cases = evaluation_datasets.prepare_run(body.dataset_id, body.case_ids)
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live', selected, cases, dataset=dataset, source_path=source_path)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except DatasetNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409,str(exc)) from None
        except (EvaluationDatasetError, SettingsError, ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}

class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    case_ids: list[str] = Field(default_factory=list, max_length=100)
    confirmed: bool = False

class EvaluationDatasetCreate(BaseModel):
    source_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    def evaluation_dataset_action(action):
        try:
            return action()
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except EvaluationDatasetError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法读取或保存自定义测试集，请检查本地目录。') from None

    @app.get('/api/evaluation/datasets', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_list(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': evaluation_datasets.list()}

    @app.post('/api/evaluation/datasets', status_code=201, dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_create(body: EvaluationDatasetCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(
            lambda: {'dataset': evaluation_datasets.create(body.source_id, body.name, body.description)}
        )

    @app.get('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_detail(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {'dataset': evaluation_datasets.get(dataset_id)})

    @app.put('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_update(dataset_id: str, body: EvaluationDatasetUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.update(dataset_id, **updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_delete(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete(dataset_id)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(dataset_id, body.question, body.reference_sql)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.add_unscored_case(dataset_id, body.question, body.category)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete_case(dataset_id, case_id)
        })

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}

class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    case_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    def evaluation_dataset_action(action):
        try:
            return action()
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except EvaluationDatasetError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法读取或保存自定义测试集，请检查本地目录。') from None

    @app.get('/api/evaluation/datasets', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_list(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': evaluation_datasets.list()}

    @app.post('/api/evaluation/datasets', status_code=201, dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_create(body: EvaluationDatasetCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(
            lambda: {'dataset': evaluation_datasets.create(body.source_id, body.name, body.description)}
        )

    @app.get('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_detail(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {'dataset': evaluation_datasets.get(dataset_id)})

    @app.put('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_update(dataset_id: str, body: EvaluationDatasetUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.update(dataset_id, **updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_delete(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete(dataset_id)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(dataset_id, body.question, body.reference_sql)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.add_unscored_case(dataset_id, body.question, body.category)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete_case(dataset_id, case_id)
        })

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': None, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN, 'cases': []}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids or body.dataset_id:
                    raise ValueError('安全回归不需要选择模型、测试题或数据源。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            if not body.dataset_id:
                raise ValueError('请选择一个自定义测试集。')
            dataset, source_path, cases = evaluation_datasets.prepare_run(body.dataset_id, body.case_ids)
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live', selected, cases, dataset=dataset, source_path=source_path)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except DatasetNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409,str(exc)) from None
        except (EvaluationDatasetError, SettingsError, ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}

class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    case_ids: list[str] = Field(default_factory=list, max_length=100)
    confirmed: bool = False

class EvaluationDatasetCreate(BaseModel):
    source_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    def evaluation_dataset_action(action):
        try:
            return action()
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except EvaluationDatasetError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法读取或保存自定义测试集，请检查本地目录。') from None

    @app.get('/api/evaluation/datasets', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_list(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': evaluation_datasets.list()}

    @app.post('/api/evaluation/datasets', status_code=201, dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_create(body: EvaluationDatasetCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(
            lambda: {'dataset': evaluation_datasets.create(body.source_id, body.name, body.description)}
        )

    @app.get('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_detail(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {'dataset': evaluation_datasets.get(dataset_id)})

    @app.put('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_update(dataset_id: str, body: EvaluationDatasetUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.update(dataset_id, **updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_delete(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete(dataset_id)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(dataset_id, body.question, body.reference_sql)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.add_unscored_case(dataset_id, body.question, body.category)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete_case(dataset_id, case_id)
        })

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}

class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    def evaluation_dataset_action(action):
        try:
            return action()
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except EvaluationDatasetError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法读取或保存自定义测试集，请检查本地目录。') from None

    @app.get('/api/evaluation/datasets', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_list(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': evaluation_datasets.list()}

    @app.post('/api/evaluation/datasets', status_code=201, dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_create(body: EvaluationDatasetCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(
            lambda: {'dataset': evaluation_datasets.create(body.source_id, body.name, body.description)}
        )

    @app.get('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_detail(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {'dataset': evaluation_datasets.get(dataset_id)})

    @app.put('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_update(dataset_id: str, body: EvaluationDatasetUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.update(dataset_id, **updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_delete(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete(dataset_id)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(dataset_id, body.question, body.reference_sql)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.add_unscored_case(dataset_id, body.question, body.category)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete_case(dataset_id, case_id)
        })

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': None, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN, 'cases': []}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids or body.dataset_id:
                    raise ValueError('安全回归不需要选择模型、测试题或数据源。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            if not body.dataset_id:
                raise ValueError('请选择一个自定义测试集。')
            dataset, source_path, cases = evaluation_datasets.prepare_run(body.dataset_id, body.case_ids)
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live', selected, cases, dataset=dataset, source_path=source_path)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except DatasetNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409,str(exc)) from None
        except (EvaluationDatasetError, SettingsError, ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}

class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    case_ids: list[str] = Field(default_factory=list, max_length=100)
    confirmed: bool = False

class EvaluationDatasetCreate(BaseModel):
    source_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    def evaluation_dataset_action(action):
        try:
            return action()
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except EvaluationDatasetError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法读取或保存自定义测试集，请检查本地目录。') from None

    @app.get('/api/evaluation/datasets', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_list(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': evaluation_datasets.list()}

    @app.post('/api/evaluation/datasets', status_code=201, dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_create(body: EvaluationDatasetCreate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(
            lambda: {'dataset': evaluation_datasets.create(body.source_id, body.name, body.description)}
        )

    @app.get('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_detail(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {'dataset': evaluation_datasets.get(dataset_id)})

    @app.put('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_update(dataset_id: str, body: EvaluationDatasetUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'dataset': evaluation_datasets.update(dataset_id, **updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_dataset_delete(dataset_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete(dataset_id)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(dataset_id, body.question, body.reference_sql)
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.add_unscored_case(dataset_id, body.question, body.category)
        })

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True)
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'deleted': evaluation_datasets.delete_case(dataset_id, case_id)
        })

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default='', max_length=500)


class EvaluationDatasetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=500)


class EvaluationReferencePreview(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    reference_sql: str = Field(min_length=1, max_length=16384)


class EvaluationReferenceConfirm(BaseModel):
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}

class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
)
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] = 'none'
    ordered: bool = False
    tolerance: float = Field(default=0.000001, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自由探索', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['none', 'scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=64)
    role: Literal['time', 'dimension', 'measure', 'identifier', 'status', 'geo', 'text', 'boolean', 'unknown'] | None = None
    aggregation: Literal['sum', 'avg', 'min', 'max', 'count', 'count_distinct', 'none'] | None = None
    unit: str | None = Field(default=None, max_length=32)


class SemanticUpdate(BaseModel):
    updates: list[SemanticFieldUpdate] = Field(min_length=1, max_length=1200)


def local_only(request: Request):
    # The workbench has no authentication and is intentionally local-only.
    # Reject cross-origin requests and DNS rebinding on credential endpoints.
    if request.url.hostname not in LOCAL_HOSTS:
        raise HTTPException(403, '此功能仅允许在本机工作台中访问。')
    origin = request.headers.get('origin')
    if origin and origin != f'{request.url.scheme}://{request.url.netloc}':
        raise HTTPException(403, '禁止跨站访问本机工作台。')


def local_settings_only(request: Request):
    local_only(request)
    if request.method in ('POST', 'PUT') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models

    async def evaluation_runner(question, db_path, settings):
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', [])}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            jobs.shutdown()

    app = FastAPI(title='SQL Analyst Agent', lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message})
        return await request_validation_exception_handler(request, exc)

    def resolve_settings(body: ModelConfiguration):
        try:
            return settings_store.resolve(body.provider, body.base_url, body.model,
                                          body.api_key.get_secret_value() if body.api_key else None,
                                          body.keep_api_key)
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def get_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            settings, source = settings_store.current()
            return settings.public(source)
        except SettingsError as exc:
            raise HTTPException(500, str(exc)) from None

    @app.put('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def save_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        with settings_store.lock:
            settings = resolve_settings(body)
            try:
                settings_store.save(settings)
            except SettingsError as exc:
                raise HTTPException(409, str(exc)) from None
            except OSError:
                raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None
        return settings.public('local')

    @app.delete('/api/model-settings', dependencies=[Depends(local_settings_only)])
    def reset_model_settings(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            with settings_store.lock:
                settings_store.reset()
                settings, source = settings_store.current()
        except SettingsError as exc:
            raise HTTPException(409, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法恢复 .env 配置，请检查目录写入权限。') from None
        return settings.public(source)

    @app.post('/api/model-settings/test', dependencies=[Depends(local_settings_only)])
    def check_model_settings(body: ModelConfiguration, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        settings = resolve_settings(body)
        try:
            return probe(settings)
        except Exception as exc:
            status = getattr(exc, 'status_code', None)
            if isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            if status in (401, 403):
                message = '认证失败，请检查 API Key 和模型权限。'
            elif status == 404:
                message = '接口或模型不存在，请检查 Base URL 和模型名称。'
            elif status == 429:
                message = '调用受限，请检查模型额度、余额或频率限制。'
            elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                message = '连接超时，请检查模型服务是否已启动、网络是否可达。'
            else:
                message = '模型测试失败，请检查地址、模型名称及工具调用兼容性。'
            raise HTTPException(502, message) from None

    def catalog_response(response: Response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SettingsError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法保存本地模型配置，请检查目录写入权限。') from None

    @app.get('/api/model-catalog', dependencies=[Depends(local_settings_only)])
    def get_catalog(response: Response):
        return catalog_response(response, settings_store.public_catalog)

    @app.put('/api/model-catalog/provider', dependencies=[Depends(local_settings_only)])
    def save_provider(body: ProviderDraft, response: Response):
        return catalog_response(response, lambda: settings_store.upsert(**body.arguments()))

    @app.put('/api/model-catalog/active', dependencies=[Depends(local_settings_only)])
    def select_model(body: Selection, response: Response):
        return catalog_response(response, lambda: settings_store.activate(body.provider_id, body.model))

    @app.delete('/api/model-catalog/provider/{provider_id}', dependencies=[Depends(local_settings_only)])
    def remove_provider(provider_id: str, response: Response):
        return catalog_response(response, lambda: settings_store.delete_provider(provider_id))

    def draft_action(body: ProviderDraft, response: Response, action, require_models):
        def execute():
            with settings_store.lock:
                _, _, settings = settings_store.draft(**body.arguments(), require_models=require_models)
            try:
                return action(settings)
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                if status in (401, 403):
                    message = '认证失败，请检查 API Key 和权限。'
                elif status == 429:
                    message = '调用受限，请检查模型额度或频率限制。'
                elif isinstance(exc, (httpx.TimeoutException, TimeoutError)) or type(exc).__name__ == 'APITimeoutError':
                    message = '连接超时，请检查模型服务。'
                else:
                    message = '接口请求失败，请检查 API 地址和协议。若不支持自动获取模型列表，可手动批量填写。'
                raise HTTPException(502, message) from None
        return catalog_response(response, execute)

    @app.post('/api/model-catalog/discover', dependencies=[Depends(local_settings_only)])
    def discover_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, lambda settings: {'models': discover(settings)}, False)

    @app.post('/api/model-catalog/test', dependencies=[Depends(local_settings_only)])
    def test_catalog(body: ProviderDraft, response: Response):
        return draft_action(body, response, probe, True)

    # Evaluation endpoints may spend model API credits and expose report data,
    # so apply the same local-origin/JSON safeguards as model settings.
    @app.get('/evaluation')
    def evaluation_page():
        return FileResponse(STATIC_DIR / 'evaluation.html')

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': DATASET_VERSION, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'max_models': MAX_MODELS_PER_RUN,
                'cases': [{k: c[k] for k in ('id','category','question','answer_format')}
                          for c in load_cases()]}

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': jobs.history(limit)}

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.load_report(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': jobs.snapshot()}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids:
                    raise ValueError('安全回归不需要选择模型或测试题。')
                return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            pairs = [(m.provider_id, m.model) for m in body.models]
            if not pairs or len(set(pairs)) != len(pairs):
                raise ValueError('请选择不同的模型。')
            ids = set(body.case_ids)
            cases = [c for c in load_cases() if c['id'] in ids]
            if not cases or len(cases) != len(ids) or len(ids) != len(body.case_ids):
                raise ValueError('请选择有效且不重复的测试题。')
            with settings_store.lock:
                selected = select_models(settings_store,pairs)
            return {'run': jobs.start('live',selected,cases)}
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except (SettingsError,ValueError) as exc:
            raise HTTPException(400,str(exc)) from None

    @app.post('/api/evaluation/run/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    def evaluation_cancel(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': jobs.cancel(run_id)}
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/cases/{model_index}/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_detail(run_id: str, model_index: int, case_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return jobs.detail(run_id,model_index,case_id)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None

    @app.get('/api/evaluation/run/{run_id}/report/{fmt}', dependencies=[Depends(local_settings_only)])
    def evaluation_report(run_id: str, fmt: Literal['json','md']):
        try:
            path = jobs.report(run_id,fmt)
        except JobNotFound as exc:
            raise HTTPException(404,str(exc)) from None
        return FileResponse(path, filename=f'sql-analyst-agent-evaluation-{run_id}.{fmt}',
                            media_type='application/json' if fmt == 'json' else 'text/markdown',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/settings')
    def settings_page():
        return FileResponse(STATIC_DIR / 'settings.html')

    @app.get('/sources')
    def sources_page():
        return FileResponse(STATIC_DIR / 'sources.html')

    def source_action(response, action):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return action()
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, ValueError):
            raise HTTPException(500, '无法读取或保存数据源，请检查本地目录。') from None

    @app.get('/api/sources', dependencies=[Depends(local_only)])
    def source_list(response: Response):
        return source_action(response, sources.list)

    @app.post('/api/sources/import', status_code=201, dependencies=[Depends(local_only)])
    async def source_import(request: Request, response: Response,
                            filename: str = Query(min_length=1,max_length=255),
                            name: str | None = Query(default=None,max_length=80)):
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/octet-stream':
            raise HTTPException(415, '请选择 CSV 或 XLSX 文件上传。')
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BYTES:
                raise HTTPException(413, '文件大小不能超过 10 MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(source_action,response,lambda: sources.import_file(filename,bytes(data),name))

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response):
        return source_action(response, lambda: sources.profile(source_id))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.sessions()

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return store.detail(session_id, before_id)
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    def attachment(content, filename, media_type):
        return Response(content, media_type=media_type, headers={
            'Content-Disposition': f'attachment; filename="{filename}"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        })

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/export/{fmt}',
             dependencies=[Depends(local_only)])
    def export_turn(session_id: str, turn_id: int, fmt: Literal['md','html']):
        turn = saved_turn(session_id, turn_id)
        try:
            content, media_type = {
                'md': (export_markdown, 'text/markdown'),
                'html': (export_html, 'text/html'),
            }[fmt]
            return attachment(content(turn), f'sql-analyst-agent-analysis-{turn_id}.{fmt}', media_type)
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post('/api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx',
              dependencies=[Depends(local_settings_only)])
    def export_rendered_table(session_id: str, turn_id: int, table_index: int, body: AITableExport):
        saved_turn(session_id, turn_id)
        if table_index < 1:
            raise HTTPException(404, '表格不存在。')
        try:
            return attachment(export_ai_table(body.rows),
                              f'sql-analyst-agent-analysis-{turn_id}-ai-table-{table_index}.xlsx',
                              'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        except ExportError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv',
             dependencies=[Depends(local_only)])
    def export_query_csv(session_id: str, turn_id: int, query_index: int):
        turn = saved_turn(session_id, turn_id)
        try:
            content = export_csv(turn, query_index)
            partial = '-partial' if turn['query_results'][query_index-1].get('truncated') else ''
            return attachment(content,
                              f'sql-analyst-agent-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def delete_conversation(session_id: str):
        if not store.delete_session(session_id):
            raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    def delete_history(entry_id: int):
        if not store.delete(entry_id):
            raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            revision, context = store.context(body.session_id)
            if body.session_id:
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的是旧版内置数据源，现已停用。历史内容仍可查看；请导入自己的数据并新建分析。')
                if body.source_id is not None and body.source_id != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                source_id = body.source_id
                if not source_id:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = sources.resolve(source_id, allow_archived=bool(body.session_id))
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError('请选择完整的供应商和模型。')
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
        except SettingsError:
            raise HTTPException(400, '所选模型已不存在或未配置，请刷新模型列表后选择。') from None
        return question, revision, context, source_id, query_path, source, settings

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None):
        question, revision, context, source_id, query_path, source, settings = prepared
        try:
            check_stop(cancelled)
            try:
                profile = await run_in_threadpool(sources.profile, source_id)
                semantic_context = build_semantic_context(profile)
            except Exception:
                # The live Schema remains usable if optional profile metadata is unavailable.
                semantic_context = ""
                if event_sink:
                    event_sink({'type': 'semantic_context_warning'})

            options = {'semantic_context': semantic_context}
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                  model_settings=settings, **options)
            check_stop(cancelled)
            answer = extract_final_text(result)
            if not answer:
                raise ValueError('The model did not provide a final answer')
        except GenerationStopped:
            raise
        except SettingsError:
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        except Exception as exc:
            raise HTTPException(502, '模型调用失败，请打开「模型设置」测试连接后重试。') from exc
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        try:
            return store.append(body.session_id, revision, question, answer, sql, query_results,
                                source_id=source_id, source_name=source['name'], run_stats=trace.summary() if trace else None)
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return await execute_query(body, prepare_query(body))

    active_streams = {}

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        prepared = prepare_query(body)
        if len(active_streams) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')
        if body.session_id and any(item['session_id'] == body.session_id for item in active_streams.values()):
            raise HTTPException(409, '此会话已有分析正在进行。')
        run_id = str(uuid4())
        stop = threading.Event()
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        trace = ExecutionTrace()
        job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False}
        active_streams[run_id] = job

        def emit(event):
            if stop.is_set():
                return
            trace.record(event)
            def enqueue():
                if not stop.is_set():
                    queue.put_nowait(event)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                enqueue()
            elif not loop.is_closed():
                loop.call_soon_threadsafe(enqueue)

        async def work():
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set, trace=trace)
                job['done'] = True
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                job['done'] = True
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                job['done'] = True
                queue.put_nowait({'type': 'error', 'detail': '分析未完成，请检查本地服务后重试。'})

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                stop.set()
                active_streams.pop(run_id, None)
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        job = active_streams.get(run_id)
        if job is None or job['done']:
            return {'stopped': False}
        job['stop'].set()
        job['queue'].put_nowait({'type': 'cancelled'})
        return {'stopped': True}

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


app = create_app()
