import argparse
import base64
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase, main
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts/eks'))
import lifecycle as lc
import up_automation as up

REVISION = 'a' * 40
REAL_RUN = subprocess.run  # setUp이 subprocess.run을 막기 전의 것
ACCOUNT = '123456789012'
CLUSTER = 'ureka-eks'
ARN = f'arn:aws:eks:{lc.REGION}:{ACCOUNT}:cluster/{CLUSTER}'
ENDPOINT = 'https://cluster.example.invalid'
RUN_ID = '20261130-120000'
PASSWORD = 'OFFLINE-ADMIN-PASSWORD'


def args(**overrides):
    values = dict(direction='up', profile='fixture', context=CLUSTER, cluster_name=CLUSTER,
                  expected_account_id=ACCOUNT, confirm_cluster=CLUSTER, confirm_prod_sync=None,
                  wait_timeout=3, automate_up=True, execute=None, verify_existing=False)
    return argparse.Namespace(**{**values, **overrides})


def application(name, *, status='OutOfSync', phase=None, parameters=None):
    namespace, project, path = up.GIT_APPS[name]
    source = {'repoURL': up.REPO, 'path': path, 'targetRevision': 'main'}
    if parameters is not None:
        source['helm'] = {'parameters': parameters}
    dest = {'server': up.IN_CLUSTER, 'namespace': namespace}
    if '-eks-' in name and name.startswith(('ureka-auth-', 'ureka-chat-')):
        sources = [dict(source)] * (2 if name.startswith('ureka-chat-') else 1)
        source_fields = {'sources': sources}
        revisions = {'revisions': [REVISION] * len(sources)}
    else:
        source_fields = {'source': source}
        revisions = {'revision': REVISION}
    return {
        'metadata': {'name': name, 'resourceVersion': '7'},
        'spec': {'project': project, 'destination': dest, **source_fields},
        'status': {
            'sync': {'status': status, 'comparedTo': deepcopy({'destination': dest, **source_fields}), **revisions},
            'health': {'status': 'Healthy'},
            'operationState': {'phase': phase} if phase else {},
        },
    }


class AutomatedUpTests(TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / 'up' / 'state.json'
        self.fixture_root = Path(temp)
        self.enterContext(patch('operate.ARTIFACTS', self.fixture_root / 'artifacts'))
        self.enterContext(patch.object(lc, 'shared_lock_root', return_value=self.fixture_root / 'locks'))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.process = self.enterContext(patch.object(up.subprocess, 'run', side_effect=AssertionError('unmocked subprocess')))
        self.live = up.AutomatedUp(args())
        self.live.destination = Mock()
        self.state = {'binding': 'fixture-binding', 'automation': {}}

    def test_revision_stops_after_failed_fetch(self):
        self.live.run = Mock(side_effect=up.AutomationError('fetch failed'))
        with self.assertRaises(up.AutomationError):
            self.live.revision(self.state, self.path)
        self.live.run.assert_called_once_with(['git', 'fetch', 'origin', 'main'])
        self.assertFalse(self.path.exists())

    def test_revision_rejects_head_different_from_fetched_main(self):
        self.live.run = Mock(side_effect=['', REVISION, 'b' * 40])
        with self.assertRaisesRegex(up.AutomationError, '원격 main.*최신 main.*새 실행 ID') as error:
            self.live.revision(self.state, self.path)
        self.assertNotIn(REVISION, str(error.exception))
        self.assertNotIn('b' * 40, str(error.exception))
        self.assertFalse(self.path.exists())

    def test_revision_fetches_again_on_resume_and_rejects_changed_main(self):
        newer_revision = 'b' * 40
        self.path.parent.mkdir()
        self.live.run = Mock(side_effect=[
            '', REVISION, REVISION, '',
            '', REVISION, newer_revision,
            '', newer_revision, newer_revision,
        ])
        self.assertEqual(self.live.revision(self.state, self.path), REVISION)
        started_state = self.path.read_text()
        for updated_head in (False, True):
            with self.subTest(updated_head=updated_head), self.assertRaises(up.AutomationError):
                self.live.revision(self.state, self.path)
        fetch = call(['git', 'fetch', 'origin', 'main'])
        self.assertEqual(self.live.run.call_args_list.count(fetch), 3)
        self.assertEqual(self.state['automation']['revision'], REVISION)
        self.assertEqual(self.path.read_text(), started_state)

    def test_revision_fetches_only_origin_main_before_comparisons(self):
        self.path.parent.mkdir()
        self.live.run = Mock(side_effect=['', REVISION + '\n', REVISION + '\n', ''])
        self.assertEqual(self.live.revision(self.state, self.path), REVISION)
        self.assertEqual(self.live.run.call_args_list, [
            call(['git', 'fetch', 'origin', 'main']),
            call(['git', 'rev-parse', 'HEAD']),
            call(['git', 'rev-parse', 'origin/main']),
            call(['git', 'status', '--porcelain', '--untracked-files=normal']),
        ])
        self.assertEqual(json.loads(self.path.read_text())['automation']['revision'], REVISION)

    def test_revision_rejects_dirty_worktree(self):
        self.live.run = Mock(side_effect=['', REVISION, REVISION, ' M tracked-file\n'])
        with self.assertRaises(up.AutomationError):
            self.live.revision(self.state, self.path)
        self.live.run.assert_called_with(['git', 'status', '--porcelain', '--untracked-files=normal'])
        self.assertFalse(self.path.exists())

    def test_prod_approval_scoped_to_stage_revision_and_app(self):
        name = 'ureka-eks-networkpolicy-prod'
        self.live.app = Mock(return_value=application(name))
        self.live.run = Mock()
        for approval in (None, f'alb-policy:{REVISION}', f'services:{"b" * 40}'):
            self.live.args.confirm_prod_sync = approval
            with self.assertRaises(up.AutomationError):
                self.live.sync_app('services', name, REVISION, request=True)
        self.live.args.confirm_prod_sync = f'secrets-prod:{REVISION}'
        with self.assertRaises(up.AutomationError):
            self.live.sync_app('secrets-prod', name, REVISION, request=True)
        self.live.run.assert_not_called()

    def test_no_approval_stops_before_registering_prod_secret_or_ingress(self):
        self.live.app = Mock(return_value=None)
        self.live.revision = Mock(return_value=REVISION)
        self.live.run = Mock()
        for key in ('secrets-prod', 'ingress'):
            step = next(s for s in lc.UP if s.key == key)
            self.assertEqual(self.live.advance(step, self.state, self.path), 'waiting')
            self.assertIn(f'--confirm-prod-sync {key}:{REVISION}', self.output.getvalue())
        self.live.run.assert_not_called()

    def test_approved_prod_multisource_sync_pins_every_revision_and_checks_resource_version(self):
        name = 'ureka-chat-eks-prod'
        self.live.args.confirm_prod_sync = f'services:{REVISION}'
        self.live.app = Mock(return_value=application(name))
        self.live.run = Mock()
        self.assertIsNone(self.live.sync_app('services', name, REVISION, request=True))
        command, body = self.live.run.call_args.args
        self.assertEqual(command[-5:], [name, '-n', 'argocd', '--type=json', '--patch-file=/dev/stdin'])
        test, update = json.loads(body)
        self.assertEqual(test, {'op': 'test', 'path': '/metadata/resourceVersion', 'value': '7'})
        self.assertEqual(update['value']['sync'], {'revisions': [REVISION, REVISION], 'syncStrategy': {'hook': {}}})

    def test_sync_request_preserves_application_sync_options(self):
        name = 'ureka-eks-secrets-prod'
        key = 'secrets-prod'
        self.live.args.confirm_prod_sync = f'{key}:{REVISION}'
        app = application(name)
        options = ['ServerSideApply=true', 'CreateNamespace=true']
        app['spec']['syncPolicy'] = {'syncOptions': options}
        self.live.app = Mock(return_value=app)
        self.live.run = Mock()

        self.assertIsNone(self.live.sync_app(key, name, REVISION, request=True))
        operation = json.loads(self.live.run.call_args.args[1])[1]['value']
        self.assertEqual(operation['sync'], {
            'revision': REVISION, 'syncStrategy': {'hook': {}}, 'syncOptions': options,
        })

        self.live.run.reset_mock()
        app['status']['operationState'] = {'phase': 'Succeeded', 'operation': operation}
        self.assertFalse(self.live.sync_app(key, name, REVISION, request=True))
        self.live.run.assert_not_called()

    def test_sync_request_omits_missing_or_empty_sync_options(self):
        name = 'ureka-eks-secrets-prod'
        key = 'secrets-prod'
        self.live.args.confirm_prod_sync = f'{key}:{REVISION}'
        for policy in ({}, {'syncOptions': []}):
            with self.subTest(policy=policy):
                app = application(name)
                app['spec']['syncPolicy'] = policy
                self.live.app = Mock(return_value=app)
                self.live.run = Mock()

                self.assertIsNone(self.live.sync_app(key, name, REVISION, request=True))
                operation = json.loads(self.live.run.call_args.args[1])[1]['value']
                self.assertNotIn('syncOptions', operation['sync'])

    def test_stale_comparison_and_different_target_are_not_synced(self):
        name = 'ureka-eks-secrets-prod'
        self.live.args.confirm_prod_sync = f'secrets-prod:{REVISION}'
        self.live.run = Mock()
        app = application(name)
        self.live.app = Mock(return_value=app)
        app['status']['sync']['revision'] = 'b' * 40
        self.assertFalse(self.live.sync_app('secrets-prod', name, REVISION, request=True))
        app['spec']['destination']['server'] = ENDPOINT
        with self.assertRaises(up.AutomationError):
            self.live.sync_app('secrets-prod', name, REVISION, request=True)
        self.live.run.assert_not_called()

    def test_prod_automatic_sync_configuration_is_rejected(self):
        name = 'ureka-eks-secrets-prod'
        app = application(name)
        app['spec']['syncPolicy'] = {'automated': {}}
        self.live.app = Mock(return_value=app)
        self.live.run = Mock()
        with self.assertRaises(up.AutomationError):
            self.live.sync_app('secrets-prod', name, REVISION)
        self.live.run.assert_not_called()

    def test_failed_sync_omits_application_message_and_does_not_retry(self):
        name = 'ureka-eks-secrets-dev'
        app = application(name, phase='Error')
        app['status']['operationState']['message'] = PASSWORD
        self.live.app = Mock(return_value=app)
        self.live.run = Mock()
        with self.assertRaisesRegex(up.AutomationError, 'Sync가 실패') as caught:
            self.live.wait_app('secrets-dev', name, REVISION)
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.live.run.assert_not_called()

    def test_poll_timeout_reports_measured_wait_and_does_not_repeat_sync(self):
        name = 'ureka-eks-secrets-prod'
        self.live.args.confirm_prod_sync = f'secrets-prod:{REVISION}'
        self.live.app = Mock(return_value=application(name))
        self.live.run = Mock()
        clock = Mock()
        clock.now = 0

        def sleep(seconds):
            clock.now += seconds

        with patch.object(up.time, 'monotonic', side_effect=lambda: clock.now), patch.object(up.time, 'sleep', side_effect=sleep):
            with self.assertRaisesRegex(up.AutomationError, '대기 시간 초과'):
                self.live.wait_app('secrets-prod', name, REVISION, request=True)
        self.assertEqual(self.live.poll_seconds, 3)
        self.live.run.assert_called_once()

    def test_poll_timeout_uses_stage_default_and_honors_override(self):
        for key, override, expected in (
            ('services', None, 1800),
            ('controllers', None, 600),
            ('services', 600, 600),
        ):
            with self.subTest(key=key, override=override):
                self.live.args.wait_timeout = override
                self.live.poll_seconds = 0.0
                current = 0

                def sleep(seconds):
                    nonlocal current
                    current += seconds

                with patch.object(up.time, 'monotonic', side_effect=lambda: current), patch.object(up.time, 'sleep', side_effect=sleep):
                    with self.assertRaisesRegex(up.AutomationError, '대기 시간 초과'):
                        self.live.wait(key, lambda: False)
                self.assertEqual(current, expected)
                self.assertEqual(self.live.poll_seconds, expected)

    def test_resume_observes_inflight_or_successful_sync_without_duplicate_patch(self):
        name = 'ureka-eks-secrets-prod'
        key = 'secrets-prod'
        self.live.args.confirm_prod_sync = f'{key}:{REVISION}'
        app = application(name)
        self.live.app = Mock(return_value=app)
        self.live.run = Mock()
        self.live.sync_app(key, name, REVISION, request=True)
        operation = json.loads(self.live.run.call_args.args[1])[1]['value']
        self.live.run.reset_mock()
        app['operation'] = operation
        self.assertFalse(self.live.sync_app(key, name, REVISION, request=True))
        del app['operation']
        app['status']['operationState'] = {'phase': 'Succeeded', 'operation': operation}
        self.assertFalse(self.live.sync_app(key, name, REVISION, request=True))
        app['status']['sync']['status'] = 'Synced'
        self.assertTrue(self.live.sync_app(key, name, REVISION, request=True))
        self.live.run.assert_not_called()

    def test_alb_policy_waits_for_compared_helm_parameters(self):
        name = 'ureka-eks-networkpolicy-prod'
        key = 'alb-policy'
        self.live.args.confirm_prod_sync = f'{key}:{REVISION}'
        old = [{'name': 'alb.enabled', 'value': 'false'}]
        new = [{'name': 'alb.enabled', 'value': 'true'}]
        app = application(name, parameters=old)
        self.live.app = Mock(return_value=app)
        self.live.run = Mock()
        self.assertFalse(self.live.sync_app(key, name, REVISION, request=True, parameters=new))
        app['spec']['source']['helm']['parameters'] = new
        self.assertFalse(self.live.sync_app(key, name, REVISION, request=True, parameters=new))
        self.live.run.assert_not_called()
        app['status']['sync']['comparedTo']['source']['helm']['parameters'] = new
        self.assertIsNone(self.live.sync_app(key, name, REVISION, request=True, parameters=new))
        self.live.run.assert_called_once()

    def test_alb_cidr_injection_also_waits_for_the_policy_approval(self):
        self.live.revision = Mock(return_value=REVISION)
        self.live.app = Mock(return_value=application('ureka-eks-root', parameters=[]))
        self.live.alb_cidrs = Mock(return_value=[])
        self.enterContext(patch.object(up, 'cidr_patch', return_value=[
            {'op': 'test'}, {'value': {'name': 'networkPolicy.alb.enabled', 'value': 'true'}}]))
        self.live.sync_app = Mock(return_value=False)
        self.live.run = Mock()
        step = next(s for s in lc.UP if s.key == 'alb-policy')
        with patch.object(lc.Live, 'execute') as inject:
            self.assertEqual(self.live.advance(step, self.state, self.path), 'waiting')
        inject.assert_not_called()
        self.live.run.assert_not_called()

    def test_services_resume_never_syncs_staged_alb_policy(self):
        self.live.app = Mock(return_value=application(
            'ureka-eks-root', parameters=[{'name': 'networkPolicy.alb.enabled', 'value': 'true'}]))
        self.live.sync_app = Mock(return_value=True)
        self.live.get = Mock(side_effect=lambda kind, *_: (
            {'spec': {'podSelector': {}, 'policyTypes': ['Ingress'], 'ingress': []}} if kind == 'networkpolicy'
            else {'metadata': {'generation': 1}, 'status': {
                'stableRS': 'hash', 'currentPodHash': 'hash', 'observedGeneration': '1'}}))
        self.assertTrue(self.live.services('services', REVISION))
        names = [call.args[1] for call in self.live.sync_app.call_args_list]
        self.assertIn('ureka-eks-networkpolicy-dev', names)
        self.assertNotIn('ureka-eks-networkpolicy-prod', names)

    def test_dev_auth_pause_stops_before_any_prod_sync(self):
        self.live.sync_app = Mock(return_value=True)
        self.live.get = Mock(return_value={'status': {'pauseConditions': [{}]}})
        self.assertFalse(self.live.services('services', REVISION))
        self.assertTrue(all(call.args[1].endswith('-dev') for call in self.live.sync_app.call_args_list))

    def test_dev_content_pause_is_reported_without_waiting_for_the_timeout(self):
        # 실제 sync_app을 쓴다. 앱이 Suspended여도 대기 제한까지 기다리지 않아야 한다.
        def app(name):
            found = application(name, status='Synced')
            if name == 'ureka-content-eks-dev':
                found['status']['health']['status'] = 'Suspended'
            return found

        done = {'metadata': {'generation': 1}, 'status': {
            'stableRS': 'hash', 'currentPodHash': 'hash', 'observedGeneration': '1'}}
        self.live.app = Mock(side_effect=app)
        self.live.run = Mock()
        self.live.get = Mock(side_effect=lambda kind, name, env: (
            {'status': {'pauseConditions': [{}]}} if name == 'ureka-content' else done))
        self.assertFalse(self.live.services('services', REVISION))
        self.assertIn('dev content 카나리가 멈췄습니다', self.output.getvalue())
        self.assertNotIn('dev auth 카나리', self.output.getvalue())
        self.assertEqual(self.live.poll_seconds, 0)
        self.assertTrue(all(call.args[0].endswith('-dev') for call in self.live.app.call_args_list))
        self.live.run.assert_not_called()

    def test_canary_services_match_the_environment_values(self):
        for env in ('dev', 'prod'):
            enabled = []
            for service in lc.env_services(env):
                values = lc.ROOT / f'environments/eks/{env}/ureka-{service}.yaml'
                if REAL_RUN(['yq', '.rollout.enabled', str(values)], check=True,
                            capture_output=True, text=True).stdout.strip() == 'true':
                    enabled.append(service)
            self.assertEqual(sorted(enabled), sorted(lc.CANARY_SERVICES[env]))

    def test_services_wait_only_for_apps_the_chart_creates(self):
        self.live.app = Mock(return_value=application('ureka-eks-root', parameters=[]))
        self.live.sync_app = Mock(return_value=True)
        self.live.get = Mock(return_value={'metadata': {'generation': 1}, 'status': {
            'stableRS': 'hash', 'currentPodHash': 'hash', 'observedGeneration': '1'}})
        self.assertTrue(self.live.services('services', REVISION))
        names = [call.args[1] for call in self.live.sync_app.call_args_list]
        self.assertIn('ureka-agent-eks-dev', names)
        # agent는 dev와 prod에 있다(argocd/eks/apps/values.yaml의 envs와 lifecycle.SERVICE_ENVS가 같아야 한다)
        self.assertIn('ureka-agent-eks-prod', names)
        self.assertIn('ureka-agent-eks-prod', up.PROD_APPS['services'])
        self.assertIn('ureka-agent-eks-prod', up.GIT_APPS)
        self.assertIn('ureka-agent-eks-prod', lc.SHUTDOWN_APPS)
        self.assertIn('ureka-agent-eks-dev', lc.SHUTDOWN_APPS)

    def test_services_do_not_finish_while_dev_agent_is_pending(self):
        self.live.sync_app = Mock(side_effect=lambda key, name, *_, **__: name != 'ureka-agent-eks-dev')
        self.live.app = Mock(return_value=application('ureka-eks-root', parameters=[]))
        # auth는 준비된 상태로 둔다. 멈추는 이유가 agent 하나여야 한다.
        self.live.get = Mock(return_value={'metadata': {'generation': 1}, 'status': {
            'stableRS': 'hash', 'currentPodHash': 'hash', 'observedGeneration': '1'}})
        waited = []
        wait_app = self.live.wait_app
        self.live.wait_app = lambda key, name, *a, **k: (waited.append(name), wait_app(key, name, *a, **k))[1]
        with self.assertRaisesRegex(up.AutomationError, 'services 대기 시간 초과'):
            self.live.services('services', REVISION)
        self.assertEqual(waited[-1], 'ureka-agent-eks-dev')
        self.assertTrue(all(call.args[1].endswith('-dev') for call in self.live.sync_app.call_args_list))

    def test_service_environments_match_the_apps_chart(self):
        services = json.loads(REAL_RUN(['yq', '-o=json', '.services', str(lc.ROOT / 'argocd/eks/apps/values.yaml')],
                                       check=True, capture_output=True, text=True).stdout)
        for env in ('dev', 'prod'):
            self.assertEqual(sorted(s['name'] for s in services if env in s.get('envs', (env,))),
                             sorted(lc.env_services(env)))

    def test_kubeconfig_update_checks_aws_state_preview_and_existing_alias(self):
        self.live.cluster = Mock(return_value={'name': CLUSTER, 'arn': ARN, 'status': 'ACTIVE', 'endpoint': ENDPOINT})
        self.live.outputs = Mock(return_value={'cluster_name': CLUSTER, 'cluster_endpoint': ENDPOINT})
        candidate = 'private-kubeconfig-candidate'
        view = {'current-context': CLUSTER,
                'contexts': [{'name': CLUSTER, 'context': {'cluster': ARN}}],
                'clusters': [{'name': ARN, 'cluster': {'server': ENDPOINT}}]}
        self.live.run = Mock(side_effect=['{}', candidate, json.dumps(view), ''])
        self.live.update_context()
        calls = self.live.run.call_args_list
        self.assertIn('--dry-run', calls[1].args[0])
        self.assertEqual(calls[2].args[1], candidate)
        self.assertNotIn('--dry-run', calls[3].args[0])
        self.live.destination.assert_called_once()
        self.assertNotIn(candidate, self.output.getvalue())

        self.live.run = Mock(return_value=json.dumps({'contexts': [{'name': CLUSTER, 'context': {'cluster': 'other'}}]}))
        with self.assertRaises(up.AutomationError):
            self.live.update_context()
        self.live.run.assert_called_once()

    def test_foreign_cloud_state_or_preview_never_rewrites_kubeconfig(self):
        cluster = {'name': CLUSTER, 'arn': ARN, 'status': 'ACTIVE', 'endpoint': ENDPOINT}
        self.live.cluster = Mock(return_value=cluster)
        self.live.outputs = Mock(return_value={'cluster_name': CLUSTER, 'cluster_endpoint': 'https://other.example.invalid'})
        self.live.run = Mock()
        with self.assertRaises(up.AutomationError):
            self.live.update_context()
        self.live.run.assert_not_called()

        self.live.outputs.return_value['cluster_endpoint'] = ENDPOINT
        bad_preview = {'current-context': CLUSTER, 'contexts': [{'name': CLUSTER, 'context': {'cluster': ARN}}],
                       'clusters': [{'name': ARN, 'cluster': {'server': 'https://other.example.invalid'}}]}
        self.live.run.side_effect = ['{}', 'candidate', json.dumps(bad_preview)]
        with self.assertRaises(lc.SafeError):
            self.live.update_context()
        self.assertEqual(self.live.run.call_count, 3)
        self.live.destination.assert_not_called()

    def test_initial_password_only_uses_stdin_and_deletes_after_keychain_success(self):
        self.live.get = Mock(return_value={'exists': True})
        secret = {'metadata': {'uid': 'uid', 'resourceVersion': '8'},
                  'data': {'password': base64.b64encode(PASSWORD.encode()).decode()}}
        self.live.run = Mock(side_effect=[json.dumps(secret), '', ''])
        with patch.object(up.sys, 'platform', 'darwin'):
            self.assertFalse(self.live.retire_initial_admin())
        _, save_call, delete_call = self.live.run.call_args_list
        self.assertEqual(save_call.args[1], PASSWORD)
        self.assertNotIn(PASSWORD, str(save_call.args[0]))
        self.assertEqual(json.loads(delete_call.args[1])['preconditions'], secret['metadata'])
        self.assertNotIn(PASSWORD, str(delete_call))
        self.assertNotIn(PASSWORD, self.output.getvalue())
        self.assertNotIn(PASSWORD, self.errors.getvalue())

        self.live.run = Mock(side_effect=[json.dumps(secret), up.AutomationError('private storage failed')])
        with patch.object(up.sys, 'platform', 'darwin'), self.assertRaises(up.AutomationError):
            self.live.retire_initial_admin()
        self.assertEqual(self.live.run.call_count, 2)

    def prepare_resume(self, condition):
        self.enterContext(patch.object(lc, 'ROOT', self.fixture_root))
        chosen = next(step for step in lc.UP if step.key == 'controllers')
        self.enterContext(patch.object(lc, 'UP', (chosen,)))
        self.live.identity = Mock()
        self.live.binding = Mock(return_value=self.state['binding'])
        self.live.revision = Mock(return_value=REVISION)
        self.live.app = Mock(return_value={})
        self.live.wait_app = Mock()
        self.live.check = Mock(return_value=True)
        self.live.retire_initial_admin = condition
        self.enterContext(patch.object(up, 'AutomatedUp', return_value=self.live))
        self.enterContext(patch.dict(os.environ, {
            'UREKA_EXPECTED_ACCOUNT_ID': ACCOUNT, 'UREKA_OPS_PROFILE': 'fixture',
            'UREKA_CURRENT_IPV4': '203.0.113.8',
        }))
        self.path = self.fixture_root / '.local/eks' / ('up-' + RUN_ID) / 'state.json'
        return ['up', '--automate-up', '--confirm-cluster', CLUSTER, '--run-id', RUN_ID]

    def test_sso_expiry_and_resume_keep_state_and_hide_raw_error(self):
        def expired():
            self.live.run(['aws', 'sts', 'get-caller-identity'])

        self.process.side_effect = None
        self.process.return_value = subprocess.CompletedProcess(['aws'], 1, '', f'InvalidGrantException {PASSWORD} {ARN}')
        command = self.prepare_resume(Mock(side_effect=expired))
        self.assertEqual(lc.main(command), 1)
        self.assertIn(f'--run-id {RUN_ID}', self.errors.getvalue())
        initial = self.path.read_text()
        self.assertEqual(json.loads(initial)['steps']['controllers']['result'], 'failed')
        self.live.retire_initial_admin.side_effect = None
        self.live.retire_initial_admin.return_value = True
        self.assertEqual(lc.main(command), 0)
        state = json.loads(self.path.read_text())
        self.assertEqual(state['started'], json.loads(initial)['started'])
        self.assertEqual([a['result'] for a in state['steps']['controllers']['attempts']], ['failed', 'success'])
        for sensitive in (PASSWORD, ACCOUNT, ARN):
            self.assertNotIn(sensitive, self.path.read_text() + self.errors.getvalue() + self.output.getvalue())

    def test_interrupted_poll_resumes_through_same_lifecycle_state(self):
        command = self.prepare_resume(Mock(side_effect=[KeyboardInterrupt(), True]))
        self.assertEqual(lc.main(command), 1)
        self.assertEqual(lc.main(command), 0)
        state = json.loads(self.path.read_text())
        self.assertEqual([a['result'] for a in state['steps']['controllers']['attempts']], ['failed', 'success'])

    def test_legacy_path_never_instantiates_automation(self):
        with patch.object(up, 'AutomatedUp') as automated, patch.object(lc, 'Live') as live, \
                patch.object(lc, 'workflow', return_value=2) as workflow, \
                patch.dict(lc.os.environ, {'UREKA_EXPECTED_ACCOUNT_ID': ACCOUNT, 'UREKA_OPS_PROFILE': 'fixture',
                                           'UREKA_CURRENT_IPV4': '203.0.113.8'}):
            self.assertEqual(lc.main(['up', '--execute', 'infra']), 2)
        automated.assert_not_called()
        workflow.assert_called_once()
        self.assertIs(workflow.call_args.args[1], live.return_value)
        self.assertEqual(workflow.call_args.args[0].execute, 'infra')

    def test_cli_rejects_incompatible_automation_arguments(self):
        for argv, message in (
            (['down'], '--automate-up은 up에서만'),
            (['up', '--execute', 'infra'], '--automate-up은 up에서만'),
            (['up', '--confirm', 'fixture'], '--automate-up은 up에서만'),
            (['up', '--confirm-prod-sync', 'services:invalid'], '자동화 단계:40자리 Git 커밋'),
            (['up', '--wait-timeout', '0'], '--wait-timeout은 1~3600초'),
            (['up', '--wait-timeout', '-1'], '--wait-timeout은 1~3600초'),
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as result:
                    lc.main([*argv, '--automate-up'])
                self.assertEqual(result.exception.code, 2)
                self.assertIn(message, errors.getvalue())
        self.process.assert_not_called()

    def test_plan_only_does_not_instantiate_live_or_write_state(self):
        with patch.object(up, 'AutomatedUp') as automated, patch.object(lc, 'Live') as live:
            self.assertEqual(lc.main(['up', '--automate-up', '--plan-only']), 0)
        automated.assert_not_called()
        live.assert_not_called()
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    main()
