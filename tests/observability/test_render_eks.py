"""EKS 관측 설정(gitops#37) 오프라인 검사. helm과 PyYAML만 쓴다. 클러스터에 접근하지 않는다."""
import importlib.util
import re
from pathlib import Path
import subprocess
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = 'charts/ureka-observability'
VALUES = 'environments/eks/observability/values.yaml'
EC2_VALUES = 'environments/ec2/observability/values.yaml'
APP = 'argocd/eks/observability-app.yaml'
STORAGE_DIR = 'environments/eks/observability/storageclass'
NAMESPACE = 'monitoring'
APP_NAMESPACE = 'dev'
# metrics.enabled(백엔드 차트 스위치)는 auth·content만 받는다. chat은 env의 전용 Secret 참조로 읽는다.
HTTP_METRICS_SERVICES = ('auth', 'content')
RESTRICTED = {f'pod-security.kubernetes.io/{k}': 'restricted' for k in ('enforce', 'audit', 'warn')}

_spec = importlib.util.spec_from_file_location('prepare_metrics_tokens', ROOT / 'scripts/eks/prepare_metrics_tokens.py')
TOKEN_TOOL = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(TOKEN_TOOL)

def load(path):
    return yaml.safe_load((ROOT / path).read_text())

# EKS 값은 다섯 서비스를 모두 수집한다. 켠 수집의 키는 필수 마운트라, 토큰 Secret 6개가 없으면 Prometheus가 뜨지 못한다.
COLLECTED = list(TOKEN_TOOL.SERVICES)

class EksObservability(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        out = subprocess.check_output(['helm', 'template', 'ureka-observability', CHART, '-n', NAMESPACE, '-f', VALUES], cwd=ROOT, text=True)
        cls.docs = [d for d in yaml.safe_load_all(out) if d]
        cls.app = load(APP)
        cls.storage = load(f'{STORAGE_DIR}/gp3.yaml')

    def kind(self, kind):
        return [d for d in self.docs if d['kind'] == kind]

    def test_app_is_manual_and_points_at_chart_values_and_storage(self):
        spec = self.app['spec']
        self.assertEqual(spec['project'], 'default')
        self.assertEqual(spec['destination'], {'server': 'https://kubernetes.default.svc', 'namespace': NAMESPACE})
        self.assertNotIn('automated', spec['syncPolicy'])
        self.assertEqual(spec['syncPolicy']['managedNamespaceMetadata']['labels'], RESTRICTED)
        chart, storage = spec['sources']
        self.assertEqual(chart['path'], CHART)
        for value_file in chart['helm']['valueFiles']:
            self.assertEqual((ROOT / CHART / value_file).resolve(), ROOT / VALUES)
        self.assertEqual(storage['path'], STORAGE_DIR)
        for source in spec['sources']:
            self.assertEqual(source['repoURL'], 'https://github.com/kdt-ureka/ureka-gitops.git')
            self.assertEqual(source['targetRevision'], 'main')
        # Argo CD는 이 폴더의 모든 yaml을 그대로 적용한다. StorageClass 하나만 있어야 한다.
        self.assertEqual([p.name for p in (ROOT / STORAGE_DIR).iterdir()], ['gp3.yaml'])

    def test_storage_class_is_encrypted_gp3_bound_after_scheduling(self):
        sc = self.storage
        self.assertEqual((sc['kind'], sc['provisioner']), ('StorageClass', 'ebs.csi.aws.com'))
        self.assertEqual(sc['parameters']['type'], 'gp3')
        self.assertEqual(sc['parameters']['encrypted'], 'true')
        self.assertEqual(sc['volumeBindingMode'], 'WaitForFirstConsumer')
        self.assertEqual(sc['reclaimPolicy'], 'Delete')
        self.assertNotIn('annotations', sc['metadata'])  # 클러스터 기본 클래스로 만들지 않는다.
        pvcs = self.kind('PersistentVolumeClaim')
        self.assertEqual(len(pvcs), 2)
        for pvc in pvcs:
            self.assertEqual(pvc['spec']['storageClassName'], sc['metadata']['name'])

    def test_app_metrics_on_touches_only_monitoring_and_dev(self):
        # 앱 지표는 dev만. prod에는 아무것도 만들지 않는다.
        outside = [d for d in self.docs if d['metadata'].get('namespace', NAMESPACE) != NAMESPACE]
        self.assertEqual({d['metadata']['namespace'] for d in outside}, {APP_NAMESPACE})
        self.assertEqual(sorted((d['kind'], d['metadata']['name']) for d in outside), [
            ('NetworkPolicy', 'obs-agent-metrics'), ('NetworkPolicy', 'obs-auth-metrics'), ('NetworkPolicy', 'obs-chat-metrics'), ('NetworkPolicy', 'obs-content-metrics'),
            ('NetworkPolicy', 'obs-recommend-metrics'), ('Role', 'ureka-observability-discovery'), ('RoleBinding', 'ureka-observability-discovery')])
        self.assertFalse(self.kind('Secret') + self.kind('Ingress'))  # 토큰 Secret은 Git·차트에 없다.
        for policy in (d for d in outside if d['kind'] == 'NetworkPolicy'):
            (rule,) = policy['spec']['ingress']
            # auth·content는 관리 포트 9091. chat(8080)과 recommend(8000)는 관리 포트가 없어 업무 포트(/internal/v1/metrics)다.
            port = {'obs-chat-metrics': 8080, 'obs-recommend-metrics': 8000, 'obs-agent-metrics': 8080}.get(policy['metadata']['name'], 9091)
            self.assertEqual(rule['ports'], [{'protocol': 'TCP', 'port': port}])
            self.assertEqual(rule['from'], [{
                'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': NAMESPACE}},
                'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'obs-prometheus'}}}])
        for binding in self.kind('ClusterRoleBinding') + self.kind('RoleBinding'):
            for subject in binding['subjects']:
                self.assertEqual(subject['namespace'], NAMESPACE)

    def test_app_metrics_scrape_dev_auth_content_and_chat_with_the_prepared_token_secret(self):
        cfg = next(d for d in self.kind('ConfigMap') if d['metadata']['name'] == 'obs-prometheus')
        jobs = {j['job_name']: j for j in yaml.safe_load(cfg['data']['prometheus.yml'])['scrape_configs']}
        self.assertEqual(set(jobs), {'prometheus', 'kube-state-metrics', 'kubelet-cadvisor', 'ureka-auth', 'ureka-content', 'ureka-chat', 'ureka-recommend', 'ureka-agent'})
        for name in ('auth', 'content'):
            job = jobs[f'ureka-{name}']
            self.assertEqual(job['kubernetes_sd_configs'][0]['namespaces'], {'names': [APP_NAMESPACE]})
            self.assertEqual(job['http_headers']['X-Internal-Token']['files'], [f'/etc/metrics-tokens/{name}'])

    def test_chat_scrape_when_enabled_uses_its_own_bearer_token(self):
        # EKS 값이 chat 수집을 켠 상태에서도, 명시적으로 켠 렌더(--set)와 같은 설정이 나오는지 확인한다.
        out = subprocess.check_output(['helm', 'template', 'ureka-observability', CHART, '-n', NAMESPACE, '-f', VALUES,
                                       '--set', 'appMetrics.chatEnabled=true'], cwd=ROOT, text=True)
        docs = [d for d in yaml.safe_load_all(out) if d]
        cfg = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'obs-prometheus')
        chat = {j['job_name']: j for j in yaml.safe_load(cfg['data']['prometheus.yml'])['scrape_configs']}['ureka-chat']
        # chat은 지표 전용 토큰을 Bearer로 보낸다(ureka-chat#70). 업무용 X-Internal-Token은 쓰지 않는다.
        self.assertEqual(chat['metrics_path'], '/internal/v1/metrics')
        self.assertEqual(chat['authorization'], {'type': 'Bearer', 'credentials_file': '/etc/metrics-tokens/chat'})
        self.assertNotIn('http_headers', chat)
        self.assertEqual(chat['kubernetes_sd_configs'][0]['namespaces'], {'names': [APP_NAMESPACE]})
        prometheus = next(d for d in docs if d['kind'] in ('Deployment', 'StatefulSet') and d['metadata']['name'] == 'obs-prometheus')
        tokens = next(v for v in prometheus['spec']['template']['spec']['volumes'] if v['name'] == 'tokens')
        self.assertEqual([i['key'] for i in tokens['secret']['items']], COLLECTED)
        policy = {(d['kind'], d['metadata']['name']) for d in docs if d['metadata'].get('namespace') == APP_NAMESPACE}
        self.assertIn(('NetworkPolicy', 'obs-chat-metrics'), policy)
        # scripts/eks/prepare_metrics_tokens.py가 만드는 Secret 이름·키와 같아야 한다.
        prometheus = next(d for d in self.docs if d['kind'] in ('Deployment', 'StatefulSet') and d['metadata']['name'] == 'obs-prometheus')
        tokens = next(v for v in prometheus['spec']['template']['spec']['volumes'] if v['name'] == 'tokens')
        self.assertEqual(tokens['secret']['secretName'], TOKEN_TOOL.COLLECTOR[1])
        # chat 수집이 켜져 있어 collector의 chat 키가 필수 마운트다(구 3개 Secret이면 Prometheus가 뜨지 못한다. README 순서).
        self.assertEqual([i['key'] for i in tokens['secret']['items']], COLLECTED)
        self.assertEqual(TOKEN_TOOL.COLLECTOR[0], NAMESPACE)

    def test_recommend_scrape_can_be_turned_off(self):
        out = subprocess.check_output(['helm', 'template', 'ureka-observability', CHART, '-n', NAMESPACE, '-f', VALUES,
                                       '--set', 'appMetrics.recommendEnabled=false'], cwd=ROOT, text=True)
        docs = [d for d in yaml.safe_load_all(out) if d]
        self.assertNotIn(('NetworkPolicy', 'obs-recommend-metrics'), {(d['kind'], d['metadata']['name']) for d in docs})
        cfg = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'obs-prometheus')
        # 설정 파일의 주석에는 이슈 번호로 이름이 나오므로 글자 검색이 아니라 수집 대상 이름을 본다.
        jobs = [j['job_name'] for j in yaml.safe_load(cfg['data']['prometheus.yml'])['scrape_configs']]
        self.assertNotIn('ureka-recommend', jobs)

    def test_agent_scrape_uses_its_own_bearer_token(self):
        cfg = next(d for d in self.kind('ConfigMap') if d['metadata']['name'] == 'obs-prometheus')
        job = {j['job_name']: j for j in yaml.safe_load(cfg['data']['prometheus.yml'])['scrape_configs']}['ureka-agent']
        self.assertEqual(job['metrics_path'], '/internal/v1/metrics')
        self.assertEqual(job['authorization'], {'type': 'Bearer', 'credentials_file': '/etc/metrics-tokens/agent'})
        env = {e['name']: e for e in load('environments/base/ureka-agent.yaml')['env']}
        self.assertEqual(env['AGENT_METRICS_TOKEN']['valueFrom']['secretKeyRef'],
                         {'name': 'ureka-agent-metrics', 'key': TOKEN_TOOL.APP_KEYS['agent'], 'optional': True})

    def test_agent_metrics_policy_needs_the_agent_in_that_environment(self):
        def names(*sets):
            args = [a for s in sets for a in ('--set', s)]
            out = subprocess.check_output(['helm', 'template', 'np', 'charts/ureka-networkpolicy', '-n', 'dev',
                                           '--set', 'metrics.enabled=true', *args], cwd=ROOT, text=True)
            return {d['metadata']['name'] for d in yaml.safe_load_all(out) if d}
        self.assertIn('metrics-ureka-agent', names('metrics.agentEnabled=true', 'agent.enabled=true'))
        self.assertNotIn('metrics-ureka-agent', names('metrics.agentEnabled=true', 'agent.enabled=false'))
        self.assertNotIn('metrics-ureka-agent', names('metrics.agentEnabled=false', 'agent.enabled=true'))

    def test_apps_turn_metrics_on_for_dev_only(self):
        out = subprocess.check_output(['helm', 'template', 'apps', 'argocd/eks/apps', '--set',
                                       'ecrRegistry=000000000000.dkr.ecr.ap-northeast-2.amazonaws.com'], cwd=ROOT, text=True)
        apps = {d['metadata']['name']: d for d in yaml.safe_load_all(out) if d and d['kind'] == 'Application'}
        def param(app, name):
            sources = app['spec'].get('sources') or [app['spec']['source']]
            return [p['value'] for s in sources for p in s.get('helm', {}).get('parameters', []) if p['name'] == name]
        for env, expected in (('dev', 'true'), ('prod', 'false')):
            for service in HTTP_METRICS_SERVICES:
                self.assertEqual(param(apps[f'ureka-{service}-eks-{env}'], 'metrics.enabled'), [expected])
            policy = apps[f'ureka-eks-networkpolicy-{env}']
            self.assertEqual(param(policy, 'metrics.enabled'), [expected])
            self.assertEqual(param(policy, 'metrics.chatEnabled'), [expected])  # prod에는 지표 정책을 만들지 않는다
            self.assertEqual(param(policy, 'metrics.recommendEnabled'), [expected])
            self.assertEqual(param(policy, 'metrics.agentEnabled'), [expected])
        for name, app in apps.items():  # auth·content 말고는 지표 스위치를 받지 않는다.
            if 'networkpolicy' not in name and not any(f'ureka-{s}-eks-' in name for s in HTTP_METRICS_SERVICES):
                self.assertEqual(param(app, 'metrics.enabled'), [], name)

    def test_apps_recommend_policy_opens_dev_only_when_enabled(self):
        out = subprocess.check_output(['helm', 'template', 'apps', 'argocd/eks/apps', '--set',
                                       'ecrRegistry=000000000000.dkr.ecr.ap-northeast-2.amazonaws.com', '--set',
                                       'networkPolicy.metrics.recommendEnabled=true'], cwd=ROOT, text=True)
        apps = {d['metadata']['name']: d for d in yaml.safe_load_all(out) if d and d['kind'] == 'Application'}
        for env, expected in (('dev', 'true'), ('prod', 'false')):
            app = apps[f'ureka-eks-networkpolicy-{env}']
            sources = app['spec'].get('sources') or [app['spec']['source']]
            values = [p['value'] for s in sources for p in s.get('helm', {}).get('parameters', [])
                      if p['name'] == 'metrics.recommendEnabled']
            self.assertEqual(values, [expected], env)

    def test_backend_reads_the_prepared_token_secret(self):
        for service in HTTP_METRICS_SERVICES:
            out = subprocess.check_output(['helm', 'template', service, 'charts/ureka-backend',
                                           '-f', f'environments/base/ureka-{service}.yaml', '-f', f'environments/eks/dev/ureka-{service}.yaml',
                                           '--set', 'image.registry=000000000000.dkr.ecr.ap-northeast-2.amazonaws.com',
                                           '--set', 'metrics.enabled=true'], cwd=ROOT, text=True)
            refs = [e['valueFrom']['secretKeyRef'] for d in yaml.safe_load_all(out) if d and d['kind'] in ('Deployment', 'Rollout')
                    for c in d['spec']['template']['spec']['containers'] for e in c.get('env', []) if e['name'] == TOKEN_TOOL.APP_KEYS[service]]
            self.assertEqual(refs, [{'name': f'ureka-{service}-metrics', 'key': TOKEN_TOOL.APP_KEYS[service]}])
            self.assertIn((TOKEN_TOOL.APP_NS, f'ureka-{service}-metrics'), TOKEN_TOOL.TARGETS)

    def test_alertmanager_sends_to_discord_with_secret_outside_git(self):
        values = {**load(f'{CHART}/values.yaml')['alertmanager'], **load(VALUES)['alertmanager']}
        self.assertTrue(values['enabled'])
        self.assertRegex(values['digest'], r'^sha256:[0-9a-f]{64}$')
        am = next(d for d in self.kind('Deployment') if d['metadata']['name'] == 'obs-alertmanager')
        spec = am['spec']['template']['spec']
        (container,) = spec['containers']
        self.assertEqual(container['image'], f"prom/alertmanager:{values['tag']}@{values['digest']}")
        self.assertEqual(container['securityContext']['readOnlyRootFilesystem'], True)
        self.assertEqual(spec['automountServiceAccountToken'], False)
        self.assertIn('--cluster.listen-address=', container['args'])  # 복제본 하나라 gossip 포트를 열지 않는다.
        # 웹훅 주소는 Git·차트에 없다. 사람이 만든 Secret을 파일로 읽는다(Secret이 없으면 이 Pod만 대기한다).
        webhook = next(v for v in spec['volumes'] if v['name'] == 'webhook')
        self.assertEqual(webhook['secret']['secretName'], values['discordSecret'])
        self.assertEqual([i['key'] for i in webhook['secret']['items']], ['webhook_url'])
        self.assertFalse(self.kind('Secret'))
        cfg = next(d for d in self.kind('ConfigMap') if d['metadata']['name'] == 'obs-alertmanager')
        config = yaml.safe_load(cfg['data']['alertmanager.yml'])
        (discord,) = config['receivers'][0]['discord_configs']
        self.assertEqual(discord['webhook_url_file'], '/etc/alertmanager/secrets/webhook_url')
        self.assertNotIn('webhook_url', discord)  # 주소를 설정 파일에 직접 쓰지 않는다.
        self.assertIn('or .Annotations.summary .Labels.alertname', discord['message'])  # 요약이 없는 알림도 이름은 보인다.
        # Prometheus는 이 Alertmanager로 알림을 보낸다. 들어오는 연결은 Prometheus만 허용한다.
        prom = next(d for d in self.kind('ConfigMap') if d['metadata']['name'] == 'obs-prometheus')
        alerting = yaml.safe_load(prom['data']['prometheus.yml'])['alerting']['alertmanagers']
        self.assertEqual(alerting[0]['static_configs'][0]['targets'], [f"obs-alertmanager:{values['port']}"])
        policy = next(d for d in self.kind('NetworkPolicy') if d['metadata']['name'] == 'obs-prometheus-to-alertmanager')
        (rule,) = policy['spec']['ingress']
        self.assertEqual(rule['from'], [{'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'obs-prometheus'}}}])
        self.assertEqual(rule['ports'], [{'protocol': 'TCP', 'port': values['port']}])

    def test_ci_installs_the_amtool_that_matches_the_alertmanager_image_tag(self):
        # CI의 amtool 버전이 배포할 Alertmanager 이미지 태그와 어긋나면 다른 버전 기준으로 설정을 검사하게 된다.
        tag = load(f'{CHART}/values.yaml')['alertmanager']['tag']
        workflow = (ROOT / '.github/workflows/helm.yml').read_text()
        version = tag.lstrip('v')
        self.assertIn(f'alertmanager/releases/download/{tag}/alertmanager-{version}.linux-amd64.tar.gz', workflow)
        self.assertRegex(workflow, r'echo "[0-9a-f]{64}  \$RUNNER_TEMP/alertmanager\.tar\.gz" \| sha256sum -c -')
        self.assertIn(f'AMTOOL=$RUNNER_TEMP/alertmanager-{version}.linux-amd64/amtool', workflow)

    def test_alertmanager_is_off_by_default(self):
        # EC2 값은 Alertmanager를 켜지 않는다. 켜지 않은 환경의 렌더에는 아무것도 생기지 않는다.
        out = subprocess.check_output(['helm', 'template', 'ureka-observability', CHART, '-n', 'observability', '-f', EC2_VALUES], cwd=ROOT, text=True)
        names = [d['metadata']['name'] for d in yaml.safe_load_all(out) if d]
        self.assertFalse([n for n in names if 'alertmanager' in n])
        prom = next(d for d in yaml.safe_load_all(out) if d and d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'obs-prometheus')
        self.assertNotIn('alerting', yaml.safe_load(prom['data']['prometheus.yml']))

    def test_chat_reads_its_own_metrics_token_not_the_business_token(self):
        for values in ('environments/base/ureka-chat.yaml', 'environments/base/ureka-chat-worker.yaml'):
            env = {e['name']: e for e in load(ROOT / values)['env']}
            ref = env['CHAT_METRICS_TOKEN']['valueFrom']['secretKeyRef']
            # Secret이 아직 없어도 Pod는 뜬다(비면 엔드포인트가 401로 닫혀 있다). 값은 업무용 토큰과 다른 Secret이다.
            self.assertEqual(ref, {'name': 'ureka-chat-metrics', 'key': TOKEN_TOOL.APP_KEYS['chat'], 'optional': True})
            self.assertNotEqual(ref['name'], env['INTERNAL_SERVICE_TOKEN']['valueFrom']['secretKeyRef']['name'])
        self.assertIn((TOKEN_TOOL.APP_NS, 'ureka-chat-metrics'), TOKEN_TOOL.TARGETS)
        self.assertEqual(TOKEN_TOOL.APP_KEYS['chat'], 'CHAT_METRICS_TOKEN')

    def test_images_and_resources_match_ec2(self):
        # 같은 승인 이미지·자원 예산(250m·1024Mi)을 쓴다. 한쪽만 올리면 여기서 걸린다.
        self.assertEqual(load(VALUES)['components'], load(EC2_VALUES)['components'])
        self.assertTrue(load(VALUES)['appMetrics']['enabled'])
        self.assertTrue(load(VALUES)['appMetrics']['chatEnabled'])

    def test_fast_availability_rules_are_eks_dev_only(self):
        prom = next(d for d in self.kind('ConfigMap') if d['metadata']['name'] == 'obs-prometheus')['data']
        config = yaml.safe_load(prom['prometheus.yml'])
        self.assertEqual(config['global'], {'scrape_interval': '30s', 'evaluation_interval': '30s'})
        self.assertEqual(set(config['rule_files']), {
            '/etc/prometheus/rules.yml', '/etc/prometheus/dev-availability-rules.yml'})
        for job in config['scrape_configs']:
            if job['job_name'] == 'kube-state-metrics':
                self.assertEqual(job['scrape_interval'], '10s')
            else:
                self.assertNotIn('scrape_interval', job)
        group, = yaml.safe_load(prom['dev-availability-rules.yml'])['groups']
        self.assertEqual(group['interval'], '10s')
        record, alert = group['rules']
        self.assertEqual(alert['alert'], 'DevServiceUnavailable')
        self.assertEqual(alert['labels'], {'namespace': 'dev', 'severity': 'critical'})
        self.assertEqual(alert['for'], '10s')
        self.assertEqual(alert['keep_firing_for'], '1m')
        expected = {load(f'environments/base/ureka-{release}.yaml')['name']
                    for svc in load('argocd/eks/apps/values.yaml')['services']
                    if 'dev' in svc.get('envs', ['dev'])
                    for release in svc['releases']}
        expected.add('redis')
        self.assertEqual(set(re.findall(r'absent\(ureka:dev_ready_pods:count\{service="([^"]+)"\}\)', alert['expr'])), expected)
        match = re.search(r'owner_name=~"\(([^"]+)\)-\[\^-\]\+"', record['expr'])
        self.assertIsNotNone(match)
        self.assertEqual(set(match.group(1).split('|')), expected)
        self.assertIn('namespace="dev"', record['expr'])
        self.assertIn('owner_kind="ReplicaSet"', record['expr'])
        self.assertIn('owner_is_controller="true"', record['expr'])
        self.assertIn('kube_pod_deletion_timestamp', record['expr'])

        out = subprocess.check_output(['helm', 'template', 'ureka-observability', CHART,
                                      '-n', 'observability', '-f', EC2_VALUES],
                                      cwd=ROOT, text=True)
        ec2 = next(d for d in yaml.safe_load_all(out) if d and d['kind'] == 'ConfigMap'
                   and d['metadata']['name'] == 'obs-prometheus')['data']
        self.assertNotIn('dev-availability-rules.yml', ec2)
        ec2config = yaml.safe_load(ec2['prometheus.yml'])
        self.assertEqual(ec2config['rule_files'], ['/etc/prometheus/rules.yml'])
        self.assertTrue(all('scrape_interval' not in j for j in ec2config['scrape_configs']))

    def test_fast_availability_routing_does_not_change_other_alerts(self):
        cfg = next(d for d in self.kind('ConfigMap') if d['metadata']['name'] == 'obs-alertmanager')
        config = yaml.safe_load(cfg['data']['alertmanager.yml'])
        route = config['route']
        self.assertEqual(route['group_wait'], '30s')
        self.assertEqual(route['group_interval'], '5m')
        fast, critical = route['routes']
        self.assertEqual(fast['matchers'], ['alertname="DevServiceUnavailable"'])
        self.assertEqual(fast['group_by'], ['alertname', 'namespace', 'service'])
        self.assertEqual(fast['group_wait'], '0s')
        self.assertEqual(fast['group_interval'], '30s')
        self.assertEqual(critical['matchers'], ['severity="critical"'])
        self.assertEqual(critical['group_wait'], '10s')
        self.assertEqual(critical['repeat_interval'], '1h')
        self.assertIn('.Labels.service', config['receivers'][0]['discord_configs'][0]['message'])

    def test_rules_only_use_kube_state_metrics_that_are_collected_and_allowed(self):
        # 규칙이 쓰는 kube_* 지표의 종류(pod·node·deployment)가 kube-state-metrics 수집 인자와 RBAC에 모두 있어야 한다.
        # 규칙 시험은 가짜 시계열을 직접 넣으므로, 수집이 빠져도 통과한다. 여기서 막는다.
        rules = [load(f'{CHART}/files/{name}') for name in ('rules.yml', 'dev-availability-rules.yml')]
        exprs = ' '.join(r['expr'] for file in rules for g in file['groups'] for r in g['rules'])
        kinds = {'pod': 'pods', 'node': 'nodes', 'deployment': 'deployments'}
        used = set(re.findall(r'\bkube_([a-z]+)_', exprs))
        self.assertTrue(used <= set(kinds), used - set(kinds))
        self.assertIn('deployment', used)
        ksm = next(d for d in self.kind('Deployment') if d['metadata']['name'] == 'obs-kube-state-metrics')
        (container,) = ksm['spec']['template']['spec']['containers']
        (arg,) = [a for a in container['args'] if a.startswith('--resources=')]
        collected = set(arg.split('=', 1)[1].split(','))
        role = next(d for d in self.kind('ClusterRole') if d['metadata']['name'] == 'ureka-observability-state')
        allowed = {(g, r) for rule in role['rules'] for g in rule['apiGroups'] for r in rule['resources']
                   if {'get', 'list', 'watch'} <= set(rule['verbs'])}
        group = {'pods': '', 'nodes': '', 'deployments': 'apps'}
        for kind in used:
            resource = kinds[kind]
            self.assertIn(resource, collected, kind)
            self.assertIn((group[resource], resource), allowed, kind)

if __name__ == '__main__':
    unittest.main()
