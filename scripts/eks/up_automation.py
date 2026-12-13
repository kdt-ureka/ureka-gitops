"""Opt-in EKS startup through the Argo CD Application API."""
import argparse
import base64
from contextlib import redirect_stdout
import io
import json
import re
import subprocess
import sys
import time

from bootstrap_argocd import verify_destination
from lifecycle import CANARY_SERVICES, Live, REGION, ROOT, SafeError, cidr_patch, env_services, save
from register_lbc_app import Register as RegisterLbc
from register_root_app import Register as RegisterRoot
from register_secrets_app import Register as RegisterSecrets

REPO = 'https://github.com/kdt-ureka/ureka-gitops.git'
IN_CLUSTER = 'https://kubernetes.default.svc'
INIT_SECRET = 'argocd-initial-admin-secret'
SYNC_USER = 'ureka-eks-lifecycle'
FAILED = ('Failed', 'Error')
ACTIVE = ('Running', 'Terminating', 'Pending', 'Progressing', 'Waiting')
PROD_APPS = {
    'secrets-prod': ('ureka-eks-secrets-prod',),
    'services': ('ureka-eks-networkpolicy-prod', 'ureka-eks-data-prod',
                 *(f'ureka-{service}-eks-prod' for service in env_services('prod'))),
    'ingress': ('ureka-prod-public-ingress',),
    'alb-policy': ('ureka-eks-networkpolicy-prod',),
}
CONTROLLERS = {
    'argo-rollouts': ('argo-rollouts', 'https://argoproj.github.io/argo-helm', '2.43.12'),
    'external-secrets': ('external-secrets', 'https://charts.external-secrets.io', '2.15.0'),
    'aws-load-balancer-controller': ('kube-system', 'https://aws.github.io/eks-charts', '3.6.3'),
}
GIT_APPS = {
    'ureka-eks-root': ('argocd', 'default', 'argocd/eks/apps'),
    'ureka-prod-public-ingress': ('prod', 'default', 'charts/ureka-public-ingress'),
}
for environment in ('dev', 'prod'):
    GIT_APPS.update({
        f'ureka-eks-secrets-{environment}': (environment, 'default', 'charts/ureka-eks-secrets'),
        f'ureka-eks-data-{environment}': (
            environment, f'ureka-eks-{environment}', f'environments/eks/{environment}/data'),
        f'ureka-eks-networkpolicy-{environment}': (
            environment, f'ureka-eks-{environment}', 'charts/ureka-networkpolicy'),
        **{f'ureka-{service}-eks-{environment}': (
            environment, f'ureka-eks-{environment}', 'charts/ureka-backend') for service in env_services(environment)},
    })

SSO_FAILURE = re.compile(
    r'InvalidGrantException|UnauthorizedSSOTokenError|ExpiredToken(?:Exception)?|'
    r'Token has expired and refresh failed|Error loading SSO Token|'
    r'SSO session (?:associated .* )?(?:has expired|is invalid)|'
    r'SSO session has expired or is otherwise invalid', re.IGNORECASE,
)


class SessionExpired(SafeError):
    pass


class AutomationError(SafeError):
    """Only static messages and allowlisted stage names may be included."""


def add_arguments(parser):
    parser.add_argument('--automate-up', action='store_true', help='up 단계의 kubeconfig·Argo CD·준비 상태 자동 처리')
    parser.add_argument('--confirm-prod-sync', metavar='단계:커밋', help='지정한 단계·Git 커밋의 prod Sync 승인')
    parser.add_argument('--wait-timeout', type=int, metavar='초',
                        help='자동 단계별 폴링 제한(services 기본 1800초, 그 외 600초)')


def validate_arguments(parser, args):
    if args.automate_up and (args.direction != 'up' or args.execute or args.review_dir or args.confirm):
        parser.error('--automate-up은 up에서만 사용하며 --execute 및 Terraform plan 승인과 함께 쓸 수 없습니다.')
    if args.confirm_prod_sync and (
        not args.automate_up
        or not re.fullmatch(r'(?:' + '|'.join(PROD_APPS) + r'):[0-9a-f]{40}', args.confirm_prod_sync)
    ):
        parser.error('--confirm-prod-sync에는 자동화 단계:40자리 Git 커밋을 지정하세요.')
    if args.wait_timeout is not None and not 1 <= args.wait_timeout <= 3600:
        parser.error('--wait-timeout은 1~3600초입니다.')


def plan_hint(step):
    return {
        'context': '대조 후 kubeconfig 자동 갱신·노드 Ready 대기',
        'controllers': '초기 admin 암호 키체인 보관 후 Secret 삭제. Rollouts·ESO 등록·Sync·Healthy 대기',
        'root': '기존 등록 도구 사용. root·restricted 네임스페이스 준비 확인',
        'secrets-dev': 'dev 비밀 앱 등록·자동 Sync·ExternalSecret Ready 대기',
        'secrets-prod': '단계·커밋 별도 승인 후 prod 비밀 앱 등록·Sync·ExternalSecret Ready 대기',
        'services': 'dev 먼저 확인. 단계·커밋 별도 승인 후 prod 업무·data·기본 정책 Sync. prod auth와 멈춘 dev auth·content 카나리 승격은 운영자가 승인',
        'lbc': '공개 인프라 적용 확인 후 기존 등록 도구 사용. LBC Sync·준비 확인',
        'ingress': '단계·커밋 별도 승인 후 공개 Ingress 등록·Sync·ALB 확인',
        'alb-policy': '단계·커밋 별도 승인 후 검증한 ALB CIDR 주입·prod 정책 Sync',
        'targets': '기존 ALB 입구 SG·WAF 확인과 타깃 Healthy 폴링',
    }.get(step.key, step.hint)


def config_cluster(config, context):
    return next((c['context']['cluster'] for c in config.get('contexts', []) if c['name'] == context), None)


class AutomatedUp(Live):
    def __init__(self, args):
        if args.confirm_cluster != args.cluster_name:
            raise AutomationError('자동 기동은 --confirm-cluster에 같은 대상 클러스터 이름을 입력해야 합니다.')
        super().__init__(args)
        self.poll_seconds = 0.0
        self.stage_started = None

    def k(self, *args):
        return super().k('--request-timeout=25s', *args)

    def run(self, command, stdin=None):
        try:
            result = subprocess.run(command, cwd=ROOT, env=self.env, capture_output=True,
                                    text=True, input=stdin, timeout=90)
        except subprocess.TimeoutExpired:
            raise AutomationError('하위 명령 제한 시간 초과. 같은 실행 ID로 다시 확인하세요.') from None
        if result.returncode:
            if command[0] in ('aws', 'kubectl', 'terraform') and SSO_FAILURE.search(result.stderr):
                raise SessionExpired() from None
            raise AutomationError('하위 명령이 실패했습니다. 해당 단계의 기존 절차를 비공개로 확인하세요.')
        return result.stdout

    def wait(self, key, condition):
        started = self.stage_started if self.stage_started is not None else time.monotonic()
        timeout = self.args.wait_timeout
        if timeout is None:
            timeout = 1800 if key == 'services' else 600
        deadline = started + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            before = time.monotonic()
            if before >= deadline:
                break
            print(f'{key} 준비 대기 중 ({before - started:.0f}초 경과)', flush=True)
            try:
                time.sleep(min(10, deadline - before))
            finally:
                self.poll_seconds += time.monotonic() - before
        raise AutomationError(f'{key} 대기 시간 초과. 같은 실행 ID로 재개하거나 기존 절차를 따르세요.')

    def update_context(self):
        cluster = self.cluster()
        outputs = self.outputs()
        if (not cluster or cluster.get('status') != 'ACTIVE'
                or cluster.get('name') != self.args.cluster_name
                or cluster['arn'].split(':')[2:] != [
                    'eks', REGION, self.args.expected_account_id, 'cluster/' + self.args.cluster_name]
                or outputs.get('cluster_name') != self.args.cluster_name
                or outputs.get('cluster_endpoint') != cluster['endpoint']):
            raise AutomationError('승인 계정·리전·EKS 상태와 Terraform 출력이 일치하지 않습니다.')

        config = json.loads(self.run(['kubectl', 'config', 'view', '-o', 'json']))
        current = config_cluster(config, self.args.context)
        if current is not None and current != cluster['arn']:
            raise AutomationError('기존 kubeconfig 별칭이 다른 클러스터를 가리킵니다. 기존 절차로 별칭을 확인하세요.')

        command = ['aws', 'eks', 'update-kubeconfig', '--name', self.args.cluster_name,
                   '--alias', self.args.context, '--profile', self.args.profile, '--region', REGION]
        candidate = self.run([*command, '--dry-run'])
        preview = json.loads(self.run(self.k(
            'config', 'view', '--minify', '--kubeconfig=/dev/stdin', '-o', 'json'), candidate))
        verify_destination(cluster, preview, self.args.expected_account_id, self.args.context)
        if config_cluster(preview, self.args.context) != cluster['arn']:
            raise AutomationError('갱신할 kubeconfig의 대상이 승인한 EKS와 다릅니다.')
        self.run(command)
        self.destination()

    def register_file(self, name):
        self.destination()
        manifest = (ROOT / 'argocd/eks' / f'{name}-app.yaml').read_text()
        self.run(self.k('apply', '--server-side', '--field-manager=ureka-eks-up', '-f', '-'), manifest)

    def registration(self, tool, *, action='apply', env=None):
        self.destination()
        args = argparse.Namespace(**{**vars(self.args), 'action': action, 'env': env, 'confirm_env': env})
        operator = tool(args)
        # Reuse registration/verification preflights without their raw error-log writer.
        operator.run = self.run
        operator.k = self.k
        try:
            with redirect_stdout(io.StringIO()):
                operator.execute()
        except (AutomationError, SessionExpired):
            raise
        except SafeError:
            # Some helpers sanitize kubectl errors before raising; recheck STS for SSO diagnosis.
            self.identity()
            raise AutomationError('기존 등록·검증 도구가 실패했습니다. 해당 수동 절차에서 원인을 확인하세요.') from None

    def alb_verified(self):
        self.registration(RegisterLbc, action='verify')
        return self.albs()

    def retire_initial_admin(self):
        if self.get('secret', INIT_SECRET, 'argocd') is None:
            # An absent initial Secret before the server initializes is not evidence of cleanup.
            return self.run(self.k(
                'get', 'secret', 'argocd-secret', '-n', 'argocd', '--ignore-not-found',
                '-o', 'go-template={{if index .data "admin.password"}}yes{{end}}')).strip() == 'yes'

        self.destination()
        if sys.platform != 'darwin':
            raise AutomationError('macOS 키체인에서 초기 암호를 보관한 뒤 기존 절차로 초기 Secret을 정리하세요.')
        raw = self.run(self.k('get', 'secret', INIT_SECRET, '-n', 'argocd', '--ignore-not-found', '-o', 'json'))
        if not raw.strip():
            return False
        secret = json.loads(raw)
        metadata = secret['metadata']
        password = base64.b64decode(secret['data']['password'], validate=True).decode('utf-8')
        if not password or not metadata.get('uid') or not metadata.get('resourceVersion'):
            raise AutomationError('초기 admin Secret 형식을 확인하세요.')
        self.run(['/usr/bin/swift', str(ROOT / 'scripts/eks/save_initial_admin.swift'), self.args.context], password)
        # Save in Keychain first. UID and resourceVersion prevent deleting a replacement
        # Secret or a password changed by a concurrent operator.
        self.destination()
        options = {'apiVersion': 'meta.k8s.io/v1', 'kind': 'DeleteOptions',
                   'preconditions': {key: metadata[key] for key in ('uid', 'resourceVersion')}}
        self.run(self.k('delete', '--raw', f'/api/v1/namespaces/argocd/secrets/{INIT_SECRET}',
                        '-f', '/dev/stdin'), json.dumps(options))
        return False

    def sync_app(self, key, name, revision, *, request=False, allow_suspended=False, parameters=None):
        # None means a new operation was accepted. False is a pending observation.
        if request and name in GIT_APPS and GIT_APPS[name][0] == 'prod' and (
            name not in PROD_APPS.get(key, ()) or self.args.confirm_prod_sync != f'{key}:{revision}'
        ):
            raise AutomationError('이 prod 앱과 단계에 해당하는 Sync 승인이 필요합니다.')
        app = self.app(name)
        if app is None:
            return False
        spec = app['spec']
        dest = spec['destination']
        sources = spec.get('sources') or [spec['source']]
        if name in CONTROLLERS:
            namespace, repo, version = CONTROLLERS[name]
            valid_sources = sources[0].get('chart') == name and sources[0].get('targetRevision') == version
            expected = {'revision': version}
            project, path = 'default', None
        else:
            namespace, project, path = GIT_APPS[name]
            repo = REPO
            valid_sources = all(source.get('path') == path and source.get('targetRevision') == 'main'
                                and not source.get('chart') for source in sources)
            expected = {'revisions': [revision] * len(sources)} if spec.get('sources') else {'revision': revision}
        if (app['metadata'].get('deletionTimestamp') or dest.get('server') != IN_CLUSTER
                or dest.get('namespace') != namespace or dest.get('name') or spec.get('project') != project
                or not valid_sources or any(source.get('repoURL') != repo for source in sources)
                or (path is None and len(sources) != 1)):
            raise AutomationError('Argo CD 앱의 배포 대상·소스가 승인된 구성과 다릅니다.')
        auto = spec.get('syncPolicy', {}).get('automated')
        if namespace == 'prod' and auto is not None and auto.get('enabled') is not False:
            raise AutomationError('prod Application에 자동 Sync가 켜져 있어 중단합니다.')
        if parameters is not None:
            observed = {p['name']: p for p in sources[0].get('helm', {}).get('parameters', [])}
            if any(observed.get(p['name']) != p for p in parameters):
                return False

        status = app.get('status', {})
        sync = status.get('sync', {})
        result = status.get('operationState', {})
        phase = result.get('phase')
        if phase in FAILED:
            raise AutomationError('Argo CD Sync가 실패했습니다. 실패 앱을 확인하고 기존 절차로 복구하세요.')
        if app.get('operation') or phase in ACTIVE:
            return False
        compared = sync.get('comparedTo', {})
        source_fields = (compared.get('sources') if spec.get('sources') else [compared.get('source') or {}])
        if compared.get('destination') != dest or source_fields != sources:
            return False
        if any(sync.get(key) != value for key, value in expected.items()):
            return False  # Git moved or the application's desired state is still being compared.
        if sync.get('status') == 'Synced':
            health = status.get('health', {}).get('status')
            return health == 'Healthy' or (allow_suspended and health == 'Suspended')
        if not request or sync.get('status') != 'OutOfSync':
            return False
        last = result.get('operation', {})
        stage = {'name': 'ureka-lifecycle-step', 'value': key}
        if (phase == 'Succeeded' and last.get('initiatedBy', {}).get('username') == SYNC_USER
                and stage in last.get('info', []) and all(last.get('sync', {}).get(k) == v for k, v in expected.items())):
            return False  # Do not replay a successful request if comparison is lagging.
        self.destination()
        operation_sync = {**expected, 'syncStrategy': {'hook': {}}}
        sync_options = spec.get('syncPolicy', {}).get('syncOptions')
        if sync_options:
            operation_sync['syncOptions'] = sync_options
        patch = [
            {'op': 'test', 'path': '/metadata/resourceVersion', 'value': app['metadata']['resourceVersion']},
            {'op': 'add', 'path': '/operation', 'value': {
                'initiatedBy': {'username': SYNC_USER},
                'info': [stage],
                'sync': operation_sync,
            }},
        ]
        self.run(self.k('patch', 'applications.argoproj.io', name, '-n', 'argocd',
                        '--type=json', '--patch-file=/dev/stdin'), json.dumps(patch))
        return None

    def approve(self, key, revision):
        token = f'{key}:{revision}'
        if self.args.confirm_prod_sync == token:
            print('prod Sync 확인:', key, flush=True)
            return True
        print(f'prod Sync 승인 후 같은 실행 ID로 재개: --confirm-prod-sync {token}', flush=True)
        return False

    def wait_app(self, key, name, revision, **options):
        # A single invocation submits at most one operation even if the Argo controller
        # clears the operation before its comparison status catches up.
        request = options.pop('request', False)

        def check_app():
            nonlocal request
            result = self.sync_app(key, name, revision, request=request, **options)
            if result is None:
                request = False
            return result

        self.wait(key, check_app)

    def services(self, key, revision):
        for env in ('dev', 'prod'):
            # Baseline network rules must precede workload syncs. Once ALB settings
            # are staged, the policy app belongs exclusively to the alb-policy gate.
            policy = f'ureka-eks-networkpolicy-{env}'
            names = [policy, f'ureka-eks-data-{env}']
            names += [f'ureka-{service}-eks-{env}' for service in env_services(env)]
            if env == 'prod':
                root = self.app('ureka-eks-root')
                parameters = root['spec']['source']['helm']['parameters']
                if any(p['name'].startswith('networkPolicy.alb.') for p in parameters):
                    baseline = self.get('networkpolicy', 'default-deny-ingress', 'prod')
                    spec = (baseline or {}).get('spec', {})
                    if spec.get('podSelector') != {} or spec.get('policyTypes') != ['Ingress'] or spec.get('ingress'):
                        raise AutomationError('ALB 정책 전환 전에 prod 기본 수신 차단 정책을 확인하세요.')
                    names.remove(policy)
            canaries = {f'ureka-{service}-eks-{env}': service for service in CANARY_SERVICES[env]}
            pending = [name for name in names if not self.sync_app(
                key, name, revision, allow_suspended=name in canaries)]
            if env == 'prod' and pending and not self.approve(key, revision):
                return False
            for name in pending:
                self.wait_app(key, name, revision, request=env == 'prod',
                              allow_suspended=name in canaries)
            for name, service in canaries.items():
                if not self.canary_ready(key, env, service):
                    return False
                self.wait_app(key, name, revision)
        return True

    def canary_ready(self, key, env, service):
        paused = False

        def ready_or_paused():
            nonlocal paused
            rollout = self.get('rollout', f'ureka-{service}', env) or {}
            status = rollout.get('status', {})
            paused = bool(status.get('pauseConditions'))
            return paused or (
                status.get('stableRS')
                and status['stableRS'] == status.get('currentPodHash')
                and str(status.get('observedGeneration')) == str(rollout['metadata']['generation'])
            )

        self.wait(key, ready_or_paused)
        if paused:
            how = '기존 Rollouts CLI' if env == 'prod' else 'Argo CD의 Promote-Full'
            print(f'{env} {service} 카나리가 멈췄습니다. 상태를 검토한 뒤 {how}로 승격하고 같은 실행 ID로 재개하세요.', flush=True)
        return not paused

    def revision(self, state, path):
        self.run(['git', 'fetch', 'origin', 'main'])
        head = self.run(['git', 'rev-parse', 'HEAD']).strip()
        main = self.run(['git', 'rev-parse', 'origin/main']).strip()
        automation = state.setdefault('automation', {})
        if head != main:
            raise AutomationError('로컬 HEAD가 원격 main보다 뒤처졌거나 앞서 있을 수 있습니다. '
                                  '최신 main으로 맞춘 뒤 새 실행 ID로 시작하세요.')
        if (not re.fullmatch(r'[0-9a-f]{40}', head) or automation.get('revision', head) != head
                or self.run(['git', 'status', '--porcelain', '--untracked-files=normal']).strip()):
            raise AutomationError('기동 자동화는 깨끗한 origin/main과 실행을 시작할 때의 Git 커밋이 필요합니다.')
        if 'revision' not in automation:
            automation['revision'] = head
            save(path, state)
        return head

    def advance(self, step, state, path):
        """Return None for a legacy checkpoint, or a lifecycle outcome for an automated one."""
        key = step.key
        if key not in ('context', 'controllers', 'root', 'secrets-dev', 'secrets-prod',
                       'services', 'lbc', 'ingress', 'alb-policy', 'targets'):
            return None
        self.stage_started = time.monotonic()
        revision = self.revision(state, path)
        if key == 'context':
            if state['automation'].get('context_binding') != state['binding']:
                self.update_context()
                state['automation']['context_binding'] = state['binding']
            self.wait(key, lambda: self.check(key, state))
            return 'success'

        self.destination()
        if key == 'controllers':
            # Kubernetes authentication is sufficient for the Application API. Keep
            # the initial password in the local Keychain for manual recovery only.
            self.wait(key, self.retire_initial_admin)
            for name in ('argo-rollouts', 'external-secrets'):
                if self.app(name) is None:
                    self.register_file(name)
                self.wait_app(key, name, revision, request=True)
        elif key in ('root', 'secrets-dev', 'secrets-prod', 'lbc', 'ingress'):
            name = {
                'root': 'ureka-eks-root', 'secrets-dev': 'ureka-eks-secrets-dev',
                'secrets-prod': 'ureka-eks-secrets-prod', 'lbc': 'aws-load-balancer-controller',
                'ingress': 'ureka-prod-public-ingress',
            }[key]
            is_prod = key in PROD_APPS
            pending = not self.sync_app(key, name, revision)
            if is_prod and pending and not self.approve(key, revision):
                return 'waiting'
            if self.app(name) is None:
                if key == 'ingress':
                    self.register_file('prod-public-ingress')
                else:
                    tools = {'root': RegisterRoot, 'secrets-dev': RegisterSecrets,
                             'secrets-prod': RegisterSecrets, 'lbc': RegisterLbc}
                    env = key.rsplit('-', 1)[-1] if key.startswith('secrets-') else None
                    self.registration(tools[key], env=env)
            self.wait_app(key, name, revision, request=pending and (is_prod or key == 'lbc'))
        elif key == 'services':
            return 'success' if self.services(key, revision) else 'waiting'
        elif key == 'alb-policy':
            root = self.app('ureka-eks-root')
            params = root['spec']['source']['helm']['parameters']
            patch = cidr_patch(params, self.alb_cidrs())
            settings = [p['value'] for p in patch[1:]] if patch else [
                p for p in params if p['name'].startswith('networkPolicy.alb.')]
            expected = [{**p, 'name': p['name'].removeprefix('networkPolicy.')} for p in settings]
            name = 'ureka-eks-networkpolicy-prod'
            if patch:
                self.sync_app(key, name, revision)  # Verify the policy is manual before changing its input.
                if not self.approve(key, revision):
                    return 'waiting'
                super().execute(step, state)
            if not self.sync_app(key, name, revision, parameters=expected):
                if not patch and not self.approve(key, revision):
                    return 'waiting'
                self.wait_app(key, name, revision, request=True, parameters=expected)
        self.wait(key, lambda: self.check(key, state))
        return 'success'


def run_workflow(args, path, run_id):
    from lifecycle import workflow

    try:
        return workflow(args, AutomatedUp(args), path)
    except SessionExpired:
        print(f'aws sso login --profile <운영 프로필>로 다시 로그인한 뒤 같은 --run-id {run_id}로 재개하세요.',
              file=sys.stderr)
    except AutomationError as error:
        print('중단:', error, file=sys.stderr)
    return 1


def print_measurements(state, elapsed, tool_seconds):
    attempts = [attempt for step in state['steps'].values() for attempt in step['attempts']]
    poll = sum(attempt.get('poll_seconds', 0) for attempt in attempts)
    handoffs = sum(attempt.get('operator_checkpoint', False) for attempt in attempts)
    print(f'단계 작업: {tool_seconds - poll:.2f}초, 폴링 간 대기: {poll:.2f}초, 단계 밖 경과: {max(0, elapsed - tool_seconds):.2f}초')
    print(f'사람 확인 지점에서 멈춘 횟수: {handoffs}회')
