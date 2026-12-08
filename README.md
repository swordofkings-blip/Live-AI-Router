# Live AI Router

**English** | [日本語](README.ja.md)

An OpenAI-compatible (`/v1/chat/completions`) **5-stage privacy-preserving & multi-model routing gateway**, primarily designed for **Hermes Agent (Desktop / CLI)** and compatible with any OpenAI-compatible client.

Start the server and open `http://127.0.0.1:8086` to manage encrypted API keys, feature toggles, and routing rules directly from the local web UI. Prompt instructions for opening the settings page or secure input container from chat are injected automatically by the router — no edits to `SOUL.md` or `AGENTS.md` required.

---

## 5-Stage Pipeline Architecture

1. **Stage 1 — Mechanical Secure Tagging (`secure_tags.py`)**
   - Masks credit card numbers (Luhn-verified, half/full-width), passwords, secret question answers, API keys/tokens, and user-registered addresses/phone numbers (with variation normalization) into semantic tags such as `<パスワード>` or `<自宅の住所>`.
   - Stores registered secrets in `tags.json` using OS-native encryption (Windows DPAPI / macOS Keychain + Fernet / Linux Secret Service + Fernet), with a loopback-only one-time web form (`/secure-input`) so secrets never touch the AI or chat history.
   - **Local tool-call expansion (address-only by default)**: Allowed tags (e.g. `<自宅の住所>`) are decrypted locally right before tool execution and automatically re-masked in tool results on the next turn — enabling weather/map lookups without exposing your real address to cloud models (passwords/secrets stay non-expandable by default).
2. **Stage 2 — Local PII Final Guard (`local_pii_guard.py`)**
   - Runs a local guard model (e.g., `Qwen3Guard-Gen-0.6B` on `:8087`) to catch unmasked raw PII that slipped past Stage 1 and abort cloud transmission (`balanced` / `strict` modes).
3. **Stage 2.5 — Logical Session Buffer (`session_buffer.py`)**
   - Keeps logical conversation continuity across Gemini Live's ~8-minute physical WebSocket rebuilds and client-side session resets without modifying Hermes. Stores only Stage 1 tagged text in an isolated SQLite DB (`session_buffer.db`), injecting a budgeted restore packet (`pinned` corrections/decisions → structured work state → recent turns → asymmetric Gemini Embedding semantic recall with `gemini-embedding-2` → `gemini-embedding-001`, configurable in `/settings`). Fails open when embeddings are disabled or unavailable, and cleanly coexists with `Hermes-RAG-for-Gemini`.
4. **Stage 3 — Google Decisions API Traffic Router (`decision_router.py`)**
   - Uses `gemini-decision-1` to route each turn to the best backend based on natural-language criteria (`backend_criteria`), failing open on router errors and automatically falling back to the default backend if a routed backend becomes unreachable.
   - Includes active health probing via `GET /health?probe=1` and a live status bar at the top of `/settings`.
4. **Stage 4 — Multi-Model Backends**
   - `gemini_live` (`live_backend.py`): Gemini Live API over persistent WebSocket with multi-tier fallback and session compaction (automatically sets `thinkingLevel: "LOW"` when the model name contains `extended-thinking`).
   - `openai_compat` (`openai_backend.py`): OpenAI, DeepSeek, OpenRouter, Ollama, LM Studio, llama.cpp, etc.
   - `anthropic` (`anthropic_backend.py`): Native Anthropic Messages API (Claude direct, with tool use support).
   - `gemini_image` (`gemini_image_backend.py`): Gemini image generation (e.g., Nano Banana / `gemini-2.5-flash-image`), saving images locally and returning Markdown links.
5. **Stage 5 — Irodori-TTS Voice Notifications (`irodori_say.py`)**
   - Sends `<say>...</say>` tags to a local Irodori-TTS player (OFF by default).

---

## Quick Start

### Hermes Agent Users (Windows)

Automatically detects Hermes's bundled Python runtime and libraries — no extra Python setup needed.  
Place the `live-ai-router` folder anywhere (or inside your Hermes folder) and double-click **`start-router.bat`**, or run from a terminal:

```bat
cd live-ai-router
start-router.bat
```

### Standalone Usage (macOS / Linux / Without Hermes)

```bash
cd live-ai-router
pip install -r requirements.txt
python server.py
```

### Initial Setup

1. Open **http://127.0.0.1:8086** in your browser (auto-initializes `router.json` from `router.example.json` on first launch and redirects to `/settings`).
2. Register your Google API key (and any DeepSeek / Anthropic keys) in the **Encrypted API Key Vault** at the top.
3. Adjust Stage 1–5 toggles or Stage 3 routing rules and click **Save** (applied immediately without restart).

### Client Connection

For **Hermes Desktop / CLI**, double-click **`register-hermes.bat`** to automatically add `live-ai-router` to `config.yaml` (creates a timestamped backup and never overwrites existing entries).  
To add it manually in **Hermes Desktop**, open **Settings → Providers → Custom Endpoints**, click **`New endpoint`** at the bottom, fill in the values below, click **Save** (and optionally **Test**), then click **Use** on the new entry:

- **Name / Provider ID**: `live-ai-router`
- **Endpoint URL**: `http://127.0.0.1:8086/v1`
- **API Mode**: `Chat Completions` (or `Auto-detect`)
- **Default Model**: `auto` (keep **Discover models** checked to auto-fetch from `/v1/models`; `auto` = Stage 3 automatic routing [recommended], specific backend IDs like `live` = pin to that backend)
- **Reasoning / Think Level (recommended)**: `Medium` (balanced everyday use) or `High` (deeper step-by-step verification and design reasoning)
- **API Key**: any dummy string (e.g. `local-not-needed`)

For **Hermes CLI**, add to `config.yaml` (other OpenAI-compatible clients use the same Endpoint URL, Model, and dummy API Key):

```yaml
model:
  provider: custom
  base_url: http://127.0.0.1:8086/v1
  default: auto
```

### Auto-Start at Login (Windows)

Double-click **`install-startup.bat`** to register a logon task (or **`uninstall-startup.bat`** to remove). To also auto-start Stage 2 PII Guard:

```powershell
.\install-startup.ps1 -IncludeGuard
```

*(On macOS / Linux, run `python server.py` via `launchd` or `systemd --user`.)*

---

## Security Design

- **Zero plaintext secrets on disk**: `api_keys.json` and `tags.json` are OS-encrypted and excluded by `.gitignore`. `router.json` never stores API keys (any accidental `api_key` field is stripped automatically).
- **Write-only key UI**: `GET /internal/api-keys` returns only registration status and encryption scheme — key values and ciphertexts are never sent back to the browser.
- **Loopback-only access**: By default (`server.loopback_only: true`), all non-loopback (`127.0.0.1` / `::1`) requests are rejected with HTTP `403`. Even if disabled, `/settings`, `/secure-input`, and `/internal/*` remain strictly loopback-only.
- **Header auth & error redaction**: API keys are sent via headers (`x-goog-api-key` / `x-api-key` / `Authorization`) and redacted (`***`) if reflected in error responses.

---

## Design Tip: Stage 3 Routing vs. Agent Tools / Skills

- **Best for Stage 3 direct routing:** one-shot image generation without conversation-model overhead, plain OpenAI-compatible chat UIs without built-in tools, and automatic routing of coding or writing turns to DeepSeek / Claude / local LLMs.
- **Best for agent tools / skills:** multi-step workflows (write article → generate image → save file), context-aware prompt refinement, and invoking autonomous CLI agents (such as `agy` or Claude Code).

---

## Optional Companion Setups (Stage 2 & Stage 5)

Leave them OFF in `/settings` if you don't need them.

### Stage 2: Local PII Guard (`llama.cpp` + `Qwen3Guard-Gen-0.6B`)

- **[llama.cpp](https://github.com/ggml-org/llama.cpp)**: Local OpenAI-compatible inference server (`llama-server`) for GGUF models.
- **[Qwen3Guard-Gen-0.6B](https://huggingface.co/Qwen/Qwen3Guard-Gen-0.6B)**: Lightweight multilingual (119 languages) generative safety & PII guardrail model (~462 MB at Q4_K_M), paired with router-side Japanese financial/ID rules. Fits easily alongside other GPU apps and also runs smoothly on CPU-only machines.
  - *If you have extra VRAM, **[Qwen3Guard-Gen-4B](https://huggingface.co/Qwen/Qwen3Guard-Gen-4B)** (~2.5 GB) is also supported as a drop-in upgrade.*

1. Place a GGUF quantization of `Qwen3Guard-Gen-0.6B` (e.g. `Qwen3Guard-Gen-0.6B.Q4_K_M.gguf`, ~462 MB) into `models/`.
2. Start `llama-server` on port `8087` (or run `.\start-guard.ps1` on Windows):
   ```bash
   llama-server -m models/Qwen3Guard-Gen-0.6B.Q4_K_M.gguf --host 127.0.0.1 --port 8087 -c 4096 --alias qwen3guard-0.6b -ngl 99
   ```
   *(AMD Vulkan without Resizable BAR: set `GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM=1` beforehand.)*
3. Enable **Stage 2** in `/settings` (`balanced` recommended).

### Stage 5: Local Voice Notifications (`speech.cpp` + `Irodori-TTS`)

- **[speech.cpp](https://github.com/nyosegawa/speech.cpp)**: Lightweight `ggml`-based C++ local speech engine (CPU / Metal / Vulkan) with an OpenAI-compatible `speech serve` endpoint.
- **[Irodori-TTS](https://github.com/Aratako/Irodori-TTS)** ([Hugging Face Collection](https://huggingface.co/collections/Aratako/irodori-tts)): Lightweight Japanese-focused Flow Matching TTS model by Aratako supporting voice cloning and emoji-driven emotion control.

1. Prepare the `speech.cpp` binary and `Irodori-TTS-v4.1-Small-MF` GGUF files in `SPEECH_MODEL_DIR`.
2. Create a voice embedding from a reference `.wav`:
   ```bash
   speech voice irodori-tts-mf reference.wav myvoice.voice.gguf
   ```
3. Start `speech serve` on `127.0.0.1:18080`:
   ```bash
   speech serve irodori-tts-mf --add-voice myvoice=myvoice.voice.gguf --host 127.0.0.1 --port 18080
   ```
4. Start a local `/say` player (default `http://127.0.0.1:18081/say`, accepting `POST {"text": "...", "voice": "myvoice"}` and synthesizing via `:18080/v1/audio/speech`).
5. **Recommended (Hermes-only voice output via bundled plugin)**:
   - Keep `irodori_tts.mode: "passthrough"` (default in `router.example.json`) so Live AI Router passes `<say>...</say>` through only when the client's system prompt (e.g., Hermes `SOUL.md`) requests it, and does not speak on direct API or background calls.
   - Install the bundled Hermes plugin [`plugins/irodori-notify`](plugins/irodori-notify/) via:
     ```bash
     python register-hermes.py --install-irodori-plugin
     ```
     (or copy `plugins/irodori-notify` into `<HERMES_HOME>/plugins/irodori-notify` and restart Hermes).
   - Alternatively, if you use a non-Hermes client, you can enable **Stage 5** directly in `/settings` (`mode: "router"`).

---

## Recommended Companion Plugin: [`Hermes-RAG-for-Gemini`](https://github.com/swordofkings-blip/Hermes-RAG-for-Gemini) (for Hermes Agent)

If you already use a Google API key with Live AI Router, pairing it with the companion Hermes Agent plugin **[`Hermes-RAG-for-Gemini`](https://github.com/swordofkings-blip/Hermes-RAG-for-Gemini)** (unlimited long-term RAG memory powered by Gemini Embedding 2 & 1 + Decisions API noise filter & parallel reranker) is recommended.  
*Note: If you already use another long-term memory / RAG plugin (such as MemT or Mem0), avoid running both at the same time to prevent duplicate context injection or conflicting memory writes.*

---

*Disclaimer: This is an independent open-source project and is not an official product of Google LLC or any other referenced vendor, nor is it affiliated with, endorsed by, or sponsored by them.*
