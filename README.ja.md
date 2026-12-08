# Live AI Router

[English](README.md) | **日本語**

OpenAI 互換（`/v1/chat/completions`）で動作する **5段プライバシー保護＆マルチモデル交通整理ゲートウェイ** です。  
主に **Hermes Agent（Desktop / CLI）** での利用を想定して設計していますが、OpenAI 互換の任意クライアントでも動作します。  
起動後に `http://127.0.0.1:8086` を開くだけで、API キーの暗号化登録・機能切替・モデル振り分け設定をブラウザ上で完結できます（チャットから「設定出して」「セキュアコンテナ出して」と呼び出す指示もルーター側から自動注入されるため、`SOUL.md` や `AGENTS.md` の編集は不要です）。

---

## 5段パイプライン構成

1. **Stage 1: 機械的セキュアタグ化 (`secure_tags.py`)**
   - クレジットカード番号（Luhn 検証・全角/半角対応）・パスワード・秘密の質問の答え・APIキー/トークン・登録済み住所/電話番号（表記揺れ対応）を `<パスワード>` や `<自宅の住所>` 等のタグへ自動置換します。
   - 登録値は OS 暗号化（Windows DPAPI / macOS Keychain + Fernet / Linux Secret Service + Fernet）で `tags.json` に保存され、ワンタイム入力画面（`/secure-input`）経由で AI やチャット履歴に触れさせず登録できます。
   - **ツール実行時のローカル展開（既定で住所のみ許可）**：許可したタグ（例: `<自宅の住所>`）はツール引数へ渡された直前だけローカルで実値へ展開され、返却されたツール結果は次ターン送信前に自動で再マスクされるため、クラウド AI に実住所を見せずに天気や地図検索ができます（パスワード等は既定で非展開）。
2. **Stage 2: ローカル PII 最終ガード (`local_pii_guard.py`)**
   - `Qwen3Guard-Gen-0.6B` 等をローカル推論サーバー（`:8087`）で動かし、Stage 1 をすり抜けた生の個人情報を検知するとクラウド送信を中止します（厳格度 `balanced` / `strict` 切替可）。
3. **Stage 2.5: 論理セッション維持バッファ (`session_buffer.py`)**
   - Gemini Live の約 8 分ごとの物理セッション立て直しやクライアント側リセットをまたいで「論理的に 1 つの会話」を継続します。Stage 1 タグ化済みテキストのみを独立 SQLite（`session_buffer.db`）へ保存し、立て直し時に `pinned`（訂正・決定）→ 作業状態スナップショット → 直近会話 → 非対称 Gemini Embedding 意味検索（`gemini-embedding-2` → `gemini-embedding-001`、`/settings` で変更可）を予算内で復元します。Embedding 障害時は fail-open で継続し、`Hermes-RAG-for-Gemini` とは DB・責務とも完全分離して共存します。
4. **Stage 3: Google Decisions API 交通整理ルーター (`decision_router.py`)**
   - `gemini-decision-1` を使い、日本語の振り分け条件（`backend_criteria`）に従って発話ごとに最適なバックエンドを自動選択します（判定エラー時はフェイルオープン、振り分け先バックエンド障害時は既定バックエンドへ自動フォールバック）。
   - `GET /health?probe=1` および `/settings` 上部の稼働バーから、Stage 2・Stage 5 等のリアルタイム死活監視が可能です。
4. **Stage 4: マルチモデルバックエンド**
   - `gemini_live` (`live_backend.py`)：Gemini Live API（WebSocket 再利用・多段フォールバック・自動再接続圧縮。モデル名に `extended-thinking` が含まれる場合のみ `thinkingLevel: "LOW"` を自動付与）
   - `openai_compat` (`openai_backend.py`)：OpenAI / DeepSeek / OpenRouter / Ollama / LM Studio / llama.cpp 等
   - `anthropic` (`anthropic_backend.py`)：Anthropic Messages API 直叩き（Claude ネイティブ、ツール呼び出し対応）
   - `gemini_image` (`gemini_image_backend.py`)：Gemini 画像生成（Nano Banana / `gemini-2.5-flash-image` 等、ローカル保存＋Markdown リンク返却）
5. **Stage 5: Irodori-TTS 音声通知 (`irodori_say.py`)**
   - `<say>...</say>` タグをローカルの Irodori-TTS プレイヤーへ送信します（既定 OFF）。

---

## クイックスタート

### Hermes Agent ユーザー（Windows）

Hermes 同梱の Python とライブラリを自動検出するため、追加の環境構築は不要です。  
`live-ai-router` フォルダを配置（Hermes フォルダ内または任意の場所）し、フォルダ内の **`start-router.bat`** をダブルクリックして起動します（ターミナルから実行する場合）：

```bat
cd live-ai-router
start-router.bat
```

### 単体利用（macOS / Linux / Hermes なし環境）

```bash
cd live-ai-router
pip install -r requirements.txt
python server.py
```

### 初回設定

1. ブラウザで **http://127.0.0.1:8086** を開く（初回は `router.example.json` から `router.json` を自動生成し、`/settings` へ遷移します）。
2. 上部の **🔑 暗号化 API キー保管庫** から Google API キー（や DeepSeek / Anthropic 等の専用キー）を登録して **🔒 暗号化保存** をクリック。
3. 必要に応じて各 Stage のスイッチや Stage 3 の振り分け条件を編集して **保存**（再起動なしで即時反映）。

### クライアント接続先

**Hermes Desktop / CLI** の場合は **`register-hermes.bat`** をダブルクリックすると、`config.yaml`（バックアップ付き）へ `live-ai-router` が自動登録されます。  
手動で登録する場合は **設定 → プロバイダー → カスタムエンドポイント** を開き、下の **`New endpoint`** を押してから以下を入力して **Save**（必要なら **Test**）→ 一覧の **Use** をクリックします：

- **Name / Provider ID**: `live-ai-router`
- **Endpoint URL**: `http://127.0.0.1:8086/v1`
- **API Mode**: `Chat Completions`（または `Auto-detect`）
- **Default Model**: `auto`（`Discover models` を ON にすると `/v1/models` から自動取得されます。`auto`＝Stage 3 で自動振り分け・推奨／`live` 等のバックエンド ID＝そのバックエンドに固定）
- **Reasoning / 思考レベル（推奨）**: `Medium`（普段使いのバランス重視）または `High`（論理検証・設計判断の精度重視）
- **API Key**: 任意のダミー文字列（例: `local-not-needed`）

**Hermes CLI** の場合は `config.yaml` に以下を追記します（その他の OpenAI 互換クライアントも上記 URL / Model / ダミー API Key で接続できます）：

```yaml
model:
  provider: custom
  base_url: http://127.0.0.1:8086/v1
  default: auto
```

### 自動起動（Windows）

**`install-startup.bat`** をダブルクリックするとログオン時自動起動へ登録されます（解除は **`uninstall-startup.bat`**）。Stage 2 も同時に常駐させる場合は PowerShell から実行してください：

```powershell
.\install-startup.ps1 -IncludeGuard
```

※ macOS / Linux では `launchd` または `systemd --user` で `python server.py` を常駐させてください。

---

## セキュリティ設計

- **平文シークレット保存ゼロ**：`api_keys.json` と `tags.json` は OS 暗号化で保存され、`.gitignore` により除外されます。`router.json` には API キーを保存しません（誤送信時も自動除去）。
- **書き込み専用キー UI**：`GET /internal/api-keys` は登録有無と暗号化方式のみを返し、キー本体や暗号文はブラウザへ返しません。
- **ループバック限定アクセス**：既定（`server.loopback_only: true`）で `127.0.0.1` / `::1` 以外の全接続を HTTP `403` で拒否します。OFF にした場合でも `/settings`・`/secure-input`・`/internal/*` は常にループバック限定のまま保護されます。
- **ヘッダ認証＋エラー時マスク**：API キーはヘッダ（`x-goog-api-key` / `x-api-key` / `Authorization`）で送信し、エラー本文に含まれる場合は `***` でマスクします。

---

## 設計ガイド：Stage 3 ルーティングとエージェント側ツール／スキルの使い分け

- **Stage 3 直行ルーティングが向いている場面**
  - 単発の画像生成を会話モデルを挟まず最速で返したい時、ツール機能を持たないチャット UI から使いたい時、コーディングや長文執筆だけを DeepSeek / Claude / ローカル LLM へ自動振り分けしたい時。
- **エージェント側のツール／スキル呼び出しが向いている場面**
  - 記事作成 → 画像生成 → ファイル保存のような複合作業、会話文脈を踏まえたプロンプト清書、および `agy` CLI や Claude Code のような自律型エージェントの呼び出し。

---

## オプション構成の導入ガイド（Stage 2・Stage 5）

不要な場合は `/settings` から OFF のまま利用できます。

### Stage 2: ローカル PII 最終ガード（`llama.cpp` + `Qwen3Guard-Gen-0.6B`）

- **[llama.cpp](https://github.com/ggml-org/llama.cpp)**：ローカルで GGUF モデルを高速推論できる OpenAI 互換サーバー（`llama-server`）。
- **[Qwen3Guard-Gen-0.6B](https://huggingface.co/Qwen/Qwen3Guard-Gen-0.6B)**：Qwen チーム製の 119 言語対応・超軽量ガードレールモデル（Q4_K_M 約 462 MB）。省 VRAM で他アプリと共存しやすく、GPU なし環境（CPU のみ）でも実用速度で動作します。日本の銀行口座・マイナンバー・公的 ID はルーター側の高精度補完ルールと併用して検知します。
  - ※ VRAM に余裕がある環境では上位版の **[Qwen3Guard-Gen-4B](https://huggingface.co/Qwen/Qwen3Guard-Gen-4B)**（約 2.5 GB）もそのまま利用できます。

1. `Qwen3Guard-Gen-0.6B` の GGUF 量子化版（例: `Qwen3Guard-Gen-0.6B.Q4_K_M.gguf`、約 462 MB）を `models/` へ配置します。
2. `llama-server` をポート `8087` で起動します（Windows なら `.\start-guard.ps1` でも可）：
   ```bash
   llama-server -m models/Qwen3Guard-Gen-0.6B.Q4_K_M.gguf --host 127.0.0.1 --port 8087 -c 4096 --alias qwen3guard-0.6b -ngl 99
   ```
   ※ AMD Radeon (Vulkan) で Resizable BAR が無効な環境では、起動前に `GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM=1` を設定すると高速化します。
3. `/settings` で **Stage 2** を ON にします（厳格度は `balanced` 推奨）。

### Stage 5: ローカル音声通知（`speech.cpp` + `Irodori-TTS`）

- **[speech.cpp](https://github.com/nyosegawa/speech.cpp)**：`ggml` ベースの軽量 C++ ローカル音声エンジン（CPU / Metal / Vulkan 対応、OpenAI 互換の `speech serve` 搭載）。
- **[Irodori-TTS](https://github.com/Aratako/Irodori-TTS)**（[Hugging Face コレクション](https://huggingface.co/collections/Aratako/irodori-tts)）：Aratako 氏による日本語特化の軽量音声合成モデル（参照音声からの声クローン・絵文字による感情表現に対応）。

1. `speech.cpp` バイナリと `Irodori-TTS-v4.1-Small-MF`（GGUF）を用意し、モデル配置先を `SPEECH_MODEL_DIR` に設定します。
2. 参照音声（`.wav`）から声ファイルを作成します：
   ```bash
   speech voice irodori-tts-mf reference.wav myvoice.voice.gguf
   ```
3. `speech serve` を `127.0.0.1:18080` で起動します：
   ```bash
   speech serve irodori-tts-mf --add-voice myvoice=myvoice.voice.gguf --host 127.0.0.1 --port 18080
   ```
4. `POST /say`（`{"text": "...", "voice": "myvoice"}` を受けて `:18080/v1/audio/speech` で合成・再生するローカル読み上げサーバー、既定 `http://127.0.0.1:18081/say`）を起動します。
5. **推奨構成（同梱の Hermes プラグインで Hermes 出力のみ発話）**:
   - `router.example.json` 既定の `irodori_tts.mode: "passthrough"` のままにすると、ルーター側では音声発火せず、Hermes（`SOUL.md`）のように `<say>` を要求する通常会話だけ `<say>...</say>` を通過させます（裏処理や外部からの直接呼び出しで勝手に喋りません）。
   - 同梱の [`plugins/irodori-notify`](plugins/irodori-notify/) を以下で Hermes へ導入し、Hermes を再起動してください：
     ```bash
     python register-hermes.py --install-irodori-plugin
     ```
     （または `plugins/irodori-notify` を `<HERMES_HOME>/plugins/irodori-notify` へコピー）
   - Hermes 以外のクライアントでルーター側から直接鳴らしたい場合は、`/settings` で **Stage 5** を ON（`mode: "router"`）にします。

---

## おすすめ併用プラグイン：[`Hermes-RAG-for-Gemini`](https://github.com/swordofkings-blip/Hermes-RAG-for-Gemini)（Hermes Agent 向け）

Google API キーを使う場合は、別リポジトリの Hermes Agent プラグイン **[`Hermes-RAG-for-Gemini`](https://github.com/swordofkings-blip/Hermes-RAG-for-Gemini)**（Gemini Embedding 2 & 1 ＋ Decisions API による価値判定・並列リランカー付き長期記憶 RAG）との併用をおすすめします。Live AI Router と同じ Google API キーで長期記憶まで一気通貫で強化できます。  
※ すでに他の長期記憶・RAG システム（MemT / Mem0 等）を導入している場合は、記憶の重複注入や競合を防ぐため併用せずどちらか一方を選んでください。

---

*※ 本プロジェクトは独立したオープンソースソフトウェアであり、Google LLC をはじめとする各社・各プロジェクトの公式製品ではなく、提携・推奨・支援を受けたものではありません。*
