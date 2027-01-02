# Ops Docs

The runtime recovery workflow also supports unchanged native configuration, preserving TLS and hostname routing during a package rollback.

The QA issuer and application proxy enforce TLS 1.3, verified upstream certificates and plaintext rejection. The coordinated issuer transport mode preserves installed authentication and audit components while adding HTTPS readiness. Access listener certificate custody and renewal are deployed with its matched runtime companion.

Collector promotion now imports the freshly frozen assessment engine before publishing its release pointer. After a failed reload, `recover-collectors --runner-state <state> --reason <reason>` restores only the last checksum-verified frozen collector receipt, preserving enrollment, signing keys and app/runtime artifacts. Restart the existing enrolled runner with its saved configuration after recovery.


Documentation root for the `ops` repo.

The operator runbook includes coordinated app/runtime deployment and collector-only releases to enrolled Proof runners. Frozen collector delivery also verifies and records owner-archived ASVS Python test inputs without reading deleted Git blobs.

It also documents control-scoped QA issuer policy repairs through the same coordinator, with separate plans for offline-session expiration, response types and client consent.

OIDC discovery follows the enabled realm-wide response-type policy. The provider release gate preserves issuer audit components and validates the supplied response-type assertion with an owned authenticated code flow before deployment.

The local Nginx Docker profile uses the shared Ops Access rendering task and template. Ansible reapplies that policy at startup; named volumes retain configuration, certificates, trust and logs. See the TLS transport section of the operator runbook.

## Core operator docs

- [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md): top-level operating workflow, shared Proof QA deployment queue and active-assessment holds, standard E2-medium/40 GiB provisioning profile, Proof operator credential provisioning and private local copies, dedicated auth Nginx tenant and Proof same-domain sign-in gateway, Spaceship DNS, Keycloak Compose service and isolated HTTPS subscription service with sandbox payments and real SMTP on the shared QA host
- [FEATURES.md](FEATURES.md): authoritative playbook, role, and tag inventory
- [SETUP_GUIDE.md](SETUP_GUIDE.md): workstation setup, checkout, credential bootstrap and local validation prerequisites
- [VAULT_COMMIT_GUARD_PLAN.md](VAULT_COMMIT_GUARD_PLAN.md): implementation plan for local and GitHub enforcement of required Ansible Vault encryption

## Specialist docs

- [PHAROS_QA_SERVICES.md](PHAROS_QA_SERVICES.md): capacity-gated, local-image ClamAV and dedicated PostgreSQL service preparation without application or database cutover

- [KEYCLOAK_QA_ACCEPTANCE.md](KEYCLOAK_QA_ACCEPTANCE.md): verified shared-host auth tenant rollout, operator resilience acceptance and application integration scope

- [infra-consulting-spec-single-machine.md](infra-consulting-spec-single-machine.md): infrastructure planning notes

## Update Rules

When `ops/` automation changes, update:

1. [FEATURES.md](FEATURES.md) for playbook, role, or tag inventory changes.
2. [OPERATOR_RUNBOOK.md](OPERATOR_RUNBOOK.md) when operator workflow, prerequisites, verification, or recovery guidance changes.
3. This index when operator docs are added, removed, or renamed.

The operator runbook records the approved local QA access artifact location and retained Keycloak acceptance reports, independently of retired development worktrees.

The access-service workflow requires prepared host database/encryption settings and supports a separate server-only database environment file; see the operator runbook for configuration and retained-order adoption prerequisites.

App deployments support protected target-only environment files for generic database migrations; the prepared-app section of the operator runbook describes ownership, permissions and execution.

Collector follow-up releases admit native crate Cargo manifests only when their exact tracked bytes already match the coordinated deployed runtime.
