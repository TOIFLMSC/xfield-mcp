# Зависимости и лицензии

[`requirements-win312.txt`](requirements-win312.txt) фиксирует версии и SHA-256 колёс PyPI для Windows x64 и CPython 3.12. Установленные колёса содержат собственные файлы лицензий в `.dist-info\licenses`.

Панель использует локальный комплект [Fine Design](xfield_mcp/family/manifest.json): общие стили и компоненты, [Inter Latin и Cyrillic](xfield_mcp/family/assets/LICENSE-inter.txt) и [значки Lucide](xfield_mcp/family/assets/LICENSE-lucide.txt). Распространяйте обе лицензии вместе с комплектом. Для обновления пересоберите `node tools/build-portable.mjs` в Fine Design, проверьте контрольные суммы из манифеста и перенесите его, `family.css`, `family.js` и `assets/` вместе. При изменении шрифтов отдельно проверьте их происхождение и контрольные суммы в проверке исходников.

Оба файла Inter 4.001 совпадают с [@fontsource-variable/inter 5.2.5](https://www.npmjs.com/package/@fontsource-variable/inter/v/5.2.5). Уведомление из метаданных обоих шрифтов: Copyright 2016 The Inter Project Authors (https://github.com/rsms/inter). Лицензия: SIL Open Font License 1.1.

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

При отдельном распространении готового окружения или колёс нужно проверить условия вложенных библиотек и сохранить их уведомления, в частности для FFmpeg, кодеков, Pillow и pywin32. Окружение и колёса не входят в поставку.
