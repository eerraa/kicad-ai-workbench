# 데이터시트 출처와 캐시

[English](README.md) · **한국어** · [워크벤치](../README.ko.md)

[`sources.json`](sources.json)은 `kai datasheets <RUN>`이 참조하는 제조사의 공개 URL 목록입니다. 비공개 출처와 다운로드한 PDF는 이 저장소에 추가하지 않습니다.

`kai doctor --quick`의 `paths.datasheets_cache`에서 캐시 위치를 확인합니다. 포터블 배포판은 `<release-root>/.kai-state/datasheets/`, Git 작업 폴더는 `<data_root.path>/datasheets/`를 사용합니다. PDF, `manifest.json`, PC별 추가 목록인 `sources.json`, `.pdftext-cache/`는 여기에 둡니다. 캐시를 정리하기 전에 직접 등록한 PDF를 백업합니다.

수동 등록과 캐시 관리 방법은 [데이터시트 절차(영문)](../skills/kicad-verify-route/references/datasheets.md)를 참고합니다.
