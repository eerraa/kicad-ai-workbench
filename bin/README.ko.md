# Windows 실행 파일

[English](README.md) · **한국어** · [설치 안내](../README.ko.md)

압축을 푼 배포판은 Linux에서 `bin/kai`, Windows에서 `kai.ps1`을 사용합니다. 이동 후 설치 스크립트를 다시 실행합니다. 아래 네이티브 실행 파일은 Windows Git 작업 폴더용입니다.

`setup.ps1`은 네이티브 실행 파일을 `.venv\Scripts\kai.exe`에서 `bin\kai.exe`로 복사합니다. Windows가 `kai`를 직접 실행하므로 `&`, `|`, `^` 같은 문자가 포함된 인수가 배치 파일을 거치지 않습니다.

워크벤치 저장소에서 `.\kai.ps1 integrate install path`를 실행하면 실행 파일을 갱신하고 이 폴더를 사용자 PATH에 추가합니다. 새 터미널을 열고 `kai --version`으로 확인합니다. PATH에서 이 폴더를 제거하려면 워크벤치 저장소에서 `.\kai.ps1 integrate uninstall path`를 실행합니다.
