"""Read a project-bound administrator allowlist. Codex owns execution approval."""
import hashlib
import json
from pathlib import Path
import re

from harness.protected_verification import _protected

POLICY_DIRECTORY = Path('/etc/kmp-agent/host-maintenance')
WORD = re.compile(r'[A-Za-z0-9_./:=,+@%-]+')


def authorize(root, command, argv, args):
    if (not isinstance(args, dict) or 'prefix_rule' in args
            or args.get('sandbox_permissions', 'require_escalated') != 'require_escalated'
            or len(argv) < 3 or argv[:2] != ['/usr/bin/sudo', '-n']
            or not Path(argv[2]).is_absolute()
            or not all(WORD.fullmatch(word) for word in argv)
            or command != ' '.join(argv)):
        raise ValueError('host maintenance requires the exact registered sudo command')
    key = hashlib.sha256(str(root).encode()).hexdigest()
    path = POLICY_DIRECTORY / (key + '.json')
    if not path.exists():
        raise ValueError(
            'host maintenance policy is missing; this PreToolUse hook cannot require '
            'a one-time Codex approval for sudo. Bootstrap the policy and prompt rule '
            'from a separate administrator session'
        )
    policy = json.loads(_protected(path).read_text())
    if (policy.get('schema_version') != 1 or policy.get('project_root') != str(root)
            or not isinstance(policy.get('commands'), list) or argv not in policy['commands']):
        raise ValueError('host maintenance command is absent from the administrator policy')
    # Validate the privileged entry point independently of the worktree and PATH.
    if not _protected(Path(argv[2])).is_file():
        raise ValueError('host maintenance executable must be a protected file')
