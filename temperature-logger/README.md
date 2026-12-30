# temperature-logger

Python 3.11 以上の 32 bit Raspberry Pi OS で動作します．SQLite は Python 標準ライブラリの `sqlite3` を使います．DB は既定で `data/readings.db` に作成し，測定データを自動削除しません．測定値を約 60 秒ごとに SQLite に記録します．任意で ntfy に定期報告・環境変化・障害通知を送信できます．測定間隔は `config.toml` の `[measurement].interval_seconds` で設定します（旧 `[sender]` も利用できます）．Ambient の認証情報やインターネット接続は測定・保存に不要です．既存の `.env` にある Ambient 関連の2変数は削除できますが，他の設定は残してください．

既存 DB の `ambient_sent_at_ms` カラムと過去の値は互換性のため保持し，未送信用インデックスだけを通常起動時に削除します．未送信だった測定データも削除せず，再送しません．

## ntfy 通知（任意）

通知を有効にするには，`.env` にトピックまで含む `NTFY_URL` と，そのトピックに書き込み権限を持つ `NTFY_TOKEN` を設定します（既存の `.env` は上書きしないでください）．例えば：

```dotenv
NTFY_URL=http://<ntfy-server>:2586/raspi-zero
NTFY_TOKEN=<write-only-token>
```

`.env` は Git の管理対象外です．ファイルの権限は `chmod 600 .env` とし，信頼できる LAN 内で HTTP を使用してください（トークンは通信上暗号化されません）．HTTPS の URL も利用できます．URL またはトークンが未設定の場合，あるいは `config.toml` の `[notification].enabled` が `false` の場合，通知は無効になり，測定・SQLite 保存・API は通常どおり動作します．

| 通知 | 既定の優先度 | 条件 |
| --- | --- | --- |
| 起動 | `low` | ロガー起動時 |
| 定期報告 | `low` | 起動後最初の測定・保存成功時，および既定で毎時00分・30分（JST，夜間も継続） |
| 気温上昇・下降 | `default` | 連続する2つの15分窓の中央値が3°C以上変化 |
| 不快指数上昇 | `default` | 連続する2つの5分窓の中央値が5ポイント以上上昇 |
| センサー異常 | `high` | 既定で5回連続の測定失敗 |
| 記録異常 | `high` | 既定で3回連続の SQLite 保存失敗 |
| 復旧 | `default` | 異常後，対象の処理が既定で3回連続成功 |

最初の測定・保存成功時は定期報告と同じ ID で直ちに現在値を送信し，以降は通常の報告時刻を維持します．

定期報告は `🍃 23.5°C　💧 52.4%` というタイトルと `📉 −1.2°C` などの本文で，気温と湿度に応じて絵文字を変えます．本文の変化量は急変検知と共通の隣接15分窓の中央値差で，絶対値0.5°C未満は ➡️，それ以外は 📈 / 📉 です．判定に十分な履歴がない場合は測定時刻（例：`12:30`）だけを表示します．直近の測定・保存に失敗した場合や，最終正常測定から測定間隔の3倍以上経過している場合は，取得できない旨と最終正常測定を明示します．`Sequence-ID: temperature-status` で定期通知を更新し，タップすると既定で `https://temp.pwll.dev` が開きます．環境変化アラートは定期報告とは別の通知です．

絵文字の区間は下限を含み上限を含みません．気温は 5°C 未満 🥶，5〜15°C ❄️，15〜20°C 🌬️，20〜26°C 🍃，26〜30°C ☀️，30〜35°C 🥵，35°C 以上 🔥．湿度は 30% 未満 🐪，30〜40% 🌵，40〜60% 💧，60〜80% 💦，80% 以上 🌊 です．

`[notification]` の `interval_seconds`（既定1800），`dashboard_url`，`sensor_failure_threshold`，`storage_failure_threshold`，`recovery_threshold` で設定を変更できます．計測ループから独立した1本のワーカースレッドで送信し，タイムアウトは5秒です．定期報告の再送・過去分の一括送信はなく，環境変化・障害・復旧通知のみ一時的な通信エラー時に最大1回再試行します．送信エラーはログに記録し，`/health` の測定・記録エラーには混ぜません．

通知の優先度は `[notification.priority]` で種類ごとに変更できます（初回の測定報告も `periodic` を使用します）．

```toml
[notification.priority]
periodic = "low"
startup = "low"
sensor_failure = "high"
storage_failure = "high"
recovery = "default"
temperature_alert = "default"
discomfort_alert = "default"
```

`min`（1），`low`（2），`default`（3），`high`（4），`max`（5）の名前または整数を指定できます（`urgent` は `max` の別名）．未指定の項目は既定値を使用します．不正な値はログで警告し，その項目のみ既定値に戻します．通知の頻度や障害検知条件は優先度に影響されません．

### 環境変化アラート

連続する2つの時間窓の中央値を比較し，固定の温度・不快指数の境界には依存しません．

```toml
[notification.temperature_alert]
enabled = true
window_seconds = 900
threshold = 3.0
rearm_threshold = 1.0
min_samples = 10
max_per_hour = 3

[notification.discomfort_alert]
enabled = true
window_seconds = 300
threshold = 5.0
max_per_hour = 3
```

| 項目 | 気温 | 不快指数 |
| --- | --- | --- |
| 集約 | 前の15分間 / 直近15分間の中央値 | 前の5分間 / 直近5分間の中央値 |
| しきい値 | 3°C以上の変化 | 5ポイント以上の上昇 |
| 通知方向 | 📈 上昇 / 📉 下降 | 📈 上昇のみ |
| 上限 | 上昇・下降それぞれ直近60分で3回 | 直近60分で3回 |

- 気温の通知例：タイトル `📉 室温が急低下しました`，本文は `🌬️ 16.8°C　💧 48.2%` と `−3.1°C` の2行です．温湿度は検知時の最新測定値，変化量は2つの中央値の差です．不快指数は Web UI の `comfort.mjs` と同じ計算式で各測定値から求めます（健康・安全性の判定指標ではありません）．
- 気温は3°C以上の変化で通知し，中央値差の絶対値が1°C未満になるまで再通知しません（ヒステリシス）．不快指数は従来どおり条件が不成立から成立に変わったときに通知します．
- 同じ測定で気温・不快指数の変更を検知した場合は1件にまとめ，高い方の優先度を適用します．
- 直近60分の論理送信回数を指標・方向ごとに制限します．再試行は同じ `Sequence-ID` で1回として扱い，上限で抑制されたイベントを後から再送しません．定期報告・障害通知はこの制限の対象外です．
- 窓は単調時計を用いて測定ごとにスライドします．気温は現在から30〜15分前と15分前〜現在を比較します（各窓は開始時刻を含まず終了時刻を含む）．起動後は2窓分のライブ測定が必要で，過去DBの値には依存しません．気温は各窓に既定で10件以上あれば短い欠測を許容しますが，最新値が欠測なら傾向を表示せず，測定間隔が窓幅以上空いた場合は履歴をリセットします．不快指数は従来どおり測定・保存失敗時や測定間隔の2倍以上の空白で履歴をリセットし，各窓に最低2件かつ期待測定数−1件以上を要求します．
- `window_seconds` は測定間隔の2倍以上の整数，`threshold` は正の数，`max_per_hour` は正の整数です．`rearm_threshold` は正かつ `threshold` 以下，`min_samples` は2以上かつ窓内の期待測定数以下の整数です．窓幅や測定間隔を変更する場合は最低測定数も調整してください．両指標の急変通知は独立に無効化できます．気温の急変通知を無効にしても定期報告の傾向表示は維持します．旧設定の `step`，`hysteresis`，`duration_seconds`，`min_threshold`，`max_per_boundary_per_hour` は廃止し，残っている場合は警告して無視します．未指定の新設定は既定値を使用します．
- 通知ごとに新しい `Sequence-ID` を発行し，定期報告を上書きしません．比較用履歴・エッジ状態・送信回数履歴はメモリ内のみで，サービス再起動でリセットします．

### 通知ログ

```sh
journalctl -u temperature-logger.service -f -o cat | grep --line-buffered 'ntfy:'
```

- `publisher started` / `window collecting`：通知の有効状態と測定履歴の収集開始
- `window ready` / `window reset` / `window insufficient`：判定可能 / 欠測によるリセット / サンプル不足
- `cleared`：直前の変化条件が解除され，再検知可能になった
- `detected` / `suppressed` / `dropped`：イベント検知 / 回数制限 / キュー満杯
- `sent` / `publish failed`：ntfy サーバーへの送信成功 / 失敗（通知種別・試行番号付き）

`sent` は ntfy サーバーが送信を受け付けたことを表し，スマートフォンでの表示を保証しません．トークン，送信先 URL，HTTP ヘッダー，例外メッセージはログに出力しません．

設定を反映するには `temperature-logger.service` を再起動してください．起動通知と次の定期報告を受信できることを確認します．

## CSV から初期 DB を作る

CSV の `created` は `Asia/Tokyo` の現地時刻として扱います．CSV は UTF-8 BOM 付きで，`created`，`気温 (℃)`，`湿度 (%)` 列を名前で読みます．追加列は無視します．日時の形式は `YYYY/M/D H:M:S.fff` です．Ambient CSV ではミリ秒の先頭の 0 が省略されるため，`.84` は 84 ミリ秒，`.4` は 4 ミリ秒として読みます．

```sh
cd temperature-logger
python3 import_csv.py --timezone Asia/Tokyo --output /path/to/readings-import.db /path/to/data*.csv > /path/to/import-report.json
```

指定した CSV を直接読み，1 つの DB を作ります．同じ時刻・気温・湿度の組を重複と見なし，過去の Ambient CSV との互換性のため，取り込んだ行の旧送信時刻カラムには測定時刻を記録します（外部送信は行いません）．不正行は飛ばし，ファイル名・行番号・理由・元の値を JSON に記録します．レポートにはファイルごとの読み込み・登録・重複・不正件数，合計，最古・最新日時，`integrity_check` が含まれます．日次・時間別集計も SQL で作成します．出力 DB が既にある場合は失敗し，上書きしません．

## API

Raspberry Pi は測定・SQLite 保存と Flask API を担当し，設定時には ntfy 通知も送信します．Cloudflare Tunnel が同じ Pi 上で動作し，Workers VPC Service の接続先は `127.0.0.1:8000` とします．従来の Flask HTTP 公開ホスト名が残っていれば Cloudflare Dashboard で削除してください（SSH の Access/Tunnel は維持）．公開画面は `temp.pwll.dev` の Workers が配信します．Pi に変更をデプロイする際は `temperature-logger.service` の再起動後に `/health` と Workers 経由の画面を確認してください．


既存の `GET /health` は `temperature`，`humidity`，`sent_at`，`last_error` を返します．`sent_at` は互換性のため名前を維持し，最終測定時刻を表します．Web UI もこれを最終測定として表示します．`last_error` は測定または SQLite 保存の失敗のみを表します．

`GET /api/readings` は従来どおり，直近 `chart.max_points` 件の `time`，`temperature`，`humidity` の配列を時刻順に返します．期間検索では `start_ms` 以上，`end_ms` 未満の Unix ミリ秒を指定します．返却行には `measured_at_ms` も含みます．`limit` の既定値は 1,000，最大は 10,000 件です．

```text
GET /api/readings?start_ms=1780239600000&end_ms=1780326000000&limit=1000
```

`GET /api/stats` は指定期間の件数，気温・湿度それぞれの平均・最小・最大を `summary` に返します．従来の `start_ms` 以上・`end_ms` 未満という指定，`interval=hour|day`，`summary` と `buckets` の形式は維持します．`interval` 指定時の `buckets` は従来どおり測定がある区間だけです．

新しい `group_by=hour|day|week|month` は `from`・`to` にタイムゾーン付き ISO 8601 日時を両方指定します（または `start_ms`・`end_ms` を両方指定します）．`from` を含み `to` を含みません．`interval` と `group_by` は同時指定できません．`group_by` の `buckets` は欠測区間も返し，その区間は `count=0`，平均・最小・最大が `null` です．各行の `bucket_start_ms` は JST の区間開始時刻です．週は月曜日開始，月は毎月1日開始です．表示範囲は最大 10,000 区間です．

```text
GET /api/stats?start_ms=1780239600000&end_ms=1780326000000&interval=hour
GET /api/stats?group_by=week&from=2026-10-05T00:00:00%2B09:00&to=2026-11-02T00:00:00%2B09:00
```

Cloudflare Workers Static Assets が `/` の現在の温湿度，`/stats` の日別（直近30日）・週別（直近26週）・月別（直近12か月）の統計ページを配信します．Raspberry Pi の Flask は API 専用で，`/`，`/stats`，`/static/*` を配信せず，ループバックの `127.0.0.1:8000` のみで待ち受けます．静的ソース `src/static/` は Workers ビルドが参照するため削除しません．いずれも JST の暦を基準とし，進行中の期間を表示します．統計ページの集計単位・指標・開始日を URL の `group_by`・`metric`・`start` に保持します．

トップページは青の気温・緑の湿度カード，直近1時間の簡易グラフと1時間前比，不快指数・最終測定時刻，左右2軸の統合グラフを表示します．`1h`・`6h`・`24h`・`7d` を切り替えられ，初期表示は6時間です．最初の3期間は `/api/readings`，7日間は `/api/stats?interval=hour` の時間別平均とカード用の直近生データを使います．グラフは Unix ミリ秒の数値軸を共有し，JST で表示します．測定間隔が5分以上，または時間別データが90分以上空いた箇所には欠測を入れます．表示期間は URL の `range` に保持し，60秒ごとに再取得します．最終測定から3分未満は測定中，3分以上は測定遅延，15分以上は測定停止と表示します．API取得失敗は接続エラーとし，最後に取得した正常値を維持します．

## 日次・時間別集計

`readings` は唯一の正本で，JST 日付ごとの `daily_stats` と時間ごとの `hourly_stats` は再生成可能な集計です．新しい測定値は `readings`・`hourly_stats`・`daily_stats` に同一トランザクションで記録します．平均値は合計を件数で割って算出します．`PRAGMA user_version=1` は日次集計，`2` は日次・時間別集計の初期再構築が完了した印です．既存 DB に新コードだけを適用した場合，時間別 API は再構築完了まで生データから正確に計算します．通常起動時に全件再集計は行いません．

時間別集計には `hourly_stats`，日・週・月別には `daily_stats` を使います．任意時刻の期間指定では，完全に含まれる時間・日を集計表から読み，端の不完全な区間だけ `readings` を読むため，`summary` と `buckets` の精度を保てます．DB の整合性確認は API リクエスト中には行いません．

初回の時間別集計はサービス停止中に Pi の既存 DB 上で明示的に実行します．再実行すると `hourly_stats` を全件再構築します．`DELETE` と再集計 `INSERT` は単一トランザクションなので，失敗時は元の集計へロールバックします．`readings` は変更しません．

```sh
cd /home/powell/raspberrypi-zero/temperature-logger
.venv/bin/python rebuild_daily_stats.py
.venv/bin/python rebuild_daily_stats.py --check
.venv/bin/python rebuild_hourly_stats.py
.venv/bin/python rebuild_hourly_stats.py --check
```

`--db /path/to/readings.db` で対象 DB を指定できます．検証は測定件数，時間・日別の件数と統計値，`PRAGMA integrity_check` を比較し，不一致なら終了コード `1` を返します．

### デプロイと復元

運用中の DB を Ubuntu 側の古い DB で置換しません．Pi での手順は次のとおりです．

1. Pi の Git 状態，サービス，DB 件数を確認します．稼働中に Python 標準の `sqlite3.Connection.backup()` で一意な名前のバックアップを作り，バックアップの `integrity_check` を確認します．単純なファイルコピーは WAL の未反映データを落とすため使いません．
2. `temperature-logger.service` を停止し，停止を確認します．停止直後にもバックアップを取り，停止直前までの測定値を保全します．
3. Pi で `git pull --ff-only origin main` し，必要なら `rebuild_daily_stats.py`，続けて `rebuild_hourly_stats.py` を実行します．両方の `--check` が成功し，DB 件数と `integrity_check` が正常であることを確かめます．
4. サービスを起動し，`/health`，`/api/readings`，`/api/stats`，新しい測定と SQLite 保存を確認します．
5. 再集計に失敗した場合，サービスを起動せず原因を調べます．トランザクションにより既存の `readings` と以前の集計は保持されます．旧コードに戻す場合は，サービス停止中に旧コミットへ一時的に切り替えてから起動します．旧コードは追加の `hourly_stats` を参照しません．DB 自体を復元する必要がある場合は，サービス停止中に停止後バックアップを `sqlite3.Connection.backup()` で一時 DB に複製し，整合性・WAL の状態を確認してから既存 DB と入れ替えます．

### 応答時間の測定

同じ条件で各 URL を初回と2回目に呼び，`curl` の `time_total`（HTTP 応答完了まで）を記録します．次の日時は 2026-10-20 時点の例です．Pi で稼働中のアプリに対し，マイグレーション前後で同じ URL を使います．

```sh
curl -sS -o /dev/null -w '%{time_total}\n' 'http://127.0.0.1:8000/api/stats?group_by=day&from=2026-09-21T00:00:00%2B09:00&to=2026-10-21T00:00:00%2B09:00'
curl -sS -o /dev/null -w '%{time_total}\n' 'http://127.0.0.1:8000/api/stats?group_by=week&from=2026-04-27T00:00:00%2B09:00&to=2026-10-26T00:00:00%2B09:00'
curl -sS -o /dev/null -w '%{time_total}\n' 'http://127.0.0.1:8000/api/stats?group_by=month&from=2025-11-01T00:00:00%2B09:00&to=2026-11-01T00:00:00%2B09:00'
curl -sS -o /dev/null -w '%{time_total}\n' 'http://127.0.0.1:8000/api/stats?from=2025-11-01T00:00:00%2B09:00&to=2026-11-01T00:00:00%2B09:00'
```
