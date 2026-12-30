[English](./README.md) | [Русский](./README.ru.md) | [简体中文](./README.zh-CN.md) | **Español**

# Local-Agent-Kit - Puentes POSIX Sin Dependencias para vLLM/Qwen Local y Control Móvil en Telegram

**Local-Agent-Kit** (`local-agent-kit`) es una suite MIT sin dependencias en tiempo de ejecución (`"dependencies": {}`) de puentes de infraestructura POSIX (`Linux` / `macOS`, o `WSL2` en Windows) construida exclusivamente sobre las bibliotecas estándar de Node.js `>= 20` y Python `>= 3.10`: un proxy HTTP/1.1 de cabeceras canónicas y alias de modelos para `vLLM`, un plugin multimodal de recuperación y límite de imágenes `tool_result` para Claude Code Router v3 (`@musistudio/claude-code-router >= 3.0`) y un control remoto móvil en Telegram con perímetro de solo lectura por defecto.

[Por qué Local-Agent-Kit](#por-qué-local-agent-kit) · [Inicio Rápido](#inicio-rápido) · [Arquitectura](#arquitectura-de-los-tres-puentes) · [CLI y Códigos](#referencia-cli-y-códigos-de-salida) · [Seguridad](#perímetro-de-seguridad-y-modo-solo-lectura) · [Ecosistema](#ecosistema-shipsense) · [Créditos y Licencia](#créditos-y-licencia)

---

## Por qué Local-Agent-Kit

Conectar agentes de programación (Claude Code mediante CCR v3, Antigravity `agy`, Codex, OpenCode) contra servidores GPU locales (`vLLM`, `llama-proxy`, `Qwen3-Coder`, `Qwen-VL`) expone tres fallos recurrentes de infraestructura que inflan el contexto o interrumpen sesiones largas:

- **Rechazo de cabeceras HTTP en minúsculas y rotación de modelos (`vllm-bridge`):** Node.js `undici` envía cabeceras en minúsculas (`content-length`) que proxies C++ estrictos rechazan con `HTTP 400`, mientras que `vLLM` carece de un endpoint `GET /slots` estilo `llama.cpp`. `vllm-bridge` normaliza cabeceras en un bucle secuencial HTTP/1.1 sin condiciones de carrera, bloquea request smuggling, sirve `/slots` sobre `/metrics` de Prometheus en conexiones keep-alive y ofrece valores passthrough no invasivos junto con un preset opcional antibucles para `Qwen3-Coder`.
- **Pérdida de imágenes `tool_result` y errores `--limit-mm-per-prompt` (`ccr-image-cap`):** La conversión de bloques Anthropic `tool_result` a mensajes OpenAI convierte capturas base64 en texto plano masivo, y abrir una quinta imagen derriba la sesión de `vLLM` con `HTTP 400`. `ccr-image-cap` verifica los bytes mágicos de `PNG`/`JPEG`/`WebP`/`GIF`, restaura bloques `image_url` en CCR v3 (`@the-next-ai/ai-gateway`) y aplica una ventana deslizante con las `CCR_MAX_IMAGES` imágenes más recientes.
- **Bots móviles de Telegram inseguros o bloqueantes (`telegram-agent-bridge`):** Los scripts caseros de Telegram suelen habilitar ejecución shell irrestricta o bloquear el bucle de polling durante llamadas al LLM local. `telegram-agent-bridge` opera por defecto en modo `plan` de solo lectura real (`agy --mode plan` sin `command(*)` ni `write_file`), adquiere `poller.lock` antes de `getUpdates`, ejecuta consultas `openai_local` de forma asíncrona en `runner.py` para que `/stop` responda al instante y confina `/get` y `SEND_FILE:` estrictamente dentro de `ALLOWED_WORKSPACES`.
- **Cero dependencias runtime en npm o pip:** El proxy HTTP, el plugin CCR v3, el poller independiente de Telegram (`urllib.request`), los bloqueos `fcntl` y las plantillas `systemd --user` funcionan sin paquetes externos (`faster-whisper` es opcional para notas de voz).

---

## Inicio Rápido

Requiere **Linux o macOS** (o **WSL2** en Windows), **Node.js >= 20** y **Python >= 3.10**.

```bash
# 1. Ejecutar los >= 50 tests offline unitarios y de loopback en los 3 módulos (sin GPU, .git ni red):
npx --yes github:Avalon-27reg/local-agent-kit selftest

# 2. Verificar versiones de Node/Python y permisos 0600 del archivo env (nunca lee ni imprime secretos):
npx --yes github:Avalon-27reg/local-agent-kit doctor --env-path ~/.config/local-agent-kit/agent-kit.env

# 3. Imprimir el fragmento JSON listo para Claude Code Router v3 (@musistudio/claude-code-router >= 3.0):
npx --yes github:Avalon-27reg/local-agent-kit print-ccr-config

# 4. Iniciar el proxy HTTP/1.1 local hacia vLLM (127.0.0.1:8096 -> 127.0.0.1:8000):
npx --yes github:Avalon-27reg/local-agent-kit vllm-bridge --host 127.0.0.1 --port 8096 --upstream-host 127.0.0.1 --upstream-port 8000

# 5. Iniciar el control remoto independiente en Telegram o previsualizar unidades systemd --user:
npx --yes github:Avalon-27reg/local-agent-kit telegram-bridge --transport standalone
npx --yes github:Avalon-27reg/local-agent-kit install-systemd --dry-run
```

---

## Arquitectura de los Tres Puentes

Las guías detalladas bilingües se encuentran en [`docs/en/`](./docs/en/) y [`docs/ru/`](./docs/ru/) ([`vllm-bridge.md`](./docs/en/vllm-bridge.md), [`ccr-image-cap.md`](./docs/en/ccr-image-cap.md), [`telegram-agent-bridge.md`](./docs/en/telegram-agent-bridge.md), [`security.md`](./docs/en/security.md)):

| Módulo | Entorno | Propósito y Garantías Clave |
|---|---|---|
| [`packages/vllm-bridge`](./docs/en/vllm-bridge.md) | Python `>= 3.10` (`asyncio`) | Cabeceras canónicas `Title-Case`, reescritura de `Host`, modo passthrough por defecto, defensas `400` CL/TE smuggling y `413`, streaming SSE y `/slots` keep-alive (`<= 4 MiB` `/metrics`) |
| [`packages/ccr-image-cap`](./docs/en/ccr-image-cap.md) | Node.js `>= 20` ESM (CCR v3) | Recupera imágenes `PNG`/`JPEG`/`WebP`/`GIF` verificadas por bytes mágicos desde `tool_result` de Anthropic hacia `image_url` de OpenAI y limita el historial a `CCR_MAX_IMAGES` |
| [`packages/telegram-agent-bridge`](./docs/en/telegram-agent-bridge.md) | Python `>= 3.10` (`urllib` + `fcntl`) | Transportes `standalone` y `hermes`; backends `agy`, `openai_local` asíncrono y `custom_argv`; modo `plan` solo lectura, Topics, ramas por Reply, `/stop` con `killpg` y `faster-whisper` opcional |

---

## Referencia CLI y Códigos de Salida

```bash
# Instalar unidades systemd --user (con Restart=on-failure y RestartPreventExitStatus=78;
# desde caché efímera de npx sincroniza automáticamente el runtime en ~/.local/share/local-agent-kit o --install-dir):
npx --yes github:Avalon-27reg/local-agent-kit install-systemd \
  --target-dir ~/.config/systemd/user \
  --install-dir ~/.local/share/local-agent-kit \
  --env-path ~/.config/local-agent-kit/agent-kit.env
```

| Código de Salida | Significado | Causa Habitual |
|---|---|---|
| `0` | Éxito | `selftest` completado, `doctor` válido (`0600`), configuración impresa o parada limpia |
| `1` | Error de ejecución o bloqueo | `poller.lock` ya ocupado por otro poller antes de `getUpdates`, o permisos de `--env-path` más abiertos que `0600` |
| `2` | Error de uso o plataforma | Windows nativo `win32` fuera de `WSL2`, Node `< 20`, Python `< 3.10` o subcomando/opción desconocidos |
| `78` | Error fatal de configuración (`EX_CONFIG`) | Bind no-loopback en `vllm-bridge` sin `VLLM_BRIDGE_ALLOW_REMOTE=1`, `OWNER_TELEGRAM_ID` inválido, `ALLOWED_WORKSPACES` inseguro o `HTTP 409 Conflict` en Telegram |

---

## Perímetro de Seguridad y Modo Solo Lectura

- **Perímetro `plan` de Solo Lectura Real (`AGENT_ALLOW_WRITE=0`):** Tanto `bridge.py` como `runner.py` bloquean comandos `work`, `/mode work` y la reanudación de sesiones `work` previas salvo que `AGENT_ALLOW_WRITE=1`; en modo `plan`, `agy` se ejecuta con `--mode plan` y `read_file` restringido a `[cwd, inbox_dir, out_dir]` (**estrictamente sin `command(*)` ni `write_file`**). Al activar `AGENT_ALLOW_WRITE=1`, ejecute el servicio en un contenedor o usuario del sistema sin privilegios (véase [`docs/en/security.md`](./docs/en/security.md)).
- **Sandbox Estricto de Archivos por Workspace:** `/get` y `SEND_FILE:` validan `realpath` y permiten archivos exclusivamente dentro de `ALLOWED_WORKSPACES` y `job_dir/out` (`0` acceso a `/`, `$HOME` o `/tmp`, bloqueando enlaces simbólicos externos y `.env*`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.config/gh`, `.npmrc`, `*.pem`, `*.key`, `*secret*`, `*token*`, `*credential*`).
- **Garantías de Loopback e Instancia Única:** `vllm-bridge` rechaza `0.0.0.0` con `exit 78` sin `VLLM_BRIDGE_ALLOW_REMOTE=1`; `poller.py` bloquea `poller.lock` antes de llamar a `getUpdates`, enmascara tokens como `<bot_id>:[REDACTED]` y las unidades `systemd` fijan `RestartPreventExitStatus=78`.

---

## Ecosistema ShipSense

Local-Agent-Kit forma parte de una línea de productos open-source para ingeniería disciplinada asistida por IA:

| Producto | Enfoque | Estado |
|---|---|---|
| **[ShipSense](https://github.com/Avalon-27reg/shipsense)** | Toolkit CLI sin dependencias, 66 reglas de producción, guardianes mecánicos de código y 19 skills portables | Disponible (MIT) |
| **[ShipQueue](https://github.com/Avalon-27reg/shipqueue)** | Arnés autónomo multimodelo y cola de entregas que ejecuta planes auditados de ShipSense | Disponible (MIT) |
| **[ShipBench](https://github.com/Avalon-27reg/ship-bench)** | Benchmark visual de dos niveles en TypeScript con tests ocultos, verificación offline en Playwright y tarjetas Before/After | Disponible (MIT) |
| **[Founder-Mastery](https://github.com/Avalon-27reg/founder-mastery)** | Consejo asesor no técnico para fundadores (copywriting, visibilidad GEO en IA, gestión, RR.HH., operaciones, finanzas) y paquete `.docx` | Disponible (MIT) |
| **[ShipGraphic](https://github.com/Avalon-27reg/shipgraphic)** | CLI sin dependencias de infografías vectoriales SVG, HTML y PNG a partir de un DSL de texto compacto | Disponible (MIT) |
| **Local-Agent-Kit** | Puentes de infraestructura para agentes locales vLLM/Qwen (límite de imágenes multimodal, proxy de cabeceras y control remoto móvil en Telegram) | Este repositorio (MIT) |

---

## Créditos y Licencia

- **Licencia:** Publicado bajo la [Licencia MIT](./LICENSE).
- **Avisos de Terceros:** `Local-Agent-Kit` se distribuye sin dependencias npm en tiempo de ejecución (`"dependencies": {}`), empleando las bibliotecas estándar de Node.js `>= 20` y Python `>= 3.10`. Los guardianes del repositorio adaptan conceptos de `ShipSense` y `addyosmani/agent-skills` (`MIT`). Las integraciones opcionales (`@musistudio/claude-code-router >= 3.0` y `faster-whisper`) se instalan por separado. Detalles completos en [CREDITS.md](./CREDITS.md).
