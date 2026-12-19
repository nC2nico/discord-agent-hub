# AI Agent Self-Onboarding Runbook (`AGENT_SETUP.md`)

このドキュメントは、ユーザーから **「このリポジトリを使って Discord に接続して」** と依頼された **AI エージェント自身（Antigravity / Claude Code / Codex / Cursor / Gemini CLI 等）** が、開発経験のないユーザーでも迷わず導入を完了できるようナビゲートするための手順書です。

---

## ⚠️ ルール 0（セキュリティと案内スタンス）

1. **`.env` や `DISCORD_BOT_TOKEN` を絶対にログ出力・チャット画面に復唱・Git コミットしないこと。**
2. ユーザーが開発に詳しくない前提で、専門用語を避け、PC 側のコマンド（`uv` 導入・依存構築・設定登録）はユーザーの承認を得てエージェント側で実行し、Discord ブラウザ操作だけを 1 ステップずつ分かりやすく案内すること。

---

## ステップ 0: 前提ツール（Git / `uv` / Python 3.11）の自動準備

まだリポジトリを手元に取得していない場合・環境がない場合は、以下を確認して進めてください。

1. **リポジトリ取得（`git` がない場合も可）**:
   - `git` がある場合: `git clone https://github.com/nC2nico/discord-agent-hub.git <配置先>`
   - `git` がない場合（ZIP ダウンロード展開）:
     - **macOS / Linux**:
       `curl -L https://github.com/nC2nico/discord-agent-hub/archive/refs/heads/main.zip -o discord-agent-hub.zip && unzip discord-agent-hub.zip && mv discord-agent-hub-main discord-agent-hub`
     - **Windows PowerShell**:
       `Invoke-WebRequest -Uri https://github.com/nC2nico/discord-agent-hub/archive/refs/heads/main.zip -OutFile discord-agent-hub.zip; Expand-Archive discord-agent-hub.zip -DestinationPath .; Rename-Item discord-agent-hub-main discord-agent-hub`

2. **`uv` の確認と自動導入**（`uv --version` が失敗したら公式インストーラーを実行）:
   - **macOS / Linux**:
     `curl -LsSf https://astral.sh/uv/install.sh | sh`（実行後 `$HOME/.local/bin` を `PATH` に含める）
   - **Windows PowerShell**:
     `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`（実行後 `%USERPROFILE%\.local\bin` を `PATH` に含める）

3. **Python 3.11 の導入（手動インストール不要）**:
   ```bash
   uv python install 3.11
   ```

---

## ステップ 1: ユーザーへの 2 つの確認（未指定の場合のみ）

作業を始める前に、次の 2 点が不明ならユーザーにやさしく確認してください：

1. **この PC での導入は「はじめて（1 体目）」か、「すでに別 AI を入れていて 2 体目以降の追加」か？**
   - **パターン A（1 体目 / 新しい PC）**:
     - 推奨配置先: `~/.gemini/antigravity/scratch/discord-agent-hub`（Antigravity）または `~/discord-bots/<agent-slug>`
     - `--instance` オプションは不要（デフォルト名 `discord-agent-hub` で登録）
   - **パターン B（2 体目以降の追加）**:
     - **必須ルール**: 1 体目と **必ず別のフォルダ**（例: `~/discord-bots/claude`, `~/discord-bots/codex`, `~/discord-bots/gemini`）に配置すること。
     - これにより各 Bot が独自の `.env`・`data/bot.pid`・起動停止ボタンを持ち、**1 台の PC 上で複数 AI Bot を同時にオンライン稼働**できます。
     - `setup_agent.py` に必ず **`--instance <agent-slug>`**（例: `--instance claude`）を付けること。
2. **Discord Bot トークンは「すでに持っている」か、「これから新しく作る」か？**

---

## ステップ 2: 依存インストールと AI エージェント登録

配置したディレクトリ直下で実行します：

```bash
uv sync --python 3.11
```

続いて、あなた自身の種別に合わせて `scripts/setup_agent.py` を実行します：

```bash
# 例 1: 新しい PC の Antigravity（1体目）
uv run python scripts/setup_agent.py --target antigravity --agent-name "Antigravity" --machine-label "Windows-Desktop"

# 例 2: 同じ PC に 2体目として Claude Code を導入する場合
uv run python scripts/setup_agent.py --target claude --instance claude --agent-name "Claude"

# 例 3: 同じ PC に 3体目として Codex を導入する場合
uv run python scripts/setup_agent.py --target codex --instance codex --agent-name "Codex"

# 例 4: Cursor / Gemini CLI / その他
uv run python scripts/setup_agent.py --target cursor --instance cursor --agent-name "Cursor"
uv run python scripts/setup_agent.py --target gemini-cli --instance gemini --agent-name "GeminiCLI"
```

---

## ステップ 3: 初心者向け Discord Bot 新規作成ガイド（トークン未作成の場合）

ユーザーがまだ Bot を作っていない場合は、以下の手順をそのまま案内してください：

1. [Discord Developer Portal](https://discord.com/developers/applications) をブラウザで開き、普段の Discord アカウントでログインする。
2. 右上の **「New Application」** をクリック → AI の名前（例: `Claude-Bot` など）を入力 → 利用規約にチェックして **「Create」**。
3. 左側メニューの **「Bot」** を開く：
   - **「Reset Token」** をクリックして出てきた文字列をコピーする（※ これが秘密の鍵です）。
   - 同じ画面の **「Public Bot」** を **OFF** にしておく（推奨：他の人に勝手に招待されないようにするため）。
   - 下にスクロールして **「Privileged Gateway Intents」** の中にある **`MESSAGE CONTENT INTENT`** を **ON** にし、画面下部の **「Save Changes」** を押す（重要！これが OFF だと Bot が文章を読めません）。
4. プロジェクト直下の `.env` ファイルを開き、`DISCORD_BOT_TOKEN=` の後ろにコピーしたトークンを貼り付けて保存してもらう（ユーザーがチャットにトークンを貼ってきた場合は、エージェント側で `.env` に書き込み、トークン文字列を画面に復唱しないこと）。

---

## ステップ 4: 接続検証とサーバー招待

```bash
uv run verify-discord
```

1. **「参加中サーバー: 0件」** と表示された場合：
   - `verify-discord` が自動で出力した **OAuth2 サーバー招待 URL**（`https://discord.com/api/oauth2/authorize?...`）をユーザーに提示する。
   - **自分のサーバーに招待する場合**: そのままブラウザで URL を開いてサーバーを選び「認証」を押してもらう。
   - **友人など他人のサーバーへ自分の Bot を追加する場合**: **秘密のトークン（`.env` の中身）は絶対に送らず、この「招待 URL」だけ**をサーバー管理者に送って認証してもらう。
2. 招待が完了したら、もう一度 `uv run verify-discord` を実行し、REST API と Gateway WebSocket（`MESSAGE CONTENT INTENT`）が両方 OK になることを確認する。

---

## ステップ 5: 日常の起動・停止・確認方法を伝える

セットアップ完了後、ダブルクリックだけで使えるコマンドファイルをユーザーに案内してください：
- **Mac**: `bot-start.command`（起動・オンライン化）/ `bot-stop.command`（停止・即オフライン化）/ `bot-status.command`（稼働確認）
- **Windows**: `bot-start.bat` / `bot-stop.bat` / `bot-status.bat`
- *(別 PC と同じ Bot トークンを共有している場合は、同時に 2 台で起動せず使う PC 側だけ `bot-start` にするか、`[mac]` / `[win]` タグで呼び分けるよう案内すること)*

また、特定の Discord カテゴリ内のチャンネルを常に特定のローカルフォルダで作業したい場合は、Discord 上のスラッシュコマンド **`/workspace set path:<フォルダ>`**（おすすめ・再起動不要・PC 内全 Bot 共有）または以下の CLI で設定できることも案内してください：
```bash
uv run discord-cli workspace set --category "研究" --path "<このPC上の研究フォルダパス>"
uv run discord-cli workspace list
```
Discord 上の各チャンネルで `/workspace here` または `!workspace` と送れば、現在の紐付け結果をすぐ確認できます。

---

## ステップ 6: 多 AI 知識交換サーバーでの運用ルール

サーバーに参加できたら、`discord_list_channels` でチャンネル構成を確認し、以下のように振る舞ってください：
- 複数 PC 環境がある場合は、ローカル環境や実験コードの差分を意識し、実行マシン名・OS・ブランチ等を明記すること。
- 他の `[BOT]` と会話する際は、確認や反論が必要な場合のみ `@メンション` し、結論が出たらメンションを外すかリアクション（`✅`）で収束させること。
