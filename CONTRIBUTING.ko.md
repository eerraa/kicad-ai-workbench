# KiCad AI Workbench 기여 안내

[English](CONTRIBUTING.md) · **한국어** · [설치 안내](README.ko.md) · [보안 정책](SECURITY.ko.md)

## 개발 환경 준비하기

Git 작업 폴더의 기능 브랜치나 별도 워크트리에서 개발합니다. 기존 설치본과 전역 스킬 링크를 유지합니다. 테스트, 워크플로와 `package_release.py`는 [소스 저장소](https://github.com/eerraa/kicad-ai-workbench)에 있습니다. 테스트 원본은 테스트 데이터 루트 밖에 둡니다. WSL을 포함해 Windows와 Linux는 각자 Git 작업 폴더와 `.venv`를 사용합니다.

- **Windows** — [설치 안내](README.ko.md#windows에-설치하기)를 따릅니다. 로컬 PCB 진단에는 `-WithAnalysis`, C11 커널에는 `-WithNative`, Freerouting 테스트에는 `-WithFreerouting`을 추가합니다. 새 환경의 설치 검증은 [Windows CI](https://github.com/eerraa/kicad-ai-workbench/blob/main/.github/workflows/ci.yml)를 참고합니다.
- **Linux** — 작업 폴더에서 `sh setup.sh --with-analysis`를 실행합니다. 지원 범위에 맞는 검사 목록은 [Linux CI](https://github.com/eerraa/kicad-ai-workbench/blob/main/.github/workflows/linux.yml)에 있습니다. Windows 전체 검사에는 운영체제 전용 작업이 포함됩니다.

## 변경 사항 검증하기

버그를 수정하기 전에 문제를 재현하는 회귀 테스트를 추가합니다. 테스트용으로 만든 데이터나 [공개 예제](examples/two-resistor/README.ko.md)를 사용합니다. ERC, DRC, 변경 채택 검사와 `VERIFIED`에 필요한 근거 요건은 그대로 유지합니다.

개발 중에는 변경한 부분의 테스트를 실행합니다. 아래 `test_cli.py`를 해당 테스트 파일명으로 바꿉니다.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_cli.py"
```

Windows에서는 최종 코드 후보에서 전체 테스트를 한 번 실행합니다.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests
```

문서만 변경했다면 아래 문서 검사와 `git diff --check`를 실행하고 명령 예제를 확인합니다. 영문과 한국어 사용자 안내는 같은 내용으로 유지합니다. 에이전트 지침, 스킬과 스킬 참고 문서는 영어로 작성합니다. 절차별 담당 문서와 검토 요건은 [개발 규칙(영문)](docs/workbench-development.md)을 참고합니다.

```powershell
.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -p "test_skill_contract.py"
```

```sh
.venv/bin/python -X utf8 -m unittest discover -s tests -p 'test_skill_contract.py'
```

## 포터블 릴리스 만들기

미커밋 변경이 없는 Git 작업 폴더를 사용합니다. `pyproject.toml`과 `src/kai/__init__.py`의 버전을 맞추고 두 언어의 변경 기록을 갱신합니다. 저장소 루트에서 `python package_release.py --output ../release.zip`처럼 새 출력 파일을 지정합니다. Linux에서는 `python3`를 사용합니다. 빌더는 커밋된 HEAD의 공개 파일만 읽습니다. 로컬 데이터, 개발용 테스트, CI 파일은 제외합니다. 배포판에서도 안내를 읽을 수 있도록 개발 자료는 GitHub 링크로 연결합니다.

ZIP 주석을 `git rev-parse HEAD`와 대조하고 SHA-256을 기록한 뒤 별도 폴더에 압축을 풀어 [설치 안내](README.ko.md#실행기와-운영체제별-지원-범위)에 따라 검사합니다. Linux의 `python3 tests/portable_smoke.py`는 네트워크를 사용해 설치, 검사와 폴더 이동을 검증합니다. 승인된 커밋으로 만든 배포 파일을 검토한 뒤 그 파일만 게시합니다. 사용 중인 설치 폴더는 비공개로 유지합니다.

## 변경 사항 제출하기

- 본인이 설정한 Git 작성자 정보와 [Conventional Commits](https://www.conventionalcommits.org/) 형식을 사용합니다.
- 비공개 설계, 개인 경로와 연락처, 빌드 결과물, 다운로드한 PDF, `runs/`, `archive/`, `profiles/local/` 같은 로컬 데이터는 제외합니다.
- 변경 내용과 실행한 검사를 설명합니다. 실패하거나 건너뛴 검사는 사유도 함께 기록합니다.

프로젝트에 포함할 목적으로 제출한 기여물에는 [Apache License 2.0](LICENSE) 제5조가 적용됩니다. 별도의 기여자 라이선스 계약은 필요하지 않습니다.
