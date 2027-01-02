# Ops Features

Runtime-only recovery can retain the current native TLS and hostname settings while restoring the known-good package and its Access companion.

The QA issuer and application proxy enforce TLS 1.3, verified upstream certificates and plaintext rejection. The coordinated issuer transport mode preserves installed authentication and audit components while adding HTTPS readiness. Access listener certificate custody and renewal are deployed with its matched runtime companion.

Compact index of the playbooks, roles, and tags in `ops/`.

The scoped QA OIDC response-policy provider keeps discovery response types aligned with an enabled realm-wide policy. Its archive gate preserves the installed issuer audit components and restricts replacement to the protocol factory and its response-policy and discovery registrations.

The QA coordinator can plan and apply one failed issuer policy at a time with `deploy-keycloak --issuer-policy`: absolute offline-session enforcement (V10.4.8), the existing response-type policy (V10.6.1), or registered-client consent (V10.7.1). These scoped operations retain the current provider and service and verify the persisted setting.

The shared Proof QA coordinator also releases committed Python collector inputs to the enrolled local runner through the common integration lane. Collector-only releases retain the server package and app bundles and record the loaded collector revision separately. See the consolidated deployment workflow in [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md).

Use this as the quick command map. The **Complete Tag Index** and **Role Notes** sections below are the authoritative inventory checked by `ops/bin/check_features_sync.py`.

`inventory/logicallight` is configured in `ops/ansible.cfg`, so the examples below omit `-i` unless you are intentionally overriding the default inventory.

## Playbook Quick Map

| Playbook | Scope | Flow | Main tags | Focus tags |
| --- | --- | --- | --- | --- |
| `nginx_local.yml` | local Nginx container only | plan by default; opt-in certificate provisioning and shared Access renderer; named configuration and certificate volumes; no remote changes | `nginx_local` | `nginx_local` |
| `pharos_services.yml` | `web0` | plan by default; opt-in capacity-gated ClamAV and dedicated PostgreSQL containers from local pinned images; persistent data, loopback ports and retained bootstrap custody; no app/backend cutover | `pharos_services` | `pharos_services` |
| `pharos_access.yml` | `web0` shared QA host | plan by default; exact-target gate, separate real-SMTP QA realm, sandbox Stripe, persistent native access service, dedicated access HTTPS tenant and Certbot renewal; preserve existing sites | `pharos_access` | `pharos_access` |
| `pharos_account_lifecycle.yml` | `web0`, dedicated QA realm | plan by default; disable one explicitly identified account, revoke its sessions and verify zero active sessions | none | none |
| `keycloak_issuer_policy.yml` | `web0` shared QA host | plan by default; reconciles encrypted browser requests, TOTP enrollment and the QA enrollment password limit. A separate mode sets the shared QA realm idle limit equal to its existing maximum | `keycloak_issuer_policy` | `keycloak`, `pharos_access` |
| `keycloak.yml` | `web0` shared QA host | plan by default; opt-in Docker Engine and dedicated HTTPS Keycloak/PostgreSQL service installation using locally staged images and Vault credentials; dedicated auth Nginx TLS site and webroot certificate issuance | `keycloak` | `keycloak` |
| `setup_pharos.yml` | `web0` | baseline the public web host, nginx, TLS, and the Pharos edge vhost | `web_server` | `harden`, `nginx`, `certbot_tls`, `pharos`, `pharos_nginx` |
| `deploy.yml` | `web0` | deploy either the Pharos runtime package or a single Pharos app bundle; Proof deployment provisions its external review control/evidence boundary, host configuration and retained operator credential and local-runner execution boundary | `pharos_runtime`, `pharos_app`, `pharos_proof_worker` | `pharos_runtime`, `pharos_app`, `pharos_proof_worker` |
| `build.yml` | `localhost` | uses `../pharos/VERSION` as the automation-facing release version surface, enforces sync with the Pharos root `Cargo.toml` workspace package version, optionally bumps both when `pharos_build_release_version` is set to a newer value, then builds Pharos release artifacts via Docker Compose, optionally for one target; the default all-target build currently skips `macos-universal` because the current cross image is broken for that target | `pharos_build` | `pharos_build` |
| `admin.yml` | selected hosts with `-l` required | run generic admin tasks and optional Tailscale management on a limited host set | `admin` | `update_reboot`, `tailscale`, `tailscale_machine`, `tailscale_policy` |
| `terraform.yml` | `localhost` | decrypt vaulted Spaceship credentials, render Terraform auto tfvars for Spaceship and GCP, plan the GCP VPC/subnet/firewall/IP/VM bootstrap when the Pharos public IP is not yet in state plus all other Terraform changes, update `inventory/logicallight` for `web0`, manage Spaceship DNS in `tf/main.tf` (configured MX records plus A records for the root domain, `www`, `pharos`, `auth`, and `access` all pointing at the Pharos public IP), and print the resulting infrastructure summary; E2-medium deployments default to a 40 GiB boot disk through `gcp_boot_disk_size_gb`; apply runs only when `terraform_apply=true` is passed explicitly; core GCP resources in `tf/main.tf` (network, subnet, firewall, reserved IP, instance) carry `lifecycle { prevent_destroy = true }` so an apply can never delete and recreate existing infrastructure | `terraform` | none |
| `keymaster.yml` | selected hosts | run key and certificate operations via `roles/keymaster`; most paths require explicit tags | `kymstr` | `install`, `encrypt`, `gen-ssh`, `ssh-gen`, `gen-csr`, `check-csr`, `ssh-auth`, `ssh-auth-review`, `ssh-key`, `ssh-key-report`, `cert`, `mysql`, `never` |
| `cloud_bootstrap.yml` | `localhost` | bootstrap cloud provider service accounts, roles, and credentials for Terraform; supports GCP, AWS, and Azure via `cloud_bootstrap_provider` | `cloud_bootstrap` | `cloud_bootstrap`, `cloud_gcp`, `cloud_aws`, `cloud_azure` |

## Examples

### `setup_pharos.yml`

```bash
apb setup_pharos.yml -l web0
apb setup_pharos.yml -l web0 -t pharos
apb setup_pharos.yml -l web0 -t pharos_nginx
```

### `deploy.yml`

```bash
apb deploy.yml -l web0 -t pharos_runtime
apb deploy.yml -l web0 -t pharos_app -e app_id=ucal
```

### `build.yml`

```bash
apb build.yml -t pharos_build
apb build.yml -t pharos_build -e target=linux-aarch64-gnu
apb build.yml -t pharos_build -e pharos_build_release_version=0.7.24
```

### `admin.yml`

```bash
apb admin.yml -l web0
apb admin.yml -l web0 -t update_reboot
apb admin.yml -l web0 -t tailscale_machine
apb admin.yml -l web0 -t tailscale_policy
```

### `terraform.yml`

```bash
apb terraform.yml -t terraform
apb terraform.yml -t terraform -e terraform_apply=true
```

### `keymaster.yml`

```bash
apb keymaster.yml -l web0 -t ssh-auth
apb keymaster.yml -l web0 -t gen-csr
apb keymaster.yml -l web0 -t cert
```

### `cloud_bootstrap.yml`

```bash
apb cloud_bootstrap.yml -e cloud_bootstrap_provider=gcp
apb cloud_bootstrap.yml -e cloud_bootstrap_provider=aws
apb cloud_bootstrap.yml -e cloud_bootstrap_provider=azure
```

## Role Task Areas

### `roles/keymaster`

| Task area | Tags | Purpose | Notes |
| --- | --- | --- | --- |
| dependency bootstrap | `install`, `never` | install `pyOpenSSL` where needed | intentionally opt-in |
| vault encryption | `encrypt`, `never` | encrypt local certificate material with `ansible-vault` | controller-side only |
| SSH key generation | `gen-ssh`, `ssh-gen`, `never` | generate local SSH keypairs from configured auth data | controller-side only |
| CSR generation and review | `gen-csr`, `check-csr`, `never` | build private keys and CSRs, then inspect subject fields | controller-side only |
| SSH authorization rollout | `ssh-auth`, `never` | remove unauthorized keys and install approved keys | runs on selected hosts |
| access review reporting | `ssh-auth-review`, `never` | produce a local auth report | writes local report files |
| key fingerprint reporting | `ssh-key-report`, `never` | inspect deployed `authorized_keys` fingerprints | writes local report files |
| automation key install | `ssh-key`, `never` | place automation keys on remote hosts | verify template paths before use |
| certificate deployment | `cert`, `never` | copy certs and private keys to remote SSL paths | use only after local material is ready |
| MySQL helper tasks | `mysql`, `never` | run the MySQL-specific keymaster include | see `roles/keymaster/tasks/mysql.yml` |

### `roles/cloud_bootstrap`

| Task area | Tags | Purpose | Notes |
| --- | --- | --- | --- |
| provider validation | `cloud_bootstrap` | validate `cloud_bootstrap_provider` and required variables | |
| GCP API enablement | `cloud_bootstrap`, `cloud_gcp` | enable foundational GCP APIs (cloudresourcemanager, serviceusage, compute) | idempotent via `google.cloud.gcp_serviceusage_service` |
| GCP org policy override | `cloud_bootstrap`, `cloud_gcp` | disable org policy blocking SA key creation | command-based, only when key creation is needed |
| GCP service account | `cloud_bootstrap`, `cloud_gcp` | create Terraform service account | idempotent via `google.cloud.gcp_iam_service_account` |
| GCP IAM role assignment | `cloud_bootstrap`, `cloud_gcp` | assign required roles to the service account | idempotent via `google.cloud.gcp_resourcemanager_project_iam_member` |
| GCP key generation | `cloud_bootstrap`, `cloud_gcp` | generate JSON key for Terraform | only when local key file is missing |
| AWS IAM user and policies | `cloud_bootstrap`, `cloud_aws` | create IAM user, attach managed policies, generate access key | uses `amazon.aws.iam_user` and `amazon.aws.iam_user_policy_attachment` |
| Azure service principal | `cloud_bootstrap`, `cloud_azure` | create service principal, assign role, save credentials | uses `azure.azcollection.azure_rm_resourcegroup` |

## Complete Tag Index

### Play-level tags

| Tags |
| --- |
| `admin`, `cloud_bootstrap`, `kymstr`, `keycloak`, `keycloak_issuer_policy`, `pharos_access`, `pharos_app`, `pharos_proof_worker`, `pharos_runtime`, `pharos_services`, `terraform`, `web_server` |

### Role-level tags

| Tags |
| --- |
| `certbot_tls`, `cloud_bootstrap`, `cloud_gcp`, `cloud_aws`, `cloud_azure`, `fail2ban`, `harden`, `nginx`, `pharos`, `pharos_app`, `pharos_build`, `pharos_nginx`, `pharos_runtime`, `tailscale`, `tailscale_machine`, `tailscale_policy` |

### Task-level tags

| Tags |
| --- |
| `always`, `cert`, `check-csr`, `cloud_aws`, `cloud_azure`, `cloud_bootstrap`, `cloud_gcp`, `encrypt`, `fail2ban`, `fail2ban_sshd_invalid_user`, `gen-csr`, `gen-ssh`, `install`, `ipv4-forward`, `mysql`, `never`, `pharos_domains`, `port_knock`, `reverse_proxy_fail2ban`, `ssh-auth`, `ssh-auth-review`, `ssh-gen`, `ssh-key`, `ssh-key-report`, `update_reboot` |

- `nginx_local`: provision only the explicitly marked local Nginx container.

## Role Notes

| Role | Main tags | Extra tags / notes |
| --- | --- | --- |
| `roles/pharos_services` | inherited `pharos_services` | requires capacity before mutation; local pinned images, canonical scanner configuration, retained signatures/logs, dedicated PostgreSQL data and bootstrap credential; SCRAM-SHA-256 at 600,000 iterations for new database passwords; no package, app or backend configuration changes |
| `roles/admin` | none | task tag: `update_reboot` |
| `roles/cloud_bootstrap` | `cloud_bootstrap` | extra tags: `cloud_gcp`, `cloud_aws`, `cloud_azure`; provider-specific bootstrap for Terraform service accounts and credentials; controller-side only |
| `roles/certbot_tls` | `certbot_tls` | ACME/TLS issuance and renewal support for nginx-hosted services |
| `roles/docker_engine` | none | installs Docker Engine and Compose prerequisites on build-capable hosts and the dedicated QA Keycloak host |
| `roles/keycloak` | inherited `keycloak` | Vault credentials, canonical `keycloak_admin_user`, pinned local images, PostgreSQL volume with SCRAM-SHA-256 at 600,000 iterations for new database passwords, HTTPS Compose stack, enabled systemd service, QA password reauthentication provider and explicit realm email branding with preserved SMTP transport and credentials; no Pharos deployment |
| `roles/keycloak_nginx` | inherited `keycloak` | dedicated auth HTTP/HTTPS site, webroot ACME issuance without stopping Nginx, verified HTTPS upstream, certificate renewal hook and site rollback on invalid configuration |
| `roles/fail2ban` | `fail2ban` | extra tags: `fail2ban_sshd_invalid_user`, `reverse_proxy_fail2ban`; configure jails, filters, and helper scripts; run immediately after `harden` |
| `roles/harden` | `harden` | extra tags: `ipv4-forward`, `port_knock` |
| `roles/keymaster` | none | key and certificate workflows are documented above under Role Task Areas |
| `roles/ll_repo` | none | stages controller-built artifacts under `/opt/ll/<type>` and supports pruning retained archives |
| `roles/nginx` | `nginx` | base nginx installation and service management |
| `roles/pharos` | `pharos` | deploys an nginx vhost with a TLS server block per entry in `domain_list` (each redirecting `/` to its `root_url`, canonically redirecting the bare root_url path to its slash-terminated form when needed, and using its own certificate), obtains a standalone certbot cert for each `domain_list` entry missing one while nginx is temporarily stopped, and maintains certbot renewal; extra tags: `pharos_nginx`, `pharos_domains` |
| `roles/pharos_access` | inherited `pharos_access` | locally validated Linux artifact, immutable releases, readiness rollback, protected generic database/encryption configuration, separate server-only database credentials, unprivileged systemd service, persistent state, dedicated Nginx/Certbot HTTPS site and an independent authenticated-SMTP QA realm |
| `roles/pharos_app_deploy` | `pharos_app` | accepts SHA-256-pinned prepared archives without rebuilding for coordinated rollouts, or builds a finalized app root on the controller with `pharos build app --packaging`, ensures the host-native `bin/pharos` CLI and helper binaries exist for app packaging, runs the `dev_docs` renderer fingerprint and `scripts/build_docs.sh` prebuild path only when `app_id=dev_docs`, for `app_id=architect` preserves `data/models/` as an empty app structure, refreshes the controller-side `architect_models.tar.gz` model archive only when model inputs changed, copies it to `/opt/ll/architect_models.tar.gz` only when the remote checksum differs, expands it into the staged Architect app root, preserves existing operator `db_*` connection settings before migration, can load root-protected target-only database environment files through a transient systemd migration unit running as the Pharos user, promotes the staged bundle into `/srv/pharos/apps/<app_id>`, runs `pharos migrate apply app` on the target only when the deployed manifest host profile is `dynamic-app` using the deployed `app.conf` backend and `/etc/pharos/pharos.conf`, keeps local-folder browsing, source discovery and execution on registered local runners, retires obsolete server worker units and deployment-owned source copies, preserves existing policy receipts without seeding a default project, provisions a retained private Proof operator token for `proof_spa` and fetches its matching environment-named controller copy, and rotates to one previous app bundle after the new bundle passes readiness, removing obsolete staged archives for that app |
| `roles/pharos_build` | `pharos_build` | treats `../pharos/VERSION` as the automation-facing version surface, requires it to match `../pharos/Cargo.toml` `[workspace.package].version`, optionally bumps both when `pharos_build_release_version` is newer, and builds release artifacts through `pharos/cross/docker` and removes older packages for each selected target and format after validating the new package checksums; default target is `all`, override with `-e target=<name>`; `macos-universal` is currently blocked explicitly because the shipped cross-image `libpq.a` for that target contains ELF objects and fails to link as a macOS archive |
| `roles/pharos_deploy` | `pharos_runtime` | resolves the newest staged `pharos_*.deb`, validates required configuration before stopping services, installs it while retaining Debian conffiles including package-owned app connection settings, can retain SMTP configuration with `pharos_deploy_configure_smtp=false`, optionally preserves app bundles and suppresses maintainer-script app migrations and database ownership changes with `pharos_deploy_preserve_existing_apps=true` and a matching package hook, runs bundled dynamic-app migrations only in the default app-updating mode, restarts services after install, and retains the active package and one previously verified rollback package after runtime readiness succeeds |
| `roles/nginx_local` | `nginx_local` | provisions local certificate custody and system trust, invokes the same Access rendering task as QA and validates the complete Nginx configuration |
| `roles/tailscale_admin` | `tailscale`, `tailscale_machine`, `tailscale_policy` | `tailscale_machine` manages host enrollment/runtime settings; `tailscale_policy` pushes tailnet policy |

## Agent Guard

For AI-agent edits inside `ops/`:

- `ops/AGENTS.md` tells agents to treat `ops/docs/FEATURES.md`, `ops/docs/OPERATOR_RUNBOOK.md`, and `ops/docs/README.md` as part of the `ops` change surface
- `ops/bin/check_features_sync.py` checks that the **Complete Tag Index** matches the tags present in `ops/*.yml` and `ops/roles/**/*.yml`
- the same checker also verifies that all `ops` playbooks and role directories are explicitly listed in `FEATURES.md`
- agents working in `ops/` should run the checker before finishing their turn

The native QA access service accepts an approved local Linux release with matching binary and browser hashes. The retained approved artifact is under the Pharos checkout at dist/keycloak-qa-approved; private deployment input stays in ignored controller storage.

The Proof same-domain login gateway exposes only the configured realm browser authentication routes, isolates provider cookies from app cookies, and preserves the canonical OIDC issuer and private token exchange. The Keycloak role installs the selected Pharos login theme as a read-only container mount.

The configured Pharos hostname has an enforced CSP fallback for edge-generated redirects, errors and upstream responses without a policy. Header-owning gateway and preview locations retain that fallback. Explicit upstream policies and other hostnames keep their existing policy boundaries.

Prepared app refreshes can retain the full operator configuration and use external Architect models, preserving existing runtime data paths and model archives.

The Proof app deployment integrates the central Keycloak realm through the shared native login flow, registers exact callback and account-setup return URLs, and assigns the standard basic scope with signed authentication timestamps without resetting realm identities. Reviewer access includes approved local folder and URL selection; review signing keys remain separate from IAM sessions.

Proof registration resolves accounts by registered email and assigns the `proof_review` group. Deployment prepares separate `proof_ops` membership and an owner-bound operator credential for `devops@llight.io`, with protected service credentials and bounded live membership checks.

Proof deployment preserves existing protected runtime environment values and supplies the configured Access reviewer-policy credential from the matching host-owned Access authority. It validates the issuer and policy origin before writing and never generates a replacement credential or changes reviewer permissions.

Proof sessions use the owning app configuration `idle_timeout` as a whole number of minutes from 1 through 60; the fallback is fifteen minutes. Coordinated Proof app deployments can set this policy while preserving other operator configuration. Background polling does not renew sessions; separate recent-authentication checks protect signing credential enrollment, recovery and revocation.

### Shared Proof QA deployment coordinator

Collector promotion now imports the freshly frozen assessment engine before publishing its release pointer. After a failed reload, `recover-collectors --runner-state <state> --reason <reason>` restores only the last checksum-verified frozen collector receipt, preserving enrollment, signing keys and app/runtime artifacts. Restart the existing enrolled runner with its saved configuration after recovery.


Collector releases support owner-archived ASVS Python inputs by verifying their absence in the frozen toolkit and retaining the deleted-path receipt. Runtime/app deletion and unfrozen input retirement remain outside this lane.

Proof app and hostname deployment preserve the existing IAM authorization namespace independently of the browser callback host. QA retains its original custody origin through `pharos_app_deploy_proof_iam_authority_origin`, while `application_hosts` routes the actual callback to the isolated app hostname.

The coordinator also manages the existing Keycloak QA realm audit settings and validated issuer listener releases through `keycloak.yml`. It checks the installed provider digest and verifies the effective listener and user event configuration under the same deployment lock and hold. A provider release recreates only Keycloak and retains the previous archive for rollback.

A shared deployment hold protects an active QA assessment without blocking fix submissions or integration. `hold --reason` blocks both app and runtime promotion, including the role guard. `release-hold --reason` records the completed-run observation or owner cancellation before promotion resumes. Holds have no automatic timeout and do not stop or restart QA services.

An explicit owner request to omit QA tests and validation can be recorded for one deployment with `--owner-no-validation-reason`. The batch retains a `not-run` report and the owner instruction while preserving consolidation, exact artifact identity, locking and rollback.

bin/pharos_qa_coordinator.py provides a shared committed-fix queue, integration batches, exact-artifact validation binding and serialized web0 deployment through deploy.yml. The pharos_app_deploy and pharos_deploy roles require an active coordinator lease for Proof app and runtime promotion on web0. Runtime-only batches preserve installed apps. Collector releases can follow an already deployed Proof app revision while retaining its exact source blobs; they do not replace the app or permit newer app changes. See OPERATOR_RUNBOOK.md for submission, consolidation, validation and deployment commands.

Every web0 runtime promotion requires a migration preflight against existing QA databases. The coordinator binds committed app declarations to the package lease. The staged runtime verifies each installed database and compiles its own required migrations. Missing declarations, unapplied migrations, checksum differences and unavailable databases block promotion before service changes. The local validation waiver leaves this gate mandatory.

### Local dependency manifests

requirements.yml declares pinned Ansible collections, including their transitive dependencies, for ansible-galaxy collection install. It is a dependency manifest rather than a playbook. tf/.terraform.lock.hcl records the selected Terraform provider versions and verified package hashes for workstation initialization.

The existing Keycloak coordinator also supports a plan-bound RSA 4096 RS256 signing prerequisite for QA hostname rollouts, with active public-key verification and retained previous key providers.

Collector follow-up releases admit native crate Cargo manifests only when their exact tracked bytes already match the coordinated deployed runtime.
