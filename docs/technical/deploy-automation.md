# Deploy automation

`.github/workflows/deploy.yml` deploys production after CI passes on
`main`, then checks that what is running changed. It runs the same
commands as the [runbook](runbook.md), so nothing about how the platform
is deployed is new; what is new is that the checks after a deploy are
code instead of memory (issue #28, engineering review finding #22).

It does **not** tag or release ([RELEASING.md](../RELEASING.md) keeps
that a decision), and it does **not** run migrations.

## What a run does

| Step | What happens |
|---|---|
| Trigger | CI finishes green on a push to `main`, or you start it by hand (Actions → Deploy → Run workflow) |
| Plan | Diffs the commit against the last deploy that **verified**, and picks what changed: Function App, MCP server, dashboard, or nothing. Docs-only commits deploy nothing. A manual run can force `all` or one component |
| Migration guard | If the range adds or changes a `sql/*.sql` file and a backend would deploy, the run stops. Apply the migration (`python sql/migrate.py --apply`), then run Deploy by hand with *migrations applied* ticked |
| Function App | `func azure functionapp publish`, then waits until Azure lists as many functions as `function_app.py` defines (16 today). A dependency that breaks the app can publish "successfully" and register none |
| MCP server | Builds the image from the tested commit, pushes it to the registry the Container App already uses, tagged with the commit, updates the app, then waits for the new revision to be **Healthy and the latest ready revision**. In single-revision mode a crash-looping revision is otherwise invisible (issue #1) |
| Dashboard | Runs only after the Function App succeeded or had nothing to deploy, so a new UI never reaches an old API. Builds, then deploys with a Static Web Apps token fetched for this run and masked |
| Verify | Every API route answers **401** without a token (all 16, enumerated from source), `/mcp` answers 401 with `WWW-Authenticate`, the protected-resource metadata advertises `https://mcp.mr-race.com` with no trailing slash, and, if the dashboard deployed, the live bundle carries this commit and version with a negative control. Recorded as a deployment in the `production-verified` environment, which is what the next plan diffs against |

A failed run records nothing in `production-verified`, so the next run's
plan still includes everything that did not verify.

## Set it up once

Everything below is yours to run. It creates one managed identity and
gives it rights on four resources, nothing wider.

### 1. Check which registry the MCP server pulls from

```bash
az containerapp show -n ca-track-telemetry-mcp -g Track-telemetry \
  --query "properties.configuration.registries" -o table
```

Expect one row whose server ends in `.azurecr.io`. The workflow pushes
there, so note the registry name (the part before `.azurecr.io`). If the
list is empty or the server is not an Azure Container Registry in this
subscription, stop: the MCP job refuses to run, and the workflow needs
adjusting first.

### 2. Create the deploy identity

A user-assigned managed identity rather than an app registration: it is
an ARM resource, so it avoids the Graph CLI block noted in the backlog,
and it has no secret to rotate.

```bash
az identity create -g Track-telemetry -n id-track-telemetry-deploy -l eastus

CLIENT_ID=$(az identity show -g Track-telemetry -n id-track-telemetry-deploy --query clientId -o tsv)
PRINCIPAL_ID=$(az identity show -g Track-telemetry -n id-track-telemetry-deploy --query principalId -o tsv)
```

### 3. Trust GitHub for the `production` environment only

```bash
az identity federated-credential create \
  -g Track-telemetry --identity-name id-track-telemetry-deploy \
  -n github-production \
  --issuer https://token.actions.githubusercontent.com \
  --subject repo:Mr-Race/track-telemetry:environment:production \
  --audiences api://AzureADTokenExchange
```

Only a job in this repository that runs in the `production` environment
can sign in as the identity. A pull request job cannot, and neither can a
fork.

### 4. Grant rights on each resource, not the resource group

```bash
REGISTRY=<registry name from step 1>

FUNC_ID=$(az functionapp show -n func-track-telemetry-ingest -g Track-telemetry --query id -o tsv)
SWA_ID=$(az staticwebapp show -n swa-track-telemetry-dashboard -g Track-telemetry --query id -o tsv)
CA_ID=$(az containerapp show -n ca-track-telemetry-mcp -g Track-telemetry --query id -o tsv)
ENV_ID=$(az containerapp env show -n cae-track-telemetry -g Track-telemetry --query id -o tsv)
ACR_ID=$(az acr show -n "$REGISTRY" --query id -o tsv)

assign() {
  az role assignment create --assignee-object-id "$PRINCIPAL_ID" \
    --assignee-principal-type ServicePrincipal --role "$1" --scope "$2" -o none
}
assign "Website Contributor" "$FUNC_ID"
assign "Contributor"         "$SWA_ID"
assign "Contributor"         "$CA_ID"
assign "Contributor"         "$ENV_ID"
assign "AcrPush"             "$ACR_ID"
assign "Reader"              "$ACR_ID"
```

| Role | Scope | Why |
|---|---|---|
| Website Contributor | Function App | `func publish` reads app settings, uploads the package and syncs triggers; also lists functions for the check |
| Contributor | Static Web App | Reading the deployment token (`listSecrets`) has no narrower built-in role |
| Contributor | Container App | `az containerapp update --image` and reading revision health |
| Contributor | Container Apps environment | Updating an app can require the environment's `join` permission. Not tested without it; if the first run succeeds you can try removing it |
| AcrPush | Registry | Push the image, nothing else |
| Reader | Registry | `az acr login` looks the registry up first |

None of these reach the database, Blob storage, Entra, or any other
resource in the group.

### 5. GitHub settings

In the repository: **Settings → Environments → New environment →
`production`**.

- **Deployment branches and tags:** Selected branches, add `main`.
- **Environment secrets:** add these three. They are identifiers, not
  credentials, but this repository's logs are public and secrets are
  masked in them.
    - `AZURE_CLIENT_ID`: `$CLIENT_ID` from step 2
    - `AZURE_TENANT_ID`: the tenant that owns the **subscription**
      (`az account show --query tenantId -o tsv`), not the External ID
      tenant the dashboard signs in against
    - `AZURE_SUBSCRIPTION_ID`: `az account show --query id -o tsv`
- **Required reviewers** (optional): add yourself if you would rather
  approve each deploy from the GitHub app than have merges go live on
  their own.

The `production-verified` environment is created by the first run. It
needs no settings and holds no secrets.

### 6. First run

**Actions → Deploy → Run workflow**, branch `main`, components `all`.
This deploys all three and gives the next automatic run something to
diff against. From then on, a merge to `main` deploys whatever it
changed once CI is green.

## Still manual, on purpose

- **Migrations and drift.** The database is behind an IP allowlist and
  this repository is public. The plan stops on a new migration; you
  apply it and say so.
- **One real signed-in request.** WAY-OF-WORKING §5 asks for an
  authenticated request after any deploy that could break access. The
  workflow proves every route refuses an anonymous call, which catches
  an open route or a crash, but Entra sign-in is interactive. Open the
  dashboard after a deploy that touched auth.
- **The demo site** (`demo.mr-race.com`) keeps its own hand deploy.
- **DNS audit** stays local, for the reason in the runbook.
- **Tags and releases.**

## Rolling back

Revert the commit on `main`. CI and Deploy run on the revert like any
other change. Each MCP image is tagged with its commit, so an older one
is also still in the registry if you need it in a hurry:
`az containerapp update -n ca-track-telemetry-mcp -g Track-telemetry --image <registry>.azurecr.io/track-telemetry-mcp:<sha>`.

Images accumulate in the registry, one per MCP deploy. Purge old tags
now and then if storage ever matters.
