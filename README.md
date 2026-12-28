# XField MCP

A Windows stdio server for reviewing image and video jobs before sending them to XField. An MCP client prepares a request. The owner checks the request and its estimated cost in a local panel. Only the originating session can submit the approved plan.

**Start in simulation.** The default transport uses synthetic data, a temporary SQLite journal and no provider account. Media, identifiers and prices in the simulator are fixtures. The panel and tool descriptions are in Russian. This is an independent project. Live provider compatibility and billing have not been verified.

## Install

Use Windows x64, local NTFS storage and CPython 3.12 x64 with Tcl/Tk. Open PowerShell in the checkout. The install step downloads only hash-pinned binary wheels from PyPI. See [dependency notes](DEPENDENCIES.md).

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip --isolated install --disable-pip-version-check --index-url https://pypi.org/simple --only-binary=:all: --require-hashes -r requirements-win312.txt
.\.venv\Scripts\python.exe -m pip check
.\tools\show-config.ps1
```

The last command **prints** a local configuration with absolute paths. Copy just the `xfield` entry into the MCP server map in your client. Preserve any other servers. For clients using `amp.mcpServers`, put the entry under that key. Restart the connection and verify that eight tools appear. Keep the printed paths local.

If script execution is restricted, enter the same values directly in a stdio client.

| Field | Value |
| --- | --- |
| Command | Absolute path to `.venv\Scripts\python.exe` in the checkout |
| Arguments, in order | `-B`, `-X`, `utf8`, absolute path to `run.py`, `--mode`, `simulate`, `--manual` |

The server waits for MCP frames on stdin. Starting it in a plain terminal will not open a chat. Use `--manual` for the tray and local browser, or replace it with `--gui` for a native window. Omitting both in simulation gives a headless connection with no owner approval surface.

## First simulated job

1. In the Windows notification area choose **Открыть панель**. From the same tray menu choose **Привязать вкладку** and type the eight digits from the tab into the Windows dialog. Pairing connects that tab. Each job still needs its own decision. A disconnected tab needs fresh pairing.
2. In **Лимиты и пауза**, configure a synthetic budget. In the **web** form, amounts are integer hundredths. Use `USD`, `Сутки = 500`, `Создание = 100`, `Слоты = 1`, keep `Правка` and `Видео` at zero and leave the status cycle at its default. Enable **Разрешить новые отправки** and save. This example allows up to $1 per simulated image and $5 per day. The native window accepts decimal amounts instead.
3. Ask the client to call `list_models` with `{"kind":"image"}`, then `describe_model` for the model below. Call `prepare` with these arguments.

```json
{
  "operation": "image.generate",
  "model_id": "krea2-gonzalomo-v4-snapshot",
  "prompt": "A ceramic cup on a wooden table",
  "parameters": {},
  "references": [],
  "ceiling": "1.00",
  "currency": "USD"
}
```

4. Check the model, prompt, parameters and estimate. Choose **Отклонить** to exercise rejection, or **Разрешить** for one simulated submission. A plan expires after five minutes. Changes to the limits invalidate prior plans.
5. Have the original client check `list_jobs` with the returned `plan_id`. It may wait for up to 15,000 ms using `wait_ms`. After confirmation, call `submit` once with the same `plan_id`. Some clients require another message after approval.
6. Use `status` with the returned `job_id`, respecting the polling delay. Call `fetch` on completion. To request cancellation use `cancel` once and check `status` again. The simulator returns synthetic media regardless of the prompt. Stopping the process discards its temporary session.

## Boundaries

- No MCP tool can grant approval or raise the owner's limits. Owner decisions apply to a specific request snapshot. Other processes running under the same Windows user remain trusted.
- If a submission is reported as `UNKNOWN_SUBMISSION`, do **not** submit again or recreate the plan. Reconcile the provider history with the journal first. Local deduplication cannot guarantee remote delivery.
- [Live integration notes](docs/live.md) describe a separate account setup, persistent state and possible costs. No live profile or key is distributed.

## Run the checks

Run from the checkout after installation. Both suites create temporary fixtures. No provider account or browser is required.

```powershell
.\.venv\Scripts\python.exe -B -S -X utf8 -m tests.offline_acceptance
.\.venv\Scripts\python.exe -B -X utf8 -m tests.http_acceptance
```

The first suite installs a Python audit hook before site packages, blocks Python sockets and DNS, and tests real MCP SDK stdio, job recovery, filesystem checks and concurrent reservations. Windows may skip the file symlink case without the required privilege. Junction and hard link checks require a writable NTFS temporary directory. The second suite permits only local HTTP to `127.0.0.1` and denies DNS in its test guard. These checks do not validate a live account, a browser pairing session or the network behavior of native libraries.
