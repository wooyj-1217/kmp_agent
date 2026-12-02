"""Transfer execution ownership while preserving immutable approval bindings."""
import os
import subprocess
from pathlib import Path

from harness.decisions import digest, native_records, resolved_answer


def history(state, execution):
    return state.get('execution_session_handoffs', {}).get(execution['agent_run_id'], [])


def _transferred_binding(state, run_id, task_id):
    for transfers in state.get('execution_session_handoffs', {}).values():
        transfer = transfers[-1]
        task = state['tasks'][transfer['task_id']]
        run = next((r for r in task['executions'] if r['agent_run_id'] == transfer['agent_run_id']), None)
        if run is None:
            raise ValueError('execution handoff refers to a missing work attempt')
        if any(link['command_run_id'] == run_id for link in run.get('command_run_continuations', [])):
            return transfer['to']
        if run_id == run['run_id'] and task_id == task['task_id'] and not run.get('ended_at'):
            return transfer['to']
    return None


def binding(state, run_id, task_id=None):
    original = state.get('execution_policy_bindings', {}).get(run_id)
    return original and (_transferred_binding(state, run_id, task_id) or original)


def require_owner(state, run_id, session_id, task_id=None):
    handoffs = state.get('execution_session_handoffs', {})
    if not handoffs:
        return
    affected = {transfers[-1]['run_id'] for transfers in handoffs.values()}
    # A task action cannot reach a transferred attempt using another run ID.
    selected = {run_id}
    if task_id:
        selected.update(run['run_id'] for run in state.get('tasks', {}).get(task_id, {}).get('executions', [])
                        if not run.get('ended_at') and history(state, run))
    for selected_run in selected:
        effective = _transferred_binding(state, selected_run, task_id)
        if not effective and selected_run in affected:
            effective = state['execution_policy_bindings'][selected_run]
        if effective and effective['root_session_id'] != session_id:
            raise ValueError('execution belongs to a different native root session after handoff')


def _writer_evidence(previous_path, current_path):
    """Observe both local rollouts in one snapshot, with a live destination as a control."""
    from harness.logging import now

    lsof = next((p for p in ('/usr/sbin/lsof', '/usr/bin/lsof') if Path(p).is_file()), '/usr/bin/lsof')
    try:
        result = subprocess.run([lsof, '-nP', '-Fpcfan', '--', previous_path, current_path],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError('native session writer inspection unavailable') from error
    if result.returncode not in {0, 1} or result.stderr:
        raise ValueError('native session writer inspection incomplete')
    writers = {previous_path: set(), current_path: set()}
    pid = command = access = None
    for line in result.stdout.splitlines():
        field, value = line[:1], line[1:]
        if field == 'p':
            pid, command, access = value, None, None
        elif field == 'c':
            command = value
        elif field == 'f':
            access = None
        elif field == 'a':
            access = value
        elif field == 'n':
            if value not in writers or access not in {'r', 'w', 'u'} or not pid or not command:
                raise ValueError('unrecognized native session writer inspection')
            if access in {'w', 'u'}:
                writers[value].add((int(pid), command))
        else:
            raise ValueError('unrecognized native session writer inspection')
    if writers[previous_path]:
        raise ValueError('previous native session still has an active writer')
    destination = writers[current_path]
    if len(destination) != 1 or next(iter(destination))[1] not in {'codex', 'codex-app-server'}:
        raise ValueError('could not verify a live Codex writer for destination session')
    return {'method': 'local_rollout_writers', 'observed_at': now(),
            'previous_writer_pids': [], 'destination_writer_pid': next(iter(destination))[0]}


def transfer(manager, task_id, agent_run_id, previous_session_id, root_session_id,
             root_session_path, reason, evidence):
    from harness import development_tracking, execution_policy, project_contract, stage_readiness
    from harness.process_ownership import exclusive_slot, inspect_child
    from harness.recovery import _record, progress_gate

    if root_session_id != os.getenv('CODEX_THREAD_ID') or not root_session_id:
        raise ValueError('handoff destination must be the current native Codex session')
    if previous_session_id == root_session_id or not isinstance(reason, str) or not reason.strip():
        raise ValueError('handoff requires distinct sessions and an explicit reason')
    destination_path = str(Path(root_session_path).resolve(strict=True))
    destination = {'root_session_id': root_session_id, 'root_session_path': destination_path}

    def operation(state):
        original = state.get('execution_policy_bindings', {}).get(manager.run_id)
        task = state['tasks'][task_id]
        run = manager._active(task, agent_run_id, 'work')
        current = binding(state, manager.run_id, task_id)
        if not original or current['root_session_id'] != previous_session_id:
            raise ValueError('handoff predecessor is not the current execution owner')
        if (task['work_type'] != 'PRODUCT' or run['run_id'] != manager.run_id
                or any(item is not run and not item.get('ended_at') for item in task['executions'])
                or task['state'] not in {'BLOCKED', 'IN_PROGRESS'} or not run.get('attempt_id')):
            raise ValueError('handoff requires one active PRODUCT work attempt for the task in the original run')
        checkpoint = run.get('checkpoint')
        if not manager._valid_artifact(checkpoint):
            raise ValueError('handoff requires a valid execution checkpoint')
        if run.get('process_owner'):
            owner = _record(manager.root, run)
            if (not owner.get('closed') or not owner.get('released') or owner.get('spawn_pending')
                    or any(inspect_child(child)['status'] != 'DEAD' for child in owner.get('children', []))):
                raise ValueError('handoff requires settled executor ownership')
        progress_gate(manager, task_id, 'resume')
        execution_policy.gate(manager, state, task_id, 'resume')
        if (not execution_policy.membership(state, manager.run_id, task_id)
                or task.get('work_plan_run_id') != manager.run_id or not task.get('work_plan')):
            raise ValueError('handoff requires current plan membership and assigned work plan')
        if not all(manager._valid_artifact(ref) for ref in task['inputs']):
            raise ValueError('handoff requires valid frozen task inputs')
        if any(state['tasks'][dep]['state'] != 'DONE'
               for dep in stage_readiness.current_dependencies(state, task)):
            raise ValueError('handoff requires completed task dependencies')
        blocked = stage_readiness.gate(manager, state, task, [])
        if blocked:
            raise ValueError(blocked)
        project_contract.gate(manager, task)
        development_tracking.ensure(manager, state, task, 'resume', run)
        approvals = {}
        for question_id, question in state.get('required_questions', {}).items():
            if task_id not in execution_policy.question_scope(state, question):
                continue
            receipt = resolved_answer(state, question, root=manager.root)
            if receipt and receipt['option_id'] == 'approve' and receipt['purpose']:
                approvals[receipt['question_id']] = receipt
        if not approvals:
            raise ValueError('handoff requires a current native approval for this execution')
        native_records(current['root_session_path'], previous_session_id)
        records, _ = native_records(destination_path, root_session_id)
        meta = next(record['payload'] for record in records if record['type'] == 'session_meta')
        if not meta.get('cwd') or Path(meta['cwd']).resolve() != manager.root:
            raise ValueError('destination native session must be rooted in the product project')
        proof = manager.artifact(evidence)
        from harness.command_runs import _scope

        scope = digest(_scope(manager.root, state, task))
        observed = _writer_evidence(current['root_session_path'], destination_path)
        record = {'from': current, 'to': destination, 'run_id': manager.run_id,
                  'task_id': task_id, 'agent_run_id': agent_run_id, 'attempt_id': run['attempt_id'],
                  'task_state': task['state'], 'checkpoint': checkpoint, 'approvals': approvals,
                  'scope_sha256': scope, 'reason': reason, 'evidence': proof, 'session_check': observed}
        state.setdefault('execution_session_handoffs', {}).setdefault(agent_run_id, []).append(record)
        manager._event(state, 'execution_session_handed_off', task, agent_run_id, observed=record)
        return record

    with exclusive_slot(manager.root, task_id):
        return manager._mutate('handoff_execution_session', operation, task_id)
