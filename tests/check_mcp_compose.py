"""Exercise Compose interpolation with synthetic values only. Print no configuration."""
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path


def check_running(services):
    """Inspect only network IDs, never the container environment."""
    def networks(service):
        container = subprocess.check_output(
            ['docker', 'compose', 'ps', '-q', service], text=True, stderr=subprocess.PIPE).strip()
        assert container
        ids = subprocess.check_output(
            ['docker', 'inspect', '--format', '{{range .NetworkSettings.Networks}}{{println .NetworkID}}{{end}}',
             container], text=True, stderr=subprocess.PIPE)
        return set(ids.split())

    database = networks('postgres')
    seen = set()
    for service in services:
        attached = networks(service)
        assert len(attached) == 1 and attached <= database and not attached & seen
        seen.update(attached)
    print('Running MCP containers have separate database networks.')


def main():
    services = ('pantry', 'meals', 'fatsecret', 'lavka')
    admin = secrets.token_hex(24)
    passwords = {k: secrets.token_hex(24) for k in services}
    tokens = {k: secrets.token_hex(32) for k in services}
    importer = secrets.token_hex(24)
    env = dict(os.environ, POSTGRES_PASSWORD=admin, EDA_RECIPE_IMPORT_PASSWORD=importer)
    env.pop('COMPOSE_ENV_FILES', None)
    env.update({f'EDA_{k.upper()}_PASSWORD': v for k, v in passwords.items()})
    env.update({f'EDA_{k.upper()}_MCP_TOKEN': v for k, v in tokens.items()})
    result = subprocess.run(
        ['docker', 'compose', '--env-file', os.devnull, '--profile', '*',
         'config', '--format', 'json'], env=env, capture_output=True, check=True)
    project = json.loads(result.stdout)
    config = project['services']
    db = config['postgres']
    assert not db.get('ports')
    for spec in config.values():
        assert not spec.get('network_mode') and not spec.get('privileged')
        assert all(p['host_ip'] == '127.0.0.1' for p in spec.get('ports', []))
    for name in (*services, 'access'):
        nets = set(config[name]['networks'])
        assert len(nets) == 1 and nets <= set(db['networks'])
        net = project['networks'][next(iter(nets))]
        assert net.get('driver', 'bridge') == 'bridge' and not net.get('external')
        for other, spec in config.items():
            if other not in (name, 'postgres'):
                assert not nets.intersection(spec['networks'])
    for name, spec in config.items():
        assert all(t not in json.dumps(spec) for k, t in tokens.items() if k != name)
        if name not in ('import-unitools', 'access-admin'):
            assert importer not in json.dumps(spec)
        assert 'import-unitools' not in spec.get('depends_on', {})
    examples = Path('contracts/menu/v1/examples.json')
    preview, = [v for v in config['access']['volumes'] if v['target'] == '/contracts/menu/v1/examples.json']
    assert preview['type'] == 'bind' and preview['read_only']
    assert not preview.get('bind', {}).get('create_host_path', False)
    assert examples.is_file() and examples.samefile(preview['source'])
    job = config['import-unitools']
    assert job['profiles'] == ['tools'] and set(job['depends_on']) == {'postgres'}
    assert job['environment'] == dict(PGHOST='postgres', PGDATABASE='eda',
                                      PGUSER='eda_recipe_import', PGPASSWORD=importer)
    mount, = job['volumes']
    assert job['read_only'] and mount['type'] == 'bind' and mount['read_only']
    assert mount['target'] == '/input/unitools-recipes-v1.json'
    assert not mount.get('bind', {}).get('create_host_path', False)
    assert admin not in json.dumps(job)
    for service, own in passwords.items():
        spec = config[service]
        settings = spec['environment']
        assert settings['EDA_LOCAL_MCP_TOKEN'] == tokens[service]
        assert settings['PGUSER'] == 'eda_mcp_' + service
        assert settings['PGPASSWORD'] == own
        assert settings['EDA_MCP_SERVICE'] == service
        assert 'EDA_MCP_ADMIN' not in settings
        full = json.dumps(spec)
        assert admin not in full
        assert all(p not in full for p in passwords.values() if p != own)
    print('MCP networks, ports and credentials isolated.')
    if '--running' in sys.argv[1:]:
        check_running(services)


if __name__ == '__main__':
    main()
