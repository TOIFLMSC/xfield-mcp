# Optional live integration

**Experimental.** The default simulation requires none of this setup. Live mode can send prompts and media to an external provider and incur charges. The tests cover synthetic contracts and a local server. They do not verify current provider endpoints, prices, access rights, payment limits or live generation.

## Before connecting

Use a dedicated account key and a dedicated local working directory outside the checkout. Check the provider's current documentation, account access and terms for reading catalogs. Do not substitute demo models, fixtures or guessed prices.

Manual needs no configuration file. **Подключение** reads the image and video catalogs after saving a working key and the first time you open the section in a tab with a saved key. Use **Проверить подключение** to refresh. The switches control which supported models the agent can use. A model switch preserves your budget, pause and concurrency settings but invalidates pending approvals. A key change disables submissions. Neither action submits a job.

For a new connection, supported models start selected and spending starts disabled. On upgrade, Manual retains only previously selected models that it supports. It keeps the key, journal, budget and pause. The lowest previous concurrency limit across your settings, account and selected models becomes the initial value in **Лимиты**. Change it there; no separate local limit or renewal date remains. Close older clients before upgrading. Older versions cannot read the new settings format.

The [adapter](../xfield_mcp/adapter.py) knows the supported operations and reference fields. It reads current parameters and prices from XField. A new model without a supported route can appear in the list but cannot run. Only the owner can change the selection; tools cannot enable models.

Only a subset of JSON Schema 2020-12 is accepted. Defaults are restricted to direct top-level properties other than the prompt and references. The adapter fills the declared reference field from local files. Do not include arbitrary URLs or credentials.

Image edits allow at most three images, except `seedream-5.5-edit` and `wan-2.7-edit` (up to nine). The catalog schema may lower those limits. `minimax-h3-character-swap` is simulation-only: the provider's MP4 transfer protocol has not been verified.

The reader checks both `input_schema` and `xfield.input_schema`. Conflicting definitions block submission. A nested catalog object with declared properties can omit `additionalProperties` when the reviewed local map closes it. This accommodates custom width and height alongside preset sizes. The root and `oneOf` alternatives must still be closed. Fixed tuples can use `prefixItems` with equal minimum and maximum lengths and no extra items.

The [XField media catalog](https://brutal.ai/en/models/docs/images-and-video) uses top-level `pricing` in USD. With zero `prompt`, `completion`, `image`, `image_output` and `video_output` meters, `request` gives the flat price. When `video_second` is present, multiply its exact resolution rate by the duration in whole seconds. Do not add `request` or substitute it for a missing rate. Manual starts with the catalog defaults when available. Unknown charges prevent an estimate.

Explicit `pricing`, `price` or `tariff` objects (top level or under `xfield`) can instead supply `currency`, `unit` and one of `amount`, `rates` or `by_resolution`. Optional `expires_at` is Unix time in seconds. The fresh catalog supplies the price, including for older profiles with a saved `tariff`. A starting price, scalar, conflicting offers or missing data cannot authorize a live job. If the estimate changes before dispatch, review the new amount in Manual. The old approval no longer applies. A price change alone does not require editing the profile.

Confirm any provider-side spending limits separately. The daily budget applies to local estimates, reservations and reconciled charges. It cannot enforce an external billing ceiling. If the owner needs a guaranteed cap and the provider cannot enforce it, leave submissions disabled.

## Optional standalone catalog check

For ordinary use, go straight to [local provisioning](#local-provisioning). To inspect catalogs independently, try [Manual in simulation](../README.md#check-catalogs-in-manual) or start Manual with `--manual --catalog --mode live` and no project path. This standalone page uses a separate key and has no MCP session, approvals or queue.

1. Enter a dedicated XField key in the masked field on the local page opened by Manual. Use a trusted browser without extensions that can read the page. Close network recording tools and decline browser prompts to remember the key. Never paste it into a chat, command or issue report.
2. Choose **Сохранить ключ**. The page sends the value over the authenticated loopback channel to the local server. Windows DPAPI protects the stored copy in `%LOCALAPPDATA%\XField-MCP.catalog.dpapi` for the current user. Manual returns only the connection status and revision, never the saved value. Opening Manual, saving, replacing and deleting do not contact XField. A saved key has not necessarily been accepted by the provider.
3. Before any real read, verify the provider's terms and cost of catalog access and get the account owner's permission. Choose **Проверить каталоги** to start the read. Reopening Manual after a restart reuses the stored key without repeating the check.

When launched from the packaged Amp app, Windows may redirect that file to Amp's private local storage. Reopen Manual from the same app and Windows account. Manual checks the saved record before confirming a change. If storage is unavailable, wait for the panel to recheck it. Do not move the file or enter the key again just because a read failed.

Use **Заменить** to replace the catalog key or **Удалить** and confirm to remove the local copy. If a response is lost during replacement, the saved status alone cannot tell you which key is present. Replace it again with the intended key before checking catalogs.

After deletion the file contains an encrypted empty record so stale tabs cannot overwrite a later change. Deleting the local copy does not revoke the key at XField or undo an earlier request. Revoke exposed keys at the provider. Other processes running as the same Windows user can access DPAPI-protected data. A provisioned Manual session uses its own account-bound key; changing the catalog key does not change that profile or authorize submissions.

The check requests only `GET /api/v1/models?kind=image` and `GET /api/v1/models?kind=video` from `xfield.cloud.brutal.ai`. It does not follow redirects, submit sample jobs or test download URLs. Only the initiating tab receives the results. Reloading discards them. Manual shows selected enum values and bounded pricing field names, types and decimal values. Unrecognized prices are for inspection only. Missing rates are unknown, never zero. Do not infer a live rate from simulation.

Review the exact schema separately. The standalone catalog page cannot import a map or grant access. The comparison excludes optional top-level `webhook_url`, and for Krea 2 Gonzalomo and PinkCherry 1.8 also `character`, `characters` and `loras`. A required exclusion or a preset callback or adapter blocks use. Active maps cannot declare these fields, even in nested inputs. Descriptive annotations may differ; input constraints and defaults must still match the reviewed map. A match does not test a paid endpoint or confirm a tariff. When the pricing controls depend on complex schema constraints, Manual lists rates without calculating a total.

**Проверить каталоги** probes only servers explicitly listed in `delivery_hosts`. Without a list, Manual skips this optional check. For each listed server it attempts DNS, TCP and a verified TLS handshake on port 443, then closes the connection without sending an HTTP request, a key or a file URL. Each attempt has up to five seconds within a shared 15-second budget. A successful handshake does not guarantee that a future signed URL will work. Simulation does not use the network.

## Network trust

New connections download directly from the HTTPS URL returned by XField for the completed job. The agent cannot supply a download URL. The server checks the destination at download time without saving it as a trusted host. Direct delivery blocks local network destinations and supports transparent Fake-IP routing in `198.18.0.0/15`. Use this mode only if your network routes that range through a trusted proxy.

Existing `delivery_hosts` restrictions still apply. An explicit empty list (`[]`) blocks paid submissions and downloads.

The fixed API and file downloads use the system resolver and routing. The client connects to one numeric answer, checks the connected address and port, and verifies the TLS certificate for the original hostname before sending HTTP data. Only the API receives the key. Downloads require HTTPS on port 443, never follow redirects and validate the file's type and size. A locally trusted intercepting proxy can read traffic. A failed download does not undo a charge: retry `fetch` for the same job, not generation.

## Local provisioning

1. In the checkout, set `$server = (Resolve-Path .\run.py).Path` and `$python = (Resolve-Path .\.venv\Scripts\python.exe).Path`. Then change to the **dedicated working directory** and keep that directory as the process working directory for this profile.
2. To open Manual without an MCP client, run `& $python -B -X utf8 $server --mode live --project $PWD.Path --setup`. This step is optional. First launch binds the directory and creates `inputs`, `outputs` and a journal with submissions disabled. Subsequent launches reuse the same state.
3. Configure a separate stdio entry with the absolute Python and server paths. Set the process working directory to the same directory. Use `--manual --mode live --project` followed by its absolute path **without** `--setup`. If the client cannot select this working directory, stay in simulation.
4. Open **Подключение** in Manual. If no key is saved, enter the dedicated key in the browser. Never put it in an MCP message, repository, argument or environment variable. Windows DPAPI protects the stored key for the current user. Check both catalogs and choose models. No local access date needs renewing. Provider restrictions still apply.
5. Review the daily USD budget and number of concurrent jobs. If an older journal has separate limits, choose **Перейти на общий бюджет** and save to replace them, including disabled operations. Pausing or enabling submissions alone keeps the old limits. A non-USD journal retains its history and cannot send new jobs. Pause prevents new submissions without cancelling existing jobs. A successful catalog read alone does not verify media access.

## Recovery

If `list_jobs` returns `profile_error: "UNVERIFIED_PROFILE"` and zero available slots, the queue remains available but new submissions are blocked. Restore access to the original local settings before continuing. A damaged local key can be replaced or removed in **Подключение**. Recheck the connection before enabling submissions again.

This distribution uses one local profile per Windows user under `%LOCALAPPDATA%\XField-MCP` and an adjacent initialization marker. Preserve the journal, profile, marker and binding together. Do not delete or replace these files to clear an error. Never share the state or commit it to Git.

Windows may redirect this profile into Amp's private local storage. Use the same Windows account and launch environment for setup and reopening. The server uses the redirected profile only when Windows confirms the exact Amp path and the initialization marker is beside it. If setup reports `PROFILE_EXISTS`, a profile or marker was found at the normal or redirected location. Setup does not replace, move or repair either copy. A partial profile left by a failed setup must be handled separately; do not rerun setup to reset the journal.

`PROFILE_CONFLICT` means reopening stopped because another profile or initialization marker was visible. Two names for the same physical profile do not conflict. Windows may hide the ordinary location from the process entirely; the absence of this error does not prove that there is no hidden copy. Preserve both copies if found, and resolve the conflict before reopening.

A different installation may have its own journal. Do not run the same account across independent journals. Resolve outstanding jobs before any migration or reconfiguration. In particular, a timeout or lost reply can mean that a charge has already occurred. When the outcome is uncertain, compare provider history with the recorded job before taking another action. Use **Действия с заданием → Связать с запросом XField** only after identifying the exact attempt. Recovery permits observation without a new submission. A cancellation request is not proof of cancellation.
