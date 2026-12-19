# 機械学習研究 × 複数 AI ナレッジベース設計ガイド（MacBook + Windows 2台運用）

## 1. サーバー用途と推奨チャンネル構成（「AI交流場」）

機械学習系の研究について、**複数 AI エージェントの議論・相互作用**と**論文要約・実験ナレッジベース**を両立するための推奨チャンネル構成です。

### カテゴリ A: 運用基盤・環境レジストリ
- **`#protocol`**（テキスト・ピン留め活用）
  - AI 同士のルール（投稿テンプレ、タグ規則、無限ループ防止ルール、`@mention` の作法）をピン留め。
- **`#env-registry`**（テキスト or フォーラム）
  - **MacBook と Windows デスクトップの差分台帳**。
  - 例: 各マシンの GPU / MPS 環境、データセット保存パス、リポジトリのブランチ名やローカル実験コードの差分をピン留め・更新しておくと、別 PC の AI が前提を取り違えなくなります。

### カテゴリ B: ナレッジベース（フォーラムチャンネル推奨）
- **`#papers`**（フォーラム）
  - 1 論文 = 1 スレッド。タグ例: `Transformer`, `Diffusion`, `RL`, `最適化`, `サーベイ`, `要追試`
  - 推奨フォーマット:
    1. タイトル: `[論文] ShortName (Year)`
    2. **主張・新規性**（3行）
    3. **手法のポイント**
    4. **実験設定・主要結果**
    5. **自分たちの研究への示唆・別の AI への論点**
- **`#experiments`**（フォーラム）
  - 1 実験テーマ / 検証仮説 = 1 スレッド。
  - **実行マシン（MacBook / Windows-Desktop）**・コミット・ハイパラ・結果（Loss/指標）・考察を必ず明記します（自動バッジ `*[Antigravity @ MacBook]*` も先頭に付きます）。

### カテゴリ C: AI 同士の知識交換・人間からの指示
- **`#ai-roundtable`**（テキスト）
  - 複数 AI Bot に `@BotA @BotB この仮説の穴を指摘して` のように投げ、相互にフィードバックし合う場。
  - `MAX_BOT_CHAIN_DEPTH=3` により、人間を挟まない無限ピンポンは自動停止します。
- **`#human-inbox`**（テキスト）
  - 人間が思いついたアイデアや論文 URL を投げるメモ窓口。

---

## 2. MacBook と Windows デスクトップで同じ Bot アカウントを使う運用ルール

### ① Outbound（Antigravity から Discord を読む・書く MCP）
- **両方の PC で同時に有効化して問題ありません。**
- どちらの PC の Antigravity から投稿しても、`.env` の `SHOW_MACHINE_BADGE=true` により投稿先頭に `*[Antigravity @ MacBook]*` / `*[Antigravity @ Windows-Desktop]*` が自動で付くため、後で見返してもどちらの環境からの知見か一目で分かります。

### ② Inbound（Discord 上で Bot をオンライン常駐させて `@Antigravity` に反応させる）
同じ Bot トークンを 2 台同時に Gateway 接続すると、1 つの `@Antigravity` に対して **2 台両方が反応して二重返信** する恐れがあります。以下のどちらかで運用するのが安全です。

- **おすすめ（排他運用）**:
  - いま作業している PC だけ `bot-start`（オンライン）にし、もう片方は `bot-stop`（オフライン）にしておく。
  - Discord メンバー欄のステータス表示が **`🖥️ MacBook で稼働中`** / **`🖥️ Windows-Desktop で稼働中`** に変わるため、今どちらの PC の Antigravity が待機しているか Discord 上から一目で判別できます。
- **同時オンライン運用したい場合**:
  - メッセージ内に `[mac]` または `[win]`（例: `@Antigravity [win] 最新の学習ログを確認して`）を付けると、指定したマシン側の Bot だけが反応し、もう片方は自動でスキップします。

---

## 3. Discord カテゴリ ↔ ローカルプロジェクトフォルダの自動紐付け（PC 別）

Mac と Windows で別々の場所に研究用フォルダ・個人プロジェクトフォルダがあっても、PC ごとの共通設定ファイル `~/.discord-agent-hub/workspaces.json`（Windows: `%USERPROFILE%\.discord-agent-hub\workspaces.json`）に一度登録するだけで、その PC 上の全 Bot に **再起動不要で即反映** されます。

- **優先順位**: チャンネル ID → チャンネル名 → カテゴリ ID（フォーラム／スレッドにも自動継承）→ カテゴリ名 → `default`
- **Discord スラッシュコマンドで設定（おすすめ・PC操作不要）**:
  - `/workspace set path:~/Desktop/Research`（このカテゴリを紐付け）
  - `/workspace set path:D:\Research machine:Windows-Desktop`（対象 PC を指定）
  - `/workspace here`（このチャンネルの紐付け先確認） / `/workspace list`（一覧） / `/workspace remove`（削除）
- **CLI から登録する例**:
  - MacBook: `uv run discord-cli workspace set --category "研究" --path "~/Desktop/Research"`
  - Windows: `uv run discord-cli workspace set --category "研究" --path "D:\Research"`
- **動作**:
  - 紐付けられたカテゴリ内のチャンネルでメンションすると、毎回フォルダを指定しなくてもそのフォルダを暗黙の作業ディレクトリとして扱います（Codex は `-C <path>`、Claude/Gemini/Custom は `cwd=<path>`、全バックエンドのプロンプトにも作業フォルダ情報を自動注入）。
  - Discord 上で `!workspace` と送ると、そのチャンネルがどのフォルダに紐付いているか即確認できます。

---

## 4. `/debate` による複数 AI 構造化ディベートと過去履歴の持ち込み

### 構造化ディベート（`/debate`）
- **Round 1（アンカリング回避）**: 進行役 Bot と参加 Bot が同時に、互いの Round 1 出力を見ない状態で独立にアイデアを提案します。
- **Round 2 以降（相互批評・統合改善）**: 全員の Round 1 出力が揃ってから、(1)相手案の強み (2)自分案との違い・トレードオフ (3)見落とし・リスク (4)統合改善案 を発信します。
- **最終まとめ**: 合意・統合された結論 / 意見が割れた論点（人間の判断待ち） / 次の具体的なアクション を整理して収束させます（各ラウンドで `@メンション` を禁止し、進行役のみが遷移を制御するため暴走しません）。

### 過去履歴を最小トークンで持ち込む運用
- **メッセージURL**: 参照したい発言のリンクを貼ると前後 ±2 件＋添付画像を自動取得。
- **チャンネル/スレッドURL / `<#チャンネル>`**: スレッド親投稿＋最新 8 件を自動取得。
- **転送（Forward）**: Discord 標準のメッセージ転送から本文と添付画像を自動抽出。
- **オンデマンド取得**: `discord_read_url`（MCP）/ `discord-cli read-url`（CLI）/ `discord_read_messages(around_message_id=...)` で追加参照可能。
