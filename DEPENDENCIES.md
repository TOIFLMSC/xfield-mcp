# Зависимости и лицензии

[`requirements-win312.txt`](requirements-win312.txt) фиксирует версии и SHA-256 колёс PyPI для Windows x64 и CPython 3.12. Пакет не содержит колёс, сторонних бинарников или скопированного исходного кода. Установленные колёса содержат собственные файлы лицензий в `.dist-info\licenses`.

| Назначение | Пакеты | Лицензии по метаданным колёс |
| --- | --- | --- |
| MCP stdio | `mcp`, `mcp-types`, `anyio` | MIT |
| JSON Schema | `jsonschema`, `jsonschema-specifications`, `referencing`, `rpds-py`, `attrs` | MIT |
| Windows handles, IOCP | `pywin32` | Python Software Foundation License; у вложенных компонентов отдельные лицензии |
| Декодирование PNG, JPEG, WebP | `pillow` | MIT-CMU |
| Декодирование MP4 и синтетическая видеофикстура | `av` | BSD-3-Clause для PyAV; wheel содержит отдельные FFmpeg и codec DLL |
| Транзитивные | `annotated-types`, `h11`, `pydantic`, `pydantic-core`, `pyjwt`, `truststore`, `typing-inspection` | MIT |
| Транзитивные | `click`, `httpcore2`, `httpx2`, `idna`, `pycparser`, `sse-starlette`, `starlette`, `uvicorn` | BSD-3-Clause |
| Транзитивные | `opentelemetry-api`, `python-multipart`; `cryptography` | Apache-2.0; Apache-2.0 OR BSD-3-Clause соответственно |
| Транзитивные | `cffi`; `typing-extensions` | MIT-0; PSF-2.0 соответственно |

При отдельном распространении готового окружения или колёс нужно проверить условия вложенных библиотек и сохранить их уведомления, в частности для FFmpeg, кодеков, Pillow и pywin32. Эта поставка включает только исходники пакета и lock-файл.
