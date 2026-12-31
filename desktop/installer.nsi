; Neo desktop — Windows installer (NSIS).
;
; Produces the double-clickable Neo-Setup.exe: download it, run it, Neo is
; installed. The PowerShell one-liner still exists and does the same thing,
; but "paste this into PowerShell" is not an install step a normal person
; should be handed (2026-09-30).
;
; Built on LINUX by tools/publish_desktop.sh with the makensis that ships in
; electron-builder's nsis package. That is why this script exists at all:
; electron-builder's own nsis target shells out to wine for exe metadata and
; refuses to build without it, while plain makensis is a native Linux binary
; and needs nothing. Same reason the exe is UNSIGNED — Windows SmartScreen
; will show "unknown publisher" until a code-signing cert is bought.
;
; Per-user by design (RequestExecutionLevel user, $LOCALAPPDATA): no UAC
; prompt, and the app's self-updater replaces its own install directory,
; which it can only do unelevated if the directory is the user's.

Unicode true

!include "MUI2.nsh"

!ifndef VERSION
  !define VERSION "0.0.0"
!endif
!ifndef SRCDIR
  !error "define SRCDIR: the packaged win32 app directory (holds Neo.exe)"
!endif
!ifndef OUTFILE
  !define OUTFILE "Neo-Setup.exe"
!endif
!ifndef ICONFILE
  !define ICONFILE "build/icon.ico"
!endif

; The per-user settings key: HKCU\Software\<REG_VENDOR>\Neo. The vendor is
; the publishing org (tools/publish_desktop.sh passes its org_name).
!ifndef REG_VENDOR
  !define REG_VENDOR "Neo"
!endif
!define APP_REG_KEY "Software\${REG_VENDOR}\Neo"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\Neo"

Name "Neo"
Caption "Neo ${VERSION} Setup"
BrandingText "Neo"
OutFile "${OUTFILE}"
RequestExecutionLevel user
InstallDir "$LOCALAPPDATA\Programs\Neo"
InstallDirRegKey HKCU "${APP_REG_KEY}" "InstallDir"
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUnInstDetails show

VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "Neo"
VIAddVersionKey "CompanyName" "Neo"
VIAddVersionKey "FileDescription" "Neo desktop installer"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "Neo"

!define MUI_ICON "${ICONFILE}"
!define MUI_UNICON "${ICONFILE}"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Install Neo"
!define MUI_WELCOMEPAGE_TEXT "This installs Neo on your account only, so it \
never asks for an administrator password.$\r$\n$\r$\nNeo keeps itself up to \
date afterwards. The first time it starts it installs Google Chrome if this \
machine doesn't have one, because Neo drives a real browser for you."
!define MUI_FINISHPAGE_RUN "$INSTDIR\Neo.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Start Neo"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Section "Neo" SecNeo
  ; A running Neo holds its own files open; the install dir cannot be
  ; replaced underneath it.
  nsExec::Exec 'taskkill /IM Neo.exe /F'
  Pop $0
  ; The same app under its pre-0.7.0 name (Echo.exe) shares this machine's
  ; config folder (~/.neo-desktop, or ~/.echo-desktop on older installs) and
  ; Chrome profile; two copies running fight
  ; over both. Only in a build for a server that shipped that version
  ; (publish_desktop.sh passes LEGACY_ECHO): on any other PC, Echo.exe is
  ; somebody else's program.
!ifdef LEGACY_ECHO
  nsExec::Exec 'taskkill /IM Echo.exe /F'
  Pop $0
!endif
  Sleep 800

  ; Replace wholesale rather than overlaying: a half-old directory is how you
  ; get an app running two versions of its own modules.
  RMDir /r "$INSTDIR"
  SetOutPath "$INSTDIR"
  File /r "${SRCDIR}/*"

  CreateShortCut "$SMPROGRAMS\Neo.lnk" "$INSTDIR\Neo.exe" "" "$INSTDIR\Neo.exe" 0
  CreateShortCut "$DESKTOP\Neo.lnk" "$INSTDIR\Neo.exe" "" "$INSTDIR\Neo.exe" 0

  WriteUninstaller "$INSTDIR\Uninstall Neo.exe"
  WriteRegStr HKCU "${APP_REG_KEY}" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "Neo"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "Neo"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$\"$INSTDIR\Neo.exe$\""
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$\"$INSTDIR$\""
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" "$\"$INSTDIR\Uninstall Neo.exe$\""
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
SectionEnd

Section "Uninstall"
  nsExec::Exec 'taskkill /IM Neo.exe /F'
  Pop $0
  Sleep 800
  Delete "$SMPROGRAMS\Neo.lnk"
  Delete "$DESKTOP\Neo.lnk"
  ; Step out of the directory being deleted, and leave the running
  ; uninstaller itself to the reboot — a running exe cannot delete itself.
  SetOutPath "$TEMP"
  RMDir /r "$INSTDIR"
  Delete /REBOOTOK "$INSTDIR\Uninstall Neo.exe"
  RMDir /REBOOTOK "$INSTDIR"
  DeleteRegKey HKCU "${UNINST_KEY}"
  DeleteRegKey HKCU "${APP_REG_KEY}"
  ; The paired-device token, the Chrome profile and the logged-in sessions
  ; in it live in %USERPROFILE%\.neo-desktop (%USERPROFILE%\.echo-desktop on
  ; installs from before the rename). That is the person's data, not
  ; ours to delete on an uninstall.
SectionEnd
