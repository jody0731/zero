!macro customWelcomePage
  !insertmacro MUI_PAGE_WELCOME
!macroend

!macro customInstallMode
  StrCpy $isForceCurrentInstall "1"
!macroend

!define MUI_FINISHPAGE_RUN_TEXT "Launch Z.E.R.O."

!macro customInstall
  SetDetailsPrint both
  DetailPrint "Preparing the local engine..."
  nsExec::ExecToLog '"$INSTDIR\resources\engine\python\python.exe" -I -B -X utf8 "$INSTDIR\resources\engine\zero\apps\http_door\desktop.py" --prepare-install "$appExe"'
  Pop $R0
  ${If} $R0 != 0
    DetailPrint "ZERO will retry engine setup when you open the app."
  ${EndIf}
!macroend
