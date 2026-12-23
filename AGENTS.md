# Agent Notes

## `ops/` documentation sync guard

When you edit files anywhere under `ops/`, treat the docs set under `ops/docs/` as part of the change surface:

- `ops/docs/FEATURES.md`
- `ops/docs/OPERATOR_RUNBOOK.md`
- `ops/docs/README.md`

Before finishing any `ops/` edit:

1. Check whether the change adds, removes, or reshapes any documented ops feature, including:
   - new or removed playbooks in `ops/*.yml`
   - new or removed roles in `ops/roles/`
   - new or removed Ansible tags
   - meaningful flow changes in existing playbooks or roles
2. Update `ops/docs/FEATURES.md` for playbook, role, or tag inventory changes.
3. Update `ops/docs/OPERATOR_RUNBOOK.md` when operator workflow, prerequisites, verification, or recovery guidance changed.
4. Keep `ops/docs/README.md` aligned with the docs set when you add or rename operator docs.
5. Run the local guard:
   - from repo root: `python3 ops/bin/check_features_sync.py`
   - or from `ops/`: `python3 bin/check_features_sync.py`
7. If the guard fails, fix the relevant docs before ending your turn.

## Scope

Apply this guard only to changes in `ops/`. Do not require it for unrelated parts of the repository.

## Destructive and apply operations guard

Never run apply or destructive operations without explicit user approval:

- NEVER run `terraform apply`, an auto-applying playbook, or any command that can create, destroy, or replace infrastructure or remote state without first showing the user what it will do and getting explicit approval to apply.
- ALWAYS run a plan or dry-run first (`terraform plan`, and so on) and report the planned changes back before any apply step, except for Pharos release deployments after the local green gate has already approved the exact package or app artifact.
- NEVER run Ansible `--check` during Pharos release deployment. Release deployment uses the approved local package/app artifact and the concrete apply path; check mode is slow here and can misrepresent staged app deploys because release tasks create transient paths.
- Playbooks must default to plan-only or check mode for infrastructure changes. Any apply step must be opt-in through an explicit variable the user passes deliberately (for example `terraform_apply: true`). Never default apply to on.
- Never run auto-approved applies (`-auto-approve`) as part of a routine run.
- When a task involves a playbook or command that can change infrastructure, ask the user before running it unless the user already explicitly requested the apply.

## What the guard checks

`ops/bin/check_features_sync.py` verifies that `ops/docs/FEATURES.md` stays in sync with:

- Ansible tags found in `ops/*.yml` and `ops/roles/**/*.yml`
- playbooks in `ops/*.yml`
- role directories in `ops/roles/`
- presence of the required docs set under `ops/docs/`
- that `ops/README.md` links the runbook and features docs

## Final response expectation

If you changed anything under `ops/`, mention whether you updated the `ops/docs/` docs set and whether you ran `ops/bin/check_features_sync.py`.

End completed chats with a commit message that summarizes the full change set.
That commit message must not contain single quotes, double quotes, backticks, or tildes.
When work under `ops/` changes the repo, always return one concise commit message the user can use directly to commit the full `ops/` change set.

## Local Build Asset Policy

- All ops build, validation, packaging, documentation-rendering, and deployment-preparation flows must use assets available in the local workspace by default.
- Prefer local checked-out repositories, locally built Pharos binaries, local package inputs, local toolchains, local caches, and locally available container images.
- Do not dispatch, trigger, depend on, or download GitHub Actions builds, artifacts, caches, packages, or test results unless the user explicitly directs GitHub Actions use for that specific task.
- Do not silently substitute a hosted artifact or remote validation result for a local build or check. If a required local asset is unavailable, stop and report the missing prerequisite instead of changing build authority.
- An explicit GitHub Actions instruction must identify the intended workflow or hosted operation and may override this local-first default only for that task.
- When GitHub Actions use is explicitly authorized, retain local source and checksum identity checks and record which remote workflow, run, or artifact supplied the input.

## Mandatory QA Deployment Gate

- Require the Pharos local green gate before deploying any new or changed runtime package or app bundle to QA or production.
- For a configuration-only redeploy, verify that the runtime package or app bundle matches the checksum of the artifact already deployed. Reuse its prior validation and never rebuild or retest the artifact locally. Check the changed configuration and verify service health and affected behavior after redeployment. Apply the full local gate if configuration changes any packaged bytes.
- For a new or changed artifact, run the non-release compile/check and targeted tests, fresh native runtime validation in an isolated temp tree, and the relevant health/readiness and authenticated smoke checks before apply.
- For a new or changed cross-platform runtime package, validate the exact local target package and verify its binary/package identity before installing it remotely. A successful Ansible package transfer is not validation.
- Any `502`, failed service startup, contract/ownership error, or relevant smoke failure blocks deployment. If required local validation cannot run, stop and report it instead of applying remotely.

## Mandatory Scope Discipline

- Do not deploy a runtime package during an app-only or declarative UI task unless the user explicitly approves the runtime deployment.
- Treat unrelated smoke failures as separate work: report them and stop instead of widening the active deployment scope.
- Before changing deployment tags, package inputs, services, inventories, or app sets, state the additional impact and obtain explicit approval.
- If an agent deployment causes an outage, stop forward changes and restore the previous retained package or bundle first.

## Local Ansible command preferences

New YAML files created under `ops/` must use the `.yml` extension. Do not introduce new `.yaml` files.

New tasks created must avoid using check/verify type tasks unless it is explicitly necessary

New tasks created under `ops/` must be idempotent and prefer ansible.builtin or community.general modules


When suggesting Ansible commands for work in `ops/`, use these local defaults unless the user says otherwise:

- assume commands are run from the `ops/` directory
- use the user's `apb` alias instead of `ansible-playbook`
- prefer `-t` instead of `--tags`
- prefer `-l` to limit execution to a specific host when that is the tighter control

Example:

- prefer `apb deploy.yml -l web0 -t pharos`
- prefer `apb deploy.yml -l web0 -t pharos,nginx` unless the broader play selection is specifically needed
- the `roles/pharos_build` host-native `dev_docs` prebuild may reuse an existing `../pharos/bin/pharos` when the docs-renderer build inputs are unchanged, but local validation workflows should still rebuild the native binary explicitly before testing changed runtime behavior
- when manual testing reveals a new Pharos interaction bug, extend `../pharos/scripts/live_site_smoke.py` coverage for it as part of the follow-up work

## Ansible debug list formatting preference

For human-readable Ansible debug output that prints lists or line-oriented command results:

- prefer a YAML block scalar `msg: |`
- render one entry per line
- avoid Python list rendering such as `['a', 'b']`
- avoid `join('\n')` when it results in literal escaped `\n` in callback output
- prefer a Jinja loop inside the block scalar so the terminal shows real line breaks

Preferred pattern:

```yaml
- debug:
    msg: |
      Heading:
      {% for line in some_lines %}
      {{ line }}
      {% endfor %}
```

## Shared web0 QA deployment coordinator

Register local Proof collector runtime inputs with `bind-runner-inputs --runner-state <private-runner-state> --batch <successful-runtime-batch>`. Runtime deployments must freeze the matching original native manifest and executable alongside the package and refresh registered runner input files after promotion succeeds. App-only deployments retain the current runtime binding. Never leave a runner bound to an earlier checkout or mutable build directory after replacing QA's native package.

Honor active-assessment deployment holds across chats. Read coordinator `status` before any QA promotion. While `hold.active` is true, keep app and runtime changes queued; do not deploy, restart QA or bypass the guard through an older coordinator checkout. Use the coordinator version that supports `hold` and `release-hold`. Release the hold only after observing that its protected run has finished or the owner explicitly cancels that protection. Elapsed time, successful packaging and a queued fix are not release authority. Submissions and integration may continue during the hold.

All chats must submit committed Proof fixes to the shared coordinator rather than deploy their own app or runtime snapshot. Use python3 bin/pharos_qa_coordinator.py submit --repo <pharos-checkout> --revision <commit>. The queue and lock live in the ops Git common directory, shared by all worktrees. Use one dedicated integration branch with consolidate --repo <integration-checkout>, build and validate that consolidated revision locally, then deploy --batch <id> --kind app or runtime --vars <json> --validation <json>. The green report must name the exact source_revision and archive_sha256 or package_sha256. Never bypass the coordinator guard, use direct SSH promotion, or deploy an older checkout to clear a guard failure. Runtime-only batches preserve installed app bundles. Fix conflicts and rerun local validation before attempting a new batch. Submission remains available while another batch deploys; later commits remain queued for the next batch.

Do not finish a fix at queue submission alone. The chat holding the integration/deployment lane must drain remaining queued fixes in subsequent validated batches; submitting chats monitor coordinator status until their own commit is included in the deployed revision. A busy coordinator means wait and retry, never deploy independently.

A consolidated batch owns the integration lane through its build, validation and deployment. Do not build or mutate that integration checkout from another chat. If the owner must change source, use abandon --batch <id> --reason <explanation>, commit the fix, then consolidate and validate again. Never abandon another chat’s batch to bypass a busy lane.
