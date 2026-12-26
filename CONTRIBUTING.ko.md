# KiCad AI Workbench 기여 안내

[English](CONTRIBUTING.md) · **한국어** · [설치 안내](README.ko.md) · [보안 정책](SECURITY.ko.md)

## 개발 환경 준비하기

기능 브랜치나 별도 Git 작업 트리에서 개발합니다. [Windows 설치 안내](README.ko.md)에 따라 개발 환경을 준비하고, 기존 설치와 전역 스킬 링크는 그대로 둡니다. 로컬 PCB 진단에는 `-WithAnalysis`, C11 커널에는 `-WithNative`, Freerouting 테스트에는 `-WithFreerouting`을 추가합니다. 새 환경에서 설치를 검증하는 방법은 [Windows CI](.github/workflows/ci.yml)에서 확인합니다.

Linux 개발 폴더에서 `sh setup.sh --with-analysis`로 설치하고 `.venv/bin/python -X utf8 -m unittest discover -s tests -v`를 실행합니다. 테스트 원본은 테스트 데이터 루트 밖에 둡니다. [Linux CI](.github/workflows/linux.yml)를 참고합니다. `python3 package_release.py --output release.zip`에서 작업 폴더 밖의 새 출력 경로를 지정하면 커밋된 HEAD로 ZIP을 만듭니다.

## 변경 사항 검증하기

버그를 수정하기 전에 문제를 재현하는 회귀 테스트를 추가합니다. 테스트용으로 만든 데이터나 [공개 예제](examples/two-resistor/README.ko.md)를 사용합니다. ERC, DRC, 변경 채택 검사와 `VERIFIED`에 필요한 근거 요건은 그대로 유지합니다.

개발 중에는 변경한 부분의 테스트를 실행합니다. 아래 `test_cli.py`를 해당 테스트 파일명으로 바꿉니다.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_cli.py"
```

최종 코드 후보에서 전체 테스트를 한 번 실행합니다.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

문서만 변경했다면 링크, 경로, 명령 예제를 확인하고 `git diff --check`를 실행합니다. 영문과 한국어 사용자 안내는 같은 내용으로 유지합니다. 에이전트 지침, 스킬, 스킬 참고 문서는 영어로 작성합니다. 파일별 역할과 검증 절차는 [개발 규칙(영문)](docs/workbench-development.md)을 참고합니다.

## 변경 사항 제출하기

- 본인이 설정한 Git 작성자 정보와 [Conventional Commits](https://www.conventionalcommits.org/) 형식을 사용합니다.
- 비공개 설계, 개인 경로와 연락처, 빌드 결과물, 다운로드한 PDF, `runs/`, `archive/`, `profiles/local/` 같은 로컬 데이터는 제외합니다.
- 변경 내용과 실행한 검사를 설명합니다. 실패하거나 건너뛴 검사는 사유도 함께 기록합니다.

프로젝트에 포함할 목적으로 제출한 기여물에는 [Apache License 2.0](LICENSE) 제5조가 적용됩니다. 별도의 기여자 라이선스 계약은 필요하지 않습니다.
