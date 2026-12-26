# Borealis Firmware Swapper

**Vive Tracker 3.0** 및 **Valve Index Controller (좌/우)** 를 대상으로, **Docker · WSL2 · Git 설치 없이** Windows에서 최신 [Nyabsi/Borealis](https://github.com/Nyabsi/Borealis) + **Aurora FPGA** 펌웨어와 **순정 SteamVR 펌웨어** 사이를 안전하게 스왑하기 위한 비공식 Windows GUI 도구입니다.

> [!NOTE]
> **비공식 커뮤니티 도구 (Unofficial Companion Tool)**
> 본 프로젝트는 훌륭한 오픈소스 Watchman v3 펌웨어인 [Nyabsi/Borealis](https://github.com/Nyabsi/Borealis)에 대한 존중과 감사로 제작된 독립적인 서드파티 Windows GUI 도구입니다.
> `Nyabsi/Borealis` 공식 프로젝트나 메인테이너와 제휴·승인 관계가 아니며, 본 도구는 Borealis 소스를 포크/재배포하지 않고 실행 시 업스트림 GitHub에서 직접 최신 소스와 릴리스를 동기화합니다.
> 본 스왑 도구의 버그나 문의는 원본 저장소가 아닌 **이 저장소의 Issues**에 남겨 주세요.

## 주요 기능

1. **Zero-Docker / Zero-WSL2 네이티브 빌드 & 원본 커밋 업데이트 추적**
   - `Nyabsi/Borealis`는 별도 릴리스 없이 `master` 브랜치 커밋으로 업데이트되므로, GitHub Commits/Compare API로 **로컬 소스 · 기기 설치 커밋 · GitHub `master` 최신 커밋**을 자동 비교해 새 커밋 수와 변경 내역을 표시합니다.
   - 최신 **Aurora FPGA** 릴리스(`aurora-vive3.fw`, `aurora-index.fw`)도 자동 추적해 SHA-256 검증 후 내려받으며, 이미 최신 커밋의 검증된 로컬 빌드가 있으면 불필요한 재컴파일을 생략합니다.
   - 최초 1회 ARM 공식 Windows 네이티브 LLVM 툴체인(`ATfE-23.1.0-Windows-x86_64.zip`, SHA-256 검증)을 자동 설치한 뒤, Borealis `Makefile`을 동적으로 파싱해 `clang.exe` 병렬 컴파일 + `llvm-objcopy` + Watchman `.fw` 패키징을 수행합니다.
   - 커밋 타임스탬프 기반 `SOURCE_DATE_EPOCH`를 적용해 재현 가능 빌드(Reproducible Build)를 생성합니다.

2. **엄격한 단일 기기 · 단일 인스턴스 안전 인터락**
   - OS 커널 뮤텍스 기반 **단일 인스턴스 잠금**으로 여러 창 동시 실행을 차단해 프로세스 간 USB HID·플래싱·상태 파일 충돌을 원천 방지합니다 (중복 실행 시 기존 창 자동 포커스).
   - Valve(`0x28DE`), HTC(`0x0BB4`), Bigscreen(`0x35BD`) 등 **모든 SteamVR/Lighthouse USB HID 장치**를 실시간 감시합니다.
   - 다른 HMD·동글·트래커가 1대라도 함께 꽂혀 있거나 SteamVR(`vrmonitor.exe`, `vrserver.exe`)이 실행 중이면 플래싱 버튼을 강제 잠금합니다.
   - `R_VERSION (0x05)` HWID로 **Vive Tracker 3.0 (`0x840201xx`)** 과 **Valve Index Controller (`0x1108~0x110F`, 좌/우손)** 를 자동 식별해 잘못된 보드/FPGA 파일(`CB132` vs `BG121`) 플래싱을 원천 차단합니다.

3. **설치된 펌웨어 상태 확인 & 해시(CRC-32) 버전 검증**
   - USB HID 콘솔(`info`, `flash_info`, `schedule beams`, `battery`)과 부팅 로그를 읽어 **Borealis vs 순정**, **Aurora FPGA 적용 여부(`FPGA: Borealis design 2`)**, **무선 라디오 펌웨어(순정 Valve/HTC Watchman vs `openhouse` Doorman `0x6A0000xx`)**, **온플래시 `application` / `ice40_image` CRC-32**를 검증합니다.
   - `application` 파티션의 CRC-32는 로컬 빌드 `firmware.bin` CRC-32와 1:1 매칭되어 정확한 Git 커밋 버전까지 표시합니다.

4. **순정 ↔ Borealis+Aurora 원클릭 안전 스왑 (Fail-Closed)**
   - Windows 레지스트리 및 `libraryfolders.vdf`에서 SteamVR 설치 경로, `lighthouse_watchman_update.exe`, 순정 `.fw` 파일을 자동 탐색하며, **SAMG55 Cortex-M4 벡터 테이블 · 단일 푸터 · 보드별 명시 매칭 · FPGA 패키지(`CB132` vs `BG121`)** 를 엄격 검증합니다.
   - SteamVR에 순정 `.fw`가 포함되지 않은 기기(예: **Vive Tracker 3.0**)를 위해 GUI 내 **`순정 펌웨어 다운로드 (Nyabsi 덤프)`** 버튼을 제공합니다. Borealis 공식 Wiki에 안내된 [Nyabsi/lighthouse_flash_dumps](https://github.com/Nyabsi/lighthouse_flash_dumps)의 **고정 커밋 SHA 및 파일별 SHA-256 검증 + 구조 이중 검증**을 거쳐 `stock-firmware/`에 캐시하며, 수동 `.fw` 선택도 그대로 지원합니다.
   - 스왑 전 트래커 고유 캘리브레이션(`stored_conf`)을 `backups/` 폴더에 **필수 원자적 백업**(실패 시 플래싱 중단)하고, 스왑 후 무결성 유지 여부를 재검증합니다.
   - **방향별 안전 2단계 순서**:
     - **Borealis 적용**: `Borealis Application 선행 → 정상 부팅/HWID/CRC-32 검증 → Aurora iCE40` (부트로더 복구에서 기종을 오선택해도 Borealis의 `BOARD_ACCEPTS()`가 핀·FPGA 구동 전 부트로더로 안전 복귀해 잘못된 FPGA 플래싱을 원천 차단)
     - **순정 롤백**: `Stock iCE40 선행 → HWID 검증 → Stock Application → 사후 CRC-32 & 캘리브레이션 검증` (미확인 Bootloader 기기의 맹목적 순정 롤백 차단)

5. **자체 프로그램 최신 버전 알림 & 원클릭 자동 업데이트**
   - 실행 시 및 상단 **`업데이트 확인`** 버튼 클릭 시 GitHub Releases에서 `BorealisSwapper` 새 버전을 자동 확인해 상단 알림 바와 릴리스 노트를 표시합니다.
   - Windows 단일 실행 파일(`BorealisSwapper.exe`)로 실행 중일 때 `SHA256SUMS.txt` 및 GitHub 자산 다이제스트 이중 SHA-256 검증 + PE 헤더 검증을 거친 뒤, 기존 프로세스 종료 대기 → 원자적 교체(실패 시 `.old` 자동 롤백) → 새 버전 자동 재시작까지 안전하게 수행합니다.

## 다운로드 (GitHub Releases)

* **Releases** 탭에서 최신 버전의 `BorealisSwapper.exe`, `SHA256SUMS.txt`, 그리고 소스 코드(`.zip` / `.tar.gz`)를 받을 수 있습니다.
* 새 버전 태그(`v*`, 예: `v0.1.0`)를 푸시하면 [build-windows.yml](.github/workflows/build-windows.yml) GitHub Actions가 단위 테스트 실행 후 `BorealisSwapper.exe`와 `SHA256SUMS.txt`를 빌드해 Release에 자동 첨부합니다.
  * `-poc`, `-alpha`, `-beta`, `-rc` 등 하이픈이 포함된 태그는 자동으로 **Pre-release**로 게시됩니다.

## Windows에서 개발 실행 / 단일 EXE 빌드

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e .

# GUI 실행
python -m borealis_swapper

# 테스트 실행
pytest -v

# 단일 Windows EXE 생성 (dist\BorealisSwapper.exe)
pyinstaller --clean --noconfirm borealis_swapper.spec
```

## 데이터 저장 위치
* Windows: `%LOCALAPPDATA%\BorealisSwapper\` (소스, ATfE 툴체인, Aurora FPGA, 빌드 산출물, 캘리브레이션 백업, `state.json`)
* 환경변수 `BOREALIS_SWAPPER_HOME`으로 경로 변경 가능

## 감사의 말 (Credits & Acknowledgments)
* **[Nyabsi/Borealis](https://github.com/Nyabsi/Borealis)** (MPL-2.0) — 오픈소스 Watchman v3 펌웨어, Aurora FPGA 절전 설계, 펌웨어 포맷 및 HID 프로토콜의 원저작자.
* **[Arm Toolchain for Embedded (ATfE)](https://github.com/arm/arm-toolchain)** — Windows 네이티브 ARM LLVM 크로스 컴파일러.
* **Valve SteamVR** — Watchman v3 플래싱 도구(`lighthouse_watchman_update`).

## 주의사항 & 라이선스
* 본 도구는 하드웨어 펌웨어 플래싱을 수행합니다. 사용 전 안내되는 단일 기기 연결 및 캘리브레이션 백업 절차를 반드시 확인하세요. 모든 하드웨어 플래싱에 따른 책임은 사용자 본인에게 있습니다.
* 라이선스: [MPL-2.0](LICENSE)
