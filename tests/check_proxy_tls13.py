"""One proxy guard using the same Ansible renderer, paths and TLS policy as QA."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT=Path(__file__).resolve().parents[1]
INPUTS=('roles/pharos_access/templates/nginx.conf.j2','roles/pharos_access/tasks/render_site.yml',
        'roles/nginx_local/tasks/main.yml','nginx_local.yml','containers/nginx-local/ansible.cfg')
HOST='access.llight.io'


def run(nginx,output):
    revision=os.environ.get('PHAROS_OPS_REVISION','')
    if (sys.platform!='linux' or os.environ.get('PHAROS_NGINX_LOCAL_CONTAINER')!='1'
            or re.fullmatch('[a-f0-9]{40}',revision) is None):
        raise RuntimeError('Use the Ops local Nginx container with its committed source revision.')
    nginx=Path(nginx).resolve(strict=True)
    binary_sha=sha256(nginx.read_bytes()).hexdigest()
    sources={name:sha256((ROOT/name).read_bytes()).hexdigest() for name in INPUTS}
    with tempfile.TemporaryDirectory(prefix='proxy-tls13-',dir='/tmp') as folder, ExitStack() as cleanup:
        stage=Path(folder)
        def openssl(*args):
            subprocess.run(['openssl',*args],cwd=stage,check=True,capture_output=True,timeout=30)
        for name in ('trusted','untrusted'):
            openssl('req','-x509','-newkey','rsa:4096','-nodes','-days','1','-subj','/CN='+name,
                '-addext','basicConstraints=critical,CA:TRUE','-addext','keyUsage=critical,keyCertSign,cRLSign',
                '-keyout',name+'.key','-out',name+'.crt')
        openssl('req','-new','-newkey','rsa:4096','-nodes','-subj','/CN='+HOST,
            '-keyout','server.key','-out','server.csr')
        (stage/'server.ext').write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
            'extendedKeyUsage=serverAuth\nsubjectAltName=DNS:'+HOST+'\n')
        for authority,target in (('trusted','server'),('untrusted','untrusted-server')):
            openssl('x509','-req','-in','server.csr','-CA',authority+'.crt','-CAkey',authority+'.key',
                '-CAcreateserial','-days','1','-sha256','-extfile','server.ext','-out',target+'.crt')
        for name in ('trusted.key','untrusted.key','server.key'):(stage/name).chmod(0o600)
        command=['ansible-playbook','nginx_local.yml','--extra-vars']
        variables=dict(nginx_local_tls_directory=str(stage))
        try:
            with (stage/'ansible.log').open('wb') as log:
                subprocess.run([*command,json.dumps(variables)],cwd=ROOT,check=True,stdout=log,stderr=log,timeout=30)
                subprocess.run([*command,json.dumps(dict(variables,nginx_local_apply=True))],cwd=ROOT,
                               check=True,stdout=log,stderr=log,timeout=90)
        except subprocess.SubprocessError:
            output.parent.mkdir(parents=True,exist_ok=True)
            (output.parent/'ansible-setup.log').write_bytes((stage/'ansible.log').read_bytes())
            raise
        received=[];alerts=[];handshakes=[]
        class Backend(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.connection.version())
                self.send_response(200);self.send_header('Content-Length','2');self.end_headers();self.wfile.write(b'OK')
            def log_message(self,*args):pass
        class BackendServer(ThreadingHTTPServer):
            def get_request(self):
                try:
                    connection,address=super().get_request()
                    handshakes.append(dict(certificate=self.certificate_case,protocol=connection.version()))
                    return connection,address
                except ssl.SSLError as error:
                    alerts.append(dict(certificate=self.certificate_case,reason=error.reason));raise
        def backend(certificate):
            server=BackendServer(('127.0.0.1',7624),Backend)
            server.certificate_case=certificate
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version=context.maximum_version=ssl.TLSVersion.TLSv1_3
            context.load_cert_chain(stage/certificate,stage/'server.key')
            server.socket=context.wrap_socket(server.socket,server_side=True)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def stop():server.shutdown();server.server_close();thread.join(timeout=5)
            return stop
        stop=backend('server.crt');cleanup.callback(lambda:stop())
        client=ssl.create_default_context(cafile=stage/'trusted.crt')
        client.minimum_version=client.maximum_version=ssl.TLSVersion.TLSv1_3
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=client))
        child=None
        try:
            with (stage/'nginx.log').open('wb') as log:
                child=subprocess.Popen([str(nginx),'-g','daemon off;'],stdout=log,stderr=log)
            deadline=time.monotonic()+10
            while time.monotonic()<deadline:
                if child.poll() is not None:raise RuntimeError('The managed local proxy stopped before readiness.')
                try:
                    with socket.create_connection(('127.0.0.1',443),timeout=1) as tcp:
                        with client.wrap_socket(tcp,server_hostname=HOST):break
                except OSError:time.sleep(.05)
            else:raise RuntimeError('The managed local proxy did not reach TLS readiness.')
            with opener.open('https://'+HOST+'/',timeout=10) as response:
                valid=response.status==200 and response.read(16)==b'OK' and received==['TLSv1.3']
            older=ssl.create_default_context(cafile=stage/'trusted.crt')
            older.minimum_version=older.maximum_version=ssl.TLSVersion.TLSv1_2
            refused=False
            try:
                with socket.create_connection(('127.0.0.1',443),timeout=5) as tcp:
                    with older.wrap_socket(tcp,server_hostname=HOST):pass
            except ssl.SSLError as error:refused=error.reason=='TLSV1_ALERT_PROTOCOL_VERSION'
            plain=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            plaintext=False
            try:plain.open('http://'+HOST+'/',timeout=5).close()
            except urllib.error.HTTPError as error:
                plaintext=error.code==400;error.close()
            # Only the owned upstream's issuing authority changes. The proxy
            # configuration and its public certificate remain unchanged.
            stop();stop=backend('untrusted-server.crt')
            untrusted=False;untrusted_status=None
            try:
                with opener.open('https://'+HOST+'/',timeout=10) as response:untrusted_status=response.status
            except urllib.error.HTTPError as error:
                untrusted_status=error.code;error.close()
            # Nginx may complete TLS before checking SSL_get_verify_result and
            # close without an alert. Require a real upstream TLS observation
            # and zero forwarded HTTP requests, so an unavailable backend cannot pass.
            observed_bad_peer=any(row['certificate']=='untrusted-server.crt' and row['protocol']=='TLSv1.3' for row in handshakes)
            alerted_bad_peer=any(row['certificate']=='untrusted-server.crt' and row['reason'] in {
                'TLSV1_ALERT_UNKNOWN_CA','SSLV3_ALERT_BAD_CERTIFICATE','SSLV3_ALERT_CERTIFICATE_UNKNOWN'} for row in alerts)
            untrusted=untrusted_status==502 and received==['TLSv1.3'] and (observed_bad_peer or alerted_bad_peer)
            phases=dict(verified_upstream=valid,untrusted_upstream_refused=untrusted,
                tls12_protocol_refused=refused,plaintext_refused=plaintext)
            effective=subprocess.check_output([str(nginx),'-T'],stderr=subprocess.DEVNULL,timeout=10)
            report=dict(control='V12.3.1',case='Proxy TCP connections use verified TLS 1.3',
                status='pass' if all(phases.values()) else 'fail',phases=phases,
                nginx_sha256=binary_sha,managed_sources=sources,configuration_sha256=sha256(effective).hexdigest(),
                shared_qa_renderer=True,proxy_configuration_modified_for_test=False,
                source_revision=revision,qa_modified=False,upstream_handshakes=handshakes,
                upstream_alerts=alerts,untrusted_http_status=untrusted_status,
                backend_certificates_sha256={name:sha256((stage/name).read_bytes()).hexdigest()
                    for name in ('server.crt','untrusted-server.crt')})
        finally:
            if child is not None:
                child.terminate()
                try:child.wait(timeout=10)
                except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
        if sources!={name:sha256((ROOT/name).read_bytes()).hexdigest() for name in INPUTS}:
            raise RuntimeError('The consumed managed proxy inputs changed during collection.')
    report.update(temporary_backend_cleaned=True,configuration_retained_in_named_volumes=True)
    output.parent.mkdir(parents=True,exist_ok=True);output.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))
    if report['status']!='pass':raise RuntimeError('The proxy transport guard did not pass all phases.')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--nginx',type=Path,default=Path('/usr/sbin/nginx'))
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();run(args.nginx,args.output)
