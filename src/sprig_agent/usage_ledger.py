"""Bounded numeric session usage. A start marker is uncertainty, never a receipt."""
import copy
import hashlib
import json
import math
import re
import threading
import uuid

from .metrics import (FAILURE_CODES, FINISH_REASONS, MAX_RECORDS, MAX_TOKENS, TOKEN_FIELDS,
                      TRANSPORT_FAILURE_CODES, Measurements)
from .transport import TRANSPORT_PHASES
from .usage_limits import MAX_PARALLEL_REQUESTS, check_limits

LIMIT = 2**53 - 1
COUNT_KEYS = {'attempts', 'not_attempted', 'outcomes', 'failures', 'request_bytes', 'response_bytes',
              'elapsed_ms', 'tokens', 'known'}
RECORD_KEYS = {'attempted', 'streamed', 'outcome', 'http_status', 'request_bytes', 'response_bytes',
               'elapsed_ms', 'first_text_ms', 'usage', 'finish_reason', 'error_code'}
STATE_KEYS = {'version', 'id', 'revision', 'sequence', 'coverage_gap', 'counts', 'uncertain',
              'pending', 'recent', 'inherited'}


class UsagePersistenceError(RuntimeError):
    """No next request or tool may follow an uncertain usage checkpoint."""


def integer(value, maximum=LIMIT):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError('invalid numeric usage counter')
    return value


def number(value):
    if type(value) not in (int, float) or not 0 <= value <= LIMIT or not math.isfinite(value):
        raise ValueError('invalid numeric usage duration')
    return value


def shape(value, keys):
    if not isinstance(value, dict) or len(value) != len(keys) or set(value) != keys:
        raise ValueError('invalid numeric usage fields')


def identity(value, size):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{' + str(size) + '}', value) is None:
        raise ValueError('invalid local usage identity')


def counts(value):
    shape(value, COUNT_KEYS)
    for key in ('attempts', 'not_attempted', 'request_bytes', 'response_bytes'):
        integer(value[key])
    number(value['elapsed_ms'])
    shape(value['outcomes'], {'success', 'error', 'cancelled'})
    for item in value['outcomes'].values():
        integer(item)
    if sum(value['outcomes'].values()) != value['attempts']:
        raise ValueError('inconsistent usage outcomes')
    if not isinstance(value['failures'], dict) or len(value['failures']) > len(FAILURE_CODES):
        raise ValueError('invalid usage failures')
    if not set(value['failures']) <= FAILURE_CODES:
        raise ValueError('invalid usage failure code')
    for item in value['failures'].values():
        integer(item)
    if sum(value['failures'].values()) > value['attempts'] + value['not_attempted']:
        raise ValueError('inconsistent usage failures')
    for key in ('tokens', 'known'):
        shape(value[key], set(TOKEN_FIELDS))
        for item in value[key].values():
            integer(item)
    for key in TOKEN_FIELDS:
        if value['known'][key] > value['attempts'] or value['tokens'][key] > value['known'][key] * MAX_TOKENS:
            raise ValueError('inconsistent reported token usage')


def record(value):
    has_phase = isinstance(value, dict) and 'phase' in value
    shape(value, RECORD_KEYS | {'phase'} if has_phase else RECORD_KEYS)
    for key in ('attempted', 'streamed'):
        if type(value[key]) is not bool:
            raise ValueError('invalid usage flag')
    if value['outcome'] not in ('success', 'error', 'cancelled'):
        raise ValueError('invalid usage outcome')
    if value['http_status'] is not None and (type(value['http_status']) is not int or not 100 <= value['http_status'] <= 599):
        raise ValueError('invalid usage HTTP status')
    for key in ('request_bytes', 'response_bytes'):
        integer(value[key])
    for key in ('elapsed_ms', 'first_text_ms'):
        if value[key] is not None:
            number(value[key])
    if value['first_text_ms'] is not None and (value['elapsed_ms'] is None or value['first_text_ms'] > value['elapsed_ms']):
        raise ValueError('invalid usage first-text duration')
    if value['usage'] is not None:
        shape(value['usage'], set(TOKEN_FIELDS))
        from .metrics import token_usage
        if token_usage(value['usage']) != value['usage']:
            raise ValueError('invalid reported usage')
    if value['finish_reason'] is not None and value['finish_reason'] not in (*FINISH_REASONS, 'other'):
        raise ValueError('invalid usage finish reason')
    if value['error_code'] is not None and (not isinstance(value['error_code'], str) or value['error_code'] not in FAILURE_CODES):
        raise ValueError('invalid usage failure code')
    if has_phase:
        phase = value['phase']
        attempted = phase != 'retry_wait'
        if (not isinstance(phase, str) or phase not in TRANSPORT_PHASES or value['outcome'] != 'error'
                or value['error_code'] not in TRANSPORT_FAILURE_CODES or value['attempted'] != attempted):
            raise ValueError('invalid usage transport phase')
    if value['attempted'] != (value['elapsed_ms'] is not None):
        raise ValueError('inconsistent usage attempt')
    if not value['attempted'] and (value['http_status'] is not None or value['request_bytes'] or value['response_bytes']
                                   or value['usage'] is not None or value['first_text_ms'] is not None):
        raise ValueError('unattempted request contains delivery measurements')


def usage_state(value):
    if value is None:
        return None
    shape(value, STATE_KEYS)
    if type(value['version']) is not int or value['version'] not in (1, 2) or type(value['coverage_gap']) is not bool:
        raise ValueError('unsupported usage state')
    identity(value['id'], 32)
    integer(value['revision']); integer(value['sequence']); integer(value['uncertain'])
    counts(value['counts'])
    settled = value['counts']['attempts'] + value['counts']['not_attempted']
    pending = value['pending']
    # Only a checkpoint with several reserved, unsettled requests uses v2.
    # A normal or recovered ledger stays in the original v1 representation.
    if value['version'] == 2:
        if not isinstance(pending, list) or not 2 <= len(pending) <= MAX_PARALLEL_REQUESTS:
            raise ValueError('invalid pending group')
        starts = pending
    else:
        starts = [] if pending is None else [pending]
    last_settled = settled + value['uncertain']
    for offset, start in enumerate(starts, 1):
        shape(start, {'sequence', 'streamed', 'request_bytes'})
        if type(start['streamed']) is not bool or integer(start['sequence']) != last_settled + offset:
            raise ValueError('invalid pending usage')
        integer(start['request_bytes'])
    if last_settled + len(starts) != value['sequence']:
        raise ValueError('inconsistent usage sequence')
    if value['revision'] < value['sequence']:
        raise ValueError('invalid usage revision')
    recent = value['recent']
    if not isinstance(recent, list) or len(recent) > MAX_RECORDS:
        raise ValueError('usage recent limit exceeded')
    previous = 0
    for row in recent:
        shape(row, {'sequence', 'record'})
        sequence = integer(row['sequence'])
        if not previous < sequence <= last_settled:
            raise ValueError('invalid recent usage order')
        previous = sequence
        record(row['record'])
    if len(recent) > settled:
        raise ValueError('inconsistent recent usage count')
    inherited = value['inherited']
    if inherited is not None:
        shape(inherited, {'source_id', 'snapshot_sha256', 'counts', 'uncertain', 'coverage_gap'})
        identity(inherited['source_id'], 32); identity(inherited['snapshot_sha256'], 64)
        if inherited['source_id'] == value['id'] or type(inherited['coverage_gap']) is not bool:
            raise ValueError('invalid inherited usage')
        counts(inherited['counts']); integer(inherited['uncertain'])
    return copy.deepcopy(value)


def measurement_counts(measurements):
    return {key: copy.deepcopy(getattr(measurements, key)) for key in COUNT_KEYS}


def measurement_report(value, *, incomplete=False):
    measurements = Measurements()
    for key, item in value.items():
        setattr(measurements, key, copy.deepcopy(item))
    result = measurements.report()
    result.pop('recent'); result.pop('recent_limit'); result.pop('recent_dropped')
    result['scope'] = 'settled session requests only; copied ancestry is separate; not a bill'
    if incomplete:
        for field in result['usage'].values():
            field['complete_sum'] = None
    return result


class UsageLedger:
    def __init__(self, state=None, *, coverage_gap=False):
        self._lock = threading.RLock()
        self.blocked = False
        self._parallel = False
        self.value = usage_state(state) if state is not None else {
            'version': 1, 'id': uuid.uuid4().hex, 'revision': 0, 'sequence': 0,
            'coverage_gap': coverage_gap, 'counts': measurement_counts(Measurements()),
            'uncertain': 0, 'pending': None, 'recent': [], 'inherited': None}
        self.value = usage_state(self.value)
        if self.value['pending'] is not None:
            # A durable begin does not prove that HTTP was sent or completed.
            self.value['uncertain'] += len(self.value['pending']) if self.value['version'] == 2 else 1
            self.value['version'] = 1
            self.value['pending'] = None
            self.value['revision'] += 1
            usage_state(self.value)

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self.value)

    def _commit(self, candidate):
        self.value = usage_state(candidate)

    def begin(self, value, *, limits=None):
        self._begin([value], limits)

    def begin_group(self, values, *, limits=None):
        """Reserve every body before allowing any of the workers to send."""
        if not isinstance(values, list) or not 2 <= len(values) <= MAX_PARALLEL_REQUESTS:
            raise ValueError('invalid usage group size')
        self._begin(values, limits)

    def extend_group(self, values, *, limits=None):
        """Append newly ready turns to an active group, counting every outstanding start."""
        if not isinstance(values, list) or not 1 <= len(values) < MAX_PARALLEL_REQUESTS:
            raise ValueError('invalid usage extension size')
        self._begin(values, limits, extend=True)

    def _begin(self, values, limits, *, extend=False):
        for value in values:
            shape(value, {'streamed', 'request_bytes'})
            if type(value['streamed']) is not bool:
                raise ValueError('invalid usage start flag')
            integer(value['request_bytes'])
        with self._lock:
            pending = self.value['pending']
            if self.blocked or (pending is not None) != extend or (extend and not self._parallel):
                raise UsagePersistenceError('Usage receipt is uncertain; restore the saved session before another request.')
            previous = pending if isinstance(pending, list) else [pending] if pending else []
            if len(previous) + len(values) > MAX_PARALLEL_REQUESTS:
                raise ValueError('too many active usage reservations')
            if limits:
                check_limits(self.value, limits, sum(value['request_bytes'] for value in values), requests=len(values))
            candidate = self.snapshot()
            starts = previous + [{'sequence': candidate['sequence'] + offset, **value}
                                 for offset, value in enumerate(values, 1)]
            candidate['revision'] += len(values)
            candidate['sequence'] += len(values)
            candidate['version'] = 2 if len(starts) > 1 else 1
            candidate['pending'] = starts if len(starts) > 1 else starts[0]
            self._commit(candidate)
            self._parallel = len(starts) > 1

    def finish(self, value):
        self._finish([value], group=False)

    def finish_group(self, values):
        """Settle all remaining reservations at once in their reserved order."""
        if not isinstance(values, list) or not 2 <= len(values) <= MAX_PARALLEL_REQUESTS:
            raise ValueError('invalid usage group size')
        self._finish(values, group=True)

    def finish_ready(self, entries):
        """Settle completed positions of this group in one checkpoint, keeping other starts reserved."""
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_PARALLEL_REQUESTS:
            raise ValueError('invalid ready usage size')
        positions, values = zip(*entries, strict=True)
        if any(type(i) is not int or i < 0 for i in positions) or list(positions) != sorted(set(positions)):
            raise ValueError('invalid ready usage positions')
        self._finish(values, group=True, positions=positions)

    def _finish(self, values, *, group, positions=None):
        for value in values:
            record(value)
        with self._lock:
            candidate = self.snapshot()
            pending = candidate['pending']
            remaining = []
            if positions is not None:
                starts = pending if isinstance(pending, list) else [pending]
                if self.blocked or not self._parallel or positions[-1] >= len(starts):
                    raise ValueError('unexpected parallel usage receipt')
                remaining = [start for i, start in enumerate(starts) if i not in positions]
                pending = [starts[i] for i in positions]
            elif group != isinstance(pending, list) or group != self._parallel:
                raise ValueError('usage finish differs from its start')
            if pending is None:
                if values[0]['attempted']:
                    raise ValueError('settled usage has no start')
                candidate['sequence'] += 1
            else:
                for start, value in zip(pending if group else [pending], values, strict=True):
                    if (start['streamed'] != value['streamed']
                            or (value['attempted'] and start['request_bytes'] != value['request_bytes'])
                            or (not value['attempted'] and (not group or value['outcome'] == 'success'))):
                        raise ValueError('usage finish differs from its start')
            measurements = Measurements()
            for key, item in candidate['counts'].items():
                setattr(measurements, key, copy.deepcopy(item))
            first = candidate['sequence'] - len(values) - len(remaining) + 1
            for sequence, value in enumerate(values, first):
                measurements.add(value)
                candidate['recent'].append({'sequence': sequence, 'record': copy.deepcopy(value)})
            candidate['counts'] = measurement_counts(measurements)
            # The history is ordered by settlement. Only outstanding slots can move.
            for index, start in enumerate(remaining, first + len(values)):
                start['sequence'] = index
            candidate['version'] = 2 if len(remaining) > 1 else 1
            candidate['pending'] = remaining if len(remaining) > 1 else remaining[0] if remaining else None
            candidate['revision'] += len(values)
            candidate['recent'] = candidate['recent'][-MAX_RECORDS:]
            self._commit(candidate)
            self._parallel = bool(remaining)

    def fork(self):
        source = self.snapshot()
        if self.blocked or source['pending'] is not None:
            raise UsagePersistenceError('Resolve uncertain usage before branching or switching models.')
        result = UsageLedger(coverage_gap=source['coverage_gap'])
        total = copy.deepcopy(source['counts'])
        prior = source['inherited']
        if prior is not None:
            for key in ('attempts', 'not_attempted', 'request_bytes', 'response_bytes', 'elapsed_ms'):
                total[key] += prior['counts'][key]
            for key in ('outcomes', 'failures', 'tokens', 'known'):
                for name, item in prior['counts'][key].items():
                    total[key][name] = total[key].get(name, 0) + item
        result.value['inherited'] = {'source_id': source['id'],
            'snapshot_sha256': hashlib.sha256(json.dumps(source, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            'counts': total, 'uncertain': source['uncertain'] + (prior['uncertain'] if prior else 0),
            'coverage_gap': source['coverage_gap'] or bool(prior and prior['coverage_gap'])}
        result._commit(result.value)
        return result

    def source_matches(self, original):
        inherited = self.snapshot()['inherited']
        if inherited is None:
            return original is None
        if original is None or original.blocked:
            return False
        raw = json.dumps(original.snapshot(), sort_keys=True, separators=(',', ':')).encode()
        return inherited['snapshot_sha256'] == hashlib.sha256(raw).hexdigest()

    def report(self):
        state = self.snapshot()
        inherited = state['inherited']
        return {**measurement_report(state['counts'], incomplete=bool(state['coverage_gap'] or state['uncertain'] or state['pending'])), 'ledger_id': state['id'],
                'coverage_gap': state['coverage_gap'], 'uncertain_requests': state['uncertain'],
                'pending_request': state['pending'] is not None, 'persistence_blocked': self.blocked,
                **({'pending_requests': len(state['pending'])} if state['version'] == 2 else {}),
                'recent': copy.deepcopy(state['recent']), 'recent_limit': MAX_RECORDS,
                'recent_dropped': state['counts']['attempts'] + state['counts']['not_attempted'] - len(state['recent']),
                'inherited_snapshot': None if inherited is None else {
                    'source_id': inherited['source_id'], 'snapshot_sha256': inherited['snapshot_sha256'],
                    'usage': measurement_report(inherited['counts'], incomplete=bool(inherited['coverage_gap'] or inherited['uncertain'])), 'uncertain_requests': inherited['uncertain'],
                    'coverage_gap': inherited['coverage_gap'], 'new_consumption': False}}
