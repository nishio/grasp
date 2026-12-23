---
type: concept
summary: hosted Cosense は rapid read を HTTP 429 で絞る。cosense CLI は "HTTP 429" テキストのみで Retry-After 非露出。実測(2026-08)はリセット分オーダー(token-bucket的)・fresh window で ~57 連続 fetch は 0 失敗・数百連打で通過率20-33%。mitigation は `_run_json` の 429 検知＋指数backoff retry (commit f4ca686, env GRASP_COSENSE_*)、`1.14.3` で transient 5xx（502/503/504）にも拡張。`1.14.6` で sync の部分コミット（古い変更から順に N page ごとに upsert、落ちたら続きから）と Retry-After ヒントの尊重を追加。pacing と connection-level transient（ECONNRESET 等）の retry は未実装。
sources:
  - grasp/cosense_cli.py
  - tests/test_cosense_cli.py
  - "[[sqlite-write-concurrency]]"
  - "[[incremental-sync]]"
id: 25e40adba63f932e365b1fcd
title: cosense-fetch-rate-limit
---

# Cosense hosted fetch のレート制限 (HTTP 429)

`sync` / `acquire` / `refresh-page` は hosted Cosense を `@helpfeel/cosense-cli` の `readPage` / `listPages` / `searchFullText` 経由で読む。rapid な連続 read は **HTTP 429 Too Many Requests** で絞られる。管理者 export が無い project を per-page で舐める `acquire --full-list` と、変更ページを全 fetch する `sync` が特に踏む。

## 実測 (2026-08, private project 2 件)

公式なレート閾値・リセット窓は非公開。観測は以下:

- **Cloudflare 前段・認証アカウント単位** — 429 は `cf-ray` 付き。未認証 curl は 401、認証済み CLI は 429。IP/project でなくログイン中トークン単位。
- **リセットは分オーダー (token-bucket 的)** — 429 を返した当該ページが数分後に 200 復活。時間/日単位ではない。
- **fresh window で ~57 連続 fetch は 0 失敗**。数百件を無休止連打すると通過率 **20-33%** まで低下 (窓が枯れ、回復した分だけ数件おきに通る)。
- 安全域 ≈ **1 バースト 50-60 件 + パス間 2-3 分** ≒ 20-25 req/min。この刻みなら 429 を踏まずに完走できた。
- **cosense CLI は `Retry-After` を露出しない** — grasp が見えるのは stderr の "HTTP 429" 文字列だけ。∴ 正確な待機秒は読めず、盲目的 (blind) 指数 backoff にするしかない。

## Mitigation (実装済み, commit f4ca686)

全 hosted read が通る choke-point `_run_json` ([grasp/cosense_cli.py](grasp/cosense_cli.py)) に 429 retry を一枚噛ませた。listPages / readPage / searchFullText 全経路を通るので **sync も acquire も refresh-page も**この一箇所で救われる。

- `classify_cosense_cli_failure` に **`rate-limited`** クラスを追加 (`429` / `too many requests` / `rate limit`)。本物のエラー (permission / page-not-found / command-env) と区別する。
- `_run_json`: `rate-limited` を検知したら `sleep(base·2^n)` (上限 `max_delay`) で `max_retries` 回まで待って再試行。使い切ってなお 429 なら従来通り `CosenseCliError` を送出。
- env knobs: `GRASP_COSENSE_MAX_RETRIES`=5 / `GRASP_COSENSE_RETRY_BASE_SECONDS`=2.0 / `GRASP_COSENSE_RETRY_MAX_SECONDS`=60.0。`CosenseCliClient.sleep` は注入可能で、test は実時間を消費しない (`RateLimitRetryTest`)。
- 実証: 862p の private project の `acquire --full-list` が **0 失敗**で完走 (retry 前は同じ acquire で 577/862 が 429 失敗)。

## scope の限界 (未実装, backlog 候補)

意図的に **retry-only** に絞った (owner 判断)。残る弱点:

- **proactive pacing (最小リクエスト間隔) は無い** → 依然として連打で窓を枯らしやすい。枯れても待って回復する reactive のみ。
- **sync は部分コミットしない** — `sync_from_cosense` は changed page を全 fetch してから最後に一括 upsert。retry で 429 は吸収されるが、retry を使い切って落ちると 1 件もコミットされない (acquire は per-page try で耐える)。（2026-12-04 lint: 1.14.5 までの状態。`1.14.6` で部分コミットを実装済み → 下の Updates 2026-11-20）
- Retry-After 非露出の制約は不変。

## Updates

- **2026-09-09 実測（15,311 page の外部 project, `acquire --full-list`）** — proactive pacing を grasp 外の `--cosense-command` wrapper で実装して測定した。1.2s 間隔（~50/min）で開始し、429 を受けるたび +0.5s、成功 50 連続で -0.05s する adaptive 制御。間隔は 2.3-3.0s に収束し、**実効 21.1 req/min・12.16h で完走**。上の安全域見積り「20-25 req/min」を追認する。
- **pacing が買うのは throughput ではなく信頼性** — pacing 無しで素の速度（~67/min）から走った 2026-08-25 の同 project も実効 21/min だった。∴ ~21/min はこの project の天井で、投げ方の工夫では縮まない。一方 pacing + wrapper retry により `failed: 0`（pacing 無しの回は恒久失敗 1 件 + 429 error event 605 件）。
- **429 だけでなく transient 5xx も吸収が要る** — `_run_json` の retry は `rate-limited` class のみで、**HTTP 503 は retry されない**。2026-09-08 の 5.5k page 規模の外部 project `acquire` は 503 で 35 page を失った。`acquire` は namespace 置換なので、この 35 page を埋めるには 5,500 page の再取得が要る。wrapper 側で 502/503/504 も retry したところ 15,311 page で 0 失敗。`classify_cosense_cli_failure` の retryable class に transient 5xx を足すのが backlog 候補。
- **2026-11-03 追記: transient 5xx retry は `1.14.3`（commit `e6c4e62`）で実装済み** — 上の項の「503 は retry されない」は 1.14.3 より前の状態。現行の `classify_cosense_cli_failure` は HTTP 502 / 503 / 504（と bad gateway / service unavailable / gateway timeout）を `transient-server-error` class として返し、`_run_json` は `RETRYABLE_ERROR_CLASSES` = {`rate-limited`, `transient-server-error`} を同じ指数 backoff で retry する（`grasp/cosense_cli.py`）。残る穴は connection-level transient（`socket hang up` / `ECONNRESET`）で、これは `command-failed` のまま retry されない（[[grasp-backlog]] の acquire 節）。proactive pacing と sync の部分コミットは引き続き未実装。
- **2026-11-20 追記: sync の部分コミットを `1.14.6` で実装** — 上の「scope の限界」の「sync は部分コミットしない」は 1.14.5 までの状態。2026-11-19 22:20 ごろ `nishio` project（約 2.6 万 page）の `sync --limit 3000` が 517 件の差分を取る途中の 429 で落ち、1 件も書かれなかった。現行は変わった page を古い変更から順に読み、`--commit-every`（既定 50）ごとに upsert する。retry を使い切ったら書けた分を残して `complete=false` で返る（exit 1）。古い変更から書くのは、recent sync が updated 降順で最初の未変更 page に当たると走査を止めるため: 新しい変更から書くと、次の回は書いた page で止まって、それより古い書かれていない変更を見落とす。Retry-After は stderr に出ていればそれ以上待つ（`GRASP_COSENSE_RETRY_AFTER_MAX_SECONDS`=900 で上限）。cosense CLI は今も header を出さないので（`src/lib/request.ts` は `HTTP <status> <text>` と URL と body 先頭 500 字だけ）、実際には従来の指数 backoff で待つ。待ちを削る・並列を増やす変更はしていない。proactive pacing は引き続き未実装。
- **2026-12-05 追記: 上の項の「最初の未変更 page に当たると走査を止める」は、時点の記録が無い store だけの動きになった** — 時点の記録がある store の通常同期は、前回確かめた時点（`verified_through`）以下の変わらない page まで降りる。未取得の page ID も本文取得前に記録し、中断後の再開に使う（`docs/cosense.md`、[[grasp-v1-implemented]] の sync facts）。

## 関連

- [[sqlite-write-concurrency]] — この 429 待ちと直交して、別 session が shared default store を握ると fetch 成功後の最終 write が `database is locked` で全喪失しうる (acquire の fetch-then-replace 構造)。
- [[incremental-sync]] — sync の設計 (updated 降順 listPages + changed 判定)。
