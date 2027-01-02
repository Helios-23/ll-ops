"""Verify the issuer database transport guard using isolated cached container images."""
import sys,os,json,ssl,subprocess,tempfile,socket,time,uuid,shutil
from hashlib import sha256
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.parse import urlencode
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tests'))
from test_keycloak_role import render_stack,prepare_database_tls_inputs,prepare_database_application
import yaml


def run(control='V12.3.1', *, provider):
    if control not in {'V12.3.1','V13.2.2'}:raise ValueError('Select the exact issuer database check')
    root=ROOT
    report_dir=root/'dist/checks'/('v1231-issuer-database' if control=='V12.3.1' else 'v1322-issuer-database');report_dir.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='issuer-database-tls-',dir=root/'dist') as stage:
        directory=Path(stage).resolve();directory.chmod(0o755)
        (directory/'pharos-password-blacklists').mkdir(mode=0o755)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
        origin=f'https://localhost:{port}'
        provider=Path(provider).resolve(strict=True)
        provider_sha=sha256(provider.read_bytes()).hexdigest()
        values=render_stack(directory,keycloak_hostname=origin,keycloak_https_port=port,
                            keycloak_qa_provider_digest=provider_sha,
                            keycloak_database_tls_application_user='keycloak' if control=='V12.3.1' else 'keycloak_app')
        if control=='V12.3.1':
            path=directory/'keycloak.env'
            path.write_text(path.read_text().replace('KC_DB_USERNAME=keycloak_app','KC_DB_USERNAME=keycloak')
                .replace('KC_DB_PASSWORD='+values['keycloak_credentials']['database_application_password'],
                         'KC_DB_PASSWORD='+values['keycloak_credentials']['database_password']))
        providers=directory/'pharos-qa-providers';providers.mkdir(mode=0o755)
        shutil.copyfile(provider,providers/'pharos-qa-password-reauth.jar')
        (providers/'pharos-qa-password-reauth.jar').chmod(0o444)
        prepare_database_tls_inputs(directory,values)
        for name in ('keycloak.env','postgres.env','compose.yml'):(directory/name).chmod(0o600)
        tls=directory/'tls';tls.mkdir()
        subprocess.run(['openssl','req','-x509','-newkey','rsa:4096',
            '-nodes','-keyout',str(tls/'privkey.pem'),'-out',str(tls/'fullchain.pem'),'-days','1',
            '-subj','/CN=localhost','-addext','subjectAltName=DNS:localhost'],check=True,capture_output=True)
        # Public, disposable check key; production certificate permissions are role-owned.
        (tls/'privkey.pem').chmod(0o644)
        project='issuer-db-tls-'+uuid.uuid4().hex[:10]
        command=['docker','compose','-p',project,'-f',str(directory/'compose.yml')]
        def execute(*args,**kwargs):
            return subprocess.run([*command,*args],text=True,capture_output=True,timeout=kwargs.pop('timeout',30),**kwargs)
        def existing_relation():
            statement=("CREATE TABLE public.issuer_owner_check (id bigserial PRIMARY KEY, marker text NOT NULL); "
                       "INSERT INTO public.issuer_owner_check(marker) VALUES ('existing owner record');")
            result=execute('exec','-T','database','psql','-X','-U','keycloak','-d','keycloak',
                '-v','ON_ERROR_STOP=1','-c',statement)
            if result.returncode:raise RuntimeError('The isolated existing-owner input could not be prepared')
        try:
            if control=='V12.3.1':
                database=execute('up','-d','--wait','--wait-timeout','120','--pull','never','database',timeout=150)
                if database.returncode:raise RuntimeError('The isolated issuer database did not become ready.')
                existing_relation()
            else:
                prepare_database_application(command,values,before_reconcile=existing_relation)
                if prepare_database_application(command,values):raise RuntimeError('The issuer identity reconciliation was not idempotent')
            started=execute('up','-d','--wait','--wait-timeout','240','--pull','never',timeout=260)
            if started.returncode:
                raise RuntimeError('The isolated TLS database stack did not become healthy: '+started.stderr[-1500:])
            context=ssl.create_default_context(cafile=str(tls/'fullchain.pem'))
            context.minimum_version=context.maximum_version=ssl.TLSVersion.TLSv1_3
            form=urlencode(dict(client_id='admin-cli',grant_type='password',username=values['keycloak_admin_user'],
                password=values['keycloak_credentials']['admin_password'])).encode()
            with urlopen(Request(origin+'/realms/master/protocol/openid-connect/token',data=form),
                         context=context,timeout=20) as response:
                issued=json.loads(response.read(65536))
                login_ok=response.status==200 and isinstance(issued.get('access_token'),str)
            statement="SELECT CASE WHEN count(*) > 0 AND bool_and(ssl) THEN 'encrypted' ELSE 'missing' END FROM pg_stat_ssl WHERE pid IN (SELECT pid FROM pg_stat_activity WHERE client_addr IS NOT NULL)"
            observed=execute('exec','-T','database','psql','-X','-U','keycloak','-d','keycloak','-A','-t','-v','ON_ERROR_STOP=1','-c',statement)
            encrypted=observed.returncode==0 and observed.stdout.strip()=='encrypted'
            protocol=execute('exec','-T','database','psql','-X','-U','keycloak','-d','keycloak','-A','-t',
                '-c',"SELECT coalesce(bool_and(ssl AND version='TLSv1.3'),false) FROM pg_stat_ssl WHERE pid IN (SELECT pid FROM pg_stat_activity WHERE client_addr IS NOT NULL)")
            tls13=protocol.returncode==0 and protocol.stdout.strip()=='t'
            user='keycloak' if control=='V12.3.1' else 'keycloak_app'
            env=dict(os.environ,PGPASSWORD=values['keycloak_credentials']['database_password' if control=='V12.3.1' else 'database_application_password'])
            refusal=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',
                'host=database dbname=keycloak user='+user+' sslmode=disable connect_timeout=5','-c','SELECT 1',env=env)
            refused=refusal.returncode!=0 and 'no encryption' in refusal.stderr
            connection='host=database dbname=keycloak user='+user+' sslmode=verify-full sslrootcert=/etc/postgresql/tls/ca.crt connect_timeout=5'
            legacy=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',
                connection+' ssl_min_protocol_version=TLSv1.2 ssl_max_protocol_version=TLSv1.2','-c','SELECT 1',env=env)
            tls12_refused=legacy.returncode!=0 and 'protocol version' in legacy.stderr.lower()
            restricted=denied=None
            if control=='V13.2.2':
                flags=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',connection,'-A','-t','-v','ON_ERROR_STOP=1',
                    '-c',"SELECT current_user,rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=current_user",env=env)
                restricted=flags.returncode==0 and flags.stdout.strip()=='keycloak_app|f|f|f|f|f'
                forbidden=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',connection,'-v','ON_ERROR_STOP=1',
                    '-c','CREATE ROLE proof_denied_'+uuid.uuid4().hex+' NOLOGIN',env=env)
                denied=forbidden.returncode!=0 and 'permission denied to create role' in forbidden.stderr
            existing_owner=None
            if control=='V13.2.2':
                inherited=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',connection,'-A','-t',
                    '-v','ON_ERROR_STOP=1','-c',"SELECT marker FROM public.issuer_owner_check WHERE id=1; "
                    "INSERT INTO public.issuer_owner_check(marker) VALUES ('restricted owner record') RETURNING id;",env=env)
                owners=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',connection,'-A','-t',
                    '-v','ON_ERROR_STOP=1','-c',"SELECT relname, pg_get_userbyid(relowner) FROM pg_class "
                    "WHERE oid IN ('public.issuer_owner_check'::regclass,'public.issuer_owner_check_id_seq'::regclass) ORDER BY relname",env=env)
                existing_owner=(inherited.returncode==0 and inherited.stdout.splitlines()==['existing owner record','2','INSERT 0 1']
                    and owners.returncode==0 and owners.stdout.splitlines()==[
                        'issuer_owner_check|keycloak_app','issuer_owner_check_id_seq|keycloak_app'])
            retained=None
            if control=='V12.3.1':
                preserved=execute('exec','-T','--env','PGPASSWORD','database','psql','-X',connection,'-A','-t',
                    '-v','ON_ERROR_STOP=1','-c','SELECT current_user,marker FROM public.issuer_owner_check WHERE id=1',env=env)
                retained=preserved.returncode==0 and preserved.stdout.strip()=='keycloak|existing owner record'
            report=dict(control=control,scope='local',guard='issuer-database-encrypted-transport' if control=='V12.3.1' else 'issuer-database-least-privilege',
                authenticated_login=login_ok,observed_connections_encrypted=encrypted,
                plaintext_refused=refused,
                tls13_connections_only=tls13,tls12_refused=tls12_refused,
                https_readiness=started.returncode==0,provider_sha256=provider_sha,source_revision=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
                qa_modified=False)
            if control=='V13.2.2':report.update(application_privileges_restricted=restricted,role_creation_refused=denied,reconciliation_idempotent=True)
            else:report['database_identity_and_existing_data_preserved']=retained
            if existing_owner is not None:report['existing_table_and_sequence_owned_and_usable']=existing_owner
            passed=all((login_ok,encrypted,refused,tls13,tls12_refused)) and (all((restricted,denied,existing_owner)) if control=='V13.2.2' else retained)
            report['status']='pass' if passed else 'fail'
            (report_dir/'local-results.json').write_text(json.dumps(report,indent=2)+'\n')
            print(json.dumps(report))
            if not passed:
                raise RuntimeError('A required issuer database phase failed')
        finally:
            cleanup=execute('down','--volumes','--remove-orphans',timeout=60)
            if cleanup.returncode:raise RuntimeError('The disposable issuer database cleanup failed')

    return report


if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--provider',type=Path,required=True)
    parser.add_argument('--control',choices=['V12.3.1','V13.2.2'],default='V12.3.1')
    args=parser.parse_args();run(args.control,provider=args.provider)
