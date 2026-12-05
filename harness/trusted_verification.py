"""Client and publisher adapter for registered remote verification runners."""
import base64
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import pwd
import re
import ssl
import stat
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from harness import protected_verification as pv

MAX_RESPONSE = 8_000_000
EVALUATION_ERRORS = (ValueError, OSError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired)


class RunnerError(ValueError):
    def __init__(self, code, retryable=False):
        super().__init__(code)
        self.retryable = retryable


def registration_path(root):
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    return home / '.config/kmp-agent/verification-runners' / (pv.sha(str(Path(root).resolve()).encode()) + '.json')


def load_registration(root):
    """Load the fixed registration of the trusted orchestrator account."""
    path = registration_path(root)
    if not path.exists():
        return None
    resolved = pv._protected(path, owners=(0, os.geteuid()))
    if resolved != path or resolved.is_relative_to(Path(root).resolve()) or not stat.S_ISREG(resolved.stat().st_mode):
        raise RunnerError('RUNNER_REGISTRATION_INVALID')
    config = json.loads(resolved.read_text())
    endpoint = urlsplit(config['endpoint'])
    if (config.get('schema_version') != 1 or endpoint.scheme != 'https' or not endpoint.hostname
            or endpoint.username is not None or endpoint.password is not None or endpoint.fragment
            or any(not isinstance(config.get(k), str) or not config[k]
                   for k in ('issuer', 'project_id', 'public_key_pem', 'approval_revision'))
            or not isinstance(config.get('tasks'), list) or not config['tasks']
            or any(not isinstance(task_id, str) or not task_id for task_id in config['tasks'])
            or len(set(config['tasks'])) != len(config['tasks'])):
        raise RunnerError('RUNNER_REGISTRATION_INVALID')
    return config


def authority_fields(config, project_id, revision):
    return {'project_id': project_id, 'issuer': config['issuer'], 'approval_revision': revision,
            'key_sha256': pv.sha(config['public_key_pem'].strip().encode())}


def submission(root, task, config, qa_task_id):
    if task['task_id'] not in config['tasks']:
        raise RunnerError('RUNNER_TASK_NOT_REGISTERED')
    ref = task['approved_verification_definition']
    definition_path = pv._relative(ref['path'])
    commit = pv.git(root, 'rev-parse', 'HEAD').decode().strip()
    definition_bytes = pv.git(root, 'show', commit + ':' + definition_path)
    if pv.sha(definition_bytes) != ref['sha256']:
        raise ValueError('submitted verification definition differs from reviewed artifact')
    definition = json.loads(definition_bytes)
    pv._runner().validate_definition(definition)
    semantics = task.get('completion_semantics')
    if semantics == 'implementation_qa_v1' and qa_task_id:
        qa = pv.qa_basis(root, task, {'qa_task_id': qa_task_id})
    elif semantics is None and qa_task_id is None:
        qa = None
    else:
        raise ValueError('exact QA task required for implementation certification')
    tree = pv.git(root, 'rev-parse', commit + '^{tree}').decode().strip()
    if pv.git(root, 'status', '--porcelain=v1', '--untracked-files=all'):
        raise ValueError('submitted commit has uncommitted changes')
    if pv.git(root, 'rev-parse', 'HEAD').decode().strip() != commit:
        raise ValueError('submitted commit changed while building verification request')
    completion = {k: task.get(k) for k in ('criteria', 'completion_semantics', 'completion_contract', 'verification_contract')}
    return {'schema_version': 1, 'task_id': task['task_id'],
            **authority_fields(config, config['project_id'], config['approval_revision']),
            'commit': commit, 'tree': tree, 'definition_path': definition_path, 'definition': definition,
            'qa_approval': qa, 'completion_sha256': pv.sha(pv.canonical(completion))}


def validate_submission(request, policy, task_id, contract, target):
    """Check caller data against the runner's independent approval and checkout."""
    completion = {k: contract.get(k) for k in ('criteria', 'completion_semantics', 'completion_contract', 'verification_contract')}
    expected = {'schema_version': 1, 'task_id': task_id,
                **authority_fields(policy, policy['runner_project_id'], policy['runner_approval_revision']),
                'commit': target['commit'], 'tree': target['tree'], 'definition_path': contract['definition_path'],
                'definition': contract['definition'], 'qa_approval': target.get('qa_approval'),
                'completion_sha256': pv.sha(pv.canonical(completion))}
    if request != expected:
        raise RunnerError('RUNNER_SUBMISSION_DOES_NOT_MATCH_APPROVAL')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def exchange(config, request, request_id):
    data = pv.canonical(request)
    if len(data) > MAX_RESPONSE:
        raise RunnerError('RUNNER_REQUEST_TOO_LARGE')
    call = Request(config['endpoint'], data=data, method='POST', headers={
        'Content-Type': 'application/json', 'Accept': 'application/json', 'Idempotency-Key': request_id})
    try:
        with build_opener(NoRedirect()).open(call, timeout=30) as response:
            if response.status == 202:
                raise RunnerError('RUNNER_PENDING', retryable=True)
            if response.status != 200:
                raise RunnerError('RUNNER_RESPONSE_INVALID')
            data = response.read(MAX_RESPONSE + 1)
    except HTTPError as error:
        error.close()
        raise RunnerError(f'RUNNER_HTTP_{error.code}', error.code in {408, 425, 429, 500, 502, 503, 504}) from error
    except URLError as error:
        if isinstance(error.reason, ssl.SSLCertVerificationError):
            raise RunnerError('RUNNER_TLS_VERIFICATION_FAILED') from error
        raise RunnerError('RUNNER_TRANSPORT_FAILED', retryable=True) from error
    except (OSError, HTTPException) as error:
        raise RunnerError('RUNNER_TRANSPORT_FAILED', retryable=True) from error
    if len(data) > MAX_RESPONSE:
        raise RunnerError('RUNNER_RESPONSE_TOO_LARGE')
    try:
        return json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise RunnerError('RUNNER_RESPONSE_INVALID') from error


def valid_evidence(ref):
    # The protected publisher retains the bytes in its evidence workspace.
    pv._relative(ref['path'])
    return bool(re.fullmatch(r'[0-9a-f]{64}', ref.get('sha256', '')))


def verify(root, task, config, request, envelope):
    if not isinstance(envelope, dict) or not isinstance(envelope.get('payload'), dict):
        raise RunnerError('RUNNER_RESPONSE_INVALID')
    payload = envelope['payload']
    if not pv._verify_signature(payload, envelope.get('signature', ''), config['public_key_pem']):
        raise RunnerError('RUNNER_SIGNATURE_INVALID')
    request_id = pv.sha(pv.canonical(request))
    if (payload.get('issuer') != config['issuer'] or payload.get('task_id') != task['task_id']
            or payload.get('job_id') != request_id or payload.get('runner_request_sha256') != request_id):
        raise RunnerError('RUNNER_RESPONSE_TARGET_MISMATCH')
    issued = payload.get('issued_at')
    if type(issued) not in {int, float} or not 0 < issued <= time.time() + 60:
        raise RunnerError('RUNNER_RESPONSE_TIMESTAMP_INVALID')
    contract = payload['runner_contract']
    for key in ('criteria', 'completion_semantics', 'completion_contract', 'verification_contract'):
        if contract.get(key) != task.get(key):
            raise RunnerError('RUNNER_RESPONSE_CONTRACT_MISMATCH')
    current = pv.candidate(root, contract)
    validate_submission(request, {**config, 'runner_project_id': config['project_id'],
                                   'runner_approval_revision': config['approval_revision']},
                        task['task_id'], contract, current)
    if any(payload.get(key) != value for key, value in current.items()):
        raise RunnerError('RUNNER_RESPONSE_TARGET_MISMATCH')
    passed, rows = pv.checked_results(contract, payload, current, valid_evidence)
    return {'result': 'PASS' if passed else 'BLOCKED', 'reason': None if passed else 'REQUIRED_CHECKS_INCOMPLETE',
            'retryable': False, 'approval_type': 'OFFICIAL_CERTIFICATION',
            'qa_authorization': {'approval_type': 'QA_AUTHORIZATION', 'authority': 'REGISTERED_RUNNER',
                                 'basis': current['qa_approval']} if 'qa_approval' in current else None,
            **current, 'issuer': config['issuer'], 'job_id': request_id, 'checks': rows,
            'receipt_sha256': pv.sha(pv.canonical(envelope))}


def decode_receipt(record):
    return json.loads(base64.b64decode(record['signed_receipt'], validate=True))


def assess_registered(root, task):
    records = task.get('runner_verification', {})
    try:
        config = load_registration(root)
        if not records:
            if config is not None and task['task_id'] in config['tasks']:
                return pv._blocked(None, 'RUNNER_REQUEST_REQUIRED', retryable=True)
            return None
        if config is None:
            raise RunnerError('PROTECTED_AUTHORITY_UNAVAILABLE', retryable=True)
        if task['task_id'] not in config['tasks']:
            raise RunnerError('RUNNER_TASK_NOT_REGISTERED')
        active = records.get('current')
        if not active:
            failure = records['last_attempt']
            return pv._blocked(None, failure['reason'], retryable=failure['retryable'])
        record = records['receipts'][active]
        request = submission(root, task, config, record['qa_task_id'])
        return verify(root, task, config, request, decode_receipt(record))
    except RunnerError as error:
        return pv._blocked(None, str(error), retryable=error.retryable)
    except EVALUATION_ERRORS:
        return pv._blocked(None, 'RUNNER_RECEIPT_STALE_OR_INVALID', retryable=False)


def run(manager, task_id, qa_task_id=None):
    from harness.session_handoff import require_owner

    state = manager.read()
    if manager.native_session_id is not None:
        require_owner(state, manager.run_id, manager.native_session_id, task_id)
    task = state['tasks'][task_id]
    if pv.load_policy(manager.root) is not None:
        return pv.assess(manager.root, task)
    request_id = None
    envelope = None
    try:
        try:
            config = load_registration(manager.root)
        except EVALUATION_ERRORS as error:
            raise RunnerError('RUNNER_REGISTRATION_INVALID') from error
        if config is None:
            raise RunnerError('PROTECTED_AUTHORITY_UNAVAILABLE', retryable=True)
        request = submission(manager.root, task, config, qa_task_id)
        request_id = pv.sha(pv.canonical(request))
        record = task.get('runner_verification', {}).get('receipts', {}).get(request_id)
        envelope = decode_receipt(record) if record else exchange(config, request, request_id)
        outcome = verify(manager.root, task, config, request, envelope)
    except RunnerError as error:
        outcome = pv._blocked(None, str(error), retryable=error.retryable)
        envelope = None
    except EVALUATION_ERRORS:
        outcome = pv._blocked(None, 'RUNNER_SUBMISSION_OR_RESPONSE_INVALID', retryable=False)
        envelope = None

    def register(state):
        current = state['tasks'][task_id]
        result = outcome
        if envelope is not None:
            try:
                if pv.load_policy(manager.root) is not None or load_registration(manager.root) != config:
                    raise RunnerError('RUNNER_REGISTRATION_CHANGED', retryable=True)
                revised = submission(manager.root, current, config, qa_task_id)
                if revised != request:
                    raise RunnerError('RUNNER_SUBMISSION_CHANGED', retryable=True)
                result = verify(manager.root, current, config, revised, envelope)
            except RunnerError as error:
                result = pv._blocked(None, str(error), retryable=error.retryable)
            except EVALUATION_ERRORS:
                result = pv._blocked(None, 'RUNNER_SUBMISSION_CHANGED', retryable=True)
        records = current.setdefault('runner_verification', {})
        receipts = records.setdefault('receipts', {})
        if envelope is not None and 'receipt_sha256' in result:
            if request_id in receipts:
                if decode_receipt(receipts[request_id]) != envelope:
                    result = pv._blocked(None, 'RUNNER_IDEMPOTENCY_CONFLICT', retryable=False)
                elif records.get('current') == request_id:
                    return result
            else:
                receipts[request_id] = {'qa_task_id': qa_task_id,
                                        'signed_receipt': base64.b64encode(pv.canonical(envelope)).decode()}
            if 'receipt_sha256' in result:
                records['current'] = request_id
        records['last_attempt'] = {'request_id': request_id, 'result': result['result'],
                                   'reason': result['reason'], 'retryable': result['retryable']}
        manager._event(state, 'official_verification_runner_result', current, observed=records['last_attempt'])
        return result

    return manager._mutate('request_official_verification', register, task_id)


def respond(root, task_id, private_key, request, *, timeout=300):
    """Trusted runner worker entrypoint. The service chooses root/task/workspace."""
    policy = pv.load_policy(root)
    if not policy or os.geteuid() != 0:
        raise PermissionError('remote worker requires the protected publisher')
    expected = {'schema_version': 1, 'task_id': task_id,
                **authority_fields(policy, policy['runner_project_id'], policy['runner_approval_revision'])}
    if task_id not in policy['tasks'] or not isinstance(request, dict) or any(
            request.get(key) != value for key, value in expected.items()):
        raise RunnerError('RUNNER_SUBMISSION_DOES_NOT_MATCH_APPROVAL')
    request_id = pv.sha(pv.canonical(request))
    archive = pv._history_envelope(root, task_id, request_id, policy)
    # Serialize retries and publication against the shared execution workspace.
    lock = Path(policy['execution_root']).parent / '.kmp-agent-verification.lock'
    pv._protected(lock.parent)
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        if not archive.is_file():
            pv.publish(root, task_id, private_key, request_id, timeout=timeout, runner_request=request)
        return json.loads(pv._protected(archive).read_text())
