; Optional Windows post-install ffmpeg check via winget (non-fatal if offline or skipped)
!macro NSIS_HOOK_POSTINSTALL
  ; Skip prompts in silent/automated CI installs
  IfSilent done_ffmpeg_check

  ; Check whether ffmpeg.exe is already available on PATH
  nsExec::ExecToStack 'cmd.exe /C where ffmpeg >NUL 2>&1'
  Pop $0
  Pop $1
  StrCmp $0 "0" done_ffmpeg_check

  ; Check whether winget is installed before offering optional install
  nsExec::ExecToStack 'cmd.exe /C where winget >NUL 2>&1'
  Pop $0
  Pop $1
  StrCmp $0 "0" offer_ffmpeg_install done_ffmpeg_check

offer_ffmpeg_install:
  MessageBox MB_YESNO|MB_ICONQUESTION "BamBuild uses ffmpeg for live RTSPS printer camera streaming and video recording.$\r$\n$\r$\nInstall ffmpeg automatically now via winget? (You can also install it later inside BamBuild's Remote Access settings.)" IDNO done_ffmpeg_check
  nsExec::ExecToLog 'winget install --id Gyan.FFmpeg -e --accept-package-agreements --accept-source-agreements'
  Pop $0

done_ffmpeg_check:
!macroend
