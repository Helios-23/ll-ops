"""Validate only the app log custody guards and retained-record preservation."""
import base64
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jinja2 import Environment,StrictUndefined
import yaml

ROOT=Path(__file__).resolve().parents[1]


class AppLogPolicyTests(unittest.TestCase):
    def test_current_logrotate_render_matches_the_assessment_contract(self):
        import sys
        sys.path.insert(0,str(Path(os.environ.get('PHAROS_SOURCE_ROOT',ROOT.parent/'pharos'))/'scripts/security_assurance'))
        from asvs_qa_host_inputs import parse_app_log_retention
        template=Environment(undefined=StrictUndefined,trim_blocks=True,lstrip_blocks=True).from_string(
            (ROOT/'roles/pharos_deploy/templates/app-logrotate.j2').read_text())
        paths=['/var/log/pharos/ucal.log','/var/log/pharos/proof.log']
        raw=template.render(pharos_deploy_app_log_paths=paths,pharos_deploy_owner='pharos',pharos_deploy_group='pharos').encode()
        self.assertEqual(parse_app_log_retention(raw),dict.fromkeys(paths,30))

    def test_destination_guard_rejects_aliases_and_preserves_existing_records(self):
        source=yaml.safe_load((ROOT/'roles/pharos_deploy/tasks/log_policy.yml').read_text())
        names=['Require one confined app log destination per configuration',
               'Initialize missing app logs without replacing retained records',
               'Enforce owner-only access on existing app logs']
        guard,initialize,permissions=[copy.deepcopy(next(row for row in source if row['name']==name)) for name in names]
        (ROOT/'target/test-runs').mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='app-logs-',dir=ROOT/'target/test-runs') as temporary:
            stage=Path(temporary);existing=stage/'ucal.log';existing.write_bytes(b'retained synthetic record\n');existing.chmod(0o644)
            initialize['ansible.builtin.copy'].pop('owner');initialize['ansible.builtin.copy'].pop('group')
            permissions['ansible.builtin.file'].pop('owner');permissions['ansible.builtin.file'].pop('group')
            plays=[]
            for path in ('/var/log/pharos/ucal.log','/var/log/pharos/../outside.log','/var/log/pharos/runtime.log'):
                plays.append(dict(hosts='localhost',gather_facts=False,vars=dict(pharos_deploy_log_config_raw=dict(results=[
                    dict(content=base64.b64encode(('log_path='+path+'\n').encode()).decode())])),tasks=[
                        dict(**{'ansible.builtin.set_fact':{'rejected':False}}),dict(block=[guard],rescue=[
                        dict(**{'ansible.builtin.set_fact':{'rejected':True}})]),dict(**{'ansible.builtin.assert':{'that':
                            'not (rejected | default(false))' if path.endswith('/ucal.log') else 'rejected | default(false)'}})]))
            plays.append(dict(hosts='localhost',gather_facts=False,vars=dict(pharos_deploy_app_log_paths=[str(existing),str(stage/'proof.log')]),tasks=[initialize,permissions]))
            play=stage/'local.yml';play.write_text(yaml.safe_dump(plays,sort_keys=False))
            config=stage/'ansible.cfg';config.write_text('[defaults]\nlocal_tmp='+str(stage/'ansible-tmp')+'\n')
            environment=dict(os.environ,ANSIBLE_CONFIG=str(config))
            result=subprocess.run(['ansible-playbook','-i','localhost,','-c','local',str(play)],cwd=ROOT,env=environment,capture_output=True,text=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertEqual(existing.read_bytes(),b'retained synthetic record\n')
            self.assertEqual((stage/'proof.log').read_bytes(),b'')
            self.assertTrue(all(path.stat().st_mode&0o777==0o600 for path in (existing,stage/'proof.log')))


if __name__=='__main__':unittest.main()
