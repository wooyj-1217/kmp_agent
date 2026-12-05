"""Real review entrypoint + real signatures. OS authority is an explicit fixture.

These tests do not provision an administrator account or certify a product.
"""
import base64
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from unittest.mock import patch

from harness import protected_verification as pv, trusted_verification as remote
from harness.logging import Logger
from harness.tasks import Tasks


class ProtectedVerificationTests(unittest.TestCase):
    def test_root_rejects_untrusted_runner_before_import(self):
        with patch.object(pv.os, 'geteuid', return_value=0), \
                patch.object(pv, '_protected', side_effect=[Path('/trusted/__init__.py'), PermissionError('untrusted runner')]), \
                patch.object(pv.importlib.util, 'spec_from_file_location') as load:
            with self.assertRaisesRegex(PermissionError, 'untrusted runner'):
                pv._runner()
            load.assert_not_called()

    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory()
        cls.key = Path(cls.keys.name)/'key.pem'
        subprocess.run(['rtk','proxy','openssl','genpkey','-algorithm','RSA','-pkeyopt','rsa_keygen_bits:2048','-out',str(cls.key)],check=True,capture_output=True)
        cls.public = subprocess.check_output(['rtk','proxy','openssl','pkey','-in',str(cls.key),'-pubout']).decode()

    @classmethod
    def tearDownClass(cls):
        cls.keys.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.criteria = [{'id':'SAVE','required':True,'description':'unique note survives restart'}]
        self.definition = {'schema_version':1,'plan_version':'DP-001','checks':[
            {'id':'SAVE-ANDROID','criterion_id':'SAVE','platform':'android','kind':'ui','required':True,
             'command':['rtk','proxy','python3','approved_test.py'], 'expected':'same unique title and body after restart',
             'expected_tests':['save_restore'],'results':[{'path':'verification/results.xml','format':'junit'}]},
            {'id':'SAVE-IOS','criterion_id':'SAVE','platform':'ios','kind':'ui','required':True,
             'command':['rtk','proxy','python3','approved_test.py'],'expected':'same unique title and body after restart',
             'expected_tests':['save_restore'],'results':[{'path':'verification/results.xml','format':'junit'}]}]}
        for name,content in {'.gitignore':'.harness/\nverification/\n','code.py':'saved = True\n','approved_test.py':'assert True\n',
                             'baseline.png':'synthetic baseline','plan.md':'approved DP-001 SAVE Android and iOS',
                             'build.gradle.kts':'// approved build config','output.md':'submitted product scope'}.items():
            (self.root/name).write_text(content)
        (self.root/'verification-plan.json').write_text(json.dumps(self.definition))
        self.git('init'); self.git('config','user.email','fixture@example.invalid'); self.git('config','user.name','Fixture')
        self.git('add','.'); self.git('commit','-m','approved fixture')
        self.contract = {'approved_commit':self.git('rev-parse','HEAD').strip(),'definition_path':'verification-plan.json',
                         'definition':self.definition,'criteria':self.criteria,
                         'plan':{'path':'plan.md','sha256':pv.sha((self.root/'plan.md').read_bytes())},
                         'protected_paths':['approved_test.py','baseline.png','verification-plan.json','plan.md'],
                         'configuration_paths':['build.gradle.kts'],
                         'validation_inputs':{'approved_test.py':pv.sha((self.root/'approved_test.py').read_bytes())}}
        self.policy = {'schema_version':1,'project_root':str(self.root),'agent_uid':os.getuid(),
                       'publisher_uid':0,'issuer':'SYNTHETIC-PROTECTED-JOB','public_key_pem':self.public,'tasks':{'T':self.contract}}
        self.policy_patch = patch.object(pv,'load_policy',return_value=self.policy); self.policy_patch.start(); self.addCleanup(self.policy_patch.stop)
        run = Logger(self.root).start('HARNESS_BUILD','orchestrator','synthetic protected completion test')
        self.manager = Tasks(self.root,run)
        self.manager.register('F','T','planning','Fixture','synthetic protected completion',self.criteria,['plan.md'],execution_scope='documentation')
        self.manager._mutate('fixture protected contract',lambda s:s['tasks']['T'].update(protected_verification_required=True),'T')
        self.manager.ready('T'); work=self.manager.begin('T','planning')
        self.manager.submit('T',work['agent_run_id'],['output.md'],'synthetic submitted commit')
        self.review = self.manager.begin('T','verification',review=True)
        (self.root/'verification').mkdir(exist_ok=True)
        (self.root/'verification/review.json').write_text('{}')

    def git(self,*args):
        return subprocess.check_output(['rtk','proxy','git',*args],cwd=self.root,stderr=subprocess.DEVNULL).decode()

    def sign(self,mutate=None):
        current=pv.candidate(self.root,self.contract)
        (self.root/'verification/results.xml').write_text('<testsuite><testcase name="save_restore"/></testsuite>')
        (self.root/'verification/stdout.txt').write_text('protected test execution output')
        checks=[]
        for c in self.definition['checks']:
            checks.append({**c,'result':'OBSERVED_PASS','exit_code':0,'scenarios':[{'id':'save_restore','result':'PASS'}],
                           'result_files':[{'path':'verification/results.xml','sha256':pv.sha((self.root/'verification/results.xml').read_bytes())}],
                           'outputs':[{'path':'verification/stdout.txt','sha256':pv.sha((self.root/'verification/stdout.txt').read_bytes())}]})
        self._job_number=getattr(self,'_job_number',0)+1
        payload={**current,'project_root':str(self.root),'task_id':'T','issuer':self.policy['issuer'],
                 'publisher_uid':0,'job_id':'synthetic-job-'+str(self._job_number),'checks':checks,'issued_at':time.time()}
        if mutate:mutate(payload)
        signed=subprocess.run(['rtk','proxy','openssl','dgst','-sha256','-sign',str(self.key)],input=pv.canonical(payload),capture_output=True,check=True).stdout
        envelope={'payload':payload,'signature':base64.b64encode(signed).decode()}
        path=pv._envelope(self.root,'T'); path.parent.mkdir(parents=True,exist_ok=True); path.write_text(json.dumps(envelope))
        pv._history_envelope(self.root,'T',payload['job_id']).write_text(json.dumps(envelope))
        return path

    def complete(self):
        return self.manager.review('T',self.review['agent_run_id'],[{'criterion_id':'SAVE','result':'PASS','evidence':'verification/review.json'}],'agent reports success')

    def status(self):
        return self.manager.verification_status('T')

    def test_signed_job_all_required_platforms_allows_real_completion_entrypoint(self):
        self.sign(); self.assertEqual(self.complete(),'DONE'); self.assertEqual(self.status()['result'],'PASS')

    def test_direct_pass_and_raw_done_injection_do_not_complete(self):
        with self.assertRaisesRegex(ValueError,'protected verification'):self.complete()
        state=json.loads(self.manager.path.read_text()); state['tasks']['T']['state']='DONE'
        state['tasks']['T']['official_verification']={'result':'PASS'}
        state['tasks']['T'].pop('protected_verification_required',None)
        state['tasks']['T']['execution_scope']='documentation'
        self.manager.path.write_text(json.dumps(state))
        self.assertEqual(self.manager.read()['tasks']['T']['state'],'BLOCKED')

    def test_unsigned_or_modified_envelope_cannot_issue_pass(self):
        path=self.sign(); value=json.loads(path.read_text()); value['payload']['job_id']='agent-forgery'; path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'signature invalid'):self.complete()

    def test_required_platform_not_run_and_partial_qa_block_completion(self):
        for mode in ('missing','skip','wrong-platform'):
            with self.subTest(mode=mode):
                def change(p):
                    if mode=='missing':p['checks'].pop()
                    elif mode=='skip':p['checks'][1]['scenarios'][0]['result']='SKIP'
                    else:p['checks'][1]['platform']='android'
                self.sign(change)
                with self.assertRaisesRegex(ValueError,'REQUIRED_CHECKS_INCOMPLETE'):self.complete()

    def test_code_change_invalidates_old_job_and_fresh_job_can_complete(self):
        self.sign(); (self.root/'code.py').write_text('saved = False\n'); self.git('add','code.py'); self.git('commit','-m','different candidate')
        with self.assertRaisesRegex(ValueError,'stale'):self.complete()
        self.sign(lambda p:p['checks'][0].update(result='FAIL',reason='SCENARIO_FAILED',exit_code=1))
        with self.assertRaisesRegex(ValueError,'REQUIRED_CHECKS_INCOMPLETE'):self.complete()
        (self.root/'code.py').write_text('saved = True\n'); self.git('add','code.py'); self.git('commit','-m','repair')
        self.sign(); self.assertEqual(self.complete(),'DONE')

    def test_approved_tests_baseline_ci_and_plan_changes_require_reapproval(self):
        self.sign()
        for name in ('approved_test.py','baseline.png','build.gradle.kts','plan.md','verification-plan.json'):
            before=self.git('rev-parse','HEAD').strip()
            with self.subTest(path=name):
                (self.root/name).write_text('weakened acceptance'); self.git('add',name); self.git('commit','-m','candidate changes approval')
                with self.assertRaisesRegex(ValueError,'reapproval'):self.complete()
            self.git('revert','--no-edit','HEAD')
        folder=self.root/'.github/workflows';folder.mkdir(parents=True);(folder/'skip.yml').write_text('skip all tests')
        self.git('add','.github'); self.git('commit','-m','new CI bypass')
        with self.assertRaisesRegex(ValueError,'configuration changed'):self.complete()

    def test_new_tests_allowed_but_do_not_replace_mandatory_scenarios(self):
        (self.root/'new_test.py').write_text('assert True'); self.git('add','new_test.py'); self.git('commit','-m','additional test')
        self.sign(); self.assertEqual(self.complete(),'DONE')

    def test_publish_cli_forwards_explicit_timeout(self):
        with mock.patch.object(pv, 'publish', return_value=self.root) as publish:
            self.assertEqual(pv.main([
                'publish', '--root', str(self.root), '--task-id', 'T',
                '--private-key', str(self.key), '--job-id', 'timeout-job', '--timeout', '17',
            ]), 0)
        publish.assert_called_once_with(self.root, 'T', self.key, 'timeout-job', timeout=17)

    def test_agent_cannot_change_completion_configuration_or_publish(self):
        with self.assertRaises(PermissionError):self.manager.configure_completion('T',[],False,False,'agent bypass')
        with self.assertRaises(PermissionError):pv.publish(self.root,'T',self.key,'agent-job')
        self.sign()
        self.manager._mutate('tamper configuration',lambda s:s['tasks']['T'].update(completion_contract={'usage_required':False,'context_required':False}),'T')
        with self.assertRaisesRegex(ValueError,'settings differ'):self.complete()

    def test_missing_authority_and_mutable_candidate_policy_are_untrusted(self):
        self.policy_patch.stop()
        with patch.object(pv,'POLICY_DIRECTORY',self.root/'agent-policy'):
            self.assertEqual(self.status()['result'],'BLOCKED')
            with self.assertRaises(ValueError):pv._protected(self.root/'plan.md')

    def test_raw_result_tamper_after_completion_invalidates_current_state(self):
        self.sign(); self.assertEqual(self.complete(),'DONE')
        (self.root/'verification/results.xml').write_text('forged')
        self.assertEqual(self.manager.read()['tasks']['T']['state'],'BLOCKED')

    def test_old_job_and_revoked_approval_require_fresh_protected_execution(self):
        self.sign(lambda p:p.update(issued_at=0))
        with self.assertRaisesRegex(ValueError,'expired'):self.complete()
        self.sign(); self.contract['approval_revision']='owner-reviewed-revision-2'
        with self.assertRaisesRegex(ValueError,'stale'):self.complete()

    def test_deleted_or_renamed_protected_ledger_identity_is_not_an_opt_out(self):
        state=json.loads(self.manager.path.read_text())
        state['tasks']['T']['task_id']='AGENT-BYPASS'
        self.manager.path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError,'identity mismatch'):self.manager.read()
        state['tasks'].pop('T'); self.manager.path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError,'missing from ledger'):self.manager.read()


    def remote_fixture(self):
        criteria = [{'id': f'QA-{n}', 'required': True, 'description': f'QA observation {n}'} for n in range(8)]
        self.manager.register('F', 'QA', 'verification', 'Independent QA', 'synthetic scoped QA',
                              criteria, ['plan.md'], execution_scope='documentation')
        manifest = {'code.py': pv.sha((self.root/'code.py').read_bytes())}
        scope = {'mode': 'target_paths', 'paths': ['code.py']}
        report = {'result': 'PASS', 'authority': 'AGENT_QA_OBSERVATION_ONLY', 'target_task_id': 'T',
                  'target_manifest': manifest, 'target_scope': scope, 'generated_paths': [],
                  'criterion_definitions': criteria}
        (self.root/'verification/qa.json').write_text(json.dumps(report))
        ref = self.manager.artifact('verification/qa.json')
        definition = self.manager.artifact('verification-plan.json')
        def configure(state):
            task = state['tasks']['T']
            task.update(completion_semantics='implementation_qa_v1', approved_verification_definition=definition)
            qa = state['tasks']['QA']
            qa.update(state='DONE', criteria=criteria, completion_semantics='qa_observation_v1', qa_config={
                'target_task_id': 'T', 'target_manifest': manifest, 'manifest_scope': scope,
                'generated_paths': [], 'target_baseline': task['inputs'], 'attempts': [
                    {'outcome': 'PASS', 'agent_run_id': 'qa-work', 'review_run_id': 'qa-review', 'report': ref}]},
                reviews=[{'agent_run_id': 'qa-review', 'purpose': 'qa_observation',
                          'results': [{'criterion_id': c['id'], 'result': 'PASS', 'evidence': ref} for c in criteria]}],
                qa_observation_completion={'review_run_id': 'qa-review', 'claim_scope': 'QA_OBSERVATION_ONLY'})
        self.manager._mutate('fixture authorized QA', configure, 'T')
        task = json.loads(self.manager.path.read_text())['tasks']['T']
        self.contract.update(completion_semantics='implementation_qa_v1', qa_task_id='QA',
                             qa_approval=pv.qa_basis(self.root, task, {'qa_task_id': 'QA'}))
        self.policy_patch.stop()
        local_policy = patch.object(pv, 'POLICY_DIRECTORY', self.root/'absent-system-policy')
        local_policy.start()
        self.addCleanup(local_policy.stop)
        config = {'project_id': 'synthetic-project', 'issuer': self.policy['issuer'], 'tasks': ['T'],
                  'approval_revision': 'approved-1', 'public_key_pem': self.public,
                  'endpoint': 'https://runner.example.invalid/verification'}
        registration = patch.object(remote, 'load_registration', return_value=config)
        self.configured_runner = registration.start()
        self.addCleanup(registration.stop)
        self.policy.update(runner_project_id=config['project_id'],
                           runner_approval_revision=config['approval_revision'])

    def runner_reply(self, request, request_id, change=None):
        pv_target = pv.candidate(self.root, self.contract)
        remote.validate_submission(request, self.policy, 'T', self.contract, pv_target)
        self.assertEqual(request['qa_approval'], self.contract['qa_approval'])
        evidence = {'path': 'verification/output.txt', 'sha256': pv.sha(b'protected worker output')}
        payload = {**pv_target, 'issuer': self.policy['issuer'], 'task_id': 'T', 'job_id': request_id,
                   'runner_request_sha256': request_id, 'runner_contract': copy.deepcopy(self.contract),
                   'issued_at': time.time(), 'checks': [
                       {**check, 'result': 'OBSERVED_PASS', 'exit_code': 0, 'outputs': [evidence],
                        'result_files': [evidence], 'scenarios': [{'id': 'save_restore', 'result': 'PASS'}]}
                       for check in self.definition['checks']]}
        if change:
            change(payload)
        signature = subprocess.run(['/usr/bin/openssl', 'dgst', '-sha256', '-sign', str(self.key)],
                                   input=pv.canonical(payload), capture_output=True, check=True).stdout
        return {'payload': payload, 'signature': base64.b64encode(signature).decode()}

    def test_registered_runner_certifies_existing_task_without_host_policy(self):
        self.remote_fixture()
        with patch.object(remote, 'load_registration', return_value=None):
            self.assertEqual(self.status()['reason'], 'PROTECTED_AUTHORITY_UNAVAILABLE')
        self.assertEqual(self.status()['reason'], 'RUNNER_REQUEST_REQUIRED')
        before = self.manager.read()['tasks']
        with patch.object(remote, 'exchange', side_effect=lambda _, request, key: self.runner_reply(request, key)) as send:
            first = self.manager.request_official_verification('T', 'QA')
            self.assertEqual(self.manager.request_official_verification('T', 'QA'), first)
            send.assert_called_once()
        self.assertEqual(first['result'], 'PASS')
        self.assertEqual(first['approval_type'], 'OFFICIAL_CERTIFICATION')
        self.assertEqual(first['qa_authorization']['authority'], 'REGISTERED_RUNNER')
        self.assertEqual(self.status(), first)
        after = self.manager.read()['tasks']
        for key in ('executions', 'reviews', 'state'):
            self.assertEqual(before['T'][key], after['T'][key])
        self.assertEqual(before['QA'], after['QA'])
        self.assertEqual(len(after['T']['runner_verification']['receipts']), 1)
        self.assertNotIn('deployment_approval', after['T'])
        self.assertEqual(self.complete(), 'DONE')
        self.assertEqual(self.manager.read()['tasks']['T']['reviews'][-1]['protected_verification'], first)
        # QA evidence changed since registration, invalidating the cached signature's target.
        (self.root/'verification/qa.json').write_text('{}')
        self.assertEqual(self.status()['result'], 'BLOCKED')

    def test_simultaneous_retries_register_the_same_signed_response_once(self):
        self.remote_fixture()
        task = self.manager.read()['tasks']['T']
        config = self.configured_runner.return_value
        request = remote.submission(self.root, task, config, 'QA')
        request_id = pv.sha(pv.canonical(request))
        envelope = self.runner_reply(request, request_id)
        barrier = threading.Barrier(2, timeout=10)

        def duplicate(_, submitted, key):
            self.assertEqual((submitted, key), (request, request_id))
            barrier.wait()
            return envelope

        with patch.object(remote, 'exchange', side_effect=duplicate), ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(self.manager.request_official_verification, 'T', 'QA') for _ in range(2)]
            self.assertEqual([call.result()['result'] for call in calls], ['PASS', 'PASS'])
        task = self.manager.read()['tasks']['T']
        self.assertEqual(list(task['runner_verification']['receipts']), [request_id])
        events = [row for row in self.manager.logger.read()
                  if row['event_type'] == 'official_verification_runner_result']
        self.assertEqual(len(events), 1)

    def test_registered_runner_rejects_forged_or_mismatched_signed_responses(self):
        self.remote_fixture()
        for key, value in [('commit', '0' * 40), ('definition_sha256', '0' * 64), ('qa_approval', {})]:
            with self.subTest(key=key), patch.object(remote, 'exchange', side_effect=lambda _, r, i:
                    self.runner_reply(r, i, lambda p: p.update({key: value}))):
                self.assertEqual(self.manager.request_official_verification('T', 'QA')['reason'],
                                 'RUNNER_RESPONSE_TARGET_MISMATCH')
        def forge(_, request, key):
            envelope = self.runner_reply(request, key)
            envelope['payload']['job_id'] = 'forged'
            return envelope
        with patch.object(remote, 'exchange', side_effect=forge):
            self.assertEqual(self.manager.request_official_verification('T', 'QA')['reason'], 'RUNNER_SIGNATURE_INVALID')
        self.assertEqual(self.manager.read()['tasks']['T']['runner_verification']['receipts'], {})

    def test_registered_task_binding_and_revision_cannot_be_bypassed_via_ledger(self):
        self.remote_fixture()
        with patch.object(remote, 'exchange', side_effect=lambda _, request, key: self.runner_reply(request, key)):
            self.assertEqual(self.manager.request_official_verification('T', 'QA')['result'], 'PASS')
        self.configured_runner.return_value['approval_revision'] = 'approved-2'
        self.assertEqual(self.status()['reason'], 'RUNNER_RESPONSE_TARGET_MISMATCH')
        state = json.loads(self.manager.path.read_text())
        task = state['tasks']['T']
        task.pop('runner_verification')
        task.pop('protected_verification_required')
        task.pop('approved_verification_definition')
        self.manager.path.write_text(json.dumps(state))
        self.assertTrue(pv.applies(self.root, task))
        with self.assertRaisesRegex(ValueError, 'RUNNER_REQUEST_REQUIRED'):
            self.complete()
        state['tasks'].pop('T')
        self.manager.path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, 'missing from ledger'):
            self.manager.read()

    def test_transport_polls_with_exact_request_and_timeout(self):
        config = {'endpoint': 'https://runner.example.invalid/verification'}
        submitted = {'commit': 'abc'}
        request_id = pv.sha(pv.canonical(submitted))
        opener = mock.Mock()
        response = mock.MagicMock()
        connection = mock.MagicMock()
        connection.__enter__.return_value = response
        opener.open.return_value = connection
        with patch.object(remote, 'build_opener', return_value=opener) as build:
            response.status = 202
            with self.assertRaisesRegex(remote.RunnerError, 'RUNNER_PENDING') as pending:
                remote.exchange(config, submitted, request_id)
            self.assertTrue(pending.exception.retryable)
            response.status = 200
            response.read.return_value = b'{"payload":{}}'
            self.assertEqual(remote.exchange(config, submitted, request_id), {'payload': {}})
        for call in opener.open.call_args_list:
            sent = call.args[0]
            self.assertEqual((sent.full_url, sent.get_method(), sent.data),
                             (config['endpoint'], 'POST', pv.canonical(submitted)))
            self.assertEqual(sent.get_header('Idempotency-key'), request_id)
            self.assertEqual(call.kwargs, {'timeout': 30})
        self.assertIsInstance(build.call_args.args[0], remote.NoRedirect)

    def test_worker_adapter_reuses_archive_and_passes_request_to_protected_publisher(self):
        self.remote_fixture()
        task = self.manager.read()['tasks']['T']
        request = remote.submission(self.root, task, self.configured_runner.return_value, 'QA')
        request_id = pv.sha(pv.canonical(request))
        envelope = self.runner_reply(request, request_id)
        workspace = self.root/'managed'/'workspace'
        workspace.mkdir(parents=True)
        receipts = self.root/'verification'
        self.policy.update(execution_root=str(workspace), receipt_directory=str(receipts))
        archive = pv._history_envelope(self.root, 'T', request_id, self.policy)

        def publish(*args, **kwargs):
            archive.write_text(json.dumps(envelope))

        with (patch.object(pv, 'load_policy', return_value=self.policy),
              patch.object(pv.os, 'geteuid', return_value=0),
              patch.object(pv, '_protected', side_effect=lambda path: Path(path)),
              patch.object(pv, 'publish', side_effect=publish) as worker):
            for _ in range(2):
                self.assertEqual(remote.respond(self.root, 'T', self.key, request), envelope)
            worker.assert_called_once_with(self.root, 'T', self.key, request_id, timeout=300, runner_request=request)
            self.policy['runner_approval_revision'] = 'approved-2'
            with self.assertRaisesRegex(remote.RunnerError, 'RUNNER_SUBMISSION_DOES_NOT_MATCH_APPROVAL'):
                remote.respond(self.root, 'T', self.key, request)

    def test_registered_runner_records_unavailable_and_pending_then_reuses_request_key(self):
        self.remote_fixture()
        with patch.object(remote, 'load_registration', return_value=None):
            result = self.manager.request_official_verification('T', 'QA')
        self.assertEqual(result['reason'], 'PROTECTED_AUTHORITY_UNAVAILABLE')
        self.assertTrue(result['retryable'])
        keys = []
        def retry(_, request, key):
            keys.append(key)
            if len(keys) == 1:
                raise remote.RunnerError('RUNNER_PENDING', retryable=True)
            return self.runner_reply(request, key)
        with patch.object(remote, 'exchange', side_effect=retry):
            pending = self.manager.request_official_verification('T', 'QA')
            self.assertEqual((pending['reason'], pending['retryable']), ('RUNNER_PENDING', True))
            self.assertEqual(self.status(), pending)
            self.assertEqual(self.manager.request_official_verification('T', 'QA')['result'], 'PASS')
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(len(self.manager.read()['tasks']['T']['runner_verification']['receipts']), 1)

if __name__=='__main__':unittest.main()
