"""Unit tests for tetragon-dashboard.py's session -> trace attribution.

Run: python3 tests/test_session_trace.py
Exits non-zero on any failure with a one-line summary per case.

The invariant under test: a transcript (or a subagent transcript of it) whose
session ID run-agent.sh recorded gets that run's trace; one named by an
unrecorded session ID gets no trace and is not stamped with the "active"
trace; eslogger events are never stamped with it either. A DefenseClaw record
belongs to the run of the session it names, or to none, and every step of a
session has a lane in the walk.
"""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    'tetragon_dashboard', os.path.join(_HERE, '..', 'bin', 'tetragon-dashboard.py'))
td = importlib.util.module_from_spec(spec)
spec.loader.exec_module(td)

_FAILED = []
SID = '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d'
OTHER = 'ffffffff-4e5f-4a6b-8c7d-9e0f1a2b3c4d'
PROJ = '/Users/aetherclaude/.claude/projects/-Users-aetherclaude-workspace-AetherSDR'


def check(name, cond, detail=''):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}" + ('' if cond else f' — {detail}'))
    if not cond:
        _FAILED.append(name)


def stored(entry):
    """trace_id append_event gives an entry (captured from the DB queue)."""
    td.db_write_queue.clear()
    td.append_event(entry)
    return td.db_write_queue[-1].get('trace_id') if td.db_write_queue else 'NOT QUEUED'


def dc(name, sid=None, action='', body=None, ts='2027-01-01T21:13:00.123456789Z'):
    """A DefenseClaw v8 record."""
    rec = {'event_name': name, 'action': action, 'observed_at': ts, 'body': body or {}, 'bucket': 'b'}
    if sid:
        rec['correlation'] = {'session_id': sid, 'run_id': 'daemon'}
    return rec


def wait_for(cond, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def queued(source):
    return [e for e in list(td.db_write_queue) if e.get('source') == source]


def append(path, *recs):
    with open(path, 'a') as f:
        for r in recs:
            f.write(json.dumps(r) + '\n')


def main():
    d = tempfile.mkdtemp()
    td.SESSION_TRACE_DIR = d
    with open(os.path.join(d, SID), 'w') as f:
        f.write('trace-run-a\n')
    td._session_trace.clear()

    print('session -> trace')
    check('session ID from a transcript name', td._session_id_of(f'{PROJ}/{SID}.jsonl') == SID)
    check('session ID from a subagent transcript',
          td._session_id_of(f'{PROJ}/{SID}/subagents/agent-a12.jsonl') == SID)
    check('no session ID in other names', td._session_id_of(f'{PROJ}/notes.jsonl') is None)
    check('recorded session -> its trace',
          td._session_trace_lookup(f'{PROJ}/{SID}.jsonl') == ('trace-run-a', None))
    check('subagent of a recorded session -> parent trace',
          td._session_trace_lookup(f'{PROJ}/{SID}/subagents/agent-a12.jsonl')[0] == 'trace-run-a')
    check('unrecorded session -> no trace, flagged unmapped',
          td._session_trace_lookup(f'{PROJ}/{OTHER}.jsonl')[0] is None
          and td._session_trace_unmapped(f'{PROJ}/{OTHER}.jsonl'))
    check('recorded session is not unmapped', not td._session_trace_unmapped(f'{PROJ}/{SID}.jsonl'))

    print('active-trace fallback')
    td._active_trace_id, td._active_trace_started_ts = 'trace-active', time.time() - 10
    now = td.now_utc_iso()
    base = {'time': now, 'type': 'RESPONSE', 'uid': 965, 'binary': 'claude-code', 'args': 'x',
            'policy': '', 'is_agent': True, 'source': 'claude-transcript', 'trace_id': None}
    check('event without a trace still takes the active trace', stored(dict(base)) == 'trace-active')
    check('unmapped session event takes no trace',
          stored(dict(base, _no_trace_fallback=True)) is None)
    check('flag is not stored', '_no_trace_fallback' not in (td.db_write_queue[-1] if td.db_write_queue else {}))
    check('explicit trace kept', stored(dict(base, trace_id='trace-run-a')) == 'trace-run-a')
    check('eslogger never takes the active trace',
          stored(dict(base, source='eslogger', type='FORK', binary='/bin/bash')) is None)

    print('DefenseClaw records')
    lane = lambda rec: td._classify_agent_walk_stage(
        'DEFENSE', 'defenseclaw', td._defenseclaw_v8_args(rec), 'defenseclaw-gateway')
    decision = dc('hook_decision', SID, 'hook_decision', {
        'defenseclaw.hook.event': 'SessionEnd', 'defenseclaw.guardrail.effective_action': 'block'})
    check('a decision says on what and how it ended',
          td._defenseclaw_v8_args(decision) == 'hook decision — hook_decision SessionEnd block')
    check('a redacted value is left out', '<redacted' not in td._defenseclaw_v8_args(dc(
        'hook_decision', SID, '', {'defenseclaw.hook.event': '<redacted type=x>'})))
    for name, want in (('hook_decision', 6), ('scan.completed', 6), ('finding.observed', 6), ('model.request', 6),
                       ('model.response', 6), ('tool_start', 6), ('tool.invocation.blocked', 6), ('session_start', 5),
                       ('turn_start', 5), ('subagent_stop', 5), ('session_end', 10),
                       ('ai_component.observed', 0), ('event', 0)):
        rec = dc(name, SID, 'tool-invocation' if name.startswith('tool') else 'x')
        check(f'{name} is in lane {want}', lane(rec) == want, str(lane(rec)))
    check('a decision about the session end is a decision', lane(decision) == 6)

    log = os.path.join(d, 'gateway.jsonl')
    open(log, 'w').close()
    td.db_write_queue.clear()
    threading.Thread(target=td.tail_defenseclaw_audit, args=(log,), daemon=True).start()
    time.sleep(0.5)
    append(log, dc('tool_start', SID), dc('tool_end', OTHER), dc('ai.discovery.completed'))
    wait_for(lambda: len(queued('defenseclaw')) == 3)
    check('the run of the named session, or none; never the active one',
          [e.get('trace_id') for e in queued('defenseclaw')] == ['trace-run-a', None, None],
          str(queued('defenseclaw')))
    # Rotation: the last lines of the old file and the first of the new one.
    append(log, dc('turn_end', SID))
    os.rename(log, log + '.1')
    append(log, dc('session_end', SID))
    wait_for(lambda: len(queued('defenseclaw')) == 5)
    append(log, dc('session_start', SID))
    wait_for(lambda: len(queued('defenseclaw')) == 6)
    check('a rotation loses and repeats nothing',
          [e['args'] for e in queued('defenseclaw')][3:] == ['turn_end', 'session_end', 'session_start'],
          str([e['args'] for e in queued('defenseclaw')]))

    print('transcripts')
    td.SESSION_DIR = td.CLAUDE_PROJECTS_DIR = os.path.join(d, 'projects')
    proj = os.path.join(td.SESSION_DIR, 'p')
    os.makedirs(os.path.join(proj, SID, 'subagents'))
    td.db_write_queue.clear()
    for tail in (td.tail_sessions, td.tail_claude_transcripts):
        threading.Thread(target=tail, daemon=True).start()
    time.sleep(0.5)
    tool = {'type': 'tool_use', 'id': 't1', 'name': 'Read', 'input': {'file_path': '/a/b.cpp'}}
    say = lambda *blocks: {'type': 'assistant', 'timestamp': now, 'message': {'role': 'assistant', 'content': list(blocks)}}
    append(os.path.join(proj, SID + '.jsonl'), say({'type': 'text', 'text': 'main says'}, tool),
           {'type': 'api-request-blob', 'message': {'role': 'assistant', 'content': [tool]}})
    append(os.path.join(proj, SID, 'subagents', 'agent-a1.jsonl'), say({'type': 'text', 'text': 'subagent says'}))
    wait_for(lambda: len(queued('claude-transcript')) == 2 and queued('claude-code'))
    time.sleep(2.5)
    check('a tool call is stored once, not again from its copy',
          [(e['args'], e['trace_id']) for e in queued('claude-code')] == [('b.cpp', 'trace-run-a')],
          str(queued('claude-code')))
    check("a subagent's replies are stored too, on its run",
          sorted((e['args'], e['trace_id']) for e in queued('claude-transcript'))
          == [('main says', 'trace-run-a'), ('subagent says', 'trace-run-a')], str(queued('claude-transcript')))

    print('live view')
    check('only the end of the run ends it',
          td._walk_run_over('skill-dispatch', 'skill:agent-run', 'complete')
          and not td._walk_run_over('skill-dispatch', 'skill:agent-run', 'starting')
          and not td._walk_run_over('defenseclaw', 'defenseclaw-gateway', 'lifecycle — session_end'))

    if _FAILED:
        print(f"\n{len(_FAILED)} failure(s): {', '.join(_FAILED)}")
        sys.exit(1)
    print('\nall passed')


if __name__ == '__main__':
    main()
