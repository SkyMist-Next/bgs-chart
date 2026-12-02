#!/usr/bin/env python3
"""Offline chart contract checks; run with Python + PyYAML and Helm."""
import json
import pathlib
import subprocess
import yaml
ROOT = pathlib.Path(__file__).resolve().parents[1]
for profile, replicas in [('local', 1), ('production', 2)]:
    cmd = ['helm', 'template', 'contract', str(ROOT), '-n', 'contract', '-f', str(ROOT / f'values-{profile}.yaml'), '--set', 'image.repository=bgs,image.tag=test,publicService.hostname=bgs.example']
    expected_secret = 'bgs-local-tls' if profile == 'local' else 'contract-bgs-tls'
    rendered = subprocess.check_output(cmd)
    assert rendered == subprocess.check_output(cmd), 'Nondeterministic rendering'
    docs = [d for d in yaml.safe_load_all(rendered) if d]
    certificates = [d for d in docs if d['kind'] == 'Certificate']
    assert len(certificates) == int(profile == 'production')
    if certificates:
        spec = certificates[0]['spec']
        assert spec['secretName'] == expected_secret
        assert spec['commonName'] == 'bgs.example'
        assert spec['dnsNames'] == ['bgs.example']
        assert spec['issuerRef'] == {'name': 'bgs-ca', 'kind': 'Issuer', 'group': 'cert-manager.io'}
        assert spec['privateKey']['rotationPolicy'] == 'Always' and not spec['isCA']
        assert 'server auth' in spec['usages']
    assert not any(d['kind'] in ('Gateway', 'HTTPRoute', 'TCPRoute', 'TLSRoute', 'BackendTrafficPolicy') for d in docs)
    public = [d for d in docs if d['kind'] == 'Service' and d['spec'].get('type') == 'LoadBalancer']
    assert len(public) == 1 and public[0]['metadata']['name'] == 'contract-bgs'
    spec = public[0]['spec']
    assert spec['externalTrafficPolicy'] == 'Cluster' and spec['ipFamilyPolicy'] == 'PreferDualStack'
    assert spec['selector'] == {'app.kubernetes.io/instance': 'contract', 'skymist.io/public': 'true'}
    assert {(p['port'], p['targetPort']) for p in spec['ports']} == {(1119, 'frontend'), (443, 'https')}
    assert public[0]['metadata']['annotations']['external-dns.alpha.kubernetes.io/hostname'] == 'bgs.example'
    deployments = [d for d in docs if d['kind'] == 'Deployment']
    assert len(deployments) == 7
    realm_worker = next(d for d in deployments if d['metadata']['name'].endswith('-realm'))
    assert realm_worker['spec']['template']['spec']['containers'][0]['args'] == ['node', 'realm.js']
    social_worker = next(d for d in deployments if d['metadata']['name'].endswith('-social'))
    social_pod = social_worker['spec']['template']['spec']
    social_container = social_pod['containers'][0]
    assert social_container['args'] == ['node', 'social.js']
    assert social_container['ports'] == [{'name': 'health', 'containerPort': 8081}]
    assert social_container['resources'] == realm_worker['spec']['template']['spec']['containers'][0]['resources']
    assert social_container['readinessProbe']['httpGet'] == {'path': '/ready', 'port': 'health'}
    assert social_container['startupProbe']['httpGet'] == {'path': '/ready', 'port': 'health'}
    assert social_container['livenessProbe']['httpGet'] == {'path': '/alive', 'port': 'health'}
    assert social_worker['spec']['strategy']['rollingUpdate'] == {'maxUnavailable': 0, 'maxSurge': 1}
    assert social_pod['terminationGracePeriodSeconds'] == 30
    assert social_pod['securityContext']['runAsNonRoot'] and social_pod['securityContext']['seccompProfile']['type'] == 'RuntimeDefault'
    assert social_container['securityContext'] == {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}}
    realm_env = {e['name']: e for e in realm_worker['spec']['template']['spec']['containers'][0]['env']}
    social_env = {e['name']: e for e in social_container['env']}
    for key in ['RABBITMQ_SERVICE_NAME', 'RABBITMQ_USERNAME', 'RABBITMQ_PASSWORD', 'DATABASE_URL', 'REDIS_PASSWORD', 'REDIS_SENTINEL_PASSWORD']:
        assert social_env[key] == realm_env[key]
    labels = social_worker['spec']['template']['metadata']['labels']
    assert labels['skymist.io/redis-client'] == 'contract'
    assert social_worker['spec']['selector']['matchLabels'].items() <= labels.items()
    assert not any(d['kind'] == 'Service' and d['spec'].get('selector') and
                   all(labels.get(k) == v for k, v in d['spec']['selector'].items()) for d in docs)
    public_pods = {d['metadata']['name'] for d in deployments if d['spec']['template']['metadata']['labels'].get('skymist.io/public') == 'true'}
    assert public_pods == {'contract-bgs-frontend', 'contract-bgs-rest'}
    assert not any(d['kind'] == 'Service' and d['metadata']['name'] in public_pods for d in docs)
    social_pdb = [d for d in docs if d['kind'] == 'PodDisruptionBudget' and d['metadata']['name'] == social_worker['metadata']['name']]
    assert len(social_pdb) == int(replicas > 1)
    if social_pdb:
        assert social_pdb[0]['spec']['selector'] == social_worker['spec']['selector']
        assert social_pdb[0]['spec']['maxUnavailable'] == 1
    assert all(d['spec']['replicas'] == replicas for d in deployments)
    users = [d for d in docs if d['kind'] == 'User']
    runtime = [d for d in users if d['metadata']['labels']['skymist.io/database-role'] == 'bgs-runtime']
    assert len(runtime) == 1 and runtime[0]['spec']['name'] and runtime[0]['spec']['host'] == '%'
    config = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata'].get('labels', {}).get('skymist.io/connection-type') == 'bgs-redis')
    assert 'PASSWORD' not in config['data']
    assert config['data']['REDIS_PASSWORD_SECRET_NAME'] == 'contract-redis-auth'
    assert len([d for d in docs if d['kind'] == 'MariaDB']) == (profile == 'local')
    for d in deployments:
        pod = d['spec']['template']['spec']
        assert not any(v['name'] == 'sql-logs' for v in pod['volumes'])
        assert not any(m['name'] == 'sql-logs' for m in pod['containers'][0]['volumeMounts'])
        frontend = d['metadata']['name'].endswith(('-frontend', '-rest'))
        cert_volumes = [v for v in pod['volumes'] if v['name'] == 'certs']
        assert len(cert_volumes) == int(frontend)
        if frontend:
            secret = cert_volumes[0]['secret']
            assert secret['secretName'] == expected_secret
            assert secret['defaultMode'] == 0o440
            assert {i['key'] for i in secret['items']} == {'tls.crt', 'tls.key'}
            assert pod['securityContext']['fsGroup'] == 1000
            mount = next(m for m in pod['containers'][0]['volumeMounts'] if m['name'] == 'certs')
            assert mount['readOnly'] and 'subPath' not in mount
        env = {e['name']: e.get('value') for e in pod['containers'][0]['env']}
        assert 'BGS_SQL_LOG_FILE' not in env
        assert env['BGS_IP_BANS_ENABLED'] == 'true'
        assert not {'BGS_PROXY_PROTOCOL', 'BGS_TRUSTED_PROXY_CIDRS', 'BGS_TRUSTED_PROXY_CIDRS_FILE', 'BGS_TRUSTED_HTTP_PROXY_CIDRS'} & env.keys()
        assert not any(v['name'] == 'trusted-proxies' for v in pod['volumes'])
        assert env['BGS_TLS_SERVER_NAME'] == 'bgs.example'
        assert env['BGS_TLS'] == ('true' if frontend else 'false')
        assert pod['automountServiceAccountToken'] is False
        assert pod['initContainers'][0]['args'][-1] == 'wait'
        assert next(e['value'] for e in pod['containers'][0]['env'] if e['name'] == 'WEB_AUTH_URL') == 'https://bgs.example/bnetserver/login/'
    print(f'{profile}: deterministic render, seven deployments, private social worker, database users, schema gate and Redis discovery passed')

    enabled = cmd + ['--set', 'logging.sql.enabled=true']
    enabled_docs = [d for d in yaml.safe_load_all(subprocess.check_output(enabled)) if d]
    enabled_deployments = [d for d in enabled_docs if d['kind'] == 'Deployment']
    assert len(enabled_deployments) == len(deployments)
    for d in enabled_deployments:
        pod = d['spec']['template']['spec']
        container = pod['containers'][0]
        assert pod['securityContext']['runAsUser'] == pod['securityContext']['fsGroup'] == 1000
        assert {'name': 'sql-logs', 'emptyDir': {'sizeLimit': '64Mi'}} in pod['volumes']
        assert {'name': 'sql-logs', 'mountPath': '/var/log/bgs/sql'} in container['volumeMounts']
        assert {'name': 'BGS_SQL_LOG_FILE', 'value': '/var/log/bgs/sql/sequelize.log'} in container['env']
        assert not any(e['name'] == 'BGS_SQL_LOG_FILE' for e in pod['initContainers'][0]['env'])

invalid = subprocess.run(cmd + ['--set-string', 'logging.sql.enabled=true'], capture_output=True)
assert invalid.returncode != 0 and (b'logging.sql.enabled' in invalid.stderr or b'/logging/sql/enabled' in invalid.stderr)
print('SQL log opt-in and Pod-local storage validated in both profiles')

social_resources = {'requests': {'cpu': '250m', 'memory': '256Mi'}, 'limits': {'memory': '768Mi'}}
for social_replicas in [1, 3]:
    custom = cmd + ['--set', f'services.social.replicas={social_replicas}', '--set-json', 'services.social.resources=' + json.dumps(social_resources)]
    docs = [d for d in yaml.safe_load_all(subprocess.check_output(custom)) if d]
    worker = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'contract-bgs-social')
    assert worker['spec']['replicas'] == social_replicas
    assert worker['spec']['template']['spec']['containers'][0]['resources'] == social_resources
    assert all(d['spec']['replicas'] == 2 for d in docs if d['kind'] == 'Deployment' and d != worker)
    assert len([d for d in docs if d['kind'] == 'PodDisruptionBudget' and d['metadata']['name'] == 'contract-bgs-social']) == int(social_replicas > 1)
for invalid in ['services.social.replicas=0', 'services.social=invalid', 'services.social=null']:
    result = subprocess.run(cmd + ['--set', invalid], capture_output=True)
    assert result.returncode != 0 and b'social' in result.stderr
print('Social worker replica/resource overrides, disruption budget and values validation passed')

override = 'https://bgs.local:8443/bnetserver/login/'
docs = list(yaml.safe_load_all(subprocess.check_output(cmd + ['--set', f'webAuthUrl={override}'])))
for d in docs:
    if d and d['kind'] == 'Deployment':
        assert next(e['value'] for e in d['spec']['template']['spec']['containers'][0]['env'] if e['name'] == 'WEB_AUTH_URL') == override
print('Explicit web-auth URL, including forwarded port, reaches every BGS deployment')

# Managed Secret overrides must reach both TLS consumers.
custom = cmd + ['--set', 'certificate.secretName=custom-tls,certificate.issuerRef.name=custom-ca']
docs = [d for d in yaml.safe_load_all(subprocess.check_output(custom)) if d]
assert next(d for d in docs if d['kind'] == 'Certificate')['spec']['issuerRef']['name'] == 'custom-ca'
assert next(d for d in docs if d['kind'] == 'Certificate')['spec']['secretName'] == 'custom-tls'
assert next(v for v in next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'].endswith('-rest'))['spec']['template']['spec']['volumes'] if v['name'] == 'certs')['secret']['secretName'] == 'custom-tls'
frontend = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'].endswith('-frontend'))
assert next(v for v in frontend['spec']['template']['spec']['volumes'] if v['name'] == 'certs')['secret']['secretName'] == 'custom-tls'
for endpoint in ['frontendSecret', 'restSecret']:
    result = subprocess.run(cmd + ['--set', f'publicService.{endpoint}=conflicting'], capture_output=True)
    assert result.returncode != 0 and b'overrides must match' in result.stderr
external = cmd + ['--set', 'certificate.enabled=false,publicService.frontendSecret=external-front,publicService.restSecret=external-rest']
docs = [d for d in yaml.safe_load_all(subprocess.check_output(external)) if d]
assert not any(d['kind'] == 'Certificate' for d in docs)
assert next(v for v in next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'].endswith('-rest'))['spec']['template']['spec']['volumes'] if v['name'] == 'certs')['secret']['secretName'] == 'external-rest'
frontend = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'].endswith('-frontend'))
assert next(v for v in frontend['spec']['template']['spec']['volumes'] if v['name'] == 'certs')['secret']['secretName'] == 'external-front'
print('Managed certificate overrides, conflicting Secret rejection, and external Secret compatibility passed')


for enabled in ['true', 'false']:
    docs = [d for d in yaml.safe_load_all(subprocess.check_output(cmd + ['--set', f'security.ipBansEnabled={enabled}'])) if d]
    for d in docs:
        if d['kind'] == 'Deployment':
            env = {e['name']: e.get('value') for e in d['spec']['template']['spec']['containers'][0]['env']}
            assert env['BGS_IP_BANS_ENABLED'] == enabled
print('Default and disabled IP bans passed')

# PROXY v2 reaches only the frontend, which keeps TLS and needs a trusted network source.
PROXY_ENV = {'BGS_PROXY_PROTOCOL', 'BGS_TRUSTED_PROXY_CIDRS', 'BGS_TRUSTED_PROXY_CIDRS_FILE', 'BGS_TRUSTED_HTTP_PROXY_CIDRS'}
def proxy_render(*values):
    args = cmd + ['--set', 'publicService.proxyProtocol=v2']
    for value in values:
        args += ['--set-json', value]
    return [d for d in yaml.safe_load_all(subprocess.check_output(args)) if d and d['kind'] == 'Deployment']
for deployments in [proxy_render('publicService.trustedProxyCIDRs=["192.0.2.0/24","2001:db8::/32"]'),
                    proxy_render('publicService.trustedProxyConfigMap={"name":"skymist-trusted-proxy-networks","key":"trusted-networks"}'),
                    proxy_render('publicService.trustedProxyCIDRs=["192.0.2.0/24"]', 'publicService.trustedProxyConfigMap={"name":"edge","key":"networks.txt"}')]:
    for d in deployments:
        pod = d['spec']['template']['spec']
        container = pod['containers'][0]
        env = {e['name']: e.get('value') for e in container['env']}
        volumes = [v for v in pod['volumes'] if v['name'] == 'trusted-proxies']
        mounts = [m for m in container['volumeMounts'] if m['name'] == 'trusted-proxies']
        if not d['metadata']['name'].endswith('-frontend'):
            assert not PROXY_ENV & env.keys() and not volumes and not mounts
            continue
        assert env['BGS_PROXY_PROTOCOL'] == 'v2' and env['BGS_TLS'] == 'true'
        assert 'BGS_TRUSTED_HTTP_PROXY_CIDRS' not in env
        cidrs = env.get('BGS_TRUSTED_PROXY_CIDRS')
        assert cidrs is None or json.loads(cidrs) in (['192.0.2.0/24', '2001:db8::/32'], ['192.0.2.0/24'])
        if 'BGS_TRUSTED_PROXY_CIDRS_FILE' not in env:
            assert cidrs and not volumes and not mounts
            continue
        config_map = volumes[0]['configMap']
        key = config_map['items'][0]['key']
        assert config_map['optional'] is False and config_map['items'] == [{'key': key, 'path': key}]
        assert (config_map['name'], key) in [('skymist-trusted-proxy-networks', 'trusted-networks'), ('edge', 'networks.txt')]
        assert env['BGS_TRUSTED_PROXY_CIDRS_FILE'] == '/config/trusted-proxies/' + key
        assert mounts == [{'name': 'trusted-proxies', 'mountPath': '/config/trusted-proxies', 'readOnly': True}]
for invalid in [[], ['--set', 'publicService.trustedProxyConfigMap.name='], ['--set-json', 'publicService.trustedProxyCIDRs=[]']]:
    result = subprocess.run(cmd + ['--set', 'publicService.proxyProtocol=v2'] + invalid, capture_output=True)
    assert result.returncode != 0 and b'publicService.trustedProxyCIDRs or publicService.trustedProxyConfigMap.name' in result.stderr
for invalid in ['publicService.proxyProtocol=v1', 'publicService.trustedProxyConfigMap.key=a/b']:
    result = subprocess.run(cmd + ['--set', invalid], capture_output=True)
    assert result.returncode != 0 and (b'proxyProtocol' in result.stderr or b'trustedProxyConfigMap' in result.stderr)
# Job names hash every value, so compare the workloads and Services only.
def workloads(args):
    return [d for d in yaml.safe_load_all(subprocess.check_output(args)) if d and d['kind'] in ('Deployment', 'Service')]
off = workloads(cmd + ['--set', 'publicService.trustedProxyConfigMap.name=edge', '--set-json', 'publicService.trustedProxyCIDRs=["192.0.2.0/24"]'])
assert off == workloads(cmd), 'Sources without proxyProtocol=v2 change nothing'
print('Frontend-only PROXY v2 with static CIDRs or the trusted network ConfigMap passed')

# The schema requires both TLS Secrets when certificate issuance is off.
result = subprocess.run(cmd + ['--set', 'certificate.enabled=false,publicService.frontendSecret=,publicService.restSecret=external-rest'], capture_output=True)
assert result.returncode != 0 and b'/publicService/frontendSecret' in result.stderr
print('External TLS Secret schema rule passed')

# Chart 3.0.0 renamed gateway.* to publicService.*; stale values must fail loudly.
result = subprocess.run(cmd + ['--set', 'gateway.hostname=stale'], capture_output=True)
assert result.returncode != 0 and b'renamed to publicService' in result.stderr
custom = cmd + ['--set', 'publicService.loadBalancerClass=io.cilium/bgp-control-plane', '--set-json',
                'publicService.labels={"scope":"public"}', '--set-json', 'publicService.annotations={"service.cilium.io/forwarding-mode":"dsr"}']
public = next(d for d in yaml.safe_load_all(subprocess.check_output(custom)) if d and d['kind'] == 'Service' and d['spec'].get('type') == 'LoadBalancer')
assert public['spec']['loadBalancerClass'] == 'io.cilium/bgp-control-plane' and public['metadata']['labels'] == {'scope': 'public'}
assert public['metadata']['annotations']['service.cilium.io/forwarding-mode'] == 'dsr'
assert public['metadata']['annotations']['external-dns.alpha.kubernetes.io/hostname'] == 'bgs.example'
print('Public LoadBalancer Service settings and renamed-values guard passed')

# Opt-in Realm ACLs must be loaded by both processes on every replica restart.
docs = [d for d in yaml.safe_load_all(subprocess.check_output(cmd + ['-f', str(ROOT / 'realm-access.values.yaml')])) if d]
redis_state = next(d for d in docs if d['kind'] == 'StatefulSet' and d['metadata']['name'].endswith('-redis-ha-server'))
pod = redis_state['spec']['template']['spec']
assert next(v for v in pod['volumes'] if v['name'] == 'realm-acl')['configMap']['name'] == 'skymist-realm-redis-acl'
for name, file in [('redis', 'redis.acl'), ('sentinel', 'sentinel.acl')]:
    container = next(c for c in pod['containers'] if c['name'] == name)
    assert container['args'][-2:] == ['--aclfile', '/realm-acl/' + file]
    mount = next(m for m in container['volumeMounts'] if m['name'] == 'realm-acl')
    assert mount['readOnly'] and mount['mountPath'] == '/realm-acl' and 'subPath' not in mount
print('Opt-in Redis and Sentinel persistent Realm ACL includes and projections passed')
