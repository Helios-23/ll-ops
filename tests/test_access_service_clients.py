"""Exercise only the dedicated service-client reconciliation against a disposable local API."""
import copy
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

import yaml

ROOT=Path(__file__).resolve().parents[1]


class ServiceClientTests(unittest.TestCase):
    def test_owned_client_reconciliation_is_finite_idempotent_and_refuses_foreign_clients(self):
        state={'client':None,'writes':0}
        class API(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def reply(self,status,value=None):
                raw=json.dumps(value).encode() if value is not None else b''
                self.send_response(status);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def do_GET(self):
                if urlsplit(self.path).path.endswith('/client-secret'):
                    self.reply(200,{'value':state['client']['secret']})
                else:self.reply(200,[state['client']] if state['client'] else [])
            def publish(self,status):
                state['client']=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                state['client']['id']='00000000-0000-0000-0000-000000000001'
                state['client']['protocolMappers'][0]['id']='server-generated-mapper-id'
                state['writes']+=1;self.reply(status)
            def do_POST(self):self.publish(201)
            def do_PUT(self):self.publish(204)
        peer=ThreadingHTTPServer(('127.0.0.1',0),API)
        thread=threading.Thread(target=peer.serve_forever,daemon=True);thread.start()
        (ROOT/'target/test-runs').mkdir(parents=True,exist_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix='service-clients-',dir=ROOT/'target/test-runs') as temporary:
                stage=Path(temporary)
                tasks=copy.deepcopy(yaml.safe_load((ROOT/'roles/pharos_access/tasks/qa_service_client.yml').read_text()))
                for task in tasks:
                    if 'ansible.builtin.uri' in task:
                        task['ansible.builtin.uri']['url']=task['ansible.builtin.uri']['url'].replace(
                            'https://auth.llight.io',f'http://localhost:{peer.server_port}')
                variables=dict(pharos_access_admin={'json':{'access_token':'local-test-administrator'}},
                    pharos_access_service_client={'key':'pharos-access-authorization','value':'LOCAL_TEST_CLIENT_SECRET'},
                    pharos_access_environment={'LOCAL_TEST_CLIENT_SECRET':'synthetic-service-client-secret-for-local-test'})
                play=stage/'local.yml';play.write_text(yaml.safe_dump([dict(hosts='localhost',gather_facts=False,vars=variables,tasks=tasks)],sort_keys=False))
                config=stage/'ansible.cfg';config.write_text('[defaults]\nlocal_tmp='+str(stage/'ansible-tmp')+'\n')
                def run(expected=0):
                    result=subprocess.run(['ansible-playbook','-i','localhost,','-c','local',str(play)],cwd=ROOT,
                        env=dict(os.environ,ANSIBLE_CONFIG=str(config)),capture_output=True,text=True,timeout=60)
                    if expected==0:self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                    else:self.assertNotEqual(result.returncode,0)
                run();self.assertEqual(state['writes'],1)
                self.assertEqual(state['client']['attributes']['access.token.lifespan'],'60')
                self.assertEqual(state['client']['defaultClientScopes'],[])
                self.assertEqual(state['client']['optionalClientScopes'],[])
                self.assertFalse(state['client']['fullScopeAllowed'])
                run();self.assertEqual(state['writes'],1)
                state['client']['attributes']['access.token.lifespan']='61'
                run();self.assertEqual(state['writes'],2)
                self.assertEqual(state['client']['attributes']['access.token.lifespan'],'60')
                state['client']['attributes'].pop('pharos.service-purpose')
                run(expected=1);self.assertEqual(state['writes'],2)
        finally:
            peer.shutdown();peer.server_close();thread.join(timeout=5)


if __name__=='__main__':unittest.main()
