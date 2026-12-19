#!/usr/bin/env python3
"""Validate a published image and change only one EKS dev image pair (stdlib only)."""
import argparse
import os
from pathlib import Path
import re
import stat
import tempfile

# Fixed target files per service. Only chat has two (API and worker share one image).
IMAGE_FILES = {name: ('environments/eks/dev/ureka-' + name + '.yaml',)
               for name in ('auth', 'chat', 'content', 'ops', 'recommend', 'frontend')}
IMAGE_FILES['chat'] += ('environments/eks/dev/ureka-chat-worker.yaml',)
SERVICES = frozenset(IMAGE_FILES)
ROOT = Path(__file__).resolve().parents[1]


class InvalidInput(ValueError):
    pass


class RestoreFailed(OSError):
    pass


def validate(service, tag, digest, source_repo, source_sha, source_run_url):
    if service not in SERVICES:
        raise InvalidInput('service is not allowed')
    if not re.fullmatch(r'sha-[0-9a-f]{40}', tag):
        raise InvalidInput('invalid image tag')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise InvalidInput('invalid image digest')
    if not re.fullmatch(r'[0-9a-f]{40}', source_sha) or tag != 'sha-' + source_sha:
        raise InvalidInput('tag must match source SHA')
    if source_repo != 'kdt-ureka/ureka-' + service:
        raise InvalidInput('source repository does not match service')
    if not re.fullmatch(r'https://github\.com/' + re.escape(source_repo) + r'/actions/runs/[1-9][0-9]*', source_run_url):
        raise InvalidInput('invalid source run URL')


def image_paths(service):
    if service not in SERVICES:
        raise InvalidInput('service is not allowed')
    return IMAGE_FILES[service]


def image_path(service):
    paths = image_paths(service)
    if len(paths) != 1:
        raise InvalidInput('service has several image files')
    return paths[0]


def patch_values(text, service, tag, digest):
    image_paths(service)
    if not re.fullmatch(r'sha-[0-9a-f]{40}', tag) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise InvalidInput('invalid image pair')
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if re.match(r'^image\s*:', line)]
    if len(starts) != 1:
        raise InvalidInput('exactly one image block is required')
    start = starts[0]
    if lines[start].rstrip('\n') != 'image:':
        raise InvalidInput('image block must use the strict format')
    end = next((i for i in range(start + 1, len(lines))
                if lines[i].strip() and not lines[i].startswith((' ', '\t', '#'))), len(lines))
    positions = {}
    for name, pattern in [('repository', re.escape('ureka/' + service)),
                          ('tag', r'sha-[0-9a-f]{40}'), ('digest', r'sha256:[0-9a-f]{64}')]:
        hits = [i for i, line in enumerate(lines) if re.match(r'^  ' + name + r'\s*:', line)]
        if len(hits) != 1 or not start < hits[0] < end:
            raise InvalidInput('image key must occur exactly once in image block: ' + name)
        match = re.fullmatch('  ' + name + ': (' + pattern + ')\n?', lines[hits[0]])
        if not match:
            raise InvalidInput('invalid existing image key: ' + name)
        positions[name] = (hits[0], match[1])
    old_tag, old_digest = positions['tag'][1], positions['digest'][1]
    for name, value in [('tag', tag), ('digest', digest)]:
        i = positions[name][0]
        lines[i] = '  ' + name + ': ' + value + ('\n' if lines[i].endswith('\n') else '')
    return ''.join(lines), old_tag, old_digest


def patch_all(texts, service, tag, digest):
    """Patch every target file of a service; all files must hold the same current pair."""
    paths = image_paths(service)
    if set(texts) != set(paths):
        raise InvalidInput('files do not match the service target list')
    afters, pairs = {}, set()
    for path in paths:
        afters[path], old_tag, old_digest = patch_values(texts[path], service, tag, digest)
        pairs.add((old_tag, old_digest))
    if len(pairs) != 1:
        raise InvalidInput('image files hold different current pairs')
    old_tag, old_digest = pairs.pop()
    return afters, old_tag, old_digest


def update_file(root, service, tag, digest):
    root = Path(root).resolve()
    befores = {}
    for rel in image_paths(service):
        path = root / rel
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            raise InvalidInput('target must be a regular file inside the fixed dev path')
        befores[rel] = path.read_text()
    afters, old_tag, old_digest = patch_all(befores, service, tag, digest)
    changed = [rel for rel, after in afters.items() if after != befores[rel]]
    staged = []
    try:
        # Complete files are written beside the targets first, so no target is ever truncated.
        for rel in changed:
            staged.append((rel, stage(root / rel, afters[rel])))
    except OSError:
        discard([temp for _, temp in staged])
        raise
    replaced = []
    try:
        for rel, temp in staged:
            os.replace(temp, root / rel)
            replaced.append(rel)
    except OSError:
        discard([temp for rel, temp in staged if rel not in replaced])
        try:
            for rel in replaced:
                os.replace(stage(root / rel, befores[rel]), root / rel)
        except OSError:
            raise RestoreFailed('image files may be inconsistent; restore them manually') from None
        raise
    return bool(changed), old_tag, old_digest


def stage(target, text):
    """Write the full text to a new, uniquely named file beside target (never follows a planted name)."""
    handle, name = tempfile.mkstemp(prefix='.' + target.name + '.', suffix='.tmp', dir=target.parent)
    temp = Path(name)
    try:
        with os.fdopen(handle, 'w') as out:
            out.write(text)
        os.chmod(temp, stat.S_IMODE(target.stat().st_mode))
    except OSError:
        discard([temp])
        raise
    return temp


def discard(paths):
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


def inputs_from_env():
    return {key: os.environ.get(env, '') for key, env in {
        'service': 'IMAGE_SERVICE', 'tag': 'IMAGE_TAG', 'digest': 'IMAGE_DIGEST',
        'source_repo': 'SOURCE_REPO', 'source_sha': 'SOURCE_SHA', 'source_run_url': 'SOURCE_RUN_URL'}.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--validate-only', action='store_true')
    args = parser.parse_args()
    values = inputs_from_env()
    try:
        validate(**values)
        if not args.validate_only:
            changed, _, _ = update_file(ROOT, values['service'], values['tag'], values['digest'])
            print('dev image updated' if changed else 'dev image unchanged')
    except RestoreFailed:
        parser.exit(1, 'Image files may be inconsistent; restore them from git manually. No input values printed.\n')
    except (InvalidInput, OSError):
        parser.exit(1, 'Image input/values validation failed; no input values printed.\n')


if __name__ == '__main__':
    main()
