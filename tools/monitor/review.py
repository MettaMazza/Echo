#!/usr/bin/env python3
"""Bounded, findings-only review of one authenticated Echo run.

The native bridge owns permission checks and publication. This process has no
RSI submission, host execution, deployment or message-sending model tools.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import hashlib
import http.client
import socket
import threading
import itertools
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.request

FIELDS = {'title', 'severity', 'observation', 'hypothesis', 'evidence',
          'recommendation', 'acceptance_test', 'confidence'}
MAX_REPORT_BYTES = 24000
MAX_EVIDENCE_BYTES = 96000
MAX_FIELD_CHARS = 3000


class ForegroundPreempted(Exception):
    """Raised when foreground activity arrives and background review yields :8080."""


def _request_completion(port, body, preemption_check=None):
    if preemption_check is None:
        request = urllib.request.Request(
            f'http://127.0.0.1:{port}/v1/chat/completions',
            data=json.dumps(body).encode(),
            headers={'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(request, timeout=300) as response:
            data = response.read(262145)
        if len(data) > 262144:
            raise ValueError('oversize model response')
        return json.loads(data)
    if preemption_check():
        raise ForegroundPreempted('foreground active before launch')
    stream_body = dict(body, stream=True)
    payload = json.dumps(stream_body).encode()
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=300)
    done = threading.Event()
    preempted = threading.Event()

    def _abort_socket():
        sock = getattr(conn, 'sock', None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _watchdog():
        while not done.wait(0.4):
            try:
                should_yield = bool(preemption_check())
            except Exception:
                should_yield = True
            if should_yield:
                preempted.set()
                _abort_socket()
                return

    watcher = threading.Thread(target=_watchdog, daemon=True)
    try:
        conn.connect()
        watcher.start()
        if preempted.is_set() or preemption_check():
            preempted.set()
            _abort_socket()
            raise ForegroundPreempted('foreground active before request')
        conn.request('POST', '/v1/chat/completions', body=payload,
                     headers={'Content-Type': 'application/json'})
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError(f'model server returned HTTP {resp.status}')
        chunks = []
        content_bytes = 0
        finish_reason = None
        while True:
            raw_line = resp.fp.readline()
            if not raw_line:
                break
            if preempted.is_set():
                raise ForegroundPreempted('foreground active during stream')
            line = raw_line.decode('utf-8', 'replace').strip()
            if not line.startswith('data:'):
                continue
            data_str = line[5:].strip()
            if data_str == '[DONE]':
                break
            try:
                evt = json.loads(data_str)
            except ValueError:
                continue
            choices = evt.get('choices') or []
            if not choices:
                continue
            c0 = choices[0]
            if c0.get('finish_reason') is not None:
                finish_reason = c0.get('finish_reason')
            delta = c0.get('delta') or {}
            piece = delta.get('content')
            if isinstance(piece, str) and piece:
                content_bytes += len(piece.encode('utf-8'))
                if content_bytes > 262144:
                    raise ValueError('oversize model response')
                chunks.append(piece)
        if preempted.is_set():
            raise ForegroundPreempted('foreground active at stream end')
        return {'choices': [{'finish_reason': finish_reason, 'message': {'content': ''.join(chunks)}}]}
    except ForegroundPreempted:
        raise
    except Exception:
        if preempted.is_set():
            raise ForegroundPreempted('foreground active aborted socket') from None
        raise
    finally:
        done.set()
        if watcher.is_alive():
            watcher.join(timeout=2.0)
        try:
            conn.close()
        except Exception:
            pass


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def validate_report(raw, event_ids, seq_to_event=None):
    if len(raw.encode()) > MAX_REPORT_BYTES:
        raise ValueError('oversize report')
    report = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(report, dict) or set(report) != {'findings'}:
        raise ValueError('invalid report shape')
    findings = report['findings']
    if not isinstance(findings, list) or len(findings) > 8:
        raise ValueError('invalid findings')
    seq_map = seq_to_event or {}
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != FIELDS:
            raise ValueError('invalid finding shape')
        for field in FIELDS - {'evidence'}:
            value = finding[field]
            if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARS:
                raise ValueError('invalid finding field')
        for field in ('severity', 'confidence'):
            if finding[field] not in ('low', 'medium', 'high'):
                raise ValueError('invalid enum')
        evidence = finding['evidence']
        if not isinstance(evidence, list) or not 1 <= len(evidence) <= 16:
            raise ValueError('evidence outside reviewed batch')
        normalized = []
        for e in evidence:
            if not isinstance(e, str):
                raise ValueError('evidence outside reviewed batch')
            if e in event_ids:
                normalized.append(e)
            else:
                key = e[4:] if e.startswith('seq:') else e
                mapped = seq_map.get(key)
                if mapped and mapped in event_ids:
                    normalized.append(mapped)
                else:
                    raise ValueError('evidence outside reviewed batch')
        finding['evidence'] = list(dict.fromkeys(normalized))
    return report


def bridge_call(bridge, archive, operation, run, *args):
    result = subprocess.run([str(bridge), str(archive), operation, run, *map(str, args)],
                            capture_output=True, timeout=15, check=True)
    if len(result.stdout) > 65536:
        raise ValueError('oversize bridge result')
    return json.loads(result.stdout)


@contextmanager
def readonly(archive):
    # No schema migrations, checkpointing, backup, VACUUM or writes here.
    connection = sqlite3.connect(Path(archive).resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=0.25)
    try:
        connection.execute('PRAGMA query_only=ON')
        deadline = time.monotonic() + 5.0
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        yield connection
    finally:
        connection.close()


def evidence_page(archive, session, run, after=0):
    """Bounded source pages; assemble consecutive text deltas without a model.

    Range endpoints remain exact, citable archive IDs. This avoids spending a
    review call on sixty individual token chunks while retaining emitted
    reasoning/content verbatim. Unknown protocol records remain raw evidence.
    """
    events, size, read_count = [], 0, 0
    has_assistant_final = False
    assistant_final_sequence = None
    with readonly(archive) as db:
        boundary = db.execute('''SELECT o.sequence,l.sequence,r.state,
            o.event,substr(o.payload,1,8000),length(o.payload),o.occurred
            FROM echo_runs r JOIN echo_events o ON o.event=r.objective_event
            JOIN echo_events l ON l.event=r.last_event WHERE r.run=? AND r.session=?''',
            (run, session)).fetchone()
        if not boundary or boundary[2] not in ('completed', 'failed', 'cancelled'):
            raise ValueError('run is not settled')
        first, last, state, objective_id, objective, objective_size, objective_time = boundary
        final_row = db.execute('''SELECT MAX(sequence) FROM echo_events
            WHERE session=? AND sequence>=? AND sequence<=?
            AND kind='assistant_final' AND json_valid(payload)
            AND json_extract(payload,'$.run_id')=?''',
            (session, first, last, run)).fetchone()
        if final_row and final_row[0] is not None:
            has_assistant_final = True
            assistant_final_sequence = final_row[0]
        cursor = max(after, first - 1)
        query = '''WITH bounded AS (
            SELECT sequence,event,kind,occurred,CASE
            WHEN kind='model_request' AND json_valid(payload)
            THEN json_set(json_remove(payload,'$.request_body'),'$.request_body_omitted',1)
            WHEN kind='provider_preflight' AND json_valid(payload)
            THEN json_set(json_remove(payload,'$.request_body','$.responses'),'$.request_body_omitted',1,'$.responses_omitted',1)
            ELSE payload END AS body
            FROM echo_events WHERE session=? AND sequence>? AND sequence<=?
            AND kind<>'scratchpad_revision' ORDER BY sequence LIMIT 4096)
            SELECT sequence,event,kind,occurred,substr(body,1,12000),length(body) FROM bounded'''
        for sequence, event, kind, occurred, payload, total in db.execute(query, (session,cursor,last)):
            truncated = total > 12000
            if not truncated:
                try:
                    payload = json.loads(payload)
                except ValueError:
                    pass
            piece = None
            request = None
            if kind == 'provider_event' and isinstance(payload, dict) and isinstance(payload.get('request_event'),str):
                request = payload.get('request_event')
                try:
                    data = json.loads(payload.get('data',''))
                    choices = data.get('choices',[])
                    if len(choices) == 1:
                        delta = choices[0].get('delta',{})
                        if (isinstance(delta,dict) and delta and
                            set(delta) <= {'role','content','reasoning_content','reasoning'} and
                            all(isinstance(v,str) or v is None for v in delta.values()) and
                            choices[0].get('finish_reason') is None):
                            piece = {k:v for k,v in delta.items() if k != 'role' and v}
                except (ValueError,TypeError,AttributeError):
                    pass
            entry = dict(sequence=sequence,event=event,kind=kind,occurred=occurred,
                         payload=payload,payload_truncated=truncated)
            merge = (piece is not None and events and
                     events[-1].get('stream_request') == request and
                     events[-1]['kind'] == 'assembled_provider_text')
            cost = len(json.dumps(piece if merge else entry,ensure_ascii=False).encode())
            if events and size + cost > MAX_EVIDENCE_BYTES:
                break
            if merge:
                previous = events[-1]
                for key,value in piece.items():
                    previous['payload'][key] = previous['payload'].get(key,'') + value
                previous['last_event'] = event
                previous['last_sequence'] = sequence
                previous['last_occurred'] = occurred
                previous['source_event_count'] += 1
            elif piece is not None:
                entry.pop('sequence', None)
                entry.pop('occurred', None)
                entry.update(kind='assembled_provider_text',payload=piece,
                             stream_request=request,
                             first_sequence=sequence,last_sequence=sequence,
                             first_occurred=occurred,last_occurred=occurred,
                             source_event_count=1,
                             provenance=('Verbatim token deltas aggregated across consecutive archive '
                                         'events [first_sequence..last_sequence] (timestamps '
                                         '[first_occurred..last_occurred]). This range is normal '
                                         'monitor batching, not a sequence mismatch or truncation.'))
                events.append(entry)
            else:
                events.append(entry)
            size += cost
            cursor = sequence
            read_count += 1
        if read_count == 0:
            cursor = last
    if objective_size <= 8000:
        try:
            objective = json.loads(objective)
        except ValueError:
            pass
    is_complete = cursor >= last
    is_continuation = after >= first
    if is_continuation and not is_complete:
        page_note = (
            'MIDDLE CONTINUATION PAGE — earlier events of this run were on previous pages and later '
            'events appear on the next page. Any assembled_provider_text starting or ending mid-sentence '
            'at page boundaries is normal pagination, NOT missing-prefix or truncation.'
        )
    elif is_continuation:
        page_note = (
            'FINAL CONTINUATION PAGE — earlier events of this run (including the first half of any '
            'reasoning/content stream split across pages) were on previous pages. Do NOT report a '
            'missing prefix or aggregation defect when assembled_provider_text begins mid-sentence at '
            'the top of a continuation page.'
        )
    elif not is_complete:
        page_note = (
            'PARTIAL EVIDENCE PAGE — later events (including remaining reasoning/content deltas and '
            'assistant_final) appear on the next page. Do NOT report truncation, missing content, or '
            'incomplete reasoning solely because this bounded page ended mid-stream.'
        )
    else:
        page_note = 'Complete single-page evidence for this run.'
    page_status = dict(
        run_terminal_state=state,
        run_first_sequence=first,
        run_last_sequence=last,
        page_after_sequence=after,
        page_through_sequence=cursor,
        earlier_events_on_previous_page=is_continuation,
        more_events_follow_on_next_page=not is_complete,
        run_has_assistant_final=has_assistant_final,
        assistant_final_sequence=assistant_final_sequence,
        note=page_note,
    )
    return dict(session=session,run=run,state=state,page_status=page_status,events=events,
                objective=dict(event=objective_id,occurred=objective_time,
                               payload=objective,payload_truncated=objective_size>8000),
                next_after=cursor,through=last,complete=is_complete,bounded_excerpt=True)


def recent_findings(archive, scope):
    with readonly(archive) as db:
        rows = db.execute('''SELECT substr(json_extract(e.payload,'$.text'),1,24000)
            FROM echo_events e WHERE e.kind='scratchpad_revision'
            AND json_extract(e.payload,'$.principal')=?1
            AND substr(json_extract(e.payload,'$.name'),1,13)='self-monitor:'
            AND json_extract(e.payload,'$.deleted')=0
            AND NOT EXISTS(SELECT 1 FROM echo_events n WHERE n.kind='scratchpad_revision'
                AND n.sequence>e.sequence AND json_extract(n.payload,'$.principal')=?1
                AND json_extract(n.payload,'$.name')=json_extract(e.payload,'$.name'))
            ORDER BY e.sequence DESC LIMIT 4''',(scope,)).fetchall()
    summaries = []
    for (text,) in rows:
        if not isinstance(text, str) or '\n' not in text:
            continue
        try:
            prior = json.loads(text.split('\n', 1)[1])
            findings = prior.get('findings') if isinstance(prior, dict) else None
            if not isinstance(findings, list):
                continue
            for finding in findings[:3]:
                if not isinstance(finding, dict):
                    continue
                summaries.append({'title': str(finding['title'])[:160],
                                  'observation': str(finding['observation'])[:400]})
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            continue
    return summaries


_SENSITIVE_KEYS = {'password', 'passwd', 'api_key', 'access_token', 'auth_token', 'secret_key'}
_REDACT_MAX_DEPTH = 64


def _redact_str(value, secrets):
    for secret in secrets:
        if not secret:
            continue
        value = value.replace(secret, '[REDACTED]')
        esc = json.dumps(secret)[1:-1]
        if esc != secret:
            value = value.replace(esc, '[REDACTED]')
    value = re.sub(r'(?i)(Bearer|Basic)\s+[A-Za-z0-9_./+=-]{12,}', '[REDACTED]', value)
    value = re.sub(r'(?i)(api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|secret[_-]?key)\s*[=:]\s*["\']?[^\s"\',;<>]+', '[REDACTED]', value)
    value = re.sub(r'<__media(?:_[A-Za-z0-9_]+)?__>', '[MEDIA_MARKER]', value)
    return value


def redact(value, secrets, _depth=0):
    """Credential scrubbing is separate from model-based issue assessment."""
    if _depth >= _REDACT_MAX_DEPTH:
        return '[TRUNCATED]'
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            clean_k = _redact_str(k, secrets) if isinstance(k, str) else k
            if clean_k in out:
                idx = 2
                while f'{clean_k}_{idx}' in out:
                    idx += 1
                clean_k = f'{clean_k}_{idx}'
            is_sensitive = isinstance(k, str) and k.lower() in _SENSITIVE_KEYS
            out[clean_k] = '[REDACTED]' if is_sensitive else redact(v, secrets, _depth + 1)
        return out
    if isinstance(value, list):
        return [redact(v, secrets, _depth + 1) for v in value]
    if not isinstance(value, str):
        return value
    return _redact_str(value, secrets)


def review(bridge, archive, run, after, port, secret_files, report_dir, preemption_check=None):
    scope = bridge_call(bridge, archive, 'scope', run)
    if scope.get('status') != 'authorized':
        raise PermissionError('source authority unavailable')
    # Fail closed when required credential sources cannot be read.
    secrets = [Path(path).read_text().strip() for path in secret_files]
    if not secrets or any(len(secret) < 8 for secret in secrets):
        raise ValueError('credential redaction is not configured')
    page = evidence_page(archive, scope['session'], run, after)
    if not page['events']:
        return dict(status='empty', next_after=page['next_after'], complete=page['complete'])
    page['previous_findings_in_same_scope'] = recent_findings(archive, scope['scope'])
    clean = redact(page, secrets)
    prompt = Path(__file__).with_name('monitor_prompt.txt').read_text()
    body = dict(stream=False, echo_background=True, cache_prompt=False, max_tokens=8192,
                reasoning_effort='low',
                response_format={"type": "json_object"},
                messages=[dict(role='system', content=prompt),
                          dict(role='user', content=json.dumps(clean, ensure_ascii=False))])
    result = _request_completion(port, body, preemption_check=preemption_check)
    choice = result['choices'][0]
    if choice.get('finish_reason') != 'stop':
        raise ValueError('incomplete model review')
    raw = choice['message']['content']
    citations = {page['objective']['event']}
    seq_to_event = {}
    ref_candidates = set()
    for event in page['events']:
        ev_id = event['event']
        citations.add(ev_id)
        if 'sequence' in event:
            seq_to_event[str(event['sequence'])] = ev_id
        if 'first_sequence' in event:
            seq_to_event[str(event['first_sequence'])] = ev_id
        if 'last_event' in event:
            citations.add(event['last_event'])
            if 'last_sequence' in event:
                seq_to_event[str(event['last_sequence'])] = event['last_event']
        if isinstance(event.get('stream_request'), str):
            ref_candidates.add(event['stream_request'])
        p = event.get('payload')
        if isinstance(p, dict):
            for k in ('request_event', 'parent_event', 'stdout_event', 'stderr_event', 'exit_event'):
                v = p.get(k)
                if isinstance(v, str) and v:
                    ref_candidates.add(v)
    ref_candidates -= citations
    if ref_candidates:
        with readonly(archive) as db:
            for cand in ref_candidates:
                if db.execute(
                    "SELECT 1 FROM echo_events WHERE event=?1 AND session=?2 AND kind<>'scratchpad_revision' LIMIT 1",
                    (cand, scope['session']),
                ).fetchone():
                    citations.add(cand)
    report = validate_report(raw, citations, seq_to_event)
    safe_report = redact(report, secrets)
    if safe_report != report:
        raise ValueError('report contains credential material')
    # Revocation during generation prevents publication; scope cannot be chosen
    # by the model, a public admin or a configuration override.
    if bridge_call(bridge, archive, 'scope', run) != scope:
        raise PermissionError('source authority changed')
    key = hashlib.sha256(json.dumps([str(Path(archive).resolve()), run,
                                   [[e['event'], e.get('last_event')] for e in page['events']]],
                                  separators=(',', ':')).encode()).hexdigest()
    report_dir = Path(report_dir)
    if report_dir.stat().st_mode & 0o077:
        raise PermissionError('report directory must be private')
    if len(list(itertools.islice(report_dir.glob('review-*.json'), 32))) >= 32:
        raise RuntimeError('temporary report capacity reached')
    fd, path = tempfile.mkstemp(prefix='review-', suffix='.json', dir=report_dir)
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(report, output, ensure_ascii=False)
        published = bridge_call(bridge, archive, 'publish', run, key, path)
    finally:
        os.unlink(path)
    if published.get('status') not in ('saved', 'already-recorded', 'no-findings'):
        raise ValueError('publication rejected')
    return dict(status=published['status'], next_after=page['next_after'],
                complete=page['complete'], findings=len(report['findings']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bridge', required=True)
    parser.add_argument('--archive', required=True)
    parser.add_argument('--run', required=True)
    parser.add_argument('--after', type=int, default=0)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--secret-file', action='append', required=True)
    parser.add_argument('--report-dir', required=True)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or args.after < 0:
        parser.error('invalid port or cursor')
    print(json.dumps(review(args.bridge, args.archive, args.run, args.after,
                            args.port, args.secret_file, args.report_dir)))


if __name__ == '__main__':
    main()
