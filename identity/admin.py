"""Offline management. Only write new files, never replace an active config."""
import argparse
import json
import os
import sys
from pathlib import Path

from accounts import Accounts, add_user, initial, load


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_subparsers(dest='command', required=True)
    actions.add_parser('init')
    add = actions.add_parser('add')
    add.add_argument('email')
    add.add_argument('--verified', required=True, action='store_true')
    bind = actions.add_parser('bind')
    bind.add_argument('email')
    bind.add_argument('provider', choices=['google', 'yandex'])
    bind.add_argument('code')
    args = parser.parse_args()
    path = Path(os.getenv('EDA_IDENTITY_DIR', 'identity-private')) / 'config.json'
    if args.command == 'init':
        config = initial()
    else:
        config = load(path)
        path = path.with_suffix('.json.new')
        if args.command == 'add':
            if sys.stdin.isatty():
                raise ValueError('Use stdin')
            add_user(config, args.email, sys.stdin.buffer.read(2048).decode().removesuffix('\n').removesuffix('\r'))
        else:
            user = Accounts(config).emails[args.email]
            if args.provider in user:
                raise ValueError('Already bound')
            user[args.provider] = args.code
        Accounts(config)
    os.umask(0o077)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(config, stream, indent=2)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, TypeError):
        sys.exit('Проверьте параметры, каталог, уникальность профиля и наличие целевого файла.')
