"""Keep the issuer transport plan bounded, private and reversible."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('keycloak_tls_transport',ROOT/'library/keycloak_tls_transport.py')
transport=importlib.util.module_from_spec(spec);spec.loader.exec_module(transport)


class TransportPlan(unittest.TestCase):
    def test_plan_apply_and_rollback_preserve_other_settings_and_retained_credentials(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);provider=base/'pharos-qa-providers/pharos-qa-password-reauth.jar'
            provider.parent.mkdir();provider.write_bytes(b'prior provider');provider.chmod(0o444)
            compose={'services':{'database':{'command':['postgres','-c','password_encryption=scram-sha-256'],
                'volumes':['data:/var/lib/postgresql/data']},'keycloak':{'command':['start'],'environment':{'UNCHANGED':'yes'}}}}
            original={'compose.yml':b'retained compose bytes\n',
                'keycloak.env':b'KC_DB_URL=jdbc:postgresql://database:5432/keycloak?sslmode=prefer\nKC_DB_USERNAME=keycloak\nKC_DB_PASSWORD=old\nKC_OTHER=keep\n',
                'credentials.json':json.dumps({'admin_password':'a'*32,'database_password':'b'*32}).encode()}
            for name,raw in original.items():(base/name).write_bytes(raw);(base/name).chmod(0o600)
            candidate=transport.digest(b'candidate provider');baseline=transport.digest(provider.read_bytes())
            staged=provider.with_name(provider.name+'.'+candidate);staged.write_bytes(b'candidate provider');staged.chmod(0o444)
            prepared=transport.prepare(base,compose,transport.digest(original['compose.yml']),baseline,candidate)
            self.assertEqual(prepared['plan_sha256'],transport.prepare(base,compose,transport.digest(original['compose.yml']),baseline,candidate)['plan_sha256'])
            with self.assertRaises(transport.TransportError):transport.apply(base,prepared,candidate,'0'*64)
            self.assertEqual((base/'keycloak.env').read_bytes(),original['keycloak.env'])
            transport.apply(base,prepared,candidate,prepared['plan_sha256'])
            current=json.loads((base/'compose.yml').read_text())
            self.assertEqual(current['services']['keycloak']['environment'],{'UNCHANGED':'yes'})
            self.assertIn('ssl_min_protocol_version=TLSv1.3',current['services']['database']['command'])
            self.assertIn('KC_OTHER=keep\n',(base/'keycloak.env').read_text())
            self.assertIn('sslmode=verify-full',(base/'keycloak.env').read_text())
            credentials=json.loads((base/'credentials.json').read_text())
            self.assertEqual(credentials,json.loads(original['credentials.json']))
            self.assertIn('KC_DB_USERNAME=keycloak\nKC_DB_PASSWORD=old\n',(base/'keycloak.env').read_text())
            self.assertEqual((base/'keycloak.env').stat().st_mode&0o777,0o600)
            self.assertTrue(transport.restore(base,prepared['plan_sha256']))
            self.assertEqual((base/'compose.yml').read_bytes(),original['compose.yml'])
            self.assertEqual((base/'keycloak.env').read_bytes(),original['keycloak.env'])
            self.assertEqual(provider.read_bytes(),b'prior provider')
            self.assertEqual(json.loads((base/'credentials.json').read_text()),credentials)


if __name__=='__main__':unittest.main()
