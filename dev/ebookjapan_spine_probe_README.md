# ebookjapan 背表紙取得の独立テスト（calibreへの未組み込み）

**現状:** 試作コードとオフライン単体テストのみ完成。実サイトに対する作品検索・商品情報API・背表紙JPEGのHTTP取得は、開発環境からのネット接続が制限されているため**未検証**。取得成功を示すものではありません。

## 最も簡単な実行方法（Windows）

1. GitHubからソースを更新: 
       git -C "D:\calibre" pull --ff-only
2. D:\calibre\dev\Run-EbookJapan-Spine-Test.bat をダブルクリック。
3. 結果は **D:\calibre-spine-test** に出力。各作品の preview.html で背表紙を横に並べて確認できます。結果の詳細は report.json。

標準ライブラリだけを使います。Python 3.9以降が必要です。calibreの起動・書庫・設定ファイルへのアクセスはしません。

## 個別の作品を検証

PowerShellで実行します。

    py -3 "D:\calibre\dev\ebookjapan_spine_probe.py" --title "BLAME!" --author "弐瓶勉" --output "D:\calibre-spine-test"

通常版と新装版は混ぜません。タイトルはebookjapanの商品タイトルに合わせ、版名がある場合は明示してください。異なる版への自動フォールバックはしません。

商品コードが既知なら、検索を飛ばして画像の取得部分を切り分けられます。

    py -3 "D:\calibre\dev\ebookjapan_spine_probe.py" --title "焔の眼" --author "押切蓮介" --publication A000071611 --output "D:\calibre-spine-test"

4作品（焔の眼、BLAME!、シドニアの騎士、人形の国）の一括テスト:

    py -3 "D:\calibre\dev\ebookjapan_spine_probe.py" --demo --output "D:\calibre-spine-test"

## 処理の流れ

1. ebookjapanの検索ページのHTML内にある書籍リンクから候補を探索（**この検索ページの構造は未検証**）。
2. 商品情報APIの publication.name、publication.author、publication.title.titleId をチェック。別版や著者不一致を拒否。
3. 商品情報API内の書籍とシリーズ商品ページの各巻リンクを調査。巻数が特定できないもの、重複巻数は取得しない。
4. goods.imageFileName を images-b/ に連結して画像をダウンロード。trialGoods / onSaleGoods は利用しない。
5. JPEG形式・縦横比（高さが幅の3倍以上）を確認。JPEG以外、一般的な横長の表紙、同一画像重複を保存しない。
6. 番号付きJPEG (001.jpg 等)、report.json、preview.html を作品別フォルダへ作成。既存の巻画像は上書きしない。

通信間隔はデフォルト1.5秒、最小1秒です。接続エラーや403/429などはログに表示してスキップし、アクセス制限の回避はしません。アクセス先は公開の商品ページ・商品情報API・画像配信URLに限ります。

**注意:** 縦長JPEGであることだけでは、背表紙が正しいと保証できません。視覚的な確認をするまではcalibreへ組み込みません。32×304px以外の高解像度の有無、代替画像の判別、シリーズの網羅性は未検証です。

## オフラインテスト

    py -3 -m unittest "D:\calibre\dev\test_ebookjapan_spine_probe.py"

## 次の実装段階

実サイト検証で、作品検索・メタデータ照合・背表紙画像が正しく動くことを確認した後、calibreの標準追加データAPIを調べて各書籍に data/spine.jpg として保存する機能を別途実装します。この試作は **calibreの既存データを一切変更しません**。
