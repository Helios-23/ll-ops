"""Read effective GCP firewall configurations with a read-only Compute OAuth scope."""

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib import parse, request

from observe_spaceship import NoRedirect


TOKEN_URL = "https://oauth2.googleapis.com/token"
COMPUTE_URL = "https://compute.googleapis.com/compute/v1/"
READ_ONLY = "https://www.googleapis.com/auth/compute.readonly"
RESOURCE = re.compile(r"[a-z][a-z0-9-]{0,62}")


def encoding(value):
    """Encode one JWT segment using unpadded base64url."""
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def assertion(account):
    """Sign short-lived read-only OAuth claims without exposing the signing key to argv."""
    issued = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iss": account["client_email"], "scope": READ_ONLY, "aud": TOKEN_URL,
              "iat": issued, "exp": issued + 3000}
    signing_input = b".".join(encoding(json.dumps(part, separators=(",", ":")).encode())
                              for part in (header, claims))
    with tempfile.TemporaryFile() as payload:
        payload.write(signing_input)
        payload.seek(0)
        signed = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", "/dev/stdin", f"/dev/fd/{payload.fileno()}"],
            input=account["private_key"].encode(), pass_fds=(payload.fileno(),),
            capture_output=True, timeout=5, check=True,
        )
    return b".".join((signing_input, encoding(signed.stdout))).decode("ascii")


class GcpFirewallSource:
    """Read only the firewall resources on a configured GCP network or interface."""

    def __init__(self, credentials):
        self.client = request.build_opener(NoRedirect())
        self.credentials = Path(credentials)
        self.token = ""
        self.expires_at = 0

    def read(self, url, fields=None, headers=None):
        """Accept a bounded JSON object over certificate-validated HTTPS."""
        body = parse.urlencode(fields).encode() if fields is not None else None
        with self.client.open(request.Request(url, data=body, headers=headers or {}), timeout=8) as result:
            content = result.read(2_000_001)
        if len(content) <= 2_000_000 and isinstance(document := json.loads(content), dict):
            return document
        raise ValueError("Unexpected GCP response")

    def access_token(self):
        """Exchange an existing private service account file for a scoped access token."""
        if self.token and time.monotonic() < self.expires_at:
            return self.token
        if (self.credentials.is_symlink() or not self.credentials.is_file()
                or self.credentials.stat().st_mode & 0o077):
            raise ValueError("Use a private GCP service account JSON file")
        credentials = json.loads(self.credentials.read_text())
        if (not isinstance(credentials, dict) or credentials.get("type") != "service_account"
                or any(not isinstance(credentials.get(field), str) for field in ("client_email", "private_key"))):
            raise ValueError("GCP firewall discovery requires a service account")
        grant = self.read(TOKEN_URL, {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                     "assertion": assertion(credentials)})
        self.token = grant["access_token"]
        self.expires_at = time.monotonic() + max(0, int(grant["expires_in"]) - 60)
        return self.token

    def effective(self, project, network=None, *, zone=None, instance=None, interface=None):
        """Read a selected network or the rules GCP applies to one VM interface."""
        if network is not None:
            names = (project, network)
            path = f"projects/{project}/global/networks/{network}/getEffectiveFirewalls"
        else:
            names = (project, zone, instance, interface)
            query = parse.urlencode({"networkInterface": interface})
            path = f"projects/{project}/zones/{zone}/instances/{instance}/getEffectiveFirewalls?{query}"
        if any(not isinstance(name, str) or not RESOURCE.fullmatch(name) for name in names):
            raise ValueError("Invalid GCP firewall resource name")
        return self.read(COMPUTE_URL + path, headers={"Authorization": "Bearer " + self.access_token()})


def credentials_path(profile, resolve):
    """Resolve the selected credential reference using the collector's source paths."""
    value = profile.get("gcp_credentials") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    return resolve(profile, value) if value else None
