"""Exercise Compose interpolation with synthetic values only. Print no configuration."""
import json
import os
import secrets
import subprocess


def main():
    services = ('pantry', 'meals', 'fatsecret', 'lavka')
    admin = secrets.token_hex(24)
    passwords = {k: secrets.token_hex(24) for k in services}
    env = dict(os.environ, POSTGRES_PASSWORD=admin)
    env.pop('COMPOSE_ENV_FILES', None)
    env.update({f'EDA_{k.upper()}_PASSWORD': v for k, v in passwords.items()})
    result = subprocess.run(
        ['docker', 'compose', '--env-file', os.devnull, '--profile', 'tools',
         'config', '--format', 'json'], env=env, capture_output=True, check=True)
    config = json.loads(result.stdout)['services']
    for service, own in passwords.items():
        spec = config[service]
        settings = spec['environment']
        assert settings['PGUSER'] == 'eda_mcp_' + service
        assert settings['PGPASSWORD'] == own
        assert settings['EDA_MCP_SERVICE'] == service
        assert 'EDA_MCP_ADMIN' not in settings
        full = json.dumps(spec)
        assert admin not in full
        assert all(p not in full for p in passwords.values() if p != own)
    print('MCP Compose credentials isolated.')


if __name__ == '__main__':
    main()
