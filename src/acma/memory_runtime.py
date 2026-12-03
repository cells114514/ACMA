"""Production-facing reflection runtime, default off and lifecycle-bound.

The runtime never starts a model call unless the persisted setting is shadow or
apply. Terminal freezing happens on the caller's ledger transaction; scheduling
runs in its own daemon thread and stops with the console.
"""
import json
import sqlite3
import threading
import uuid

from .memory_admin import MemoryAdmin
from .memory_extraction import ReflectionExtractor
from .memory_manager import ReflectionWorker
from .memory_pipeline import (JOB_SUMMARY_STATES, InflightRegistry, ReflectionMeter,
                              ReflectionScheduler, ReflectionSettings)
from .memory_reflection import ReflectionOutbox, SemanticWriter
from .semantic import SemanticMemory


REFLECTION_STATES = {'answered', 'verified'}


class ReflectionRuntime:
    def __init__(self, console, owner='local-owner', profile='default'):
        self.console = console
        self.history = console.history
        self.owner = owner
        self.profile = profile
        self.settings = ReflectionSettings.load(self.history)
        self._resources = None
        self._thread = None
        self.closed = False
        self.last_error = None

    # ---- resources are created only when the feature is enabled ----------
    def resources(self):
        if self._resources is not None:
            return self._resources
        directory = self.history.directory
        jobs = ReflectionWorker(self.history, path=directory / 'memory-jobs.sqlite3',
                                owner=self.owner, profile=self.profile)
        # Use the same semantic database as the unified memory manager; do not
        # create a second, disconnected fact store.
        semantic = SemanticMemory(self.history, path=directory / 'semantic.sqlite3',
                                  owner=self.owner, profile=self.profile)
        admin = MemoryAdmin(self.history, path=directory / 'memory-admin.sqlite3', semantic=semantic,
                            owner=self.owner, profile=self.profile)
        outbox = ReflectionOutbox(self.history, jobs, owner=self.owner, profile=self.profile)
        writer = SemanticWriter(self.history, jobs, semantic, admin=admin,
                                owner=self.owner, profile=self.profile)
        meter = ReflectionMeter(jobs)
        inflight = InflightRegistry(jobs)
        extractor = ReflectionExtractor(self._invoke, history=self.history, semantic=semantic,
                                        admin=admin)
        scheduler = ReflectionScheduler(self.history, jobs, extractor, writer, meter=meter,
                                        inflight=inflight, runtime=self,
                                        settings_provider=lambda: self.settings)
        self._resources = {'jobs': jobs, 'semantic': semantic, 'admin': admin, 'outbox': outbox,
                           'writer': writer, 'meter': meter, 'inflight': inflight,
                           'extractor': extractor, 'scheduler': scheduler}
        return self._resources

    def has_data(self):
        directory = self.history.directory
        return any((directory / name).exists() for name in
                   ('semantic.sqlite3', 'memory-admin.sqlite3', 'memory-jobs.sqlite3'))

    def ensure_schema(self):
        resources = self.resources()
        resources['outbox'].ensure_schema()
        return resources

    def model_factory(self, config):
        from .deep_agent import provider_model
        from .model_providers import session_id
        # Reflection is an auxiliary path: one stable session per conversation,
        # isolated from the main task and skill-organisation sessions.
        return provider_model(config,session=session_id(self.history,'memory'))

    def _invoke(self, messages, *, timeout_seconds=None, max_candidates=None, reasoning_effort=None):
        from .deep_agent import provider_model
        from .model_providers import active_config
        from .memory_eval_adapter import configure_and_invoke
        from langchain_core.messages import HumanMessage, SystemMessage
        config = active_config(self.history)
        model = self.model_factory(config)
        effort = reasoning_effort if reasoning_effort in {'none', 'low', 'high', 'max'} else 'none'
        response = configure_and_invoke(
            model,
            [SystemMessage(content=messages[0]['content']),
             HumanMessage(content=messages[1]['content'])],
            thinking='enabled' if effort != 'none' else 'disabled',
            reasoning_effort='high' if effort == 'none' else effort,
            timeout_seconds=timeout_seconds)
        usage = getattr(response, 'usage_metadata', None) or {}
        content = response.content
        if not isinstance(content, str):
            content = __import__('json').dumps(content, ensure_ascii=False)
        return {'text': content, 'usage_known': usage.get('input_tokens') is not None,
                'model_calls': 1, 'input_tokens': usage.get('input_tokens'),
                'output_tokens': usage.get('output_tokens'),
                'cache_hit_tokens': (usage.get('input_token_details') or {}).get('cache_read', 0),
                'model': config.get('id')}

    # ---- settings --------------------------------------------------------
    def configure(self, value):
        value = dict(value)
        value['enabled'] = value.get('mode') in {'shadow', 'apply'}
        settings = ReflectionSettings(value)
        if settings.enabled:
            self.ensure_schema()
        self.settings = settings
        # 后台线程是常驻空闲的（`Console.start()` 时启动），这里只改设置；
        # 循环每轮读 `self.settings.enabled`，因此 off→shadow 立即生效。
        self.history.setting('memory_reflection', value=settings.value)
        self.history.event(None, {'kind': 'reflection_settings_changed',
                                  'mode': settings.mode, 'enabled': settings.enabled})
        return settings

    # ---- terminal transaction hook --------------------------------------
    def freeze_terminal(self, conn, task_id, run_id, terminal_seq, state, pending_actions=0):
        if not self.settings.enabled:
            return {'frozen': False, 'reason': 'disabled'}
        if state not in REFLECTION_STATES or pending_actions:
            conn.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                         (task_id, __import__('acma.control', fromlist=['now']).now(),
                          'reflection_skipped',
                          json.dumps({'state': state, 'reason': 'audit_only',
                                      'pending_actions': pending_actions}, ensure_ascii=False)))
            return {'frozen': False, 'reason': 'audit_only'}
        resources = self.resources()
        outbox = resources['outbox']
        conn.execute('SAVEPOINT reflection_freeze')
        try:
            identity = outbox.freeze(conn, task_id, run_id, terminal_seq,
                                     kind='semantic_facts', pending_actions=pending_actions)
            conn.execute('RELEASE reflection_freeze')
            return {'frozen': True, 'outbox': identity}
        except Exception as error:  # never change the main task result or leave half rows
            conn.execute('ROLLBACK TO reflection_freeze')
            conn.execute('RELEASE reflection_freeze')
            conn.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                         (task_id, __import__('acma.control', fromlist=['now']).now(),
                          'reflection_freeze_failed',
                          json.dumps({'reason': type(error).__name__ + ': ' + str(error)[:160]},
                                     ensure_ascii=False)))
            return {'frozen': False, 'reason': type(error).__name__ + ': ' + str(error)[:160]}

    def skip_terminal(self, conn, task_id, state, reason):
        conn.execute('INSERT INTO events(task_id,time,kind,data) VALUES(?,?,?,?)',
                     (task_id, __import__('acma.control', fromlist=['now']).now(),
                      'reflection_skipped', json.dumps({'state': state, 'reason': reason},
                                                       ensure_ascii=False)))
        return {'frozen': False, 'reason': reason}

    def active_task(self):
        if self.console.stopping.is_set() or self.closed:
            return '__stopping__'
        return self.console.active.task_id if self.console.active else None

    # ---- lifecycle -------------------------------------------------------
    def start_loop(self):
        """常驻空闲线程：关闭时也保留生命周期，只看 `busy()` 判断有没有真实工作。"""
        if self._thread is not None and self._thread.is_alive():
            return False
        if self.settings.enabled:
            self.ensure_schema()
        self.closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name='acma-memory-reflection')
        self._thread.start()
        return True

    def busy(self):
        """在途的 reflection 工作量（与"线程是否闲置"分开）。

        返回 0 表示确实没有正在处理/排队的反射任务；**判断不了时返回 None**，
        调用方必须按"有在途"处理，不能把读失败当成 idle。

        计数口径：`reflection_inflight` 只算**未结束**的请求（`finished`/`late`
        是保留的审计行，不算在途）；未明确结束的状态一律算占用。再叠加
        `queued`/`running` 的作业。
        """
        try:
            resources = self.resources()
        except Exception:
            return None
        try:
            count = resources['inflight'].pending_count()
            count += len(resources['jobs'].jobs(state='queued'))
            count += len(resources['jobs'].jobs(state='running'))
        except Exception:
            return None
        return count

    def _loop(self):
        while not self.console.stopping.is_set() and not self.closed:
            try:
                if self.settings.enabled:
                    self._materialize_pending()
                    active = self.console.active.task_id if self.console.active else None
                    resources = self.resources()
                    resources['scheduler'].tick(active_task=active)
                    self.last_error = None
            except Exception as error:  # noqa: BLE001 - keep the lifecycle alive
                self.last_error = type(error).__name__ + ': ' + str(error)[:160]
                try:
                    self.history.event(None, {'kind': 'reflection_loop_error',
                                              'reason': self.last_error})
                except Exception:
                    pass
            self.console.stopping.wait(0.5)

    def _materialize_pending(self):
        resources = self.resources()
        outbox = resources['outbox']
        with self.history.db() as db:
            rows = [row['id'] for row in db.execute(
                "SELECT id FROM reflection_outbox WHERE scope=? AND state='frozen' ORDER BY created LIMIT 8",
                (outbox.scope,))]
        for identifier in rows:
            outbox.materialize(identifier)

    def close(self):
        self.closed = True

    def status(self):
        value = {'enabled': self.settings.enabled, 'mode': self.settings.mode,
                 'settings': self.settings.value, 'last_error': self.last_error,
                 'loop_alive': bool(self._thread and self._thread.is_alive())}
        if self._resources is not None:
            jobs = self._resources['jobs']
            value['jobs'] = {state: len(jobs.jobs(state=state)) for state in JOB_SUMMARY_STATES}
            value['inflight'] = self._resources['inflight'].rows()
            value['usage'] = self._resources['meter'].summary()
        else:
            # A fresh console starts with reflection off, so resources() has not
            # been created. Reading status must not initialize the writer
            # objects (that would create databases/schema and a scheduler).
            # Reuse the console's read-only views against the persisted jobs
            # database instead; a missing database stays empty.
            from .memory_console_api import _JobsRead, _MeterRead
            reader = _JobsRead(self)
            if reader.path.is_file():
                value['jobs'] = reader.counts()
                value['inflight'] = reader.inflight()
                value['usage'] = _MeterRead(self).summary()
            else:
                value['jobs'] = {}
                value['inflight'] = []
                value['usage'] = {'category': 'reflection', 'runs': 0, 'unknown_usage_runs': 0}
        return value

    def reconcile_unknown(self, identifier, reason, *, audit_failure=False):
        if not isinstance(reason, str) or len(reason.strip()) < 5:
            raise ValueError('解除在途名额需说明依据')
        resources = self.resources()
        resources['inflight']._ensure()
        with resources['jobs'].db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM reflection_inflight WHERE scope=? AND id=?',
                             (resources['jobs'].scope, identifier)).fetchone()
            if row is None:
                raise KeyError(identifier)
            if not row['job']:
                raise ValueError('请求缺少关联作业')
            if row['state'] == 'running':
                raise ValueError('仍确认运行的请求不能解除名额')
            if row['state'] != 'unknown':
                raise ValueError('只有 unknown 请求可核对')
            db.execute("UPDATE reflection_inflight SET state='late',outcome=? WHERE scope=? AND id=?",
                       ('manual: ' + reason.strip(), resources['jobs'].scope, identifier))
            if audit_failure:
                raise RuntimeError('audit write failure')
            db.execute('INSERT INTO job_events VALUES(?,?,?,?,?,?)',
                       ('jev-' + uuid.uuid4().hex[:12], resources['jobs'].scope, row['job'],
                        'reflection_unknown_reconciled',
                        json.dumps({'reason': reason.strip(), 'request': identifier,
                                    'conclusion': 'late', 'checked': True}, ensure_ascii=False),
                        __import__('acma.control', fromlist=['now']).now()))
        return {'reconciled': True, 'request': identifier, 'job': row['job'],
                'reason': reason.strip(), 'conclusion': 'late'}
