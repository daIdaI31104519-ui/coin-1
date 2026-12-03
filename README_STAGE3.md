# 実装③：市場約定データの単発取得・保存

正式仕様は [`設計/実装03_最小作業仕様.md`](設計/実装03_最小作業仕様.md) v0.1.1（旧実装退役に伴う限定改訂。Python実装版・データ形式はv0.1のまま）。本実装は公開APIの単発取得、原本・取得条件・時刻・基本品質の記録、保存検証済み記録の読み戻しを扱う。人工テストでは通信をローカル模擬HTTPサーバーへ限定し、`source_mode=mock` と記録する。

## 操作

保存済み記録の検証：

```powershell
python src/market_capture.py read --record data/raw/capture_固有ID/record.json
```

実市場への接続はAPI利用条件・保存許容範囲の確認と本人の明示許可が得られるまで実行しない。許可後のコマンド形式は次のとおりであり、今回の開発・検証では実行していない。

```powershell
python src/market_capture.py capture --live --out-dir data/raw
```

`--live` のない `capture` は通信せず終了する。`read` とPythonモジュールの読み込みも通信しない。認証情報や発注機能はない。

## 記録の意味

各取得は専用ディレクトリに `record.json` と `ready.json` を持つ。`ready.json` は前者の保存・再読取・SHA-256照合後に公開する。後続プログラムは `read_capture()` または同等の検証で両方を確認する。`record.json` のみでは研究入力として扱えない。取得失敗や品質異常の記録にも、失敗内容を正しく保存できた場合には `ready.json` が付く。

取得時の終了コードは、正常な非空データが0、通信・HTTP失敗が1、空配列・品質異常・PC時計逆行が2、保存失敗が3。読み戻しの0は記録の整合性が確認できたことを意味し、市場データの品質合格ではない。

原本は受信した本文バイト列をBase64で保存し、SHA-256とバイト数を併記する。`coverage=unknown`、`market_time_basis=unverified`、`clock_status=unverified` は初期値である。約定時刻をUTCだと推定せず、取得完了・品質確認・後続処理自身の読み込み完了より前に検査済み情報として使わない。原本の重複や異常値は修正しない。

## 人工検証

回帰条件は正式仕様v0.1.1の第12.10節M08に従う。旧実装の退役成立前は旧44件＋実装③46件（基準90件）、退役候補は実装③46件を新規検証し、退役統合・照合後は全現役テストを対象とする。件数は基準であり上限ではない。保管版の旧44件は復元・再利用等の際に必要な検証を行う。仕様改訂だけで退役済みとはしない。

```powershell
$env:PYTHONIOENCODING='utf-8'
python -B -m unittest discover -s tests -v
```

人工データは `tests/fixtures/synthetic_executions.json`。ローカル模擬HTTP、保存失敗注入、独立したテスト用受け手を使う。`data/raw/` はGit追跡対象から除外する。実市場の応答形式、時刻基準、網羅性、API利用条件はこの人工検証では確認できない。
