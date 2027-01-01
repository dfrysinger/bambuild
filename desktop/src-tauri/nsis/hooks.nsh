; BamBuild Windows NSIS installer/uninstaller hooks.
; Security & safety invariants:
; - All OS executables are invoked via full $SYSDIR / $LOCALAPPDATA paths (never unqualified PATH lookup).
; - Windows Defender Firewall rules are strictly opt-in (only added when the user explicitly says YES).
; - Upgrades & uninstalls cleanly stop running BamBuild processes and bundled Python inside $INSTDIR only.

!macro BAMBUILD_STOP_RUNNING_PROCESSES
  ; Stop any running BamBuild desktop shell
  nsExec::ExecToStack '"$SYSDIR\taskkill.exe" /IM bambuild-desktop.exe /F'
  Pop $0
  Pop $1
  ; Stop any bundled python.exe launched from this installation directory (never touch unrelated system Python)
  ; and wait briefly (up to 3s) for matching processes to exit before overwriting/removing files.
  ; Pass $INSTDIR via environment variable so paths containing apostrophes (e.g. O'Neil) cannot break PowerShell parsing.
  System::Call 'Kernel32::SetEnvironmentVariable(t "BAMBUILD_INSTDIR", t "$INSTDIR")'
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$$root = (Join-Path $$env:BAMBUILD_INSTDIR $\'resources\python$\'); $$procs = @(Get-CimInstance Win32_Process -Filter \"Name=$\'python.exe$\'\" -ErrorAction SilentlyContinue | Where-Object { $$_.ExecutablePath -and $$_.ExecutablePath.StartsWith($$root, [System.StringComparison]::OrdinalIgnoreCase) }); $$pids = @($$procs | ForEach-Object { $$_.ProcessId }); foreach ($$id in $$pids) { Stop-Process -Id $$id -Force -ErrorAction SilentlyContinue }; $$deadline = (Get-Date).AddSeconds(3); while ($$pids.Count -gt 0 -and (Get-Date) -lt $$deadline) { $$alive = @($$pids | Where-Object { Get-Process -Id $$_ -ErrorAction SilentlyContinue }); if ($$alive.Count -eq 0) { break }; Start-Sleep -Milliseconds 100 }"'
  Pop $0
  Pop $1
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro BAMBUILD_STOP_RUNNING_PROCESSES
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro BAMBUILD_STOP_RUNNING_PROCESSES
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ; Skip interactive prompts in silent/automated CI installs
  IfSilent done_postinstall

  ; --- 1. Optional ffmpeg check via winget (non-fatal if offline or skipped) ---
  nsExec::ExecToStack '"$SYSDIR\cmd.exe" /C where ffmpeg >NUL 2>&1'
  Pop $0
  Pop $1
  StrCmp $0 "0" done_ffmpeg_check

  IfFileExists "$LOCALAPPDATA\Microsoft\WindowsApps\winget.exe" offer_ffmpeg_install done_ffmpeg_check

offer_ffmpeg_install:
  MessageBox MB_YESNO|MB_ICONQUESTION "BamBuild uses ffmpeg for live RTSPS printer camera streaming and video recording.$\r$\n$\r$\nInstall ffmpeg automatically now via winget? (You can also install it later inside BamBuild's Remote Access settings.)" IDNO done_ffmpeg_check
  nsExec::ExecToLog '"$LOCALAPPDATA\Microsoft\WindowsApps\winget.exe" install --id Gyan.FFmpeg -e --accept-package-agreements --accept-source-agreements'
  Pop $0
  StrCmp $0 "0" done_ffmpeg_check
  MessageBox MB_OK|MB_ICONEXCLAMATION "ffmpeg installation via winget did not complete (exit code $0).$\r$\nYou can retry later from BamBuild's Remote Access settings."

done_ffmpeg_check:
  ; --- 2. Strictly opt-in Windows Defender Firewall rule for Private LAN / Mobile access ---
  MessageBox MB_YESNO|MB_ICONQUESTION "Allow LAN / Mobile Remote Access through Windows Defender Firewall?$\r$\n$\r$\nOnly choose Yes if you plan to enable Local Network (LAN) access on a trusted private home Wi-Fi. You can leave this off (Local Only / Tailscale) and enable it later inside BamBuild's Remote Access settings." IDNO done_postinstall

  System::Call 'Kernel32::SetEnvironmentVariable(t "BAMBUILD_INSTDIR", t "$INSTDIR")'
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$$py = (Join-Path $$env:BAMBUILD_INSTDIR $\'resources\python\python.exe$\'); $$p = Start-Process -FilePath $\'$SYSDIR\netsh.exe$\' -Verb RunAs -Wait -PassThru -ArgumentList @($\'advfirewall$\',$\'firewall$\',$\'add$\',$\'rule$\',$\'name=\"BamBuild Local Server\"$\',$\'dir=in$\',$\'action=allow$\',(\"program=\"\"$$py\"\"\"),$\'profile=private$\',$\'enable=yes$\'); exit $$p.ExitCode"'
  Pop $0
  Pop $1
  StrCmp $0 "0" done_postinstall
  MessageBox MB_OK|MB_ICONINFORMATION "Windows Defender Firewall rule was not added (canceled or exit code $0). You can add it later inside BamBuild's Remote Access settings."

done_postinstall:
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  ; --- 1. Check whether the optional firewall rule exists (no UAC needed for show) ---
  nsExec::ExecToStack '"$SYSDIR\netsh.exe" advfirewall firewall show rule name="BamBuild Local Server"'
  Pop $0
  Pop $1
  StrCmp $0 "0" remove_firewall_rule done_firewall_cleanup

remove_firewall_rule:
  IfSilent done_firewall_cleanup
  MessageBox MB_YESNO|MB_ICONQUESTION "Remove the BamBuild Local Server Windows Defender Firewall rule created during installation?" IDNO done_firewall_cleanup
  nsExec::ExecToStack '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command "$$p = Start-Process -FilePath $\'$SYSDIR\netsh.exe$\' -Verb RunAs -Wait -PassThru -ArgumentList @($\'advfirewall$\',$\'firewall$\',$\'delete$\',$\'rule$\',$\'name=\"BamBuild Local Server\"$\'); exit $$p.ExitCode"'
  Pop $0
  Pop $1

done_firewall_cleanup:
  ; --- 2. Optional user data cleanup on interactive uninstall ---
  IfSilent done_postuninstall
  IfFileExists "$PROFILE\.bambuild\*.*" ask_userdata_cleanup done_postuninstall

ask_userdata_cleanup:
  MessageBox MB_YESNO|MB_ICONQUESTION "Also delete BamBuild user data and printer settings in $PROFILE\.bambuild?" IDNO done_postuninstall
  RMDir /r "$PROFILE\.bambuild"

done_postuninstall:
!macroend
