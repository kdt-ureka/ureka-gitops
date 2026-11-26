#!/usr/bin/env python3
"""Validate a published image and change only one EKS dev image pair (stdlib only)."""
import argparse
import os
from pathlib import Path
import re

SERVICES = frozenset(('auth', 'chat', 'content', 'ops', 'recommend', 'frontend'))
ROOT = Path(__file__).resolve().parents[1]


class InvalidInput(ValueError):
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


def image_path(service):
    if service not in SERVICES:
        raise InvalidInput('service is not allowed')
    return 'environments/eks/dev/ureka-' + service + '.yaml'


def patch_values(text, service, tag, digest):
    image_path(service)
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


def update_file(root, service, tag, digest):
    root = Path(root).resolve()
    path = root / image_path(service)
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise InvalidInput('target must be a regular file inside the fixed dev path')
    before = path.read_text()
    after, old_tag, old_digest = patch_values(before, service, tag, digest)
    if after != before:
        path.write_text(after)
    return after != before, old_tag, old_digest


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
    except (InvalidInput, OSError):
        parser.exit(1, 'Image input/values validation failed; no input values printed.\n')


if __name__ == '__main__':
    main()
