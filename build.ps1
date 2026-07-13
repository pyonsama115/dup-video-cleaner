# 重複動画削除ソフト ビルドスクリプト
# 実行: powershell -ExecutionPolicy Bypass -File build.ps1
$py = "C:\Users\yuya\AppData\Local\Programs\Python\Python312\python.exe"
Set-Location $PSScriptRoot
& $py -m PyInstaller --onefile --windowed --name "重複動画削除" --clean --noconfirm dup_video_cleaner.py
Write-Host "完了: dist\重複動画削除.exe"
