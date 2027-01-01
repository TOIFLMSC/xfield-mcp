# Optional live integration

**Experimental.** The default simulation requires none of this setup. Live mode can send prompts and media to an external provider and incur charges. The tests cover synthetic contracts and a local server. They do not verify current provider endpoints, prices, access rights, payment limits or live generation.

## Before connecting

Use a dedicated account key and a dedicated local working directory outside the checkout. Check the provider's current documentation and account access. Verify model identifiers, input schema, tariffs, currency, account concurrency, access expiry and exact download hosts. Do not substitute demo models, fixtures or guessed prices.

The loader in [live.py](../xfield_mcp/live.py) accepts a reviewed JSON contract without credentials. A contract must match the account and its provider documentation. No templates with fabricated live prices are bundled.

| Object | Fields |
| --- | --- |
| Account | `revision`, stable `account_id`, `access_source`, `access_until` (Unix seconds), `account_slots` (1–4), `delivery_hosts`, `allowed_models`, `maps` keyed by model ID |
| Model map | `version`, `operation` (`image.generate`, `image.edit` or `video.generate`), `schema`, `ref_field` (null, `image_url` or `image_urls`), `ref_min`, `ref_max`, `slots`, `max_pixels`, `tariff` |
| Tariff | `version`, `source`, `currency`, `expires_at` (Unix seconds), `unit` (`request` or `second`), `rates` (decimal strings keyed by resolution for per-second pricing or the empty key for a fixed rate) |

Use HTTPS source pages under brutal.ai. Only a subset of JSON Schema 2020-12 is accepted. Explicitly type objects and close each one with `additionalProperties: false`. Define `items` for arrays. Defaults are restricted to direct top-level properties other than the prompt and references. The adapter fills the declared reference field from local files. Do not include arbitrary URLs or credentials.

Image edits allow at most three images, except `seedream-5.5-edit` and `wan-2.7-edit` (up to nine). The reviewed map and the schema may lower those limits. Do not enable `minimax-h3-character-swap` in a live profile: the provider's MP4 transfer protocol has not been verified.

The reader checks both `input_schema` and `xfield.input_schema`. Conflicting definitions block submission. A nested catalog object with declared properties can omit `additionalProperties` when the reviewed local map closes it. This accommodates custom width and height alongside preset sizes. The root and `oneOf` alternatives must still be closed. Fixed tuples can use `prefixItems` with equal minimum and maximum lengths and no extra items.

The [XField media catalog](https://brutal.ai/en/models/docs/images-and-video) uses top-level `pricing` in USD. With zero `prompt`, `completion`, `image`, `image_output` and `video_output` meters, `request` gives the flat price. When `video_second` is present, multiply its exact resolution rate by the duration in whole seconds. Do not add `request` or substitute it for a missing rate. Manual starts with the catalog defaults when available. Unknown charges prevent an estimate.

Explicit `pricing`, `price` or `tariff` objects (top level or under `xfield`) can instead supply `currency`, `unit` and one of `amount`, `rates` or `by_resolution`. Optional `expires_at` is Unix time in seconds. A catalog rate must independently match the reviewed map for the selected currency, unit and resolution. A starting price, scalar, conflicting offers or missing data cannot authorize a live job. A changed offer invalidates the previous approval. Check the source and map, then prepare a new plan and obtain fresh consent. Do not enable paid use without an independently confirmed provider-side spending limit.

## Read the catalogs before provisioning

First try [Manual in simulation](../README.md#check-catalogs-in-manual). To set up a persistent catalog connection, start Manual with `--manual --catalog --mode live` and no project path. This standalone page has no MCP session, approvals, queue or working profile.

1. Enter a dedicated XField key in the masked field on the local page opened by Manual. Use a trusted browser without extensions that can read the page. Close network recording tools and decline browser prompts to remember the key. Never paste it into a chat, command or issue report.
2. Choose **Сохранить ключ**. The page sends the value over the authenticated loopback channel to the local server. Windows DPAPI protects the stored copy in `%LOCALAPPDATA%\XField-MCP.catalog.dpapi` for the current user. Manual returns only the connection status and revision, never the saved value. Opening Manual, saving, replacing and deleting do not contact XField. A saved key has not necessarily been accepted by the provider.
3. Before any real read, verify the provider's terms and cost of catalog access and get the account owner's permission. Choose **Проверить каталоги** to start the read. Reopening Manual after a restart reuses the stored key without repeating the check.

When launched from the packaged Amp app, Windows may redirect that file to Amp's private local storage. Reopen Manual from the same app and Windows account. Manual checks the saved record before confirming a change. If storage is unavailable, wait for the panel to recheck it. Do not move the file or enter the key again just because a read failed.

Use **Заменить** to replace the catalog key or **Удалить** and confirm to remove the local copy. If a response is lost during replacement, the saved status alone cannot tell you which key is present. Replace it again with the intended key before checking catalogs.

After deletion the file contains an encrypted empty record so stale tabs cannot overwrite a later change. Deleting the local copy does not revoke the key at XField or undo an earlier request. Revoke exposed keys at the provider. Other processes running as the same Windows user can access DPAPI-protected data. A provisioned Manual session uses its own account-bound key; changing the catalog key does not change that profile or authorize submissions.

The check requests only `GET /api/v1/models?kind=image` and `GET /api/v1/models?kind=video` from `xfield.cloud.brutal.ai`. It does not follow redirects, submit sample jobs or test download URLs. Only the initiating tab receives the results. Reloading discards them. Manual shows selected enum values and bounded pricing field names, types and decimal values. Unrecognized prices are for inspection only. Missing rates are unknown, never zero. Do not infer a live rate from simulation.

Review the exact schema separately. Manual cannot import a map or grant access. The comparison excludes optional top-level `webhook_url`, and for Krea 2 Gonzalomo and PinkCherry 1.8 also `character`, `characters` and `loras`. A required exclusion or a preset callback or adapter blocks use. Active maps cannot declare these fields, even in nested inputs. Descriptive annotations may differ; input constraints and defaults must still match the reviewed map. A match does not test a paid endpoint or confirm a tariff. When the pricing controls depend on complex schema constraints, Manual lists rates without calculating a total.

**Проверить каталоги** also checks the delivery servers when Manual has a working profile. Only exact names from `delivery_hosts` are used, in alphabetical order. Manual attempts DNS, TCP and a verified TLS handshake on port 443, then closes the connection without sending an HTTP request, a key or a file URL. Each attempt has up to five seconds within a shared 15-second budget. Open the delivery summary for failures by server number. A successful handshake does not guarantee that a future signed URL will work. Standalone Manual has no delivery profile and reports that the servers were not checked. Simulation does not use the network.

## Network trust

The fixed API and approved delivery domains use the system resolver and routing, including transparent proxies that return non-public addresses (Fake-IP). XField MCP does not change DNS or proxy settings. It connects to one numeric answer and checks the connected address and port, the default TLS trust chain and the original hostname before sending HTTP data. A failed check does not trigger a retry on another route. Only the API receives the key. Downloads require HTTPS on port 443, never follow redirects and still validate the file's type and size.

Only provision exact delivery names confirmed by the provider. Never add a host solely because it appeared in a result URL. A non-public DNS answer can cause a TCP connection and TLS handshake to a local service. TLS authenticates the hostname according to local trust settings, not the path the traffic takes. A locally trusted intercepting proxy can read traffic. Check the trust store and routing before using a live key.

## Local provisioning

1. In the checkout, set `$server = (Resolve-Path .\run.py).Path` and `$python = (Resolve-Path .\.venv\Scripts\python.exe).Path`. Then change to the **dedicated working directory** and keep that directory as the process working directory for this profile.
2. Run `& $python -B -X utf8 $server --mode live --project $PWD.Path --setup`. Select the reviewed JSON contract and verify the root in the confirmation dialog. This binds local state without sending a job. It creates `inputs` and `outputs` in the working directory.
3. Configure a separate stdio entry with the absolute Python and server paths. Set the process working directory to the bound root. Use `--mode live --project` followed by the absolute bound root **without** `--setup`. The native owner window opens. If the client cannot select this working directory, stay in simulation.
4. Enter the dedicated key only in the native owner window. Never put it in an MCP message, repository, argument, profile or environment variable. Windows DPAPI protects the stored key for the current user. The optional `--manual` panel is for review after provisioning. Keep submission disabled until all policy values are verified.
5. Confirm currency, daily and per-operation limits and concurrency before enabling submissions. Zero disables an operation. A successful catalog read alone does not verify media access. The local estimate rounds up to hundredths and cannot enforce an external billing ceiling.

## Recovery

This distribution uses one local profile per Windows user under `%LOCALAPPDATA%\XField-MCP` and an adjacent initialization marker. Preserve the journal, profile, marker and binding together. Do not delete or replace these files to clear an error. Never share the state or commit it to Git.

A different installation may have its own journal. Do not run the same account across independent journals. Resolve outstanding jobs before any migration or reconfiguration. In particular, a timeout or lost reply can mean that a charge has already occurred. When the outcome is uncertain, compare provider history with the recorded job before taking another action. A cancellation request is not proof of cancellation.
