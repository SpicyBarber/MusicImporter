# Music Importer

YouTube の URL を入れるだけで「高音質 m4a 抽出 → タグ・アートワーク埋め込み → ミュージック.app に自動取り込み」まで行う Mac アプリです。

> 自分の動画、ライセンス上ダウンロードが許可されている動画、権利者の許諾がある動画にのみ使用してください。

## 同梱ファイル
| ファイル | 役割 |
|---|---|
| `auto_music_importer_app.py` | GUI アプリ本体 |
| `auto_music_importer.py` | 処理エンジン(単体で CLI としても使える) |
| `build_app.sh` | `Music Importer.app` を作成するスクリプト |
| `icon.png` | アプリアイコン |

## セットアップ(初回のみ)
1. Homebrew が無ければ https://brew.sh の1行コマンドでインストール
2. 必要なツールをインストール
   ```bash
   brew install yt-dlp ffmpeg deno python-tk
   ```
3. zip を展開したフォルダでアプリを作成
   ```bash
   cd ~/Downloads/MusicImporter && bash build_app.sh
   ```
4. ホームの「アプリケーション」フォルダに `Music Importer.app` ができる → ダブルクリックで起動  
   (Dock に置くには Finder でこの .app を Dock へドラッグ)

## 使い方
- URL 欄に貼って「▶ 取り込み開始」(複数行・再生リスト可。処理中も追加するとキューに入る)
- 「クリップボードを監視して自動追加」にチェックしておくと、YouTube の URL をコピーするだけで取り込む
- 「テキストファイル読込…」で urls.txt などの一括リストを読み込む
- 「ボットではないことを確認」エラーが出たら「ログイン情報」で YouTube にログイン済みのブラウザを選ぶ
- 急に失敗し始めたら「yt-dlp を更新」(YouTube 側の仕様変更はほぼこれで直る)

## ミュージック.appへの取り込み方式
1. **AppleScript で直接追加(既定)** … ミュージック.appが閉じていても自動で起動して追加し、追加できたことを確認する。
   初回に「"Python" が "ミュージック" を制御しようとしています」と出たら **OK** を押す。
2. 上記が使えない場合は自動で「自動的に追加」フォルダ方式に切り替える(ミュージック.appの起動中のみ取り込まれる)。

## 曲が入らないとき
アプリの「診断」ボタン(または `python3 auto_music_importer.py --diagnose`)で、原因を自動チェックできます。
- ✖ AppleScript の操作が失敗 → システム設定 →「プライバシーとセキュリティ」→「オートメーション」→ Python の「ミュージック」をオン
- ✖ 取り込まれずに残っている → ミュージック.appを起動する
- ✖ 拒否されたファイル(Not Added) → ログを添えて相談
- ✖ 未取込フォルダに曲がある → そのフォルダの曲をミュージック.appへドラッグ

## アルバムの扱い
- 取り込んだ曲は**すべて1つのアルバム**(既定名「YouTube」、GUIの「アルバム名」で変更可)にまとまります。曲名ごと・再生リストごとにアルバムが分かれません。
- 取り込み済みの曲を直すには、GUIの「取り込み済みの曲も統一」を押す(または `python3 auto_music_importer.py --fix-albums [--album 名前]`)。アーティスト「iPhone2」の曲のアルバム名だけを書き換えます。
- iPhone側は、Macで直したあとに同期すると反映されます。
- アルバムのジャケットは、アルバム一覧では代表の1枚になります(曲ごとの画像は各曲に埋め込み済み)。

## データの保存場所
`~/Library/Application Support/AutoMusicImporter/`
- `downloaded_archive.txt` … 取得済み履歴(再取得したい曲はその行を削除)
- `auto_music_importer.log` … 詳細ログ
- `settings.txt` … 出力先などの設定
- `~/Music/AutoMusicImporter/` … ミュージックの「ファイルをコピー」設定がオフの場合に、曲の実体を置く場所(消さないこと)

## CLI として使う場合
```bash
python3 auto_music_importer.py "URL"     # 単体/再生リスト
python3 auto_music_importer.py           # 同じフォルダの urls.txt → 無ければクリップボード
python3 auto_music_importer.py --watch   # クリップボード監視
```
※ 取得済み履歴はアプリ版と共通なので、どちらで取り込んでも重複しません。
