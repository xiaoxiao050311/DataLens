"""SQLite-backed query history and bounded, isolated conversation context."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .analysis_scope import ScopeConflict, ScopeError, effective_scope, scope_topic_matches
from .compaction import VERSION as COMPACTION_VERSION
from .context import basic_chat, chat_history, needs_recent_samples
from .saved_evidence import explanation_payload, explanation_request
from .work_context import (
    RECALL_CANDIDATES, RECENT_CANDIDATES, bind_state_to_turn, needs_recall, needs_recall_samples,
    filter_superseded, prune_state, rank_recall, recall_evidence, recent_pointer, select_working, state_reference_ids,
)

LEGACY_SOURCE_ID = 'demo'
LEGACY_SOURCE_NAME = '旧版内置数据（已停用）'

CONTEXT_TURNS = 4
SQLITE_TIMEOUT = 5.0
_UNSET = object()

_GROUP_SUMMARY_SQL = """SELECT g.id, g.name, g.created_at, g.updated_at,
    (SELECT COUNT(*) FROM conversations c WHERE c.group_id=g.id
     AND EXISTS (SELECT 1 FROM query_history h WHERE h.conversation_id=c.id)) AS conversation_count
    FROM conversation_groups g"""

_SESSION_SUMMARY_SQL = """SELECT c.id AS session_id, c.title,
    c.created_at, c.updated_at, c.source_id, c.source_name, COUNT(h.id) AS turn_count,
    c.pinned, c.pinned_at, c.group_id, g.name AS group_name
    FROM conversations c LEFT JOIN conversation_groups g ON g.id=c.group_id"""


class SessionNotFound(Exception):
    pass


class SessionChanged(Exception):
    pass


class InvalidSessionTitle(ValueError):
    pass


class HistoryBusyError(RuntimeError):
    pass


class GroupError(ValueError):
    pass


class GroupNotFound(Exception):
    pass


class GroupConflict(Exception):
    pass


def _normalize_group_name(name: str) -> str:
    cleaned = (name or '').strip()
    if not cleaned:
        raise GroupError('分组名称不能为空。')
    if len(cleaned) > 80:
        raise GroupError('分组名称不能超过 80 个字符。')
    return cleaned


def _check_group_name(db, name: str, group_id: str | None = None) -> str:
    cleaned = _normalize_group_name(name)
    names = db.execute('SELECT name FROM conversation_groups WHERE id IS NOT ?', (group_id,))
    if any(row['name'].strip() == cleaned for row in names):
        raise GroupConflict('已存在同名数据集分组。')
    return cleaned


def _session_summary(row: sqlite3.Row) -> dict:
    return {**row, 'pinned': bool(row['pinned'])}


def is_sqlite_busy(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return (code & 0xFF) == sqlite3.SQLITE_BUSY
    message = str(exc).lower()
    return "database is locked" in message or "database is busy" in message


class HistoryStore:
    def __init__(self, path: Path, *, timeout: float = SQLITE_TIMEOUT):
        self.path = path
        self.timeout = timeout

    @contextmanager
    def connect(self):
        try:
            db = sqlite3.connect(self.path, timeout=self.timeout)
            try:
                db.row_factory = sqlite3.Row
                db.execute(f"PRAGMA busy_timeout={max(0, int(self.timeout * 1000))}")
                with db:
                    yield db
            finally:
                db.close()
        except sqlite3.OperationalError as exc:
            if is_sqlite_busy(exc):
                raise HistoryBusyError("历史记录数据库暂时繁忙，请稍后重试。") from None
            raise

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, title TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                revision INTEGER NOT NULL DEFAULT 0,
                source_id TEXT NOT NULL, source_name TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS conversation_groups (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now')))""")
            conversation_columns = {row[1] for row in db.execute('PRAGMA table_info(conversations)')}
            if 'source_id' not in conversation_columns:
                db.execute("ALTER TABLE conversations ADD COLUMN source_id TEXT NOT NULL DEFAULT 'demo'")
            if 'source_name' not in conversation_columns:
                db.execute("ALTER TABLE conversations ADD COLUMN source_name TEXT NOT NULL DEFAULT '旧版内置数据（已停用）'")
            if 'pinned' not in conversation_columns:
                db.execute('ALTER TABLE conversations ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0')
            if 'pinned_at' not in conversation_columns:
                db.execute('ALTER TABLE conversations ADD COLUMN pinned_at TEXT')
            if 'group_id' not in conversation_columns:
                db.execute('ALTER TABLE conversations ADD COLUMN group_id TEXT')
            if 'analysis_scope_json' not in conversation_columns:
                db.execute("ALTER TABLE conversations ADD COLUMN analysis_scope_json TEXT NOT NULL DEFAULT 'null'")
            if 'compaction_json' not in conversation_columns:
                db.execute("ALTER TABLE conversations ADD COLUMN compaction_json TEXT NOT NULL DEFAULT 'null'")
            if 'working_resume_json' not in conversation_columns:
                db.execute("ALTER TABLE conversations ADD COLUMN working_resume_json TEXT NOT NULL DEFAULT 'null'")
            if 'custom_title' not in conversation_columns:
                db.execute('ALTER TABLE conversations ADD COLUMN custom_title INTEGER NOT NULL DEFAULT 0')
            db.execute('CREATE INDEX IF NOT EXISTS idx_conversations_group ON conversations(group_id)')
            db.execute('CREATE INDEX IF NOT EXISTS idx_conversations_pinned ON conversations(pinned, pinned_at)')
            db.execute('UPDATE conversations SET source_name=? WHERE source_id=? AND source_name=?',
                       (LEGACY_SOURCE_NAME, LEGACY_SOURCE_ID, '电商演示数据'))
            db.execute("""CREATE TABLE IF NOT EXISTS query_history (
                id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
                question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL,
                query_results_json TEXT NOT NULL DEFAULT '[]', conversation_id TEXT)""")
            columns = {row[1] for row in db.execute('PRAGMA table_info(query_history)')}
            if 'query_results_json' not in columns:
                db.execute("ALTER TABLE query_history ADD COLUMN query_results_json TEXT NOT NULL DEFAULT '[]'")
            if 'run_stats_json' not in columns:
                db.execute("ALTER TABLE query_history ADD COLUMN run_stats_json TEXT NOT NULL DEFAULT '{}'")
            if 'conversation_id' not in columns:
                db.execute('ALTER TABLE query_history ADD COLUMN conversation_id TEXT')
            db.execute('CREATE INDEX IF NOT EXISTS idx_history_conversation ON query_history(conversation_id, id)')
            # Before conversations existed, each independent query was a separate
            # task. Preserve it as its own session rather than guessing relationships.
            for row in db.execute('SELECT id, question, created_at FROM query_history WHERE conversation_id IS NULL').fetchall():
                session_id = str(uuid4())
                db.execute('INSERT INTO conversations(id,title,created_at,updated_at,revision,source_id,source_name) VALUES(?,?,?,?,1,?,?)',
                           (session_id, self.title(row['question']), row['created_at'], row['created_at'],
                            LEGACY_SOURCE_ID, LEGACY_SOURCE_NAME))
                db.execute('UPDATE query_history SET conversation_id=? WHERE id=?', (session_id, row['id']))

    @staticmethod
    def title(question):
        return ' '.join(question.split())[:48] or '历史分析'

    @staticmethod
    def entry(row, *, private_resume=False):
        stats = json.loads(row['run_stats_json'])
        # The retry context is stored for the server, not copied into the browser, exports or SSE.
        if not private_resume and isinstance(stats.get("partial_analysis"), dict):
            stats["partial_analysis"].pop("summary_context", None)
            stats["partial_analysis"].pop("working_candidate", None)
        return {'id': row['id'], 'created_at': row['created_at'], 'question': row['question'],
                'answer': row['answer'], 'sql': json.loads(row['sql_json']),
                'query_results': json.loads(row['query_results_json']),
                'session_id': row['conversation_id'], 'run_stats': stats}

    def recent(self):
        with self.connect() as db:
            return [self.entry(r) for r in db.execute('SELECT * FROM query_history ORDER BY id DESC LIMIT 50')]

    def list_groups(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(_GROUP_SUMMARY_SQL + ' ORDER BY g.created_at ASC, g.id ASC')]

    def create_group(self, name: str) -> dict:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            name = _check_group_name(db, name)
            group_id = str(uuid4())
            db.execute('INSERT INTO conversation_groups(id,name) VALUES(?,?)', (group_id, name))
            return dict(db.execute(_GROUP_SUMMARY_SQL + ' WHERE g.id=?', (group_id,)).fetchone())

    def rename_group(self, group_id: str, name: str) -> dict:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM conversation_groups WHERE id=?', (group_id,)).fetchone() is None:
                raise GroupNotFound()
            name = _check_group_name(db, name, group_id)
            db.execute("UPDATE conversation_groups SET name=?, updated_at=datetime('now') WHERE id=?",
                       (name, group_id))
            return dict(db.execute(_GROUP_SUMMARY_SQL + ' WHERE g.id=?', (group_id,)).fetchone())

    def delete_group(self, group_id: str) -> dict:
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM conversation_groups WHERE id=?', (group_id,)).fetchone() is None:
                raise GroupNotFound()
            unassigned = db.execute('UPDATE conversations SET group_id=NULL WHERE group_id=?', (group_id,)).rowcount
            db.execute('DELETE FROM conversation_groups WHERE id=?', (group_id,))
            return {'deleted': True, 'unassigned_count': unassigned}

    def require_group(self, group_id: str) -> None:
        with self.connect() as db:
            if db.execute('SELECT 1 FROM conversation_groups WHERE id=?', (group_id,)).fetchone() is None:
                raise GroupNotFound()

    def update_session_meta(self, session_id: str, *, pinned=_UNSET, group_id=_UNSET, title=_UNSET) -> dict:
        if title is not _UNSET:
            title = (title or '').strip()
            if not title or len(title) > 80:
                raise InvalidSessionTitle('会话标题须为 1 至 80 个字符。')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT pinned, pinned_at, group_id FROM conversations WHERE id=?',
                             (session_id,)).fetchone()
            if row is None:
                raise SessionNotFound()
            if group_id is _UNSET:
                group_id = row['group_id']
            elif group_id is not None:
                if db.execute('SELECT 1 FROM conversation_groups WHERE id=?', (group_id,)).fetchone() is None:
                    raise GroupNotFound()

            pinned_at = row['pinned_at']
            if pinned is _UNSET:
                pinned = row['pinned']
            else:
                pinned = int(bool(pinned))
                if not pinned:
                    pinned_at = None
                elif row['pinned'] != 1 or not pinned_at:
                    pinned_at = db.execute("SELECT datetime('now')").fetchone()[0]

            db.execute('UPDATE conversations SET pinned=?, pinned_at=?, group_id=? WHERE id=?',
                       (pinned, pinned_at, group_id, session_id))
            if title is not _UNSET:
                db.execute('UPDATE conversations SET title=?, custom_title=1 WHERE id=?', (title, session_id))
            updated = db.execute(_SESSION_SUMMARY_SQL + """
                LEFT JOIN query_history h ON h.conversation_id=c.id
                WHERE c.id=? GROUP BY c.id""", (session_id,)).fetchone()
            return _session_summary(updated)

    def sessions(self):
        with self.connect() as db:
            return [_session_summary(r) for r in db.execute(_SESSION_SUMMARY_SQL + """
                JOIN query_history h ON h.conversation_id=c.id
                GROUP BY c.id ORDER BY MAX(h.id) DESC""")]

    def detail(self, session_id, before_id=None):
        with self.connect() as db:
            db.execute('BEGIN')
            session = db.execute("""SELECT c.*, g.name AS group_name FROM conversations c
                LEFT JOIN conversation_groups g ON g.id=c.group_id WHERE c.id=?""", (session_id,)).fetchone()
            if session is None:
                raise SessionNotFound()
            rows = db.execute(
                'SELECT * FROM query_history WHERE conversation_id=? AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT 21',
                (session_id, before_id, before_id)).fetchall()
            has_more = len(rows) > 20
            rows = rows[:20]
            count = db.execute('SELECT COUNT(*) FROM query_history WHERE conversation_id=?', (session_id,)).fetchone()[0]
            return {'session_id': session_id, 'title': session['title'], 'turn_count': count,
                    'source_id': session['source_id'], 'source_name': session['source_name'],
                    'analysis_scope': json.loads(session['analysis_scope_json']),
                    'pinned': bool(session['pinned']), 'pinned_at': session['pinned_at'],
                    'group_id': session['group_id'], 'group_name': session['group_name'],
                    'turns': [self.entry(r) for r in reversed(rows)],
                    'next_before_id': rows[-1]['id'] if has_more else None}

    def export_turn(self, session_id, turn_id):
        """Read one saved turn with its bound data-source snapshot."""
        with self.connect() as db:
            row = db.execute("""SELECT h.*, c.title, c.source_id, c.source_name
                FROM query_history h JOIN conversations c ON c.id=h.conversation_id
                WHERE c.id=? AND h.id=?""", (session_id, turn_id)).fetchone()
            if row is None:
                raise SessionNotFound()
            return {**self.entry(row), 'title':row['title'],
                    'source_id':row['source_id'], 'source_name':row['source_name']}

    def source(self, session_id):
        with self.connect() as db:
            row = db.execute('SELECT source_id,source_name FROM conversations WHERE id=?', (session_id,)).fetchone()
            if row is None:
                raise SessionNotFound()
            return row['source_id'], row['source_name']

    def session_id_for_entry(self, entry_id):
        with self.connect() as db:
            row = db.execute(
                'SELECT conversation_id FROM query_history WHERE id=?', (entry_id,)
            ).fetchone()
            return row['conversation_id'] if row is not None else None

    def source_dependencies(self, source_id):
        """Count retained conversation and turn snapshots bound to one source."""
        with self.connect() as db:
            sessions = db.execute(
                'SELECT COUNT(*) FROM conversations WHERE source_id=?', (source_id,)
            ).fetchone()[0]
            turns = db.execute(
                'SELECT COUNT(*) FROM query_history h JOIN conversations c ON c.id=h.conversation_id '
                'WHERE c.source_id=?', (source_id,)
            ).fetchone()[0]
            return {'conversations': sessions, 'turns': turns}

    def context(self, session_id, *, question=None):
        if session_id is None:
            return None, []
        with self.connect() as db:
            db.execute('BEGIN')
            session = db.execute('SELECT revision FROM conversations WHERE id=?', (session_id,)).fetchone()
            if session is None:
                raise SessionNotFound()
            if question is not None and basic_chat(question):
                return session['revision'], []
            rows = db.execute('SELECT * FROM query_history WHERE conversation_id=? ORDER BY id DESC LIMIT ?',
                              (session_id, CONTEXT_TURNS)).fetchall()
            turns = [self.entry(r) for r in reversed(rows)]
            if question is not None:
                return session['revision'], chat_history(turns, question)
            return session['revision'], context_messages(turns)

    def chat_request_context(self, session_id, question):
        explaining = explanation_request(question)
        if session_id is None:
            plan = select_working(question, [], None)
            if explaining:
                plan.update(explanation_only=True, next=None, recall_requested=True)
            return None, [], None, plan
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT revision,analysis_scope_json,compaction_json,working_resume_json FROM conversations WHERE id=?',
                             (session_id,)).fetchone()
            if row is None:
                raise SessionNotFound()
            if basic_chat(question):
                return row['revision'], [], None, select_working(question, [], None)
            if needs_recall(question):
                # Search lightweight projections first; load structured rows only for selected turns.
                column_sql = """SELECT id,question,answer,created_at,
                    json_extract(run_stats_json,'$.working_context.id') AS task_id,
                    json_extract(run_stats_json,'$.working_context.pending.turn_id') AS pending_id,
                    json_extract(run_stats_json,'$.working_context.decisions[#-1].question_turn_id') AS clarification_id,
                    json_extract(run_stats_json,'$.working_context.decisions[#-1].turn_id') AS clarification_turn_id
                    FROM query_history WHERE conversation_id=?"""
                candidates = {r['id']: r for r in db.execute(column_sql + ' ORDER BY id DESC LIMIT ?',
                                                             (session_id, RECALL_CANDIDATES))}
                candidates.update({r['id']: r for r in db.execute(column_sql + ' ORDER BY id ASC LIMIT ?',
                                                                 (session_id, 12))})
                ids = rank_recall(question, candidates.values())
                matches = [{**dict(candidates[i]), 'query_results': []} for i in ids]
                if matches and needs_recall_samples(question):
                    item = db.execute('SELECT query_results_json FROM query_history WHERE id=? AND conversation_id=?',
                                      (ids[0], session_id)).fetchone()
                    matches[0]["query_results"] = json.loads(item["query_results_json"])
                plan = select_working(question, [], None)
                plan['recalls'] = recall_evidence(question, matches)
                return row['revision'], [], None, plan

            rows = db.execute('''SELECT id,question,answer,created_at,run_stats_json,
                                 query_results_json != '[]' AS has_evidence
                                 FROM query_history WHERE conversation_id=? ORDER BY id DESC LIMIT ?''',
                              (session_id, RECENT_CANDIDATES)).fetchall()
            turns = []
            for history_row in reversed(rows):
                turn = dict(history_row)
                turn["run_stats"] = json.loads(turn.pop("run_stats_json"))
                turn["query_results"] = []
                turns.append(turn)
            if explaining:
                target = next((t for t in reversed(turns)
                               if not (basic_chat(t['question']) or needs_recall(t['question'])
                                       or recent_pointer(t['question']) or explanation_request(t['question']))), None)
                plan = select_working(question, [], None)
                plan.update(explanation_only=True, next=None, recall_requested=True)
                if target and target['has_evidence']:
                    stored = db.execute('SELECT query_results_json FROM query_history WHERE id=? AND conversation_id=?',
                                        (target['id'], session_id)).fetchone()
                    target['query_results'] = json.loads(stored['query_results_json'])
                    chosen = explanation_payload(target, explaining)
                    if chosen:
                        plan['recalls'] = [chosen['context']]
                        plan['historical_evidence'] = chosen['ref']
                return row['revision'], [], None, plan
            if recent_pointer(question):
                # Explicitly pointing to the last query must not borrow a different
                # turn's successful results when that turn is temporary or failed.
                target = next((turn for turn in reversed(turns)
                               if not basic_chat(turn['question']) and not needs_recall(turn['question'])
                               and not recent_pointer(turn['question'])), None)
                plan = select_working(question, [], None)
                if target:
                    if target['has_evidence']:
                        payload = db.execute('SELECT query_results_json FROM query_history WHERE id=? AND conversation_id=?',
                                             (target['id'], session_id)).fetchone()
                        target['query_results'] = json.loads(payload['query_results_json'])
                    plan['recalls'] = recall_evidence(question, [target])
                return row['revision'], [], None, plan

            prior = next((turn for turn in reversed(turns)
                          if not basic_chat(turn['question']) and not needs_recall(turn['question'])
                          and not recent_pointer(turn['question'])
                          and not explanation_request(turn['question'])
                          and not (turn.get('run_stats') or {}).get('working_temporary')
                          and not (turn.get('run_stats') or {}).get('working_uncommitted')), None)
            previous = json.loads(row['working_resume_json'])
            if previous is None and prior:
                previous = (prior.get('run_stats') or {}).get('working_context')
            if previous is None and prior is None:
                # The raw-message window may be all greetings/recall turns;
                # these do not end the last successfully committed task.
                older = db.execute("""SELECT run_stats_json FROM query_history
                    WHERE conversation_id=? AND json_extract(run_stats_json,'$.working_context.id') IS NOT NULL
                    AND COALESCE(json_extract(run_stats_json,'$.working_uncommitted'),0)=0
                    AND COALESCE(json_extract(run_stats_json,'$.working_temporary'),0)=0
                    ORDER BY id DESC LIMIT 1""", (session_id,)).fetchone()
                if older:
                    previous = json.loads(older["run_stats_json"]).get("working_context")
            ids = state_reference_ids(previous)
            if ids:
                markers = ','.join('?' for _ in ids)
                existing = {r[0] for r in db.execute(
                    f'SELECT id FROM query_history WHERE conversation_id=? AND id IN ({markers})',
                    (session_id, *ids))}
                prior_id = previous["id"]
                previous = prune_state(previous, existing)
                if previous is None:
                    turns = [turn for turn in turns if
                             ((turn.get("run_stats") or {}).get("working_context") or {}).get("id") != prior_id]
            plan = select_working(question, turns, previous)
            scope = json.loads(row['analysis_scope_json'])
            selected = effective_scope(scope, question, turns, plan=plan)
            if scope and not selected:
                turns = [turn for turn in turns if turn["id"] != scope.get("source_turn_id")
                         and not (turn.get("run_stats") or {}).get("analysis_scope")]
            # A previous turn's one-off override must not leak back via ordinary history.
            turns = [turn for turn in turns if not (turn.get('run_stats') or {}).get('working_temporary')]
            if plan['continued']:
                task_id = plan['send']['id']
                turns = [turn for turn in turns
                         if ((turn.get('run_stats') or {}).get('working_context') or {}).get('id') == task_id]
            elif previous and not selected:
                turns = [turn for turn in turns if not (turn.get('run_stats') or {}).get('working_context')]
            turns = filter_superseded(turns, plan)
            if needs_recent_samples(question):
                latest_evidence = next((turn for turn in reversed(turns) if turn['has_evidence']), None)
                if latest_evidence:
                    payload = db.execute('SELECT query_results_json FROM query_history WHERE id=? AND conversation_id=?',
                                         (latest_evidence["id"], session_id)).fetchone()
                    latest_evidence["query_results"] = json.loads(payload["query_results_json"])
            keep_recent = plan['continued'] or bool(selected and not scope_topic_matches(selected, question))
            if not plan['continued']:
                return row['revision'], chat_history(turns, question, keep_recent=keep_recent), selected, plan
            plan['compact_turns'] = packed_turns = []
            try:
                checkpoint = json.loads(row['compaction_json'])
            except (ValueError, TypeError):
                checkpoint = None
            if (isinstance(checkpoint, dict) and checkpoint.get("v") == COMPACTION_VERSION
                    and checkpoint.get('task_id') == task_id and type(checkpoint.get("through")) is int
                    and isinstance(checkpoint.get("events"), list)
                    and all(isinstance(event, dict) and type(event.get("turn_id")) is int
                            and isinstance(event.get("requested"), str) for event in checkpoint["events"])):
                # Re-use an index only inside the same task. Deletion clears it atomically.
                eligible = filter_superseded([{"id": e["turn_id"]} for e in checkpoint["events"]], plan)
                kept_ids = {e["id"] for e in eligible}
                plan['compact_checkpoint'] = {**checkpoint, "events": [e for e in checkpoint["events"]
                                                                  if e["turn_id"] in kept_ids]}
                # Do not pass the already compacted prefix back into the packet.
                # Explicit recall above still reads the original history, not this index.
                turns = [t for t in turns if t["id"] > checkpoint["through"] or t["query_results"]]
            context = chat_history(turns, question, keep_recent=True, budget=22_000, packed_turns=packed_turns)
            return row['revision'], context, selected, plan

    def set_analysis_scope(self, session_id, *, expected_id, topic=None, rules=None, source_turn_id=None):
        # Read, compare and write the version in the same transaction.
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT source_id,analysis_scope_json FROM conversations WHERE id=?',
                             (session_id,)).fetchone()
            if row is None:
                raise SessionNotFound()
            current = json.loads(row['analysis_scope_json'])
            if (current or {}).get("id") != expected_id:
                raise ScopeConflict("分析口径已变化，请刷新后再修改。")
            record = None
            if topic is not None:
                if not row['source_id'] or row['source_id'] == LEGACY_SOURCE_ID:
                    raise ScopeError("只有已绑定有效数据源的会话才能设置分析口径。")
                topic = topic.strip()
                rules = list(dict.fromkeys(rule.strip() for rule in (rules or []) if rule.strip()))
                if not topic or not rules:
                    raise ScopeError("请填写分析主题和至少一条口径。")
                if source_turn_id is not None and db.execute(
                    'SELECT 1 FROM query_history WHERE id=? AND conversation_id=?',
                    (source_turn_id, session_id),
                ).fetchone() is None:
                    raise ScopeError("口径来源不属于当前会话，或已被删除。")
                task_key = ((current.get("task_key") or current["id"])
                            if current and current["topic"].casefold() == topic.casefold() else str(uuid4()))
                record = {"id": str(uuid4()), "task_key": task_key, "topic": topic, "rules": rules,
                          "source_turn_id": source_turn_id,
                          "confirmed_through": db.execute(
                              "SELECT COALESCE(MAX(id),0) FROM query_history WHERE conversation_id=?",
                              (session_id,)).fetchone()[0]}
            db.execute("UPDATE conversations SET analysis_scope_json=?,compaction_json='null',revision=revision+1 WHERE id=?",
                       (json.dumps(record, ensure_ascii=False), session_id))
            return record

    def append(self, session_id, revision, question, answer, sql, results, *, source_id=None, source_name=None,
               run_stats=None, group_id=None, allow_unbound=False, compaction=None, resume_working=None):
        if source_id == "" and allow_unbound:
            if sql or results or source_name != "":
                raise ValueError('未绑定数据源的会话不能保存查询证据。')
        elif session_id is None and (not source_id or source_id == LEGACY_SOURCE_ID or not source_name):
            raise ValueError('新会话必须绑定有效的数据源。')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            scope_id = None
            if session_id is None:
                if group_id and db.execute('SELECT 1 FROM conversation_groups WHERE id=?', (group_id,)).fetchone() is None:
                    raise GroupNotFound()
                session_id = str(uuid4())
                title = self.title(question)
                db.execute('INSERT INTO conversations(id,title,source_id,source_name,group_id) VALUES(?,?,?,?,?)',
                           (session_id, title, source_id, source_name, group_id))
            else:
                current = db.execute('SELECT revision,source_id,analysis_scope_json FROM conversations WHERE id=?', (session_id,)).fetchone()
                if current is None:
                    raise SessionNotFound()
                if current['revision'] != revision or (source_id is not None and current['source_id'] != source_id):
                    raise SessionChanged()
                scope_id = (json.loads(current["analysis_scope_json"]) or {}).get("id")
            partial = (run_stats or {}).get("partial_analysis")
            if (resume_working and isinstance(partial, dict) and partial.get("status") == "incomplete"
                    and partial.get("run_id") and run_stats.get("working_uncommitted")
                    and any(item.get("status") == "success" for item in results)):
                candidate = {"state": resume_working, "checkpoint_revision": (revision or 0) + 1, "scope_id": scope_id,
                             "source_turn_ids": sorted(state_reference_ids(resume_working))}
                run_stats = {**run_stats, "partial_analysis": {**partial, "working_candidate": candidate}}
            cursor = db.execute("""INSERT INTO query_history(question,answer,sql_json,query_results_json,conversation_id,run_stats_json)
                VALUES(?,?,?,?,?,?)""", (question, answer, json.dumps(sql, ensure_ascii=False),
                                      json.dumps(results, ensure_ascii=False, allow_nan=False), session_id, json.dumps(run_stats or {}, ensure_ascii=False, allow_nan=False)))
            if run_stats and run_stats.get('working_context'):
                saved_stats = {**run_stats, 'working_context': bind_state_to_turn(run_stats['working_context'], cursor.lastrowid)}
                db.execute('UPDATE query_history SET run_stats_json=? WHERE id=?',
                           (json.dumps(saved_stats, ensure_ascii=False, allow_nan=False), cursor.lastrowid))
                db.execute("UPDATE conversations SET working_resume_json='null' WHERE id=?", (session_id,))
            if compaction is not None:
                db.execute("UPDATE conversations SET compaction_json=? WHERE id=?",
                           (json.dumps(compaction, ensure_ascii=False), session_id))
            db.execute("UPDATE conversations SET revision=revision+1, updated_at=datetime('now') WHERE id=?", (session_id,))
            return self.entry(db.execute('SELECT * FROM query_history WHERE id=?', (cursor.lastrowid,)).fetchone())

    def recovery_entry(self, entry_id):
        """Return a turn and the source/revision it belongs to, in one read."""
        with self.connect() as db:
            row = db.execute("""SELECT q.*, c.revision, c.source_id
                FROM query_history q JOIN conversations c ON c.id=q.conversation_id WHERE q.id=?""",
                (entry_id,)).fetchone()
            if row is None:
                raise SessionNotFound()
            return self.entry(row, private_resume=True), row["revision"], row["source_id"]

    @staticmethod
    def _recovered_working(db, row, old, entry_id, session_id, run_stats):
        guard = old.get("working_candidate")
        if not isinstance(guard, dict) or not guard.get("state"):
            return None
        if (old.get("status") != "incomplete" or run_stats.get("summary_recovered") is not True
                or run_stats.get("partial_analysis") or old.get("summary_context_removed")
                or guard.get("scope_id") != (json.loads(row["analysis_scope_json"]) or {}).get("id")):
            return None

        # Each untouched later turn costs one revision. Other mutations (such
        # as scope edits, removed turns, or other recovery actions) invalidate
        # the original conditions, even when their final text looks the same.
        later = db.execute("""SELECT question,
                json_extract(run_stats_json,'$.working_context.id') AS task_id,
                query_results_json != '[]' AS has_evidence
            FROM query_history WHERE conversation_id=? AND id>?""", (session_id, entry_id))
        revision = guard.get("checkpoint_revision")
        if type(revision) is not int or revision > row["revision"]:
            return None
        for turn in later:
            if turn["task_id"] or turn["has_evidence"] or not (
                basic_chat(turn["question"]) or needs_recall(turn["question"]) or recent_pointer(turn["question"])
            ):
                return None
            revision += 1
        if revision != row["revision"]:
            return None

        state = guard["state"]
        refs = state_reference_ids(state)
        if refs:
            markers = ",".join("?" for _ in refs)
            existing = {r[0] for r in db.execute(
                f"SELECT id FROM query_history WHERE conversation_id=? AND id<? AND id IN ({markers})",
                (session_id, entry_id, *refs),
            )}
            if existing != refs:
                return None
        return bind_state_to_turn(state, entry_id)

    def update_partial(self, entry_id, session_id, revision, source_id, run_id, *,
                       answer, run_stats, results=None, compaction=None, promote_working=False):
        """Replace only this run's unfinished row. Earlier evidence remains immutable."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT q.*, c.revision, c.source_id, c.analysis_scope_json FROM query_history q
                JOIN conversations c ON c.id=q.conversation_id WHERE q.id=? AND c.id=?""",
                (entry_id, session_id)).fetchone()
            if row is None:
                raise SessionNotFound()
            old = json.loads(row["run_stats_json"]).get("partial_analysis") or {}
            if (row["revision"] != revision or row["source_id"] != source_id or
                    not run_id or old.get("run_id") != run_id):
                raise SessionChanged()
            if results is None:
                results = json.loads(row["query_results_json"])
            prior = json.loads(row["query_results_json"])
            if results[:len(prior)] != prior:
                raise SessionChanged()
            run_stats = dict(run_stats)
            if promote_working:
                state = self._recovered_working(db, row, old, entry_id, session_id, run_stats)
                if state is not None and any(q.get("status") == "success" for q in prior):
                    run_stats["working_context"] = state
                    run_stats.pop("working_uncommitted", None)
                    db.execute("UPDATE conversations SET working_resume_json=?,compaction_json='null' WHERE id=?",
                               (json.dumps(state, ensure_ascii=False, allow_nan=False), session_id))
                else:
                    # Resume may still complete the answer, but it cannot install
                    # a stale (or legacy missing) candidate as active conditions.
                    run_stats.pop("working_context", None)
                    run_stats["working_uncommitted"] = True
            elif run_stats.get("working_context"):
                run_stats["working_context"] = bind_state_to_turn(run_stats["working_context"], entry_id)
                db.execute("UPDATE conversations SET working_resume_json='null' WHERE id=?", (session_id,))

            if isinstance(run_stats.get("partial_analysis"), dict):
                partial = dict(run_stats["partial_analysis"])
                partial.pop("working_candidate", None)
                guard = old.get("working_candidate")
                if guard and partial.get("status") == "incomplete" and partial.get("run_id") == run_id:
                    partial["working_candidate"] = {
                        **guard, "checkpoint_revision": revision + 1 if guard["checkpoint_revision"] == revision
                        else guard["checkpoint_revision"],
                    }
                run_stats["partial_analysis"] = partial
            db.execute("""UPDATE query_history SET answer=?,sql_json=?,query_results_json=?,run_stats_json=?
                WHERE id=?""", (answer, json.dumps([q["sql"] for q in results], ensure_ascii=False),
                                json.dumps(results, ensure_ascii=False, allow_nan=False),
                                json.dumps(run_stats, ensure_ascii=False, allow_nan=False), entry_id))
            if compaction is not None:
                db.execute("UPDATE conversations SET compaction_json=? WHERE id=?",
                           (json.dumps(compaction, ensure_ascii=False), session_id))
            db.execute("UPDATE conversations SET revision=revision+1,updated_at=datetime('now') WHERE id=?",
                       (session_id,))
            return self.entry(db.execute("SELECT * FROM query_history WHERE id=?", (entry_id,)).fetchone())

    def delete_session(self, session_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM conversations WHERE id=?', (session_id,)).fetchone() is None:
                return False
            db.execute('DELETE FROM query_history WHERE conversation_id=?', (session_id,))
            db.execute('DELETE FROM conversations WHERE id=?', (session_id,))
            return True

    def delete(self, entry_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT conversation_id,run_stats_json FROM query_history WHERE id=?', (entry_id,)).fetchone()
            if row is None:
                return False
            session_id = row['conversation_id']
            removed = json.loads(row['run_stats_json']).get("working_context") or {}
            db.execute('DELETE FROM query_history WHERE id=?', (entry_id,))
            if session_id is not None:
                # Do not replay or retain copied recovery context when its user source was removed.
                db.execute("""UPDATE query_history SET run_stats_json =
                    json_set(json_remove(run_stats_json,'$.partial_analysis.summary_context'),
                             '$.partial_analysis.summary_context_removed',json('true'))
                    WHERE conversation_id=? AND EXISTS(
                       SELECT 1 FROM json_each(run_stats_json,'$.partial_analysis.summary_context.source_turn_ids')
                       WHERE value=?)""", (session_id, entry_id))
                db.execute("""UPDATE query_history SET run_stats_json =
                    json_remove(run_stats_json,'$.partial_analysis.working_candidate')
                    WHERE conversation_id=? AND EXISTS(
                       SELECT 1 FROM json_each(run_stats_json,'$.partial_analysis.working_candidate.source_turn_ids')
                       WHERE value=?)""", (session_id, entry_id))
                row = db.execute('SELECT analysis_scope_json,working_resume_json FROM conversations WHERE id=?',
                                 (session_id,)).fetchone()
                working = json.loads(row["working_resume_json"]) if row else None
                # Removing a correction withdraws its value without making the
                # retired value active again. Later snapshots already carry its retirement.
                if any(c.get("replaced_by") == entry_id for c in removed.get("superseded", [])):
                    later = db.execute("""SELECT 1 FROM query_history
                        WHERE conversation_id=? AND id>? AND json_extract(run_stats_json,'$.working_context.id') IS NOT NULL
                        LIMIT 1""", (session_id, entry_id)).fetchone()
                    if not later:
                        working = removed
                if working:
                    refs = state_reference_ids(working) - {entry_id}
                    existing = set()
                    if refs:
                        markers = ','.join('?' for _ in refs)
                        existing = {r[0] for r in db.execute(
                            f'SELECT id FROM query_history WHERE conversation_id=? AND id IN ({markers})',
                            (session_id, *refs))}
                    db.execute('UPDATE conversations SET working_resume_json=? WHERE id=?',
                               (json.dumps(prune_state(working, existing), ensure_ascii=False), session_id))
                if row and (json.loads(row[0]) or {}).get('source_turn_id') == entry_id:
                    db.execute("UPDATE conversations SET analysis_scope_json='null' WHERE id=?", (session_id,))
                first = db.execute('SELECT question FROM query_history WHERE conversation_id=? ORDER BY id LIMIT 1',
                                   (session_id,)).fetchone()
                if first is None:
                    db.execute('DELETE FROM conversations WHERE id=?', (session_id,))
                else:
                    db.execute("""UPDATE conversations SET revision=revision+1,compaction_json='null',
                        title=CASE WHEN custom_title=0 THEN ? ELSE title END,
                        updated_at=datetime('now') WHERE id=?""", (self.title(first['question']), session_id))
            return True


def context_messages(turns):
    """Keep recent Q/A and small successful SQL samples; never replay old tool calls."""
    messages = []
    for turn in turns[-CONTEXT_TURNS:]:
        samples = []
        for query in [q for q in turn['query_results'] if q.get('status') == 'success'][-2:]:
            columns = query.get('columns', [])
            rows = query.get('rows', [])
            def compact(value):
                return value[:120] if isinstance(value, str) else value
            samples.append({'sql': query['sql'][:600], 'columns': [compact(c) for c in columns[:8]],
                            'rows': [[compact(v) for v in row[:8]] for row in rows[:8]],
                            'sample_only': True, 'returned_rows': len(rows)})
        answer = turn['answer'][:2000]
        if samples:
            answer += '\n[Historical database result samples, possibly incomplete; not current results]\n'
            evidence = json.dumps(samples, ensure_ascii=False)
            answer += evidence[:1800] + (' [sample clipped]' if len(evidence) > 1800 else '')
        messages.extend([{'role': 'user', 'content': turn['question'][:2000]},
                         {'role': 'assistant', 'content': answer}])
    return messages
