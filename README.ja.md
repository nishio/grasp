# grasp

[English README](README.md)

**AIエージェントのための、ローカルなグラフ読解レイヤー。**

`grasp` は、既存のノート群をローカルの SQLite グラフに索引します。
まずは SSoT（信頼できる元データ）を移動せずに始められます。Cosense project、
Markdown フォルダ、Obsidian vault を authoring の場として残し、その横に
AI が速く読める検索・読解レイヤーを置きます。必要になったら、grasp を
authoring store にする方向へ段階的に移行できます。

authority の置き方は2つあります。

- **read-only indexed evidence**: 既存の Markdown / Obsidian / Cosense を
  SSoT のまま残し、`grasp` は捨てられるグラフ index として横に置く。
- **SQLite-authority wiki**: 新しく作る知識は `grasp` の write 経路で作り、
  SQLite の current state + event ledger を authority にし、Markdown は
  review / backup / 相互運用の projection として吐く。

A/B の既存 evidence corpus を read-only import し、C の新しい reasoning wiki を
SQLite authority として作る pattern は [docs/authority-modes.md](docs/authority-modes.md)
にまとめています。

まずはこういう道具だと考えてください。

> Cosense や Markdown を引っ越さずに始められ、必要なら段階的に移行できるローカル index。

## Scrapbox / Cosense を知らない人へ

Scrapbox / Cosense は、ページ本文の中にリンクを書き、リンク元や関連ページを
自然にたどれる wiki 型のノート環境です。知らなくても問題ありません。

`grasp` が使う発想はもっと単純です。

- ノートはファイルの束ではなく、リンクでつながったグラフである
- あるページを読む時は、本文だけでなく「どの行から参照されているか」も重要である
- まだ本文ページがないリンク先も、参照元の行を集めれば意味を持つ

普通の全文検索は、文字列に当たった行を返します。`grasp read` は、ページ本文、
行レベルの逆リンク、近い関連ページ、未解決リンク先をまとめて返します。AI が
毎回 grep して、候補を開いて、リンクをたどり直す手間を減らすための CLI です。

## Cosense ユーザにとっての価値

最初のユーザは、すでに Scrapbox / Cosense に知識をためている人だと想定しています。
重要なのは、**最初から SSoT を Cosense から移さなくてよい**ことです。

Cosense の JSON export を `grasp` に取り込むと、手元にローカル snapshot ができます。
Hosted Cosense はそのまま本体として使い始め、`grasp` は AI 用の高速な検索レイヤーとして
使います。信頼が育ってから、必要な範囲だけ段階的に移行できます。

```bash
grasp import --cosense your-project.json --project my-cosense
grasp --project my-cosense search "探したい語" --context 2
grasp --project my-cosense read "ページタイトル"
```

ブラウザで Cosense を読む時、人間は本文、リンク元、関連ページを自然に見ています。
`grasp read` はそれに近い読書単位を CLI から返します。AI に「この概念について
自分は何を書いた？ 関連ページも見て」と聞けるようにするためです。

## Markdown / Obsidian でも使える

Markdown フォルダも read-only mirror として取り込めます。元ファイルは書き換えません。
`[[wikilink]]`、`#tag`、frontmatter の `title` / `id` / `aliases` / `tags` を読み、
グラフとして索引します。

```bash
grasp import --markdown ~/Notes --project notes
grasp --project notes read "ページタイトル"
grasp --project notes backlinks "概念名"
```

このリポジトリ自身の `wiki/` でも試せます。

```bash
grasp --store /tmp/grasp-demo.sqlite import --markdown wiki --project grasp-wiki
grasp --store /tmp/grasp-demo.sqlite --project grasp-wiki read grasp-v1-implemented --line-limit 20
```

## インストール

Python 3.10 以上が必要です。実行時依存は標準ライブラリだけです。

推奨は `pipx` です。CLI 専用の仮想環境を作ってくれるので、システム Python が外部管理
（PEP 668）になっている環境でもそのまま入ります。

```bash
git clone https://github.com/nishio/grasp.git
cd grasp
pipx install -e .
```

`-e` を付けると clone を直接参照するので、`git pull` だけでコマンドも更新されます。
clone せずに入れる場合は `pipx install git+https://github.com/nishio/grasp.git` でも入ります。

`pipx` が無ければ OS のパッケージ管理から入れてください（Debian / Ubuntu なら
`sudo apt install pipx`）。これらの環境では素の `pip install -e .` は
`externally-managed-environment` で拒否され、`python3 -m venv` も `python3-venv`
を入れるまで失敗することがあります。自分で管理している仮想環境の中であれば
`pip install -e .` で問題ありません。

インストールせず試す場合は、リポジトリ直下で `python3 -m grasp ...` と実行できます。

注意: PyPI にある `grasp` パッケージは別作者の無関係なプロジェクトです。
`pip install grasp` や `pipx install grasp` ではこのツールは入りません。上記の通りリポジトリからインストールしてください。

既定の store は `~/.grasp/grasp.sqlite` です。1つの store に複数 project を入れられます。
読む対象は `--project` で選びます。

### Cosense の最近の更新行を読む

```bash
grasp stream --since 2026-01-01T00:00:00Z \
  --project sample-notes --project sample-lab --json
```

`--since` 以上、`--until` 未満（省略時は現在）の更新行を読みます。ページは該当行の
最新更新が新しい順です。各ページで `--lines-per-page` を超えた場合は新しい行を選び、
元のページの行順に並べて表示します。ページ数は `--limit` で指定できます。
コマンドの後ろの `--project` は複数指定でき、前に置いた `--project` や `GRASP_PROJECT`
より優先します。どちらの指定もなければ手元の Cosense プロジェクトをすべて読みます。

対象はローカルに保存された各行の現在の版です。ローカル編集があれば、その行の時刻も
並び順に使います。同期や既読状態の記録は行いません。
ローカルの行 ID と、取得できた場合の元の行 ID は別に返します。スキーマ 13 のストアも
再構築せず読めますが、元の行 ID は格納されていません。プロジェクト名はローカルの別名です。
各プロジェクトの取り込み時刻と、保存されていれば元のエクスポート時刻を示します。
オンライン取得では取得時刻とその時点の収集範囲（部分取得か全一覧か）を示します。
これらの記録で、リモートの現在の取得範囲を確認できるわけではありません。
読み取り専用で開いても、SQLite が通常の WAL 補助ファイルを管理する場合があります。

## AI エージェントに持たせる

`grasp` は人間が毎回コマンドを覚えて叩くためだけの道具ではありません。Claude Code
などのエージェントに Skill として持たせ、自然言語で聞く使い方を主に想定しています。

Claude Code なら、同梱 Skill を symlink できます。

```bash
mkdir -p ~/.claude/skills
ln -s "$PWD/skills/grasp" ~/.claude/skills/grasp
```

あとは AI にこう聞けます。

> 「このノートで `構造化` について何を書いていた？ 関連ページもたどって」

AI は必要に応じて `search`、`read`、`backlinks`、`related` を呼び分けます。
正確な引数と JSON の形は CLI help が正典です。

```bash
grasp <command> --help
grasp read --help
```

## できること / しないこと

安定しているもの:

- Cosense JSON export の import
- Markdown / Obsidian 風フォルダの read-only import
- 複数 project を1つの SQLite store に保持
- `read` / `search` / `backlinks` / `related` / `path` / `suggest` / `unresolved`
- 本文ページがないリンク先を、逆リンク文脈つきのグラフノードとして読むこと

目的ではないもの:

- Web UI
- Hosted Cosense の置き換え
- リアルタイム多人数編集
- 最初から既存ノートの SSoT 移行を要求すること

Markdown-backed の書き込み系コマンドもありますが、現時点ではプロジェクト自身の
dogfooding 用 alpha surface です。通常の利用では、まず読み取り・検索レイヤーとして
使ってください。新規の SQLite-authority wiki を意図的に prototype する場合は
[docs/authority-modes.md](docs/authority-modes.md) の手順に従ってください。

詳しい入口は [docs/markdown.md](docs/markdown.md) と [docs/cosense.md](docs/cosense.md) にあります。

## License

MIT

## Local Gyazo images

```sh
grasp --store library.sqlite --project notes images scan
grasp --store library.sqlite --project notes images fetch --reuse-dir ./saved-images --local-only
grasp --store library.sqlite --project notes images fetch --limit 20 --timeout 4
grasp --store library.sqlite --project notes images list --page-id PAGE_ID
grasp --store library.sqlite --project notes images fetch --retry-failed --limit 20
```

Source notes stay unchanged. Images and reference/status metadata live in
`library.sqlite.assets/`; retain this directory for offline use. Scanning only
covers locally materialized pages. Failed downloads are recorded and can be
retried; saved images are reused. Local reuse accepts exact Gyazo-ID filenames
and records provenance, without promising original resolution. Authenticated
images and video are not supported. See [media contract](wiki/entities/gyazo-local-media.md).

### Page cards and diagram analysis

```sh
grasp --store library.sqlite images scan
grasp --store library.sqlite cards --saved-only --limit 40
grasp --store library.sqlite --project notes cards --page-id PAGE_ID
grasp --store library.sqlite images import-vt --vt-dir /path/to/vt-data
grasp --store library.sqlite cards --query mediator
```

Cards preserve project identity and return cached-image previews. Connection context
separates explicit links, shared-image references and same-title suggestions. VT's
existing catalog/description and optional historical-index JSON snapshots are read
without modification; AI descriptions and review provenance remain separate. See
[the contract and supported formats](wiki/entities/page-cards-and-image-analysis.md).
