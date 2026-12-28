# HL大口ダッシュボード（GitHub Pages版）

Hyperliquidの大口BTCポジション変化を15分ごとに自動取得し、静的ページで表示する。
Museを開かず、ホーム画面のブックマークから直接開くための版。

- ページ: `index.html`（`data/*.json` を読んで描画。価格はOKX公開APIをブラウザから直接取得）
- 取得: `collector/collect.py`（標準ライブラリのみ）を GitHub Actions が15分ごとに実行し、`data/` のJSONをコミット
- データは公開情報のみ（大口アドレス・ポジション・勝ち組候補・タイプタグ）。個人の記録は含まない

## 仕様

- OKX 5分足＋1H EMA28/56に大口イベントを重ね表示。下段は15分ごとの区分別ネットフロー
- 凡例: 三角=オープン/増し、丸=クローズ/減らし、緑=ロング圧、赤=ショート圧。
  売り圧はチャート上（下向き三角）、買い圧は下。点の大きさ=数量
- 期間切替 3/6/12/24時間、「遡る/進む」で過去の窓へ移動
- フィルタ: 種類（勝ち組候補（MM疑い除く）/ MM疑い / 新規発見 / その他大口）は全部OR・
  初期は勝ち組候補のみ。タイプ（スキャル/デイ/スイング/ポジション/タイプ不明）は
  デフォルト全部ON。種類とタイプはAND。件数表示あり
- イベント一覧は最新順、タップで詳細（その後の決済・変化も表示）
- 勝ち組候補: 口座$500k以上・直近1ヶ月PnLプラス・全期間PnLプラス・月間出来高$10M以上の
  月間PnL上位100件（毎日JST日付が変わった最初の実行で更新）
- MM疑い: BTC以外の保有銘柄15件以上。タイプ: 保有時間中央値（決済2回以上）
  1時間未満=スキャル、1〜12時間=デイ、12〜72時間=スイング、72時間超=ポジション
- 記録閾値 |delta|>=1 BTC。イベント保持は直近21日・最大8,000件

## 取得の注意

- Hyperliquid公開APIはIP単位のレート制限（1200 weight/分）があるため、
  30件/5秒ペースで取得する（463件で約80秒）
- 空・不正な応答は取得失敗として扱い、前回値を保持する（誤って「決済」にしない）
- 過半数が失敗した回は state/events を触らず、meta.json に失敗を記録するだけ
- GitHub Actionsのscheduleは混雑時に遅延することがあり、リポジトリに60日間
  活動がないと自動で無効化される（その場合はActionsタブから再有効化）

## セットアップ（本人の手番）

1. GitHubで公開リポジトリ `hl-whale-dashboard` を作る（README等は追加しない）
2. このローカルリポジトリをpushする:
   - SSHの場合: リポジトリの Settings → Deploy keys に公開鍵を追加し
     （Allow write access にチェック）、
     `git remote add origin git@github.com:<ユーザー名>/hl-whale-dashboard.git && git push -u origin main`
   - HTTPSの場合: `git remote add origin https://github.com/<ユーザー名>/hl-whale-dashboard.git && git push -u origin main`
3. Settings → Pages → Source を「Deploy from a branch」、Branch を `main` / `(root)` にして保存
4. Settings → Actions → General → Workflow permissions を「Read and write permissions」にする
5. Actionsタブで `collect whale data` を手動実行（Run workflow）して成功を確認
6. `https://<ユーザー名>.github.io/hl-whale-dashboard/` を開き、スマホのホーム画面に追加

## 監視対象の更新

- `data/watchlist.json` の `addresses` にアドレスを追加/削除してコミットする
- 勝ち組候補（`smart`）は自動更新され、新規の勝ち組アドレスは監視対象に自動追加される
- 新規大口の発見スキャン（リーダーボード巡回）はこの版には入れていない。
  追加したいアドレスは手で `addresses` に足す
