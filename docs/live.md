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

## Read the catalogs before provisioning

First try [Manual in simulation](../README.md#check-catalogs-in-manual). Before any real read, verify the provider's terms and cost of catalog access and get the account owner's permission. For an authorized read, start Manual with `--manual --catalog --mode live` and no project path. This mode has no MCP session, approval actions, queue or profile storage. Opening the page does not query the provider. Use **Проверить каталоги** and enter the dedicated key only in the masked native dialog. Cancel to skip both requests. Each new check requires a new entry. In a provisioned Manual session, **Каталоги** uses that profile instead.

The check requests only `GET /api/v1/models?kind=image` and `GET /api/v1/models?kind=video` from `xfield.cloud.brutal.ai`. It does not follow redirects, submit sample jobs or test download URLs. Only the initiating tab receives the results. Reloading discards them. The displayed structure omits untrusted values; it is not an importable contract. Review the exact schema separately. Unsupported fields such as `webhook_url` still block use. A catalog match does not establish generation access, confirm a tariff, or test the paid endpoint. Missing price information is unknown, never zero. Do not infer a live rate from simulation.

## Local provisioning

1. In the checkout, set `$server = (Resolve-Path .\run.py).Path` and `$python = (Resolve-Path .\.venv\Scripts\python.exe).Path`. Then change to the **dedicated working directory** and keep that directory as the process working directory for this profile.
2. Run `& $python -B -X utf8 $server --mode live --project $PWD.Path --setup`. Select the reviewed JSON contract and verify the root in the confirmation dialog. This binds local state without sending a job. It creates `inputs` and `outputs` in the working directory.
3. Configure a separate stdio entry with the absolute Python and server paths. Set the process working directory to the bound root. Use `--mode live --project` followed by the absolute bound root **without** `--setup`. The native owner window opens. If the client cannot select this working directory, stay in simulation.
4. Enter the dedicated key only in the native owner window. Never put it in an MCP message, repository, argument, profile or environment variable. Windows DPAPI protects the stored key for the current user. The optional `--manual` panel is for review after provisioning. Keep submission disabled until all policy values are verified.
5. Confirm currency, daily and per-operation limits and concurrency before enabling submissions. Zero disables an operation. A successful catalog read alone does not verify media access. The local estimate rounds up to hundredths and cannot enforce an external billing ceiling.

## Recovery

This distribution uses one local profile per Windows user under `%LOCALAPPDATA%\XField-MCP` and an adjacent initialization marker. Preserve the journal, profile, marker and binding together. Do not delete or replace these files to clear an error. Never share the state or commit it to Git.

A different installation may have its own journal. Do not run the same account across independent journals. Resolve outstanding jobs before any migration or reconfiguration. In particular, a timeout or lost reply can mean that a charge has already occurred. When the outcome is uncertain, compare provider history with the recorded job before taking another action. A cancellation request is not proof of cancellation.
