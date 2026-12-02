"""Synthetic installed product recovery with native evidence and real ledger locks."""
import concurrent.futures
import json
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from harness.command_runs import linked
from harness.decisions import resolved_answer
from harness.tasks import Tasks
from harness.product_guard import evaluate
from harness import test_command_run_continuation as fixture


class SessionHandoffTests(unittest.TestCase):
    def setUp(self):
        # These tests isolate the handoff policy. The installed command flow
        # exercises the full reviewed-stage contract separately.
        stage = patch('harness.stage_readiness.gate', return_value=None)
        stage.start()
        constraints = patch('harness.development_constraints.gate')
        constraints.start()
        self.addCleanup(constraints.stop)
        self.addCleanup(stage.stop)
        fixture.CommandRunContinuationTests.setUp(
            self, request_type='IMPLEMENT', procedure='delivery_with_qa',
            work_type='PRODUCT', role='development')

    git = fixture.CommandRunContinuationTests.git
    call = fixture.CommandRunContinuationTests.call
    question = fixture.CommandRunContinuationTests.question
    approve = fixture.CommandRunContinuationTests.approve
    entry = fixture.CommandRunContinuationTests.entry
    structured = fixture.CommandRunContinuationTests.structured
    reply = fixture.CommandRunContinuationTests.reply
    write_native = fixture.CommandRunContinuationTests.write_native
    write_code = fixture.CommandRunContinuationTests.write_code
    continuation = fixture.CommandRunContinuationTests.continuation
    stop_and_resume = fixture.CommandRunContinuationTests.stop_and_resume
    parent_has_log = True
    destination = '00000000-0000-4000-8000-000000000812'

    def prepare(self, blocked=False):
        if blocked:
            self.m.checkpoint('T', self.run['agent_run_id'], 'Synthetic handoff', 'scope.md')
            self.logger.checkpoint(self.parent, 'Synthetic handoff', finish=True, end_reason='handoff')
        else:
            self.stop_and_resume()
        self.destination_path = self.native.with_name('destination.jsonl')
        self.destination_path.write_text(json.dumps({'type': 'session_meta', 'payload': {
            'id': self.destination, 'source': 'cli', 'cwd': str(self.root)}}) + '\n')
        self.data = dict(task_id='T', agent_run_id=self.run['agent_run_id'],
                         previous_session_id=self.session, root_session_id=self.destination,
                         root_session_path=str(self.destination_path), reason='Continue product work',
                         evidence='scope.md')
        (self.root / 'handoff.json').write_text(json.dumps(self.data))
        control = self.root / '.kmp-agent'
        control.mkdir()
        (control / 'installation.json').write_text('{}')
        env = patch.dict(os.environ, CODEX_THREAD_ID=self.destination)
        env.start()
        self.addCleanup(env.stop)

    def guard(self, operation, session, run_id=None, task_id='T'):
        if operation != 'handoff-execution-session':
            (self.root / 'task.json').write_text(json.dumps({'task_id': task_id}))
        data = 'handoff.json' if operation == 'handoff-execution-session' else 'task.json'
        return evaluate(self.root, {
            'hook_event_name': 'PreToolUse', 'cwd': str(self.root), 'session_id': session,
            'tool_name': 'exec_command', 'tool_input': {'cmd':
                f'python3 .kmp-agent/agent.py task --run-id {run_id or self.parent} '
                f'--operation {operation} --data {data}'}})

    def handoff(self):
        return self.m.handoff_execution_session(**self.data)

    def writer_snapshot(self, previous_active=False):
        def writer(path, pid):
            return f'p{pid}\nccodex\nf43\nau\nn{path}\n'
        output = writer(self.destination_path, 200)
        if previous_active:
            output += writer(self.native, 100)
        return patch('harness.session_handoff.subprocess.run',
                     return_value=SimpleNamespace(returncode=0, stderr='', stdout=output))

    def test_new_session_takes_over_blocked_attempt_with_original_approval(self):
        self.prepare(blocked=True)
        before = self.m.read()
        denied = self.guard('continue-command-run', self.destination)
        self.assertIn('belongs to a different native root session',
                      denied['hookSpecificOutput']['permissionDecisionReason'])
        self.assertEqual(self.guard('handoff-execution-session', self.destination), {})
        self.assertEqual(self.guard('handoff-execution-session', self.session)
                         ['hookSpecificOutput']['permissionDecision'], 'deny')
        with self.writer_snapshot():
            receipt = self.handoff()
        self.assertEqual(self.m.read()['tasks']['T']['state'], 'BLOCKED')
        self.assertEqual(self.guard('resume', self.session)['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertEqual(self.guard('resume', self.destination), {})
        self.m.resume('T', self.run['agent_run_id'], 'scope.md')
        self.assertEqual(self.guard('continue-command-run', self.destination), {})
        link = self.continuation()
        after = self.m.read()
        self.assertEqual(link['root_binding']['root_session_id'], self.destination)
        self.assertEqual(link['attempt_id'], self.run['attempt_id'])
        self.assertEqual(receipt['approvals']['Q'], resolved_answer(before, 'Q', root=self.root))
        self.assertEqual(after['required_questions'], before['required_questions'])
        self.assertEqual(after['execution_policy_bindings'][self.parent],
                         before['execution_policy_bindings'][self.parent])
        self.assertEqual(len(after['tasks']['T']['executions']), 1)
        self.assertEqual(receipt['checkpoint'], before['tasks']['T']['executions'][0]['checkpoint'])
        self.assertEqual(receipt['from']['root_session_id'], self.session)
        self.assertEqual(receipt['to']['root_session_id'], self.destination)
        self.assertTrue(self.m._valid_artifact(receipt['evidence']))
        event, = [event for event in self.logger.read()
                  if event['event_type'] == 'execution_session_handed_off']
        self.assertEqual(event['observed'], receipt)

    def test_active_previous_writer_blocks_handoff(self):
        self.prepare()
        with self.writer_snapshot(previous_active=True):
            with self.assertRaisesRegex(ValueError, 'active writer'):
                self.handoff()
        self.assertNotIn('execution_session_handoffs', self.m.read())

    def test_invalid_checkpoint_blocks_handoff(self):
        self.prepare()
        run = self.m.read()['tasks']['T']['executions'][0]
        (self.root / run['checkpoint']['snapshot']).write_text('Corrupted')
        with self.writer_snapshot():
            with self.assertRaisesRegex(ValueError, 'valid execution checkpoint'):
                self.handoff()
        self.assertNotIn('execution_session_handoffs', self.m.read())

    def test_invalid_original_approval_blocks_handoff(self):
        self.prepare()
        (self.root / 'technical.md').write_text('Unapproved technology')
        with self.writer_snapshot():
            with self.assertRaisesRegex(ValueError, 'required human answer pending'):
                self.handoff()
        self.assertNotIn('execution_session_handoffs', self.m.read())

    def test_concurrent_handoffs_commit_once_and_stale_request_fails(self):
        self.prepare()
        probing = threading.Event()
        finish = threading.Event()

        def probe(*paths):
            probing.set()
            if not finish.wait(timeout=5):
                raise RuntimeError('test timed out awaiting competing request')
            return {'method': 'synthetic local observation'}

        with patch('harness.session_handoff._writer_evidence', side_effect=probe):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(self.handoff)
                try:
                    self.assertTrue(probing.wait(timeout=5))
                    with self.assertRaisesRegex(RuntimeError, 'lease held'):
                        self.handoff()
                finally:
                    finish.set()
                first.result(timeout=10)
            with self.assertRaisesRegex(ValueError, 'not the current execution owner'):
                self.handoff()
        self.assertEqual(len(self.m.read()['execution_session_handoffs'][self.run['agent_run_id']]), 1)
        self.assertEqual(sum(event['event_type'] == 'execution_session_handed_off'
                             for event in self.logger.read()), 1)

    def test_open_command_alias_moves_but_shared_plan_authority_does_not(self):
        self.prepare()
        link = self.continuation()
        alias = link['command_run_id']
        self.m.register('F', 'SIBLING', 'planning', 'Sibling', 'Docs only',
                        [{'id': 'C', 'required': True}], ['scope.md'],
                        work_type='PRODUCT', execution_scope='documentation')
        self.m.revise_execution_plan(added_steps=[], reason='Include sibling', evidence='scope.md',
                                     existing_task_ids=['SIBLING'])
        plan = self.m.read()['tasks']['T']['work_plan']
        self.m.configure_task_plan('SIBLING', {**plan, 'owner': 'planning',
                                  'whole_plan_task_id': 'SIBLING'}, 'Sibling plan')
        self.m.ready('SIBLING')
        sibling = self.m.begin('SIBLING', 'planning')
        self.m.checkpoint('SIBLING', sibling['agent_run_id'], 'Sibling pause', 'scope.md')

        with self.writer_snapshot():
            self.handoff()
        state = self.m.read()
        task = state['tasks']['T']
        self.assertTrue(linked(self.root, state, task, task['executions'][0], alias))
        self.assertEqual(self.guard('resume', self.session, task_id='SIBLING'), {})
        self.assertEqual(self.guard('resume', self.destination, task_id='SIBLING')
                         ['hookSpecificOutput']['permissionDecision'], 'deny')
        wrong_run = Tasks(self.root, 'unrelated', native_session_id=self.session)
        with self.assertRaisesRegex(ValueError, 'different native root session after handoff'):
            wrong_run.checkpoint('T', self.run['agent_run_id'], 'Old owner', 'scope.md')
        for session, allowed in ((self.session, False), (self.destination, True)):
            result = evaluate(self.root, {
                'hook_event_name': 'PreToolUse', 'cwd': str(self.root), 'session_id': session,
                'tool_name': 'exec_command', 'tool_input': {'cmd':
                    f'python3 .kmp-agent/agent.py finish --run-id {alias} --end-reason handoff'}})
            self.assertEqual(result == {}, allowed)

    def test_same_session_can_continue_without_handoff(self):
        self.prepare()
        self.assertEqual(self.guard('continue-command-run', self.session), {})
        self.assertEqual(self.continuation()['root_binding']['root_session_id'], self.session)
        self.assertNotIn('execution_session_handoffs', self.m.read())
