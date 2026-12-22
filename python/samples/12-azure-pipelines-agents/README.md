# 12-azure-pipelines-agents: One fresh sandbox per Azure Pipelines job

A self-hosted Azure DevOps agent pool where **every pipeline job runs on
its own new sandbox**. The native Linux Azure Pipelines agent registers,
runs exactly one job (`run.sh --once`), then the sandbox is deleted and
the agent deregistered. A Durable Functions controller scales workers
from zero up to a hard cap and back to zero.

Pipelines keep everything native: YAML tasks, checkout, live logs, test
results, `Cache@2`, output variables and artifacts. Only the job's
`pool:` changes.

[`06-developer-workflows`](../06-developer-workflows) shows a sandbox as
the runtime a CI orchestrator dispatches test runs to. This scenario is
the opposite integration: the sandbox *is* the Azure Pipelines agent, so
existing pipelines move over without rewriting any steps.

## The problem: spikes in build agent demand

Build demand is spiky. A burst of pull requests, a merge wave or a
release queues many jobs at once, then the pool sits idle for hours. A
fixed pool of self-hosted agents forces a trade-off: size it for the
peak and pay for idle VMs, or size it for the average and let jobs queue
at every spike. Long-lived agents also carry state from one job to the
next (workspace leftovers, installed tools, stray processes, cached
credentials), so one build can affect the next one.

ACA Sandboxes remove that trade-off:

- **Speed.** A sandbox boots fast enough to create a worker *per queued
  job*, on demand. In the reference deployment a queued job got a fresh
  agent within about one reconciliation pass (about 25 s) plus about 20 s
  of provisioning, and the pool returned to zero workers after the spike.
  Nothing has to be pre-provisioned for the peak.
- **Isolation.** Every job runs in its own new sandbox from an immutable
  disk image, and the sandbox is deleted after that one job. No state
  carries over between jobs, and no sandbox is ever reused (87 jobs,
  87 workers in the measured run).
- **SDK and per-sandbox management.** Each sandbox is managed
  individually from code through the SDK. The controller sets its CPU and
  memory, ownership labels, lifecycle policy and egress policy, starts
  the agent over exec, and deletes that one sandbox when its job is done.
  There are no VMs, scale sets or cluster to operate.

The peak is bounded by `MAX_SANDBOXES` and by your Azure DevOps
self-hosted parallel jobs: sandboxes add compute on demand, not
licensed parallelism. Jobs beyond the cap queue and start as soon as a
worker retires (in the measured run, up to 6 jobs queued against a cap
of 3 were all absorbed).

> **Preview and undocumented pieces.** The sandbox group is deployed with
> ARM API `2026-02-01-preview`, the controller uses the prerelease Python
> SDK `azure-containerapps-sandbox==1.0.0b2`, and queue discovery uses an
> **undocumented** Azure DevOps endpoint (the same one the KEDA Azure
> Pipelines scaler uses). Review them, and the security notes below,
> before production use.

## Architecture

```mermaid
flowchart LR
    classDef sandbox fill:#e8f1ff,stroke:#3b6fd6,color:#0b2c6b
    classDef host    fill:#fff7e6,stroke:#c89400,color:#5a3d00
    classDef ado     fill:#eafaf0,stroke:#2e8b57,color:#0f3d24

    jobs(["Pipeline jobs<br/>pool: ACA-Sandboxes"]):::ado
    pool[["Agent pool ACA-Sandboxes<br/>offline placeholder + workers"]]:::ado
    ctl(["Controller<br/>Durable Functions (.NET isolated)<br/>+ Python reconciler"]):::host
    kv[("Key Vault<br/>2 PATs")]:::host
    st[("Storage<br/>durable state + lease")]:::host
    w1(["worker sandbox 1<br/>run.sh --once"]):::sandbox
    w2(["worker sandbox 2<br/>run.sh --once"]):::sandbox
    w3(["worker sandbox N<br/>run.sh --once"]):::sandbox

    jobs --> pool
    ctl -- "queue + agents REST (PAT)" --> pool
    ctl --- kv
    ctl --- st
    ctl -- "create / exec / delete (managed identity)" --> w1
    ctl --> w2
    ctl --> w3
    w1 -- "one job" --> pool
    w2 -- "one job" --> pool
    w3 -- "one job" --> pool
```

## How a job unfolds

```mermaid
sequenceDiagram
    autonumber
    participant P as Pipeline run
    participant A as Azure DevOps pool
    participant C as Controller
    participant S as Sandbox group
    participant W as Worker sandbox

    rect rgba(128, 128, 128, 0.10)
    Note over P,A: 1. Queue
    P->>A: Queue job (pool: ACA-Sandboxes)
    Note over A: Only the offline placeholder exists,<br/>so the job waits in the queue
    end

    rect rgba(59, 111, 214, 0.14)
    Note over C,W: 2. Provision: about one pass (25 s) + 20 s
    C->>C: Acquire blob lease
    C->>A: GET jobrequests, GET agents
    Note over C: pending=1, available=0, existing=0<br/>create = min(1 - 0, MAX - 0) = 1
    C->>S: Create sandbox from disk image,<br/>with ownership labels
    S-->>W: Boot a fresh microVM
    activate W
    C->>W: Set lifecycle + deny-default egress policy,<br/>wait until the proxy enforces it
    C->>W: exec azp-register (registration PAT on stdin only)
    W->>A: config.sh registers the agent (user azp)
    Note over W: PAT and registration logs deleted
    C->>W: exec azp-listen, detached
    end

    rect rgba(46, 139, 87, 0.14)
    Note over A,W: 3. Run exactly one job
    W->>A: run.sh --once: listener online
    A->>W: Assign job
    W->>A: Checkout, tasks, live logs, test results,<br/>artifacts, Cache@2, output variables
    W->>A: Job finished, run.sh exits, agent offline
    end

    rect rgba(200, 148, 0, 0.14)
    Note over C,W: 4. Retire: about 1 min, nothing survives the job
    C->>A: Pass N: disable agent
    C->>S: Pass N+1: delete sandbox
    S--xW: Sandbox destroyed
    deactivate W
    C->>A: Pass N+2: remove agent registration
    end

    Note over P,W: Pool back at zero workers (placeholder only). The next job gets a new sandbox.
```

A singleton orchestration runs one reconciliation, waits 15 seconds and
repeats (about one pass every 25 seconds when idle). The reconciler counts
unreceived, unfinished job requests and creates
`min(pending - available, max - existing)` workers. Every existing
sandbox, including those draining or being deleted, counts against the
cap. Workers are named `<prefix>-<epoch>-<8hex>` (default prefix
`aca-azp`) and labelled `controller`, `agent`, `created`, `role`. The
controller only touches resources that carry its own labels and name
prefix.

An offline placeholder agent (`<prefix>-placeholder`) is registered once
and its sandbox deleted, so Azure DevOps keeps queuing jobs for the pool
while no worker exists.

| Operation | Identity |
| --- | --- |
| Sandbox data plane | Function App system-assigned managed identity (Container Apps SandboxGroup Data Owner) |
| Key Vault references | Function App identity (Key Vault Secrets User) |
| Pull controller image | Function App identity (AcrPull) |
| Import agent disk image | Sandbox group system-assigned identity (AcrPull), hidden from every sandbox |
| Queue/agent management | `ado-controller-pat` (Agent Pools: Read & manage), never sent to a sandbox |
| Agent registration | `ado-agent-registration-pat`, sent on exec stdin only, never in process arguments, removed before the listener starts |
| Pipeline job | Native agent listener and job credentials |

A sandbox can by default get tokens for its group's managed identity.
The controller creates every sandbox with `identitySettings` set to
`None` for that identity, so jobs cannot use its `AcrPull` role, and
registers no agent unless the service confirms the setting. Do not
attach user-assigned identities to this group. The listener and job run
as the non-root `azp` user without sudo. Azure DevOps authentication is
independent of Azure: the Azure DevOps organization can be in a
different Entra tenant from the Azure subscription.

## Tech spec

| Part | Technology | Why |
| --- | --- | --- |
| Control loop | Durable Functions, .NET 10 isolated | A timer restarts the singleton orchestration if it ever stops. Durable timers and `ContinueAsNew` keep the loop running across restarts without growing history. The activity stops a hung pass after 6 minutes; the Python process stops itself slightly earlier. |
| Reconciler | Python 3.13 | The sandbox SDK ships for Python, with no .NET package on NuGet at the time of writing. It covers everything needed here: create, policies, exec streams and delete. |
| Scheduling rules | `policy.py`, no cloud dependencies | Scaling and retirement decisions are unit tested offline. |
| Worker | Official Linux Azure Pipelines agent, version and SHA-256 pinned | Existing pipelines run unchanged. |
| State | Azure Storage | Durable state, plus a blob lease so only one pass runs at a time. |
| Secrets and identity | Key Vault, managed identity | The controller uses its managed identity for sandboxes; job sandboxes get no Azure identity. |

**Why two languages?** The intent was to write the whole sample in .NET,
but there is no .NET sandbox SDK package yet. So the control loop is
.NET, and the reconciler, which needs the sandbox SDK, is Python. .NET
decides *when* a pass runs; Python decides *what* it does. The boundary
is one child process: exit code and sanitized JSON events out, no
credentials in Durable history. The cost is a second runtime in the
controller image.

**Planned:** once the .NET sandbox SDK is available, this sample is
planned to be provided fully in .NET. The reconciler moves into the
existing `ReconcilePool` activity; the architecture stays the same.

## What's in the box

```
12-azure-pipelines-agents/
├── README.md                this file
├── agent/                   worker disk image (built in ACR, imported as a sandbox disk image)
│   ├── Dockerfile           Ubuntu 24.04, .NET 10 SDK, Node 24, PowerShell, Git, pinned agent + SHA-256
│   ├── register.sh          one-shot registration as non-root azp; PAT read from stdin
│   └── listen.sh            single-use guard; run.sh --once as azp
├── controller/              Azure Functions custom container
│   ├── Controller.csproj    .NET 10 isolated worker + Durable Functions
│   ├── Program.cs
│   ├── Functions.cs         timer -> singleton orchestration -> ReconcilePool activity
│   ├── host.json            task hub, concurrency, no input/output tracing
│   ├── Dockerfile           Functions image + Python 3.13 venv (uv)
│   ├── requirements.txt
│   ├── reconcile.py         queue + agent + sandbox reconciliation
│   ├── policy.py            pure scheduling and retirement decisions
│   └── ado_auth.py          PAT (default) or same-tenant managed identity
├── infra/
│   ├── deploy.ps1           primary, re-runnable deployment (Windows PowerShell)
│   ├── deploy.sh            Bash alternative for a first deployment (no re-run checks)
│   ├── sandbox-group.bicep  sandbox group with system identity and hard count cap
│   └── alerts.ps1           Azure Monitor log alerts + PAT expiry check
└── tests/                   offline unit tests (no Azure, fake data)
```

## Prerequisites

| Requirement | Why |
| --- | --- |
| Azure subscription, `az login` | create resources and role assignments |
| Windows PowerShell 5.1+ | `infra/deploy.ps1` and `infra/alerts.ps1` |
| Azure DevOps organization, pool Administrator | create the pool and the two PATs |
| A free Azure DevOps **self-hosted parallel job** per concurrent worker | sandboxes add compute, not licensed parallelism |
| A [sandbox region](https://sandboxes.azure.com/docs/sandboxes/regions) | default `swedencentral` |

No Docker or WSL is needed; ACR Tasks build both images remotely.

## Deploy (Windows PowerShell)

Run the commands from this sample's directory.

1. **Azure DevOps pool.** Create an organization-level self-hosted pool
   (default name `ACA-Sandboxes`) that contains no other agents. Grant
   only the intended pipelines access. Copy the numeric
   **organization-level** pool ID from its URL.
2. **PATs.** Using a dedicated account with Administrator on **only**
   this pool, create two organization-scoped PATs with the scope
   *Agent Pools (Read & manage)* and the shortest practical expiry. Do
   not put token values in source, shell history, logs or YAML.
3. **Infrastructure.**

   ```powershell
   az account set --subscription "<subscription-id>"
   $env:SUFFIX = "<5-10 lowercase letters/digits>"   # makes resource names unique
   $env:ADO_ORG_URL = "https://dev.azure.com/<your-org>"
   $env:ADO_POOL_ID = "<org-level-pool-id>"
   $env:LOCATION = "swedencentral"
   $env:RG = "rg-aca-build-agents"
   $env:SBG = "sbg-ado-agents"
   # Optional: $env:ADO_POOL_NAME (ACA-Sandboxes), $env:CONTROLLER_PREFIX (aca-azp),
   #           $env:MAX_SANDBOXES (3), $env:TAG (v2)

   $tokens = $null; $errors = $null
   [System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path .\infra\deploy.ps1).Path, [ref]$tokens, [ref]$errors) | Out-Null
   if ($errors) { $errors; throw "PowerShell syntax validation failed." }
   .\infra\deploy.ps1
   ```

   The script creates or reuses the resource group, sandbox group (hard
   count cap `MAX_SANDBOXES`), ACR (`acaado<suffix>`), Storage, Key
   Vault (`kv-acaado-<suffix>`, Azure RBAC), a Linux EP1 plan and the
   Function App (`func-acaado-<suffix>`). It builds both images and
   assigns roles, then leaves the Function App **stopped**.

   It can be re-run after a partial failure with the same variables:
   - A failed Azure CLI read stops the script; it is never treated as a
     missing resource.
   - Existing resources are validated (location, Key Vault RBAC mode,
     Linux EP1 plan) and reused, never recreated.
   - An image tag that already exists in ACR is not rebuilt. Set
     `$env:TAG = "v3"` (and so on) to publish a new build.
   - Role assignments are created only when missing.
   - App settings are merged, so `SANDBOX_DISK_ID` survives. Existing
     values of `EGRESS_HOSTS`, `EGRESS_MODE`, `IDLE_SECONDS`,
     `MAX_LIFETIME_SECONDS`, `SANDBOX_CPU` and `SANDBOX_MEMORY` are kept
     too, unless you set an environment variable with the same name.
   - A **running** controller is not touched unless
     `$env:ALLOW_CONTROLLER_STOP = "1"` is set, after draining live jobs.

   Keep `CONTROLLER_PREFIX` stable for a deployment: workers and the
   placeholder registered under an old prefix are not cleaned up after
   it changes.
4. **Secrets.** Create `ado-controller-pat` and
   `ado-agent-registration-pat` in `kv-acaado-<suffix>` (the operator may
   need Key Vault Secrets Officer). Set each secret's expiry date to the
   PAT's expiry, so `infra/alerts.ps1` can report it:

   ```powershell
   foreach ($n in 'ado-controller-pat','ado-agent-registration-pat') {
     $s = Read-Host "PAT for $n" -AsSecureString
     $f = New-TemporaryFile
     try {
       [IO.File]::WriteAllText($f, [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)))
       az keyvault secret set --vault-name "kv-acaado-$($env:SUFFIX)" -n $n --file $f --expires "<yyyy-mm-ddT00:00:00Z>" -o none
     } finally { Remove-Item $f -Force }
   }
   ```

5. **Disk image.** In <https://sandboxes.azure.com>, open the sandbox
   group, go to **Disk images**, then **Create**. Use
   `acaado<suffix>.azurecr.io/azp-agent:<tag>` with the sandbox group's
   system-assigned identity, wait for **Ready**, and copy the disk image
   ID. It is a reusable image, not a running sandbox.
6. **Start the controller.**

   ```powershell
   $RG = $env:RG; $App = "func-acaado-$($env:SUFFIX)"
   az functionapp config appsettings set -g $RG -n $App --settings "SANDBOX_DISK_ID=<disk-image-id>" -o none
   az functionapp start -g $RG -n $App
   ```

   Within a minute the offline `<prefix>-placeholder` agent appears in
   the pool and the sandbox group holds zero workers. If Key Vault
   references fail, check **Configuration > Key Vault references** on the
   Function App; RBAC propagation can take minutes.
7. **Alerts.** See [Monitoring and alerts](#monitoring-and-alerts).
8. **Pipelines.** In each build job, replace only the hosted image
   selection. Parallel jobs each get their own sandbox:

   ```yaml
   jobs:
     - job: Build
       pool:
         name: ACA-Sandboxes
       timeoutInMinutes: 60
       steps:
         - script: dotnet --info
     - job: Test
       pool:
         name: ACA-Sandboxes
       timeoutInMinutes: 60
       steps:
         - script: node --version
   ```

   Keep deployment jobs on their existing trusted pool.

## Measured results

These numbers predate the hardening listed under
[Tests and validation](#tests-and-validation). Reference deployment in
Sweden Central, `MAX_SANDBOXES=3`, `4000m` CPU /
`8192Mi` per sandbox. Each pipeline run had three parallel jobs (version
calculation with GitVersion, a .NET build and test, an Angular
lint/build/test). Measured from controller telemetry on 2026-12-16,
08:56-14:31 UTC:

| Metric | Result |
| --- | --- |
| Workers created / removed | 87 / 87 (one per job; no sandbox reused) |
| Peak concurrent sandboxes | 3, with up to 6 jobs queued; extra jobs waited for a free slot |
| Reconciliation failures | 0 |
| Worker lifetime (provisioned to registration removed), includes the job | min 1.7, median 4.2, p90 5.1, max 6.0 min |
| Retirement (agent disabled to registration removed) | median 1.0, p90 1.35 min |
| Provisioning cost per reconciliation pass | about 20 s added to the pass (idle pass interval median 26 s; a pass that creates 1-3 workers, 45 s); workers in one pass are created in parallel |
| Return to idle | zero worker sandboxes, placeholder only |

A queued job therefore starts within roughly one reconciliation pass plus
about 20 s of provisioning when a slot is free. When all slots are busy,
it also waits for a finished worker's retirement (about a minute).
Pipeline run time depends on your jobs; compare it against your current
Microsoft-hosted or Managed DevOps Pools baseline on the same pipeline.

## Updating the agent image

Images and disk images are immutable; publish a new tag for every change.

```powershell
Push-Location .\agent
try { az acr build -r "acaado$($env:SUFFIX)" -t azp-agent:v3 -f Dockerfile . } finally { Pop-Location }
```

Import `acaado<suffix>.azurecr.io/azp-agent:v3` as a new disk image
(step 5 above), wait for **Ready**, then point the controller at it:

```powershell
az functionapp config appsettings set -g $env:RG -n "func-acaado-$($env:SUFFIX)" --settings "SANDBOX_DISK_ID=<new-disk-image-id>" -o none
```

The settings change restarts the Function App. Make the change while no
jobs are queued or running: a restart pauses provisioning and cleanup for
about a minute. Running workers keep their old image; new workers use the new
disk. Keep the previous disk image until the new one has passed a
pipeline run; rolling back is the same command with the old ID.

Then refresh the placeholder. Azure DevOps matches job demands against
its capabilities while no worker exists, and it still advertises the old
image's tools. With the pool drained, delete the offline
`<prefix>-placeholder` agent in the pool; the controller registers a new
one from the current disk image on its next pass. Do the same after a
rollback.

The controller image is updated the same way: run `deploy.ps1` with a
new `$env:TAG` and `$env:ALLOW_CONTROLLER_STOP = "1"` after draining.
The script leaves the controller stopped, so start it again afterwards,
or queued jobs get no workers:

```powershell
az functionapp start -g $env:RG -n "func-acaado-$($env:SUFFIX)"
```

## Monitoring and alerts

The controller writes one sanitized JSON event per action to Application
Insights `traces`: `inventory`, `pool-state`, `agent-provisioned`,
`agent-draining`, `sandbox-delete-requested`, `sandbox-delete-failed`,
`cleanup-failed`,
`agent-removed`, `agents-unavailable`, `queue-unavailable`,
`bootstrap-incomplete`, `lease-busy`, `reconcile-error`. Successful passes are logged
as `Pool reconciliation: ...` and failed passes as
`Reconciliation failed: ...`. Failure events carry the error type and,
when there is one, the HTTP status. A missing setting or an unresolved
Key Vault reference is reported as `ConfigError` with the setting's
name, never its value.

`infra/alerts.ps1` creates an action group (email) and three log alert
rules on the Function App's Application Insights. Enable Application
Insights on the Function App first; `deploy.ps1` does not create it.

| Rule | Fires when |
| --- | --- |
| `alert-acaado-<suffix>-heartbeat` (Sev 1) | no successful reconciliation in 15 minutes (skipped `lease-busy` passes do not count): controller stopped or crashed, lease stuck, Key Vault reference broken, controller PAT expired or revoked |
| `alert-acaado-<suffix>-errors` (Sev 2) | 3+ failed reconciliations or queue-API failures in 15 minutes, for example an expired registration PAT (`bootstrap-incomplete`) |
| `alert-acaado-<suffix>-worker-lifetime` (Sev 2) | the controller still sees a sandbox older than 80 minutes: the 75-minute hard cutoff or cleanup failed (orphan or stuck sandbox) |

```powershell
$env:ALERT_EMAIL = "<ops-mailbox>"   # or $env:ALERT_ACTION_GROUP_ID = "<existing action group resource id>"
.\infra\alerts.ps1
```

The script is safe to re-run. An existing action group is reused
unchanged, and the rules are updated in place. Each log alert rule has a
small monthly Azure Monitor charge.

The script also reads the **expiry metadata** (never the values) of both
Key Vault secrets and warns when an expiry date is missing or within 30
days. Azure Monitor cannot see Azure DevOps PAT expiry directly; Azure
DevOps also emails the PAT owner before expiry.

**PAT rotation:**

1. Create a new PAT with the same scope.
2. Update the Key Vault secret with the new value and its new `--expires` date.
3. Restart the Function App while idle, so the Key Vault references resolve the new version.
4. Confirm a successful `pool-state` pass, then revoke the old PAT.

## Rollback

To move pipelines back, revert the job `pool:` to the previous
Microsoft-hosted or self-hosted selection (for example
`vmImage: ubuntu-latest`). Queued jobs then no longer target the pool,
and the controller returns it to zero workers on its own.

To pause the pool itself, wait until no job is running and then stop the
controller:

```powershell
az functionapp stop -g $env:RG -n "func-acaado-$($env:SUFFIX)"
```

While it is stopped, jobs that target the pool stay queued, and finished
workers are not cleaned up. Do not stop it while workers are running.

## Networking and trust

`EGRESS_MODE=allowlist` (default) applies a deny-by-default egress policy
with one allow rule per host in `EGRESS_HOSTS`, before agent
registration. Policies propagate asynchronously, so the controller waits
until the proxy answers 403 for `example.com`, its decision log shows
that denial, and `dev.azure.com` still works; otherwise it registers no
agent. Keep `example.com` out
of the allowlist. The baseline list covers Azure DevOps, public NuGet/npm and
tool installers. Add exactly the hosts you need for private feeds, test
dependencies and artifact locations.

The policy uses `trafficInspection: Full`. The sandbox egress proxy
terminates and re-signs HTTPS, and its CA is in the image's system trust
store:

- OpenSSL-based tools (.NET, git, curl) trust it directly.
- Node.js, which runs pipeline task handlers and npm, only trusts its
  bundled CAs. `agent/listen.sh` therefore starts the listener with
  `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE`
  pointing at the system bundle. Without them, tasks such as
  `UseDotNet@2` and `UseNode@1` fail with
  `unable to get local issuer certificate`.

An HTTP host allowlist does not by itself restrict every transport;
verify TCP/UDP/TDS behaviour separately. `EGRESS_MODE=trusted-open`
skips the policy. Use it only for explicitly trusted workloads, record
that decision, and do not treat it as isolation for hostile PRs.

The image has no Chromium, Docker or container engine. Browser tests and
Testcontainers need separately validated support. `Cache@2` uses the
Azure DevOps remote cache; nothing persists on worker disks.

**Trusted jobs only.** Job code runs as the same UID as the agent and can
read that agent's own native credentials. The one-job-per-sandbox
guarantee holds for normal jobs, but a malicious job could start its own
listener with those credentials and accept another job before the
controller retires the agent. MicroVM isolation alone does not make
arbitrary malicious PRs safe:

- Use repository-scoped job authorization.
- Limit service connections and pool permissions.
- Keep deployment credentials out of PR jobs.
- Use separate pools for separate trust boundaries.

## Scheduling and cleanup

- **Queue.** Pending work comes from
  `GET /_apis/distributedtask/pools/{poolId}/jobrequests?completedRequestCount=0`
  (undocumented, as used by KEDA). Agents are listed with their assigned
  and last completed request.
- **Licensing.** Azure DevOps still enforces the organization's
  self-hosted parallel-job entitlement. A single homogeneous pool is
  assumed, and the placeholder must match worker capabilities.
- **Retirement.** A finished or idle worker is disabled first. A later
  pass deletes its sandbox once the agent is not busy, and a pass after
  that removes the registration once the sandbox has disappeared. The
  sandbox counts against the cap until then. The listener is never
  restarted, so a sandbox never runs a second job unless a job is
  malicious (see [Networking and trust](#networking-and-trust)).
- **Failures.** A failed bootstrap is retired after `IDLE_SECONDS`
  (300). The hard lifetime (`MAX_LIFETIME_SECONDS`, 75 min) is an
  emergency cutoff even for a stuck job; Azure DevOps reports a lost
  agent. Set pipeline job timeouts below it (60 min). A cleanup request
  that fails does not stop the rest of the cleanup, but the pass is
  reported as failed. A worker that is still offline 90 seconds after
  its creation no longer counts as available, so queued jobs get a
  replacement if a slot is free.
- **Sandbox lifecycle.** Auto-suspend is disabled for workers, because
  listener traffic may not count as activity. Stopped sandboxes
  auto-delete.
- **Serialization.** A renewable blob lease serializes reconciliations
  across duplicate activity deliveries. The controller stops making
  changes before a lease it cannot renew would expire, and the Python
  process ends itself after 5.5 minutes so a hung pass cannot hold the
  lease. The sandbox group's hard count
  limit is a second guard against exceeding the cap.
- **Outages.** If the Azure DevOps queue API is unavailable, cleanup
  still proceeds but no new workers are created. If the agents API is
  also unavailable, the controller cannot tell which workers are busy: it
  deletes only sandboxes past the hard lifetime and leaves the rest. A controller
  or platform outage delays cleanup until recovery, and the heartbeat
  alert reports it. A separately hosted cleanup watchdog is not part of
  this sample.

## Cost

Workers scale to zero, but the deployment does not cost zero while idle:

- The EP1 Functions plan bills its minimum instance continuously.
- Storage, ACR (Basic), Key Vault operations, Application Insights
  ingestion and alert rules add smaller charges.
- Sandbox execution is billed per sandbox while it runs, which was a few
  minutes per job in the measured pipeline.

## Tests and validation

Offline unit tests (no Azure, fake data). From this sample's directory:

```bash
uv run --no-project --python 3.13 --with-requirements controller/requirements.txt python -m unittest discover -s tests -v
```

`tests/test_egress.py` validates the egress policy against the real SDK
models, and `tests/test_reconcile.py` runs the reconciler against fakes.
Both are skipped only when the SDK is not installed. Other checks:

```bash
dotnet build controller/Controller.csproj -c Release
bash -n agent/register.sh agent/listen.sh infra/deploy.sh
```

Validated live in the reference deployment:

- Resumable deployment and both image builds.
- Disk image import, Key Vault references and placeholder bootstrap.
- Scale from zero, the three-worker cap under backlog, one job per
  sandbox, retirement and return to idle.

Not yet validated; check before broad rollout:

- The hardening added after the measured run: identity hidden from
  sandboxes, egress enforcement probe, PAT handover on stdin, lease and
  pass deadlines, cleanup during outages, the updated alert queries, and
  the stricter existence checks in `infra/deploy.ps1`.
- Cancellation mid-job, controller restart during running jobs, and boot
  failures under load.
- Lease loss and long Azure DevOps API outages.
- That the registration PAT is absent from the job environment and logs,
  tested from inside a job.
- Non-HTTP egress.
- `infra/deploy.sh` (the PowerShell script is the validated path).

The SDK and APIs are preview or undocumented and may change. Pin
versions and re-run the checks after upgrades.

## Tear down

Drain jobs and stop the controller first, then delete the resource group.
Also delete the pool's agent registrations (including the placeholder)
in Azure DevOps and revoke both PATs.

```powershell
az functionapp stop -g $env:RG -n "func-acaado-$($env:SUFFIX)"
az group delete -n $env:RG
```

Key Vault soft delete keeps `kv-acaado-<suffix>` recoverable for its
retention period, so the same name cannot be reused until it is purged.

## References

- Disk images: <https://sandboxes.azure.com/docs/sandboxes/disk-images>
- Lifecycle: <https://sandboxes.azure.com/docs/sandboxes/sandbox/lifecycle>
- Egress: <https://sandboxes.azure.com/docs/sandboxes/sandbox/egress>
- Python SDK: <https://pypi.org/project/azure-containerapps-sandbox/1.0.0b2/>
- Linux agent: <https://learn.microsoft.com/azure/devops/pipelines/agents/linux-agent?wt.mc_id=MVP_395548>
- KEDA Azure Pipelines scaler: <https://keda.sh/docs/2.22/scalers/azure-pipelines/>
- PATs: <https://learn.microsoft.com/azure/devops/organizations/accounts/use-personal-access-tokens-to-authenticate?wt.mc_id=MVP_395548>
- Durable Functions .NET isolated: <https://learn.microsoft.com/azure/durable-task/durable-functions/durable-functions-dotnet-isolated-overview?wt.mc_id=MVP_395548>
- ACA Jobs agent pattern (alternative): <https://learn.microsoft.com/azure/container-apps/tutorial-ci-cd-runners-jobs?wt.mc_id=MVP_395548>
