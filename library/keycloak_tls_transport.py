#!/usr/bin/python
"""Stage only the existing issuer's TLS transport settings with a reversible file plan."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class TransportError(ValueError):
    pass


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path,limit=1024*1024,private=True):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        info=os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.geteuid()
                or info.st_mode&0o022 or private and info.st_mode&0o077 or info.st_size>limit):
            raise TransportError('A retained transport input has unsafe metadata.')
        raw=stream.read(limit+1)
    if len(raw)>limit:raise TransportError('A retained transport input exceeds its limit.')
    return raw


def write(path,raw,mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.tls-',delete=False) as output:
        name=Path(output.name)
        try:
            os.fchmod(output.fileno(),mode);output.write(raw);output.flush();os.fsync(output.fileno())
            os.replace(name,path)
        finally:
            name.unlink(missing_ok=True)


def encoded(value):
    return (json.dumps(value,sort_keys=True,indent=2)+'\n').encode()


def private_directory(folder,create=False):
    if create:folder.mkdir(mode=0o700,exist_ok=True)
    meta=folder.lstat()
    if folder.is_symlink() or not folder.is_dir() or meta.st_uid!=os.geteuid() or meta.st_mode&0o077:
        raise TransportError('The issuer rollback custody is unsafe.')


def mount(volumes,source,target):
    found=[row for row in volumes if isinstance(row,dict) and row.get('target')==target]
    if len(found)>1 or found and found[0].get('source')!=source:
        raise TransportError('An existing issuer transport mount has another owner.')
    if found:found[0].update(read_only=True)
    else:volumes.append(dict(type='bind',source=source,target=target,read_only=True,bind=dict(create_host_path=False)))


def prepare(base,compose,compose_sha,baseline,candidate,proxy_sha=''):
    if any(re.fullmatch('[a-f0-9]{64}',value) is None for value in (compose_sha,baseline,candidate)):
        raise TransportError('Transport inputs require exact SHA-256 identities.')
    if proxy_sha and re.fullmatch('[a-f0-9]{64}',proxy_sha) is None:
        raise TransportError('Proxy admission requires its exact configuration identity.')
    metadata=base.lstat()
    if base.is_symlink() or not base.is_dir() or metadata.st_uid!=os.geteuid() or metadata.st_mode&0o022:
        raise TransportError('The retained issuer directory is unsafe.')
    raw={name:read(base/name) for name in ('compose.yml','keycloak.env')}
    provider=base/'pharos-qa-providers/pharos-qa-password-reauth.jar'
    prior=read(provider,16*1024*1024,False)
    if digest(raw['compose.yml'])!=compose_sha or digest(prior)!=baseline:
        raise TransportError('The issuer changed after its retained configuration was read.')
    desired=json.loads(json.dumps(compose));services=desired['services']
    if set(('database','keycloak'))-services.keys():raise TransportError('The exact issuer services are missing.')
    database=services['database'];issuer=services['keycloak']
    if issuer.get('command') not in (['start'],['start','--optimized']):
        raise TransportError('The existing issuer command could override its retained transport environment.')
    command=database.get('command',['postgres'])
    if not isinstance(command,list) or not command or command[0]!='postgres':
        raise TransportError('The existing database command is not the admitted PostgreSQL service.')
    managed={'ssl','ssl_min_protocol_version','ssl_max_protocol_version','ssl_cert_file','ssl_key_file','hba_file','ident_file'}
    retained=['postgres'];index=1
    while index<len(command):
        if command[index]!='-c' or index+1>=len(command) or not isinstance(command[index+1],str):
            raise TransportError('The database command has an unexpected option shape.')
        value=command[index+1]
        if value.partition('=')[0] not in managed:retained.extend(['-c',value])
        index+=2
    settings=dict(ssl='on',ssl_min_protocol_version='TLSv1.3',ssl_max_protocol_version='TLSv1.3',
        ssl_cert_file='/etc/postgresql/tls/server.crt',ssl_key_file='/etc/postgresql/tls/server.key',
        hba_file='/etc/postgresql/tls/pg_hba.conf',ident_file='/etc/postgresql/tls/pg_ident.conf')
    for key,value in settings.items():retained.extend(['-c',key+'='+value])
    database['command']=retained
    mount(database.setdefault('volumes',[]),str(base/'database-tls'),'/etc/postgresql/tls')
    mount(issuer.setdefault('volumes',[]),str(base/'database-tls/ca.crt'),'/opt/keycloak/conf/dbtls/ca.pem')
    mount(issuer['volumes'],str(provider),'/opt/keycloak/providers/pharos-qa-password-reauth.jar')
    issuer.setdefault('healthcheck',{}).update(test=['CMD','java','-Xms8m','-Xmx32m','-cp',
        '/opt/keycloak/providers/pharos-qa-password-reauth.jar','io.llight.keycloak.qa.QaManagementHealth'],timeout='10s')
    environment={}
    for line in raw['keycloak.env'].decode().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):continue
        key,separator,value=line.partition('=')
        if not separator or key in environment:raise TransportError('The issuer environment has ambiguous assignments.')
        environment[key]=value
    jdbc=environment.get('KC_DB_URL','')
    if not jdbc.startswith('jdbc:'):raise TransportError('The issuer database URI is missing.')
    url=urlsplit(jdbc[5:])
    if (url.scheme!='postgresql' or url.hostname!='database' or url.port not in (None,5432)
            or url.path!='/keycloak' or url.username or url.password or url.fragment):
        raise TransportError('The issuer JDBC endpoint is outside its retained service.')
    options=[(key,value) for key,value in parse_qsl(url.query,keep_blank_values=True)
             if key not in {'ssl','sslmode','sslrootcert','sslfactory','sslfactoryarg','sslhostnameverifier'}]
    if any(key in {'user','password'} for key,value in options):
        raise TransportError('The issuer URI shadows its separately retained credential.')
    options.extend([('sslmode','verify-full'),('sslrootcert','/opt/keycloak/conf/dbtls/ca.pem')])
    java=re.sub(r'(^|\s)-Djdk\.tls\.(?:client|server)\.protocols=\S+',' ',environment.get('JAVA_OPTS_APPEND','')).strip()
    application_user=environment.get('KC_DB_USERNAME')
    if application_user not in {'keycloak','keycloak_app'} or not environment.get('KC_DB_PASSWORD'):
        raise TransportError('The issuer transport update requires its retained database identity.')
    updates=dict(KC_DB_URL='jdbc:'+urlunsplit(url._replace(query=urlencode(options))),
        KC_HTTP_ENABLED='false',KC_HTTPS_PROTOCOLS='TLSv1.3',KC_HTTPS_MANAGEMENT_PROTOCOLS='TLSv1.3',
        KC_HTTP_MANAGEMENT_SCHEME='inherited',JAVA_OPTS_APPEND=(java+' -Djdk.tls.client.protocols=TLSv1.3 -Djdk.tls.server.protocols=TLSv1.3').strip())
    plan=digest(encoded(dict(scope='issuer-tls13-v1',base=str(base),baseline=baseline,candidate=candidate,proxy_sha=proxy_sha,
        inputs={name:digest(value) for name,value in raw.items()},compose=digest(encoded(desired)),updates=updates)))
    return dict(plan_sha256=plan,raw=raw,provider=provider,prior=prior,compose=desired,updates=updates,
                application_user=application_user)


def apply(base,prepared,candidate,expected):
    if prepared['plan_sha256']!=expected:raise TransportError('The issuer transport plan changed before apply.')
    provider=prepared['provider'];candidate_path=provider.with_name(provider.name+'.'+candidate)
    compiled=read(candidate_path,16*1024*1024,False)
    if digest(compiled)!=candidate:raise TransportError('The staged readiness provider has another identity.')
    backup=base/'.qa-transport'/expected
    for folder in (backup.parent,backup):
        private_directory(folder,True)
    originals={name:prepared['raw'][name] for name in ('compose.yml','keycloak.env')}
    originals['provider.jar']=prepared['prior']
    for name,value in originals.items():
        path=backup/name
        if path.exists() and read(path,16*1024*1024)!=value:raise TransportError('The issuer rollback identity changed.')
        if not path.exists():write(path,value)
    write(backup/'identity.json',encoded({name:digest(value) for name,value in originals.items()}))
    updates=prepared['updates']
    lines=[line for line in prepared['raw']['keycloak.env'].decode().splitlines()
           if line.partition('=')[0] not in updates]
    lines.extend(key+'='+value for key,value in updates.items())
    write(base/'keycloak.env',('\n'.join(lines)+'\n').encode())
    write(base/'compose.yml',encoded(prepared['compose']))
    write(provider,compiled,0o444)


def restore(base,expected):
    if re.fullmatch('[a-f0-9]{64}',expected) is None:raise TransportError('Rollback requires an exact plan identity.')
    backup=base/'.qa-transport'/expected
    if not (backup/'identity.json').exists():return False
    for folder in (backup.parent,backup):private_directory(folder)
    identity=json.loads(read(backup/'identity.json'))
    targets=(('compose.yml',base/'compose.yml'),('keycloak.env',base/'keycloak.env'),
             ('provider.jar',base/'pharos-qa-providers/pharos-qa-password-reauth.jar'))
    retained={name:read(backup/name,16*1024*1024) for name,target in targets}
    for name,raw in retained.items():
        if digest(raw)!=identity.get(name):raise TransportError('A retained issuer rollback input changed.')
    for name,target in targets:write(target,retained[name],0o444 if name=='provider.jar' else 0o600)
    return True


def main():
    from ansible.module_utils.basic import AnsibleModule
    module=AnsibleModule(argument_spec=dict(mode=dict(choices=['plan','apply','restore'],required=True),
        compose=dict(type='dict',default={},no_log=True),compose_sha=dict(default=''),baseline=dict(default=''),
        candidate=dict(default=''),plan=dict(default=''),proxy_sha=dict(default='')),supports_check_mode=True)
    base=Path('/opt/keycloak')
    try:
        if os.geteuid()!=0:raise TransportError('Issuer transport requires its existing root-owned service scope.')
        if module.params['mode']=='restore':
            if module.check_mode:module.exit_json(changed=False)
            module.exit_json(changed=restore(base,module.params['plan']))
        prepared=prepare(base,module.params['compose'],module.params['compose_sha'],module.params['baseline'],module.params['candidate'],module.params['proxy_sha'])
        if module.params['mode']=='apply' and not module.check_mode:
            apply(base,prepared,module.params['candidate'],module.params['plan'])
        module.exit_json(changed=module.params['mode']=='apply' and not module.check_mode,
                         plan_sha256=prepared['plan_sha256'],minimum_tls='TLSv1.3',
                         application_user=prepared['application_user'])
    except TransportError as error:module.fail_json(msg=str(error))
    except Exception as error:module.fail_json(msg='Issuer transport preparation failed ('+type(error).__name__+').')


if __name__=='__main__':main()
