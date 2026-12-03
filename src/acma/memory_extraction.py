"""M5 B2: bounded extraction, deterministic templates and safe evidence packing."""
import hashlib
import json
import re
import threading

from .memory_reflection import receipt_ok

MAX_CANDIDATES = 3
MAX_VALUE = 300
RULE_VERSION = 1
SYSTEM_PROMPT = """你是 ACMA 的记忆反思提取器。只读给定证据，输出严格 JSON，不要调用工具、不要执行命令、不要写文件。

输出格式：{"candidates":[{"layer":"semantic","subject":"ent-...","predicate":"...","value":"...","evidence_type":"explicit|observation|third_party|inference","source_refs":["event:1","message:id"],"evidence_field":"text","evidence_quote":"...","change_kind":"new|confirm|change|correct","target_assertion_id":"...","observed_at":"ISO时间","valid_from":"ISO时间","reason":"..."}]}；最多 3 条，无可靠证据返回空数组。

规则：
1. source_refs 只能使用证据包里出现的 event seq 或 message id。message 引用必须严格写成 `message:<id>`，其中 `<id>` 必须逐字复制证据包 `messages[].id`；不得追加 `(user)`、`(assistant)`、角色名、括号或其他后缀。消息角色由证据包的 `role` 字段表达。
2. 来源存在、引文出现不等于语义成立；自由文本推断只能给 inference（保持待确认）。
3. 用户明确声明可给 explicit；工具观察给 observation，且只限已确认成功的回执；第三方文本给 third_party。
4. 窗口标题、PID、IP、坐标、element token、临时路径不得写成永久事实。
5. 用户说“不要记住/不要保存/忘记”的内容不得作为候选。
6. subject 必须是证据中 entities 列表里的既有实体 ID；无法确定主体就不要输出。
7. 不要输出解释、Markdown 或代码块，只输出 JSON 对象。"""

SECRET_KEYS = {'password', 'passwd', 'secret', 'api_key', 'apikey', 'authorization', 'cookie',
               'set-cookie', 'token', 'access_token', 'refresh_token', 'private_key'}
IMAGE_KEYS = {'image', 'image_b64', 'screenshot', 'screenshot_b64', 'attachment_b64', 'data_url', 'b64'}
SECRET_PATTERNS = (re.compile(r'\bsk-[A-Za-z0-9_-]{8,}'), re.compile(r'\bBearer\s+[A-Za-z0-9._-]{8,}', re.I),
                   re.compile(r'\b(?:password|passwd|token|cookie)\s*[:=]\s*\S+', re.I))
BASE64_RE = re.compile(r'^(?:[A-Za-z0-9+/]{80,}={0,2}|data:[^,]+,.+)$')
TRANSIENT_PATTERNS = (
    re.compile(r'\bpid\s*[:=]?\s*\d+', re.I),
    re.compile(r'\bwindow[_ ]?id\s*[:=]?\s*\d+', re.I),
    re.compile(r'\belement[_ ]?token\b', re.I),
    re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}\b'),
    re.compile(r'\bx\s*[:=]\s*-?\d+(?:\.\d+)?\s*,?\s*y\s*[:=]', re.I),
    re.compile(r'\b[A-Za-z]:\\'),
)
def transient(value):
    return isinstance(value, str) and any(pattern.search(value) for pattern in TRANSIENT_PATTERNS)
TEMPLATES = {
    'default_language': [r'^我的?默认(?:汇报)?语言是(?P<value>[^。！？\n]{1,20})[。！]?$',
                         r'^我默认(?:使用|用)(?P<value>[^。！？\n]{1,20})[。！]?$'],
    'commute_mode': [r'^我(?:通常|一般|平时)?(?:坐|乘|通勤方式(?:是)?)(?P<value>[^。！？\n]{1,20})[。！]?$'],
    'display_name': [r'^我(?:的名字|叫)(?P<value>[^。！？\n]{1,20})[。！]?$',
                     r'^我的名字是(?P<value>[^。！？\n]{1,20})[。！]?$'],
}
CONFIRM_RE = re.compile(r'^确认[:：]\s*我的?默认语言是(?P<value>[^。！？\n]{1,50})[。！]?$')
CORRECT_RE = re.compile(r'^更正[:：]\s*我的?默认语言(?:是|为)(?P<value>[^。！？\n]{1,50})[。！]?$')
CHANGE_RE = re.compile(r'^我现在的?默认语言是(?P<value>[^。！？\n]{1,50})[。！]?$')
NEGATION_MARKERS = ('不是', '并非', '没有', '吗', '？', '如果', '假如', '要是', '据说', '他说', '她说', '引用', '转述')


def _sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _clip(text, limit=800):
    text = '' if text is None else str(text)
    return text if len(text) <= limit else text[:limit] + '…'


def scrub(value, *, depth=0):
    """Remove credentials and binary payloads before anything leaves the process."""
    if depth > 6:
        return '[depth-limited]'
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in SECRET_KEYS or lowered.endswith('_key') or lowered.endswith('_secret'):
                out[key] = '[hidden]'
            elif lowered in IMAGE_KEYS or lowered.endswith('_b64') or 'screenshot' in lowered:
                out[key] = '[image omitted]'
            else:
                out[key] = scrub(item, depth=depth + 1)
        return out
    if isinstance(value, list):
        return [scrub(item, depth=depth + 1) for item in value]
    if isinstance(value, str):
        if BASE64_RE.match(value):
            return '[binary omitted]'
        text = value
        for pattern in SECRET_PATTERNS:
            text = pattern.sub('[secret omitted]', text)
        return text
    return value


def contains_secret(value):
    if isinstance(value, str):
        return bool(BASE64_RE.match(value)) or any(pattern.search(value) for pattern in SECRET_PATTERNS)
    return False


def parse_candidates(raw, *, max_candidates=MAX_CANDIDATES):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('empty_response')
    text = raw.strip()
    if text.startswith('```'):
        text = re.sub(r'^```[a-zA-Z]*\s*|\s*```$', '', text)
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError('invalid_json: ' + str(error)[:80])
    if not isinstance(value, dict) or not isinstance(value.get('candidates'), list):
        raise ValueError('missing_candidates')
    if len(value['candidates']) > max_candidates:
        raise ValueError('too_many_candidates')
    allowed = {'layer', 'subject', 'predicate', 'value', 'evidence_type', 'source_refs',
               'evidence_field', 'evidence_quote', 'change_kind', 'target_assertion_id',
               'observed_at', 'valid_from', 'reason'}
    candidates = []
    for item in value['candidates']:
        if not isinstance(item, dict):
            raise ValueError('candidate_not_object')
        extra = set(item) - allowed
        if extra:
            raise ValueError('unknown_fields: ' + ','.join(sorted(extra)))
        candidates.append(item)
    return candidates


class SnapshotMismatch(Exception):
    pass


class EvidenceBudgetExceeded(Exception):
    pass


class EvidencePack:
    def __init__(self, history, semantic, *, max_total=8000, max_event=800, max_aliases=10):
        self.history = history
        self.semantic = semantic
        self.max_total = max_total
        self.max_event = max_event
        self.max_aliases = max_aliases
        self.scope = semantic.scope

    def _verify_event(self, job, entry):
        with self.history.db() as db:
            row = db.execute('SELECT task_id,seq,kind,data FROM events WHERE seq=?', (entry['seq'],)).fetchone()
        if row is None or row['task_id'] != job['task_id'] or row['kind'] != entry['kind'] \
                or _sha(row['data']) != entry['hash']:
            raise SnapshotMismatch('event_content_changed:%s' % entry['seq'])
        if json.loads(row['data']).get('run_id') not in (job['run_id'], None):
            raise SnapshotMismatch('event_run_mismatch:%s' % entry['seq'])
        return row

    def _verify_message(self, job, entry):
        with self.history.db() as db:
            row = db.execute('SELECT id,task_id,role,text FROM messages WHERE id=?', (entry['id'],)).fetchone()
        if row is None or row['task_id'] != job['task_id'] or row['role'] != entry['role'] \
                or _sha(row['text'] or '') != entry['text_hash']:
            raise SnapshotMismatch('message_content_changed:%s' % entry['id'])
        return row

    def forget_requested(self, job):
        for entry in job['message_snapshot']:
            row = self._verify_message(job, entry)
            if any(marker in (row['text'] or '') for marker in ('不要记住', '不要保存', '忘记这条')):
                return True
        return False

    def build(self, job):
        if job['generation'] != self.history.conversation_id:
            raise SnapshotMismatch('stale_generation')
        entities = []
        with self.semantic.db() as db:
            for row in db.execute("SELECT id,type,name FROM entities WHERE scope=? AND status='active' "
                                  'ORDER BY name LIMIT 50', (self.scope,)):
                aliases = [item[0] for item in db.execute(
                    'SELECT text FROM aliases WHERE scope=? AND entity_id=? ORDER BY text LIMIT ?',
                    (self.scope, row['id'], self.max_aliases))]
                entities.append(scrub({'id': row['id'], 'type': row['type'], 'name': row['name'],
                                       'aliases': aliases}))
        pack = {'task_id': job['task_id'], 'run_id': job['run_id'], 'generation': job['generation'],
                'terminal_seq': job['terminal_seq'], 'entities': entities, 'events': [], 'messages': [],
                'truncated': False, 'included_events': [], 'included_messages': [],
                'omitted_events': [], 'omitted_messages': [], 'omitted_entities': []}

        def size():
            return len(json.dumps(pack, ensure_ascii=False))

        while pack['entities'] and size() > self.max_total:
            dropped = pack['entities'].pop()
            pack['omitted_entities'].append(dropped['id'])
            pack['truncated'] = True

        for entry in job['event_snapshot']:
            row = self._verify_event(job, entry)
            data = json.loads(row['data'])
            body = {'seq': row['seq'], 'kind': row['kind'], 'content_hash': entry['hash'],
                    'run_id': data.get('run_id')}
            if row['kind'] == 'native_tool_result':
                body['tool'] = data.get('tool')
                body['result'] = scrub(data.get('result'))
            elif row['kind'] in ('event_received', 'user_supplement'):
                body['text'] = scrub(data.get('text'))
            else:
                body['fields'] = scrub({k: data.get(k) for k in ('text', 'summary', 'value')
                                        if data.get(k) is not None})
            encoded = json.dumps(body, ensure_ascii=False)
            if len(encoded) > self.max_event:
                pack['omitted_events'].append(row['seq'])
                pack['truncated'] = True
                continue
            pack['events'].append(body)
            pack['included_events'].append(row['seq'])
            if size() > self.max_total:
                pack['events'].pop(); pack['included_events'].pop()
                pack['omitted_events'].append(row['seq'])
                pack['truncated'] = True
        for entry in job['message_snapshot']:
            row = self._verify_message(job, entry)
            body = {'id': row['id'], 'role': row['role'], 'text': _clip(scrub(row['text'])),
                    'source_event_seq': entry.get('source_event_seq'), 'content_hash': entry['text_hash']}
            if len(json.dumps(body, ensure_ascii=False)) > self.max_event:
                pack['omitted_messages'].append(row['id'])
                pack['truncated'] = True
                continue
            pack['messages'].append(body)
            pack['included_messages'].append(row['id'])
            if size() > self.max_total:
                pack['messages'].pop(); pack['included_messages'].pop()
                pack['omitted_messages'].append(row['id'])
                pack['truncated'] = True
        while size() > self.max_total:
            if pack['events']:
                removed = pack['events'].pop(); pack['included_events'].remove(removed['seq'])
                pack['omitted_events'].append(removed['seq'])
            elif pack['messages']:
                removed = pack['messages'].pop(); pack['included_messages'].remove(removed['id'])
                pack['omitted_messages'].append(removed['id'])
            elif pack['omitted_events']:
                pack['omitted_events'].pop()
            elif pack['omitted_messages']:
                pack['omitted_messages'].pop()
            elif pack['omitted_entities']:
                pack['omitted_entities'].pop()
            else:
                raise EvidenceBudgetExceeded('budget_too_small_for_metadata')
            pack['truncated'] = True
        if size() > self.max_total:
            raise EvidenceBudgetExceeded('budget_exceeded')
        return pack


def resolve_subject(semantic, text, entities):
    """Resolve the subject from the sentence; ambiguity is never guessed."""
    text = text or ''
    found = set()
    for entity in entities:
        names = [entity['name']] + list(entity.get('aliases') or [])
        if any(name and name in text for name in names):
            found.add(entity['id'])
    if '我' in text:
        persons = [entity['id'] for entity in entities if entity['type'] == 'person']
        if len(persons) != 1:
            return None, 'ambiguous_self_entity'
        found.add(persons[0])
    if len(found) != 1:
        return None, 'ambiguous_or_unknown_subject'
    return next(iter(found)), None


class CandidateValidator:
    def __init__(self, history, semantic, *, admin=None):
        self.history = history
        self.semantic = semantic
        self.admin = admin

    def _message(self, identifier):
        with self.history.db() as db:
            return db.execute('SELECT id,role,text FROM messages WHERE id=?', (identifier,)).fetchone()

    def _event(self, seq):
        with self.history.db() as db:
            return db.execute('SELECT seq,task_id,kind,data FROM events WHERE seq=?', (seq,)).fetchone()

    def _entities(self):
        with self.semantic.db() as db:
            rows = db.execute("SELECT id,type,name FROM entities WHERE scope=? AND status='active'",
                              (self.semantic.scope,)).fetchall()
            values = []
            for row in rows:
                aliases = [item[0] for item in db.execute(
                    'SELECT text FROM aliases WHERE scope=? AND entity_id=?', (self.semantic.scope, row['id']))]
                values.append({'id': row['id'], 'type': row['type'], 'name': row['name'], 'aliases': aliases})
        return values

    def _permission(self, decision, rule, max_state):
        return {'max_state': max_state, 'rule': rule, 'rule_version': RULE_VERSION, 'decision': decision}

    def validate(self, job, candidate, *, pack=None):
        if candidate.get('layer', 'semantic') != 'semantic':
            return self._reject(candidate, 'unsupported_layer')
        refs = candidate.get('source_refs')
        if not isinstance(refs, list) or not 1 <= len(refs) <= 20:
            return self._reject(candidate, 'invalid_source_refs')
        snapshot_events = {int(item['seq']): item for item in job['event_snapshot']}
        snapshot_messages = {item['id']: item for item in job['message_snapshot']}
        evidence_type = candidate.get('evidence_type')
        if evidence_type not in {'explicit', 'observation', 'third_party', 'inference'}:
            return self._reject(candidate, 'unknown_evidence_type')
        value = candidate.get('value')
        if not isinstance(value, str) or not value or len(value) > MAX_VALUE:
            return self._reject(candidate, 'invalid_value')
        if (contains_secret(value) or contains_secret(candidate.get('evidence_quote'))
                or transient(value) or transient(candidate.get('evidence_quote'))):
            return self._reject(candidate, 'transient_or_sensitive_value')
        try:
            self.semantic.entity(candidate.get('subject'))
        except KeyError:
            return self._reject(candidate, 'unknown_entity')
        parsed = []
        normalized_refs = []
        for ref in refs:
            if not isinstance(ref, str) or ':' not in ref:
                return self._reject(candidate, 'invalid_source')
            prefix, _, ident = ref.partition(':')
            if prefix == 'event':
                if not ident.isdigit() or int(ident) not in snapshot_events:
                    return self._reject(candidate, 'source_outside_snapshot')
                parsed.append(('event', int(ident)))
                normalized_refs.append('event:' + str(int(ident)))
            elif prefix == 'message':
                # Some models append the role as a suffix (message:<id>(user)).
                # Accept it only when the suffix exactly matches the frozen role,
                # then normalise to the exact snapshot id used by the writer.
                base, role_hint = ident, None
                if ident.endswith(')') and '(' in ident:
                    base, _, hint = ident[:-1].partition('(')
                    role_hint = hint
                snapshot = snapshot_messages.get(base)
                if snapshot is None:
                    return self._reject(candidate, 'message_outside_snapshot')
                if role_hint is not None and role_hint != snapshot.get('role'):
                    return self._reject(candidate, 'message_role_mismatch')
                parsed.append(('message', base))
                normalized_refs.append('message:' + base)
            else:
                return self._reject(candidate, 'unsupported_source')
        candidate = {**candidate, 'source_refs': sorted(set(normalized_refs))}
        if pack is not None:
            for prefix, ident in parsed:
                omitted = pack['omitted_events'] if prefix == 'event' else pack['omitted_messages']
                included = pack['included_events'] if prefix == 'event' else pack['included_messages']
                if ident not in included or ident in omitted:
                    return self._reject(candidate, 'evidence_body_omitted')
        messages = [self._message(ident) for prefix, ident in parsed if prefix == 'message']
        for row in messages:
            if row is None:
                return self._reject(candidate, 'message_missing')
            if any(marker in (row['text'] or '') for marker in ('不要记住', '不要保存', '忘记这条')):
                return self._reject(candidate, 'user_requested_forget')
        quote = candidate.get('evidence_quote')
        field = candidate.get('evidence_field')
        if field not in (None, 'text', 'message.text'):
            return self._reject(candidate, 'unsupported_evidence_field')
        if evidence_type == 'explicit':
            if not messages or any(row['role'] != 'user' for row in messages):
                return self._reject(candidate, 'explicit_requires_user_message')
            raw_text = (messages[0]['text'] or '').strip()
            if not quote or quote.strip() != raw_text:
                return self._reject(candidate, 'quote_must_equal_full_message')
            if any(marker in raw_text for marker in NEGATION_MARKERS):
                return self._reject(candidate, 'negation_question_or_third_party')
            subject, reason = resolve_subject(self.semantic, raw_text, self._entities())
            if reason:
                return self._reject(candidate, reason)
            if candidate.get('subject') != subject:
                return self._reject(candidate, 'subject_does_not_match_sentence')
            change = candidate.get('change_kind', 'new')
            if change == 'new':
                patterns = TEMPLATES.get(candidate.get('predicate'))
                if not patterns:
                    return {'candidate': candidate, 'decision': 'pending',
                            'reason': 'free_text_requires_confirmation',
                            'write_permission': self._permission('pending', 'candidate_only', 'pending')}
                for pattern in patterns:
                    match = re.fullmatch(pattern, raw_text)
                    if match and match.group('value').strip() == value:
                        return {'candidate': candidate, 'decision': 'apply',
                                'reason': 'template_matched:' + candidate['predicate'],
                                'write_permission': self._permission('apply', 'template:' + candidate['predicate'],
                                                                     'valid')}
                return {'candidate': candidate, 'decision': 'pending',
                        'reason': 'template_not_matched',
                        'write_permission': self._permission('pending', 'candidate_only', 'pending')}
            pattern = {'confirm': CONFIRM_RE, 'correct': CORRECT_RE, 'change': CHANGE_RE}.get(change)
            if pattern is None:
                return self._reject(candidate, 'unknown_change_kind')
            match = pattern.fullmatch(raw_text)
            if not match or match.group('value').strip() != value:
                return self._reject(candidate, 'explicit_change_requires_declared_phrase')
            return {'candidate': candidate, 'decision': 'apply',
                    'reason': 'declared_change:' + change,
                    'write_permission': self._permission('apply', 'change:' + change, 'valid')}
        if evidence_type == 'observation':
            for prefix, ident in parsed:
                if prefix != 'event':
                    return self._reject(candidate, 'observation_requires_event')
                row = self._event(ident)
                if row is None or row['kind'] != 'native_tool_result':
                    return self._reject(candidate, 'observation_requires_tool_result')
                data = json.loads(row['data'])
                if not receipt_ok(data.get('result') or {}, data.get('tool')):
                    return self._reject(candidate, 'observation_not_confirmed')
            return {'candidate': candidate, 'decision': 'pending',
                    'reason': 'observation_requires_confirmation',
                    'write_permission': self._permission('pending', 'observation_candidate', 'pending')}
        return {'candidate': candidate, 'decision': 'pending',
                'reason': evidence_type + '_never_auto_confirmed',
                'write_permission': self._permission('pending', 'candidate_only', 'pending')}

    @staticmethod
    def _reject(candidate, reason):
        return {'candidate': candidate, 'decision': 'rejected', 'reason': reason,
                'write_permission': {'max_state': 'none', 'rule': 'candidate_only',
                                     'rule_version': RULE_VERSION, 'decision': 'rejected'}}


class ReflectionExtractor:
    def __init__(self, invoke, *, history, semantic, admin=None, max_candidates=MAX_CANDIDATES,
                 timeout_seconds=90):
        if not callable(invoke):
            raise ValueError('invoke 必须可调用')
        self.invoke = invoke
        self.history = history
        self.semantic = semantic
        self.admin = admin
        self.max_candidates = max_candidates
        self.timeout_seconds = timeout_seconds
        self.pack = EvidencePack(history, semantic)
        self.validator = CandidateValidator(history, semantic, admin=admin)

    def _call(self, messages, timeout, max_candidates, reasoning_effort):
        result = {}

        def runner():
            try:
                result['value'] = self.invoke(messages, timeout_seconds=timeout,
                                              max_candidates=max_candidates,
                                              reasoning_effort=reasoning_effort)
            except BaseException as error:  # noqa: BLE001 - forwarded to caller
                result['error'] = error
        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            return None, 'timeout_unknown'
        if 'error' in result:
            error = result['error']
            if isinstance(error, TimeoutError):
                return None, 'timeout'
            return None, type(error).__name__ + ': ' + str(error)[:120]
        return result.get('value'), None

    def extract(self, job, *, max_candidates=None, timeout_seconds=None, reasoning_effort=None):
        max_candidates = max_candidates or self.max_candidates
        timeout = timeout_seconds or self.timeout_seconds
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            return {'status': 'error', 'reason': 'invalid_timeout', 'candidates': [], 'rejected': [],
                    'usage': {'known': False, 'model_calls': 0}}
        if job['generation'] != self.history.conversation_id:
            return {'status': 'error', 'reason': 'stale_generation', 'candidates': [], 'rejected': [],
                    'usage': {'known': False, 'model_calls': 0}}
        try:
            if self.pack.forget_requested(job):
                return {'status': 'suppressed', 'reason': 'user_requested_forget', 'candidates': [],
                        'rejected': [], 'usage': {'known': True, 'model_calls': 0}}
            pack = self.pack.build(job)
        except SnapshotMismatch as error:
            return {'status': 'error', 'reason': str(error), 'candidates': [], 'rejected': [],
                    'usage': {'known': False, 'model_calls': 0}}
        except EvidenceBudgetExceeded as error:
            return {'status': 'error', 'reason': str(error), 'candidates': [], 'rejected': [],
                    'usage': {'known': False, 'model_calls': 0}}
        messages = [{'role': 'system', 'content': SYSTEM_PROMPT},
                    {'role': 'user', 'content': json.dumps(pack, ensure_ascii=False)}]
        value, error = self._call(messages, timeout, max_candidates, reasoning_effort)
        if error:
            calls = 0 if 'AdapterConfigError' in error else 1
            return {'status': 'error', 'reason': error, 'candidates': [], 'rejected': [],
                    'usage': {'known': False, 'model_calls': calls}}
        text = value
        usage = {'known': False, 'model_calls': 1}
        model = None
        if isinstance(value, dict):
            text = value.get('text')
            tokens_present = (value.get('input_tokens') is not None
                              and value.get('output_tokens') is not None)
            usage = {'known': bool(value.get('usage_known', True)) and tokens_present,
                     'model_calls': int(value.get('model_calls', 1)),
                     'input_tokens': value.get('input_tokens'),
                     'output_tokens': value.get('output_tokens'),
                     'cache_hit_tokens': value.get('cache_hit_tokens')}
            model = value.get('model')
        try:
            parsed = parse_candidates(text, max_candidates=max_candidates)
        except ValueError as parse_error:
            return {'status': 'error', 'reason': str(parse_error)[:160], 'raw_hash': _sha(text or ''),
                    'candidates': [], 'rejected': [], 'usage': usage, 'model': model}
        results = [self.validator.validate(job, candidate, pack=pack) for candidate in parsed]
        return {'status': 'ready' if results else 'empty',
                'candidates': [item for item in results if item['decision'] != 'rejected'],
                'rejected': [item for item in results if item['decision'] == 'rejected'],
                'raw_hash': _sha(text or ''), 'pack_chars': len(messages[1]['content']),
                'usage': usage, 'model': model, 'truncated': pack['truncated']}
