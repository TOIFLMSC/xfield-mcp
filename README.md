# XField MCP

A Windows stdio server for reviewing image and video jobs before sending them to XField. An MCP client prepares a request. The owner checks the request and its estimated cost in a local panel. Only the originating session can submit the approved plan.

**Start in simulation.** The default transport uses synthetic data, a temporary SQLite journal and no provider account. Media, identifiers and prices in the simulator are fixtures. The panel and tool descriptions are in Russian. This is an independent project. Live provider compatibility and billing have not been verified.

## Install

Use Windows x64, local NTFS storage, CPython 3.12 x64 and a modern browser. Open PowerShell in the checkout. The install step downloads only hash-pinned binary wheels from PyPI. See [dependency notes](DEPENDENCIES.md).

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip --isolated install --disable-pip-version-check --index-url https://pypi.org/simple --only-binary=:all: --require-hashes -r requirements-win312.txt
.\.venv\Scripts\python.exe -m pip check
.\tools\show-config.ps1
```

The last command **prints** a local configuration with absolute paths. Copy just the `xfield` entry into the MCP server map in your client. Preserve any other servers. For clients using `amp.mcpServers`, put the entry under that key. Restart the connection and verify that eight tools appear. Keep the printed paths local.

On a slow start, a client can fall back to `initialize` while its opening `server/discover` probe is still in flight. XField accepts either startup sequence on the same stdio connection. Once the client starts using tools, it cannot switch protocols. If the client shows no tools, check the tool list after reconnecting in simulation. Do not repeat a submission to test the connection.

If script execution is restricted, enter the same values directly in a stdio client.

| Field | Value |
| --- | --- |
| Command | Absolute path to `.venv\Scripts\python.exe` in the checkout |
| Arguments, in order | `-B`, `-X`, `utf8`, absolute path to `run.py`, `--mode`, `simulate`, `--manual` |

The server waits for MCP frames on stdin. Starting it in a plain terminal will not open a chat. Use `--manual` for the local browser panel. Legacy `--gui` also opens Manual. Omitting both in simulation gives a headless connection with no owner approval surface. The notification area icon opens Manual and ends the session. All setup and owner decisions take place in the browser.

## Check catalogs in Manual

Open **Каталоги** in the panel, then choose **Проверить каталоги**. To try the same check **before setup**, without an MCP client, account, journal or queue, run this from the checkout:

```powershell
.\.venv\Scripts\python.exe -B -X utf8 run.py --manual --catalog
```

This opens Manual in simulation. It does not contact XField or access saved keys. The standalone demo has four image and six video models with **synthetic** schemas and prices. Expand a model to see the input structure and, where applicable, select a resolution and duration. The estimate rounds the total up to hundredths. This calculator never edits a plan or grants consent. Without a local map, Manual cannot confirm a match. Close the session from the tray.

For the catalog Krea and Qwen examples use `num_inference_steps`. For Wan and HappyWan choose one of nine `resolution` values, e.g. `720p_portrait` or `1080p_square`, rather than a separate orientation. Missing rates are not inferred from the landscape price. A field shown in diagnostics is not necessarily available to the agent. Check `unsupported_fields` in `describe_model`. Each approval covers one result: `num_images` must be 1 even if the provider schema allows more.

In simulation, `seedream-5.5-edit` and `wan-2.7-edit` accept 1–9 local images. For `minimax-h3-character-swap`, pass `references` as a local MP4 (up to 20,000,000 bytes) followed by 1–3 images, and `duration` between 4 and 30 seconds. Manual shows a still from the video, not the full clip. The MP4 input path is **simulation only**. Call `describe_model` for the selected model's limits. Never pass links or file contents in parameters.

In [live Manual](docs/live.md#local-provisioning), open **Подключение** and save a dedicated XField key. Manual reads both catalogs after saving and when opening the connection with a saved key. Choose models with their switches and set a daily budget and concurrency under **Лимиты**. No file import or local renewal is required. Saving the key does not grant permission to submit jobs. The optional [standalone catalog page](docs/live.md#read-the-catalogs-before-provisioning) uses separate storage and only checks catalogs on request.

The manual check is optional and never grants consent. For each new plan, `prepare` reads the selected model's catalog again, even after a recent check. Before reserving an approved submission, `submit` repeats that read and compares the request with the approved snapshot. If the catalog is unavailable or the model no longer matches, no job is sent. Looking up an existing job does not trigger this preflight.

## First simulated job

1. In the Windows notification area choose **Открыть панель**. The queue opens without a code. Reloading or reconnecting restores the tab while its original process is alive. For a new tab or process, use the tray again. Keep the one-use opening link private. A browser may copy session storage when duplicating a tab.
2. Open **Лимиты**. In simulation, set a daily budget of `5.00` USD and one concurrent job. Use a comma or decimal point. Turn on **Разрешить новые отправки**, leave pause off and save. The budget covers image creation, editing and video together. A zero budget disables new submissions.
3. Ask the client to call `list_models` with `{"kind":"image"}`, then `describe_model` for the model below. Call `prepare` with these arguments.

```json
{
  "operation": "image.generate",
  "model_id": "krea2-gonzalomo-v4-snapshot",
  "prompt": "A ceramic cup on a wooden table",
  "parameters": {},
  "references": []
}
```

4. Check the model, prompt, parameters and estimate. Choose **Отклонить** to exercise rejection, or **Разрешить** for one simulated submission. A plan expires after five minutes. Changes to the limits invalidate prior plans.
5. Keep the original client running. Check `list_jobs` with the returned `plan_id` and `wait_ms` up to 15,000. While `review.state` is `CONSENT_REQUIRED`, wait again. Only `CONFIRMED` permits the client to call `submit` once with that plan ID and fingerprint. No chat message is needed.
6. Use `status` with the returned `job_id`, respecting the polling delay. Call `fetch` on completion. To request cancellation use `cancel` once and check `status` again. The simulator returns synthetic media regardless of the prompt. Stopping the process discards its temporary session.

### One approval with the Python SDK

Instead of calling `prepare` yourself, pass its arguments to the [client helper](xfield_mcp/client.py) in an initialized MCP `ClientSession` connected to Manual:

```python
from xfield_mcp.client import run_job

reply = await run_job(session, request)
```

Keep the session open. The helper prepares one plan, waits for the owner in Manual, submits the approved version and fetches the completed file. A changed price requires a new decision in Manual. `FETCHED` means the file is available in `outputs`. If the session breaks or the outcome is uncertain, inspect the journal before doing anything else. Never restart `run_job` to recover a download: use `fetch` with the existing job ID.

`prepare` reports the project's read-only `wait_seconds`. The helper applies this limit separately to checking status and retrieving the file. If time runs out or the next retry would exceed the limit, `WAIT_TIMEOUT` stops the client, not the job. Respect `retry_at` when present, then resume `status` or `fetch` using the returned `job_id`.

The server does not start work on behalf of a disconnected client. Other clients must implement the same steps to continue automatically.

## Reviewing a job

In Manual Web, the remaining amount is a local limit, not the provider balance. If a plan no longer fits the available budget, select it again after the budget recovers. New limits or a competing submission can invalidate a plan. A refreshed queue never sends a request on its own.

The catalog supplies the estimate. `prepare` defaults to USD and has no mandatory per-request limit. An explicit `ceiling` from an older client still applies. When `submit` returns `PRICE_CHANGED`, no generation was sent. Review the same plan in Manual and approve the new price. The originating client must then call `submit` with the same `plan_id` and the new `fingerprint` from `list_jobs(plan_id).review`. Never retry an uncertain submission.

Select a task to see its instruction, inputs, model, count and estimate. Expand **Параметры генерации** for size, aspect ratio, format and model-specific settings. **Полный запрос** shows the request without file bytes. The original session can show these details after approval. Other sessions and restarts do not recover the private request from the journal. After an interrupted action, use **Найти по ID** to check the plan or job before acting again.

An optional `source_thread` object on `prepare` takes an Amp `id` (`T-` plus UUID) and a `title` (1–160 characters). This navigation label is not proof of identity. It is not sent to the provider or saved in the journal. The [optional example](examples/amp-source-thread.ts) is inactive. It expects `mcp__xfield_media_r2__prepare`, whereas the configuration helper prints a server named `xfield`. Verify the actual tool name in your client before adapting the example.

Inspect inputs one at a time. Manual Web does not automatically download completed jobs. Call `fetch` with the `job_id` to save the file. Another session sharing the journal can also fetch it, but only the original session can submit the plan. Only a verified, aligned edit can be compared with its source using **Сравнить**. Unrelated pictures are viewed separately. A missing file or a new session may leave only journal metadata. The panel cannot request arbitrary file paths. Keep the bundled `xfield_mcp/family` assets and licenses together; the browser needs no external font or script host.

Open **Действия с заданием** to check status, request cancellation, retrieve a result or open the verified local file. For a completed job, **Сверить списание** replaces the estimate in the journal with the actual receipt amount. This is a one-time local entry and does not charge the account. Use **Найти по ID** with the local job ID for older jobs outside the visible queue.

A local preflight rejection of `cancel` allows an explicit retry after access is restored. If transmission might have happened, check status instead: `CANCEL_REQUESTED` does not mean cancellation succeeded. A failed download does not cancel the job or release its cost.

## Boundaries

- No MCP tool can grant approval or raise the owner's limits. Owner decisions apply to a specific request snapshot. Other processes running under the same Windows user remain trusted.
- If a submission is reported as `UNKNOWN_SUBMISSION`, do **not** submit again or recreate the plan. Reconcile the provider history with the journal first. Local deduplication cannot guarantee remote delivery.
- [Live integration notes](docs/live.md) describe a separate account setup, persistent state and possible costs. No live profile or key is distributed.

## Run the checks

Run from the checkout after installation. These suites create temporary fixtures. No provider account or browser is required.

```powershell
.\.venv\Scripts\python.exe -B -S -X utf8 -m tests.offline_acceptance
.\.venv\Scripts\python.exe -B -X utf8 -m tests.http_acceptance
.\.venv\Scripts\python.exe -B -X utf8 -m tests.channel_acceptance
```

The first suite installs a Python audit hook before site packages, blocks Python sockets and DNS, and tests real MCP SDK stdio, job recovery, filesystem checks and concurrent reservations. Windows may skip the file symlink case without the required privilege. Junction and hard link checks require a writable NTFS temporary directory. The second suite permits only local HTTP to `127.0.0.1` and denies DNS in its test guard. The third checks the local Manual channel. These checks do not validate a live account or the network behavior of native libraries.

For the optional browser check, run `.\.venv\Scripts\python.exe -B -X utf8 -m tests.manual_acceptance --chrome "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"`. This uses a disposable Chrome profile, a simulated provider and a test controller in place of the tray menu. It checks the Python client's automatic continuation after approval, refusal without submission and a lost submission response without replay.
