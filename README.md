# 重複動画削除ソフト (DupVideoCleaner)

フォルダ配下（サブフォルダ含む全階層）の動画から重複を検出し、確認のうえ一括削除するツールです。
Windows と macOS（Apple シリコン）に対応しています。

## ダウンロード

[Releases](../../releases) ページから入手できます（Python 等のインストール不要）:

| OS | ファイル |
|---|---|
| Windows | `DupVideoCleaner-Windows.exe` |
| macOS (Apple シリコン) | `DupVideoCleaner-macOS-arm64.zip`（解凍して `DupVideoCleaner.app` を起動） |

- 初回起動は展開処理のため数秒〜十数秒かかることがあります
- **Windows**: SmartScreen の警告が出た場合は「詳細情報」→「実行」
- **macOS**: 未署名アプリのため初回は「開けません」と出ることがあります。**右クリック →「開く」**、それでもダメな場合はターミナルで `xattr -cr /path/to/DupVideoCleaner.app` を実行してから開いてください

## 使い方

1. **[フォルダ選択...]** でスキャンしたいフォルダを選ぶ
2. **[スキャン開始]** を押す（進捗バーにフェーズが表示され、いつでもキャンセル可能）
   - **完全一致の結果はスキャン途中で先に表示され、その時点で削除実行できます**（類似チェックはバックグラウンドで継続）
   - 途中でキャンセルしても、検出済みグループの削除と計算結果のキャッシュは残ります
3. 結果がグループごとに一覧表示される
   - **【完全一致】** … バイナリが完全に同じファイル。パスが浅い方を「残す」に選定
   - **【類似（画質違い）】** … 内容は同じで画質・容量が違うファイル。**容量が大きい方**を「残す」に選定
4. 削除したくないファイルは行をクリックしてチェックを外す（☑→☐）
   - 行をダブルクリックすると動画をプレーヤーで開いて確認できます
5. **[🗑 削除実行]** → 確認ダイアログで「はい」→ 一括削除

⚠️ **削除はごみ箱を経由しない完全削除です。元に戻せません。**

## 検出の仕組み

| 段階 | 方法 |
|---|---|
| 完全一致 | ファイルサイズ → 部分ハッシュ（先頭/末尾1MB） → 全体ハッシュ（BLAKE2b）の3段階で絞り込み |
| 類似（画質違い） | まず全動画の再生時間だけを高速取得し、**再生時間が近い相手が存在する動画だけ**フレーム解析（10フレームの知覚ハッシュ dHash）して比較 |

- 数千件規模でも動くよう、並列処理＋段階的な絞り込みで無駄な読み込みを避けています
- 計算結果はキャッシュされ、2回目以降のスキャンは高速です
  - Windows: `%LOCALAPPDATA%\DupVideoCleaner\cache.json`
  - macOS: `~/Library/Application Support/DupVideoCleaner/cache.json`

## 対応形式

mp4, avi, mkv, mov, wmv, flv, webm, mpg, mpeg, m4v, ts, m2ts, 3gp, ogv, vob, asf, rm, rmvb, divx

※ 類似検出は OpenCV でデコードできる形式が対象です。デコードできない動画は完全一致チェックのみ行われます。

## 開発者向け

- 本体: [dup_video_cleaner.py](dup_video_cleaner.py)（Python 3.12 / tkinter / opencv-python）
- 依存: `python -m pip install opencv-python pyinstaller`
- CLI テスト: `python dup_video_cleaner.py --cli <フォルダ>`（削除はせず検出結果のみ表示）

### ビルド

- **Windows（ローカル）**: `powershell -ExecutionPolicy Bypass -File build.ps1`
- **macOS（ローカル）**: `bash build_macos.sh`
- **自動ビルド（GitHub Actions）**: `v1.0.0` のようなタグを push すると、Windows exe と macOS (arm64) アプリが自動ビルドされ [Releases](../../releases) に添付されます

```sh
git tag v1.0.0
git push origin v1.0.0
```
