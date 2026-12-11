# d365whsapp: warehouse-flow tests

Drive a warehouse flow without a handheld device: log a test worker in, enter
fields, press a button and check the next page. The service changes real data
in the connected D365 environment; use development or test fixtures.

Choose the backend in `d365whsapp.json`. The service never switches modes
per call or silently falls back when one fails.

| Mode | What it exercises | What it needs |
|---|---|---|
| `app` (default) | The mobile-app service protocol | An Entra app, secret and D365 test user |
| `form` | The in-form warehouse simulator in the web client | A dedicated signed-in Edge profile |

Both expose the same tools, so a scenario can express the same intended flow.
They are different test surfaces: a form-mode pass does not establish protocol
acceptance, and neither mode tests the physical device or Microsoft's mobile
app UI. Successful tool results carry `mode`; refusals/errors may not. Read
the service description to establish the configured backend even before login.

Use [Setup](#setup) for app mode, or go directly to
[Mode form](#mode-form-the-in-form-simulator). For a pending operation, use
[Waiting for a result](#waiting-for-a-result).

## Connection and server startup

The MCP connection is **authenticated HTTP only; stdio is not supported**,
for both app and form mode. The recommended
[pondNT setup](INSTALL.md#the-short-way-setupps1) carries this backend through
Ferry: d365whsapp normally listens on loopback port 18515, and Copilot reaches
it through Ferry on 18517. Core and Knowledge remain direct.

For a manual server start, pass both configuration files:

```text
boring-pondnt-d365whsapp serve --config <service.json> --d365whsapp <d365whsapp.json>
```

`service.json` configures the MCP listener and caller authentication;
`d365whsapp.json` selects and configures the D365 backend. App mode's Entra
credentials and form mode's Edge profile belong to that backend configuration;
neither replaces authentication on the MCP listener. Setup normally provides
the listener configuration and starts the service; an existing manual launcher
can start the same server without Task Scheduler.

## Tools

Tools are writer-only unless noted:

| Tool | What it does |
|---|---|
| `whs_login` | Log in or resume a test worker. Pass `expected_warehouse` to verify its active warehouse. Failed authentication is never retried. |
| `whs_screen` (reader) | App mode: the last returned page, without a server call. Form mode: first collect an outstanding single-step result/error for this worker; otherwise read the form. |
| `whs_log` (reader) | The worker's readable step log, newest last (`lines`, default 60): what was set and pressed, and the page that came back. |
| `whs_scenario_receipt` (writer) | Read the worker's active or latest collected scenario by worker and optional run ID. |
| `whs_submit` | Fill enabled fields and optionally press a button. A button press returns D365's next page. Unknown and read-only fields are refused locally. |
| `whs_logoff` | Cancel/Back/Leave to the main menu and log off. `retry_later`: the logoff names are still being looked up; call again in a few seconds. |
| `whs_run_scenario` | A list of steps (`values`, `press`, `expect`); one line per step, stops at the first mismatch. A run that outlasts the call (the Pond's remaining foreground budget) answers `status: running` with `steps_done`; the worker is busy until `whs_wait` collects it. |
| `whs_wait` | Collect the pending scenario result or get `status: running` again. Once collected, this returns the same retained summary as `whs_scenario_receipt` if available. |

A page comes back compact: `page` (Login, Menu, Default, ...), `title`,
`step` (`id`, `title`), `message` (`kind` error or info, `text`), and either
`buttons` (menus) or `controls` (name, type, label, data, readonly, error).

Scenario admission checks the complete list before contacting either backend: values/expectation
maps, scalar field values, text press/note/expectation entries and all supported keys. Malformed
later steps and unknown variables are refused before earlier steps can act. Backend-dependent
availability and application responses remain runtime checks and are reported in the transcript.

## How logoff finds its button

`whs_logoff` first learns the menu item names and titles whose activity is
`LogOff` from the standard `WarehouseMobileDeviceMenuItemsV4` OData entity.
A read-only GET selects `MenuItemName,Title`, with a qualified
`WHSWorkActivity'LogOff'` enum filter and a cross-company `dataAreaId`
filter for the worker's company. Names and labels match exactly, ignoring
case and surrounding whitespace; translated or custom titles such as
`QUIT SESSION` need no English translation.

App mode reuses its configured Entra app and secret, requesting an OData token
for the environment URL. Its mapped D365 user must be allowed to read the
entity. Form mode reads through `fetch` in the worker's signed-in page with
same-origin credentials and no new credentials. It uses the page URL's `cmp`
company, falling back to the configured form company. If neither is known,
discovery reports that failure and uses the fallback.

After a successful `whs_login`, both modes start discovery in the background
for that company; the login answer does not wait for it. If that lookup is
pending or failed, logoff starts at most one fresh lookup and uses the first
good answer. It does not wait for the other request after a good answer.
Form mode starts asynchronous page fetches and polls their results on its
one browser executor; a pending fetch does not occupy that queue.

Successful and empty replies stay cached for the backend's lifetime. A failed
login lookup does not fail login or impose a cooldown on logoff. If both
lookups fail, the 60-second cooldown starts when logoff's own lookup fails;
there is no retry loop. Restart the service after changing menu-item
definitions. Both modes allow a lookup 120 seconds independently of `step_timeout`,
256 KiB and 128 rows; a cut or paged reply is unavailable, with no partial
names accepted. Every lookup writes its source (`login` or `logoff`),
duration in milliseconds and the names/titles found or the error to the
worker's step log (`whs_log`), including background completion.
Request URLs, response bodies and tokens are omitted.

On a WHS error page, a visible Process Guide `CancelExitProcess` and the
standard `Back` and `Log off` menu buttons can lead out while discovery runs.
Each press is followed by a page read. Logoff reports success when D365
returns to Login.

When discovery is needed, logoff waits at most 8 seconds for the names. If no lookup has answered by
then (typically right after a D365 start, when the first OData call is slow),
`whs_logoff` answers the refusal `retry_later`: the session and current page stay available while the
lookup runs in the background. If recovery already navigated to a different page,
the result describes the current page.
Call `whs_logoff` again a few seconds later; it uses the cached answer. A
failed lookup is not a `retry_later`: logoff then uses the configured and
English names below.

Optional top-level `logoff_buttons` in `d365whsapp.json` adds known button
names or labels in either mode. It defaults to an empty list and can help
where the entity cannot be read:

```json
"logoff_buttons": ["QUIT SESSION"]
```

An information page with no input and a single button labelled OK or Close (About: OK)
is left by that button when nothing else matches; any other lone button (a submenu's single entry,
Continue, a custom flow's Confirm or Post) is never pressed by logoff: it answers `stuck`.

Discovered and configured names take precedence. English Log off, Cancel,
Leave…, Done and Back remain the fallback, with Leave before Back for
the custom receiving flow's confirmation page. A `stuck` answer lists the activity
names found, lookup outcome, configured names, English labels tried and
buttons present on the page. It does not mean the server session ended;
the next login may resume it.

When Cancel returns the same work page with a D365 error, logoff returns
`stuck_server_state` with the page and its message. In form mode the simulator
cannot distinguish message severity, so this code reports the repeated work page
and the visible message. Stop retrying that worker. For example, completing a
work line in the web client while its put step is open can block Cancel.
Take the device off the work before completing the line in the web client.

Use another worker or ask an operator to review **Warehouse management > Inquiries
and reports > Mobile device logs > Work user sessions**. The standard **Kill
session** action targets the selected worker and can unlock other eligible
open or in-process work held by that worker in the warehouse. Review those
assignments before confirming. Ordinary `whs_logoff` only walks the device UI.

The discovery and page-side fetch have fake coverage. Real D365 acceptance
of the enum filter and signed-in page fetch remains required before treating
this path as live-verified.

## Waiting for a result

Scenario replies include `run_id` and `started_at`. If a reply is lost, use
`whs_scenario_receipt(worker=...)` to find the active or latest collected run. The receipt is
scoped to that worker and an optional `run_id` selects it explicitly. Receipt reads leave the
original result available to `whs_wait`. The receipt shows step status and marks an outstanding
attempt as `effect: "unknown"`. It omits submitted values, notes and messages.
The service retains the latest collected receipt per worker for up to 24 hours and at most
128 collected worker receipts. A restart clears them, so a missing receipt leaves the outcome unknown.

Use the collector that owns the outstanding operation:

| Observation | Collector |
|---|---|
| A scenario returns `status: running` in either mode | `whs_wait(worker=...)`, until the run returns its result |
| A single form-mode operation reports `step_running` | `whs_screen(worker=...)` for that same worker |
| An app-mode reply reports `recovered: true` | Inspect the resumed page before proceeding; recovery did not replay the step |

These are different lifecycles. `whs_wait` collects scenarios; it does not
collect a standalone form step. Pending results retain ownership until collected
so a later call cannot overwrite evidence of an earlier action. A lost reply
does not establish that no receipt, work or other business effect occurred.

## The step log

Every login, submit, logoff and scenario step appends an entry to a plain-text
file per worker, `<state>/whs-steps/steps-<WORKER>.log` (past 1 MiB it moves
to `.log.1`; one old file is kept). It shows what the app "saw", not how the
Microsoft app draws it:

```text
2026-10-26 09:20:08  WHSAPP01  press OK, values {[PONum]: 00000050}
  -> Default "Purchase Receive" step PONum "Enter purchase order number"
     Location [WMSLocationId]: RECV (read-only)
     [PONum]: (error)
     buttons: OK, Cancel
     message error: Product cannot be received.
       Please contact your supervisor.
```

The login's password is never written; values of password fields show as
`***`. A failed call is logged with its error code. If the log cannot be
written, the step still runs and its result carries `log_error` (once until a
write succeeds again). `whs_log` reads the tail.

## How the protocol behaves (read before writing tests)

App mode calls `WHSMobileAppServices/WHSMobileAppService/getNextFormHandHeld`.

- **One session per worker.** D365 keys the session by worker. Parallel test
  runs need one worker each. Each worker gets a fixed device id.
- **The page is echoed.** The client sends back the page it received with
  only editable fields changed; anything else is rejected as
  `REQUEST_XML_TAMPERING` (the session survives it).
- **Inputs without a button.** App mode stages inputs on the current page
  without contacting D365. `whs_submit` and `whs_screen` show them in
  `staged_values`. A later button press sends those inputs and any values
  supplied with the press, which take precedence. Back, Cancel and Log off
  discard staged values. A dispatched request consumes its staged values,
  including when its reply is lost. Login starts with no staged inputs.
- **Combobox readback.** Use an exact value offered by the current page.
  The selected value comes from the server's `selected` field. Its editable
  `data` can contain choices or echo a submitted value on an error page.
  Scenario field checks read the selected value or, before dispatch, the staged
  input. The transcript identifies steps that stage fields locally. After a
  dispatch, `choice_readback` shows the requested and selected values for
  submitted comboboxes. Its state is `matched`, `different`, or `unavailable`
  when the new page supplies no usable selection. Readback describes the
  selection and the page message reports the work outcome.
- **Status change.** Scan the location or license plate first. Set To Status
  (`InventStatusId`) on the next applicable step (for example UOM for a
  license plate). App mode echoes the selected read-only From Status on UOM
  and Confirmation. On Confirmation it also submits the selected To Status
  when no explicit To Status is supplied. D365 can complete a license-plate
  change from UOM and return to Scan location or license plate with
  `message.kind: info` and `Work Completed`. Press the extra OK only when
  D365 returns a Confirmation screen.
- **Messages** come in the page, not as errors: "Product cannot be received"
  is `message.kind = error`, "Work Completed" is `info`.
- **Lost replies.** If a step's reply is lost (timeout) or the server rejects
  the session token, d365whsapp logs in again and the server resumes at its last
  processed page; the result says `recovered: true`. Check that page: the step
  may or may not have run. d365whsapp never resends a step blindly.
- **Another device.** When D365 answers `MULTI_DEVICE_USER_LOGIN` (a handheld or
  another host logged the worker in), the step fails with `session_taken` and
  the local session ends; nothing logs in again on its own.
- **One step at a time per worker.** A second login, submit or logoff for a
  worker while one is in progress is refused as `busy`: it would act on a page
  its caller has not seen. `whs_screen` shows the page the first one left.
- **Form login outcome unknown.** When something goes wrong after the form's
  Login was pressed (an infolog box, a lost browser answer), `whs_login` fails
  with `login_outcome_unknown`: check with `whs_screen` before typing the
  password again. A login that fails before the press leaves no tab behind.
- **Logoff never repeats itself.** A button that did not leave its page is not
  pressed a second time: logoff answers `stuck` and the session stays there.
- **Purchase orders** must be Approved or Confirmed to be received (or "In
  external review" with the warehouse parameter that allows it).

The protocol and form backends have separate acceptance limits. Validate the
actual receiving routes on the target environment before relying on either.

## Setup

This section configures **app mode**. Form mode uses the separate browser
setup below and does not need this service's client secret. In either mode,
choose the intended environment and an existing company explicitly; USMF is
a Contoso example, not an installation default.

### 1. Confirm the environment and token audience

A fresh downloadable VHD first needs its AOS sign-in provisioned. Follow
[Microsoft's VHD first-use procedure](https://learn.microsoft.com/en-us/dynamics365/fin-ops-core/dev-itpro/dev-tools/vhd-setup)
for its application registration, certificate setup and administrator
provisioning. That prepares the environment itself; it is not a step to repeat
on an already-working cloud environment to add this test client.

App mode currently uses `client_credentials` at the tenant's v2 token endpoint
with **`scope=<client_id>/.default`**. There is no separate audience/resource
setting. The original VHD setup used an application ID that the AOS accepted
as its token audience. Before using another environment, establish that its
authentication configuration accepts this request. An arbitrary new client
registration or an existing cloud sign-in application is not sufficient proof.

Microsoft's [service-endpoint guide](https://learn.microsoft.com/en-us/dynamics365/fin-ops-core/dev-itpro/data-entities/services-home-page)
describes service-to-service authentication and mapping the client ID to a D365
service user. Use a user with the permissions needed for the intended test.
The guide does not establish that this client's fixed audience choice fits
every deployment.

This is the emulator's authentication path. For Microsoft's actual mobile app,
follow its [current authentication guidance](https://learn.microsoft.com/en-us/dynamics365/supply-chain/warehousing/warehouse-app-user-based-auth-faq):
service-based mobile-app authentication is deprecated there. Protocol and
device sign-in acceptance remain separate.

### 2. Store the client secret for the service account

Once the environment's administrator has confirmed the intended registration
and D365 user mapping, create a client secret for that registration. On the
Windows machine, run this as the account that will run d365whsapp:

```powershell
New-Item -ItemType Directory -Force C:\ProgramData\d365whsapp | Out-Null
Read-Host 'client secret' -AsSecureString | ConvertFrom-SecureString |
    Set-Content C:\ProgramData\d365whsapp\client-secret.dpapi
```

The file is encrypted with Windows DPAPI for that user and machine. Copying it
to another machine or running the service as another account does not transfer
the ability to decrypt it. Keep the file private and put its path, not its
plaintext secret, in `d365whsapp.json`. Provisioning this secret does not test
the token audience or the warehouse route.

### 3. Test workers

One worker per parallel run. In USMF on the demo data: Warehouse management →
Setup → Worker → a worker → Users → New (user id, default warehouse, menu),
then **Reset password**. The password is stored encrypted per record; it
cannot be copied between users in the database.

### 4. d365whsapp.json

```json
{
  "aos_url": "https://usnconeboxax1aos.cloud.onebox.dynamics.com",
  "tenant": "<your-tenant>.onmicrosoft.com",
  "client_id": "<application (client) id>",
  "secret_file": "C:\\ProgramData\\d365whsapp\\client-secret.dpapi",
  "company": "usmf",
  "step_timeout": 300
}
```

Set `expected_warehouse` to assert the worker's active warehouse by ID. A match
returns `warehouse` and `warehouse_verified: true`. App mode uses the warehouse
on D365's returned page. Form mode reads the selected warehouse in the standard
Change Warehouse picker and cancels back to the same Main Menu. The check reports
`conflict` with reason `warehouse_mismatch` or `warehouse_unverified` if D365
reports another ID or the active warehouse cannot be verified. A failed check
can leave the worker logged in. Use `whs_screen` to inspect that page and
`whs_logoff` when done.

`company` is optional: there is no built-in one. Without it every `whs_login` must name its company
(otherwise `no_company`, refused before anything reaches D365).

- **For Copilot on the machine:** put it in
  `%LOCALAPPDATA%\boring-pondnt\services\d365whsapp\d365whsapp.json`, then
  [preview and apply pondNT setup](INSTALL.md) with `d365whsapp` included in your
  -Services list. Existing owned services remain included; Ferry routing is automatic.
  Core and Knowledge stay direct.
  Setup refuses d365whsapp while the file is missing.
- **For a Pond through the tunnel:** keep a separate settings/credential copy
  in the tunnel's private state directory and reference it from its settings.
  The standalone window starts `<box>-d365whsapp` on the box's chosen port
  (default 18534); the host key must permit that forward. Follow
  [tunnel provisioning](DEVBOX_TUNNEL.md#first-setup-of-this-tunnel), independent of normal setup.

The first OData or service call after an IIS start can take minutes (warm-up);
`step_timeout` covers heavy steps such as a receipt that creates work.

## Mode form: the in-form simulator

`/?cmp=<company>&mi=action:WHSWorkExecute` shows the warehouse app inside the web client ("only intended
for testing purposes"). It uses the signed-in browser session, so tests can
exercise the form workflow without provisioning the protocol client's secret.
Use app mode when the protocol is part of the acceptance requirement. Context
classes can differ between the two paths; confirm the relevant receiving route
in that mode rather than treating one pass as coverage of both.

```json
{
  "mode": "form",
  "form": {"url": "https://usnconeboxax1aos.cloud.onebox.dynamics.com", "company": "usmf",
           "profile": "d365whsapp-form", "debug_port": 9334, "headless": true}
}
```

The `form` block takes [d365web.json's keys](D365WEB.md#setup) and drives its own Edge through d365web's
library, separate from the d365web server's browser: give it its **own profile** (default
`d365whsapp-form`, under `%LOCALAPPDATA%\boring-pondnt\d365web\profiles`; Edge runs one process per
profile) and its own `debug_port`. Sign that profile in, under the account that runs
d365whsapp: `browser-signin.cmd d365whsapp` in the release folder writes this file with
those defaults when there is none (address suggested from the box's `web.config`) and
opens Edge with the profile; by hand, [d365web's setup procedure](D365WEB.md#setup). When `profiles_dir` is set, it replaces the complete profile path;
give each service a different directory. App keys (`aos_url`, `tenant`, ...)
may stay in the file; only `mode` decides.
The usual browser sign-in is the developer's D365 user. A separate D365 test
user is optional, per box. To use one, close the form backend's browser and
stop that backend before changing its `form` configuration. Choose a distinct
`form.profile` (for example `d365whsapp-test`) and unused `form.debug_port`;
if `profiles_dir` is configured, change that complete directory instead.
Run `browser-signin.cmd d365whsapp` as the same Windows account that runs
the service, select the intended D365 test account in Edge, wait for the
environment/company, and close Edge. Restart through setup with the complete
installed selection. The helper reads an existing file without rewriting it.

This does not create a D365 user or grant a role. Tenant sign-in policy and
the user's D365 permissions must allow the scenario. The warehouse worker
passed to `whs_login` remains a separate identity from this browser sign-in.
The developer's sign-in is still supported; no separate Windows account is
required by this option.

Form pages report the same `browser_mode_mismatch` or `browser_mode_unknown`
as d365web when an existing Edge's headless mode differs or cannot be checked.

- One tab per worker, next to an untouched main tab. One browser means one
  step at a time: calls queue, workers take turns step by step.
- What the form cannot show is listed in the scenario result's `not_checked`, never passed: the
  pattern of work pages, a `step` without a control named after it (a custom flow that names its labels
  after the step has its steps checked), and `message_kind` (the form paints info and error alike).
- A page comes back as `page` (Login, Menu or `work`), `title`, `message` (`text` only), `buttons`,
  `fields`, `readonly`, `labels`. `resumed` is true when the login lands on a work page (D365 resumed
  the worker's session); `recovered` does not occur. `whs_login` for a worker whose form tab still
  holds a session (not at Login) resumes it where it is, as app mode does: nothing is typed or
  pressed (with an explicit `company`, the form is opened in that company and logged in afresh).
- A single step that outlasts the call answers `step_running`. Call `whs_screen` for that worker to
  collect the original result or error; while it is outstanding, other actions answer `busy` and
  cannot consume it. After collection, `whs_screen` reads the current form again. An error may leave
  the operation's outcome unknown: inspect the page before deciding what to do; it is not retried.
  Scenario steps wait in the run's own thread (up to the form block's `step_timeout`).
- Submit and login stop before pressing if field setting stops, readback is unavailable, or a value
  differs under the browser client's existing comparison rules. Secret fields (Password, PIN) are the
  exception: D365 keeps a typed password outside its input, so it cannot be read back; the page after
  pressing decides (a Login page again answers `login_failed`). `set_incomplete` carries the applied
  values, any `stopped_at`/new messages and the form page; secret field values are masked.
- The step log is written as in app mode; form pages are marked `(form)`.

## Scenario variables and label expectations

`whs_run_scenario` takes `variables` (`${name}` in values, press and expect; e.g. a PO number that a
d365web scenario saved) and per-step `note`s. Expectations also take `labels` {control: substring of its
label} for label controls such as S12's `DemoExceptionReason` ("Line locked"). `whs_logoff` leaves
custom scan pages through "Leave document". Example across both services: `tests/scenarios/`.
