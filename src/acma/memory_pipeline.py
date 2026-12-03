"""M5 B3/B4: isolated reflection scheduling, decisions, metering and apply."""
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone

from .memory_extraction import contains_secret, scrub
from .memory_manager import Cancelled, Fenced
from .memory_reflection import HashConflict, Rejected, Suppressed

DEFAULTS = {'enabled': False, 'mode': 'off', 'max_candidates': 3, 'timeout_seconds': 90,
            'reasoning_effort': 'low', 'lease_seconds': 300, 'inflight_limit': 2}
MODES = {'off', 'shadow', 'apply'}
# One shared shape for the reflection status panel, used by both the live
# runtime and the read-only restart view. It intentionally names the states a
# console consumer sees; the worker's internal STATES is broader.
JOB_SUMMARY_STATES = ('queued', 'applied', 'shadowed', 'conflict', 'unknown', 'error',
                      'suppressed', 'cancelled')


def now():
    return datetime.now(timezone.utc).isoformat()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class ReflectionSettings:
    def __init__(self, value=None):
        merged = {**DEFAULTS, **(value or {})}
        if merged['mode'] not in MODES:
            raise ValueError('未知 reflection 模式')
        if type(merged['enabled']) is not bool:
            raise ValueError('enabled 必须是布尔值')
        if type(merged['max_candidates']) is not int or not 1 <= merged['max_candidates'] <= 3:
            raise ValueError('max_candidates 必须是 1–3')
        if not isinstance(merged['timeout_seconds'], (int, float)) or merged['timeout_seconds'] <= 0:
            raise ValueError('timeout_seconds 必须为正数')
        if merged['reasoning_effort'] not in {'none', 'low', 'high', 'max'}:
            raise ValueError('未知 reasoning_effort')
        if merged['lease_seconds'] <= merged['timeout_seconds'] + 30:
            raise ValueError('租约必须大于调用超时并留出余量')
        if type(merged['inflight_limit']) is not int or not 1 <= merged['inflight_limit'] <= 4:
            raise ValueError('inflight_limit 必须是 1–4')
        self.value = merged

    @classmethod
    def load(cls, history):
        return cls(history.setting('memory_reflection', None) or {})

    @property
    def enabled(self):
        return bool(self.value['enabled'] and self.value['mode'] in {'shadow', 'apply'})

    @property
    def mode(self):
        return self.value['mode']


class InflightRegistry:
    """Bounded record of model requests whose outcome may still be unknown."""

    def __init__(self, jobs):
        self.jobs = jobs
        self._ready = False

    def _ensure(self):
        if self._ready:
            return
        with self.jobs.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS reflection_inflight(
                id TEXT PRIMARY KEY, scope TEXT NOT NULL, job TEXT NOT NULL, started TEXT NOT NULL,
                deadline TEXT NOT NULL, state TEXT NOT NULL, model TEXT, outcome TEXT)''')
        self._ready = True

    def reserve(self, timeout, limit, model=None):
        """Atomically check capacity and reserve a slot before claiming a job."""
        self._ensure()
        identifier = 'req-' + uuid.uuid4().hex[:16]
        started = datetime.now(timezone.utc)
        deadline = started.timestamp() + float(timeout)
        with self.jobs.db() as db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute("SELECT count(*) FROM reflection_inflight WHERE scope=? "
                                "AND state IN ('running','unknown')", (self.jobs.scope,)).fetchone()[0]
            if active >= limit:
                return None
            db.execute('INSERT INTO reflection_inflight VALUES(?,?,?,?,?,?,?,?)',
                       (identifier, self.jobs.scope, '', started.isoformat(),
                        datetime.fromtimestamp(deadline, timezone.utc).isoformat(), 'running',
                        model, None))
        return identifier

    def attach(self, identifier, job):
        with self.jobs.db() as db:
            db.execute('UPDATE reflection_inflight SET job=? WHERE scope=? AND id=?',
                       (job, self.jobs.scope, identifier))

    def release(self, identifier):
        with self.jobs.db() as db:
            db.execute('DELETE FROM reflection_inflight WHERE scope=? AND id=?',
                       (self.jobs.scope, identifier))

    def begin(self, job, timeout, model=None):
        self._ensure()
        identifier = 'req-' + uuid.uuid4().hex[:16]
        started = datetime.now(timezone.utc)
        deadline = started.timestamp() + float(timeout)
        with self.jobs.db() as db:
            db.execute('INSERT INTO reflection_inflight VALUES(?,?,?,?,?,?,?,?)',
                       (identifier, self.jobs.scope, job, started.isoformat(),
                        datetime.fromtimestamp(deadline, timezone.utc).isoformat(), 'running',
                        model, None))
        return identifier

    def finish(self, identifier, state='finished', outcome=None):
        self._ensure()
        with self.jobs.db() as db:
            db.execute('UPDATE reflection_inflight SET state=?,outcome=? WHERE scope=? AND id=?',
                       (state, outcome, self.jobs.scope, identifier))

    def active_count(self):
        self._ensure()
        with self.jobs.db() as db:
            return db.execute("SELECT count(*) FROM reflection_inflight WHERE scope=? "
                              "AND state IN ('running','unknown')", (self.jobs.scope,)).fetchone()[0]

    #: 请求结束后保留在表里做审计，但不再算"在途"
    TERMINAL_STATES = ('finished', 'late')

    def pending_count(self):
        """仍在途的请求数（排除已结束的审计行）。

        与 `active_count()`（容量判定只看 running/unknown）不同：这里把**任何
        未明确结束的状态**都算占用，包括将来新增的状态——宁可挡住验收，也不把
        读不懂的状态当成空闲。已结束的历史行（`finished`/`late`）不计入。
        """
        self._ensure()
        states = self.TERMINAL_STATES
        with self.jobs.db() as db:
            return db.execute(
                'SELECT count(*) FROM reflection_inflight WHERE scope=? AND state NOT IN (%s)'
                % ','.join('?' for _ in states), (self.jobs.scope, *states)).fetchone()[0]

    def rows(self):
        self._ensure()
        with self.jobs.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT * FROM reflection_inflight WHERE scope=? ORDER BY started', (self.jobs.scope,))]

    def reconcile(self, identifier, outcome):
        self.finish(identifier, 'late', outcome)


def summarize_usage_rows(rows):
    """One usage contract for the writer and the read-only console view.

    ``rows`` yields ``(usage_known, runs, model_calls, input_tokens,
    output_tokens, cache_hit_tokens, seconds)``. Unknown runs are counted
    separately and never folded into the known totals; an empty result keeps
    the same shape instead of pretending the database was read.
    """
    known = {'runs': 0, 'model_calls': 0, 'input_tokens': 0, 'output_tokens': 0,
             'cache_hit_tokens': 0, 'seconds': 0.0}
    unknown_runs = 0
    for row in rows:
        if row[0]:
            known = {'runs': row[1], 'model_calls': row[2], 'input_tokens': row[3],
                     'output_tokens': row[4], 'cache_hit_tokens': row[5],
                     'seconds': round(row[6], 3)}
        else:
            unknown_runs = row[1]
    return {'category': 'reflection', **known, 'unknown_usage_runs': unknown_runs,
            'known_zero': known['runs'] > 0 and known['model_calls'] == 0}


class ReflectionMeter:
    """Separate reflection usage; unknown never masquerades as zero."""

    def __init__(self, jobs):
        self.jobs = jobs
        self._ready = False

    def _ensure(self):
        if self._ready:
            return
        with self.jobs.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS reflection_usage(
                scope TEXT NOT NULL, job TEXT NOT NULL, usage_known INTEGER NOT NULL,
                model_calls INTEGER NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
                cache_hit_tokens INTEGER, seconds REAL NOT NULL, model TEXT, created TEXT NOT NULL,
                PRIMARY KEY(scope,job))''')
        self._ready = True

    def record(self, job, usage, seconds, *, model=None):
        self._ensure()
        usage = usage or {}
        known = 1 if usage.get('known') else 0
        calls = int(usage.get('model_calls') or 0)
        input_tokens = usage.get('input_tokens')
        output_tokens = usage.get('output_tokens')
        cache = usage.get('cache_hit_tokens')
        if cache is not None and input_tokens is not None and int(cache) > int(input_tokens):
            raise ValueError('缓存命中不能大于输入 token')
        with self.jobs.db() as db:
            db.execute('INSERT INTO reflection_usage(scope,job,usage_known,model_calls,input_tokens,'
                       'output_tokens,cache_hit_tokens,seconds,model,created) VALUES(?,?,?,?,?,?,?,?,?,?) '
                       'ON CONFLICT(scope,job) DO UPDATE SET usage_known=excluded.usage_known,'
                       'model_calls=excluded.model_calls,input_tokens=excluded.input_tokens,'
                       'output_tokens=excluded.output_tokens,cache_hit_tokens=excluded.cache_hit_tokens,'
                       'seconds=excluded.seconds,model=excluded.model '
                       'WHERE reflection_usage.usage_known=0 OR excluded.usage_known=1',
                       (self.jobs.scope, job, known, calls, input_tokens, output_tokens, cache,
                        round(seconds, 3), model, now()))

    def summary(self):
        self._ensure()
        with self.jobs.db() as db:
            rows = db.execute('SELECT usage_known,count(*),coalesce(sum(model_calls),0),'
                              'coalesce(sum(input_tokens),0),coalesce(sum(output_tokens),0),'
                              'coalesce(sum(cache_hit_tokens),0),coalesce(sum(seconds),0) '
                              'FROM reflection_usage WHERE scope=? GROUP BY usage_known',
                              (self.jobs.scope,)).fetchall()
        return summarize_usage_rows(rows)


class ReflectionScheduler:
    """Idle-only scheduler; runtime active state and settings are re-read per step."""

    def __init__(self, history, jobs, extractor, writer, *, settings=None, meter=None,
                 settings_provider=None, runtime=None, inflight=None):
        self.history = history
        self.jobs = jobs
        self.extractor = extractor
        self.writer = writer
        self._fixed_settings = settings
        self.settings_provider = settings_provider
        self.runtime = runtime
        self.meter = meter or ReflectionMeter(jobs)
        self.inflight = inflight or InflightRegistry(jobs)
        self._ready = False

    def _settings(self):
        if self.settings_provider is not None:
            return self.settings_provider()
        if self._fixed_settings is not None:
            return self._fixed_settings
        return ReflectionSettings.load(self.history)

    def _active(self, fallback=None):
        if self.runtime is not None:
            value = self.runtime.active_task()
            if callable(value):
                value = value()
            return value
        return fallback

    def _ensure(self):
        if self._ready:
            return
        with self.jobs.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS reflection_candidates(
                scope TEXT NOT NULL, job TEXT NOT NULL, idx INTEGER NOT NULL, decision TEXT NOT NULL,
                reason TEXT, rule TEXT, rule_version INTEGER, layer TEXT, subject TEXT, predicate TEXT,
                value TEXT, evidence_type TEXT, sources TEXT, candidate_hash TEXT, created TEXT NOT NULL,
                PRIMARY KEY(scope,job,idx))''')
        self._ready = True

    def _persist_decisions(self, job_id, decisions):
        self._ensure()
        with self.jobs.db() as db:
            for index, item in enumerate(decisions):
                candidate = item.get('candidate') or {}
                permission = item.get('write_permission') or {}
                raw_value = candidate.get('value') or ''
                value = '[redacted]' if contains_secret(raw_value) else scrub(raw_value)[:300]
                reason = scrub(item.get('reason') or '')[:300]
                rule = scrub(permission.get('rule') or '')[:120]
                safe_candidate = {**candidate, 'value': value}
                sources = json.dumps(sorted(scrub(ref) for ref in (candidate.get('source_refs') or [])),
                                     ensure_ascii=False)
                digest = hashlib.sha256(_canonical({'candidate': safe_candidate,
                                                    'decision': item.get('decision'),
                                                    'permission': permission}).encode()).hexdigest()
                db.execute('INSERT OR REPLACE INTO reflection_candidates VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (self.jobs.scope, job_id, index, item.get('decision'), reason,
                            rule, permission.get('rule_version'),
                            scrub(candidate.get('layer') or '')[:40],
                            scrub(candidate.get('subject') or '')[:120],
                            scrub(candidate.get('predicate') or '')[:120],
                            value, scrub(candidate.get('evidence_type') or '')[:40], sources,
                            digest, now()))

    def candidates(self, job_id):
        self._ensure()
        with self.jobs.db() as db:
            return [dict(row) for row in db.execute(
                'SELECT * FROM reflection_candidates WHERE scope=? AND job=? ORDER BY idx',
                (self.jobs.scope, job_id))]

    def _result_counts(self, *, model_candidates, candidates, extraction_rejected,
                       writer_rejected=0, new_writes=0, noop=0, model_empty=False):
        """One explicit counter contract for shadow/apply jobs.

        ``candidates`` are validator-accepted decisions; ``extraction_rejected``
        are validator rejections; ``writer_rejected`` are writer-level
        rejections; ``new_writes`` and ``noop`` separate a new assertion from an
        idempotent receipt replay.  ``applied`` is kept as the new-write alias so
        older readers do not mistake a noop for a new fact.
        """
        return {'model_candidates': model_candidates, 'candidates': candidates,
                'extraction_rejected': extraction_rejected,
                'writer_rejected': writer_rejected, 'new_writes': new_writes,
                'noop': noop, 'applied': new_writes, 'model_empty': bool(model_empty)}

    def tick(self, *, active_task=None):
        settings = self._settings()
        if not settings.enabled:
            return {'status': 'disabled', 'mode': settings.mode}
        if self._active(active_task):
            return {'status': 'busy', 'active_task': self._active(active_task)}
        request = self.inflight.reserve(settings.value['timeout_seconds'],
                                        settings.value['inflight_limit'])
        if request is None:
            return {'status': 'inflight_limit'}
        try:
            job = self.jobs.claim('reflection', lease_seconds=settings.value['lease_seconds'])
        except Exception:
            self.inflight.release(request)
            raise
        if job is None:
            self.inflight.release(request)
            return {'status': 'idle'}
        self.inflight.attach(request, job['id'])
        started = time.perf_counter()
        usage = {'known': False, 'model_calls': 0}
        model = None
        try:
            extraction = self.extractor.extract(
                job, max_candidates=settings.value['max_candidates'],
                timeout_seconds=settings.value['timeout_seconds'],
                reasoning_effort=settings.value['reasoning_effort'])
            usage = extraction.get('usage') or usage
            model = extraction.get('model')
            timed_out = extraction.get('status') == 'error' and 'timeout' in str(extraction.get('reason'))
            self.inflight.finish(request, 'unknown' if timed_out else 'finished',
                                 extraction.get('reason'))
            if extraction.get('status') in ('error', 'suppressed'):
                state = 'suppressed' if extraction['status'] == 'suppressed' else 'error'
                counts = self._result_counts(model_candidates=0, candidates=0, extraction_rejected=0)
                self.writer.finish(job['id'], job['claim_token'], state=state,
                                   result={**counts, 'reason': extraction.get('reason')})
                return {'status': state, 'job': job['id'], 'reason': extraction.get('reason'), **counts}
            decisions = extraction.get('candidates') or []
            extraction_rejected = extraction.get('rejected') or []
            model_empty = extraction.get('status') == 'empty'
            counts = self._result_counts(
                model_candidates=len(decisions) + len(extraction_rejected),
                candidates=len(decisions), extraction_rejected=len(extraction_rejected),
                model_empty=model_empty)
            self._persist_decisions(job['id'], decisions + extraction_rejected)
            if self._active(active_task) or not self._settings().enabled:
                self.writer.finish(job['id'], job['claim_token'], state='yielded',
                                   result={**counts, 'reason': 'main_task_or_switch'})
                return {'status': 'yielded', 'job': job['id'], **counts}
            if self._settings().mode == 'shadow':
                self.writer.finish(job['id'], job['claim_token'], state='shadowed',
                                   result={'shadow': True, **counts})
                return {'status': 'shadowed', 'job': job['id'], **counts}
            if not decisions:
                reason = ('all_candidates_rejected' if extraction_rejected
                          else ('model_empty' if model_empty else 'no_candidates'))
                self.writer.finish(job['id'], job['claim_token'], state='rejected',
                                   result={**counts, 'reason': reason})
                return {'status': 'rejected', 'job': job['id'], 'reason': reason, **counts}
            writer_rejected = new_writes = noop = 0
            for item in decisions:
                current = self._settings()
                if self._active(active_task) or not current.enabled or current.mode != 'apply':
                    stopped = self._result_counts(
                        model_candidates=len(decisions) + len(extraction_rejected),
                        candidates=len(decisions), extraction_rejected=len(extraction_rejected),
                        writer_rejected=writer_rejected, new_writes=new_writes, noop=noop,
                        model_empty=model_empty)
                    self.writer.finish(job['id'], job['claim_token'], state='yielded',
                                       result={**stopped, 'reason': 'stopped_between_candidates',
                                               'mode': current.mode})
                    return {'status': 'yielded', 'job': job['id'], **stopped}
                candidate = dict(item['candidate'])
                candidate['write_permission'] = item['write_permission']
                try:
                    write = self.writer.apply(job['id'], job['claim_token'], candidate)
                    if (write or {}).get('state') == 'applied_noop':
                        noop += 1
                    else:
                        new_writes += 1
                except Suppressed:
                    counts = self._result_counts(
                        model_candidates=len(decisions) + len(extraction_rejected),
                        candidates=len(decisions), extraction_rejected=len(extraction_rejected),
                        writer_rejected=writer_rejected, new_writes=new_writes, noop=noop,
                        model_empty=model_empty)
                    self.writer.finish(job['id'], job['claim_token'], state='suppressed',
                                       result={**counts, 'reason': 'suppressed'})
                    return {'status': 'suppressed', 'job': job['id'], **counts}
                except HashConflict:
                    # The writer owns the conflict terminal state. Older/foreign
                    # writers may only raise; converge then without a double finish.
                    counts = self._result_counts(
                        model_candidates=len(decisions) + len(extraction_rejected),
                        candidates=len(decisions), extraction_rejected=len(extraction_rejected),
                        writer_rejected=writer_rejected, new_writes=new_writes, noop=noop,
                        model_empty=model_empty)
                    if self.jobs.job(job['id'])['state'] not in {'conflict', 'error', 'unknown'}:
                        try:
                            self.writer.finish(job['id'], job['claim_token'], state='conflict',
                                               result={**counts, 'reason': 'hash_conflict'})
                        except Exception:
                            pass
                    return {'status': 'conflict', 'job': job['id'], **counts}
                except Cancelled:
                    counts = self._result_counts(
                        model_candidates=len(decisions) + len(extraction_rejected),
                        candidates=len(decisions), extraction_rejected=len(extraction_rejected),
                        writer_rejected=writer_rejected, new_writes=new_writes, noop=noop,
                        model_empty=model_empty)
                    self.writer.finish(job['id'], job['claim_token'], state='cancelled',
                                       result={**counts, 'reason': 'cancelled'})
                    return {'status': 'cancelled', 'job': job['id'], **counts}
                except Fenced:
                    return {'status': 'fenced', 'job': job['id']}
                except Rejected:
                    writer_rejected += 1
            counts = self._result_counts(
                model_candidates=len(decisions) + len(extraction_rejected),
                candidates=len(decisions), extraction_rejected=len(extraction_rejected),
                writer_rejected=writer_rejected, new_writes=new_writes, noop=noop,
                model_empty=model_empty)
            if new_writes == 0 and noop == 0:
                self.writer.finish(job['id'], job['claim_token'], state='rejected',
                                   result={**counts, 'reason': 'all_writes_rejected'})
                return {'status': 'rejected', 'job': job['id'],
                        'reason': 'all_writes_rejected', **counts}
            self.writer.finish(job['id'], job['claim_token'], state='applied',
                               result=counts)
            return {'status': 'applied', 'job': job['id'], **counts}
        except Exception as error:  # noqa: BLE001 - unknown result is not error
            try:
                self.writer.finish(job['id'], job['claim_token'], state='unknown',
                                   result={'reason': type(error).__name__ + ': ' + str(error)[:160]})
            except Exception:
                pass
            return {'status': 'unknown', 'job': job['id'],
                    'reason': type(error).__name__ + ': ' + str(error)[:160]}
        finally:
            try:
                if any(row['id'] == request and row['state'] == 'running' for row in self.inflight.rows()):
                    self.inflight.finish(request, 'unknown', 'scheduler_exception')
            except Exception:
                pass
            try:
                self.meter.record(job['id'], usage, time.perf_counter() - started, model=model)
            except Exception as error:  # noqa: BLE001 - metering must not overwrite the result
                try:
                    with self.jobs.db() as db:
                        db.execute('INSERT INTO job_events VALUES(?,?,?,?,?,?)',
                                   ('jev-' + uuid.uuid4().hex[:12], self.jobs.scope, job['id'],
                                    'meter_error', json.dumps({'reason': str(error)[:160]}), now()))
                except Exception:
                    pass
