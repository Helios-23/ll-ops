"""One proxy guard: trusted TLS 1.3, untrusted upstream refusal and plaintext/version boundaries."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

import jinja2

ROOT=Path(__file__).resolve().parents[1]
TEMPLATE=ROOT/'roles/pharos_access/templates/nginx.conf.j2'


def free_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        return listener.getsockname()[1]


def run(nginx,output):
    nginx=Path(nginx).resolve(strict=True)
    binary_sha=sha256(nginx.read_bytes()).hexdigest()
    source=TEMPLATE.read_bytes()
    with tempfile.TemporaryDirectory(prefix='proxy-tls13-',dir=ROOT/'dist') as folder, ExitStack() as cleanup:
        stage=Path(folder)
        def openssl(*args):
            subprocess.run(['openssl',*args],cwd=stage,check=True,capture_output=True,timeout=30)
        for name in ('trusted','untrusted'):
            openssl('req','-x509','-newkey','rsa:4096','-nodes','-days','1','-subj','/CN='+name,
                '-addext','basicConstraints=critical,CA:TRUE','-addext','keyUsage=critical,keyCertSign,cRLSign',
                '-keyout',name+'.key','-out',name+'.crt')
        openssl('req','-new','-newkey','rsa:4096','-nodes','-subj','/CN=localhost',
            '-keyout','server.key','-out','server.csr')
        (stage/'server.ext').write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n'
            'extendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost\n')
        openssl('x509','-req','-in','server.csr','-CA','trusted.crt','-CAkey','trusted.key',
            '-CAcreateserial','-days','1','-sha256','-extfile','server.ext','-out','server.crt')
        for name in ('trusted.key','untrusted.key','server.key'):(stage/name).chmod(0o600)
        received=[]
        class Backend(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.connection.version())
                self.send_response(200);self.send_header('Content-Length','2');self.end_headers();self.wfile.write(b'OK')
            def log_message(self,*args):pass
        backend=ThreadingHTTPServer(('127.0.0.1',0),Backend)
        cleanup.callback(backend.server_close)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version=context.maximum_version=ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(stage/'server.crt',stage/'server.key')
        backend.socket=context.wrap_socket(backend.socket,server_side=True)
        thread=threading.Thread(target=backend.serve_forever,daemon=True);thread.start()
        cleanup.callback(thread.join,timeout=5)
        cleanup.callback(backend.shutdown)
        client=ssl.create_default_context(cafile=stage/'trusted.crt')
        client.minimum_version=client.maximum_version=ssl.TLSVersion.TLSv1_3
        tls_port,plain_port=free_port(),free_port()
        base=jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(source.decode()).render(
            pharos_access_tls=True,pharos_access_hostname='localhost')
        substitutions={
            'listen 80;':f'listen 127.0.0.1:{plain_port};',
            'listen 443 ssl http2;':f'listen 127.0.0.1:{tls_port} ssl;',
            '/etc/letsencrypt/live/localhost/fullchain.pem':str(stage/'server.crt'),
            '/etc/letsencrypt/live/localhost/privkey.pem':str(stage/'server.key'),
            'https://127.0.0.1:7624':f'https://127.0.0.1:{backend.server_port}',
            '/var/log/nginx/pharos-access.access.log':str(stage/'access.log'),
            '/var/log/nginx/pharos-access.error.log crit':str(stage/'error.log')+' error',
        }
        for old,new in substitutions.items():
            if base.count(old)!=1:raise ValueError('The consumed proxy template changed its prerequisite shape.')
            base=base.replace(old,new)
        child=None;configuration_hashes=[]
        try:
            def start(authority):
                nonlocal child
                if child is not None:
                    child.terminate();child.wait(timeout=10);child=None
                body=base.replace('/etc/ssl/certs/ca-certificates.crt',str(stage/(authority+'.crt')))
                conf=stage/'nginx.conf'
                conf.write_text(f'daemon off;\nmaster_process off;\npid {stage}/nginx.pid;\n'
                    f'error_log {stage}/startup.log;\nevents {{ worker_connections 32; }}\n'
                    'http { client_body_temp_path '+str(stage/'body')+'; proxy_temp_path '+str(stage/'proxy')+';\n'+body+'\n}\n')
                configuration_hashes.append(sha256(conf.read_bytes()).hexdigest())
                with (stage/'process.log').open('ab') as log:
                    subprocess.run([str(nginx),'-p',str(stage)+'/', '-c',str(conf),'-t'],check=True,stdout=log,stderr=log,timeout=10)
                    child=subprocess.Popen([str(nginx),'-p',str(stage)+'/', '-c',str(conf)],stdout=log,stderr=log)
                deadline=time.monotonic()+10
                while time.monotonic()<deadline:
                    if child.poll() is not None:raise RuntimeError('The isolated proxy stopped before readiness.')
                    try:
                        with socket.create_connection(('127.0.0.1',tls_port),timeout=1) as tcp:
                            with client.wrap_socket(tcp,server_hostname='localhost'):return
                    except OSError:time.sleep(.05)
                raise RuntimeError('The isolated proxy did not reach TLS readiness.')
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=client))
            start('trusted')
            with opener.open(f'https://localhost:{tls_port}/',timeout=10) as response:
                valid=response.status==200 and response.read(16)==b'OK' and received==['TLSv1.3']
            older=ssl.create_default_context(cafile=stage/'trusted.crt')
            older.minimum_version=older.maximum_version=ssl.TLSVersion.TLSv1_2
            refused=False
            try:
                with socket.create_connection(('127.0.0.1',tls_port),timeout=5) as tcp:
                    with older.wrap_socket(tcp,server_hostname='localhost'):pass
            except ssl.SSLError as error:refused=error.reason=='TLSV1_ALERT_PROTOCOL_VERSION'
            plain=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            plaintext=False
            try:plain.open(f'http://localhost:{plain_port}/',timeout=5).close()
            except urllib.error.HTTPError as error:
                plaintext=error.code==400;error.close()
            start('untrusted')
            untrusted=False
            try:opener.open(f'https://localhost:{tls_port}/',timeout=10).close()
            except urllib.error.HTTPError as error:
                untrusted=error.code==502;error.close()
            untrusted=untrusted and 'upstream SSL certificate verify error' in (stage/'error.log').read_text() and received==['TLSv1.3']
            phases=dict(verified_upstream=valid,untrusted_upstream_refused=untrusted,
                tls12_protocol_refused=refused,plaintext_refused=plaintext)
            report=dict(control='V12.3.1',case='Proxy TCP connections use verified TLS 1.3',
                status='pass' if all(phases.values()) else 'fail',phases=phases,
                nginx_sha256=binary_sha,template_sha256=sha256(source).hexdigest(),
                configurations_sha256=configuration_hashes,qa_modified=False,
                source_revision=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip())
        finally:
            if child is not None:
                child.terminate()
                try:child.wait(timeout=10)
                except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
        if TEMPLATE.read_bytes()!=source or sha256(nginx.read_bytes()).hexdigest()!=binary_sha:
            raise RuntimeError('The consumed proxy inputs changed during collection.')
    report['temporary_runtime_cleaned']=True
    output.parent.mkdir(parents=True,exist_ok=True);output.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report))
    if report['status']!='pass':raise RuntimeError('The proxy transport guard did not pass all phases.')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--nginx',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();run(args.nginx,args.output)
