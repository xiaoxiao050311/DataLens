"""Local AI data analysis workbench API."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import threading
from uuid import uuid4
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, Field, SecretStr
import httpx

from . import __version__
from .compaction import ContextBudgetExceeded
from .openai_compat import IncompleteModelResponse
from .recovery import PARTIAL_ANSWER, capture_summary_context, resume_summary
from .analysis_scope import ScopeConflict, ScopeError
from .applied_basis import applied_basis
from .execution import ExecutionTrace, GenerationStopped, check_stop, pause_analysis_plan, resume_analysis_plan
from .agent import extract_final_text, run_agent, test_model_connection
from .semantic_context import build_semantic_context
from .model_settings import LOCAL_HOSTS, SettingsError
from .model_catalog import ModelCatalogStore, discover_models, MAX_MODELS
from .history import (GroupConflict, GroupError, GroupNotFound, HistoryBusyError, HistoryStore,
                      InvalidSessionTitle, SessionChanged, SessionNotFound, LEGACY_SOURCE_ID, _UNSET, is_sqlite_busy)
from .exports import ExportError, export_csv, export_ai_table, export_markdown, export_html
from .sources import SourceStore, SourceDeleted, SourceError, SourceInUse, SourceNotFound, import_byte_limit
from .source_backup import BACKUP_MAX_BYTES, export_backup, export_database, restore_backup
from .evaluation import load_attacks
from .evaluation.datasets import (DatasetNotFound, DatasetStale,
                                  EvaluationDatasetError, EvaluationDatasetStore, check_reference_draft_budget, database_fingerprint,
                                  ReferencePreviewExpired, reference_suggestions, schema_fingerprint)
from .evaluation.__main__ import run_safety, select_models
from .evaluation.reference_generation import prepare_reference_answer, reference_model as default_reference_model, reference_schema
from .evaluation.reference_facts import explicit_order, reference_facts
from .evaluation.reference_intent import prepare_compiled_reference, reference_intent_schema
from .evaluation.jobs import EvaluationJobs, JobConflict, JobNotFound, JobStartError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).parent / 'static'
HISTORY_DB = PROJECT_ROOT / 'data' / 'query_history.db'


class SummaryRetry(BaseModel):
    model_provider_id: str | None = Field(default=None, max_length=80)
    model_id: str | None = Field(default=None, max_length=256)


class Question(BaseModel):
    question: str = Field(max_length=2000)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    source_id: str | None = Field(default=None, max_length=32)
    model_provider_id: str | None = Field(default=None, max_length=80)
    model_id: str | None = Field(default=None, max_length=256)
    group_id: str | None = Field(default=None, min_length=1, max_length=36)


class AnalysisScopeUpdate(BaseModel):
    expected_id: str | None = Field(default=None, max_length=36)
    topic: str = Field(min_length=1, max_length=40)
    rules: list[str] = Field(min_length=1, max_length=6)
    source_turn_id: int | None = Field(default=None, gt=0)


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
    models: list[Selection] = Field(default_factory=list)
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


class EvaluationCheckLabel(BaseModel):
    id: str = Field(pattern=r'^[a-f0-9]{32}$')
    label: str = Field(default='', max_length=60)


class EvaluationReferenceCheck(EvaluationCheckLabel):
    sql: str = Field(default='', max_length=16384)
    purpose: str = Field(default='', max_length=240)


class EvaluationDraft(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    draft_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    case_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    answer_format: Literal['auto', 'scalar', 'table'] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)

    def preview_options(self):
        options = self.model_dump(include={'draft_id', 'case_id', 'answer_format', 'expected_revision',
                                           'ordered', 'tolerance'}, exclude_none=True)
        if self.answer_format == 'auto' or self.tolerance is not None:
            options.setdefault('ordered', explicit_order(self.question))
        if options.get('ordered') is False and explicit_order(self.question):
            raise HTTPException(400, "问题指定了排序，请保留行顺序或修改问题。")
        return options


class EvaluationReferencePreview(EvaluationDraft):
    reference_sql: str | None = Field(default=None, min_length=1, max_length=16384)
    checks: list[EvaluationReferenceCheck] | None = None


class EvaluationReferenceConfirm(BaseModel):
    expected_revision: int | None = Field(default=None, ge=0)
    preview_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    case_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    confirmed: bool
    category: str = Field(default='自定义', min_length=1, max_length=60)
    answer_format: Literal['scalar', 'table'] | None = None
    draft_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class EvaluationUnscoredCase(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    category: str = Field(default='自定义', min_length=1, max_length=60)


class EvaluationCaseUpdate(BaseModel):
    expected_revision: int | None = Field(default=None, ge=0)
    labels: dict[str, str] | None = None
    question: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=1, max_length=60)
    answer_format: Literal['scalar', 'table'] | None = None
    ordered: bool | None = None
    tolerance: float | None = Field(default=None, ge=0, le=1)


class EvaluationSqlSuggestion(EvaluationDraft):
    checks: list[EvaluationReferenceCheck] = Field(default_factory=list)
    model_provider_id: str | None = Field(default=None, max_length=80)
    model_id: str | None = Field(default=None, max_length=256)


class EvaluationHistoryDelete(BaseModel):
    run_ids: list[str] = Field(default_factory=list, max_length=200)
    clear_all: bool = False
    mode: Literal['live', 'safety'] | None = None


class AITableExport(BaseModel):
    rows: list[list[str]] = Field(min_length=1, max_length=500)


class ConversationGroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ConversationMetaUpdate(BaseModel):
    pinned: bool | None = None
    group_id: str | None = Field(default=None, max_length=36)
    title: str | None = Field(default=None, max_length=80)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    archived: bool | None = None


class SourceDeleteRequest(BaseModel):
    confirmed: bool = False


class SemanticFieldUpdate(BaseModel):
    table: str = Field(min_length=1, max_length=100)
    column: str = Field(min_length=1, max_length=100)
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
    if request.method in ('POST', 'PUT', 'PATCH') and request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, '请使用 JSON 请求。')


@contextmanager
def conversation_action(response: Response):
    response.headers['Cache-Control'] = 'no-store'
    try:
        yield
    except (GroupError, InvalidSessionTitle) as exc:
        raise HTTPException(400, str(exc)) from None
    except GroupNotFound:
        raise HTTPException(404, '数据集分组不存在。') from None
    except GroupConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except SessionNotFound:
        raise HTTPException(404, '会话不存在，请新建会话或重新选择。') from None
    except (HistoryBusyError, sqlite3.Error, OSError) as exc:
        if isinstance(exc, HistoryBusyError) or (isinstance(exc, sqlite3.OperationalError) and is_sqlite_busy(exc)):
            raise HTTPException(503, '历史记录数据库暂时繁忙，请稍后重试。') from None
        raise HTTPException(500, '无法处理会话数据，请检查本地数据库后重试。') from None


def create_app(history_path: Path = HISTORY_DB, agent_runner=None,
               settings_path: Path | None = None, model_tester=None, model_discoverer=None,
               evaluation_safety=None, reference_model=None, *, enable_reference_intent: bool = False) -> FastAPI:
    history_path = Path(history_path)
    runner = agent_runner or run_agent
    store = HistoryStore(history_path)
    sources = SourceStore(history_path.parent / "sources")
    evaluation_datasets = EvaluationDatasetStore(history_path.parent / "evaluation_sets", sources)
    settings_store = ModelCatalogStore(settings_path or history_path.with_name('model_settings.json'))
    probe = model_tester or test_model_connection
    discover = model_discoverer or discover_models
    make_reference = reference_model or default_reference_model

    async def evaluation_runner(question, db_path, settings, *, cancelled=None, reference_mode=False):
        options = {"cancelled": cancelled, "mark_sql_evidence": True,
                   "reference_mode": reference_mode} if agent_runner is None else {}
        result = await runner(question, db_path=db_path, verbose=False,
                              conversation_history=[], model_settings=settings, **options)
        return {'answer': extract_final_text(result), 'query_results': result.get('query_results', []),
                'analysis_incomplete': bool(result.get('analysis_incomplete'))}

    jobs = EvaluationJobs(history_path.parent / 'evaluation_reports' / 'web',
                          evaluation_runner, evaluation_safety or run_safety)
    # Acquire before any job, dataset, or source lock.
    evaluation_mutation_lock = threading.Lock()
    active_streams = {}
    active_queries = {}
    active_streams_lock = asyncio.Lock()
    completed_stream_results = {}

    # Both query transports share the same concurrency/deletion guard.
    # Call these helpers only while holding active_streams_lock.
    def session_is_active(session_id):
        return bool(session_id) and (
            session_id in active_queries.values()
            or any(item['session_id'] == session_id for item in active_streams.values())
        )

    def check_analysis_available(session_id):
        if session_is_active(session_id):
            raise HTTPException(409, '此会话已有分析正在进行。')
        if len(active_streams) + len(active_queries) >= 4:
            raise HTTPException(429, '同时运行的分析过多，请等待已有分析结束。')

    def remember_stream_result(run_id, outcome):
        now = asyncio.get_running_loop().time()
        for cached_id, cached in list(completed_stream_results.items()):
            if cached['expires_at'] <= now:
                completed_stream_results.pop(cached_id, None)
        completed_stream_results[run_id] = {
            'expires_at': now + 120.0,
            'outcome': outcome,
        }
        while len(completed_stream_results) > 32:
            completed_stream_results.pop(next(iter(completed_stream_results)), None)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        try:
            yield
        finally:
            async with active_streams_lock:
                pending = []
                for item in list(active_streams.values()):
                    task = item.get('task')
                    if not item.get('saving'):
                        item['stop'].set()
                    if task is not None and not task.done():
                        pending.append(task)
            await run_in_threadpool(jobs.shutdown)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    app = FastAPI(title='DataLens', version=__version__, lifespan=lifespan)

    @app.exception_handler(StarletteHTTPException)
    async def private_http_error(request: Request, exc: StarletteHTTPException):
        response = await http_exception_handler(request, exc)
        if request.url.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        path = request.url.path
        is_group_route = path == '/api/conversation-groups' or path.startswith('/api/conversation-groups/')
        is_session_meta_patch = (
            request.method == 'PATCH' and path.startswith('/api/conversations/') and path.count('/') == 3
        )
        if is_group_route or is_session_meta_patch:
            if is_group_route and any(
                error['loc'] == ('body', 'name') and error['type'] == 'string_too_short'
                for error in exc.errors()
            ):
                return JSONResponse(status_code=400, content={'detail': '分组名称不能为空。'},
                                    headers={'Cache-Control': 'no-store'})
            return JSONResponse(status_code=422, content={'detail': '会话请求格式不正确，请检查输入。'},
                                headers={'Cache-Control': 'no-store'})
        if request.url.path.startswith(('/api/model-settings', '/api/model-catalog', '/api/evaluation', '/api/sources')):
            # FastAPI otherwise includes the input value in validation errors.
            message = ('评估请求格式不正确，请检查输入。' if request.url.path.startswith('/api/evaluation')
                       else '模型配置格式不正确，请检查输入。')
            if request.url.path.startswith('/api/sources'):
                message = '数据源请求格式不正确。'
            return JSONResponse(status_code=422, content={'detail': message},
                                headers={'Cache-Control': 'no-store'})
        response = await request_validation_exception_handler(request, exc)
        if request.url.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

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
        except JobConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except ReferencePreviewExpired as exc:
            raise HTTPException(400, str(exc), headers={'X-DataLens-Preview': 'expired'}) from None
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

        def delete():
            with evaluation_mutation_lock:
                if jobs.is_active():
                    raise JobConflict('评估任务正在运行或停止中，请等待任务结束后再删除测试集。')
                return {'deleted': evaluation_datasets.delete(dataset_id)}

        return evaluation_dataset_action(delete)

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/preview',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_preview(dataset_id: str, body: EvaluationReferencePreview, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'preview': evaluation_datasets.preview(
                dataset_id, body.question, body.reference_sql,
                checks=[item.model_dump() for item in body.checks] if body.checks is not None else None,
                **body.preview_options(),
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/suggest-sql',
              dependencies=[Depends(local_settings_only)])
    async def evaluation_case_suggest_sql(dataset_id: str, body: EvaluationSqlSuggestion, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        options = body.preview_options()
        try:
            drafted_checks = [item.model_dump(exclude_defaults=True) for item in body.checks]
            check_reference_draft_budget(drafted_checks)
            dataset = evaluation_datasets.get(dataset_id)
            if dataset.get('source_deleted'):
                raise HTTPException(410, '原数据源已永久删除，不能生成参考 SQL。')
            if dataset.get('stale'):
                raise DatasetStale("数据源已变化，请先复制测试集，再在副本中重新预览并确认参考 SQL。")
            if not dataset.get('source_available') or dataset.get('source_archived'):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。")
            if body.case_id:
                current = next((c for c in dataset['cases'] if c['id'] == body.case_id), None)
                if not current or ((body.expected_revision is not None or current.get('scoring_version') == 2
                                    or 'ordered' in options) and current.get('revision', 0) != body.expected_revision):
                    raise DatasetStale("题目已在其他窗口更新，请重新打开后再生成。")
            if body.model_provider_id is not None or body.model_id is not None:
                if not body.model_provider_id or not body.model_id:
                    raise SettingsError("请选择完整的供应商和模型。")
                settings = settings_store.for_selection(body.model_provider_id, body.model_id)
            else:
                settings, _ = settings_store.current()
            if body.draft_id is not None:
                if body.answer_format is None:
                    raise EvaluationDatasetError("请选择单值回答或表格回答。")
                source_id = dataset["source_id"]
                with sources.lease(source_id, purpose="reference_sql") as (db_path, _):
                    schema_loader = reference_intent_schema if enable_reference_intent else reference_schema
                    schema = await run_in_threadpool(schema_loader, db_path)
                    facts = await run_in_threadpool(reference_facts, db_path, include_columns=not enable_reference_intent)
                    semantics = ''
                    if not enable_reference_intent:
                        profile = await run_in_threadpool(sources.profile, source_id, refresh=False)
                        semantics = build_semantic_context(profile, relevant_to=body.question)

                async def verify(checks, issue_confirmation):
                    return await run_in_threadpool(
                        evaluation_datasets.preview, dataset_id, body.question, checks=checks,
                        **options, issue_confirmation=issue_confirmation,
                    )

                try:
                    async with asyncio.timeout(90):
                        if enable_reference_intent:
                            generated = await prepare_compiled_reference(
                                make_reference, settings, body.question, body.answer_format, schema, facts, verify,
                            )
                        else:
                            generated = await prepare_reference_answer(
                                make_reference, settings, body.question,
                                'table' if body.answer_format == 'auto' else body.answer_format, schema, facts, verify,
                                require_contract=reference_model is None,
                                ordered=options.get('ordered', False), tolerance=options.get('tolerance', 1e-6),
                                drafted_checks=drafted_checks, semantic_context=semantics,
                            )
                except TimeoutError:
                    raise HTTPException(504, "参考答案本次未能在时限内生成并核实，未改变已保存的题目。") from None
                return {**generated, "source_name": dataset.get("source_name"), "model": settings.model}

            # API compatibility for older clients, without granting automatic confirmation.
            prompt = (
                "为问题准备可由数据验证的参考 SQL。先列全问题要求的检查项；"
                "只把题目要求的独立检查列为检查项；辅助查询、重试和同项重复都不要列为检查项。"
                "在当前真实 Schema 内分别执行必要的只读 SQLite SELECT；每项 SQL 独立执行，"
                "同一张结果表使用有意义的不同列名，不同表可以同名，每项不超过 20 列；字段很多时优先用按字段汇总的行表示，不编造数据。"
                "无法查询或没有相应结果的检查项也要保留，query 为 null；不要以一项代替整题。"
                "检查项名称用简短的中文说明实际核验内容，不写查询值；看不出用途时可以留空。"
                "最终返回 JSON 对象，格式为 "
                '{"checks":[{"id":"仅沿用已提供检查项的标识","label":"检查项名称","query":1}]}。'
                "query 填写工具实际 evidence_ref 的编号（例如 [[query:1]] 填写数字 1），不要引用失败查询；"
                "没有预设检查项时省略 id；有预设检查项时保留它们的 id 和含义。\n"
                + json.dumps({"question": body.question, "checks": [item.model_dump(include={'id', 'label'}) for item in body.checks]},
                             ensure_ascii=False)
            )
            # Protect the source for the entire candidate-generation task.
            source_id = dataset['source_id']
            with sources.lease(source_id, purpose='reference_sql') as (db_path, source):
                with TemporaryDirectory(prefix='datalens-reference-') as tmp:
                    snapshot = Path(tmp) / 'reference.db'
                    try:
                        profile = await run_in_threadpool(sources.profile, source_id)
                        semantic_context = build_semantic_context(profile)
                    except Exception:
                        semantic_context = ""
                    await run_in_threadpool(shutil.copyfile, db_path, snapshot)
                    if (await run_in_threadpool(database_fingerprint, snapshot) != dataset['source_fingerprint']
                            or await run_in_threadpool(schema_fingerprint, snapshot) != dataset['schema_fingerprint']):
                        raise DatasetStale("准备候选 SQL 时数据源发生变化，请刷新测试集；若已过期，请先复制测试集，再在副本中重新预览并确认参考 SQL。")
                    options = {"mark_sql_evidence": True, "reference_mode": True} if agent_runner is None else {}
                    result = await runner(
                        prompt, db_path=snapshot, verbose=False, conversation_history=[],
                        model_settings=settings, semantic_context=semantic_context, **options,
                    )
            final_text = extract_final_text(result) if result.get("messages") else result.get("answer", "")
            candidates = reference_suggestions(
                {**result, "answer": final_text}, drafted_checks,
            )
            if not candidates["checks"] and not candidates["unassigned"]:
                message = ("本轮未能在处理预算内形成可用的参考 SQL，请检查问题或手动填写。"
                           if candidates["generation_incomplete"] else "Agent 未生成可用 SQL，请手动填写参考 SQL。")
                raise HTTPException(422, message)
            only = candidates["checks"][0] if len(candidates["checks"]) == 1 and not candidates["unassigned"] else None
            # Legacy clients consume one successful query without a checklist.
            if (not drafted_checks and not candidates["checks"] and len(candidates["unassigned"]) == 1
                    and not candidates["generation_incomplete"] and not candidates["failed_attempts"]):
                only = candidates["unassigned"][0]
            return {**candidates, "sql": only["sql"] if only else None,
                    "source_name": source.get("name"), "model": settings.model}
        except SourceDeleted as exc:
            raise HTTPException(410, str(exc)) from None
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except DatasetStale as exc:
            raise HTTPException(409, str(exc)) from None
        except (EvaluationDatasetError, SettingsError) as exc:
            raise HTTPException(400, str(exc)) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "未能生成参考答案，请检查当前模型配置后重试。") from None

    @app.post('/api/evaluation/datasets/{dataset_id}/cases/confirm',
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_confirm(dataset_id: str, body: EvaluationReferenceConfirm, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.confirm_case(
                dataset_id, body.preview_id, confirmed=body.confirmed,
                category=body.category, answer_format=body.answer_format,
                ordered=body.ordered, tolerance=body.tolerance, case_id=body.case_id, draft_id=body.draft_id,
                expected_revision=body.expected_revision,
            )
        })

    @app.post('/api/evaluation/datasets/{dataset_id}/cases', status_code=201,
              dependencies=[Depends(local_settings_only)])
    def evaluation_case_create_unscored(dataset_id: str, body: EvaluationUnscoredCase, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        raise HTTPException(400, "新测试题请选择单值或表格回答，并确认参考查询结果。")

    @app.put('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
             dependencies=[Depends(local_settings_only)])
    def evaluation_case_update(dataset_id: str, case_id: str, body: EvaluationCaseUpdate, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        updates = body.model_dump(exclude_unset=True, exclude={'expected_revision'})
        return evaluation_dataset_action(lambda: {
            'case': evaluation_datasets.update_case(dataset_id, case_id, updates, expected_revision=body.expected_revision)
        })

    @app.delete('/api/evaluation/datasets/{dataset_id}/cases/{case_id}',
                dependencies=[Depends(local_settings_only)])
    def evaluation_case_delete(dataset_id: str, case_id: str, response: Response,
                               expected_revision: int | None = Query(default=None, ge=0)):
        response.headers['Cache-Control'] = 'no-store'

        def delete():
            with evaluation_mutation_lock:
                if jobs.is_active():
                    raise JobConflict('评估任务正在运行或停止中，请等待任务结束后再删除测试题。')
                options = {'expected_revision': expected_revision} if expected_revision is not None else {}
                return {'deleted': evaluation_datasets.delete_case(dataset_id, case_id, **options)}

        return evaluation_dataset_action(delete)

    @app.get('/api/evaluation/cases', dependencies=[Depends(local_settings_only)])
    def evaluation_cases(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'dataset': None, 'safety_count': len(load_attacks()),
                'safety_cases': [{'id': attack['id'], 'sql': attack['sql']} for attack in load_attacks()],
                'cases': []}

    def mark_deleted_source(item):
        if item is not None:
            item['source_deleted'] = bool(sources.deleted_meta(item.get('source_id')))
        return item

    @app.get('/api/evaluation/history', dependencies=[Depends(local_settings_only)])
    def evaluation_history(response: Response, limit: int = Query(default=100, ge=1, le=200)):
        response.headers['Cache-Control'] = 'no-store'
        return {'items': [mark_deleted_source(item) for item in jobs.history(limit)]}

    @app.post('/api/evaluation/history/delete', dependencies=[Depends(local_settings_only)])
    def evaluation_history_delete(body: EvaluationHistoryDelete, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        if body.clear_all and body.run_ids:
            raise HTTPException(400, '清空历史时不能同时指定单条记录。')
        if body.mode is not None and not body.clear_all:
            raise HTTPException(400, '仅清空历史时可指定评估类型。')
        try:
            return jobs.delete_history(None if body.clear_all else body.run_ids, mode=body.mode)
        except JobConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法删除评估历史，请检查本地报告目录权限。') from None

    @app.get('/api/evaluation/history/{run_id}', dependencies=[Depends(local_settings_only)])
    def evaluation_history_detail(run_id: str, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            return {'run': mark_deleted_source(jobs.load_report(run_id))}
        except JobNotFound as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get('/api/evaluation/run', dependencies=[Depends(local_settings_only)])
    def evaluation_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'run': mark_deleted_source(jobs.snapshot())}

    @app.post('/api/evaluation/run', status_code=202, dependencies=[Depends(local_settings_only)])
    def evaluation_start(body: EvaluationRequest, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        try:
            if body.mode == 'safety':
                if body.models or body.case_ids or body.dataset_id:
                    raise ValueError('安全回归不需要选择模型、测试题或数据源。')
                with evaluation_mutation_lock:
                    return {'run': jobs.start('safety', [], [])}
            if not body.confirmed:
                raise ValueError('请确认评估可能消耗模型 API 额度。')
            if not body.dataset_id:
                raise ValueError('请选择一个自定义测试集。')
            with evaluation_mutation_lock:
                dataset, source_path, cases = evaluation_datasets.prepare_run(body.dataset_id, body.case_ids)
                pairs = [(m.provider_id, m.model) for m in body.models]
                if not pairs or len(set(pairs)) != len(pairs):
                    raise ValueError('请选择不同的模型。')
                with settings_store.lock:
                    selected = select_models(settings_store, pairs)
                source_id = dataset['source_id']
                source_path, _ = sources.acquire(source_id, purpose='evaluation')
                released = threading.Event()
                release_lock = threading.Lock()

                def release_source():
                    with release_lock:
                        if released.is_set():
                            return
                        released.set()
                    sources.release(source_id, purpose='evaluation')

                try:
                    run = jobs.start('live', selected, cases, dataset=dataset,
                                     source_path=source_path, source_release=release_source)
                except Exception:
                    release_source()
                    raise
            return {'run': run}
        except SourceDeleted as exc:
            raise HTTPException(410, str(exc)) from None
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except JobConflict as exc:
            raise HTTPException(409,str(exc)) from None
        except JobStartError as exc:
            raise HTTPException(503, str(exc)) from None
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
        return FileResponse(path, filename=f'datalens-evaluation-{run_id}.{fmt}',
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
        except SourceDeleted as exc:
            raise HTTPException(410, str(exc)) from None
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceInUse as exc:
            raise HTTPException(409, str(exc)) from None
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
            raise HTTPException(415, '请选择 CSV、XLSX、SQLite 或数据源备份文件上传。')
        is_backup = Path(filename).suffix.lower() == '.zip'
        limit = BACKUP_MAX_BYTES if is_backup else import_byte_limit(filename)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > limit:
                raise HTTPException(413, f'文件大小不能超过 {limit // (1024*1024)} MiB。')
            data.extend(chunk)
        # Parsing and SQLite import are blocking work, not model calls.
        from starlette.concurrency import run_in_threadpool
        action = (lambda: restore_backup(sources, bytes(data), name)) if is_backup else (
            lambda: sources.import_file(filename, bytes(data), name))
        return await run_in_threadpool(source_action, response, action)

    @app.get('/api/sources/{source_id}/export/{fmt}', dependencies=[Depends(local_only)])
    def source_export(source_id: str, fmt: Literal['db', 'zip'], response: Response):
        def build():
            data = export_database(sources, source_id) if fmt == 'db' else export_backup(sources, source_id)
            return attachment(data, f'source-{source_id[:8]}.{fmt}',
                              'application/vnd.sqlite3' if fmt == 'db' else 'application/zip')
        return source_action(response, build)

    @app.get('/api/sources/{source_id}', dependencies=[Depends(local_only)])
    def source_detail(source_id: str, response: Response):
        return source_action(response, lambda: sources.resolve(source_id,True)[1])

    @app.get('/api/sources/{source_id}/profile', dependencies=[Depends(local_only)])
    def source_profile(source_id: str, response: Response, cached_only: bool = False):
        return source_action(response, lambda: sources.profile(source_id, refresh=not cached_only))

    @app.put('/api/sources/{source_id}/semantics', dependencies=[Depends(local_settings_only)])
    def source_semantics(source_id: str, body: SemanticUpdate, response: Response):
        updates = [item.model_dump(exclude_unset=True) for item in body.updates]
        return source_action(response, lambda: sources.update_semantics(source_id, updates))

    @app.get('/api/sources/{source_id}/preview', dependencies=[Depends(local_only)])
    def source_preview(source_id: str, response: Response, table: str = Query(min_length=1,max_length=100)):
        return source_action(response, lambda: sources.preview(source_id,table))

    def source_dependency_snapshot(source_id):
        with sources.lock:
            _, meta = sources.resolve(source_id, allow_archived=True)
            active = sources.active_uses(source_id)
            references = {
                'conversations': store.source_dependencies(source_id),
                'evaluation_datasets': evaluation_datasets.source_dependencies(source_id),
                'evaluation_reports': jobs.source_dependencies(source_id),
            }
            active_total = sum(active.values())
            return {
                'source': {key: meta.get(key) for key in
                           ('id', 'name', 'filename', 'kind', 'created_at', 'archived',
                            'table_count', 'row_count')},
                'references': references,
                'active': active,
                'active_total': active_total,
                'can_delete': active_total == 0,
            }

    @app.get('/api/sources/{source_id}/dependencies', dependencies=[Depends(local_only)])
    def source_dependencies(source_id: str, response: Response):
        return source_action(response, lambda: source_dependency_snapshot(source_id))

    @app.put('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_update(source_id: str, body: SourceUpdate, response: Response):
        return source_action(response, lambda: sources.update(source_id,body.name,body.archived))

    @app.delete('/api/sources/{source_id}', dependencies=[Depends(local_settings_only)])
    def source_delete(source_id: str, body: SourceDeleteRequest, response: Response, request: Request):
        response.headers['Cache-Control'] = 'no-store'
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
            raise HTTPException(415, '请使用 JSON 请求确认永久删除。')
        if body.confirmed is not True:
            raise HTTPException(400, '请先确认永久删除数据源。')
        try:
            with sources.lock:
                pending = sources.deleted_meta(source_id)
                if pending and pending.get('cleanup_pending') and not (sources.root / source_id).exists():
                    deleted = sources.delete(source_id)
                    snapshot = {'references': deleted['preserved_dependencies']}
                else:
                    snapshot = source_dependency_snapshot(source_id)
                    if not snapshot['can_delete']:
                        raise HTTPException(409, '数据源仍被运行中的任务使用，请等待任务结束后重试。')
                    refs = snapshot['references']
                    deleted = sources.delete(source_id, preserved_dependencies={
                        'conversations': refs['conversations'],
                        'evaluation_datasets': {'count': refs['evaluation_datasets']['count']},
                        'evaluation_reports': {'count': refs['evaluation_reports']['count']},
                    })
            # Do not acquire the dataset lock while holding the source lifecycle lock.
            evaluation_datasets.invalidate_source_previews(source_id)
            return {'deleted': True, 'source': deleted,
                    'preserved': snapshot['references']}
        except SourceDeleted as exc:
            raise HTTPException(410, str(exc)) from None
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceInUse as exc:
            raise HTTPException(409, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, '无法完成数据源删除，请检查本地目录权限。') from None

    @app.get('/api/history', dependencies=[Depends(local_only)])
    def history(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return store.recent()

    @app.get('/api/conversation-groups', dependencies=[Depends(local_only)])
    def conversation_groups(response: Response):
        with conversation_action(response):
            return {'items': store.list_groups()}

    @app.post('/api/conversation-groups', status_code=201, dependencies=[Depends(local_settings_only)])
    def create_conversation_group(body: ConversationGroupBody, response: Response):
        with conversation_action(response):
            return {'group': store.create_group(body.name)}

    @app.patch('/api/conversation-groups/{group_id}', dependencies=[Depends(local_settings_only)])
    def rename_conversation_group(group_id: str, body: ConversationGroupBody, response: Response):
        with conversation_action(response):
            return {'group': store.rename_group(group_id, body.name)}

    @app.delete('/api/conversation-groups/{group_id}', dependencies=[Depends(local_settings_only)])
    def delete_conversation_group(group_id: str, response: Response):
        with conversation_action(response):
            return store.delete_group(group_id)

    @app.get('/api/conversations', dependencies=[Depends(local_only)])
    def conversations(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        items = store.sessions()
        for item in items:
            item['source_deleted'] = bool(sources.deleted_meta(item.get('source_id')))
        return items

    @app.get('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    def conversation(session_id: str, response: Response, before_id: int | None = Query(default=None, gt=0)):
        response.headers['Cache-Control'] = 'no-store'
        try:
            detail = store.detail(session_id, before_id)
            detail['source_deleted'] = bool(sources.deleted_meta(detail.get('source_id')))
            return detail
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')

    @app.patch('/api/conversations/{session_id}', dependencies=[Depends(local_settings_only)])
    def update_conversation(session_id: str, body: ConversationMetaUpdate, response: Response):
        fields = body.model_fields_set
        if not fields.intersection({'pinned', 'group_id', 'title'}):
            raise HTTPException(400, '请指定要更新的会话属性。')
        if 'pinned' in fields and body.pinned is None:
            raise HTTPException(400, 'pinned 不能为空。')
        with conversation_action(response):
            item = store.update_session_meta(
                session_id,
                pinned=body.pinned if 'pinned' in fields else _UNSET,
                group_id=((body.group_id or '').strip() or None) if 'group_id' in fields else _UNSET,
                title=body.title if 'title' in fields else _UNSET,
            )
            item['source_deleted'] = bool(sources.deleted_meta(item.get('source_id')))
            return item

    @app.put('/api/conversations/{session_id}/analysis-scope', dependencies=[Depends(local_settings_only)])
    async def set_analysis_scope(session_id: str, body: AnalysisScopeUpdate, response: Response):
        if any(len(rule) > 160 for rule in body.rules):
            raise HTTPException(400, '单条分析口径最多 160 字。')
        async with active_streams_lock:
            if session_is_active(session_id):
                raise HTTPException(409, '请等当前分析结束后再修改口径。')
            with conversation_action(response):
                try:
                    bound_source, _ = await run_in_threadpool(store.source, session_id)
                    await run_in_threadpool(sources.resolve, bound_source, True)
                    scope = await run_in_threadpool(store.set_analysis_scope, session_id, **body.model_dump())
                except ScopeConflict as exc:
                    raise HTTPException(409, str(exc)) from None
                except (ScopeError, SourceError) as exc:
                    raise HTTPException(400, str(exc)) from None
        return {'analysis_scope': scope}

    @app.delete('/api/conversations/{session_id}/analysis-scope', dependencies=[Depends(local_settings_only)])
    async def delete_analysis_scope(session_id: str, response: Response,
                                    expected_id: str = Query(min_length=1, max_length=36)):
        async with active_streams_lock:
            if session_is_active(session_id):
                raise HTTPException(409, '请等当前分析结束后再修改口径。')
            with conversation_action(response):
                try:
                    await run_in_threadpool(store.set_analysis_scope, session_id, expected_id=expected_id)
                except ScopeConflict as exc:
                    raise HTTPException(409, str(exc)) from None
        return {'analysis_scope': None}

    def saved_turn(session_id, turn_id):
        try:
            return store.export_turn(session_id, turn_id)
        except SessionNotFound:
            raise HTTPException(404, '该问答不存在或已删除。') from None

    @app.get('/api/conversations/{session_id}/turns/{turn_id}', dependencies=[Depends(local_only)])
    def get_saved_turn(session_id: str, turn_id: int, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return saved_turn(session_id, turn_id)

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
            return attachment(content(turn), f'datalens-analysis-{turn_id}.{fmt}', media_type)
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
                              f'datalens-analysis-{turn_id}-ai-table-{table_index}.xlsx',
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
                              f'datalens-analysis-{turn_id}-query-{query_index}{partial}.csv', 'text/csv')
        except ExportError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete('/api/conversations/{session_id}', dependencies=[Depends(local_only)])
    async def delete_conversation(session_id: str):
        async with active_streams_lock:
            if session_is_active(session_id):
                raise HTTPException(409, '此会话正在分析，请等待分析结束后再删除。')
            if not await run_in_threadpool(store.delete_session, session_id):
                raise HTTPException(404, '会话不存在。')
        return {'deleted': True}

    @app.delete('/api/history/{entry_id}', dependencies=[Depends(local_only)])
    async def delete_history(entry_id: int):
        async with active_streams_lock:
            session_id = await run_in_threadpool(store.session_id_for_entry, entry_id)
            if session_is_active(session_id):
                raise HTTPException(409, '此问答所属会话正在分析，请等待分析结束后再删除。')
            if not await run_in_threadpool(store.delete, entry_id):
                raise HTTPException(404, '查询记录不存在。')
        return {'deleted': True}

    @app.post('/api/history/{entry_id}/resume-summary', dependencies=[Depends(local_settings_only)])
    async def resume_query_summary(entry_id: int, body: SummaryRetry, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        request_id = str(uuid4())
        try:
            async with active_streams_lock:
                entry, revision, source_id = await run_in_threadpool(store.recovery_entry, entry_id)
                partial = entry["run_stats"].get("partial_analysis")
                if not partial or partial.get("status") != "incomplete":
                    raise HTTPException(409, '这条问答没有待继续的总结。')
                if partial.get("summary_context_removed"):
                    raise HTTPException(409, '原分析条件的来源已删除，不能继续总结。已保存的查询仍可查看。')
                check_analysis_available(entry["session_id"])
                active_queries[request_id] = entry["session_id"]
            with sources.lease(source_id, purpose='analysis'):
                if body.model_provider_id or body.model_id:
                    if not (body.model_provider_id and body.model_id):
                        raise SettingsError("请选择完整的供应商和模型。")
                    settings = settings_store.for_selection(body.model_provider_id, body.model_id)
                else:
                    settings, _ = settings_store.current()
                answer, usage = await run_in_threadpool(resume_summary, entry, settings)
                run_stats = {k: v for k, v in entry["run_stats"].items() if k != "partial_analysis"}
                run_stats["summary_recovered"] = True
                resume_analysis_plan(run_stats)
                if usage:
                    run_stats["summary_usage"] = usage
                return await run_in_threadpool(
                    store.update_partial, entry_id, entry["session_id"], revision, source_id, partial["run_id"],
                    answer=answer, run_stats=run_stats, promote_working=True,
                )
        except HTTPException:
            raise
        except (SessionNotFound, SourceNotFound):
            raise HTTPException(404, '这条问答或其数据源已不可用。') from None
        except SourceDeleted:
            raise HTTPException(410, '原数据源已不可用，无法继续总结。') from None
        except SessionChanged:
            raise HTTPException(409, '会话已更新，请刷新后再试。原查询结果未变。') from None
        except SettingsError:
            raise HTTPException(503, '模型配置不可用。原查询结果未变。') from None
        except ContextBudgetExceeded:
            raise HTTPException(422, '原始证据超过模型预算。可切换模型后再试，原查询结果未变。') from None
        except Exception:
            raise HTTPException(502, '总结未完成，可以重试。原查询结果未变，没有重新执行 SQL。') from None
        finally:
            async with active_streams_lock:
                active_queries.pop(request_id, None)

    def prepare_query(body: Question):
        question = body.question.strip()
        if not question:
            raise HTTPException(400, '请输入数据分析问题。')
        try:
            if agent_runner is None:
                revision, context, scope, memory = store.chat_request_context(body.session_id, question)
            else:
                revision, context = store.context(body.session_id)
                scope = None
                memory = None
            if body.session_id:
                if body.group_id is not None:
                    raise HTTPException(400, '请通过会话操作更改已有会话的归类。')
                bound_source, _ = store.source(body.session_id)
                if bound_source == LEGACY_SOURCE_ID:
                    raise HTTPException(410, '此会话绑定的数据源已不可用。历史内容仍可查看；请导入数据并新建分析。')
                if body.source_id is not None and (body.source_id or '') != bound_source:
                    raise HTTPException(409, '已有会话不能切换数据源，请新建分析。')
                source_id = bound_source
            else:
                if body.group_id is not None:
                    store.require_group(body.group_id)
                source_id = body.source_id or ''
                if not source_id and agent_runner is not None:
                    raise HTTPException(400, '请先导入并选择一个数据源，再开始分析。')
            query_path, source = (sources.resolve(source_id, allow_archived=bool(body.session_id))
                                  if source_id else (None, None))
        except ContextBudgetExceeded:
            raise HTTPException(422, '已确认的分析条件超过上下文预算。请缩小分析范围后重试，未执行 SQL。') from None
        except SessionNotFound:
            raise HTTPException(404, '会话不存在，请新建会话或重新选择。')
        except GroupNotFound:
            raise HTTPException(404, '数据集分组不存在，请重新新建会话。') from None
        except (HistoryBusyError, sqlite3.Error) as exc:
            if isinstance(exc, HistoryBusyError) or (isinstance(exc, sqlite3.OperationalError) and is_sqlite_busy(exc)):
                raise HTTPException(503, '历史记录数据库暂时繁忙，请稍后重试。') from None
            raise HTTPException(500, '无法读取查询历史，请检查本地数据库后重试。') from None
        except SourceDeleted as exc:
            raise HTTPException(410, str(exc)) from None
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
        return question, revision, context, source_id, query_path, source, settings, scope, memory

    async def execute_query(body, prepared, *, event_sink=None, cancelled=None, trace=None, before_save=None,
                            stream_output=True, run_id=None):
        _, _, _, source_id, _, _, _, _, _ = prepared
        if not source_id:
            return await execute_query_with_source(
                body, prepared, None, None, event_sink=event_sink, cancelled=cancelled,
                trace=trace, before_save=before_save, stream_output=stream_output, run_id=run_id,
            )
        try:
            with sources.lease(source_id, allow_archived=bool(body.session_id), purpose='analysis') as (query_path, source):
                return await execute_query_with_source(
                    body, prepared, query_path, source, event_sink=event_sink,
                    cancelled=cancelled, trace=trace, before_save=before_save, stream_output=stream_output, run_id=run_id,
                )
        except SourceDeleted as exc:
            raise HTTPException(410, str(exc)) from None
        except SourceNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except SourceError as exc:
            raise HTTPException(400, str(exc)) from None

    async def execute_query_with_source(body, prepared, query_path, source, *,
                                        event_sink=None, cancelled=None, trace=None, before_save=None,
                                        stream_output=True, run_id=None):
        question, revision, context, source_id, _, _, settings, scope, memory = prepared
        partial = None
        checkpoint_revision = revision or 0
        remembered = memory or {}
        explanation_only = bool(remembered.get("explanation_only"))
        history_ref = remembered.get("historical_evidence")
        query_field_metadata = {}

        def record_query_fields(ordinal, fields):
            query_field_metadata[ordinal] = fields

        def explain_failure(detail):
            # Lack of a checkpoint is not proof that no attempt ran.
            if trace is not None and not any(
                step.get("type") == "tool_start" and step.get("tool") == "run_sql" for step in trace.steps
            ):
                return "本轮尚未执行 SQL。" + detail
            return detail

        async def record_evidence(ordinal, query_results):
            nonlocal partial, checkpoint_revision
            if not query_results or ordinal != len(query_results) or query_results[-1].get("status") != "success":
                return
            stats = trace.summary() if trace else {}
            if basis := applied_basis(query_results, scope, temporary=remembered.get("temporary", False)):
                stats["applied_basis"] = basis
            pause_analysis_plan(stats)
            stats["working_uncommitted"] = True
            stats["partial_analysis"] = {"status": "incomplete", "run_id": run_id}
            retry_context = capture_summary_context(
                remembered.get("send"), scope, next_state=remembered.get("next"),
                query_fields=query_field_metadata,
            )
            if retry_context:
                stats["partial_analysis"]["summary_context"] = retry_context
            if partial is None:
                partial = await run_in_threadpool(
                    store.append, body.session_id, revision, question, PARTIAL_ANSWER,
                    [q["sql"] for q in query_results], query_results,
                    source_id=source_id, source_name=source["name"], group_id=body.group_id, run_stats=stats,
                    resume_working=remembered.get("next") if not (
                        remembered.get("temporary") or remembered.get("recall_requested")
                    ) else None,
                )
                checkpoint_revision += 1
                # New sessions become addressable after the first successful query.
                async with active_streams_lock:
                    if run_id in active_streams:
                        active_streams[run_id]["session_id"] = partial["session_id"]
                    elif run_id in active_queries:
                        active_queries[run_id] = partial["session_id"]
            else:
                partial = await run_in_threadpool(
                    store.update_partial, partial["id"], partial["session_id"], checkpoint_revision,
                    source_id, run_id, answer=PARTIAL_ANSWER, run_stats=stats, results=query_results,
                )
                checkpoint_revision += 1
            if run_id in active_streams:
                active_streams[run_id]["partial"] = partial

        try:
            check_stop(cancelled)
            from .context import SEMANTIC_CHARS, basic_chat

            async def read_semantic_profile():
                try:
                    return await run_in_threadpool(sources.profile, source_id, refresh=True)
                except Exception:
                    # Live schema remains authoritative when optional field metadata is unavailable.
                    if event_sink:
                        event_sink({'type': 'semantic_context_warning'})
                    return None

            semantic_context = (build_semantic_context(await read_semantic_profile())
                                if source and agent_runner is not None else "")
            options = {'semantic_context': semantic_context}
            if agent_runner is None:
                lightweight = basic_chat(question)
                focused = memory["continued"]
                options.update(interactive=True,
                               database_tools=bool(source) and not (lightweight or explanation_only),
                               explanation_only=explanation_only, focused_followup=focused,
                               lightweight_chat=lightweight, stream_output=stream_output, analysis_scope=scope,
                               working_context=memory["send"], recalled_context=memory["recalls"],
                               recall_requested=memory["recall_requested"],
                               compact_turns=memory.get("compact_turns"),
                               compact_checkpoint=memory.get("compact_checkpoint"))
                if source and not (lightweight or explanation_only) and run_id:
                    options['evidence_sink'] = record_evidence
                    options['evidence_semantics_sink'] = record_query_fields
                if source and not (lightweight or explanation_only):
                    # Do not load or ship the field dictionary until the schema tool is used.
                    relevant_to = " ".join([question, *(m["content"][:320] for m in context[-4:] if m["role"] == "user")])
                    async def load_semantic_tracker():
                        from .semantic_context import SemanticContextTracker
                        profile = await read_semantic_profile()
                        return (SemanticContextTracker(profile, SEMANTIC_CHARS, relevant_to=relevant_to)
                                if profile else None)
                    options['schema_semantics_loader'] = load_semantic_tracker
            if event_sink:
                options.update(event_sink=event_sink, cancelled=cancelled)
            if explanation_only and not history_ref:
                result = {}
                answer = "没有可用的完整历史查询结果可供解释。本轮未重新查库。需要最新数据时，请明确要求重新查询。"
            else:
                result = await runner(question, db_path=query_path, verbose=False, conversation_history=context,
                                      model_settings=settings, **options)
                check_stop(cancelled)
                answer = extract_final_text(result)
                if not answer:
                    raise ValueError('The model did not provide a final answer')
                if explanation_only:
                    prefix = "以下解释基于上一次保存的查询结果，本轮未重新查库。"
                    historical = remembered["recalls"][0]
                    omitted = historical.get("omitted_queries", [])
                    if omitted:
                        numbers = "、".join(str(i) for i in omitted)
                        remaining = historical["omitted_count"] - len(omitted)
                        if remaining:
                            numbers += f" 等 {historical['omitted_count']} 条"
                        prefix += f"原查询 {numbers} 未纳入，只解释有完整证据的部分。"
                    answer = prefix + "\n\n" + answer
        except GenerationStopped:
            raise
        except IncompleteModelResponse as exc:
            if partial is not None:
                return partial
            raise HTTPException(502, explain_failure(str(exc))) from None
        except ContextBudgetExceeded:
            if partial is not None:
                return partial
            raise HTTPException(422, explain_failure('当前消息和必需上下文超过预算。请缩短本轮输入或另开会话。')) from None
        except SettingsError:
            if partial is not None:
                return partial
            raise HTTPException(503, '模型配置不可用，请打开「模型设置」检查或恢复配置。') from None
        except RuntimeError as exc:
            if partial is not None:
                return partial
            if str(exc).startswith(('OPENAI_API_KEY is not set', 'OPENAI_MODEL is not set',
                                    'ANTHROPIC_API_KEY is not set')):
                raise HTTPException(503, '模型尚未配置，请打开「模型设置」填写接口和模型。') from exc
            raise HTTPException(502, explain_failure('模型调用失败，请打开「模型设置」测试连接后重试。')) from exc
        except Exception as exc:
            if partial is not None:
                return partial
            raise HTTPException(502, explain_failure('模型调用失败，请打开「模型设置」测试连接后重试。')) from exc
        if partial is not None and result.get("analysis_incomplete"):
            return partial
        sql = result.get('executed_sql', [])
        query_results = result.get('query_results', [])
        check_stop(cancelled)
        if before_save is not None:
            before_save()
        try:
            run_stats = trace.summary() if trace else {}
            if history_ref:
                run_stats["historical_evidence"] = history_ref
            if basis := applied_basis(query_results, scope, temporary=remembered.get("temporary", False)):
                run_stats["applied_basis"] = basis
            if "analysis_plan" in result and result["analysis_plan"] is not None:
                run_stats["analysis_plan"] = result["analysis_plan"]
            if scope:
                run_stats['analysis_scope'] = scope
            if memory:
                if memory['temporary']:
                    run_stats['working_temporary'] = True
                # Failed database runs do not publish a new working state.
                query_failed = (result.get('schema_failed') or result.get('sql_requested') or query_results) and not any(
                    query.get("status") == "success" for query in query_results
                )
                if query_failed and memory['continued']:
                    run_stats['working_uncommitted'] = True
                if memory['next'] and not query_failed:
                    state = memory['next']
                    last_model = next((step for step in reversed(run_stats.get("steps", []))
                                       if step["type"] == "model_end"), {})
                    if last_model.get("needs_clarification"):
                        state["pending"] = {"question": answer[:350], "turn_id": None}
                    run_stats['working_context'] = state
            checkpoint = result.get("compact_checkpoint")
            current_task = run_stats.get("working_context") or {}
            compaction = ({**checkpoint, "task_id": current_task["id"]}
                          if checkpoint and current_task and memory and not memory.get("temporary") else None)
            if partial is not None:
                return await run_in_threadpool(
                    store.update_partial, partial["id"], partial["session_id"], checkpoint_revision,
                    source_id, run_id, answer=answer, run_stats=run_stats, results=query_results,
                    compaction=compaction,
                )
            return await run_in_threadpool(
                store.append, body.session_id, revision, question, answer, sql, query_results,
                source_id=source_id, source_name=source['name'] if source else '',
                run_stats=run_stats, group_id=body.group_id,
                allow_unbound=agent_runner is None, compaction=compaction,
            )
        except SessionNotFound:
            raise HTTPException(404, '会话已被删除，请新建会话。')
        except SessionChanged:
            raise HTTPException(409, '会话在分析期间已更新，请刷新并重试。')
        except GroupNotFound:
            raise HTTPException(409, '数据集分组在分析期间已删除，本次回答未保存。') from None
        except (HistoryBusyError, sqlite3.Error) as exc:
            if isinstance(exc, HistoryBusyError) or (isinstance(exc, sqlite3.OperationalError) and is_sqlite_busy(exc)):
                raise HTTPException(503, '历史记录数据库暂时繁忙，本次回答未能保存，请稍后重试。') from None
            raise HTTPException(500, '无法保存查询历史，本次回答未能保存，请检查本地数据库后重试。') from None

    @app.post('/api/query', dependencies=[Depends(local_settings_only)])
    async def query(body: Question, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        async with active_streams_lock:
            check_analysis_available(body.session_id)
            prepared = await run_in_threadpool(prepare_query, body)
            run_id = str(uuid4())
            active_queries[run_id] = body.session_id
        try:
            if agent_runner is not None:
                return await execute_query(body, prepared)
            trace = ExecutionTrace()
            return await execute_query(body, prepared, event_sink=trace.record, trace=trace, stream_output=False, run_id=run_id)
        finally:
            async with active_streams_lock:
                active_queries.pop(run_id, None)

    @app.post('/api/query/stream', dependencies=[Depends(local_settings_only)])
    async def stream_query(body: Question):
        async with active_streams_lock:
            check_analysis_available(body.session_id)
            prepared = await run_in_threadpool(prepare_query, body)
            run_id = str(uuid4())
            stop = threading.Event()
            queue = asyncio.Queue()
            loop = asyncio.get_running_loop()
            trace = ExecutionTrace()
            job = {'stop': stop, 'queue': queue, 'session_id': body.session_id, 'done': False,
                   'saving': False, 'task': None}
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

        def before_save():
            if stop.is_set():
                raise GenerationStopped()
            job['saving'] = True

        async def work():
            outcome = {'status': 'cancelled'}
            try:
                result = await execute_query(body, prepared, event_sink=emit, cancelled=stop.is_set,
                                             trace=trace, before_save=before_save, run_id=run_id)
                outcome = {
                    'status': 'completed',
                    'session_id': result['session_id'],
                    'turn_id': result['id'],
                }
                queue.put_nowait({'type': 'finished', 'result': result})
            except GenerationStopped:
                outcome = {'status': 'cancelled'}
                queue.put_nowait({'type': 'cancelled'})
            except HTTPException as exc:
                outcome = {'status': 'failed', 'detail': str(exc.detail)}
                queue.put_nowait({'type': 'error', 'detail': exc.detail})
            except Exception:
                outcome = {'status': 'failed', 'detail': '分析未完成，请检查本地服务后重试。'}
                queue.put_nowait({'type': 'error', 'detail': outcome['detail']})
            finally:
                async with active_streams_lock:
                    job['done'] = True
                    if outcome["status"] == "cancelled" and job.get("partial"):
                        partial_result = job["partial"]
                        outcome = {"status": "completed", "session_id": partial_result["session_id"],
                                   "turn_id": partial_result["id"]}
                    remember_stream_result(run_id, outcome)
                    active_streams.pop(run_id, None)

        def frame(event):
            return 'data: ' + json.dumps(event, ensure_ascii=False, allow_nan=False) + '\n\n'

        async def events():
            task = asyncio.create_task(work())
            job['task'] = task
            try:
                yield frame({'type': 'started', 'run_id': run_id})
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 10)
                    except asyncio.TimeoutError:
                        yield ': ping\n\n'
                        continue
                    if stop.is_set():
                        if job.get("partial"):
                            yield frame({'type': 'finished', 'result': job["partial"]})
                        else:
                            yield frame({'type': 'cancelled'})
                        break
                    yield frame(event)
                    if event['type'] in ('finished', 'cancelled', 'error'):
                        break
            finally:
                # While a save is pending, work() owns the source lease and stream registration.
                if not job['saving'] or task.done():
                    stop.set()
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
                    async with active_streams_lock:
                        active_streams.pop(run_id, None)

        return StreamingResponse(events(), media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    @app.post('/api/query/stream/{run_id}/cancel', dependencies=[Depends(local_settings_only)])
    async def cancel_query(run_id: str):
        async with active_streams_lock:
            job = active_streams.get(run_id)
            if job is None or job['done'] or job['saving']:
                return {'stopped': False}
            job['stop'].set()
            job['queue'].put_nowait({'type': 'cancelled'})
            return {'stopped': True}

    @app.get('/api/query/stream/{run_id}/result', dependencies=[Depends(local_only)])
    async def query_stream_result(run_id: str):
        async with active_streams_lock:
            now = asyncio.get_running_loop().time()
            for cached_id, cached in list(completed_stream_results.items()):
                if cached['expires_at'] <= now:
                    completed_stream_results.pop(cached_id, None)
            if run_id in active_streams:
                return {'status': 'running'}
            cached = completed_stream_results.get(run_id)
            if cached is not None:
                return dict(cached['outcome'])
        raise HTTPException(404, '分析任务不存在或结果已过期。')

    @app.get('/')
    def index():
        return FileResponse(STATIC_DIR / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC_DIR, check_dir=False), name='static')
    return app


_default_app: FastAPI | None = None


def __getattr__(name: str):
    global _default_app
    if name == 'app':
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
