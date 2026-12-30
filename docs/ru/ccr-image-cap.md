# ccr-image-cap - Восстановление и лимит мультимодальных картинок для CCR v3

`packages/ccr-image-cap/ccr-image-cap.mjs` - нативный плагин провайдера для **`@musistudio/claude-code-router >= 3.0`** (`@the-next-ai/ai-gateway`).

## Какую проблему решает модуль

1. **Потеря изображений из `tool_result` при конвертации Anthropic -> OpenAI:** когда Claude Code читает скриншот или схему и отправляет запрос через Claude Code Router v3 в OpenAI-совместимую мультимодальную модель (например локальную Qwen-VL / vLLM), базовый конвертер сериализует массив `tool_result` в обычную строку внутри `role: "tool"`. В результате контекст переполняется сотнями килобайт сырого base64 вместо визуальных токенов.
2. **Обрыв сессии на лимите `--limit-mm-per-prompt`:** локальные серверы vLLM ограничивают число картинок в одном запросе (обычно `4` изображения). Так как агент пересылает всю историю диалога на каждом шаге, открытие пятого скриншота обрывает сессию с ошибкой `HTTP 400 At most 4 image(s) may be provided in one prompt`.

## Контракт протокола и проверка магических байтов

`ccr-image-cap` подключается к `transformRequest` (`createGatewayPlugin()`) строго для пары `sourceAdapterKey === "anthropic_messages"` и `targetProvider === "openai"`:

| Возможность | Гарантия |
|---|---|
| Поддерживаемые форматы | `image/png`, `image/jpeg`, `image/webp` и `image/gif` (`GIF87a` / `GIF89a`) со сверкой канонического base64 и сигнатуры байтов |
| Смешанный текст + картинки | Сохраняет текст в `role: "tool"` и выносит мультимодальные блоки `image_url` в сообщение `role: "user"` сразу после всей пачки результатов инструментов |
| Нетронутые запросы | Прямые OpenAI-клиенты, обычные JSON-массивы, SVG, внешние URL, неизвестные ключи и битые сигнатуры проходят без изменений |
| Скользящее окно (`CCR_MAX_IMAGES`) | Оставляет только `CCR_MAX_IMAGES` самых свежих изображений во всём запросе (включая фото пользователя); старые заменяются короткой текстовой пометкой |
| Защита от невалидных чисел | Строгая проверка целого числа `CCR_MAX_IMAGES >= 1` (по умолчанию `4`); значения `"abc"`, `"0"`, `"-5"` или `""` безопасно возвращают `4` без `NaN` |
| Журнал без утечек | В лог пишутся только `{ event, requestId, imageCount, resultCount }` и `{ event, requestId, dropped, kept }` - без base64, промптов и ключей |

## Подключение в Claude Code Router v3

Выведите готовый JSON-фрагмент подключения с точным путём к файлу плагина (при запуске из временного кэша `npx` runtime-файлы автоматически синхронизируются в `${XDG_DATA_HOME:-~/.local/share}/local-agent-kit` или `--install-dir <dir>`, чтобы `modulePath` не зависел от очистки кэша):

```bash
npx --yes github:Avalon-27reg/local-agent-kit print-ccr-config
```

Добавьте `coreGatewayPlugin` в `coreGateway.config.plugins` вместе с wrapper-разрешением `ccrWrapperPlugin` (`permissions: ["core-gateway-config"]`) через штатный механизм конфигурации CCR v3 в момент отсутствия активных запросов.

## Офлайн-проверка и живой интеграционный тест

В `packages/ccr-image-cap/tests/` входят два взаимодополняющих уровня автотестов:

```bash
# 1. Автономные юнит-тесты и loopback HTTP-конвейер (включая PNG > 300 000 байт base64):
node --test packages/ccr-image-cap/tests/*.test.mjs

# 2. Живой интеграционный прогон с установленным @the-next-ai/ai-gateway:
CCR_AI_GATEWAY_ENTRY=/path/to/@the-next-ai/ai-gateway/dist/index.js node --test packages/ccr-image-cap/tests/gateway-live.test.mjs
```
