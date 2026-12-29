"""Set up internal Authentik sign-in in the review service's environment (see docs/GUIDE.md)."""

import argparse
import ipaddress
import os
import re
import secrets
from pathlib import Path

from nnslr_tools.review_auth import write_private


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxy-ips', help='Comma-separated socket peer IPs')
    parser.add_argument('--hosts', help='Comma-separated internal DNS names')
    parser.add_argument('--group', help='Exact Authentik group for portal administrators')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--new-secret', action='store_true')
    parser.add_argument('--off', action='store_true', help='Remove internal SSO settings only')
    args = parser.parse_args()
    path = Path(os.environ.get('NNSLR_REVIEW_ENV_FILE', '/etc/speedlimits-web.env'))
    if not path.is_file() or path.is_symlink():
        parser.error('Install the review service first. Its environment must be a regular file.')
    text = path.read_text(encoding='utf-8')
    old = dict(line.split('=', 1) for line in text.splitlines() if line.startswith('NNSLR_') and '=' in line)
    keys = ('NNSLR_INTERNAL_PROXY_IPS', 'NNSLR_INTERNAL_HOSTS', 'NNSLR_INTERNAL_GROUP', 'NNSLR_INTERNAL_PROXY_SECRET')
    kept = [line for line in text.splitlines() if line.partition('=')[0] not in keys]
    if args.off:
        if args.new_secret or args.proxy_ips or args.hosts or args.group:
            parser.error('Use --off on its own or with --dry-run.')
        action = 'Remove internal SSO settings'
    else:
        if not (args.proxy_ips and args.hosts and args.group):
            parser.error('Set --proxy-ips, --hosts and --group together.')
        if not re.fullmatch(r'[A-Fa-f0-9:.,]+', args.proxy_ips):
            parser.error('Expected comma-separated IP addresses.')
        try:
            ips = [str(ipaddress.ip_address(value)) for value in args.proxy_ips.split(',')]
        except ValueError:
            parser.error('Expected comma-separated IP addresses.')
        hosts = args.hosts.lower().split(',')
        if any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', part) for host in hosts for part in host.split('.')):
            parser.error('Expected exact internal DNS names, without ports or wildcards.')
        if set(hosts).intersection(old.get('NNSLR_PUBLIC_HOSTS', '').lower().replace(' ', '').split(',')):
            parser.error('A public reviewer host cannot also be an internal host.')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', args.group):
            parser.error('Expected one group name.')
        secret = old.get(keys[-1], '')
        rotate = args.new_secret or not secret
        if rotate:
            secret = secrets.token_hex(32)
        if not re.fullmatch(r'[a-f0-9]{64}', secret) or secret in (old.get('NNSLR_PROXY_SECRET'), old.get('NNSLR_REVIEW_TOKEN')):
            parser.error('Use --new-secret for a separate internal proxy proof.')
        values = (','.join(ips), ','.join(hosts), args.group, secret)
        kept.extend(f'{key}={value}' for key, value in zip(keys, values, strict=True))
        action = 'Configure internal SSO with a ' + ('new' if rotate else 'preserved') + ' proxy secret'
    if args.dry_run:
        print(f'[dry run] {action}.')
        return
    write_private(path, '\n'.join(kept) + '\n')
    print(f'{action}. Restart speedlimits-web to apply the settings.')


if __name__ == '__main__':
    main()
