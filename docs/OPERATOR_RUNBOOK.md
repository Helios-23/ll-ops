# Ops Operator Runbook

Consolidated SOP for the current `ops/` repo. Use this as the top-level workflow map, then drop into the linked docs for setup details and inventory references.

## Doc map

- workstation bootstrap: [SETUP_GUIDE.md](SETUP_GUIDE.md)
- automation inventory and tags: [FEATURES.md](FEATURES.md)
- docs index: [README.md](README.md)
- Ansible Vault guard design and credential audit: [VAULT_COMMIT_GUARD_PLAN.md](VAULT_COMMIT_GUARD_PLAN.md)

## Environment and source of truth

Proof hostname changes must preserve the existing IAM authorization namespace. QA pins `pharos_app_deploy_proof_iam_authority_origin` to `https://pharos.llight.io`; the retained `keycloak_callback_origin` contributes to the existing project, signing and review storage scope. `application_hosts` supplies the actual `https://proof.llight.io` browser callback, and `review_control_origin` follows that browser host. Do not rewrite the custody origin during hostname or app deployment: doing so hides existing project grants and review history. Recover this configuration through the QA coordinator using the unchanged, already validated app archive, then verify the existing project opens under its original account. No grant migration or evidence rewrite is needed.

For QA password-storage maintenance, run `bin/qa_password_storage.py` as root on `pharos01` to review the current database-role inventory and validate retained credentials. After locally validating and deploying the compatible Rust runtime and the Keycloak JDBC URL with `scramMaxIterations=600000`, run the same command with `--apply --validated-runtime-sha256 <validated binary SHA-256>` to set SCRAM-SHA-256 at 600,000 iterations and re-set stale role passwords while preserving their values. The operation reloads PostgreSQL and verifies fresh native and libpq connections; a failed client check restores the prior profiles. The maintenance helper does not restart Pharos or Keycloak. Any unexpected role or unavailable retained credential blocks maintenance. Keep the full ASVS V11.4.2 result open until a fresh native, issuer, and database credential inventory passes. See [QA services](PHAROS_QA_SERVICES.md) for credential custody and service configuration.

- default inventory: `inventory/logicallight`
- group vars: `group_vars/all`, `group_vars/prod`, `group_vars/qa_web`
- Terraform root: `tf/`
- helper scripts: `bin/`
- role implementations: `roles/`
- sibling source checkouts used by build/deploy flows:
  - `../pharos`
  - `../epytype`

Required local prerequisites:

- working `ansible`, `terraform`, `python3`, `git`, and `gitleaks` (`brew install gitleaks` on macOS)
- local credentials loaded from `ops/` with `source ./bin/loadenv.sh`
- access to the inventory hosts you intend to manage

The standard Pharos instance profile is `gcp_machine_type=e2-medium` with `gcp_boot_disk_size_gb=40`. Both the Terraform variable default and checked-in deployment values specify 40 GiB so replicated instances receive the intended capacity. Disk capacity is configured independently of CPU/RAM. Existing disks can grow in place after explicit approval; retain the same instance and root mount, then verify partition/filesystem capacity and service health. Do not replace a VM to enlarge its disk.

### Private QA integration environment

Run `sudo python3 provision_pharos_qa_environment.py` on the QA host to preview missing framework payment keys and Dynamic loopback settings; add `--apply` only after explicit approval. The helper preserves existing nonempty values and atomically writes `/etc/pharos/pharos.env` with its existing owner and mode 0640. It never prints secret values. Retain the payment encryption key across redeploys and include it in protected operator backups; replacing it requires an explicit key-rotation workflow.

The controlled Dynamic receiver is the test-only `pharos/tests/support/qa_integration_receiver.py`, bound to `127.0.0.1:18085`. Board requests require the configured JSON or form token. Its approval endpoint deliberately returns 503 to exercise bounded retry behavior. Use an explicitly named service with the private environment file; verify its health before restarting the shared runtime. This receiver is not a payment provider and must never replace real Stripe credentials or endpoints. Remove the test service only after controlled proof is complete and restore any prior integration settings before doing so.

## Standard operating sequence

### Deploying a prepared app set

Prepare and locally validate every app archive before starting a multi-app rollout. Set `pharos_app_deploy_use_prepared_archive=true`, a fixed `pharos_app_deploy_archive_stamp`, the prepared archive root, and `pharos_app_deploy_prepared_archive_sha256` for each app. The app role checks the exact archive SHA-256 before any target changes and skips controller rebuilding, documentation generation and archive replacement. Architect requires its separately prepared model archive when `pharos_app_deploy_bundle_models=true`, the default. Set this option to `false` when the operator configuration uses models outside the app bundle; the deployment leaves those model files and retained archives untouched. The default single-app flow continues to build on the controller. Retain the package and app checksum inventory with the rollout evidence.

For an artifact-only refresh, set `pharos_app_deploy_preserve_operator_config=true` to retain the installed `app.conf` exactly, including external state, log, media, model and database paths. The role restores this private configuration into staging before migration and promotion. The default remains `false`, which merges existing database settings into the new app configuration.

Before activating a stricter shared script policy, compare installed bundles with the prepared app set. Include generated documentation when its delivered pages still contain executable inline scripts. Deploy compatible bundles first and verify their installed page and controller hashes. The local documentation gate must exercise navigation in a browser under the intended runtime policy. HTTP success and a valid CSP header alone do not verify script-driven interactions.

For database credentials supplied through host environment files, set `pharos_app_deploy_runtime_environment_files` for app deployment or `pharos_deploy_runtime_environment_files` for bundled-app migrations during runtime deployment. For example, use `/etc/pharos/db-ucal.env`. Each file must be a direct child of the protected `/etc/pharos` directory, a regular file with mode 0600 or 0640 and root ownership. The app role additionally verifies that the directory has mode 0700, 0750 or 0755. Both roles use a transient systemd unit to load the files and run the same generic migration CLI as the Pharos user. Credential contents remain on the target; they are not copied to the controller, placed in arguments or included in app archives. An empty list retains ordinary CLI execution for hosts that do not need an additional environment.

### Build and rollout retention

Run the canonical `build.yml` and `deploy.yml` playbooks to apply retention. After every selected target produces a verified package checksum, the build keeps its new package and retires older controller outputs for that target and package format. Operator-prepared rollout archives follow their own custody policy.

The deployment roles serialize Pharos runtime and app rollouts on the target. After the shared service is ready and every mounted app reports healthy, the runtime role keeps the active Debian package and one previously verified package. Package names use SHA-256 so two packages with the same release version can still be distinguished. The first managed runtime rollout records the active package, and the first successful rollout with different bytes establishes the rollback package. Reinstalling identical bytes preserves that rollback.

Each app keeps its active bundle and one previous bundle. An unsuccessful promotion restores the displaced bundle if recovery succeeds. A healthy promotion removes older snapshots for that app and its disposable rollout staging. If recovery fails, the role preserves the staging path for diagnosis. App bundle recovery covers the installed footprint. Database migrations, protected backups, and external review, signature, and evidence data have their own recovery policies.

An interrupted deployment can leave `/run/lock/pharos-deploy` in place. Confirm the rollout process has exited and inspect the runtime and any preserved staging before clearing the lock. An interrupted controller build can leave `.pharos-build.lock` in its binary output directory. Confirm the corresponding build has exited before clearing that lock.

### Proof operator credential

Proof source discovery and test execution run on an operator-controlled local resource runner. The local toolkit connects outward to the hosted Proof app over HTTPS; no repository archive, environment, dependencies or test credentials are copied to the server. The server retains project metadata, selected policy documents and generated evidence. `apb deploy.yml -l web0 -t pharos_proof_worker` retires the source-copying server worker and its systemd unit, clears its failed state, and removes only its deployment-owned hexadecimal source snapshot directories under `/opt/pharos-proof-worker`, retaining external reports, signed receipts, credentials and evidence keys. App deployment applies this same boundary. Configure the local runner with the environment operator credential, explicit --browse-root scopes and --allow-origin URL scopes. Omit --source for browse-only startup: the QA New project form can then browse approved local directories, discover the chosen source and save the entered name and URL without creating a preset project. Use the Pharos setup guide for connection and confirmation.

Project policy documents are discovered from the selected source resource and included only after confirmation in Proof. Pharos declares its document and test plans in its root `proof.project.json`. Deployment does not seed Pharos as a project or install its policy as a default document. Existing signed receipts and evidence remain retained with their original scope; users can explicitly associate historical receipt references with a saved project without inheriting their approval.

Deploying `proof_spa` provisions the external control directory, external evidence directory and complete host-owned review configuration. It retains a private operator token at `/var/lib/pharos/review-control/operator.token`, mirrors it to `/etc/pharos/<environment>.operator.token`, and saves the matching controller copy as `../pharos/<environment>.operator.token`. Set `pharos_app_deploy_environment` to select the safe environment prefix. The role derives the exact HTTPS review origin from the host `base_url` unless `pharos_app_deploy_proof_origin` is explicitly set. Existing remote tokens are retained across deployments; every token copy has mode 0600, and the remote control directory has mode 0700. The Pharos repository excludes `*.operator.token` from Git. Never include tokens in app archives, public artifacts, URLs or deployment output.

### Dedicated Pharos database and scanner services

Use [PHAROS_QA_SERVICES.md](PHAROS_QA_SERVICES.md) to stage the pinned local image/signature inputs, preview the plan and explicitly apply the service-only stack. `pharos_services.yml` requires at least 3 GiB free root-disk space and 3.8 GiB total RAM before creating service files. It never deletes logs, backups, rollback packages or app data to make room. Disk enlargement requires a separate reviewed infrastructure action.

ClamAV binds only `127.0.0.1:3310`; the dedicated Pharos PostgreSQL instance binds only `127.0.0.1:55432`. Persistent data and credentials are separate from Keycloak and from installed Pharos app roots. PostgreSQL bootstrap credentials are operator-only. App roles, per-app databases, data retention/transfer and selection of the configured backend require their own explicit cutover; preparing a container does not change the live app backend. The [QA PostgreSQL TLS cutover](PHAROS_QA_SERVICES.md#tls-13-on-the-existing-qa-listener) documents the verified TLS 1.3 client settings, certificate custody, and configuration rollback.

### 1. Bootstrap a workstation

1. Follow [SETUP_GUIDE.md](SETUP_GUIDE.md).
2. From `ops/`, load credentials:
   ```bash
   source ./bin/loadenv.sh
   ```
3. Enable the repository-managed commit guard once per checkout:
   ```bash
   git config core.hooksPath .githooks
   ```
4. Verify all tracked policy-protected files are encrypted:
   ```bash
   python3 bin/check_ansible_vault_encryption.py
   ```
5. If you changed docs, playbooks, roles, or tags, run:
   ```bash
   python3 bin/check_features_sync.py
   ```

### 2. Protect vaulted files and credential artifacts

The pre-commit hook runs `python3 bin/check_ansible_vault_encryption.py --staged` and validates the exact content in the Git index, then runs `gitleaks git --pre-commit --staged --redact --no-banner` for unexpected secrets. It fails closed if Gitleaks is unavailable. The authoritative GitHub checks run the vault validator and Gitleaks over the repository on pushes and pull requests.

Protected patterns are maintained in `config/ansible-vault-required-files.txt`. They currently require encryption for:

- `group_vars/**/vault.yml`

To encrypt an approved file:

```bash
ansible-vault encrypt path/to/file --vault-id devops@.vault_devops
```

The entire `keys/` directory remains ignored and outside this implementation. Do not add, encrypt, stage, or commit files from it as part of vault-guard rollout.

If the GitHub workflow passes, configure the repository ruleset or `main` branch protection to require the `Verify required Ansible Vault encryption` status check. The workflow reports violations but branch protection is what blocks merging.

See [VAULT_COMMIT_GUARD_PLAN.md](VAULT_COMMIT_GUARD_PLAN.md) for the repository-wide audit and enforcement limitations.

### 3. Manage Terraform and DNS state

For normal Terraform-driven changes, use:

```bash
apb terraform.yml -t terraform
```

This runs in plan-only mode. To actually apply the planned changes, pass the opt-in flag explicitly:

```bash
apb terraform.yml -t terraform -e terraform_apply=true
```

Expected behavior:

- uses Ansible vault decryption via `ansible.cfg` and `.vault_devops` to render `tf/spaceship.auto.tfvars.json` from `tf/spaceship.auto.tfvars.json.j2`
- renders `tf/gcp.auto.tfvars.json` from Ansible vars including `domain`, `gcp_proj_id`, `gcp_region`, and `gcp_zone`
- exports `GOOGLE_APPLICATION_CREDENTIALS` to the Terraform service account key under `keys/tf/terraform-key.json`
- initializes `tf/` if needed
- when the GCP Pharos public IP is not yet present in Terraform state, plans a one-time targeted bootstrap that enables `compute.googleapis.com` and creates the GCP network, subnet, firewall, reserved IP, SSH metadata, and instance; the bootstrap applies only when `terraform_apply=true` is passed
- runs `terraform plan -detailed-exitcode` and reports the result
- applies drift changes only when `terraform_apply=true` is passed; otherwise it prints a warning that planned changes were left unapplied
- protects the GCP network, subnet, firewall, reserved IP, and instance in `tf/main.tf` with `lifecycle { prevent_destroy = true }`, so an apply can never delete and recreate existing infrastructure
- updates the `web0` entry in `inventory/logicallight` from Terraform outputs
- manages the Spaceship DNS record set: A records for the root domain (`@`), `www`, and `pharos` all point at the Pharos public IP, alongside the configured MX records
- reads Terraform outputs and prints an infrastructure and DNS summary for the managed domain

Use raw Terraform in `tf/` only for focused debugging or module work.

### 4. Bootstrap cloud provider credentials

For initial Terraform credential setup on a new workstation or project:

```bash
apb cloud_bootstrap.yml -e cloud_bootstrap_provider=gcp
apb cloud_bootstrap.yml -e cloud_bootstrap_provider=aws
apb cloud_bootstrap.yml -e cloud_bootstrap_provider=azure
```

Expected behavior:

- validates required variables for the selected provider
- enables foundational cloud APIs (GCP)
- creates the service account or IAM user and assigns the required roles
- generates a local JSON key or access key file under `keys/tf/`
- skips key creation when the local key file already exists

Verification:

- GCP: `GOOGLE_APPLICATION_CREDENTIALS=keys/tf/terraform-key.json gcloud auth activate-service-account --key-file=keys/tf/terraform-key.json`
- AWS: check that `keys/tf/aws/access_key.json` exists
- Azure: check that `keys/tf/azure/credentials.json` exists

### 5. Baseline the public web host and Pharos edge

Run the baseline playbook against `web0`:

```bash
apb setup_pharos.yml -l web0
```

Useful narrower runs:

```bash
apb setup_pharos.yml -l web0 -t harden
apb setup_pharos.yml -l web0 -t nginx
apb setup_pharos.yml -l web0 -t certbot_tls
apb setup_pharos.yml -l web0 -t pharos
apb setup_pharos.yml -l web0 -t pharos_nginx
```

The configured Pharos hostname emits HSTS with a one-year `max-age` of 31536000 seconds on HTTPS redirects, app responses, errors and auth gateway responses. Other hostnames served by the same edge use a 24-hour policy. Proxied apps retain explicit CSP and Referrer-Policy headers. When an app omits either header, the edge adds `object-src 'none'; base-uri 'self'` or `strict-origin-when-cross-origin` respectively. On the Pharos host, ordinary documentation under `/dev_docs/` also receives a CSP that restricts scripts to the same origin, prohibits inline script attributes and sets `object-src` and `base-uri` to `'none'`. Generated Rustdoc has its own release review and receives the object and base restrictions. The portal's documentation frame may embed successful HTML documentation responses and documentation page cache revalidations from the same origin. Other documentation responses deny framing. Verify the documentation navigation and portal embedding on the installed documentation bundle before applying this edge policy.

The Pharos HTTPS host denies framing by default with an enforced `Content-Security-Policy: frame-ancestors 'none'` header, including redirects, errors and authentication gateway responses. The portal embeds successful HTML pages under `/dev_docs/`, `/dynamic_app/` and `/about/` from the same origin; those pages and their page cache revalidations use `frame-ancestors 'self'`. Other responses retain the default denial. Locations that declare their own response headers repeat the framing policy so Nginx inheritance does not remove it.

Before an approved edge rollout, validate the rendered nginx configuration. After reload, verify HSTS on the HTTPS base URL and destination, the enforced framing directive on the documentation page, fallback headers on an app that omits them, upstream policies on an app that supplies them, and the Proof sign-in redirect.

For the configured Pharos hostname, HTTP and HTTPS responses generated by the edge receive `object-src 'none'; base-uri 'none'; script-src 'self'`, including redirects, missing routes, unavailable upstreams and sign-in retry responses. This fallback also covers upstream responses without a CSP header. Explicit upstream policies remain independently owned, including the identity provider policy. Locations with their own header declarations repeat the fallback because nginx does not inherit server headers into those locations. Other hostnames retain their existing policies. The native runtime enforces its shared script policy on app responses. Deploy compatible app scripts before activating the runtime policy, and verify all hostnames sharing that runtime before approving a restart.

Verification:

- `nginx -t` succeeds on the target
- the `pharos.llight.io` vhost files exist under `/etc/nginx/sites-available/` and `/etc/nginx/sites-enabled/`
- the vhost serves one TLS server block per entry in the pharos `domain_list`, each redirecting `/` to its configured `root_url`
- cleartext requests under `/proof/__review/` return HTTP 403 without a redirect. Review API clients must use HTTPS directly. The browser redirect and certificate challenge routes keep their existing behavior.
- a TLS certificate exists under `/etc/letsencrypt/live/<name>/` for every entry in the pharos `domain_list`
- nginx access/error logs exist at the configured Pharos log paths
- note that initial certificate issuance now uses standalone certbot with nginx temporarily stopped so certbot can bind port 80 directly

### 6. Build Pharos artifacts on the controller

Build all supported targets:

```bash
apb build.yml -t pharos_build
```

Build one target only:

```bash
apb build.yml -t pharos_build -e target=linux-aarch64-gnu
```

Notes:

- the build role runs from `ops/` on the controller
- source checkout is expected at `../pharos`
- the automation-facing Pharos release version surface remains `../pharos/VERSION`
- the build-facing Pharos release version surface is `../pharos/Cargo.toml` at `[workspace.package].version`
- those two surfaces must stay synchronized
- `pharos_build_release_version` is an optional explicit override used to bump both surfaces before building
- app packaging now runs through `pharos build app --packaging`, which isolates temporary sqlite and runtime-state paths inside the controller build tree so dynamic app builds do not touch live `/var/lib/pharos` or `/var/state/pharos`
- packaged app bundles retain their app-local `app.conf`; deployment installs that runtime configuration as `pharos:pharos` with mode `0640` before restarting the shared runtime
- Docker Compose orchestration lives under `../pharos/cross/docker`
- the default `all` target list currently excludes `macos-universal`; the current cross image ships an invalid `/opt/pharos-db/postgresql/macos-universal/lib/libpq.a` with ELF objects, so ops now fails fast if you explicitly request that target
- packaged artifacts are emitted under `../pharos/dist/packages`

Verification:

- the play prints the packaged artifacts whose checksums changed during the run
- the expected package format appears in `../pharos/dist/packages`

### 7. Deploy the Pharos runtime package

Install the newest staged Pharos package on `web0`:

```bash
apb deploy.yml -l web0 -t pharos_runtime
```

If needed, pass an explicit controller-side package path with `-e pharos_deploy_package_src=/path/to/pharos_<version>.deb`. When bundled dynamic apps use credentials from a protected host file, also pass `-e '{"pharos_deploy_runtime_environment_files":["/etc/pharos/db-qa-postgresql.env"]}'`. For a server-only update that preserves every deployed app bundle, add `-e pharos_deploy_preserve_existing_apps=true` and deploy changed apps separately with `pharos_app`. Add `-e pharos_deploy_configure_smtp=false` to retain existing SMTP settings and credentials; ordinary deployments configure SMTP by default.

App file logs require an approved installed `/usr/sbin/logrotate` and the daily `logrotate.timer`. Before stopping services, the runtime role reads installed app destinations, rejects paths outside `/var/log/pharos/` and aliased files, preserves existing records, and enforces directory `0700` and app files `0600`. `/etc/logrotate.d/pharos-apps` rotates these named destinations daily, including empty logs, with 28 archives and a 28-day archive age limit inside the documented 30-day ceiling. Writers reopen their current file for each append; rotation uses rename and a new private file, without `copytruncate` or a service restart. `runtime.log`, held open by systemd, has separate custody and is excluded from this app-writer policy. A changed app destination requires the matching retention policy before its promotion. Proof checks the installed policy, parser result, active daily timer and each destination mode; a documentation statement alone does not establish enforcement.

Do not use Ansible `--check` during a Pharos release deployment after the local green gate has approved the exact package or app archive. The release path stages and promotes concrete artifacts, and check mode can spend time on paths that intentionally do not exist until apply.

For a configuration-only redeploy, confirm that the selected package or app archive matches the deployed checksum. Reuse the existing validation and skip the local package rebuild and retest. Check the changed configuration and verify health, readiness, and the affected behavior after redeployment. Run the local green gate when the packaged contents change.

Expected behavior:

- resolves or accepts a `pharos_*.deb`
- stages it through `roles/ll_repo`
- stops the existing HA monitor and shared runtime before installing it on the target host, keeping post-install migrations isolated from active writers
- by default, installs runtime-packaged app roots and runs migrations only for dynamic app roots owned by the installed Debian package while the shared runtime is stopped. External apps are migrated from their staged updated bundles by pharos_app; runtime deployment never migrates an older external bundle
- when `pharos_deploy_preserve_existing_apps=true`, retains and restores the existing app files around `dpkg` because exclusion can remove formerly package-owned files, passes `--path-exclude=/srv/pharos/apps/*`, exports `PHAROS_PRESERVE_EXISTING_APPS=1` to the package maintainer script, and skips the runtime role app migration scan. The matching package hook skips app migrations and recursive database ownership or permission changes. Use a package containing this hook; older packages cannot provide this preservation contract.
- restarts `pharos.service` and `pharos-ha.service`
- prunes older retained runtime packages

Verification:

- `systemctl status pharos.service pharos-ha.service`
- confirm the expected package is present under the staged artifact root and installed on the host

### 8. Deploy a Pharos app bundle

Deploy one app bundle to `web0`:

```bash
apb deploy.yml -l web0 -t pharos_app -e app_id=ucal
```

Optional clean deploy:

```bash
apb deploy.yml -l web0 -t pharos_app -e app_id=ucal -e clean_app=true
```

Expected behavior:

- optionally syncs the `../pharos` repo when `update_repo=true`
- ensures the host-native `bin/pharos` CLI and helper binaries exist on the controller before packaging any app
- only when `app_id=dev_docs`, reuses the existing host-native Pharos docs builder when the shared narrow `dev_docs` renderer fingerprint matches, and rebuilds it automatically only when the docs crate, docs helper source, app-build entry regions, or relevant docs build scripts changed or the binary is missing; root dependency manifests, lockfiles, and toolchain metadata are explicitly excluded
- only when `app_id=dev_docs`, prebuilds the Rustdoc-backed `dev_docs` artifact through `scripts/build_docs.sh` on the controller before packaging that app
- renders the finalized app root on the controller
- packages it into a tarball under `../pharos/dist/release/app`
- for `app_id=architect`, keeps the `data/models/` directory in the app structure while omitting its model files from the app tarball
- for `app_id=architect`, refreshes the persistent `../pharos/dist/release/app/architect_models.tar.gz` archive from the built app root only when the model source fingerprint changed
- materializes the controller-side archive before deployment so the staged-copy and extract path use the same artifact that will be promoted
- preserves app-owned payload files and ownership-tracked app files in the built artifact, including private archives such as `private/downloads/*.zip` and any generated `.DS_Store` entries still present in the built app root
- for `app_id=architect`, copies the model archive to `/opt/ll/architect_models.tar.gz` only when the remote checksum differs, then expands it into the staged app root before promotion
- stages the bundle via `roles/ll_repo`
- extracts it into a hidden staging directory outside `/srv/pharos/apps`
- when the staged `pharos.app.json` host profile is `dynamic-app`, runs `pharos migrate apply app` on the target against the staged app root using `/etc/pharos/pharos.conf` and the staged `app.conf` backend before the app becomes visible to the shared runtime
- verifies the staged `pharos.app.json` exists and preserves relocatable `app_root` metadata
- promotes the fully prepared staged app root into `/srv/pharos/apps/<app_id>` only after staging verification and migration succeed, so a failed app deploy leaves the previously live app in place
- preserves generated ownership sentinels such as `media/.gitkeep`, which are required by runtime artifact verification
- prunes older retained app bundles

Recommended live verification from `ops/` after a runtime or app deploy:

```bash
python3 ../pharos/scripts/live_site_smoke.py -url https://pharos.llight.io/ucal -o
```

### 9. Run administrative maintenance

`admin.yml` always requires a host limit.

Examples:

```bash
apb admin.yml -l web0
apb admin.yml -l web0 -t update_reboot
apb admin.yml -l web0 -t tailscale_machine
apb admin.yml -l web0 -t tailscale_policy
```

Use this playbook for routine package maintenance and Tailscale operations on an explicitly limited host set.

### 10. Run key and certificate workflows

`keymaster.yml` is the entry point for `roles/keymaster`. Most actions are intentionally gated by `never`, so combine a host limit with explicit tags.

Examples:

```bash
apb keymaster.yml -l web0 -t ssh-auth
apb keymaster.yml -l web0 -t ssh-key
apb keymaster.yml -l web0 -t gen-csr
apb keymaster.yml -l web0 -t cert
```

Use [FEATURES.md](FEATURES.md) for the current task-tag inventory.

## Recovery notes

- If the docs guard fails after an `ops/` edit, update the docs inventory before finishing.
- If Terraform state needs local cleanup because infrastructure was already removed out of band, prefer updating `tf/` and pruning local state rather than forcing remote destroys.
- Core GCP resources in `tf/main.tf` (network, subnet, firewall, reserved IP, instance) carry `lifecycle { prevent_destroy = true }`. A planned destroy of any of them is a red flag: do not force it, investigate the plan instead. Removing a resource on purpose requires deleting its lifecycle guard first, then a plan-only run to review.
- When in doubt, narrow Ansible runs with `-l` and the smallest useful `-t` selection.
- The Ansible remote tmp dir is per connection user: `remote_tmp = ~/.ansible/tmp` expands `~` to the remote user's home, so `devops` runs use `/home/devops/.ansible/tmp` and root runs use `/root/.ansible/tmp` and never collide. The temp dir is created as the connection user before `become` elevates to root, so root task privileges do not help if that user cannot write the path. If a run ever fails with `Failed to create temporary directory`, check ownership of the offending path; the legacy shared `/tmp/ansible-remote` (root-owned mode 700 from an old root run) can simply be removed on the host: `rm -rf /tmp/ansible-remote`.

Runtime and app deployment stop existing Pharos services before migrations or promotion. The HA monitor stops before the runtime so it cannot restart a writer during the cutover. For coordinated runtime and app updates, include the deployment roles in one play and defer restart handlers until all staged bundles are promoted. Validate the exact release locally and retain pre-deployment data backups before this cutover.

Runtime deployment validates required configuration before stopping services. Debian registers the four package-owned app.conf files as conffiles and retains operator configuration during upgrades. External app staging preserves existing db_* settings before migration so each app keeps its configured backend, namespace and database location. New app defaults remain available for keys without an existing override. Database settings are handled privately and are never logged. A package or app update must not redirect an existing app into another app database.


## Proof QA startup responses

Set `pharos_proof_startup_compression=true` when deploying the Pharos Nginx site on QA. It compresses JSON GET responses for saved project history, project documents, Findings evidence packets and review history. The routes inherit the site's normal upstream, authorization headers and cache policy. Validate the rendered Nginx configuration before reload, then verify `Content-Encoding: gzip` on authorized reads. Keep the option enabled when reapplying the QA site.

## Dedicated QA Keycloak service

`keycloak.yml` targets `web0`, the shared QA host in inventory group `qa_web`, with group variables under `group_vars/qa_web/`. The playbook defaults to plan-only execution and never deploys a Pharos runtime or app. Docker installation reuses `roles/docker_engine`; the isolated `roles/keycloak` owns the Compose stack and `keycloak.service`.

Before apply, provide these host variables (example names must be replaced):

```yml
keycloak_hostname: https://auth.llight.io
keycloak_nginx_hostname: auth.llight.io
keycloak_admin_user: ll-admin
keycloak_bind_address: 127.0.0.1
keycloak_proxy_headers: xforwarded
```

The bind remains loopback. The dedicated `roles/keycloak_nginx` first installs only the new auth HTTP challenge site, issues a trusted certificate using `certbot certonly --webroot`, then copies the certificate chain/key into `/etc/keycloak/tls` for container UID 1000. It does not stop Nginx, edit existing virtual hosts, or open additional firewall ports. After Keycloak is healthy, it enables the auth HTTPS site and gracefully reloads Nginx only after `nginx -t` succeeds. A failed site validation restores that site's previous configuration. PostgreSQL remains internal to Compose. The Keycloak management port is available only on host loopback.

The frontend uses the existing public ports 80/443. The upstream is certificate-verified HTTPS on `127.0.0.1:8443`, with SNI `auth.llight.io`. Nginx overwrites forwarded identity headers and Keycloak uses a fixed HTTPS origin. A scoped certbot deploy hook updates only the auth container certificate copies and validates/reloads Nginx; Keycloak reloads certificates every five minutes. No shared runtime or Pharos app is deployed by this playbook.

After HTTPS is ready, the playbook reconciles the master realm's brute-force policy. The role defaults to a threshold of 30 failures and temporary waits capped at 900 seconds. Permanent lockout and the separate secondary-factor permanent-lockout counter are disabled. The scoped realm update takes effect without restarting Keycloak. Confirm the readback and an ordinary administrative sign-in after applying. For an affected administrator, verify the account and let the temporary wait expire or have an authorized operator clear its attack-detection state.

The QA master realm requires at least 12 characters for new passwords and password changes, matching the Pharos and Pharos Access QA realms. Keycloak stores this policy in its persistent database.

Both image references are digest-pinned to locally cached inputs: Keycloak 26.8.1 and PostgreSQL 16 Alpine. Registry pulls are disabled. Transfer reviewed local Docker image archives to the target and optionally list their absolute target paths in `keycloak_image_archives`; ensure the pinned references resolve locally after loading. Missing pinned images stop installation rather than falling back to a registry. Images must match the target architecture. Docker Engine package installation uses the existing role and its official Docker apt repository.

Run from `ops/` against the confirmed shared host:

```bash
apb keycloak.yml -l web0 --check
apb keycloak.yml -l web0 -e keycloak_apply=true
```

Review the plan before the opt-in apply. `--check` always remains non-mutating, even with the apply variable. Vault credentials and DNS/image prerequisites are required for the actual installation. Installation waits for database and Keycloak readiness; a failure prevents a successful service start.

Service management on the target:

```bash
sudo systemctl status keycloak.service
sudo systemctl stop keycloak.service
sudo systemctl start keycloak.service
sudo systemctl restart keycloak.service
sudo journalctl -u keycloak.service
sudo docker compose --project-name keycloak --file /opt/keycloak/compose.yml logs --tail 100
```

Default container memory limits are 1536 MiB for Keycloak and 512 MiB for PostgreSQL, leaving capacity for the existing shared runtime. Override `keycloak_memory_limit` and `keycloak_postgres_memory_limit` deliberately after checking host capacity.

The role avoids a redundant restart when it has just started the service with the final configuration; configuration changes restart an already active service. The systemd unit is enabled at boot. Compose also restarts containers after crashes. Stopping the service removes containers and networks while retaining the named PostgreSQL volume; starting recreates containers using that same database. Do not use `down --volumes`, remove the volume, or change the Compose project name. Reapplying the role defaults to starting and enabling the service; set `keycloak_service_state: stopped` or `keycloak_service_enabled: false` deliberately when required.

Initial admin username comes from `keycloak_admin_user`: `ll-admin` on the shared host (the role default remains `qa-admin`). The Vault-provided bootstrap admin password and database password are retained in root-only `/opt/keycloak/credentials.json`; retrieve them privately with `sudo` on the target. Separate root-only environment files limit which credentials each container receives. Never paste these values into tickets, logs, or tracked variables. Existing credentials are retained on rerun; installation refuses to generate replacement credentials when a retained database volume already exists. Replacing an environment password does not rotate credentials already stored in PostgreSQL or Keycloak. Bootstrap administration is temporary: create a named operator admin and remove the temporary account after first setup, following the Keycloak admin workflow.

Before acceptance, verify HTTPS discovery and readiness twice, create a test realm/account, stop/start the service and confirm that account survives. A host reboot test must be scheduled explicitly to avoid interrupting shared QA services. Back up PostgreSQL with `pg_dump` into protected storage and prove restore into an isolated database before claiming backup acceptance. No reboot or backup acceptance is implied by enabling the unit.

The Docker role now uses idempotent built-in download/copy modules for its official signing key and apt source instead of shell pipelines, and rejects unsupported distributions before package changes. The Keycloak management interface binds to loopback on web0. Browser traffic requires HTTPS.

Keycloak exposes its built-in login counters at http://localhost:9000/metrics on web0. A local Prometheus scraper can collect the endpoint directly. Successful logins use an empty error label and rejections have an error value. Use the counter increase over the reporting window to account for restarts.

    sum by (realm) (increase(keycloak_user_events_total{event="login"}[5m]))
    sum by (realm) (increase(keycloak_user_events_total{event="login",error!=""}[5m]))

On web0, run the existing Keycloak inspection script with the metrics action to capture a JSON snapshot without operator credentials. Retain its correlation ID and UTC timestamp when replaying that snapshot. An empty realm map means no login series was present. A snapshot ID identifies one scrape of aggregate counters.

    python3 tests/check_keycloak_live.py metrics

This role installs the identity server only. Realm/client/policy provisioning, private test mailbox routing, external Pharos HTTPS configuration and Stripe sandbox end-to-end validation are separate acceptance steps. Until Brevo delivery is restored, captured email proves activation flow but not real mailbox delivery.


Local role validation uses the existing Ansible Python environment (Jinja2 and PyYAML already installed), the cached pinned images and Docker Compose. It creates a uniquely named disposable project and test volume, checks certificate-validated HTTPS discovery twice, creates an account through the admin API, and confirms persistence after Compose down/up. The self-signed certificate is trusted only by that test and removed during cleanup; it is not suitable for external acceptance.

```bash
ansible-lint --offline keycloak.yml roles/keycloak roles/docker_engine
KEYCLOAK_DOCKER_TEST=1 python -m unittest discover -s tests -p test_keycloak_role.py -v
python3 bin/check_features_sync.py
```


Store two distinct passwords in encrypted `group_vars/qa_web/vault.yml` as `keycloak_admin_password` and `keycloak_database_password`. Use 32–128 random ASCII letters and digits per password, without dollar signs or newlines so Compose environment parsing cannot alter their values. The canonical nonsecret admin username is `keycloak_admin_user` (default `qa-admin`). The shared host maps the passwords to `vault.keycloak.admin_pass` and `vault.keycloak.db_pass` in `group_vars/qa_web/main.yml`. The role neither generates replacement passwords nor rotates existing database/admin credentials on rerun: mismatches between Vault and the retained installation block apply.

Docker may be installed independently while the operator prepares Vault credentials and the HTTPS origin:

```bash
apb keycloak.yml -l web0 --check -e keycloak_docker_only=true
apb keycloak.yml -l web0 -e keycloak_apply=true -e keycloak_docker_only=true
```

The Docker-only path skips Keycloak configuration and startup. It requires no Keycloak passwords and does not restart nginx or Pharos. Run the full playbook without the Docker-only flag once the remaining inputs are ready.


### Adding only the authentication DNS record through Spaceship

DNS is managed by `tf/main.tf` using the existing `spaceship_dns_records.root` resource. `auth.llight.io` points to the existing reserved public IP, alongside the existing root/www/pharos A records and MX records. Do not add a second DNS resource for the same zone or use the broad Terraform bootstrap apply for this change.

The custom DNS group for `llight.io` also contains the ImprovMX SPF policy and the Brevo DKIM, branded mail, DMARC and domain-verification records. Keep records published in Spaceship’s custom DNS group in the Terraform declaration, including their TTLs. Before applying a DNS plan, check that it preserves any existing custom records still in use.

For this narrowly scoped DNS addition, create a saved plan targeting `spaceship_dns_records.root` with the existing local providers and GCP credentials, save its JSON privately, and run `python3 bin/check_keycloak_dns_plan.py <plan.json> --address <existing-server-ip>`. The guard rejects any existing-record removal/modification, server changes, resource replacement, or addition other than the single auth A record. JSON and plan files can include sensitive Terraform variables: keep them owner-only under ignored `dist/`. Review the accepted plan and apply that exact saved plan; do not use auto-approve. After apply, refresh the targeted plan and compare the live records against the pre-apply snapshot. This exceptional target prevents unrelated VM image drift from entering the DNS apply.

Operator authorization covers adding the auth tenant on the shared host. Existing Nginx site contents should be hashed before and after the rollout, and their HTTPS pages checked on both sides of each service transition. Do not reboot the shared host to prove boot persistence without a separately scheduled window. The server installation is complete only after public certificate validation, expected OIDC issuer, Vault-backed administrator login and Keycloak service start/stop persistence all pass.


`tests/check_keycloak_live.py` runs on the shared host as root using the retained private credentials. It never prints passwords or tokens and always verifies the public certificate. Its `inspect` action checks issuer and the configured administrator; `create` makes a uniquely named disposable acceptance realm/account, `verify` proves persistence after a controlled `keycloak.service` stop/start, and `cleanup` removes only that owned realm/state. Pass `--admin-user ll-admin` for this host. Never reboot or restart Nginx/Pharos for this identity-service persistence check.


### Configured application hostnames

`group_vars/qa_web/application_hosts.json` is the shared declaration for Terraform DNS and the Pharos Ansible vhosts. It maps Proof to `proof.llight.io`, Architect to `architect.llight.io`, UCAL to `ucal.llight.io`, and Beacon Beats to `beacon-beats.llight.io`, preserving each application mount. Terraform adds the four A records to the existing zone resource, using the existing reserved Pharos address. Ansible includes these hosts in certificate provisioning and vhost rendering; no manually maintained DNS entries are required.

Use the same private, saved, DNS-targeted plan procedure above and select `--apps` in `bin/check_keycloak_dns_plan.py`. This accepts only the four selected A records, preserves every existing record, and accepts an unchanged plan once all four records are configured. A saved plan or its JSON can contain secrets; retain both with owner-only permissions under ignored `dist/`. Apply only the accepted saved plan, without auto-approve, after deployment readiness and coordinator checks. Never run the broad bootstrap apply for application hostnames.

For the hostname batch, the private deployment variables also name `pharos_qa_application_dns_plan`, and the passing local report binds `dns_plan_sha256`, `ops_revision` and `application_hosts_sha256`. The coordinator requires clean, pushed Ops main, verifies that the collector declaration in `pharos/data/proof/qa-application-hosts.json` matches this shared host file, validates and freezes the saved DNS plan, and applies that exact plan under its existing runtime lease. The plan must preserve existing DNS and change only the four application A records. Keep the plan fresh before rollout and do not use auto-approve or a broad bootstrap apply. The role retains existing host configuration and vhost contents for recovery and performs the cutover restart, native TLS health check and nginx reload inside the recoverable block.

The coordinated runtime deployment enables `pharos_qa_configure_application_hosts: true` only after the new native artifact passes its local gate. The Pharos role then provisions missing certificates with a temporary HTTP challenge listener and certbot webroot, keeps existing nginx listeners running, registers only the exact Proof callbacks on the existing issuer client, persists `application_hosts` in the existing listener and selected app configurations, and installs the app vhosts. Each app vhost accepts only its app mount. Legacy mounts redirect to their selected canonical HTTPS host. The native listener admits those configured authorities, binds verification URLs and callbacks to the app host, and issues host-prefixed authentication cookies with `Path=/`, `Secure` and no Domain. Legacy session cookies are not accepted on an isolated app host. Existing authenticated browser sessions must sign in again after moving hosts.

The shared `application_hosts` policy must also appear in any selected `app_runtime_conf.<app_id>` file; the role updates only existing, regular host configuration files within the operator configuration directory. Subsequent Proof app deployments derive their browser origin from this deployed policy, so an app refresh cannot reset Proof to the former shared hostname. Preserve the existing issuer client registrations and unrelated application settings. A hostname cutover requires the exact native runtime package gate; a DNS plan alone does not authorize promoting an incompatible runtime or app bundle.


### Subscription application integration

The hosted subscription service and Proof use `pharos-access-qa` on `auth.llight.io`. Their approved HTTPS callback URLs and confidential provisioner are configured through the QA deployment roles. Local subscription review and mail capture use isolated development issuers and databases. Keep localhost callbacks and private capture forwarding off the hosted Keycloak installation.

Server resilience acceptance is complete by the operator's instruction; the acceptance report distinguishes that decision from agent-observed checks.

The authentication tenant logs only method, path, status and timing; query strings, action tokens, cookies and request bodies are excluded from its dedicated access log.


## QA issuer policy

Use `apb keycloak_issuer_policy.yml -l web0` to plan cryptographic policy changes for the administrative `master` realm and the hosted application realm `pharos-access-qa`. The plan checks the exact realm, counts existing OTP credentials without reading their values, and verifies the active application enrollment signing key. Review the plan before setting `keycloak_issuer_policy_apply=true`. The apply configures RSA-OAEP-256 and AES-GCM for enabled authorization clients and HMAC-SHA-256 for new TOTP credentials. It retains approved AES-192-GCM settings, existing keys and other client settings. If a realm still has OTP credentials under a different algorithm, review their migration before applying.

The `pharos-access-qa` realm also caps new passwords at 256 characters or the existing stricter maximum. Existing password rules remain in force. The RSA-2048 or stronger RS256 signing key keeps even the encoded signature of a setup link longer than the password limit. After applying, repeat the plan and verify ordinary browser sign-in and disposable enrollment on the affected realms.

## Native subscription service on QA

The standalone access service runs at https://access.llight.io on the shared QA machine. It is independent of the shared Pharos runtime and uses Stripe sandbox with real Keycloak SMTP. It does not require live Stripe credentials or actual sales. Clippy is a local build lint tool; it is not a server prerequisite. The exact Linux artifact must pass local compile/check, targeted tests and deployment-shaped authenticated validation before installation. Native Rust source changes retain the repository's lint requirements; no additional target-server compiler or lint installation is needed.

The pharos_access.yml playbook defaults to a plan. Its role validates binary and browser hashes against the approved local gate, stages an immutable release, configures `pharos-access-qa`, and enables pharos-access.service. The application binds 127.0.0.1:7624 behind its dedicated Nginx tenant. Certbot issues the access certificate through a dedicated webroot without stopping Nginx; the renewal hook validates and reloads Nginx. Existing runtime and other Nginx sites are preserved.

The dedicated QA realm rotates refresh tokens on use and allows zero reuse. Clients that refresh a session must retain the replacement token returned by Keycloak. Offline refresh grants have a 60-day absolute expiration. The provisioner receives only the default roles scope and has no optional scopes; reconciliation preserves its existing service-account role mappings.

The Pharos browser client requires user consent. Its owned login checks submit only that client's exact issuer consent form. The pharos-response-types client policy admits authorization-code and ID-token response types and refuses responses that issue access tokens. Install the validated response-policy provider before reconciling this named profile and policy. Reconciliation preserves unrelated custom profiles, policies and the installed issuer audit components.

The Keycloak coordinator accepts a response-policy provider validation with scope `issuer-response-policy`, the exact Ops `source_revision`, `provider_sha256`, `baseline_sha256`, and the absolute local `baseline_provider` path. That path must retain the installed provider archive. The coordinator compares every archive entry and permits changes only to `QaPasswordReauthenticationFactory`, its nested classes and the reviewed response-policy service registration; unrelated entries, audit components and existing service registrations remain unchanged. The provider-only plan binds both archive hashes and does not read or change realm event settings. Apply requires the normal coordinator lease and the unchanged plan hash. Promotion reuses exact-artifact rollback, checks issuer readiness and requires the response-policy executor in the installed registry. This lane does not install infrastructure or promote Pharos apps or runtime packages.

For the response-policy local gate, retain `baseline.jar` and the builder's `candidate.jar` in one disposable `dist/` directory. Its `inputs.json` must contain the exact installed `baseline_sha256` and the digest-pinned locally cached issuer `image`. Build the candidate with `--response-guard --baseline-provider BASELINE --baseline-digest SHA256` against that image's packaged SDK. Run `python3 tests/check_keycloak_response_policy.py STAGE` to execute one response-type allowlist case with ordinary, invalid and boundary observations. The test starts only its own local issuer and disposable network, performs no user sign-in or token issuance, checks the archive preservation boundary, and writes `validation.json`. It removes its own container and network on exit. Keep the QA deployment hold active while preparing or running this gate.

The dedicated QA Account and Admin consoles accept exact HTTPS console-root redirects. Use the console root URL to sign in, then navigate within the console. The realm's built-in admin CLI has password grants disabled, and the broker client has interactive sign-in disabled. Keycloak enforces bearer-only access for its realm-management client. Application sign-in uses the registered browser callbacks, and provisioning uses the confidential service account. Master realm operator authentication is configured separately.

Use `pharos_account_lifecycle.yml` to offboard a QA identity. Provide the exact existing Keycloak user UUID in `pharos_qa_account_id`, inspect the plan, then set `pharos_qa_offboard_apply=true` for the approved identity. The operation disables sign-in first, revokes all active issuer sessions and verifies the resulting account and session state. Retry the same UUID if revocation cannot be verified. The Keycloak console's Enabled toggle requires a separate logout action. [Keycloak administrator guidance](https://www.keycloak.org/docs/26.8.1/server_admin/#responding-to-compromise)

The QA password policy uses the private `pharos-common-12.txt` operator input under `/opt/keycloak/pharos-password-blacklists`. It contains the first 3,000 distinct case-insensitive ASCII entries of 12 to 256 characters from the ranked Pwdb data at SecLists revision `ceb2223e60b15733ce9c91f05338f934cc73ded2`. The access role verifies the installed SHA-256 and service readability before enabling the blocklist in the dedicated QA realm. Keep the data in deployment custody and use the published digest for reporting. [SecLists project and license](https://github.com/danielmiessler/SecLists)

The QA access role limits new passwords to 256 characters and retains any stricter maximum already configured. The QA issuer signs setup links with an RSA-2048 or stronger RS256 key. The encoded signature alone is longer than the password limit, so the setup key cannot become the account password. Verify the signing key size before changing the QA key provider.

The QA issuer uses RSA-OAEP-256 and AES-GCM for encrypted authorization requests made through active browser clients. Clients with an approved AES-192-GCM setting keep it, and other active browser clients use AES-256-GCM. Ordinary authorization requests still follow the existing login flow. New QA TOTP credentials use HMAC-SHA-256. Check stored authenticator algorithms before scheduling retirement of existing credentials.

The QA access role sets the password-change authentication age to zero. The QA Keycloak extension enforces that policy for the self-service password-change action in `pharos-access-qa`, including when the browser just signed in. It delegates ordinary sign-in, other actions and other realms to Keycloak.

The response-type provider also aligns OIDC discovery with an enabled any-client response policy. Realms without that policy retain stock discovery. Build with `--response-guard --baseline-provider ARCHIVE --baseline-digest SHA256` against the retained installed provider. The coordinator permits only the protocol factory classes and the reviewed response-policy and discovery service registrations to change, preserving issuer audit entries. Run `tests/check_keycloak_response_policy.py BUILD_DIRECTORY` with the local Python environment: it reuses the supplied V10.6.1 test and an owned authenticated code flow, removes its local container and network, and records the actual metadata and rejection. Use its exact candidate and validation receipt in the existing coordinated issuer release path.

To build the extension, extract `/opt/keycloak/lib` from the pinned Keycloak 26.8.1 image and run `python3 bin/build_keycloak_qa_provider.py --lib <local-keycloak-lib> --javac <JDK-25.0.5.1-javac> <output-directory>/pharos-qa-password-reauth.jar`. To reproduce an approved archive, run the builder at its approved source revision and compare the output with `keycloak_qa_provider_digest` in the inventory. Stage the verified archive as root with mode `0444` under `/opt/keycloak/pharos-qa-providers/` before applying the Keycloak role. The role mounts that one file read-only. Confirm readiness, verify the ordinary password change with the approved disposable account and restore the account after the check. Revalidate the extension and the disposable workflow before upgrading Keycloak. If startup fails after installing the extension, restore the saved Compose configuration and recreate only the Keycloak container.

The QA authorization-code audit provider delegates grant handling to Keycloak. Its terminal audit observation measures actual remaining grants after the transaction completes. The grant-audit-diagnostics logger records unavailable audit bindings and unclassified issuer outcomes without retaining request or credential data. Enable the pharos-qa-grant-audit-events listener in the dedicated QA realm while preserving its existing listeners. This listener observes the error event emitted by Keycloak and binds its classification to the request-scoped audit observation. The built-in consumer observer grades the actual protected response and retains only correlated observed access or denial outcomes. Proof collects the Keycloak issuer and built-in consumer logs alongside the registered Proof runtime and Access service audit receipts, retaining their distinct provenance. Keycloak, Access, and the shared Pharos runtime can receive the same `PHAROS_QA_GRANT_AUDIT_KEY` from the optional root-owned `0600` file `/etc/pharos/qa-grant-audit.env`. Use a dedicated 32-byte key encoded as 64 hexadecimal characters. The producer observes the `pharos-access-qa` realm and keeps committed exchange markers in Keycloak's private single-use store for the active token lifetime, capped at five minutes. The issuer log `io.llight.keycloak.qa.grant-audit` records committed issuance and the associated client-session count. When Keycloak reports a previously consumed code, the provider records the stock rejection and counts the online and offline client sessions after rollback. Access writes its protected session decisions to the Access service journal, and Proof writes its decisions to `/var/log/pharos/runtime.log`. Keycloak's `io.llight.keycloak.qa.grant-consumer` log records protected account, account-console, and admin-console responses, including denials where the request context does not have the realm loaded. These records use the same subject-specific audit digest and omit credentials and provider session identifiers. Check the stock `org.keycloak.events` error log alongside the custom emitter when diagnosing missing issuer decisions. The Proof collector reports ordinary issuance and protected-read coverage separately. It grades V10.4.2 using consumer decisions observed after the consumed-code decision on the verified runtime build and registered Proof plan.

The `pharos-access-qa` realm stores `CODE_TO_TOKEN` and `CODE_TO_TOKEN_ERROR` user events for 24 hours. Use the realm event configuration endpoint to verify the enabled event types and retention. Confirm persistence with a normal QA sign-in and read only the event types, timestamps, or redacted counts needed for the evidence record. Use the custom issuer and consumer audit digests for V10.4.2 correlation. [Keycloak 26.8.1 Admin REST API](https://www.keycloak.org/docs-api/26.8.1/rest-api/)

Run `python3 bin/pharos_qa_coordinator.py deploy-keycloak` on clean, pushed ops main to inspect the web0 issuer audit configuration. The plan checks the retained provider digest, discovery and realm event settings. It reports whether the event store contains an issuance or a rejection without exporting event details. Review the plan and pass its SHA-256 with `deploy-keycloak --apply PLAN_SHA256`. The coordinator guards the exact plan and verifies the settings again after applying any missing configuration. The audit operation uses the installed provider and leaves service installation and restarts outside this path.

For an issuer listener release, retain the exact installed archive and build with `--audit-listener --baseline-provider ARCHIVE --baseline-digest SHA256`. Confirm only the listener classes changed. Bind the candidate digest to QA inventory and run the isolated Keycloak acceptance test with `KEYCLOAK_DOCKER_TEST=1 KEYCLOAK_QA_PROVIDER=ARCHIVE`. Pass `--provider ARCHIVE --validation RECEIPT` to both coordinator commands. The JSON receipt requires status pass, scope issuer-audit-listener, source_revision, baseline_sha256 and provider_sha256. Review the baseline and replacement hashes before applying. The coordinator recreates only Keycloak and verifies readiness, the mounted digest and listener registration. A failed activation restores the retained provider. Recreating the container rotates its local logs.

The issuer listener reports stock exchange errors outside the bound observation as redacted diagnostics. Proof requires the registered subject, opaque report correlation and independently measured grant count for a retirement match. An empty issuer event window or a missing report correlation leaves that assertion open.

The same builder accepts `--development` to produce the guard used by the Pharos development Compose stack. That build requires fresh authentication for self-service password changes in the `pharos` realm, including realms imported before the guard was installed. Use the default build for the shared QA issuer.

The browser session-rotation setting is opt-in per realm. The provider supports explicit `prompt=login` on direct browser authorization requests. It starts an independent Keycloak authentication session and uses Keycloak's normal completion path, which retires the session identified by the current browser after successful reauthentication. Validate ordinary SSO, cancelled and failed sign-ins, and a second signed-in browser before enabling `pharos.browser-session-rotation.enabled`. Request objects and pushed authorization requests keep their stock path and require separate review.

When the running provider contains additional components, build from the retained exact provider archive using `--baseline-provider` and `--baseline-digest` with the running digest. The build updates the browser protocol factory and carries the remaining archive entries forward unchanged. Confirm the full provider is unchanged outside that factory and pass the isolated issuer gate before scheduling a shared issuer restart.


Prepare pharos_access_runtime_conf on the server before applying the role; its default is /etc/pharos-access/runtime.conf. This protected host file owns generic db_* selection, pinned field policy and separated encryption custody. The role checks it before promotion and grants the service read-only access. For a backend requiring environment credentials, set pharos_access_database_env_file to a separately prepared root-owned 0600 file under /etc/pharos-access, such as database.env. Systemd requires that file when configured. Database secrets stay on the server and remain separate from the five payment/provisioning environment values. Complete native retained-order adoption and the exact-target local gate before promotion.

The access DNS A record is managed by tf/main.tf in the existing Spaceship zone resource. Use a targeted saved plan and bin/check_keycloak_dns_plan.py with --name access --address 34.169.129.168. The guard permits only that single addition and preserves every existing record; never include unrelated server drift in the apply. Review and apply the exact accepted saved plan, then require a targeted no-change plan.

The approved QA binary, browser assets and exact-target gate are retained together under the local Pharos checkout at dist/keycloak-qa-approved. Its bin/pharos_access_service, web and deployment-gate.json paths are referenced by the private controller deployment input. This artifact archive supports the existing QA deployment; new source changes still require a fresh exact-target gate before promotion. Historical acceptance reports are retained under pharos/reports/keycloak-history. Retiring a development worktree does not redeploy the server.

Provide an owner-only ignored extra-vars JSON with pharos_access_binary, pharos_access_gate, pharos_access_web_root, pharos_access_settings, pharos_access_environment and pharos_access_realm_definition. The private environment keys are PHAROS_PROVISIONER_SECRET, PHAROS_ACCESS_AUTHORIZATION_SECRET, PHAROS_ACCESS_MANAGEMENT_SECRET, PHAROS_STRIPE_SECRET and PHAROS_STRIPE_WEBHOOK_SECRET. The role accepts test-mode Stripe keys only. Register the sandbox endpoint at https://access.llight.io/webhooks/stripe for Checkout completion/asynchronous results, charge refunds and dispute creation. Store its real signing secret privately. Enable the endpoint after HTTPS health passes, then verify genuine Stripe sandbox events against the deployed purchase state.

To enable Access administration, add the `administration` object to the private service settings with `state_dir` set to `/var/lib/pharos-access/administration`, the exact Keycloak administrator subjects, and `proof_secret_env` set to `PHAROS_PROOF_ACCESS_POLICY_SECRET`. Include the distinct secret in the private service environment and include `admin.html` and `admin.js` in the validated browser artifact hashes. Preserve the administration state with durable subscription state. Configure Proof’s `review_access_policy_origin` and `review_access_policy_secret_env` on the shared runtime after granting the required reviewer groups. The Proof runtime receives the same scoped secret through its protected environment.

Access resource endpoints require issuer-issued service tokens. The role reconciles `pharos-access-authorization`, `pharos-access-management`, and, when administration is enabled, `pharos-proof-policy`, using their existing separate protected secret selectors. Each client has a 60-second token lifetime, audience `pharos-access`, no browser or password grant, no refresh token, no default or optional scopes and no unrestricted role scope. A pre-existing unmarked client identity stops reconciliation; the role never adopts another client's authority. Reconciliation preserves service-account identity and skips unchanged policy. Promote these clients before the matching Access executable and shared Proof runtime in the coordinated batch; the prior static bearer contract is not a compatibility fallback. The provisioner's confidential credential authenticates introspection at the pinned issuer, while resource servers receive only the short token. Validate an ordinary authenticated Proof review decision and service authorization on the exact combined artifact before scheduling QA.

Use the realm import with exact HTTPS callback and logout URLs at access.llight.io, a separate provisioner secret and authenticated STARTTLS SMTP. The master administrator password remains in the existing Vault variable and is used only for realm provisioning. Stable generated QA application credentials are retained in dist/qa-access-private/deployment.json with owner-only permissions; preserve this file or move its values into operator-controlled Vault storage before replacing the workspace.

```sh
apb pharos_access.yml -l web0 -t pharos_access
apb pharos_access.yml -l web0 -t pharos_access -e @dist/qa-access-private/deployment.json -e pharos_access_apply=true
```

The service runs as pharos-access with a read-only system, private temporary directory, bounded memory/tasks and no capabilities. Private environment credentials are in /etc/pharos-access/service.env, host settings in /etc/pharos-access/service.json, and durable purchases in /var/lib/pharos-access/subscriptions.sqlite3. Releases live under /opt/pharos-access/releases with a current symlink. Promotion checks readiness twice and restores the previous binary link, unit and private configuration on failure when available. Service lifecycle uses systemctl start, stop or restart pharos-access.service; enablement persists reboots. Inspect safe diagnostics with journalctl -u pharos-access.service.

QA must verify real SMTP configuration, account provisioning, submission to the relay, durable delivery failure/retry handling, OIDC and policy behavior. An external Brevo rejection or bounce after submission is recorded separately and does not fail application QA when service behavior is correct. Successful SMTP submission does not claim delivery to the real inbox. Keep activation and signed login covered through a private capture realm when external delivery is unavailable; do not replace the real SMTP settings of the persistent QA realm merely to run automation. No live-money transaction is required for this sandbox deployment, and the deployment does not merge main.

Proof deployment enables the shared native Keycloak login against the central Pharos Access realm. It appends the exact Proof callback to the existing public client and preserves all existing callback URLs, realm users and credentials. Reviewers sign in with Keycloak and retain their own review signing keys; local folder and application URL setup does not require the operator token. Operator credentials remain restricted to user provisioning, runner service administration and server administration. The app deployment requires the existing protected Keycloak administrator variables to register its exact callback.

Proof requires the signed central client role `proof_reviewer`; a login for another Pharos application does not grant access. Set `pharos_app_deploy_proof_iam_reviewers` to exact existing usernames or email addresses, or `pharos_app_deploy_proof_iam_reviewer_groups` to exact existing group names. Deployment adds only that role, its client scope and its signed ID-token mapper. It does not grant the role to every realm user, recreate users, or change unrelated client roles. The native verifier reads only roles for its own configured client. Role changes take effect on the next central sign-in; Proof sessions recheck account/group admission through the bounded thirty-second cache.

Reviewer registration provisions the registered email through the central service client and adds the account to `proof_review`, which carries `proof_reviewer`. Operators use `proof_ops`, carrying `proof_operator`; QA binds the retained operator token to `devops@llight.io`. Operator tokens are never stored in Keycloak attributes or sent in email. The native runtime checks current account/group admission with a thirty-second maximum cache. Deployment preserves existing values in protected `/etc/pharos/proof-iam.env`, updates the provisioning credential, and supplies the Access policy credential when `review_access_policy_origin` and `review_access_policy_secret_env` are configured. The policy credential comes from the matching issuer and origin in `/etc/pharos-access/service.json` and the existing private Access environment; it is never generated or printed. Runtime systemd overrides load the protected environment file. Provisioning obtains fresh short-lived administration credentials for group, principal-mapping and operations steps without extending realm token lifetimes. Existing account passwords, users, callbacks and unrelated group memberships are preserved. A newly provisioned operations account completes verification/password setup through Keycloak's password-reset flow; deployment does not email the programmatic token.

Proof reviewer login uses OIDC. The identity provider sends account-setup invitations through its configured SMTP relay and returns to the exact Proof login route; deployment registers both that return URL and the existing callback without adding wildcard redirects. Reviewers enroll signing passkeys in Settings. Private keys stay in authenticators, and public credentials, revocation state and historical revisions use the configured database adapter. Recovery and revocation require recent provider authentication. Retained receipts and public-key snapshots remain verifiable after recovery; reviewer files do not grant login authority.

Proof deployment assigns the existing central basic client scope, including its signed auth_time ID-token mapper, to the Pharos client. A verified authentication timestamp is required for passkey enrollment, recovery and revocation; token issuance time is not a substitute. Account confirmation uses standard OIDC prompt=login and max_age=0. Missing or disabled timestamp mapping blocks activation rather than weakening recent-authentication checks. QA Proof credentials use its dedicated configured PostgreSQL database; existing Proof project files, reports, operator credentials and signing history remain outside the deployable app bundle.

### Proof sign-in presentation

Proof returns to the hosted password form after idle or manual sign-out. A fresh form clears any email supplied by the identity provider without modifying the browser password manager. A form left open for four minutes starts a new authorization when the reviewer returns or tries to use it, before any stale form can submit credentials. This does not extend the server authorization lifetime, and password reset and account-setup flows keep their own deadlines. Check the theme with `node bin/check_proof_login_theme.mjs` before rollout.

Proof account-setup invitations use a twenty-four-hour signed action link and retain email verification, profile completion and password setup. The pharos-proof email theme provides the Proof invitation subject and HTML/plain-text messages. Select it as the realm email theme and set the SMTP sender display name to Pharos Proof Reviewer access, retaining pharos_noreply@llight.io as the sender address. Email themes and SMTP sender names apply to every client in a realm. Confirm the intended branding for every service sharing that realm before selecting the theme; client login-theme selection does not isolate email branding. Existing invitation links retain their original expiry; issue a fresh invitation to use the updated lifetime.

Configure keycloak_realm_branding with realm, display_name, email_theme and sender_name. The selected email theme must be listed in keycloak_themes. The Keycloak role retains the prior branding in a root-only realm-branding-<realm>.before.json file, changes only presentation and SMTP sender display name, and reads the settings back. SMTP destination, sender address, TLS and masked credentials are preserved. The QA pharos-access-qa realm uses Proof branding for all its clients. Adding email files to its existing theme mount does not require a runtime rebuild or an identity-service restart.

### Separate Access into its own realm

1. Inventory Access clients, service accounts, groups, users and subscription records keyed by issuer and subject. Identify users shared with Proof and preserve their Proof accounts. Back up Keycloak and the Access database/configuration; record an explicit rollback point.
2. Create an Access-only realm, such as access-qa, with Access email/login branding, authenticated SMTP, password policies and required actions. Register exact Access callback/logout URLs and a separate least-privilege provisioner client; retain PKCE and the existing authentication requirements.
3. Transfer the required Access user identities, verified email/profile details, memberships and supported credentials through a protected migration. Record a verified old-to-new issuer/subject mapping. Preserve password hashes where supported; define recovery or re-enrollment for credentials that cannot transfer. Do not assume matching email addresses establish identity or that old sessions/invitation links work in the new realm.
4. Apply an idempotent, backed-up update through the generic database interface to Access subscription ownership and other live identity references using that mapping. Preserve billing/customer/order identifiers and immutable audit history. Reconcile counts and ownership before switching live traffic.
5. Update Access provisioning/deployment assertions, issuer, client/service credentials and protected service configuration together. Pause new Access account provisioning during the coordinated cutover, reconcile final changes, restart only Access and require users to sign in again. Keep Proof on its existing issuer with its users, passkeys and review ownership unchanged.
6. Run focused Access account setup, email delivery, login/logout, subscription visibility, authorization, Stripe sandbox webhook/fulfillment and restart checks. Confirm Proof login/signing still works and new Access accounts are created only in the Access realm. Restore the saved configuration and corresponding database state if acceptance fails.
7. After acceptance and the rollback window, disable obsolete Access callbacks, roles and provisioner authority in the shared realm. Remove only Access-exclusive identities after checking dependencies; retain shared Proof accounts, historical evidence and approved backups.

Enable pharos_auth_gateway_enabled for the Pharos HTTPS host and install the pharos theme through keycloak_themes. The Keycloak container mounts the selected theme directory read-only; adding the mount requires a controlled Keycloak service restart. Proof app deployment selects the client login theme without changing default scopes, realm identities or the canonical issuer.

The Proof sign-in gateway points the browser tab icon to the Proof app’s SVG. After reloading the gateway configuration, open `/proof/sign-in` and confirm that the favicon URL resolves to `/proof/static/icons/proof.svg`.

The Proof gateway returns failed browser sign-in and logout flows with HTTP 400 to /proof_spa/ for an explicit retry. Check that a missing or expired authentication session returns there and that a fresh sign-in form still loads.

The login footer links Add reviewers to /proof_spa/#operator. This page verifies the environment operator token before enabling invitation controls; its public navigation flag grants no authority and does not create a reviewer session.

The browser uses /proof_spa/sign-in and the restricted /proof_spa/identity realm gateway. Keycloak owns the email/password, reset and account-setup forms. Pharos receives only the authorization-code callback and verifies the unchanged provider identity through its existing private backchannel. Provider credentials never enter a Pharos handler. Administration and token endpoints are not exposed through the gateway. Provider cookies are scoped to the gateway; application cookies and bearer headers are excluded from provider requests. Authentication responses are not cached or access-logged.

Proof approval and save actions use #5AE058 when ready and grey when disabled or completed. The login submit and password-visibility icon controls share a 36-pixel width. Forgot Password remains directly beneath the password field at its left edge. The following row places Add reviewers at the left and the sign-in icon at the right, without a divider. Deploy the pharos login theme stylesheet and theme.properties together so the stylesheet version changes with its appearance. Theme deployment refreshes Keycloak and invalidates only its generated data/tmp/kc-gzip-cache directory so compressed and uncompressed theme responses remain synchronized; account and session data are preserved. See the [Keycloak theme-cache procedure](https://www.keycloak.org/ui-customization/themes).

Validate the app entry flow locally. Validate the rendered gateway with nginx -t on QA before reloading its existing Nginx, then run the focused browser login flow against QA. No local Nginx service is required. Check wrong-password feedback, reset navigation, return to the Project view and the visible Proof origin. If authentication fails, restore the prior vhost and client theme selection while preserving users, sessions, credentials and database volumes. Account setup must complete before a reviewer can use a password; an enabled account with required UPDATE_PASSWORD and no password credential cannot sign in with an arbitrary password.

### Browser session lifetime

Proof uses the app’s whole-minute `idle_timeout` for issuance and renewal. The default is fifteen minutes, and Proof enforces a one-hour absolute limit from sign-in. Only genuine browser input renews the local session. Background polling, test progress and reading status leave it unchanged. Keycloak authenticates sign-in. Proof separately checks current account and reviewer eligibility. Expiry of the issuer browser session does not terminate Proof access. Passkey enrollment, recovery and revocation require authentication within the preceding five minutes.

The shared QA realm uses its one-hour maximum as its SSO idle limit. Keycloak uses a default when the realm idle value is zero. Equal limits prevent an earlier inactivity cutoff. Applications enforce their own inactivity windows. To inspect this policy, run `ansible-playbook keycloak_issuer_policy.yml -l web0 -e keycloak_qa_idle_at_maximum=true`. The plan reports both realm limits. This change affects all clients inheriting `pharos-access-qa`, including subscriptions. To apply the reviewed one-hour limit, add `-e keycloak_issuer_policy_apply=true -e keycloak_qa_idle_approved_minutes=60`. The play requires the reviewed maximum, updates only the shared idle limit and verifies the token and authorization-code lifetimes.

Verify a fresh login using `python3 tests/smoke/live_site_smoke.py proof-qa-session <registered-runner-state>` from the Pharos checkout. Compare the fresh deadline in the smoke report with the installed app policy.

### Connect Pharos Observe to the ops inventory

The Observe collector reads Ansible inventory and publishes topology and observations to a loopback Observe instance. Open **Data sources** in Observe for the collector command. For interactive setup, use `--configure` with a destination profile. It previews the hosts and checks the Observe connection, SSH access, and optional DNS credentials. It saves the profile and starts recurring collection after confirmation. Use `--preflight` to run the same checks without importing or collecting. Paths in the profile are relative to the selected checkout unless absolute or prefixed with `~`. Use the app's private operator access file.

```sh
python3 bin/observe_sync.py --configure ./observe.local.json \
  --url http://localhost:8789/observe/ --credentials-file /path/to/operator-access.txt
```

Reuse a saved profile with `--profile ./observe.local.json --interval 300`. Use `--ops-dir` to discover a different checkout. Select an inventory with `--inventory` and `--host-group` when discovery finds several choices. `--ssh-user` and `--ssh-identity` override inventory SSH settings when needed. The collector uses the configured SSH host trust and reports a host key error separately from account or network errors.

QA serves Observe at `https://pharos.llight.io/observe/` through the shared Pharos service. Run the QA collector with `--url https://pharos.llight.io/observe/ --trusted-https-origin https://pharos.llight.io` and the private QA operator credential file. The collector verifies TLS and retains the configured origin for sign-in and collection. The Logical Light site serves its screenshot preview at `https://llight.io/observe/`.

Ansible inventory works by itself. For multiple networks or to show provider instance names, pass `--topology /path/to/topology.json` or declare an `observe_networks` Terraform output with the same array. Each network has a provider key, a name, and a map of Ansible host aliases to instance names. Assign each selected host to one primary network. An empty instance name uses the inventory alias. The provider key can identify any cloud or virtual network stack.

```json
[
  {"provider": "aws", "name": "application-vpc", "hosts": {"api0": "api-production"}},
  {"provider": "azure", "name": "worker-vnet", "hosts": {"worker0": "worker-production"}},
  {"provider": "incus", "name": "lab-bridge", "hosts": {"lab0": "lab-instance"}}
]
```

Keep credential values in their original files. Set `--dns-domain` and `--spaceship-credentials` only when enabling DNS and mail checks. **Data sources** shows results for inventory, host metrics, logs, DNS, and independently scheduled services, along with the last success and next poll.

Observe uses the configured Nginx HTTPS host and path as its default website target. To choose other targets, pass `--https-site URL` once per site during setup. Use `--https-only` for website monitoring without SSH inventory. A profile can set `https_sites` to an array of objects with `url`, `interval` seconds (default 30), `timeout` seconds (default 10), and an optional `ca_file` for private PKI. Use `--https-ca-file` for a shared local CA certificate. Use a path that returns HTTP 2xx after any same-origin HTTPS redirects. `https_sites: []` disables site checks for that collector. Open **Alerts** to change thresholds, required consecutive checks, or whether a rule is enabled.

The recurring setup defaults to a five-minute refresh. Set `service_intervals_seconds` in the profile to give individual services their own schedule. Keys are inventory host names, with systemd units such as `nginx.service` and configured Docker names such as `container:pharos-postgresql-database-1` inside each host. Set intervals as whole seconds from 15 to 86400 for up to 16 independent services. The default profile samples Nginx and Pharos on `web0` every 15 seconds. Restart the collector after editing the profile. A command with `--profile` and without `--interval` collects one complete snapshot.

The selected SSH account needs read access to Linux host counters and the configured unit journals. The client uses the existing pinned SSH host key. It reads kernel counters, systemd status and selected lifecycle journal messages. The Terraform view uses resource names, network interfaces, subnet and address relationships, firewall applicability and configured DNS expectations.

Observe log ingestion retains a producer's request_id, correlation_id or trace_id as correlation_id alongside its message. JSON and key-value records use the same bounded identifier rule, with at most 64 ASCII letters, digits, periods, underscores, colons or hyphens. Conflicting, missing or malformed identities remain uncorrelated; the collector never manufactures a match. Deploy the additive Observe log-correlation migration and matching app before publishing collector batches with this field. Existing rows and clients without an identity remain valid.

VMs matched by public IP to a Compute Engine interface in Terraform state display the GCP instance name followed by the Ansible inventory hostname in parentheses. Apply polling and logging profile settings using the inventory hostname.

In Observe, **GCP** contains the VPC. Under the VPC, **VPC Networking** groups the Firewall, subnets, reserved addresses, and SSH inventory, and **VM** groups monitored hosts. Each host lists Docker containers and systemd units separately. **Firewall** shows each named GCP rule separately, including the action, protocol and port clauses, source or destination ranges, direction, priority, and target selectors.

Set `gcp_credentials` in the collector profile or pass `--gcp-credentials` to enable live GCP reads with an existing private service account JSON file and the local OpenSSL command. The collector also accepts the service account path in `GOOGLE_APPLICATION_CREDENTIALS`. The account needs `compute.networks.getEffectiveFirewalls` and, for VM interfaces matched through Terraform, `compute.instances.getEffectiveFirewalls`. For a provider-neutral topology export with a GCP VPC and no Terraform state, supply `gcp_project` or `--gcp-project`. Without GCP credentials, the collector can display firewall rules from saved Terraform state. **Data sources** reports the result of each poll and the previous successful snapshot stays visible if a live poll fails.

**Installed SSH keys** lists distinct keys from the collector account’s readable `~/.ssh/authorized_keys` on each monitored host. The host uses OpenSSH fingerprints to collapse repeated entries for the same key and to match successful public-key authentications using the latest 2,500 records from its readable SSH journal over the past 30 days. Creation dates come from provisioning records in a private `~/.ssh/observe_key_creation_dates.json` file owned by that account. Store a JSON object keyed by OpenSSH SHA256 fingerprint, with each value set to the key’s generation date in UTC (YYYY-MM-DD). Use file mode `0600`. Collection sends only the key algorithm and dates from the host. A dash indicates that the corresponding record was unavailable.

Set `observe_region` on an inventory host or map the inventory hostname to its region in the profile’s `host_regions` object. For GCP instances matched to Terraform state, Observe can derive the region from the instance zone automatically.

A credential with `dnsrecords:read` lets the collector read the Spaceship zone. DNS appears alongside the Terraform network. Open a server and follow its related DNS links, or open a DNS name and follow the link back to the server. The Mail DNS panel reports MX routing and the presence of SPF, DKIM and DMARC records. Use a mail delivery check separately to verify actual delivery. [Spaceship API reference](https://docs.spaceship.dev/#tag/DNS-records)

The collector inventories running and failed systemd units and reads Docker container state, health checks and resource stats through the existing SSH account. The configured container names keep important services visible during outages. The profile links `keycloak` to its application readiness check and tracks Pharos PostgreSQL and Keycloak PostgreSQL separately through their respective connection readiness checks. Docker access uses non-interactive read commands. Service panels show the source of each status and metrics the service reports. The Nginx monitor checks its HTTP and certificate-validated HTTPS redirects directly on the edge listeners. The Pharos monitor checks health and readiness on the runtime Unix socket as the Pharos service account. Both use their own systemd CPU and memory counters. Their panels and dashboard cards show the measured response timings.

A failed poll records an unknown status on the affected source with the poll time. Source records are updated by stable identity so refreshes preserve earlier observations. In Observe, open a server and select **Dashboards** to create a personal view. Open a saved dashboard and select **Edit dashboard** to rename it or add and remove that server's service cards.

The host collection cycle discovers readable log files under `/var/log`. It collects the standard directory, exact file, or `<service>.log` for each systemd service. Services without a standard file use their exact unit’s application journal. The collector reads stdout and stderr with `docker logs` for each discovered container. **Data sources** reports inaccessible journal and Docker sources. The collector uses the existing SSH account and needs read access to the selected files, journal, and Docker streams. In a service's **Logs** view, **Browse host logs** lists files you can attach when the service logs elsewhere. Add absolute directories to the profile's optional `log_roots` map by inventory host to include other log directories. Files must be regular and readable. Collection uses bounded recent reads, and replayed entries retain their original record.

Nginx sampling includes a trailing-minute request count from readable, timestamped access logs in `/var/log/nginx`. The collector sends only the count for this metric. A container profile with `freshclam_log: true` adds the ClamAV audit log to the container’s **Logs** view under **FreshClam**. The scanner’s FreshClam configuration checks signatures 12 times a day.

## Consolidated Proof QA deployments

### TLS 1.3 issuer and proxy transport

Use `pharos_qa_coordinator.py deploy-keycloak --transport --provider <validated-jar> --validation <issuer-transport.json>` to plan the existing QA issuer transport update, then repeat it with `--apply <printed-plan-sha256>`. The report binds the committed Ops revision, candidate and baseline provider checksums, actual TLS 1.3 database sessions, TLS 1.2 and plaintext refusal, authenticated login and HTTPS readiness. The archive boundary permits only the standalone readiness class to change; authentication and audit entries remain identical. The plan binds the retained Compose, private environment, provider and current proxy configuration. It preserves database volumes, maintenance credentials, application data and unrelated settings.

This operation admits TLS 1.3 on the existing managed proxy sites before restarting the issuer, creates RSA 4096 database certificate material only when absent, enables TLS-only PostgreSQL admission and requires `sslmode=verify-full` with the mounted issuer CA. It retains the existing database username, password, object ownership and data while recreating only the database transport and Keycloak. Management readiness and Prometheus login counters use verified HTTPS over TLS 1.3. Missing certificate or readiness-provider inputs stop the operation before service changes. A rejected transition restores retained configuration and provider bytes before restarting the previous services.

For the matched native rollout, set `pharos_qa_tls13=true`, `pharos_qa_access_tls13=true` and `pharos_qa_access_binary` in the normal coordinated runtime variables. The report also requires the actual trusted and untrusted upstream proxy observations, the exact Linux Access binary and authenticated Proof callback, and Access TLS 1.3 readiness with TLS 1.2 and plaintext refusal. The issuer transport operation must already be recorded as verified. Runtime promotion retains installed app bundles. It stages Access certificate material privately, preserves its exact configuration and proxy recovery copies, activates its TLS listener, then reloads the matching verified HTTPS upstream. Recovery restores the previous Access configuration, proxy and binary together. Renewal stages the existing certificate and key, restarts the native listener, checks verified TLS 1.3 readiness and restores the retained pair on failure.

For a runtime-only rollback that did not change the native hostname or storage settings, use the existing `recover-runtime` command with a private manifest containing `preserve_configuration: true` and an empty `configurations` list. It restores the retained runtime and matched Access recovery inputs without restoring obsolete hostname files or forcing the native proxy back to plaintext. The ordinary three-backup recovery mode remains available for an actual hostname cutover.

The local Docker profile is `containers/nginx-local/compose.yml`. Its image installs the explicitly authorized Nginx and Ansible tools locally from signed Ubuntu packages, bootstrapping verified HTTPS with the public CA bundle in the cached local toolchain image. The local Ansible connection profile reads no QA SSH or Vault credentials. The container mounts only the named public Ops roles, playbook and driver, plus a dedicated result directory. Configuration, certificate, authority, trust, cache and log volumes survive container recreation. Do not remove them with a volume-deleting cleanup.

Set `PHAROS_OPS_ROOT` to this checkout, `PHAROS_OPS_REVISION` to its committed revision and `PHAROS_NGINX_LOCAL_RESULTS` to the retained local report directory. Build the local image with `docker compose -f containers/nginx-local/compose.yml build --pull=false nginx`. Run its single proxy guard with `docker compose -f containers/nginx-local/compose.yml run --rm --no-deps nginx python3 tests/check_proxy_tls13.py --output /results/local-results.json`. The gate creates its own RSA 4096 certificate inputs, runs the plan-only local play and its authorized apply, then observes trusted TLS 1.3, an untrusted upstream certificate, TLS 1.2 refusal and plaintext refusal together as one case.

Both the local container and coordinated QA Access deployment invoke `roles/pharos_access/tasks/render_site.yml` and its existing template. The gate never rewrites proxy protocols, verification, server names, paths, ports or trust directives. It changes only its owned backend certificate to observe rejection. Local certificate material is installed at the same paths and into the standard trust store. On normal container startup, the same Ansible play reapplies the mounted source before Nginx starts, preventing stale retained configuration. `docker compose -f containers/nginx-local/compose.yml up -d nginx` can recreate the retained local listener after provisioning; its existing Access backend must be available on loopback port 7624 in that network namespace. The gate's temporary backend is stopped after validation. Gate runs publish no host ports; the optional ordinary listener binds only localhost ports 18444 and 18088.

Application HTTP listeners reject ordinary plaintext traffic; dedicated ACME challenge locations remain available for certificate renewal.

Collector promotion now imports the freshly frozen assessment engine before publishing its release pointer. After a failed reload, `recover-collectors --runner-state <state> --reason <reason>` restores only the last checksum-verified frozen collector receipt, preserving enrollment, signing keys and app/runtime artifacts. Restart the existing enrolled runner with its saved configuration after recovery.


When the owner replaces the supplied ASVS test set, collector delivery verifies that each deleted `tests/check/ASVSL2/test_asvs_*.py` path is absent from the frozen toolkit. It records those retired input paths without reading deleted Git blobs. A retained file, dangling symlink or legacy unfrozen delivery stops the handoff. This retires assessment inputs only; it does not delete app/runtime files or alter signed results.

For the existing QA issuer, `pharos_qa_coordinator.py deploy-keycloak --issuer-policy V10.4.8` plans only absolute offline-session enforcement, preserving its existing positive lifetime. The same option accepts `V10.6.1` for the already-declared response-type profile and binding, or `V10.7.1` for the registered Pharos client consent flag. Apply the printed SHA-256 with the same control and `--apply <sha256>`. Each operation checks the unchanged installed provider, rejects a stale plan, writes only that control's policy and reads it back. These modes do not run issuer audit remediation or replace/restart services; provider, signing and service-client modes cannot be combined with them.

For Python collector changes and their browser assessment helpers under `tests/check/*.mjs` that do not alter a server runtime or app artifact, use the same `submit` and `consolidate` queue, then run `python3 bin/pharos_qa_coordinator.py deploy-collectors --batch <id> --runner-repo <enrolled-toolkit-checkout> --runner-state <private-runner-state> --validation <collector-validation.json>`. The local validation report must have `status: pass` and `source_revision` equal to the exact consolidated revision; the coordinator retains its checksum with the release. When the owner explicitly directs omission of validation, use `--owner-no-validation-reason <explicit-owner-instruction>` instead of `--validation`. Snapshot-aware releases materialize the consolidated Git revision under the enrolled runner state and check those retained collector bytes, preserving unfinished edits in the enrollment checkout. Legacy releases check the enrolled checkout. The command waits for the runner's loaded-code acknowledgement before recording deployment. Every Retest batch pins its retained collector release across all groups; later releases apply to new batches. Shared JSON catalogues bind only the changed declarative owners, so unrelated pending catalogue work is preserved. Retired Rust assessment source under `tests/` may be deleted by this release path; additions or modifications to Rust source remain outside it. The runner acknowledges the retired paths as absent in its retained toolkit. New runtime/app changes cannot use this path. A collector follow-up may include unchanged Rust source bytes from the most recent successful coordinated runtime deployment; the coordinator requires that deployed revision as an ancestor and compares each retained Rust source blob exactly. A collector follow-up after a successful Proof app deployment may also retain exact matching apps/proof_spa source blobs from that deployed revision, including paths already retired by its archive. The coordinator requires deployed ancestry and records those paths in coordinated_app; any newer app source change still requires the app deployment lane. This does not promote or replace runtime/app artifacts and does not exempt any newer runtime change. The runtime package registration, apps, selections, scopes and signed evidence stay intact. `status` reports `deployed_collectors` separately from the server runtime/app revision. Active-assessment holds and the shared integration lock apply to both release paths. The owner instruction records omitted tests as not run.

A collector follow-up can retain the deployed runtime source for the embedded idle-session asset, the two Oxiwhisper attention modules, and the build and check entrypoints. The coordinator compares each regular file against the latest verified runtime revision and records matching paths in `coordinated_runtime`. A changed or missing input blocks the handoff.

The same exact-source check covers `scripts/ops/retain_proof_history.py` after its owning runtime revision has been deployed. Collector delivery does not execute that recovery helper or change project history; a newer or missing helper still requires its owning deployment lane.

Set `pharos_app_deploy_idle_timeout_minutes=30` on a coordinated Proof app deployment to write `idle_timeout=30` into its staged `app.conf`, including when operator configuration is preserved. The option accepts whole minutes from 1 through 60 and is limited to `proof_spa`; it leaves other operator settings intact. The runtime must support this app configuration key. Browser sessions retain their original one-hour overall limit, and expired sessions cannot be revived by activity.

The collector source-review surface includes `scripts/setup_observe.py` so the Python process-boundary collector can bind its reviewed installer source. This does not install Observe, invoke the setup helper, or permit other operational scripts through the collector lane. Proof JavaScript changes still require a validated app deployment before a collector follow-up can retain their exact source bytes.

Collector delivery resolves the latest successful app and runtime deployments independently from their checksum-verified frozen coordinator records. App promotion does not replace runtime authority, and runtime promotion does not replace app authority. A toolkit can retain exact app source inputs from the native source baseline for collection and declarative JSON test inputs. The collector receipt records these source inputs separately from app artifact deployment. New app or runtime behavior still requires its owning deployment lane.

Protect an active QA assessment with `python3 bin/pharos_qa_coordinator.py hold --reason "QA assessment is running"`. `status` includes the shared hold. Submissions and integration remain available, but both `deploy` and the role lease guard reject app and runtime promotion while the hold is active. The hold changes controller metadata only; it does not contact the QA machine, stop tests or restart services. After observing that the protected run has finished, or receiving the owner's cancellation of the hold, use `release-hold --reason` to record that observation or instruction. Do not release a hold because time has elapsed, a build completed or a deployment is waiting. A hold cannot be introduced halfway through an active rollout; its deployment owner must first stop that rollout safely.

The shared QA coordinator accepts committed fixes from multiple checkouts and deploys a locally validated integration batch to web0. Its queue, active lease and last deployed source revision live in the ops Git common directory under qa-coordinator, shared across ops worktrees. Only one consolidation or deployment can run at a time; fix submissions remain available during deployment.

1. Each fix submits its commit with python3 bin/pharos_qa_coordinator.py submit --repo <pharos-checkout> --revision <commit>.
2. On a clean, dedicated Pharos integration branch, run python3 bin/pharos_qa_coordinator.py consolidate --repo <integration-checkout>. This fetches main and merges all queued commits and the previously deployed revision. A conflict retains the queue and prevents deployment. Resolve the conflict in the integration checkout, commit, and consolidate again.
3. Build and validate the consolidated revision using the local deployment-shaped artifact gate. For Proof app bundles, run proof-numeric-ordering with PHAROS_PROOF_APP_ROOT pointing to the staged artifact. Keep runtime data outside app bundles. Record status as pass, source_revision as the exact integration commit, and archive_sha256 for app archives or package_sha256 for runtime packages in the validation JSON.
4. Run python3 bin/pharos_qa_coordinator.py deploy --batch <id> --kind app --vars <deployment-vars.json> --validation <validation.json>. Use kind runtime for a validated runtime package. The app variables must select a prepared proof_spa archive through pharos_app_deploy_archive_path; runtime variables must name pharos_deploy_package_src. Both use the existing deploy.yml roles and their service health gates. Runtime batches preserve installed app bundles.
5. Inspect python3 bin/pharos_qa_coordinator.py status for pending commits and the last deployed batch. Commits submitted after a batch was consolidated remain queued. Consolidate and validate the next batch before deploying it.

For the native login deadline migration on web0, use one coordinated app batch per installed app. The eligible apps are Architect, Commerce, Dynamic, Menu, Todo List and UCAL. Validate the prepared archive against the existing database and current runtime, including authenticated access after the upgrade. The report must include the app ID, runtime revision, migration ID and checksum in `app_id`, `runtime_revision`, `migration` and `migration_checksum`. Set `pharos_app_deploy_preserve_operator_config=true` and `pharos_app_deploy_bundle_models=false`. The coordinator verifies the final `pharos_session_deadline_v2` migration against the frozen archive and requires a passing local validation. Verify the installed migration and sign-in before promoting the next archive.

To activate a dedicated UCAL queue on web0, deploy the runtime with account-scoped claims first. In the coordinated UCAL app batch, set `pharos_app_deploy_ucal_queue_actor_id` to the positive account ID read from the operator's authenticated profile. The role requires preserved configuration and rejects an existing worker setting. It stages `queue_actor_id` before `queue_enabled=1`. Verify the registration job reached succeeded under that account before registering the job for V1.4.2. Subsequent preserved refreshes retain both settings.

Collector releases bind Proof app source to the latest successful `proof_spa` archive specifically. A later Observe or native-login app promotion does not establish Proof app source custody.

Before the hostname cutover, the exact native artifact must complete a local RSA 4096 callback and return its normal login redirect using the real QA issuer metadata and keys. The passing report includes `issuer_compatibility`; the coordinator compares its public-key fingerprint against the current issuer before applying DNS or runtime changes. Missing or changed issuer evidence rejects promotion.

Use `pharos_qa_coordinator.py deploy-keycloak --rsa4096-signing` to plan the RSA 4096 RS256 signing prerequisite in the existing `pharos-access-qa` realm. Apply the printed SHA-256 with the same option and `--apply <sha256>`. The plan binds the current key-provider metadata and the owned `pharos-rsa-signing-4096` profile; apply verifies the actual active public key. This operation retains existing providers and uses the existing key writer without invoking the full issuer cryptography or audit workflow. Both newly declared signing and encryption profiles now request RSA 4096.

If a hostname/runtime promotion breaks sign-in, stop forward work and use `pharos_qa_coordinator.py recover-runtime --batch <retained-successful-runtime> --vars <private-backup-manifest>`. Recovery verifies the prior passing package checksum and the three pre-cutover configuration backup checksums, retains installed app data, restores the private HTTP socket routes, and requires an ordinary Proof provider-login redirect. DNS records and issued certificates remain available for the corrected rollout. New issuer keys for that rollout use RSA 4096. If installation finished before recovery was interrupted, pass `--resume`; the coordinator checks the installed binary against the prior validation receipt before activation. Restored host configs are root-owned, readable only by the Pharos service group, and mode 0640.

The cutover waits for verified native TLS health after restarting the listener, with bounded connection and total request timeouts. It retries startup for at most twelve attempts before restoring the retained configuration and routes. Legacy app redirects disable access logging so authorization-return query parameters do not enter redirect logs.

The hostname cutover selects only regular app configuration files from the listener configuration. QA explicitly admits `/etc/pharos` and the existing `/var/lib/pharos/qa-cutover-122027ae/operator` directory; other directories and aliased files remain rejected. This retains the current UCAL and Beacon Beats overlays without moving credentials.

Before runtime installation, the app log policy redirects only the retained QA cutover access-log paths and the existing Observe QA log writer into `/var/log/pharos/<app>.log`. Existing records remain at their original paths; configuration backups preserve recovery inputs. Other unconfined paths still stop deployment.

The runtime preflight may require the already-declared Observe `observe_log_correlation` app migration. Promote only that prepared `pharos_observe` archive first through the app lane, with preserved operator configuration and model bundling disabled. Its passing local report must bind `app_id`, the currently installed `runtime_revision`, `migration: observe_log_correlation` and `migration_checksum`, as well as the normal source revision and archive checksum. The coordinator verifies that this migration adds exactly the nullable, 64-character `observe_log.correlation_id` field. Validate ordinary Observe sign-in and migration verification using the retained installed Linux runtime before applying it. This prerequisite does not authorize another schema change, log receiver or infrastructure scope. Resubmit the runtime revision and consolidate the next batch after the additive app deployment succeeds.

Prepared app promotions receive their archive basename, batch stamp and source revision directly from the frozen coordinator artifact. The role checks that same basename on the target; caller defaults must not derive a different remote filename from a separately supplied stamp. Preserved refreshes restore the installed regular `app.conf` even when the archive intentionally omits it, then refresh staged configuration metadata before migration checks. A missing or aliased existing operator configuration stops the refresh.

The coordinator freezes the exact artifact, verifies its checksum and validated source revision, rejects checkouts missing main or a previously deployed revision, and holds its lease throughout the rollout. The web0 Proof app and runtime deployment roles reject direct invocations without that lease. A deployment failure retains pending commits and marks the batch failed; inspect the existing rollout recovery evidence before consolidating and validating a replacement batch. Do not bypass the guard through direct file promotion. Coordinator records contain local paths and checksums; deployment variables remain private inside the Git common directory and must not be published.

For every runtime batch, the coordinator freezes the committed app manifests and database declarations. Under the web0 deployment lock, the runtime role checks the staged package and declaration hashes, then runs the candidate binary with `migrate verify` against each installed database app. It uses each installed `app.conf`, the shared runtime configuration and the protected QA PostgreSQL environment file. It checks both the installed contract and the candidate compiler output, including migration IDs and checksums. The preflight runs before service changes, including when the owner waives local validation.

If the preflight reports a missing or changed migration, prepare a compatible app migration through the coordinated app lane before retrying the runtime. For a database verification error, check connectivity, credential references and the installed migration ledger. The preflight applies no migrations. Resolve the failure and consolidate a new runtime batch with the retained queue.

A consolidated batch reserves the integration lane throughout building and local validation, so another chat cannot mutate that checkout or start a competing batch while it is being tested. If preparation needs source changes, its owner runs abandon --batch <id> --reason <explanation>, commits the correction, and consolidates again. Abandoning preserves queued fixes and never changes QA. Do not abandon another active chat’s preparation. The chat holding the lane drains later submissions in subsequent validated batches; submitting chats wait until their own commit is in the deployed revision rather than finishing at queue submission.


A consolidated batch retains the main revision accepted at consolidation. Its checkout, recorded source revision, artifact identity and previously deployed ancestry remain fixed through build and deployment. A later forward commit on main is retained in the shared queue for the next batch; it does not invalidate an already built batch. A rewritten main history or a changed integration checkout still blocks promotion. Legacy candidates without a recorded main anchor retain the strict latest-main check and must be consolidated again.

## Local dependency installation

Register a local Proof runner's existing runtime input file with `python3 bin/pharos_qa_coordinator.py bind-runner-inputs --runner-state <private-runner-state> --batch <successful-runtime-batch>`. The coordinator retains the original native manifest and executable with that batch's package and updates registered runners after subsequent runtime deployments. App-only deployments preserve the runtime binding. Builds outside the integration checkout can supply `pharos_deploy_native_artifact_root` as the checkout containing `dist/native/linux-x86_64-gnu`. This registration selects build inputs; each assessment still collects and verifies its own current deployment observations.

Before invoking playbooks, run ansible-galaxy collection install -r requirements.yml from the ops directory. The manifest pins collections and their transitive dependencies; playbook execution does not install missing collections. Install Terraform providers with terraform -chdir=tf init -backend=false using the tracked tf/.terraform.lock.hcl. Retain the pinned versions and official package checksums when adding workstation platforms. Dependency installation and terraform validate do not apply infrastructure changes. See SETUP_GUIDE.md for local validation prerequisites.

## Proof checks against QA

web0 belongs to the qa_web inventory group and is named as QA throughout operations. For Proof Live Site assessments it is the live production-equivalent target: apply production requirements, applicability rules, case coverage, pass/fail/blocked criteria and fresh evidence collection in full. Its QA designation alone never justifies relaxing a requirement, skipping a check or marking it N/A. Production-level authorization and local validation requirements remain in force.
## Owner-requested QA deployment without validation

When the owner explicitly requests a web0 QA deployment without tests or validation, the shared coordinator accepts `deploy --owner-no-validation-reason <owner instruction>`. Supply the normal exact-artifact report with `status: not-run`, `authority: explicit-owner-request`, the consolidated `source_revision` and the archive or package checksum. The coordinator retains that report and the owner instruction with the batch. Do not represent omitted validation as a passing result. Queue consolidation, source ancestry, artifact freezing, deployment locking and rollback remain active. This option applies only to the coordinator's web0 QA rollout and does not authorize production deployment.


The issuer policy stages 4096-bit signing and request-encryption providers before disabling superseded generated RSA providers. It retains the old component material while removing it from active verification and decryption. Coordinate this change before the native relying-party minimum is raised. Existing grants signed or encrypted by a disabled provider can require fresh authentication; complete the batch login checks for every affected app before promotion. The role first requires both replacement public profiles to be present and rejects ambiguous component ownership.

Keycloak database TCP traffic requires TLS with hostname and CA verification. The database server certificate names the private Compose service database. A dedicated P-256 CA remains root-only outside the mounted server directory; Keycloak receives only the public CA certificate. PostgreSQL rejects plaintext TCP authentication. Preserve both retained certificate/key pairs, renew them before the role's 30-day expiry boundary, and run the coordinated issuer health and login checks before promotion. Existing database volumes and credentials remain in place.

Keycloak connects as `keycloak_app`, with login and ownership of the issuer database and its application relations, without superuser, role creation, database creation, replication or row-security bypass privileges. Its independent 256-bit application password is retained in the private service credentials file. The original `keycloak` maintenance identity and password remain operator-owned and are not supplied to the application container. Local maintenance uses peer mappings restricted to the database container's root and postgres operating-system users; TCP admission allows only the TLS-protected application identity and database. Provisioning uses the retained maintenance identity to transfer only the selected issuer database, its public schema and its application relations, under one bounded transaction. It verifies the restricted credential over TLS before starting Keycloak. It does not create a new privileged login, transfer other databases or change existing maintenance passwords. Preserve the full credentials file during recovery; do not regenerate an application password against an existing application role. The password-storage maintenance helper inventories both retained identities and uses their separate admission paths.

The Pharos proxy uses verified HTTPS for both TCP and Unix native upstreams. Install the validated TLS-capable runtime together with this proxy configuration. The native listener reads its paired certificate and private key from the host configuration; the key copy is root-owned and readable only by the pharos service group. Its certificate uses the canonical Pharos DNS name, independently of the socket transport. A missing pair or unsafe key permissions prevent listener startup. Coordinate renewal of the listener copy with the existing public certificate and verify the native HTTPS health endpoint before proxy promotion.

The Proof hostname runtime requires its matching Access service credential protocol. Run `deploy-keycloak --service-clients` to plan only the three owned Access service clients, then pass the printed plan hash with `--apply`. This reconciles the existing protected service credentials, the pharos-access resource audience, the existing pharos-provisioner introspection recipient and a maximum 60-second bearer lifetime. Separate audience mappers preserve both recipients; audience checking remains enabled. The apply step requires fresh authenticated introspection to report each grant active with its exact issuer, service purpose and bounded expiry. It does not invoke issuer audit, provider replacement, realm crypto or account changes.

For the runtime batch, set `pharos_qa_access_binary` to the exact locally validated Linux companion. The runtime validation report includes `access_prerequisite` with its source revision, target, checksum, passing Proof callback and authenticated read, and the incumbent Access checksum. The coordinator freezes both artifacts under one lease. Access is staged before services stop and activated immediately before its native consumer restarts. Existing Access configuration, web assets, storage and credentials remain in place. Runtime recovery restores the exact retained Access binary as well as the retained Pharos package and hostname configuration. The coordinator records the rollback identity before rollout so recovery also covers failure after Access activation but before batch completion. A missing coordinated client receipt or mismatched binary blocks promotion.

The shared rollout readiness check reads the installed listener configuration and selects plaintext or verified TLS for that listener. TLS probes use the configured Pharos certificate hostname over the private Unix socket. It never disables certificate verification or assumes that a retained TLS file enables TLS after configuration recovery.

When a runtime batch includes the matching Access companion, the coordinator also refreshes existing `asvs-qa-access-test-inputs.json` registrations. It retains the exact Linux executable by checksum inside the Pharos repository, preserves the selected project, target and pinned local execution image, and records the source revision from the deployment gate. `bind-runner-inputs` performs the same refresh for an already deployed batch and refuses a companion that is no longer current. Original registrations remain with the runtime batch for companion recovery. No new project or credential selection is created.

A collector follow-up may retain the exact deployed source blobs for Cargo manifests, runtime configuration templates, the shared interaction asset, the two local Keycloak realm/client definitions and the four controlled OAuth signing inputs. The three retained encrypted-storage repository test sources remain source inputs only, never collector executables or Retest compilation prerequisites. Every admitted path must equal the latest runtime revision byte for byte; changed inputs require their owning release path. This does not permit arbitrary source files or Rust assessment execution.

Collector follow-up releases admit native crate Cargo manifests only when their exact tracked bytes already match the coordinated deployed runtime.
