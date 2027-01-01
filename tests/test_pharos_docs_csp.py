"""Coverage of the documentation edge policy and portal framing exception."""

from pathlib import Path
import re
import unittest
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, StrictUndefined


class DocumentationPolicyTests(unittest.TestCase):
    def setUp(self):
        template_dir = Path(__file__).resolve().parents[1] / 'roles/pharos/templates'
        environment = Environment(loader=FileSystemLoader(template_dir), undefined=StrictUndefined)
        environment.filters['urlsplit'] = lambda value, field: getattr(urlsplit(value), field)
        self.template = environment.get_template('pharos_nginx.conf.j2')
        self.settings = dict(
            pharos_use_socket=True,
            pharos_socket_path='/tmp/pharos-test.sock',
            pharos_auth_gateway_enabled=False,
            domain_list=[dict(name='pharos.example.test', root_url='/'),
                         dict(name='other.example.test', root_url='/')],
            pharos_domain='pharos.example.test',
            pharos_access_log='/tmp/access.log',
            pharos_error_log='/tmp/error.log',
            pharos_proof_startup_compression=False,
        )
        self.config = self.template.render(**self.settings)

    def test_edge_fallback_is_bound_to_the_configured_hostname_without_an_upstream_policy(self):
        block = self.config.split(' $pharos_shared_csp {', 1)[1].split('\n}', 1)[0]
        entries = dict(re.findall(r'^\s+"([^"]*)"\s+"([^"]*)";', block, re.M))
        policy = "object-src 'none'; base-uri 'none'; script-src 'self'"
        self.assertEqual(entries, {'pharos.example.test:': policy})
        self.assertIn('default "";', block)
        for subject in ('other.example.test:', 'pharos.example.test:script-src \'nonce-issuer\''):
            self.assertNotIn(subject, entries)

    def test_each_header_owning_location_preserves_the_shared_fallback(self):
        settings = dict(self.settings, pharos_auth_gateway_enabled=True,
            pharos_auth_gateway_prefix='/proof/identity', pharos_auth_gateway_realm='test-realm',
            pharos_auth_gateway_issuer='https://identity.example.test',
            pharos_auth_gateway_host='pharos.example.test',
            pharos_auth_gateway_origin='https://pharos.example.test',
            pharos_auth_gateway_upstream='https://127.0.0.1:8443',
            pharos_observe_preview_root='/tmp/pharos-preview',
            domain_list=[dict(name='pharos.example.test', root_url='/dev_docs/', observe_preview=True),
                         dict(name='other.example.test', root_url='/')])
        config = self.template.render(**settings)
        blocks = [[]]
        checked = 0
        for line in config.splitlines():
            text = line.strip()
            if text.endswith('{'):
                blocks.append([])
            elif text == '}':
                headers = blocks.pop()
                if headers:
                    self.assertIn('add_header Content-Security-Policy $pharos_shared_csp always;', headers)
                    checked += 1
            elif text.startswith('add_header '):
                blocks[-1].append(text)
        self.assertGreaterEqual(checked, 8)

    def mapped_policy(self, name, key):
        block = self.config.split(' ' + name + ' {', 1)[1].split('\n}', 1)[0]
        for line in block.splitlines():
            entry = re.fullmatch(r'\s+(?:"~([^"]+)"|~(\S+))\s+"([^"]*)";', line)
            if entry and re.search(entry[1] or entry[2], key):
                return entry[3]
        fallback = re.search(r'default "([^"]*)";', block)
        self.assertIsNotNone(fallback)
        return fallback[1]

    def test_declared_application_hosts_keep_only_their_mount_and_redirect_legacy_mounts(self):
        import json
        hosts = json.loads((Path(__file__).resolve().parents[1] / 'group_vars/qa_web/application_hosts.json').read_text())['pharos_application_hosts']
        settings = dict(self.settings, pharos_application_hosts=hosts,
                        pharos_vhost_domains=self.settings['domain_list'] + list(hosts.values()))
        config = self.template.render(**settings)
        for app in hosts.values():
            block = config.split('server_name ' + app['name'] + ';', 1)[1].split('\nserver {', 1)[0]
            self.assertIn('location / { return 404; }', block)
            self.assertIn('location ' + app['root_url'] + ' {', block)
            self.assertIn('proxy_pass https://pharos_app;', block)
        legacy = config.split('server_name pharos.example.test;', 1)[1].split('\nserver {', 1)[0]
        for app in hosts.values():
            self.assertIn('location ~ ^' + app['root_url'][:-1] + '(?:/|$)', legacy)
            self.assertIn('return 308 https://' + app['name'] + '$request_uri;', legacy)

    def test_ordinary_documentation_restricts_executable_scripts(self):
        policy = self.mapped_policy('$pharos_docs_script_policy', '/dev_docs/')
        self.assertEqual(policy, "script-src 'self'; script-src-attr 'none'; object-src 'none'; base-uri 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_script_policy', '/dev_docs/html/reference/'),
                         "object-src 'none'; base-uri 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_script_policy', '/dev_docs-other'), '')
        self.assertEqual(self.mapped_policy('$pharos_docs_script_policy', '/proof/'), '')
        self.assertEqual(self.config.count('add_header Content-Security-Policy $pharos_docs_script_policy always;'), 1)

    def test_only_successful_documentation_html_and_page_revalidations_allow_framing(self):
        for path in ('/dev_docs', '/dev_docs/', '/dev_docs/guide.html', '/dev_docs/use-cases'):
            with self.subTest(path=path):
                self.assertEqual(self.mapped_policy('$pharos_docs_framing', path + ':200:text/html; charset=utf-8'),
                                 "frame-ancestors 'self'")
                self.assertEqual(self.mapped_policy('$pharos_docs_framing', path + ':304:'),
                                 "frame-ancestors 'self'")
                for status in ('301', '404', '502'):
                    self.assertEqual(self.mapped_policy('$pharos_docs_framing', path + ':' + status + ':text/html'),
                                     "frame-ancestors 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_framing', '/dev_docs/static/library-reference.js:200:application/javascript'),
                         "frame-ancestors 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_framing', '/dev_docs/static/library-reference.js:304:'),
                         "frame-ancestors 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_framing', '/dev_docs/:200:text/htmlx'), "frame-ancestors 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_framing', '/dev_docs-other:200:text/html'), "frame-ancestors 'none'")
        self.assertEqual(self.mapped_policy('$pharos_docs_framing', '/proof/:200:text/html'), "frame-ancestors 'none'")
        self.assertEqual(self.config.count('add_header Content-Security-Policy $pharos_docs_framing always;'), 2)

    def test_other_portal_frames_keep_only_successful_html_embedding(self):
        for path in ('/dynamic_app/', '/about/'):
            self.assertEqual(self.mapped_policy('$pharos_docs_framing', path+':200:text/html'), "frame-ancestors 'self'")
            self.assertEqual(self.mapped_policy('$pharos_docs_framing', path+':404:text/html'), "frame-ancestors 'none'")
            self.assertEqual(self.mapped_policy('$pharos_docs_framing', path+':200:application/json'), "frame-ancestors 'none'")

    def test_gateway_locations_that_override_headers_restate_framing_policy(self):
        gateway = (Path(__file__).resolve().parents[1]/'roles/pharos/templates/pharos_auth_gateway.conf.j2').read_text()
        self.assertEqual(gateway.count('add_header Strict-Transport-Security'), 3)
        self.assertEqual(gateway.count('add_header Content-Security-Policy $pharos_docs_framing always;'), 3)


if __name__ == '__main__':
    unittest.main()
