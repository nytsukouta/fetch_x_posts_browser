# 北陸演劇情報収集

石川県を中心に、各地の劇団・劇場に関する X の投稿を、マスターに基づく優先クエリで収集します。長野県では北信・東信・中信・南信の劇団を対象にしています。

プロジェクトの概念、データの関係、イベント統合・公開判定の考え方は [docs/ONTOLOGY.md](docs/ONTOLOGY.md) を参照してください。

## 現在の推奨方式

現在は X API 版を優先します。`.env` に `X_BEARER_TOKEN` を設定し、recent search が使える API アクセス権を持つ前提です。

基本フローは次の 5 段階です。

1. `src/build_priority_queries_from_masters.py` で検索クエリを再生成する
2. `src/fetch_x_posts.py` で X recent search API から収集する
3. `src/extract_events_github_models.py` でイベント情報を構造化する
4. `src/update_flyer_index.py` で画像がチラシかを判定し、チラシに明記された公演情報と画像ハッシュを保存する
5. `src/build_event_cumulative.py` と `src/build_schedule_list.py` で、チラシで確認できた公演だけを統合・公開用データにする

### チラシ基準の公演判定

X の本文は表記ゆれが多く、同じ公演が別イベントとして重複しやすいため、公演の根拠と同一性の判定はチラシ画像を基準にします。

- 公演名・西暦を含む公演日・会場名が同じチラシ画像に明記され、対応が確定した公演だけを掲載・X投稿候補にします。引用元のチラシも対象ですが、投稿本文や画像間の推測で項目は補いません
- 主催・開催地・開演時刻・種別は、読めない場合や同じ公演のチラシ間で値が食い違う場合は空欄です。別会場・別日程は、チラシが同じでも別公演です
- 会場所在地はチラシの住所・所在地欄に明記された情報だけを転記し、会場名や一般知識から推測しません。独立した読み取り間の全角・半角や空白の違いは照合時に正規化します
- GPT-6.2 Sol の画像判定と公演候補 `events` は `data/output/_state/flyer_index.json` に保存します。候補は未確認のため、公開一覧にも X 投稿にも直接使いません
- GitHub Actions の定期・手動実行では、Solで最大10画像を判定し、別枠で最大10画像の候補をGPT-6.1 Terraで照合します。TerraにはSolの回答や投稿本文を渡しません。両モデルで公演名・公演日（年を含む）・会場が一致した公演だけをサイトに自動掲載し、任意項目も照合できた値だけを使います。公演名は、日付と会場が一致していれば一方が他方を含む表記ゆれ（例: 「ヴェルディ／歌劇「…」」）も一致とみなし、Solの表記を使います。自動確認分もX投稿の対象です
- 同じ実行内では再試行しません。push 起動ではチラシ判定・照合APIを呼びません。`--classify-limit` は従来どおり投稿数の上限で、`FLYER_CLASSIFY_IMAGE_LIMIT` が設定されている場合は画像数も制限します
- `--classify-limit 0` を指定すると、AI を呼ばずに画像ハッシュの計算だけを行います。Azure OpenAI の認証情報がない場合も、判定をスキップしてハッシュ計算だけを行います
- 表記を正規化した公演名、確認済みの日程、会場が一致する場合のみ統合します。画像ハッシュや類似タイトルだけでは統合しません
- `event_cumulative*.csv` には根拠画像の `flyer_image_urls` と確認方法 `flyer_verified`（手動 `true`、自動 `auto`）を記録します。ローカル保守画面の「元ツイート・チラシ」欄にサムネイルが表示されます
- チラシのない投稿だけで構成されていた公演に対する `config/manual_event_overrides.json` の補正は、対象がなくなるため orphan になります
- 画像ハッシュの計算には Pillow が必要です（`pip install pillow`）

#### 手動確認で掲載内容を確定する

1. ローカル保守画面の「GitHubから最新データ取得」で索引を取得し、`flyer_index.json` の画像URLを開いて原画像と候補を照合します。日付欄に西暦がなく、シーズン名などから推測するしかない公演は掲載しません。
2. `config/flyer_approvals.json` の `images` に、索引にある画像URLをキー、公演の配列を値として記録します。各公演には `event_name`、`start_date`（`YYYY-MM-DD`）、`venue_name` が必要です。`end_date`、`start_time`（`HH:MM`）、`organization`、`location`、`category` は同じ画像で確認できた場合だけ記録します。候補に誤りがあれば原画像に従って直し、不明な情報は記録しません。1枚に複数公演があっても、確認できた公演だけを記録します。
3. 確認した承認ファイルを `main` に反映すると、Actions が一覧を再生成します。画像ごとの手動承認は自動照合に優先します。その画像の掲載をすべて取り消すには、画像URLを残して値を空配列 `[]` にします。元投稿・累積CSV・X投稿履歴は削除しません。

## API版

`src/fetch_x_posts.py` は Bearer Token を使う API 版です。

1. `.env` に `X_BEARER_TOKEN` を設定する
2. `.venv/Scripts/python.exe src/fetch_x_posts.py` を実行する

補足:

- recent search が使えない契約や権限だと 403 になります
- 既定の `max_results_per_query` は 10 件です
- 収集CSVは `data/output/x_recent_search_*.csv` に保存されます
- 同じ tweet が複数クエリに引っかかった場合は、保存前に `tweet_url` / `tweet_id` 単位で重複除去します
- クエリごとの収集間隔は `config/collection_policy.json` で管理します。劇団・会場とも公式Xがあるものだけを収集し、初期値は劇団が1日間隔、会場が3日間隔です
- `data/output/_state/query_collection_state.json` に最終収集時刻、`data/output/query_collection_metrics.csv` に取得件数と空振りを保存します
- 収集間隔を無視して確認する場合は `.venv/Scripts/python.exe src/fetch_x_posts.py --force-collect` を使います

### クエリ効果の月次レビュー

毎月1日のActions定期実行で、直近30日間のクエリ別取得実績を `data/output/query_effectiveness_review.csv` に生成します。`recommendation=review` のクエリは、収集回数が3回以上で平均取得件数が1件未満です。内容を確認して、休止中の団体や不要な会場はマスターの `query_exclude=1`、一時的な低頻度化は `config/collection_policy.json` の `overrides` で調整してください。

## Azure OpenAI で構造化抽出

収集済み CSV から日時や場所などを抜き出すには、Azure OpenAI を使います。

1. `.env` に `AZURE_OPENAI_ENDPOINT` と `AZURE_OPENAI_API_KEY` を設定する
2. `AZURE_OPENAI_DEPLOYMENT` にモデルのデプロイ名を設定する
3. `.venv/Scripts/python.exe src/extract_events_github_models.py --limit 5` を実行する

画像入力を止めたい場合:

- `.venv/Scripts/python.exe src/extract_events_github_models.py --limit 5 --no-images`
- `src/run_pipeline.py` を使う場合も `--no-images` を付ける

出力先:

- `data/output/structured_events.csv`
- `data/output/structured_events_filtered.csv`

補足:

- `structured_events.*` は生の抽出結果です
- `structured_events_filtered.*` はノイズ除去後の結果です
- `jokya_official` の「公演情報を追加しました」（旧「新しい公演が追加されました」）と「詳しくはこちら」を含むサイト更新通知は、公演情報として扱わず、LLM抽出・累積filtered・schedule・X投稿の対象から除外します。既存の累積データへ反映する場合は `src/run_pipeline.py --rebuild-only` を使います
- JSONL は通常運用では保存せず、必要な時だけ `--debug-outputs` を付けて保存します
- 既定では tweet の添付画像 URL があれば Azure OpenAI に画像入力として渡します。コストや入力サイズを抑えたい場合は `--no-images` を使ってください
- `organization` は `data/output/organization_master.csv` の `official_x` と正規名に基づいて補正されます
- `normalized_venue_name` と `normalized_location` に正規化結果が入ります

## スケジュール一覧生成

スケジュール確認用に、イベント名、劇団名、劇場名、公演日程、参照先URLを並べた一覧を生成できます。

1. `.venv/Scripts/python.exe src/build_schedule_list.py` を実行する

出力先:

- `data/output/schedule_list.csv`

補足:

- `official_reference_url` はマスターの公式サイトや公式Xを優先します
- 未登録の場合はイベント投稿者の X プロフィールを候補として使います

## Webで見る

ローカルでブラウザ表示するだけなら、静的ページを同梱してあるので HTTP サーバーで開けます。

1. `.venv/Scripts/python.exe src/build_schedule_list.py` を実行する
2. ワークスペース直下で `.venv/Scripts/python.exe -m http.server 8000` を実行する
3. ブラウザで `http://localhost:8000/web/` を開く

補足:

- ページ本体は `web/` にあります
- データは `data/output/schedule_list.json` を読み込みます
- 公演地域はチラシで確認した所在地を表示し、劇団マスターの所在地は詳細画面に「劇団の拠点」として別表示します。劇団の拠点は公演地域や地域フィルターの補完には使いません
- 表示期間は「今後のみ」「今週末」「7日以内」「すべて」から選べ、URL の `scope` パラメーター（`weekend` / `week` / `all`）でも指定できます
- 公演詳細から `?event=<event_id>` 形式の共有リンクをコピー、または X でシェアできます。今後の公演は schema.org `Event` の JSON-LD として埋め込みます
- 掲載依頼・訂正などのお問い合わせは、各ページのフッターにあるジョキャニーニャ公式 X へのリンクで案内します
- `og-image.png`、`robots.txt`、`sitemap.xml` は `web/` に置き、`docs/` へ同期します。公開 URL を変える場合は HTML の canonical / OGP と合わせて更新してください
- そのまま GitHub Pages や Cloudflare Pages に置きたい場合も、同じ静的ファイル構成を流用できます

## ローカルの公演メンテナンス画面

GitHub Actions が生成した最新の詳細データを取得し、公演名、団体、会場、日程、公式参照URL、公開状態を手動補正できます。管理画面は GitHub Pages へ配備されず、この端末の `127.0.0.1` だけで動作します。

前提:

- GitHub CLI (`gh`) をインストールして、このリポジトリを読めるアカウントで認証する
- 最新の `Daily Theater Pipeline` が成功し、`pipeline-history-main` artifact が残っている

起動:

1. Windowsでは `start_maintenance.bat` をダブルクリックする（または `.venv/Scripts/python.exe src/maintenance_server.py` を実行する）
2. 自動的に開く `http://127.0.0.1:8765/` を使用する
3. 「GitHubから最新データ取得」で最新artifactを同期する
4. 公演を編集して「補正を保存」する
5. ローカルプレビューを確認後、「補正をGitHubへ反映」する

ブラウザを自動で開かない場合は `--no-browser`、ポートを変える場合は `--port 8766` を指定します。

補正内容は `config/manual_event_overrides.json` にだけ永続保存されます。`data/output/event_cumulative.csv` や公開JSONを直接編集しないでください。補正前データは `data/output/event_cumulative_base.csv`、補正適用後データは `data/output/event_cumulative.csv` です。

確認済みの公演は「除外確定」で掲載を取りやめられますが、補正で公演情報を書き換えたり、チラシ未確認の公演を「掲載確定」で公開したりはできません。過去の補正データは保管し、確認済みの情報に反する変更は適用しません。公式リンクは確認できた団体・会場のマスターから参照します。

「補正エラーの確認と対処」には、対象公演が見つからない古い補正、複数公演に一致する補正、団体マスター未登録の補正が個別に表示されます。対象がある場合は候補を開いて確認し、古い補正は元投稿を確認してから解除できます。

「補正をGitHubへ反映」は、現在のブランチが `main` で、ローカルが `origin/main` より古くない場合に限り、補正JSONだけをcommit/pushします。他の変更はcommitへ含めません。条件を満たさない場合は自動pullやforce pushを行わず停止します。

トラブルシュート:

- `gh` が見つからない場合は GitHub CLI をインストールする
- 未認証の場合は端末で `gh auth login` を実行する
- artifact がない場合は GitHub Actions からパイプラインを一度成功させる
- orphan補正は元の `event_id` と元ツイートURLの両方で対象を見つけられない状態なので、補正内容を確認する

## docs/ への配信

`docs/` は GitHub Pages 配信用で、`web/` から生成します。HTML/CSS/JS を編集するときは `web/` 側だけを直接編集し、次のコマンドで `docs/` を再生成します。

1. `.venv/Scripts/python.exe src/sync_web_to_docs.py`

`docs/data/` 配下の公開 JSON は通常パイプライン（`run_pipeline.py`）が直接更新します。スキーマは [web/SCHEMA.md](web/SCHEMA.md) を参照してください。

## 一括実行

情報収集から構造化抽出、累積統合、スケジュール生成までを 1 コマンドで順番に実行できます。

1. `.venv/Scripts/python.exe src/run_pipeline.py`

既存の収集済みCSVから再実行したい場合:

1. `.venv/Scripts/python.exe src/run_pipeline.py --skip-collect --input-csv data/output/<収集済みCSV>.csv`

補足:

- 収集ステップは API 版のみで、`.env` の `X_BEARER_TOKEN` が必要です
- 抽出ステップでは `.env` の `GH_MODELS_TOKEN` または `GITHUB_TOKEN` が必要です
- 実行開始時に `src/build_priority_queries_from_masters.py` を自動実行し、最新のマスターから `config/priority_queries.json` を再生成します
- 抽出前に収集CSV内の重複 tweet を落とし、`data/output/structured_events_cumulative.csv` に既にある `tweet_url` / `tweet_id` は再抽出しません
- 累積統合の前に `src/update_flyer_index.py` を実行し、チラシ判定とハッシュを `data/output/_state/flyer_index.json` に追記します。1 回あたりの AI 判定上限は `--flyer-classify-limit`（未指定時は 150 投稿）で変更でき、`0` にすると AI 判定を行いません
- 同じ `tweet_url` は累積CSVに重複追加せず、新しい投稿だけを追加します
- 累積データは `data/output/structured_events_cumulative.csv` と `data/output/structured_events_filtered_cumulative.csv` に保存されます
- イベント単位の統合結果は `data/output/event_cumulative.csv` に保存されます
- `config/event_aliases.csv` は過去の統合記録として保持します。チラシ確認済みの公演では、日程や会場の異なる情報を混ぜないため、手動統合表は適用しません
- 劇団マスターと劇場マスターはパイプラインでは自動更新せず、既存ファイルを参照します
- 最後にイベント単位データから `data/output/schedule_list.csv` と `docs/data/schedule_list.json` を更新します
- 抽出段階の JSONL は通常運用では保存せず、必要な時だけ `--debug-outputs` を付けて保存します

tracked な `config/` や `docs/` を汚さずにローカル確認したい場合:

1. `.venv/Scripts/python.exe src/run_pipeline.py --local-preview-dir`

補足:

- `--local-preview-dir` を付けると `config/priority_queries.json`、`docs/data/schedule_list.json`、`docs/data/master_data.json`、`web/data/master_data.json` を直接更新せず、既定では `data/output/_local_preview/` 配下へ保存します
- 別の保存先を使いたい場合は `--local-preview-dir data/output/my_preview` のように明示できます
- `--publish` とは同時に使えません

新しく見つかった公演の投稿文だけを確認したい場合:

1. `.venv/Scripts/python.exe src/post_new_events_to_x.py --dry-run --limit 3`

パイプライン実行に合わせて dry-run したい場合:

1. `.venv/Scripts/python.exe src/run_pipeline.py --skip-collect --input-csv data/output/<収集済みCSV>.csv --post-new-events --post-dry-run`

補足:

- 投稿対象は `data/output/event_cumulative.csv` のうち、投稿済み記録 `data/output/posted_events.csv` に存在しない upcoming 公演です。同じ実行で複数件ある場合は、公演名の一覧と `events` URL をまとめた1件の投稿にします。日本時間で同じ日にすでに投稿済みの場合は、手動実行（live）でも投稿せず、未投稿の公演は翌日以降のまとめ投稿に回します。そのためX投稿は1日最大1件です
- 公演名・会場が一致し、共通の根拠チラシがある複数日程は、まとめ投稿の本文で公演名を1回だけ書き、日程を併記します。リンク先や投稿済み記録では日程ごとの `event_id` を維持します
- X 投稿候補は schedule 掲載候補と同じ基準を使います。共通ゲートに加えて、劇場除外と演劇シグナル判定も通ったものだけを投稿します
- 1件だけの場合は公演名・日程と個別の `event` URL を記載します。確認済みの主催名は、単独・まとめ投稿ともに収まる場合だけ追記し、複数日程で主催名が一致しない場合は省きます
- 投稿文は X の通常投稿の上限（加重280文字、日本語は原則2、URLは23）に収めます。公演名・日程・リンクを主催名より優先し、公演名を載せきれない場合は「ほか」を付けます。全公演の詳細はリンク先で確認できます
- ハッシュタグは通常の投稿では付けません。必要な場合だけ `--hashtag` または `--post-hashtag` で明示的に指定できます
- 通常の dry-run では投稿済み記録を書き換えません
- 実投稿する場合は `--dry-run` を外し、`src/post_new_events_to_x.py` か `src/run_pipeline.py --post-new-events` を使います
- ローカル実行だけなら `.env` に `X_API_KEY`、`X_API_SECRET`、`X_ACCESS_TOKEN`、`X_ACCESS_TOKEN_SECRET` を入れれば十分です
- GitHub Actions から自動投稿する場合は、GitHub Secrets に同じ 4 つの値を追加してください
- Actions の定期実行では新規公演を live 投稿し、`push` 実行では投稿しません
- Actions の手動実行では `post_mode` に `off` / `dry-run` / `live` を指定できます
- Actions の手動実行では `flyer_classify_limit` で、その回のチラシ AI 判定の上限投稿数を指定できます（空欄は 150）。導入直後の未判定分を 1 回で処理したい場合に使います
- Actions 側では `data/output/posted_events.csv` を cache で引き継ぎ、同じ公演の再投稿を防ぎます
- Actions の `push` 起動ではAPI収集を行わず、`rebuild` のみ実行します。Xの収集は定期実行または手動の `full` 実行で行います
- Actions のcacheと `pipeline-history-main` artifact には、X収集のsince_id、収集間隔state、クエリ別メトリクスも保存されます
- テスト投稿として明示したい場合は `--header "テスト投稿" --hashtag 石川演劇テスト` のように上書きできます
- 投稿先の schedule URL は `--site-url` または `.env` の `PUBLIC_SITE_URL` / `SITE_URL` で上書きできます。未指定時は git の origin から GitHub Pages URL を推定します

マスター運用メモ:

- 劇団由来の検索は `official_x` が設定された劇団だけを対象とし、団体名では検索しません。公式 X が確認できない劇団は `official_x` を空欄にしてマスターに残します
- `query_include` に `1` を入れると劇団の名前判定を迂回できますが、`official_x` の設定は必要です
- 会場由来の検索は `data/output/venue_master.csv` に `official_x` が設定された会場だけを対象とし、会場名では検索しません
- 会場の `query_include` に `1` を入れると名前判定や除外語を迂回できますが、`official_x` の設定は必要です
- どちらも `query_exclude` に `1` を入れると、マスターには残したまま優先クエリから除外します（X API 消費を抑えたい劇場・劇団に使用）

ローカルで公開用 JSON の commit と push まで含めたい場合:

1. `.venv/Scripts/python.exe src/run_pipeline.py --publish`

補足:

- `--publish` は `docs/data/schedule_list.json` と `docs/data/master_data.json` に差分がある時だけ commit と push を行います
- 通常の GitHub Actions 運用では不要です。`main` に公開データのコミットを増やしたい時だけ使ってください
- コミット文言を固定したい場合は `--commit-message "Update published schedule data"` を付けられます

## GitHub Actions で自動実行する

このリポジトリには GitHub Actions 用 workflow を追加できます。API 版 collector を使って定期実行し、`docs/` を GitHub Pages へ直接デプロイする想定です。`main` への自動 commit / push は行いません。

必要な Secrets / Variables:

- `X_BEARER_TOKEN`: X recent search API 用 Bearer Token
- `GH_MODELS_TOKEN`: GitHub Models 抽出用トークン
- `GH_MODELS_MODEL` (optional): 既定モデルを上書きしたい場合の repository variable
- `GH_MODELS_API_VERSION` (optional): API version を上書きしたい場合の repository variable

補足:

- workflow は repository secret `GH_MODELS_TOKEN` を使い、実行時に `GH_MODELS_TOKEN` と `GITHUB_TOKEN` の両方へ渡します
- ローカル実行では従来どおり `.env` の `GITHUB_TOKEN` だけでも動作します

workflow の内容:

- `src/build_priority_queries_from_masters.py` でクエリ設定を再生成
- `src/run_pipeline.py` を実行
- workflow 実行中に `docs/data/schedule_list.json` と `docs/data/master_data.json` を更新し、`docs/` 全体を GitHub Pages にデプロイ
- `data/output/organization_master.csv` と `data/output/venue_master.csv` を含む `main` への push でも自動実行

追加後は GitHub の Actions タブから手動実行でき、schedule と対象ファイルの push でも自動実行されます。

## GitHub Pages で公開する

GitHub Pages 用の公開ファイルは `docs/` に出力します。Actions が workflow 実行時に `docs/` をそのまま Pages へデプロイします。

1. `.venv/Scripts/python.exe src/build_schedule_list.py` を実行する
2. `docs/data/schedule_list.json` が更新されることを確認する
3. GitHub に push する
4. GitHub の Settings > Pages で Source を `GitHub Actions` に設定する

公開後の構成:

- `docs/index.html` がトップページになります
- `docs/app.js` と `docs/styles.css` が画面を構成します
- `docs/data/schedule_list.json` が公開データです

注意:

- `docs/data/schedule_list.json` は公開ファイルなので、載せたデータは誰でも見られます
- X 収集や GitHub Models 抽出は GitHub Pages 上では動かず、Actions かローカルで生成した `docs/` を配備する運用です

## 出力

- CSV は `data/output/` に保存されます
- 重要クエリ一覧は `config/priority_queries.json` です
- 公開用 JSON はローカル実行時は `docs/data/` に保存され、Actions では同じ内容を Pages へ配備します
- 劇団・劇場マスターは `data/output/organization_master.csv` と `data/output/venue_master.csv` を参照します