# HL大口ダッシュボード（GitHub Pages版）

Hyperliquidの大口BTCポジション変化を15分ごとに自動取得し、静的ページで表示する。
Museを開かず、ホーム画面のブックマークから直接開くための版。

- ページ: `index.html`（`data/*.json` を読んで描画。外部APIに依存しない）
- 取得: `collector/collect.py`（標準ライブラリのみ）を GitHub Actions が
  毎時7/22/37/52分に実行し、同じworkflow内でPagesへデプロイ
- データは公開情報のみ（大口アドレス・ポジション・勝ち組候補・タイプタグ）。
  個人の記録は含まない

## データの置き場所（dataブランチ）

15分ごとのJSONコミットでリポジトリが肥大化しないよう、データは `data`
ブランチに単一コミットで上書き（force push）する。`main` はコードと
初期データ（seed）だけ。workflowは実行時に `data` ブランチから最新データを
復元し、取得後に `data` ブランチへ上書きpushしてからPagesへデプロイする。
日別ファイル分割より単純で、履歴はイベントJSON自体（直近7日）と
完了トレード（`trades.json`、365日）が持つため、git履歴は不要という判断。

GITHUB_TOKENのpushではブランチ公開のPagesビルドが走らないため、Pagesは
「GitHub Actions」ソースで、workflow内の
upload-pages-artifact → deploy-pages で公開する。

## 仕様

- OKX 5分足＋1H EMA28/56に大口イベントを重ね表示。下段は15分ごとの区分別ネットフロー
- 凡例: 三角=オープン/増し、丸=クローズ/減らし、緑=ロング圧、赤=ショート圧。
  売り圧はチャート上（下向き三角）、買い圧は下。点の大きさ=数量
- 期間切替 3/6/12/24時間、「遡る/進む」で過去の窓へ移動
- フィルタ: 種類（勝ち組候補（MM疑い除く）/ MM疑い / 新規発見 / その他大口）は全部OR・
  初期は勝ち組候補のみ。タイプ（スキャル/デイ/スイング/ポジション/タイプ不明）は
  デフォルト全部ON。種類とタイプはAND。件数表示あり
- イベント一覧は最新順、タップで詳細（その後の決済・変化、現在の玉と取得鮮度も表示）
- ヘッダーに最終成功時刻・経過分・取得成功数を常時表示。45分超で警告バナー
- 勝ち組候補: 口座$500k以上・直近1ヶ月PnLプラス・全期間PnLプラス・月間出来高$10M以上の
  月間PnL上位100件（毎日JST日付が変わった最初の実行で更新、選定日を記録）。
  生存者バイアスがあり、他取引所のヘッジは見えない
- MM疑い: BTC以外の保有銘柄15件以上。タイプ: 保有時間中央値（決済2回以上、
  完了トレード履歴から計算）1時間未満=スキャル、1〜12時間=デイ、
  12〜72時間=スイング、72時間超=ポジション。15分以内の往復は見えない
- 記録閾値: 「最後にイベント化した数量」との差が1 BTC以上（分割執行を取りこぼさない）。
  0到達と符号反転は1 BTC未満でも必ず記録。イベント保持は直近7日
  （タグ計算は完了トレード365日分を使うので長期保有も落ちない）
- 新規の監視対象アドレスは初回に基準値登録のみ（既存建玉を新規イベントにしない）。
  取得失敗を挟んだ変化は、発生時刻を区間（前回取得〜今回）で持つ
- 監視対象は最大600件。勝ち組以外で30日間BTC建玉なしのアドレスは自動除外

## 取得の注意

- Hyperliquid公開APIはIP単位のレート制限（1200 weight/分。clearinghouseStateは
  重み2、userFills系は重み20で未使用）があるため、30件/5秒ペース
  （720 weight/分）で取得する。429/5xxは指数バックオフ＋ジッターで最大3回、
  最後に失敗分だけ再取得する
- HTTP 200で marginSummary と time があれば成功とし、BTC建玉がなければ
  「0で確定」（全決済を正しく記録する）。null・欠損・JSON不正だけが失敗で、
  その場合は前回値を保持し、詳細画面に「前回値・○分前」と表示する
- 取得成功率80%未満の回は state/events を触らず meta.json に失敗を記録するだけ。
  95%未満は警告フラグを立てる
- GitHub Actionsのscheduleは混雑時に遅延することがあり、リポジトリに60日間
  活動がないと自動で無効化される（その場合はActionsタブから再有効化。
  dataブランチへのpushも活動に数えられるため通常は起きない）

## セットアップ（本人の手番）

1. GitHubで公開リポジトリ `hl-whale-dashboard` を作る（README等は追加しない）
2. このローカルリポジトリをpushする:
   - SSHの場合: リポジトリの Settings → Deploy keys に公開鍵を追加し
     （Allow write access にチェック）、
     `git remote add origin git@github.com:<ユーザー名>/hl-whale-dashboard.git && git push -u origin main`
   - HTTPSの場合: `git remote add origin https://github.com/<ユーザー名>/hl-whale-dashboard.git && git push -u origin main`
3. Settings → Pages → Source を「GitHub Actions」にする
   （「Deploy from a branch」ではない。workflowがデプロイまで行う）
4. Settings → Actions → General → Workflow permissions を「Read and write permissions」にする
5. Actionsタブで `collect whale data` を手動実行（Run workflow）して成功を確認。
   `data` ブランチが作られ、Pagesにデプロイされる
6. `https://<ユーザー名>.github.io/hl-whale-dashboard/` を開き、スマホのホーム画面に追加

## 監視対象の更新

- `data/watchlist.json` の `addresses` にアドレスを追加/削除して `main` に
  コミットする（ただし次回実行で `data` ブランチの内容が優先されるため、
  運用開始後の手編集は `data` ブランチ側で行うか、seedを直して
  `data` ブランチを消してから手動実行する）
- 勝ち組候補（`smart`）は自動更新され、新規の勝ち組アドレスは監視対象に自動追加される
- 新規大口の発見スキャン（リーダーボード巡回）はこの版には入れていない。
  追加したいアドレスは手で `addresses` に足す

## テスト

`python3 collector/test_collect.py`（決済確定・失敗時の無記録・分割執行・
小さい減らし後の決済・新規アドレス基準登録・再実行時の重複なし等）
