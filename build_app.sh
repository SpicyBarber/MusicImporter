#!/bin/bash
# 「Music Importer.app」を作成して ~/Applications に配置します(Mac 用)。
# 使い方: このフォルダで  bash build_app.sh
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/Applications/Music Importer.app"

echo "▶ 依存ツールの確認"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
missing=()
for c in yt-dlp ffmpeg deno; do command -v "$c" >/dev/null || missing+=("$c"); done
if [ ${#missing[@]} -gt 0 ]; then
  echo "  未インストール: ${missing[*]}  → brew install ${missing[*]} を実行してください"; exit 1
fi
if ! python3 -c 'import tkinter,sys; sys.exit(0 if tkinter.TkVersion>=8.6 else 1)' 2>/dev/null; then
  echo "  tkinter(8.6) 付きの Python がありません → brew install python-tk を実行してください"; exit 1
fi
PY="$(command -v python3)"
echo "  OK (Python: $PY)"

echo "▶ アプリを作成: $APP"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$SRC/auto_music_importer.py" "$SRC/auto_music_importer_app.py" "$SRC/icon.png" "$APP/Contents/Resources/"

# アイコン(.icns)を生成
ICONSET="$(mktemp -d)/icon.iconset"; mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$SRC/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  d=$((s*2)); [ $d -le 512 ] && sips -z $d $d "$SRC/icon.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns" || true

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Music Importer</string>
  <key>CFBundleDisplayName</key><string>Music Importer</string>
  <key>CFBundleIdentifier</key><string>local.music-importer</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>launcher</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
PLIST

# 起動スクリプト: Finder から起動しても Homebrew のコマンドが見えるよう PATH を設定
cat > "$APP/Contents/MacOS/launcher" <<LAUNCH
#!/bin/bash
export PATH="/opt/homebrew/bin:/usr/local/bin:\$PATH"
export LANG="\${LANG:-ja_JP.UTF-8}"
RES="\$(cd "\$(dirname "\$0")/../Resources" && pwd)"
PY="$PY"
[ -x "\$PY" ] || PY="\$(command -v python3)"
exec "\$PY" "\$RES/auto_music_importer_app.py" >>"\$HOME/Library/Application Support/AutoMusicImporter/launcher.log" 2>&1
LAUNCH
chmod +x "$APP/Contents/MacOS/launcher"
mkdir -p "$HOME/Library/Application Support/AutoMusicImporter"
touch "$APP"

echo "✔ 完了。Finder の「アプリケーション」(ホーム内) から Music Importer を起動できます。"
echo "  Dock に置くには、Finder でこの .app を Dock へドラッグしてください"
open -R "$APP" 2>/dev/null || true
