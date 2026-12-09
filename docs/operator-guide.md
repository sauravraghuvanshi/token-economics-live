# Token Economics Live operator guide

[Back to the README](../README.md) · [Current live results](../README.md#hosted-verification--26-november-2026-v64)

## Azure configuration and deployment

The [hosted demo](https://app-tokecon-q7yxpkuusfxba.azurewebsites.net/) runs in
**West US 3**. For a new environment, confirm App Service quota and model
availability in your approved region before provisioning.

Requires Azure CLI, Azure Developer CLI (`azd`), a subscription, and permission
to provision the resources and assign roles at their scopes. Sign in as the
operator using `az login` and `azd auth login`. For local Live runs you also need
Foundry User on the account and, if required for Decision, Cognitive Services
User. No model API key is used.

### 1. Configure Foundry and the target subscription

Use the approved subscription, location and Foundry account. Locate the exact
model versions and deployments listed in the [specification](../Instruction.md)
before provisioning. Set `DEPLOY_MODELS=true` **only** after checking that the
five deployment names are unused and that you have quota. Leave it `false` to
reuse five existing deployments; set their names via the variables in
[`.env.example`](../.env.example). The default deploys no new Foundry account.
`CREATE_FOUNDRY=true` opts into a separate account and project plus five deployments.

```powershell
$sub = '<approved subscription ID>'
azd env new tokecon-demo --no-prompt
azd env set AZURE_SUBSCRIPTION_ID $sub
azd env set AZURE_LOCATION '<approved region>'
azd env set FOUNDRY_RESOURCE_ID '<existing account ARM resource ID>'
azd env set FOUNDRY_ENDPOINT 'https://<resource>.services.ai.azure.com'
azd env set FOUNDRY_PROJECT_ENDPOINT 'https://<resource>.services.ai.azure.com/api/projects/<project>'
azd env set AZURE_OPENAI_BASE_URL 'https://<resource>.openai.azure.com/openai/v1/'
azd env set FOUNDRY_USER_ROLE_ID (az role definition list --subscription $sub --name 'Foundry User' --query '[0].name' -o tsv)
azd env set VAULT_SECRETS_USER_ROLE_ID (az role definition list --subscription $sub --name 'Key Vault Secrets User' --query '[0].name' -o tsv)
azd env set MONITORING_PUBLISHER_ROLE_ID (az role definition list --subscription $sub --name 'Monitoring Metrics Publisher' --query '[0].name' -o tsv)
```

Look up `Azure AI User` if the renamed `Foundry User` is not present. Set
`COGNITIVE_SERVICES_USER_ROLE_ID` by the same lookup if the Decision endpoint
requires it. For a new environment, the template uses **Balanced**, with the
selected Luna and GPT-6.1 Sol (`2026-09-29`) in the router. Guided requests
can narrow the deployed pool, not add models. `SMALL_MODEL_FAMILY` defaults
to `gpt-6-luna` (`2026-09-22`); `gpt-5.6-luna` (`2026-07-09`) is the only
alternative. Set `azd env set SMALL_MODEL_FAMILY 'gpt-5.6-luna'` to choose it.
If the deployment has a custom name, set `SUPPORT_SMALL_DEPLOYMENT` to that
alias in the azd environment; the template sets **both** deployment settings
to it and keeps the separate family. Do not use the provisioning template to
modify an existing router or upgrade a live site.

Calibrate `NAIVE_SIMILARITY_THRESHOLD` and `TIGHT_KILL_SWITCH_USD` for the
deployment before running the full acceptance matrix. See the [live dry-run
checklist](#verify-real-usage-and-dry-run-the-demo) for the values used here.

### 2. Provision hosting

In PowerShell 7, enter the operator-approved random demo code (16+ characters)
at a masked prompt. The secure Bicep parameter seeds the Key Vault secret, and
the app setting contains only the Key Vault reference. Do not put the value in
Git, a shell command argument, or build logs.

```powershell
$env:DEMO_ACCESS_CODE = Read-Host -MaskInput 'Demo access code'
try {
    azd provision --no-prompt
} finally {
    Remove-Item Env:\DEMO_ACCESS_CODE -ErrorAction SilentlyContinue
}
```

### 3. Publish the agents and app

For a new environment, publish the agents before deploying the web package.
Use the configured Luna deployment name and the project endpoint and directory
returned by Azure (the provision step also exports `FOUNDRY_PROJECT_ENDPOINT`):

```powershell
$env:SMALL_MODEL_FAMILY = 'gpt-6-luna' # Or gpt-5.6-luna
$env:SMALL_DEPLOYMENT = $env:SUPPORT_SMALL_DEPLOYMENT = $env:SMALL_MODEL_FAMILY # Or the verified deployment alias
python -m scripts.sync_agents --project-endpoint '<confirmed project endpoint>' --tenant-id '<directory ID>' --apply
azd deploy web --no-prompt
```

Find the [named Prompt Agents](../README.md#foundry-agents) in your project.
The server pins each active version and checks the `agent_reference` returned
by Foundry. The app can recover an omitted subtotal from a single printed
field only when the line amounts and total
independently agree. On a later attempt it recalculates derived amounts only if
another extraction confirms the printed inputs. The validator and Decision reviewer
still have to pass; Inspect shows raw extraction and arithmetic evidence
separately. Use `scripts.sync_agents` without `--apply` to verify the live
definitions without editing them. For local Live runs in a nondefault Azure
directory, set `AZURE_TENANT_ID` to use an explicit Azure CLI credential.

<a id="upgrade-an-existing-demo-to-gpt-6-luna"></a>

### Cut over an existing demo to an approved Luna

Use the signed-in **human operator's** PowerShell 7.4+ session, Azure CLI and
the release checkout's Python environment (`-Python` overrides the Windows
venv path). Use a maintenance window: do not run another rollout, deployment
edit, or agent publication concurrently. The operator needs existing access to
read the site settings, model deployments and agents; staging needs the
corresponding narrowly scoped writes, and creation needs subscription quota
visibility. Applying needs permission to update this site's settings. **Do not
give these privileges to the publishing workflow or app identity.** This is
not `azd provision`; no accounts, role grants or sign-in changes are made.

1. **Preview (no writes or inference).** From the repository root:

   ```powershell
   $target = @{ Subscription = '<subscription ID>'; ResourceGroup = '<site group>'; WebApp = '<site name>' }
   # If the Foundry account is in another group in this subscription:
   # $target.FoundryResourceGroup = '<Foundry group>'
   .\scripts\activate-luna.ps1 @target
   ```

   The command inspects the actual configured account, router subset, six
   named agents and healthy Global Standard/OpenAI deployments. It prefers
   exact `gpt-6-luna` `2026-09-22`, then existing `gpt-5.6-luna` `2026-07-09`,
   **before** proposing to create anything. It respects any existing compatible
   Luna agent binding. Review the printed family and alias and pin them for
   the rest of the operation. For example:

   ```powershell
   $profile = @{ LunaFamily = 'gpt-6-luna'; LunaDeployment = 'gpt-6-luna' }
   # Alternative example: @{ LunaFamily = 'gpt-5.6-luna'; LunaDeployment = 'routine-west' }
   .\scripts\activate-luna.ps1 @target @profile
   ```

   **If the playground answers but the preview says `create (capacity not authorized)`:**
   `Selected OpenAI ...` describes the requested profile, not a deployment
   discovery result. `-LunaDeployment` filters by the **deployment alias**, not
   just the model family. List the actual deployments in the app's account:

   ```powershell
   az cognitiveservices account deployment list --subscription $target.Subscription `
       --resource-group rg-tokecon-demo --name ai-tokecon-q7yxpkuusfxba `
       --query "[?properties.model.name=='gpt-6-luna'].{alias:name,version:properties.model.version,sku:sku.name,units:sku.capacity,state:properties.provisioningState}" -o json
   ```

   Reuse a healthy matching Global Standard alias, even when it isn't named
   `gpt-6-luna`. To let the preview discover it, specify `-LunaFamily gpt-6-luna`
   without `-LunaDeployment`. If a known alias is missing from the list, check it
   directly with `az cognitiveservices account deployment show` before allocating
   capacity. A permission error is **not** evidence that the deployment is absent.
   [West US 3 Instant access](https://learn.microsoft.com/azure/foundry/concepts/instant-models)
   also allows playground and SDK calls by model name without a named deployment.
   This cutover requires a pinned ARM deployment. If none exists, choose a
   **distinct unused alias**, for example `tokecon-luna`, and approve capacity
   explicitly in step 2. Available quota alone does not allocate those units.

2. **Stage Foundry only.** No build marker or healthy `/readyz` is required;
   this can be done **before publishing the strict app**, or while it is
   correctly returning 503. The strict release never calls a legacy GPT-4.1
   deployment setting; it tries the canonical selected Luna instead. Until a
   real Luna response is verified, Luna-dependent runs remain blocked. Other
   verified frontier-only modes and historical receipts remain available.
   With an existing approved deployment:

   ```powershell
   .\scripts\activate-luna.ps1 @target @profile -Stage
   ```

   If the selected alias is missing, choose an unused name and an explicitly
   approved number of **capacity units**, not TPM (example: 10). First preview
   that allocation, then use the same command with `-Stage`:

   ```powershell
   $profile = @{ LunaFamily = 'gpt-6-luna'; LunaDeployment = 'tokecon-luna' } # New alias only
   .\scripts\activate-luna.ps1 @target @profile -Capacity 10
   .\scripts\activate-luna.ps1 @target @profile -Capacity 10 -Stage
   ```

   A stage can create **one** missing pinned deployment (1–30 units; no
   resizing), append only missing Luna/Sol entries to the existing dedicated
   `model-router` `2025-11-18`, and create missing members of the six-agent
   catalog. Creation checks [regional available capacity and free subscription
   quota](https://learn.microsoft.com/azure/foundry/openai/how-to/quota#programmatically-check-quota-and-capacity);
   neither reserves capacity. If unavailable, preview the other approved family
   or stop. Existing deployments must be running, on the pinned version, with
   no spillover target. A newly created deployment uses the account's default
   guardrail; if your policy requires a custom one, use an appropriately
   preconfigured deployment instead.

   The [router update uses the management API's complete PUT body](https://learn.microsoft.com/azure/foundry/openai/how-to/model-router-configure#route-to-a-subset-of-models):
   same SKU/capacity, filters, mode, tags and prior entries; it re-reads the
   deployment, sends `If-Match`, and verifies the result. It never replaces an
   implicit full pool with a smaller one. If the separately managed Sol or
   dedicated router is missing, have the resource owner supply the existing
   app's pinned Sol and a dedicated, explicitly configured router before
   proceeding; do not repurpose a shared router. Allow up to five minutes for
   pool propagation. Shared consumers of this router can see the added models.

   Both families use **the same six distinct agent names**, including
   `tokecon-support-lever-luna`, `tokecon-invoice-baseline-luna` and
   `tokecon-invoice-lever-luna`. Existing definitions must match the checkout.
   The stage **never** publishes versions over existing names, including the
   three shared frontier/router agents. If the Luna names are bound to another
   approved profile, keep that compatible alias or coordinate an isolated
   project for migration. Do not run `sync_agents --apply` against those
   shared names. A failed stage can leave additive resources in place;
   inspect them and re-preview. A successful stage is **not a live cutover**.

3. **Release the code, then switch the site.** Use a clean checkout of the
   revision actually being published. Once `/static/build.json` serves its
   SHA, do not wait for the CI readiness check to turn green: the strict app
   may need the switch first. Apply the staged profile from the operator shell:

   ```powershell
   .\scripts\activate-luna.ps1 @target @profile -Apply
   ```

   Apply performs no Foundry writes. It rechecks the model, deployed pool
   and all six agent definitions, then changes only `SMALL_DEPLOYMENT`,
   `SUPPORT_SMALL_DEPLOYMENT` and `SMALL_MODEL_FAMILY` together and reads them
   back. Changing settings restarts the app and runs its real (billable)
   startup probes. Success requires the serving SHA before and after, HTTP
   200 Live `/readyz` for that workload, **both** `support_small_model` and
   `invoice_model` equal to the selected family, and a real `mr-01` routine
   support receipt from its matching versioned Luna agent. The readiness
   gate also probes guided routing and both invoice agents. Run the signed-in
   receipt check for a routine request, a hard request and an invoice retry:
   expect the chosen Luna, Sol and the chosen Luna, respectively.

   On failure, do not report the site ready. Inspect the signed-in `/api/status`,
   deployment state/pool, App Service logs and build marker. If settings were
   already correct but startup probes ran before staging finished, use the
   authorized status refresh or restart the site in the change window
   (`az webapp restart --subscription $target.Subscription -g $target.ResourceGroup -n $target.WebApp`),
   then repeat `-Apply`. A blocked CI check can be rerun after operator
   verification. Recovery is to repair the selected profile or verify another
   approved Luna, **never** switch back to GPT-4.1(-mini). Keep old receipts,
   recordings and spend data unchanged; they are not Luna evidence.

### Current live profile: GPT-5.6-Luna

The hosted demo (`app-tokecon-q7yxpkuusfxba`) now runs **GPT-5.6-Luna**
(`2026-07-09`) for routine support, both invoice lanes and retries. GPT-6.1 Sol
still answers hard support questions. The cutover was done in place, keeping
the six agent names:

| Item | Value |
|---|---|
| Luna deployment | `tokecon-luna56`, Global Standard, 400 units, `NoAutoUpgrade` |
| Router | `model-router` `2025-11-18` subset now also lists `gpt-5.6-luna` `2026-07-09` |
| Agents on `tokecon-luna56` | v2 of `tokecon-support-lever-luna`, `tokecon-invoice-baseline-luna`, `tokecon-invoice-lever-luna`, `tokecon-routing-luna-none` |
| App settings | `SMALL_DEPLOYMENT` = `SUPPORT_SMALL_DEPLOYMENT` = `tokecon-luna56`, `SMALL_MODEL_FAMILY` = `gpt-5.6-luna`, `TIGHT_KILL_SWITCH_USD` = `0.00015` |
| azd environment | `SMALL_MODEL_FAMILY`, `SUPPORT_SMALL_DEPLOYMENT` and `TIGHT_KILL_SWITCH_USD` set to the same values |

GPT-5.6-Luna list prices are twice GPT-6-Luna's ($0.20 / $1.20 per million
input / output tokens, versus $0.10 / $0.50), so a routine answer costs more
but returns faster. The Scoreboard starts a fresh benchmark because its
signature includes the Luna family. Older replays remain GPT-6-Luna evidence.
After the router subset changes, guided routing can report
`Foundry rejected a request parameter` for a few minutes. Wait for the pool to
propagate, then restart the site or use the signed-in status refresh.

To roll back, keep `tokecon-luna` (GPT-6-Luna) in place, publish new versions
of the four Luna-bound agents against it, then switch the settings back:

```powershell
$env:SMALL_MODEL_FAMILY = 'gpt-6-luna'
$env:SMALL_DEPLOYMENT = $env:SUPPORT_SMALL_DEPLOYMENT = 'tokecon-luna'
python -m scripts.sync_agents --project-endpoint '<project endpoint>' --tenant-id '<directory ID>' --apply
python -m scripts.sync_agents --routing-budgets --small-deployment tokecon-luna --project-endpoint '<project endpoint>' --apply
az webapp config appsettings set --subscription '<subscription ID>' -g rg-tokecon-demo -n app-tokecon-q7yxpkuusfxba `
    --settings SMALL_DEPLOYMENT=tokecon-luna SUPPORT_SMALL_DEPLOYMENT=tokecon-luna SMALL_MODEL_FAMILY=gpt-6-luna TIGHT_KILL_SWITCH_USD=0.00025
azd env set SMALL_MODEL_FAMILY gpt-6-luna; azd env set SUPPORT_SMALL_DEPLOYMENT tokecon-luna; azd env set TIGHT_KILL_SWITCH_USD 0.00025
```

Do not rerun `azd provision` against this site to change the model: the
template sets the Luna deployment to 30 units and replaces the router subset.

## Microsoft sign-in for the hosted demo

The Azure App Service gate uses the real Microsoft Entra account picker.
It allows identities in the subscription's directory, including invited
guests, and keeps the separate access code for paid runs. Local Fake and
offline Replay don't use Entra sign-in.

1. Deploy the application release that serves `/readyz` before changing the
   sign-in settings. Wait for the GitHub Actions release to pass.
2. From PowerShell 7.4+ in this checkout, sign in with Azure CLI on an
   approved workstation and select the target subscription. Use an account
   permitted to create an Entra app registration and its federated credential,
   create and attach a user-assigned managed identity, and update this site.
3. During a break between demos, run the setup and review the Azure What-If
   before approving the final change:

   ```powershell
   .\scripts\enable_demo_sign_in.ps1 -SubscriptionId '<approved subscription ID>' `
       -ResourceGroup '<existing App Service resource group>' -WebAppName '<existing App Service name>'
   ```

The script registers a dedicated single-tenant app with one HTTPS callback,
attaches a separate identity for its passwordless client assertion, and
preserves the system-assigned identity for Foundry and Key Vault. No Graph
permissions are granted to the sign-in app, and the GitHub publishing identity
does not change. The script prepares the identity and app settings before the
final approval; changing the settings restarts the app. The What-If covers
only the existing site's authentication settings. Do not reprovision the
site to enable sign-in.

Open the site in a new browser session and confirm Microsoft prompts for an
account. After sign-in, confirm the presenter loads, Replay works without the
demo code, and Run still asks for the code. Without a session, `/` must redirect
a browser, while `/api/config`, `/api/scoreboard`, and `/api/demo` must not return data. Only
`/healthz`, `/readyz`, and `/static/build.json` bypass the gate.
Use `/.auth/logout` to end the App Service session.

Keep the presenter's `Referrer-Policy: same-origin`: App Service checks
the browser's origin and referrer on signed-in POSTs. This policy keeps
referrers for requests to the demo without sending them to other sites.

If the callback fails, inspect the Entra sign-in logs and verify the app
registration, exact callback, managed identity, and federated credential
match. To roll back a failed initial cutover, an authorized site operator can
choose **Allow unauthenticated access** in App Service **Authentication >
Edit authentication settings**. The paid-run access code still applies.

## Hosted access and readiness

The managed identity reaches the vault through VNet integration and a private
endpoint. Public vault access remains disabled. To verify hosted sign-in
without running paid inference, leave `DEMO_ACCESS_CODE` unset and run:

```powershell
.\.venv\Scripts\python.exe -m scripts.browser_test --base-url 'https://app-tokecon-q7yxpkuusfxba.azurewebsites.net' --source live --channel msedge --sign-in
```

The check prompts for sign-in, holds the App Service session in memory, and
verifies the Demo Mode landing, Self-Drive Scoreboard, and the access-code prompt without
starting a paid run. With a code, it also runs Prompt caching and the combined
comparison once, checks Foundry receipts and invoice attempt limits, prints the
observed cohort results and unit costs, and verifies combined replay.

For a paid browser check, use the
`demo-access-code` secret in the deployment's vault from an authorized
account on the private network. On the original Windows account, the local
encrypted copy is `.azure\tokecon-demo\demo-access-code.dpapi`. Decrypt it only
into the PowerShell 7 process environment:

```powershell
$url = 'https://app-tokecon-q7yxpkuusfxba.azurewebsites.net'
$code = ConvertTo-SecureString (Get-Content -Raw '.azure\tokecon-demo\demo-access-code.dpapi').Trim()
try {
    $env:DEMO_ACCESS_CODE = ConvertFrom-SecureString $code -AsPlainText
    .\.venv\Scripts\python.exe -m scripts.browser_test --base-url $url --source live --channel msedge --sign-in
} finally {
    Remove-Item Env:\DEMO_ACCESS_CODE -ErrorAction SilentlyContinue
    $code.Dispose()
}
```

For a manual run, enter the code in the app's access dialog after selecting
**Run**. Use only a private terminal or the vault to retrieve the value.
Don't put it in chat or on a slide. Replay doesn't require the code.

For ten latency samples per lever in **each** view, keep the
`DEMO_ACCESS_CODE` setup above and run this command in the `try` block:

```powershell
.\.venv\Scripts\python.exe -m scripts.browser_test --base-url $url --source live --channel msedge --sign-in `
    --latency-rounds 10 --latency-report .data\lever-latency-live.json
```

The report contains 80 individual comparisons of the four recommended
strategies, their run IDs, lane latencies and pass counts. It checks that both
views use the same measurements and fails if a run ties, slows down, or loses
quality. It does not rerun or discard a bad sample. Hosted runs use the existing
rolling-hour spend cap and may require several budget windows; if the app
rejects a run with 429, repeat the command with the same report after the
budget recovers. To exercise the same checks without inference, use the local
Fake server with `--source fake --latency-rounds 10` and a separate report.
Fake timings are fixtures, not Azure latency evidence.

For the **two routing strategies only**, run this paid check from an authorized
operator workstation. It uses `DEMO_ACCESS_CODE` from the process environment
or a hidden terminal prompt (never a command argument). If the viewer gate
challenges the site, complete the normal Microsoft sign-in in the browser.

```powershell
.\.venv\Scripts\python.exe -m scripts.smoke_test --base-url $url --routing-latency --rounds 10 `
    --output .data\routing-latency-live.json
```

Each round runs **both** `direct_router` and `foundry_router` separately on
the same five questions; mode order alternates. Each run pairs the default
Sol baseline with the selected routing profile (three Luna, two Sol), including Decision
time and cost. The report keeps every run ID, both acceptance counts, average
call-chain milliseconds per question, and verified list-price USD per accepted
answer. A candidate win on **both** requires two strict improvements, 5/5 in
both lanes, confirmed model/profile receipts and no cache reuse. Only billed
guided-router candidate writes are allowed. The summary counts baseline wins
and ties too; a cheaper but slower run is not a joint win.

The command exits nonzero on any missed target or unfinished plan. On a spend
limit, it prints the partial results and stops. After the budget recovers, use
the **same command and report** for this build: no completed, failed or
ambiguous paid run is replaced. Do not combine reports from different builds
or present an unfinished suite as ten rounds of evidence.

### Deploy GPT-5.6-Luna and its isolated test agent

From the repository root on the signed-in operator workstation, run the following
in PowerShell. Use your target subscription and **approved capacity units**
(10 is an example, not a TPM value). Requires `pwsh` 7.4+, Azure CLI and the
repository's `.venv`; the account must allow the operator to create model
deployments and the existing project must allow Prompt Agent creation.

```powershell
pwsh -NoProfile -File .\scripts\deploy-luna56-test.ps1 -Subscription '<subscription ID>' -Capacity 10 -Deploy
```

The defaults target `rg-tokecon-demo`, account `ai-tokecon-q7yxpkuusfxba` in
West US 3, project `token-economics-live`. Omit `-Deploy` for a read-only
preview. The script checks the exact catalog version, quota and regional capacity
before allocating a new Global Standard deployment named **`tokecon-luna56-test`**.
It waits for ARM and the project to confirm OpenAI `gpt-5.6-luna` `2026-07-09`
before creating **`tokecon-routing-luna56-none`**, with the existing direct
pilot's instructions, strict support schema, 600-token ceiling and published
`none` reasoning effort. Its final line of verification identifies the active
agent version and model deployment; find the agent under **Build → Agents**.

Rerun the same command after a partial failure: matching resources are reused;
conflicting names, versions or capacities are never overwritten. There is no
change to App Service, the live router, or existing agents, and no inference
or cleanup is performed. Provisioning alone is **not** a latency result. The
live website now uses GPT-5.6-Luna through `tokecon-luna56`; see
[Current live profile](#current-live-profile-gpt-56-luna).

### Compare GPT-5.6-Luna latency with GPT-6-Luna and Sol

After the test agent exists, run the paired answer-call benchmark from the
repository root with the signed-in Azure CLI (add `--tenant <tenant ID>` if the
CLI cannot issue a token):

```powershell
.\.venv\Scripts\python.exe -m scripts.luna_latency --verify-only
.\.venv\Scripts\python.exe -m scripts.luna_latency --rounds 10 --max-usd 1.00
```

`--verify-only` reads the three agents and their deployments without inference.
The full run sends each routine model-routing question to
`tokecon-routing-luna56-none`, `tokecon-routing-luna-none` and
`tokecon-support-baseline` with the byte-identical body that the live direct-routing,
published-effort answer path sends (explicit prompt-cache mode, `store=false`).
Question order and lane order are shuffled per round with a recorded seed. One untimed
warm-up per lane comes first. The run stops before any call that could exceed the
spend cap, and it stops if a dated model, agent version or reasoning effort cannot be confirmed.

Only the successful POST is timed; token acquisition and retry waits are excluded,
and throttles are counted separately. The summary reports accepted answers, median and
p90 latency, USD per accepted answer, and paired deltas with an exact two-sided sign
test. Evidence is saved to `.data\luna56-latency.json`. This measures the answer
call only — not the Decision classification step or website rendering — and it
is not evidence for the Foundry router.
Compare paired deltas rather than absolute times: network distance applies to every lane.

This comparison was run **before** the live cutover. The GPT-6-Luna lane
expects `tokecon-routing-luna-none` to be bound to GPT-6-Luna; now that its
latest version uses `tokecon-luna56`, `--verify-only` correctly stops on that
lane. For the post-cutover comparison against Sol, use the website's
`--routing-latency --published-effort` benchmark below.

### Published reasoning budget pilot

The earlier extra writing turn saved cost in all 20 live batches but lost on
latency in all 20. The default is now `model_only` (identical messages). Do
not rerun the old report to test a different configuration. To test a real
reasoning budget without changing the app or the six production agents, run
this from the repository on an authorized, Azure CLI signed-in workstation:

```powershell
.\.venv\Scripts\python.exe -m scripts.sync_agents --routing-budgets --small-deployment tokecon-luna56 --project-endpoint 'https://ai-tokecon-q7yxpkuusfxba.services.ai.azure.com/api/projects/token-economics-live' --apply
```

This verifies the three original definitions before writing **only** the three
pilot agents on the existing deployments. No new model capacity or permissions
are requested. A version must read back the exact schema, ceiling and selected
[reasoning effort](https://learn.microsoft.com/javascript/api/@azure/ai-projects/promptagentdefinition).
After staging succeeds, choose **Published reasoning budgets · pilot** in the
app, or use the presenter code in the normal hidden prompt:

```powershell
.\.venv\Scripts\python.exe -m scripts.smoke_test --base-url https://app-tokecon-q7yxpkuusfxba.azurewebsites.net --routing-latency --published-effort --rounds 10 --output .data\routing-published-effort-live.json
```

The pilot must confirm `none` on the direct Luna response, `low` on direct Sol,
and `low` on the separate router agent in both pools. No extra user turn,
response cache or per-request reasoning override is used. If a budget is not
honored, the run stops; paid receipts remain available. History shows the
pilot label without replacing the default replay or promoting a pilot result.
Returning to **Site default** requires no restart. If a budget window is full,
resume this exact command later; don't replace losses.

The app must return `ok` at `/healthz`. `/readyz` returns the Live workload
version and the support and invoice model families after all required deployments,
six agents, and pricing are ready. Startup probes exercise
both model-routing paths and both named invoice agents. Neither endpoint itself triggers inference. The signed-in
`/api/status` provides details.
Startup probes use managed identity and can take time after a fresh
deployment or a role change. A code-authenticated refresh is limited to
once per minute. A comparison waits for an in-flight probe to finish before
the first input so probe calls do not compete with either lane.

Set `PROMPT_CACHE_REASONING_EFFORT=low` in App Service only for a frontier
deployment that supports it. The frontier readiness probe then checks the
version-pinned Responses request and the returned effort. Prompt caching uses
the same effort in both lanes and excludes earlier default-effort runs from
its headline, not from history. Check the returned effort, cache reads and
acceptance in paid receipts before claiming a speedup. Restore `default` if
the probe fails or acceptance drops. Other levers keep their existing settings.

## GitHub Actions releases

[The workflow](../.github/workflows/ci-deploy.yml) runs offline on pushes and pull
requests. It packages the tested revision without local state or stale recordings,
then exercises that ZIP with five Fake rounds and replays at each workload size.
Chromium verifies the ten modes at two projector sizes and on mobile. Main's
`tokecon-fake-smoke` artifact contains the synthetic results, not Azure measurements.
Only the current `main` revision in the [private repository](https://github.com/sauravraghuvanshi/token-economics-live)
can deploy. The publish job is disabled until `AZURE_DEPLOY_ENABLED` is `true`. A fork
does not inherit permission to deploy.

For the one-time setup, use PowerShell 7.4+ in this checkout, signed into the
site's subscription with permission to deploy a managed identity and assign an
Azure role on the App Service. GitHub CLI must be signed into the repository
owner's account. Preview the changes first:

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$repo = 'sauravraghuvanshi/token-economics-live'
$sub = '<approved Azure subscription ID>'
$group = '<existing App Service resource group>'
$app = '<existing App Service name>'
az account get-access-token --subscription $sub --resource 'https://management.azure.com/' --output none
$oidc = gh api "repos/$repo/actions/oidc/customization/sub" | ConvertFrom-Json
if (!$oidc.use_default -or !$oidc.use_immutable_subject -or !$oidc.sub_claim_prefix) {
    throw 'Expected the default immutable GitHub OIDC subject.'
}
$subject = "$($oidc.sub_claim_prefix):ref:refs/heads/main"
$identityArgs = @('--subscription', $sub, '--resource-group', $group,
    '--template-file', '.\infra\github-actions.bicep',
    '--parameters', "webAppName=$app", "githubSubject=$subject")
az deployment group what-if @identityArgs
```

The preview should add only a deployment identity, its branch-scoped federated
credential, and a **Website Contributor** assignment on the existing site.
The deployment identity is separate from the app's runtime identity. No publish
profile, client secret, or demo access code goes into GitHub.

```powershell
$clientId = az deployment group create @identityArgs --name tokecon-github-actions `
    --query properties.outputs.clientId.value --output tsv
gh variable set AZURE_CLIENT_ID --repo $repo --body $clientId
gh variable set AZURE_TENANT_ID --repo $repo --body (az account show --subscription $sub --query tenantId -o tsv)
gh variable set AZURE_SUBSCRIPTION_ID --repo $repo --body $sub
gh variable set AZURE_RESOURCE_GROUP --repo $repo --body $group
gh variable set AZURE_WEBAPP_NAME --repo $repo --body $app
```

For an already configured site, confirm `/readyz` reports the Live workload
version. On an initial Luna cutover, stage Foundry first; publish the strict
release and apply its settings once its build marker is live, even if its
pre-switch `/readyz` is 503. Verify the router's deployed pool from Azure:

```powershell
$foundryAccountId = '<confirmed ARM resource ID of the Foundry account>'
$router = "$foundryAccountId/deployments/model-router"
az rest --method get --url "https://management.azure.com${router}?api-version=2025-10-01-preview" `
    --query '{state:properties.provisioningState,models:properties.routing.models[].name}'
```

Before activating Luna, verify that the router reports `Succeeded` with the
selected, pinned Luna and GPT-6.1 Sol in its actual pool. To enable
publishing and trigger a fresh run:

```powershell
gh variable set AZURE_DEPLOY_ENABLED --repo $repo --body 'true'
gh workflow run ci-deploy.yml --repo $repo --ref main
```

Actions deploys the ZIP using the site's existing Oryx build and verifies the
served commit, workload version, Foundry readiness, and pricing. It does not
reprovision Azure or run paid demo comparisons. Run the live acceptance checks
below separately. Set `AZURE_DEPLOY_ENABLED` to `false` to pause releases
without disabling CI.

## Verify real usage and dry-run the demo

1. Check Global Standard USD meters for each configured model against the
   [Azure Retail Prices API](https://prices.azure.com/api/retail/prices) and
   [Azure OpenAI pricing](https://azure.microsoft.com/pricing/details/cognitive-services/openai-service/).
   Include every model the router can select and its input-token routing fee.
   Record meter sources and the verification date in [`config/pricing.json`](../config/pricing.json).
   The short-context rates are used for the supplied workload. The demo defaults
   to the replacement cache-write formula in [section 8 of the specification](../Instruction.md);
   verify the [cache-write billing guidance](https://learn.microsoft.com/azure/foundry/openai/how-to/prompt-caching)
   before pricing another deployment or setting `cache_write_additive`.
2. Run the default smoke check against the App Service URL. It uses the
   configured default workload (five requests or three invoices with the
   supplied defaults), not an undocumented one-request API bypass. Enter the
   access code at the hidden prompt or supply it in a process environment.
3. Use a ten-request **Naive similarity** run to measure similarity at `rc-03`
   and `rc-06`. The wrong matches scored 0.8933 and 0.9166, while intended
   paraphrases scored as low as 0.6708. The calibrated
   `NAIVE_SIMILARITY_THRESHOLD=0.66` keeps both wrong hits and the paraphrase
   hits. Five requests won't show `rc-06`. Confirm **Fact-guarded** preserves
   the plan and refund destination; `rc-09` is an additional English card-refund
   paraphrase, and the two-topic `rc-10` should bypass.
4. Confirm the candidate stops after **Attempt 3** on the runaway invoices in
   **Three-attempt guardrail**. The **Human handoff**
   in the candidate receipt and **Inspect** shows what failed, the last
   unapproved extraction, and the input needed. For the USD or EUR fixtures,
   that's a verified exchange rate to INR for the invoice date and its source.
   The handoff does not resume or approve the invoice. Older recordings retain
   their original attempt counts and are marked when they used a higher cap.
   Press **Stop extra baseline attempts** in a separate run and check that the other
   lane still finishes.
   Set `TIGHT_KILL_SWITCH_USD` using the
   measured spend so that tight mode stops early and hands off. On the old Mini
   deployment, first attempts cost $0.0002912–$0.0003072 and the cap was
   $0.00025. On GPT-5.6-Luna, a failed first attempt on `inv-03` cost
   $0.0002186–$0.0002870 (122–179 output tokens), so $0.00025 sometimes let a
   second attempt run; the live cap is now **$0.00015**. Measure again after
   any model or price change rather than assuming these numbers still apply.
   The app checks the budget after
   a failed attempt, not partway through a model call. This tight limit can
   also stop a recoverable invoice before a second attempt.
5. Run all ten modes five times at both default and maximum sizes. Keep both
   JSON reports and verify the release ID. Confirm ten-request timings against
   the 90-second target, at least two actual model families in the guided mode,
   both Decision tiers, zero input-cache reads in guided routing, no baseline writes,
   zero input-cache reads or writes in response caching,
   lower response-cache spend, and the fault-labelled FX attempt chain.
   Naive reuse, **Single attempt** and tight budgets should lose expected outcomes;
   never treat those intentional misses as a broken demo. Report Small-only
   quality as measured, not as a guaranteed drop.

The command-line clients below don't sign in to App Service. Once hosted
sign-in is enabled, point them at a local Live instance configured for the
approved Foundry project. Use the signed-in [browser check](#hosted-access-and-readiness)
for the hosted presenter itself.

```powershell
$url = 'http://127.0.0.1:8000'
python -m scripts.smoke_test --base-url $url --rounds 5 --assert-stories --fail-fast --output .data\live-default-verification.json
python -m scripts.smoke_test --base-url $url --rounds 5 --max-counts --assert-stories --fail-fast --output .data\live-verification.json
python -m scripts.export_replays --base-url $url
```

The smoke check verifies real model usage, agent identity, event order, exact
call/row/KPI sums, invoice fields and accepted counts. It reports observed
grades and timing, not a guarantee of identical model answers. Full story
verification requires all ten modes, including the configured tight budget.
The browser check uses a process-local `DEMO_ACCESS_CODE`. It checks all
briefs and both self-hosted fonts at 1920×1080, 1366×768 and 390×844, then
exercises Replay and the access dialog. If given the demo code, it also
checks Live streaming and agent receipts.
Capture a Live Scoreboard screenshot before playing recordings: Replay
updates the board with a Replay badge. Replay uses original event timing and
makes no inference calls. Use `--verify-replays` to check Replay at 2× speed.
Replays and Scoreboard rows are release-specific. Export fresh Live recordings
after a workload change; older recordings are retained only as historical evidence.

In Application Insights **Logs**, verify model calls and completed runs:

```kusto
dependencies
| where timestamp > ago(1d) and isnotempty(customDimensions.lever)
| extend lever = tostring(customDimensions.lever), lane = tostring(customDimensions.lane),
         agent = tostring(customDimensions.foundry_agent), model = tostring(customDimensions.response_model),
         cost = todouble(customDimensions.cost_usd)
| summarize calls = count(), cost_usd = sum(cost) by lever, lane, agent, model
| order by lever asc, lane asc
```

```kusto
customEvents
| where timestamp > ago(1d) and name == "run_completed"
| project timestamp, customDimensions
```

## Present and recover

**Demo Mode** opens with four collapsed lever cards. Select **Expand** to show
the cost and latency before and after; opening another lever hides the first.
Select **Open experiment** to run or replay it. **Details** exposes the setup,
checks, implementation guide, and receipts. **Self-Drive Mode** opens that
detail for the same experiment and restores its Scoreboard.

- Use comparable runs to establish **Best Outcome**. The headline uses the
  full batch when available and matches configuration, prices, source, and
  initial cache reads. The Model routing headline uses direct dispatch only;
  guided-pool and shared-prefix results remain available under their own modes.
  The best qualifying strategy has the lowest median unit-cost change across
  its latest five matched runs, and the card shows the real run nearest that
  median. Ties and non-qualifying comparisons show a current measurement, not a
  winner. Each lever's **View History** keeps measurements in
  `DATA_DIR/demo-history.json` but shows only the five latest visible runs per
  lever. On the Live app, only measured Live runs count toward those five.
  To omit a specific row from both views, add its exact UUID to the
  `DEMO_HIDDEN_HISTORY_RUN_IDS` App Service setting (a JSON array of strings).
  This only changes View History. It does not alter saved runs, benchmarks,
  the Scoreboard, or the spend ledger. Remove the UUID to restore visibility.
  Saved-only recordings are not history entries or lever headlines; explicit
  playback still works and is labelled Replay. Older measured four-attempt runs
  can still appear in history with their policy noted.
- Progress shows inputs compared, not lane receipts. A five-request run ends at
  **5/5 requests compared** once both lanes report for every request. Replay
  uses the size of the saved run. **Inspect** includes the duration and usage
  for each call. The run ledger shows unit cost, pass counts, average latency
  and the lever-specific metric. The Scoreboard shows unit cost, unit-cost
  change and average latency, and flags a drop in passes. Model charges
  remain in the receipts and spend ledger.
- Latency is measured, not a savings target. Single-lever results average the
  recorded call chain; the combined result averages per-input lane processing,
  not elapsed batch time. Both views use the same numbers for a given run.
  Support answers ask for the required facts, citations and next steps without
  repeating the question or conclusion. Prefix hits still generate, routing adds classification,
  response-cache misses still generate (and similarity checks add an embedding
  call), and attempt limits help repeated failures rather than early passes.
- **Decision router · direct dispatch** calls Decision once and sends the
  answer request straight to the selected Luna or frontier agent. Unlike guided
  pools, it does not call the Model Router after choosing the tier. It uses the
  same fresh question and full policies in both lanes. Both classification and
  generation count; hard and uncertain cases keep the frontier model. Reads or
  writes reported by either lane invalidate the isolated savings verdict.
- Open **Combined comparison** and select **Run combined comparison** (requires Decision). At the default
  maximum, both lanes process ten support tickets and six invoices. The
  optimized lane checks a run-local fact cache before routing; misses use a
  stable policy prefix on the chosen deployment. Cache reuse depends on
  provider-reported usage, expiry and the selected deployment. Invoices stop
  after at most three attempts in the optimized lane. Check both cohort pass
  counts, latency and unresolved handoffs.
- Open **Power-user month · all levers** below it for the same combined result. It
  compares model cost **without any lever** and **with all applicable levers**
  at 3,000 monthly successful requests and a $25 seat, both editable. The
  estimate assumes the same input mix and is unavailable without comparable
  combined evidence. It is not a forecast or a total seat margin; the
  illustrative $25 seat / $200 AI-cost example is separate.
- Open **Combined run receipts** for the calls and handoff inputs. Live uses
  provider usage priced at configured rates, not an Azure invoice. The input
  data and FX outage are synthetic. Fake uses fixtures; Replay streams saved
  evidence without model calls. Neither combined runs nor combined replays
  replace a Scoreboard row.

For the original experiment walkthrough:

- **Day before:** finish the dry run, export and review the genuine Live
  recordings, then commit them under [`replays/`](../replays/). Save a screenshot of the Live
  Scoreboard for the backup slide. Fake results are never a substitute for Live.
- **Before going on:** sign in to the HTTPS app, check the green Foundry pill,
  and clear the response cache. To warm the prefix, run Prompt caching from
  the presenter. A warmed first request can show a read instead of a write.
  Confirm Replay opens and use five support requests (six for both cache
  traps) and three invoices.
- **On stage:** show token buckets in Prompt caching; routed models and the
  Decision escalation in Model routing; exact hits and wrong hits in Response
  caching; the baseline ceiling versus handoff in **Attempts & kill switch**.
  Close with the Scoreboard and power-user month, labelled a projection from
  one run. Report the numbers actually on-screen.
- **If Foundry goes offline:** use **Replay last run**. If the venue network
  goes down, [play the included Live recordings offline](../README.md#replay-a-live-recording-offline).
  Check this on the presenting laptop before the event.

## Historical hosted verification — 23 November 2026 (v5)

The `english-foundry-v5` deployment passed **45 of 45** end-to-end comparisons
across five full rounds on the same release. Each support run compared 10
requests; each invoice run compared six documents. In total, the 390 paired
workloads used 1,130 paid calls, measured at **$1.098674620** at configured
list rates, excluding calibration, hosting, monitoring and the separate
browser run. All 30 ten-request runs finished within 52.20 seconds (target:
90 seconds). Application Insights confirmed all 45 run IDs and recorded
distinct agent names, versions and lanes.

| Live mode | Accepted, without → with | Behavior checks | Duration | Cost per accepted outcome, lower by |
|---|---:|---:|---:|---:|
| Prompt caching | 10/10 → 10/10 | 5/5 | 42.20–52.20 s | 74.0–76.9% |
| Foundry model router | 10/10 → 10/10 | 5/5 | 37.84–46.23 s | 52.2–57.1% |
| Decision router | 10/10 → 10/10 | 5/5 | 38.56–42.84 s | 23.4–33.0% |
| Small model for all | 10/10 → 9/10 once, 10/10 four times | 5/5 | 34.81–42.33 s | 66.6–74.6% |
| Fact-guarded cache | 10/10 → 10/10 | 5/5 | 33.94–41.00 s | 23.8–31.8% |
| Naive similarity | 10/10 → 8/10 | 5/5 | 33.45–39.11 s | 16.4–36.6% |
| New evidence + guardrails | 4/6 → 4/6 | 5/5 | 58.74–92.73 s | 43.4–45.4% |
| Single attempt | 4/6 → 2/6 | 5/5 | 53.38–66.06 s | 38.5–40.2% |
| Tight kill switch | 4/6 → 2/6 | 5/5 | 53.19–71.09 s | 36.6–39.2% |

The Foundry router selected GPT-4.1-mini in these batches; the Decision
router used both tiers. Fact-guarded caching skipped four answer generations
per batch; naive similarity replayed two wrong answers. Evidence guardrails
reduced paid calls from 22 to 14 per batch and stopped both simulated FX
failures on repeated evidence. Single attempt and Tight intentionally handed off
the two recoverable invoices as well. Small-only missed `mr-05` once and was
cheaper in every batch; do not present a quality penalty as guaranteed.

The prior release's fifth Tight run omitted a printed subtotal on a clean
invoice. The correction recovers an omitted subtotal only when a single
printed amount agrees with the lines and total. The exact failing output
passed deterministic validation with the fix; current hosted runs accepted
both clean invoices on their first attempt. No budget or acceptance check
was relaxed. These are observed pass rates, not a guarantee of future model
responses.

The V5 round-five recordings reproduced every streamed result and the
Scoreboard with both model clients, HTTP transports and DNS disabled. In Edge,
the hosted view passed at 1920×1080, 1366×768 and 390×844, including Replay
without a code and a separate authenticated Run showing both Foundry agents
in Inspect. Ruff, mypy, JavaScript syntax checks and 34 pytest tests passed.
The per-run evidence is in `.data\presenter-v5-hosted-five-rounds.json`.

## Previous Azure dry run — 20 November 2026 (superseded)

Two maximum-size Live runs per mode completed with priced model usage, ordered
SSE, matching call/row/KPI totals, and no validation errors in the final suite.
The three invoice modes were repeated after giving the Decision reviewer the
validator's arithmetic. The 18 verified runs used 462 model calls and cost
**$0.41648 at the configured list rates**, excluding calibration, hosting,
monitoring, and the separate browser run.

| Live mode | Time, run 1 / run 2 | Accepted, control → candidate | Observed result |
|---|---:|---|---|
| Prompt caching | 38.62s / 40.61s | 10/10 → 10/10, both | 75.4–75.5% lower cost with a warm prefix. |
| Foundry model router | 33.03s / 28.06s | 9/10 → 10/10; 9/10 → 9/10 | Selected model and per-call routing fee visible. |
| Decision router | 34.36s / 33.34s | 9/10 → 9/10, both | Both tiers used; `mr-03` and `mr-05` escalated. |
| Small model for all | 32.34s / 28.56s | 9/10 → 9/10; 9/10 → 10/10 | Cost per accepted outcome fell. Aggregate quality loss did not reproduce. |
| Fact-guarded cache | 23.55s / 25.61s | 10/10 → 10/10, both | Three model calls skipped; `rc-10` bypassed. |
| Naive similarity | 25.47s / 24.64s | 10/10 → 8/10, both | Wrong hits on `rc-03` and `rc-06` despite lower cost. |
| New evidence + guardrails | 32.39s / 31.75s | 4/6 → 4/6, both | 22 → 16 paid calls; runaway invoices handed off on repeated evidence. |
| Single attempt | 32.01s / 33.06s | 4/6 → 2/6, both | Both recoverable invoices were handed off on the first failure. |
| Tight kill switch | 31.36s / 38.20s | 4/6 → 2/6, both | Spend guard stopped failed documents after one attempt. |

All ten-request runs took less than 41 seconds (target: 90 seconds). For model
routing, `mr-05` expects PostgreSQL advice even though the required system
prompt says to answer only from the policy corpus. The frontier model's
abstention remained a miss under the specified grader. Small-only missed
`mr-09` in one run but did not lower aggregate acceptance. Don't present
small-only as a guaranteed quality penalty.

During calibration, a corrected `inv-05` was rejected by the Decision reviewer.
Passing the validator's arithmetic to the reviewer let the supported correction
pass at the unchanged 0.7 threshold. When a runaway invoice alternates between
different extractions, the attempt limit can stop it instead of the repeated-evidence
check; both exits hand off to a person.

| Check | Evidence |
|---|---|
| Deployment and controls | HTTPS `/healthz` returned `ok`; all five deployments responded with managed identity; no missing prices. Unauthenticated Start returned 401, a second active Start returned 409, and the $2 rolling-hour inference cap passed local persistence tests. Key Vault access stayed private. |
| Cost and telemetry | Pricing and usage tests passed, including every §8.3 example. The App Insights queries returned real dependencies and `run_completed` events for all nine modes. |
| Presenter UI | Edge passed the hosted layout and all How-to panels at 1366×768 and 1920×1080. Hosted playback preserved the real summary and Inspect showed raw usage. A separate browser run verified the access dialog, live KPIs, and the nine Live Scoreboard rows. |
| Offline handoff | Nine recordings from this dry run replayed the same rows and KPIs with both model clients and DNS disabled. A Live Scoreboard backup was captured before playback. |
| Local regression checks | Ruff, mypy, and JavaScript syntax checks passed; 24 pytest tests passed. All nine Fake modes passed twice at maximum size and in Edge at both projector sizes. The stable prefix measured 1,849 tokens. |

In the repeated **Fake** runs, the fact-guarded cache accepted 10/10 requests
versus 7/10 for naive similarity. The guardrail accepted 4/6 invoices
versus 2/6 with **Single attempt**. Small-only routing spent less but accepted 6/10
versus 10/10 for the control. These are fixture results, not Azure measurements.
