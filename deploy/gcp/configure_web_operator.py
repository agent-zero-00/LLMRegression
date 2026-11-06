#!/usr/bin/env python3
"""Create a private Caddy operator hash without enabling public ingress.

First-use operator tooling for the prepared Linux host. Run with sudo in a TTY.
Never print the password/hash or pass plaintext in command-line arguments.
"""
from __future__ import annotations

import getpass
import grp
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import warnings

CADDY = Path('/usr/bin/caddy')
AUTH = Path('/etc/caddy/llmregression.auth')
CADDY_SHA256 = 'a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf'
PROJECT_SERVICES = ('llmreg-dashboard.service', 'llmreg-ollama.service',
                    'postgresql@18-main.service')


class SetupError(Exception):
    """Only secret-free operator guidance belongs in these messages."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SetupError(message)


def service_state(flag: str, name: str) -> str:
    # is-enabled/is-active return nonzero for intentionally masked/stopped units.
    result = subprocess.run(['/usr/bin/systemctl', flag, name],
                            capture_output=True, text=True, timeout=15, check=False)
    return result.stdout.strip()


def check_services() -> None:
    for name in ('caddy.service', 'caddy-api.service'):
        require(service_state('is-enabled', name) == 'masked',
                'Caddy must remain masked during this private credential step.')
        require(service_state('is-active', name) == 'inactive',
                'Caddy is not inactive; inspect it before configuring credentials.')
    for name in PROJECT_SERVICES:
        require(service_state('is-active', name) == 'active',
                'An existing project service is not active. Inspect before continuing.')


def main() -> int:
    require(sys.platform == 'linux' and os.geteuid() == 0,
            'Run this helper through sudo on the prepared Linux VM.')
    require(sys.stdin.isatty() and sys.stderr.isatty(),
            'An interactive terminal is required; use gcloud compute ssh with -- -t.')
    require(not AUTH.exists() and not AUTH.is_symlink(),
            'A credential file already exists. Stop; do not replace it automatically.')
    directory = AUTH.parent.stat()
    require(AUTH.parent.is_dir() and not AUTH.parent.is_symlink()
            and directory.st_uid == 0 and not directory.st_mode & 0o022,
            'Expected a root-owned /etc/caddy directory without group/world writes.')
    require(CADDY.is_file() and not CADDY.is_symlink()
            and hashlib.sha256(CADDY.read_bytes()).hexdigest() == CADDY_SHA256,
            'Installed Caddy identity differs from the verified installation receipt.')
    caddy_gid = grp.getgrnam('caddy').gr_gid
    check_services()
    os.umask(0o077)

    print('Create the separate web operator login: operator')
    print('Use a unique 20-128 character passphrase; keep it in your password manager.')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        password = getpass.getpass('New web operator password (hidden): ')
        repeated = getpass.getpass('Enter the same password again (hidden): ')
    require(password == repeated, 'Passwords did not match; no credential was saved.')
    require(20 <= len(password) <= 128 and password.isascii()
            and all(32 <= ord(char) <= 126 for char in password)
            and password == password.strip(),
            'Use 20-128 printable ASCII characters with no leading/trailing spaces.')
    result = subprocess.run([str(CADDY), 'hash-password', '--algorithm', 'argon2id'],
                            input=password + '\n', capture_output=True, text=True,
                            timeout=60, check=False)
    del password, repeated
    require(result.returncode == 0, 'Caddy password hashing failed; no credential was saved.')
    hashed = result.stdout.strip()
    require(bool(re.fullmatch(
        r'\$argon2id\$v=19\$m=\d+,t=\d+,p=\d+\$[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+',
        hashed)), 'Caddy returned an unexpected hash format; no credential was saved.')

    # Same-directory atomic, exclusive publication: existing credentials are
    # never overwritten, and readers never see a partly written hash.
    descriptor, temporary = tempfile.mkstemp(prefix='.llmreg-auth-', dir=AUTH.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='ascii', newline='\n') as output:
            output.write('operator ' + hashed + '\n')
            output.flush()
            os.fchown(output.fileno(), 0, caddy_gid)
            os.fchmod(output.fileno(), 0o640)
            os.fsync(output.fileno())
        os.link(temporary, AUTH, follow_symlinks=False)
        parent_fd = os.open(AUTH.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)
    saved = AUTH.stat()
    require(stat.S_ISREG(saved.st_mode) and stat.S_IMODE(saved.st_mode) == 0o640
            and saved.st_uid == 0 and saved.st_gid == caddy_gid,
            'Credential permission verification failed; inspect the private file.')
    read_check = subprocess.run(['/usr/sbin/runuser', '-u', 'caddy', '--',
                                 '/usr/bin/test', '-r', str(AUTH)],
                                capture_output=True, timeout=15, check=False)
    require(read_check.returncode == 0, 'Caddy cannot read its credential file; inspect permissions.')
    check_services()
    print(json.dumps({
        'credential_saved': True,
        'username': 'operator',
        'algorithm': 'argon2id',
        'file': str(AUTH),
        'permissions': '0640 root:caddy',
        'caddy_can_read': True,
        'caddy_units': 'masked/inactive',
        'existing_project_services': 'active',
        'model_requests': 0,
        'public_ingress_changes': False,
        'next': 'HTTPS/proxy configuration and authentication verification are still pending',
    }, indent=2))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except SetupError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
    except (KeyboardInterrupt, Exception) as error:
        # Subprocess results and variables may contain credential material.
        # Do not include their repr/traceback in operator output.
        print(f'Credential setup stopped ({type(error).__name__}). '
              'No service or firewall change was requested. '
              'Inspect before repeating; do not display the private authentication file.',
              file=sys.stderr)
        raise SystemExit(1)
