import base64
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import update_image_values as values
import open_dev_image_pr as prs

OLD = 'b' * 40
NEW = 'c' * 40
DIGEST = 'sha256:' + 'd' * 64
BOT = 'image-pr[bot]'


def inputs():
    return dict(service='recommend', tag='sha-' + NEW, digest=DIGEST,
                source_repo='kdt-ureka/ureka-recommend', source_sha=NEW,
                source_run_url='https://github.com/kdt-ureka/ureka-recommend/actions/runs/1')


def fixture():
    return ('# unchanged header\nimage:\n  requireRegistry: true\n  repository: ureka/recommend\n'
            '  tag: sha-' + OLD + '\n  digest: sha256:' + 'a' * 64 + '\n  pullPolicy: IfNotPresent\n'
            'resources:\n  requests:\n    cpu: 50m\n')


class ValuesTests(unittest.TestCase):
    def test_valid_inputs(self):
        values.validate(**inputs())

    def test_bad_service_and_path_traversal(self):
        for service in ('../prod', 'recommend/../../auth', 'Recommend', '', 'ingest'):
            with self.subTest(service=service), self.assertRaises(values.InvalidInput):
                values.validate(**{**inputs(), 'service': service})

    def test_bad_tag_digest_provenance(self):
        for key, bad in [('tag', 'sha-short'), ('tag', 'sha-' + NEW + '\n'),
                         ('digest', 'sha256:short'), ('digest', DIGEST.upper()),
                         ('digest', DIGEST + '\n'), ('source_sha', 'e' * 40),
                         ('source_repo', 'other/ureka-recommend'), ('source_repo', 'kdt-ureka/ureka-auth'),
                         ('source_run_url', 'https://example.invalid/run'),
                         ('source_run_url', inputs()['source_run_url'] + '\n')]:
            with self.subTest(key=key), self.assertRaises(values.InvalidInput):
                values.validate(**{**inputs(), key: bad})

    def test_two_lines_only_and_previous_pair(self):
        after, old_tag, old_digest = values.patch_values(fixture(), 'recommend', 'sha-' + NEW, DIGEST)
        expected = fixture().replace('sha-' + OLD, 'sha-' + NEW).replace('sha256:' + 'a' * 64, DIGEST)
        self.assertEqual(after, expected)
        self.assertEqual((old_tag, old_digest), ('sha-' + OLD, 'sha256:' + 'a' * 64))

    def test_missing_duplicate_wrong_repo_or_wrong_block(self):
        for bad in (fixture().replace('  tag: sha-' + OLD + '\n', ''),
                    fixture().replace('  digest: sha256:' + 'a' * 64 + '\n', ''),
                    fixture() + '  tag: sha-' + OLD + '\n',
                    fixture() + '  digest: sha256:' + 'a' * 64 + '\n',
                    fixture() + '  tag: invalid\n',
                    fixture() + '  tag : invalid\n',
                    fixture() + 'image: # duplicate\n',
                    fixture().replace('ureka/recommend', 'ureka/auth'),
                    fixture().replace('  repository:', '    repository:'),
                    fixture().replace('image:\n', 'image:\nimage:\n'),
                    fixture().replace('image:\n', 'other:\n')):
            with self.subTest(), self.assertRaises(values.InvalidInput):
                values.patch_values(bad, 'recommend', 'sha-' + NEW, DIGEST)

    def test_dev_only_and_idempotent_file_update(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            dev = root / values.image_path('recommend')
            dev.parent.mkdir(parents=True)
            dev.write_text(fixture())
            others = [root / 'environments/eks/prod/ureka-recommend.yaml',
                      root / 'environments/kind/dev/ureka-recommend.yaml',
                      root / values.image_path('auth')]
            for path in others:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('unchanged')
            self.assertTrue(values.update_file(root, 'recommend', 'sha-' + NEW, DIGEST)[0])
            self.assertFalse(values.update_file(root, 'recommend', 'sha-' + NEW, DIGEST)[0])
            self.assertTrue(all(path.read_text() == 'unchanged' for path in others))

    def test_symlink_target_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / values.image_path('recommend')
            target.parent.mkdir(parents=True)
            outside = root / 'untouched.yaml'
            outside.write_text(fixture())
            target.symlink_to(outside)
            with self.assertRaises(values.InvalidInput):
                values.update_file(root, 'recommend', 'sha-' + NEW, DIGEST)
            self.assertEqual(outside.read_text(), fixture())

    def test_current_six_service_files_match_strict_format(self):
        for service in values.SERVICES:
            for path in values.image_paths(service):
                text = (ROOT / path).read_text()
                after, _, _ = values.patch_values(text, service, 'sha-' + NEW, DIGEST)
                self.assertIn('  repository: ureka/' + service + '\n', after)


class FakeGitHub:
    def __init__(self):
        self.main = 'a' * 40
        self.before = fixture()
        self.branch = None
        self.branch_text = None
        self.files = [{'filename': values.image_path('recommend')}]
        self.pulls = []
        self.calls = []
        self.status = {}
        self.fail_pull = False
        self.lose_ref_response = False
        self.base_changed = False
        self.main_reads = 0

    def call(self, method, path, data=None, **options):
        self.calls.append((method, path, data, options))
        if method == 'GET' and path == prs.API + '/git/ref/heads/main':
            self.main_reads += 1
            sha = 'f' * 40 if self.base_changed and self.main_reads > 1 else self.main
            return {'object': {'sha': sha}}
        if method == 'GET' and path.startswith('repos/kdt-ureka/ureka-recommend/compare/'):
            return {'status': self.status.get(path.split('/compare/')[1], 'ahead')}
        if method == 'GET' and '/contents/' in path:
            text = self.before if path.endswith('?ref=' + self.main) else self.branch_text
            return {'content': base64.b64encode(text.encode()).decode(), 'sha': 'synthetic-blob'}
        if method == 'GET' and '/pulls?' in path:
            return [pr for pr in self.pulls if pr.get('state', 'open') == 'open']
        if method == 'GET' and '/git/ref/heads/auto/' in path:
            return self.branch
        if method == 'GET' and '/compare/main...' in path:
            return {'files': self.files}
        if method == 'POST' and path.endswith('/git/refs'):
            self.branch = {'object': {'sha': self.main}}
            self.branch_text = self.before
            if self.lose_ref_response:
                self.lose_ref_response = False
                raise prs.ApiError('lost response')
            return self.branch
        if method == 'PUT' and '/contents/' in path:
            self.branch_text = base64.b64decode(data['content']).decode()
            self.branch = {'object': {'sha': 'e' * 40}}
            return {'commit': {'sha': 'e' * 40}}
        if method == 'POST' and path.endswith('/pulls'):
            if self.fail_pull:
                raise prs.ApiError('pull creation failed')
            pr = self.pr(NEW, 10)
            pr.update(body=data['body'], title=data['title'])
            self.pulls.append(pr)
            return pr
        if method == 'PATCH' and '/pulls/' in path:
            number = int(path.rsplit('/', 1)[1])
            next(pr for pr in self.pulls if pr['number'] == number)['state'] = data['state']
            return {}
        raise AssertionError('unexpected mocked API request')

    @staticmethod
    def pr(sha, number):
        return {'number': number, 'body': prs.marker('recommend', sha) + '\n\nfixture',
                'user': {'login': BOT}, 'base': {'ref': 'main'},
                'head': {'ref': 'auto/dev-image-recommend-' + sha[:7], 'repo': {'full_name': prs.REPO}}}

    def writes(self):
        return [c for c in self.calls if c[0] != 'GET']


class PullRequestTests(unittest.TestCase):
    def test_new_pr_is_dev_only_with_rollback_and_links(self):
        api = FakeGitHub()
        self.assertTrue(prs.run(api, inputs(), BOT).endswith('/pull/10'))
        write = next(c for c in api.writes() if c[0] == 'PUT')
        self.assertIn('/contents/environments/eks/dev/ureka-recommend.yaml', write[1])
        self.assertEqual(write[2]['branch'], 'auto/dev-image-recommend-' + NEW[:7])
        self.assertNotEqual(write[2]['branch'], 'main')
        body = api.pulls[0]['body']
        for value in (OLD, DIGEST, inputs()['source_run_url'], '/commit/' + NEW, 'prod'):
            self.assertIn(value, body)

    def test_rerun_creates_no_duplicate_commit_or_pr(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.calls.clear()
        prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())
        self.assertEqual(len(api.pulls), 1)

    def test_replacement_created_before_old_owned_pr_closed(self):
        api = FakeGitHub()
        api.pulls = [api.pr(OLD, 2)]
        prs.run(api, inputs(), BOT)
        writes = api.writes()
        self.assertLess(next(i for i, c in enumerate(writes) if c[1].endswith('/pulls')),
                        next(i for i, c in enumerate(writes) if c[0] == 'PATCH'))
        self.assertEqual(api.pulls[0]['state'], 'closed')

    def test_failure_creating_new_pr_does_not_close_previous(self):
        api = FakeGitHub()
        api.pulls = [api.pr(OLD, 2)]
        api.fail_pull = True
        with self.assertRaises(prs.ApiError):
            prs.run(api, inputs(), BOT)
        self.assertNotIn('state', api.pulls[0])
        api.fail_pull = False
        prs.run(api, inputs(), BOT)
        self.assertEqual(api.pulls[0]['state'], 'closed')

    def test_lost_branch_response_can_resume_without_force_reset(self):
        api = FakeGitHub()
        api.lose_ref_response = True
        with self.assertRaises(prs.ApiError):
            prs.run(api, inputs(), BOT)
        prs.run(api, inputs(), BOT)
        self.assertEqual(len(api.pulls), 1)
        self.assertFalse(any(c[0] == 'PATCH' and '/git/refs' in c[1] for c in api.calls))

    def test_late_older_image_cannot_replace_dev_or_pending(self):
        for pending in (False, True):
            api = FakeGitHub()
            if pending:
                api.pulls = [api.pr('e' * 40, 2)]
                api.status['e' * 40 + '...' + NEW] = 'behind'
            else:
                api.status[OLD + '...' + NEW] = 'behind'
            prs.run(api, inputs(), BOT)
            self.assertFalse(api.writes())

    def test_source_not_on_main_is_rejected(self):
        api = FakeGitHub()
        api.status[NEW + '...main'] = 'diverged'
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_invalid_input_never_calls_api(self):
        api = Mock()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, {**inputs(), 'service': '../prod'}, BOT)
        api.call.assert_not_called()

    def test_human_pr_is_not_adopted(self):
        api = FakeGitHub()
        human = api.pr(NEW, 3)
        human['user']['login'] = 'human'
        api.pulls = [human]
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_existing_branch_with_other_files_is_rejected(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.files.append({'filename': 'environments/eks/prod/ureka-recommend.yaml'})
        api.calls.clear()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_sha7_collision_and_manual_image_edits_are_rejected(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.branch_text = api.branch_text.replace('sha-' + NEW, 'sha-' + 'e' * 40)
        api.calls.clear()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_manual_non_image_edit_in_target_file_is_rejected(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        api.branch_text += '\nreplicaCount: 99\n'
        api.calls.clear()
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_deleted_fork_repository_is_ignored(self):
        api = FakeGitHub()
        fork = api.pr(NEW, 3)
        fork['head']['repo'] = None
        api.pulls = [fork]
        prs.run(api, inputs(), BOT)
        self.assertNotIn('state', fork)
        self.assertEqual(len(api.pulls), 2)

    def test_source_calls_use_only_caller_read_token(self):
        result = Mock(returncode=0, stdout='{"status":"ahead"}')
        with patch.dict(os.environ, {'GH_TOKEN': 'synthetic-app', 'SOURCE_GITHUB_TOKEN': 'synthetic-source'}, clear=True), patch.object(prs.subprocess, 'run', return_value=result) as run:
            prs.GitHub().call('GET', 'repos/kdt-ureka/ureka-recommend/compare/base...head', source=True)
            self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], 'synthetic-source')
            self.assertNotIn('synthetic-source', str(run.call_args.args[0]))

    def test_base_race_is_rejected_before_writes(self):
        api = FakeGitHub()
        api.base_changed = True
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())

    def test_same_dev_image_is_noop_and_immutable_digest_mismatch_fails(self):
        api = FakeGitHub()
        api.before = values.patch_values(api.before, 'recommend', 'sha-' + NEW, DIGEST)[0]
        prs.run(api, inputs(), BOT)
        self.assertFalse(api.writes())
        with self.assertRaises(values.InvalidInput):
            prs.run(api, {**inputs(), 'digest': 'sha256:' + 'f' * 64}, BOT)

    def test_token_is_env_only_and_error_output_is_suppressed(self):
        result = Mock(returncode=1, stdout='private-output', stderr='private-output')
        with patch.dict(os.environ, {'GH_TOKEN': 'synthetic'}, clear=True), patch.object(prs.subprocess, 'run', return_value=result) as run:
            with self.assertRaisesRegex(prs.ApiError, '^GitHub API request failed$'):
                prs.GitHub().call('GET', prs.API + '/pulls')
            self.assertNotIn('synthetic', str(run.call_args.args[0]))

    def test_manual_or_pr_caller_is_rejected_before_api(self):
        env = {'IMAGE_SERVICE': 'recommend', 'IMAGE_TAG': 'sha-' + NEW, 'IMAGE_DIGEST': DIGEST,
               'SOURCE_REPO': inputs()['source_repo'], 'SOURCE_SHA': NEW,
               'SOURCE_RUN_URL': inputs()['source_run_url'], 'CALLER_EVENT': 'pull_request'}
        with patch.dict(os.environ, env, clear=True), patch.object(prs, 'GitHub') as api:
            with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
                prs.main()
            api.assert_not_called()


CHAT_API = 'environments/eks/dev/ureka-chat.yaml'
CHAT_WORKER = 'environments/eks/dev/ureka-chat-worker.yaml'


def chat_inputs():
    return dict(service='chat', tag='sha-' + NEW, digest=DIGEST,
                source_repo='kdt-ureka/ureka-chat', source_sha=NEW,
                source_run_url='https://github.com/kdt-ureka/ureka-chat/actions/runs/1')


def chat_fixture():
    return fixture().replace('ureka/recommend', 'ureka/chat')


class ChatFakeGitHub:
    """Fake API: main text per target file, plus one commit created through the Git data API."""

    def __init__(self):
        self.main = 'a' * 40
        self.before = {CHAT_API: chat_fixture(), CHAT_WORKER: chat_fixture()}
        self.branch = None
        self.branch_texts = None
        self.parents = None
        self.changed = []
        self.pulls = []
        self.calls = []
        self.tree = None
        self.lose_ref_response = False
        self.fail_ref = False
        self.after_ref = None

    def call(self, method, path, data=None, **options):
        self.calls.append((method, path, data, options))
        if method == 'GET' and path == prs.API + '/git/ref/heads/main':
            return {'object': {'sha': self.main}}
        if method == 'GET' and path.startswith('repos/kdt-ureka/ureka-chat/compare/'):
            return {'status': 'ahead'}
        if method == 'GET' and '/contents/' in path:
            target = path.split('/contents/')[1].split('?')[0]
            texts = self.before if path.endswith('?ref=' + self.main) else self.branch_texts
            return {'content': base64.b64encode(texts[target].encode()).decode(), 'sha': 'blob-' + target}
        if method == 'GET' and '/pulls?' in path:
            return [pr for pr in self.pulls if pr.get('state', 'open') == 'open']
        if method == 'GET' and '/git/ref/heads/auto/' in path:
            return self.branch
        if method == 'GET' and '/compare/main...' in path:
            return {'files': [{'filename': name} for name in self.changed]}
        if method == 'GET' and '/git/commits/' in path:
            sha = path.rsplit('/', 1)[1]
            if sha == self.main:
                return {'tree': {'sha': 'tree-main'}, 'parents': []}
            return {'tree': {'sha': 'tree-new'}, 'parents': [{'sha': p} for p in self.parents]}
        if method == 'POST' and path.endswith('/git/trees'):
            assert data['base_tree'] == 'tree-main'
            self.tree = {entry['path']: entry['content'] for entry in data['tree']}
            return {'sha': 'tree-new'}
        if method == 'POST' and path.endswith('/git/commits'):
            assert data['tree'] == 'tree-new' and data['parents'] == [self.main]
            return {'sha': 'c' * 40}
        if method == 'POST' and path.endswith('/git/refs'):
            if self.fail_ref:
                raise prs.ApiError('ref failed')
            assert data['sha'] == 'c' * 40
            self.branch = {'object': {'sha': 'c' * 40}}
            self.branch_texts = {**self.before, **self.tree}
            self.changed = sorted(self.tree)
            self.parents = [self.main]
            if self.after_ref:
                self.after_ref(self)
            if self.lose_ref_response:
                self.lose_ref_response = False
                raise prs.ApiError('lost response')
            return self.branch
        if method == 'POST' and path.endswith('/pulls'):
            pr = FakeGitHub.pr(NEW, 10)
            pr['head']['ref'] = 'auto/dev-image-chat-' + NEW[:7]
            pr['body'] = data['body']
            pr['title'] = data['title']
            self.pulls.append(pr)
            return pr
        if method == 'PATCH' and '/pulls/' in path:
            next(pr for pr in self.pulls if pr['number'] == int(path.rsplit('/', 1)[1]))['state'] = data['state']
            return {}
        raise AssertionError('unexpected mocked API request')

    def writes(self):
        return [c for c in self.calls if c[0] != 'GET']

    def committed(self):
        return self.branch_texts if self.branch else None


def chat_pr(number=10):
    pr = FakeGitHub.pr(NEW, number)
    pr['body'] = prs.marker('chat', NEW) + '\n\nfixture'
    pr['head']['ref'] = 'auto/dev-image-chat-' + NEW[:7]
    return pr


class ChatTwoFileTests(unittest.TestCase):
    def test_chat_has_two_fixed_files_and_others_one(self):
        self.assertEqual(values.image_paths('chat'), (CHAT_API, CHAT_WORKER))
        for service in values.SERVICES - {'chat'}:
            self.assertEqual(values.image_paths(service), ('environments/eks/dev/ureka-' + service + '.yaml',))
        with self.assertRaises(values.InvalidInput):
            values.image_path('chat')

    def test_files_outside_the_list_are_rejected(self):
        for service in ('ingest', 'chat-worker', '../chat'):
            with self.subTest(service=service), self.assertRaises(values.InvalidInput):
                values.image_paths(service)
        with self.assertRaises(values.InvalidInput):
            values.patch_all({CHAT_API: chat_fixture()}, 'chat', 'sha-' + NEW, DIGEST)
        with self.assertRaises(values.InvalidInput):
            values.patch_all({CHAT_API: chat_fixture(), CHAT_WORKER: chat_fixture(),
                              'environments/eks/prod/ureka-chat.yaml': chat_fixture()}, 'chat', 'sha-' + NEW, DIGEST)

    def test_update_file_changes_both_chat_files_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            others = [root / 'environments/eks/prod/ureka-chat.yaml', root / 'environments/eks/dev/ureka-auth.yaml']
            for path in (root / CHAT_API, root / CHAT_WORKER, *others):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('unchanged' if path in others else chat_fixture())
            self.assertTrue(values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)[0])
            expected = values.patch_values(chat_fixture(), 'chat', 'sha-' + NEW, DIGEST)[0]
            self.assertEqual((root / CHAT_API).read_text(), expected)
            self.assertEqual((root / CHAT_WORKER).read_text(), expected)
            self.assertFalse(values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)[0])
            self.assertTrue(all(path.read_text() == 'unchanged' for path in others))

    def test_update_file_rejects_different_pairs_without_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            other = chat_fixture().replace('sha-' + OLD, 'sha-' + 'e' * 40)
            for rel, text in ((CHAT_API, chat_fixture()), (CHAT_WORKER, other)):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            with self.assertRaises(values.InvalidInput):
                values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)
            self.assertEqual((root / CHAT_API).read_text(), chat_fixture())
            self.assertEqual((root / CHAT_WORKER).read_text(), other)

    def test_local_write_failures_leave_no_partial_or_temporary_files(self):
        def folder_with_files(root):
            for rel in (CHAT_API, CHAT_WORKER):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(chat_fixture())
        real_replace = os.replace
        for failing_call in (1, 2):
            with tempfile.TemporaryDirectory() as folder, self.subTest(failing_call=failing_call):
                root = Path(folder)
                folder_with_files(root)
                count = {'n': 0}

                def replace(src, dst):
                    count['n'] += 1
                    if count['n'] == failing_call:
                        raise OSError('synthetic')
                    return real_replace(src, dst)
                with patch.object(values.os, 'replace', replace), self.assertRaises(OSError):
                    values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)
                self.assertEqual((root / CHAT_API).read_text(), chat_fixture())
                self.assertEqual((root / CHAT_WORKER).read_text(), chat_fixture())
                self.assertEqual(sorted(p.name for p in (root / CHAT_API).parent.iterdir()),
                                 ['ureka-chat-worker.yaml', 'ureka-chat.yaml'])

    def test_failed_restore_is_reported_for_manual_recovery(self):
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for rel in (CHAT_API, CHAT_WORKER):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(chat_fixture())
            count = {'n': 0}

            def replace(src, dst):
                count['n'] += 1
                if count['n'] >= 2:
                    raise OSError('synthetic')
                return real_replace(src, dst)
            with patch.object(values.os, 'replace', replace), self.assertRaisesRegex(values.RestoreFailed, 'restore them manually'):
                values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)

    def test_planted_temp_symlink_is_not_followed_and_modes_are_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for rel in (CHAT_API, CHAT_WORKER):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(chat_fixture())
                os.chmod(root / rel, 0o644)
            outside = root / 'outside.txt'
            outside.write_text('untouched')
            for name in ('.ureka-chat.yaml.image-update.tmp', '.ureka-chat.yaml.tmp'):
                (root / CHAT_API).parent.joinpath(name).symlink_to(outside)
            values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)
            self.assertEqual(outside.read_text(), 'untouched')
            for rel in (CHAT_API, CHAT_WORKER):
                self.assertFalse((root / rel).is_symlink())
                self.assertEqual(os.stat(root / rel).st_mode & 0o777, 0o644)

    def test_temp_write_failure_changes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for rel in (CHAT_API, CHAT_WORKER):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(chat_fixture())
            real = values.stage
            calls = {'n': 0}

            def stage(target, text):
                calls['n'] += 1
                if calls['n'] == 2:
                    raise OSError('synthetic')
                return real(target, text)
            with patch.object(values, 'stage', stage), self.assertRaises(OSError):
                values.update_file(root, 'chat', 'sha-' + NEW, DIGEST)
            self.assertEqual({p.name for p in (root / CHAT_API).parent.iterdir()},
                             {'ureka-chat.yaml', 'ureka-chat-worker.yaml'})
            self.assertEqual((root / CHAT_API).read_text(), chat_fixture())

    def test_cli_prints_fixed_manual_recovery_warning_without_values(self):
        env = {'IMAGE_SERVICE': 'chat', 'IMAGE_TAG': 'sha-' + NEW, 'IMAGE_DIGEST': DIGEST,
               'SOURCE_REPO': 'kdt-ureka/ureka-chat', 'SOURCE_SHA': NEW,
               'SOURCE_RUN_URL': chat_inputs()['source_run_url']}
        for error, expected in ((values.RestoreFailed('private-detail'), 'restore them from git manually'),
                                (OSError('private-detail'), 'validation failed')):
            err = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(values, 'update_file', side_effect=error), \
                    patch.object(sys, 'argv', ['update_image_values.py']), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
                values.main()
            self.assertEqual(raised.exception.code, 1)
            self.assertIn(expected, err.getvalue())
            for secret in ('private-detail', NEW, DIGEST):
                self.assertNotIn(secret, err.getvalue())

    def test_one_pr_changes_both_files_in_one_commit_with_one_rollback_pair(self):
        api = ChatFakeGitHub()
        self.assertTrue(prs.run(api, chat_inputs(), BOT).endswith('/pull/10'))
        kinds = [(c[0], c[1].rsplit('/', 1)[1]) for c in api.writes()]
        self.assertEqual(kinds, [('POST', 'trees'), ('POST', 'commits'), ('POST', 'refs'), ('POST', 'pulls')])
        self.assertFalse([c for c in api.writes() if c[0] == 'PUT'])
        expected = values.patch_values(chat_fixture(), 'chat', 'sha-' + NEW, DIGEST)[0]
        self.assertEqual(api.tree, {CHAT_API: expected, CHAT_WORKER: expected})
        self.assertEqual(api.branch_texts, {CHAT_API: expected, CHAT_WORKER: expected})
        ref = next(c for c in api.writes() if c[1].endswith('/git/refs'))
        self.assertEqual(ref[2]['ref'], 'refs/heads/auto/dev-image-chat-' + NEW[:7])
        body = api.pulls[0]['body']
        for value in (OLD, DIGEST, CHAT_API, CHAT_WORKER, 'prod'):
            self.assertIn(value, body)

    def test_different_current_pairs_are_rejected_with_no_writes(self):
        for key in ('tag', 'digest'):
            api = ChatFakeGitHub()
            old = 'sha-' + OLD if key == 'tag' else 'sha256:' + 'a' * 64
            api.before[CHAT_WORKER] = chat_fixture().replace(old, 'sha-' + 'e' * 40 if key == 'tag' else 'sha256:' + 'e' * 64)
            with self.subTest(key=key), self.assertRaises(values.InvalidInput):
                prs.run(api, chat_inputs(), BOT)
            self.assertFalse(api.writes())

    def test_one_file_already_new_is_rejected_not_overwritten(self):
        api = ChatFakeGitHub()
        api.before[CHAT_API] = values.patch_values(chat_fixture(), 'chat', 'sha-' + NEW, DIGEST)[0]
        with self.assertRaises(values.InvalidInput):
            prs.run(api, chat_inputs(), BOT)
        self.assertFalse(api.writes())

    def test_wrong_repository_or_broken_format_in_either_file_is_rejected(self):
        for target in (CHAT_API, CHAT_WORKER):
            for bad in (chat_fixture().replace('ureka/chat', 'ureka/auth'),
                        chat_fixture().replace('  tag: sha-' + OLD + '\n', ''),
                        chat_fixture().replace('image:\n', 'other:\n')):
                api = ChatFakeGitHub()
                api.before[target] = bad
                with self.subTest(target=target), self.assertRaises(values.InvalidInput):
                    prs.run(api, chat_inputs(), BOT)
                self.assertFalse(api.writes())

    def test_rerun_after_complete_run_creates_nothing(self):
        api = ChatFakeGitHub()
        prs.run(api, chat_inputs(), BOT)
        api.calls.clear()
        prs.run(api, chat_inputs(), BOT)
        self.assertFalse(api.writes())
        self.assertEqual(len(api.pulls), 1)

    def test_failed_or_lost_ref_creation_is_safe_to_rerun(self):
        api = ChatFakeGitHub()
        api.fail_ref = True
        with self.assertRaises(prs.ApiError):
            prs.run(api, chat_inputs(), BOT)
        self.assertIsNone(api.branch)
        self.assertFalse(api.pulls)
        api.fail_ref = False
        api.lose_ref_response = True
        with self.assertRaises(prs.ApiError):
            prs.run(api, chat_inputs(), BOT)
        api.calls.clear()
        prs.run(api, chat_inputs(), BOT)
        self.assertEqual([c[1].rsplit('/', 1)[1] for c in api.writes()], ['pulls'])

    def test_existing_branch_that_is_not_the_single_expected_commit_is_rejected(self):
        expected = values.patch_values(chat_fixture(), 'chat', 'sha-' + NEW, DIGEST)[0]

        def prepared():
            api = ChatFakeGitHub()
            api.after_ref = lambda fake: (_ for _ in ()).throw(prs.ApiError('stop after branch'))
            with self.assertRaises(prs.ApiError):
                prs.run(api, chat_inputs(), BOT)
            api.after_ref = None
            api.calls.clear()
            return api
        cases = {}
        api = prepared()
        api.branch_texts[CHAT_API] = chat_fixture()
        api.changed = [CHAT_WORKER]
        cases['only worker written (human partial)'] = api
        api = prepared()
        api.branch_texts[CHAT_WORKER] = chat_fixture()
        api.changed = [CHAT_API]
        cases['only api written (human partial)'] = api
        api = prepared()
        api.branch_texts[CHAT_WORKER] = expected + 'replicaCount: 9\n'
        cases['human edit'] = api
        api = prepared()
        api.changed = api.changed + ['environments/eks/prod/ureka-chat.yaml']
        cases['extra changed file'] = api
        api = prepared()
        api.parents = ['9' * 40]
        cases['commit not on current main'] = api
        api = prepared()
        api.parents = [api.main, '9' * 40]
        cases['merge or extra parent'] = api
        api = ChatFakeGitHub()
        api.branch = {'object': {'sha': api.main}}
        api.branch_texts = dict(api.before)
        api.parents = []
        cases['empty branch at main'] = api
        for name, api in cases.items():
            with self.subTest(name), self.assertRaises(values.InvalidInput):
                prs.run(api, chat_inputs(), BOT)
            self.assertFalse(api.writes())

    def test_branch_changed_after_commit_blocks_pr_and_keeps_previous_pr(self):
        def race(fake):
            fake.changed = fake.changed + ['environments/eks/prod/ureka-chat.yaml']
        api = ChatFakeGitHub()
        previous = FakeGitHub.pr(OLD, 2)
        previous['body'] = prs.marker('chat', OLD) + '\n\nfixture'
        previous['head']['ref'] = 'auto/dev-image-chat-' + OLD[:7]
        api.pulls = [previous]
        api.after_ref = race
        with self.assertRaises(values.InvalidInput):
            prs.run(api, chat_inputs(), BOT)
        self.assertFalse([c for c in api.writes() if c[1].endswith('/pulls') or c[0] == 'PATCH'])
        self.assertNotIn('state', previous)

    def test_main_change_before_commit_rejects_without_writes(self):
        api = ChatFakeGitHub()
        reads = {'n': 0}
        original = api.call

        def moving(method, path, data=None, **options):
            if method == 'GET' and path == prs.API + '/git/ref/heads/main':
                reads['n'] += 1
                if reads['n'] > 1:
                    return {'object': {'sha': 'f' * 40}}
            return original(method, path, data, **options)
        api.call = moving
        with self.assertRaises(values.InvalidInput):
            prs.run(api, chat_inputs(), BOT)
        self.assertFalse(api.writes())

    def test_single_file_branch_changed_after_write_blocks_pr(self):
        api = FakeGitHub()
        original = api.call

        def racing(method, path, data=None, **options):
            result = original(method, path, data, **options)
            if method == 'PUT':
                api.files = api.files + [{'filename': 'environments/eks/prod/ureka-recommend.yaml'}]
            return result
        api.call = racing
        with self.assertRaises(values.InvalidInput):
            prs.run(api, inputs(), BOT)
        self.assertFalse(api.pulls)

    def test_single_file_service_still_writes_one_file(self):
        api = FakeGitHub()
        prs.run(api, inputs(), BOT)
        puts = [c for c in api.writes() if c[0] == 'PUT']
        self.assertEqual(len(puts), 1)
        self.assertNotIn('변경 파일', api.pulls[0]['body'])


if __name__ == '__main__':
    unittest.main()
