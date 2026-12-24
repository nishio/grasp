# Scrapbox / Cosense ユーザ向け

このページは、Scrapbox / Cosense project を持っている人向けの入口です。`grasp` は hosted project そのものではなく、export や取得済み subset から作った local snapshot を読みます。

ブラウザでページを開くと、本文だけでなく関連ページやリンク元の文脈も見ます。`grasp read <title>` はそれを CLI から AI が扱える形にし、本文・行レベル逆リンク・related・未解決ターゲットをまとめて返します。

## JSON export から取り込む

Cosense の **Settings -> Page Data -> Export Pages** から JSON をダウンロードします。ページのメタデータを含める設定は ON 推奨です。

```bash
grasp import --cosense your-project.json
```

project 名は export JSON の `name` を既定で使います。別名で入れたい場合は `--project` を指定します。

```bash
grasp import --project my-cosense --cosense your-project.json
grasp --project my-cosense read "ページタイトル"
```

同じ store には複数 project を入れられます。同名 project を再 import した場合は、その project namespace だけを置き換えます。

## 読む

```bash
grasp --project my-cosense read "ページタイトル"
grasp --project my-cosense backlinks "概念名"
grasp --project my-cosense related "概念名"
grasp --project my-cosense search "探したい語" --context 2
```

`read` は本文が存在するページだけでなく、本文ページが無い linked target にも効きます。本文が無い概念でも、それを参照する source pages と行から文脈を読めます。

related ページの冒頭も一緒に見たい時は `--related-snippets`、関連を生んだリンク行を見たい時は `--related-snippet-mode edge` を使います。

```bash
grasp --project my-cosense read "ページタイトル" --related-snippets
grasp --project my-cosense read "ページタイトル" --related-snippets --related-snippet-mode edge
```

Scrapbox / Cosense の page URL を渡され、hosted の現在状態を確認してから読みたい場合は `refresh-page` を使います。

```bash
grasp --project project refresh-page https://scrapbox.io/project/ページタイトル
```

`refresh-page` は認証情報を任意originへ送らないよう `https://scrapbox.io` のpage URLだけを受け付け、exact URLを直接取得します。remote の本文・更新時刻と local page を比較して、変更時だけ upsert します。新規pageを追加する場合はURLのprojectと同名、または`acquire`でhosted URLを記録済みのlocal namespaceを選びます。別projectへの混入や、同名でpage IDが異なる曖昧な追加は拒否します。`cosense readPage` の時刻が分精度の場合は `remote.updated_precision_seconds: 60` として比較し、JSON export の秒精度 timestamp が同じ分内で大きいだけでは `local-newer-conflict` にしません。本文・identityが同一でhosted line IDだけを補完する時は、localの秒精度timestampを保持します。`updated: 1` の時は結果の `read_after_refresh.args` で `read` を再実行してください。対象 page の freshness だけを保証し、他 page から来る backlinks / related は local cache の状態なので、結果では `neighborhood_freshness: cached` として分けます。

AI agent では、freshness worker が `refresh-page` を実行する間に、親 agent が local `read` を並列実行できます。共有 store の writer は freshness worker 1体だけにし、合流後に `updated: 1` なら親が再読してから回答を確定します。

## 管理者 export が無い場合

`@helpfeel/cosense-cli` の `cosense` binary が使える環境なら、hosted project から読める範囲だけを partial corpus として取得できます。

```bash
grasp --project project:slice acquire https://scrapbox.io/project/ --search "[your.icon]" --limit 100
grasp --project project:crawl acquire https://scrapbox.io/project/ --from-page "起点ページ" --depth 1 --limit 100
```

これは full export の代替入口です。結果の backlinks / related / unresolved は、取得済み subset 内の事実として扱ってください。

## hosted の最新差分を取り込みたい場合

既に full export から seed した project を保守する用途では `sync` を使えます。これも `cosense` CLI と認証状態に依存します。

```bash
grasp --project my-cosense sync https://scrapbox.io/project/ --dry-run
grasp --project my-cosense sync https://scrapbox.io/project/
grasp --project my-cosense sync https://scrapbox.io/project/ --full-reconcile --dry-run
```

`sync` は full mirror の保守用 path です。既定では最近更新された hosted pages だけを差分 upsert します。`--full-reconcile` は hosted manifest 全体を比較し、古い missing page、rename、hosted 側 delete tombstone を検出します。

通常同期は、更新順の一覧を先頭から調べ、「前回確かめた時点」（`verified_through`、hosted の更新時刻）以下で、手元と変わらない、ピン留めされていないページに当たったところで止まります。この時点は import（export の中で最も新しい更新時刻）と、最後まで調べて中断しなかった sync が記録します。新しいページが手元で最新でも、その下にある古い更新まで届きます（`--limit` で途中まで調べた回の後、中断した全件照合の後、全件照合の最中に編集された後）。時点の記録が無い古い store では、従来どおり最初の変わらないページで止まり、`sync_without_verified_point` を返します。一度 `--full-reconcile` を流すと時点が記録されます。

全件照合が途中で止まったら、同じプロジェクトで `--full-reconcile` を付けて再実行するか、通常同期に切り替えます。確定済みのページは残り、時点は進みません。前回の全件照合で残った削除候補は、通常同期では未確認のままです。

通常同期の `--limit` は、更新順の一覧を今回調べる件数の上限です。上限に先に達した回は `complete=false`（`recent_sync_limit_reached`）で、時点を進めません。次回は先頭から同じ時点まで調べるので、`--limit` を増やして再実行すると古い更新まで届きます。`--full-reconcile` でも構いません。

通常同期は、一覧で変更を見つけたページと、改名でリンクが書き換わった可能性のある参照元の ID を、本文取得前に記録します。中断後に改名先だけを `refresh-page` で更新しても、通常同期や全件照合で未取得の参照元を再確認できます。通常同期の `--limit` の外に未処理の ID があるときや、ホストでその ID が消えたときは `complete=false` です。`--full-reconcile` で全件を照合してください。

旧版の通常同期が中断し、未取得の ID が記録されていない場合は、通常同期の案内に従って一度 `--full-reconcile` を実行します。旧版の記録にはローカルの保存名がないため、同じ URL の複数の保存先に全件照合を求める場合があります。`--dry-run` や失敗した全件照合ではこの案内が残ります。旧版がすでに改名を取り込んだ場合、プレビューの外にある古いリンク表記が全件照合を通過することがあります。その参照元が分かるときは、参照元の URL に対して `refresh-page` を実行してください。

結果の `sync_allowed=true` かつ `complete=true` は、指定した方式と範囲で今回の作業が終わったことを表します。`--dry-run` では取得と保存の計画までです。通常同期は削除を調べません。全件照合でも、更新時刻・タイトルの表記・行数・一覧に含まれる本文のプレビューを調べ、差が見えるページと改名の参照元の本文を取得します。時刻も行数も同じでプレビューにも現れない編集は見落とせます。特定のページの本文を直接比較するには `refresh-page <ページURL>` を使います。

**削除の確認。** 全件照合で一覧の ID が重複したり件数が合わなかったりしたら、削除を保留します。削除候補があるときは、確定直前に先頭からもう一度一覧を要求し、その **1応答** に総件数と全件分の重複のない ID がそろうことを確かめます。ページ送りの途中で編集が重なると、同じ一覧を2回走査しても、存在するページが両方から抜けるためです。全件が1応答に収まらないときは、確定済み本文を残して `complete=false` を返します。ホストが許容する場合は案内された件数で `--full-reconcile --batch-size <件数>` を再実行できます。`--dry-run` の削除件数は最初の走査による候補数です。

**本文と取得元の確認。** `sync` は取得元 URL が記録されていれば、別 URL の指定を通信前に拒否します。JSON インポートでファイル名だけが記録された保存先は、指定した URL を使用します。本文取得時や SQLite への保存時に、同じ ID の保存済み本文の更新時刻が応答の精度を考慮しても新しい場合は、`local-newer-conflict` で中断します。別接続が先に新版を保存した場合も該当します。通常同期で一覧配列が欠けた場合、または本文に行配列が欠けた場合も未完了です。一覧と個別本文には共通の版指定がないため、同期中の編集や最終確認の直後の編集は、次回以降の照合対象になります。

partial corpus は `sync` ではなく、同じ `acquire` criteria の再実行で更新します。`sync` は partial acquisition namespace では mutation せず diagnostic を返します。`refresh-page` は partial namespace に既にある page の更新だけを許し、slice 外 page の追加を拒否します。hosted `lines[].id` は local `line_id` に混ぜず `external_line_id` として保存し、grasp 側の `page.id:line-index` locator を維持します。

## cross-project refs を seed にする

既存 store 内の `[/other-project/page]` 参照を外部 project acquisition の seed として使う時は、文字列検索ではなく target-aware な抽出を使います。

```bash
grasp --project my-cosense cross-project-refs --semantic-only --limit 20
grasp --project my-cosense cross-project-refs --semantic-only --limit 20 --seed-dir /tmp/grasp-seeds
grasp --project my-cosense cross-project-acquire --limit 5 --seed-limit 10 --dry-run
```

`.icon` や project root refs を分類して除外できるので、semantic page ref だけを acquisition seed にできます。実取得の前に `--dry-run` で計画を確認してください。

## 注意

- `grasp` の既定 store は `~/.grasp/grasp.sqlite` です。
- `--project` / `$GRASP_PROJECT` で対象 project を指定できます。
- import 済み JSON は store 横の `<store>.imports/` に復旧用コピーとして保持されます。
- 古い export などで行が metadata なしの plain string でも import できますが、その行の作成日時・更新日時・userId は空になります。

詳細な引数と JSON key は `grasp <command> --help` を見てください。
