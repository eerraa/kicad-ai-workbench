# KiCad AI Workbench 제3자 고지

[English](THIRD_PARTY_NOTICES.md) · **한국어** · [설치 안내](README.ko.md)

워크벤치 소스에는 [Apache License 2.0](LICENSE)이 적용됩니다. 외부 도구와 패키지에는 각각의 라이선스가 적용됩니다. 저장소에는 설치 절차와 의존성 선언을 포함하며, 설치 시 선택한 구성 요소를 로컬에 다운로드합니다. 버전이 고정된 도구는 [tools/lock.json](tools/lock.json), Python 패키지 요구 사항은 [pyproject.toml](pyproject.toml)에서 확인하세요.

## 외부 도구

| 구성 요소 | 라이선스 | 워크벤치에서 사용하는 방식 |
|---|---|---|
| [KiCad 10](https://www.kicad.org/) | GPL-3.0-or-later | 사용자가 별도로 설치합니다. CLI는 격리된 설정과 캐시를 사용해 `kicad-cli`와 버전이 맞는 `pcbnew` 바인딩을 사용하는 Python을 자식 프로세스로 실행합니다. |
| [kicad-happy](https://github.com/aklofas/kicad-happy) | MIT | 지정된 커밋의 압축 파일을 SHA-256으로 검증해 `tools/kicad-happy`에 설치하거나 일치하는 기존 설치본을 사용합니다. CLI는 분석 스크립트를 자식 프로세스로 실행합니다. |
| [Freerouting](https://github.com/freerouting/freerouting) | GPL-3.0 | `-WithFreerouting`을 지정하면 JAR을 다운로드하고 SHA-256을 검증합니다. 자동 배선 도구는 별도 JVM에서 실행합니다. |
| [Eclipse Temurin JRE](https://adoptium.net/) | GPL-2.0 및 Classpath 예외 | `-WithFreerouting`을 지정하면 Freerouting용 휴대용 런타임을 다운로드하고 검증합니다. |

## 직접 사용하는 Python 패키지

| 패키지 | 주 라이선스 | 용도 |
|---|---|---|
| jsonschema | MIT | 작업 요청과 PCB 명세 검증 |
| NumPy | BSD-3-Clause | 기하 계산과 지오데식 계산 |
| Shapely | BSD-3-Clause | 구리 패턴의 형상, 간격, 교차 검사 |
| pypdf | BSD-3-Clause | PDF 텍스트 추출 |
| CairoSVG | LGPL-3.0-or-later | 기본 설치에 포함하는 `[render-cairo]`. Windows에서 KiCad가 제공하는 Cairo 라이브러리로 PNG를 생성합니다. |
| kicad-tools | MIT | 선택 설치 `-WithAnalysis` 또는 `--with-analysis`, `[analysis]`. 로컬 PCB 진단과 단일 넷 배선 실험에 사용합니다. |
| PyMuPDF | AGPL-3.0 또는 Artifex 상용 라이선스 | 선택 설치 `-WithPyMuPDF` 또는 `--with-pymupdf`, `[render-pymupdf]`. PNG 출력, PDF 텍스트 추출과 쪽수 확인에 쓰는 예비 모듈입니다. |
| pytest, PyYAML | MIT | 개발 도구 `[dev]` |
| setuptools | MIT | 패키지 빌드 도구 |

## 재배포

제3자 소프트웨어를 포함한 가상 환경, 도구 모음, 설치 프로그램을 배포하기 전에 각 구성 요소의 해당 버전에 동봉된 라이선스와 고지를 확인하세요. 간접 의존성과 wheel 파일에 포함된 라이브러리도 확인해야 합니다. 예를 들어 NumPy에는 추가 라이선스가 적용되는 구성 요소가 있으며, Shapely wheel에는 LGPL-2.1이 적용되는 GEOS가 포함될 수 있습니다.

PyMuPDF는 기본 설치에서 제외됩니다. 배포하거나 네트워크 서비스에 사용할 경우 해당 AGPL-3.0 조건을 준수하거나 Artifex의 적절한 상용 라이선스를 취득하세요.
