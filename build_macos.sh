#!/bin/bash
# 重複動画削除ソフト macOS ビルドスクリプト（Apple シリコン / Intel 共通）
# 事前準備: python3 -m pip install opencv-python pyinstaller
# 実行: bash build_macos.sh
set -euo pipefail
cd "$(dirname "$0")"
python3 -m PyInstaller --onefile --windowed --name "DupVideoCleaner" --clean --noconfirm dup_video_cleaner.py
echo "完了: dist/DupVideoCleaner.app"
