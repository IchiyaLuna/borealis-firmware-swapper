# Borealis Firmware Swapper

**Vive Tracker 3.0**, **Vive Tracker 2.0 (2018)** 및 **Valve Index Controller (좌/우)** 를 대상으로, **Docker · WSL2 · Git 설치 없이** Windows에서 최신 [Nyabsi/Borealis](https://github.com/Nyabsi/Borealis) + 절전 **iCE40 FPGA (Aurora / Valve CB132 v2.26)** 펌웨어와 **순정 SteamVR 펌웨어** 사이를 안전하게 스왑하기 위한 비공식 Windows GUI 도구입니다.

> [!NOTE]
> **비공식 커뮤니티 도구 (Unofficial Companion Tool)**
> 본 프로젝트는 훌륭한 오픈소스 Watchman v3 펌웨어인 [Nyabsi/Borealis](https://github.com/Nyabsi/Borealis)에 대한 존중과 감사로 제작된 독립적인 서드파티 Windows GUI 도구입니다.
> `Nyabsi/Borealis` 공식 프로젝트나 메인테이너와 제휴·승인 관계가 아니며, 본 도구는 Borealis 소스를 포크/재배포하지 않고 실행 시 업스트림 GitHub에서 직접 최신 소스와 릴리스를 동기화합니다.
> 본 스왑 도구의 버그나 문의는 원본 저장소가 아닌 **이 저장소의 Issues**에 남겨 주세요.

## 주요 기능

1. **Zero-Docker / Zero-WSL2 네이티브 빌드 & 원본 커밋 업데이트 추적**
   - `Nyabsi/Borealis` `master` 브랜치 커밋을 GitHub Commits/Compare API로 추적해 **로컬 소스 · 기기 설치 커밋 · GitHub `master` 최신 커밋**을 자동 비교하고 새 커밋 수와 변경 내역을 표시합니다. 최신 `master` 커밋이 네이티브 빌드에 실패할 경우 감사·검증된 기준 커밋(`VERIFIED_BOREALIS_COMMIT`)으로 자동 안전 폴백하며, 일일 카나리 CI([upstream-canary.yml](.github/workflows/upstream-canary.yml))로 업스트림 호환성을 상시 점검합니다.
   - 최신 **Aurora FPGA** 릴리스([Nyabsi/Aurora](https://github.com/Nyabsi/Aurora), `aurora-vive3.fw`, `aurora-index.fw`, 및 VIVE Tracker 2.0 TS4231 절전용 미패치 순정 `ice40cm_hdk_20181219v2_26.fw` / 레거시 `aurora-vive2` 호환)도 보드별 독립 검증(특정 보드 검증 실패 시 해당 보드만 격리) 및 SHA-256 검증 후 내려받으며, 이미 최신 커밋의 검증된 로컬 빌드가 있으면 불필요한 재컴파일을 생략합니다.
   - 최초 1회 ARM 공식 Windows 네이티브 LLVM 툴체인(`ATfE-23.1.0-Windows-x86_64.zip`, SHA-256 검증)을 자동 설치한 뒤, Borealis `Makefile`을 동적으로 파싱해 `clang.exe` 병렬 컴파일 + `llvm-objcopy` + Watchman `.fw` 패키징을 수행합니다.
   - 커밋 타임스탬프 기반 `SOURCE_DATE_EPOCH`를 적용해 재현 가능 빌드(Reproducible Build)를 생성합니다.

2. **다중 기기 공존 지원 · 선별 스왑 안전 인터락 (Issue #8 원천 차단)**
   - OS 커널 뮤텍스 기반 **단일 인스턴스 잠금**으로 여러 창 동시 실행을 차단해 프로세스 간 USB HID·플래싱·상태 파일 충돌을 원천 방지합니다 (중복 실행 시 기존 창 자동 포커스).
   - Watchman 무선 동글(`28DE:2101`/`2102`), Doorman 동글(`6767:0727`), 유선 VR 헤드셋(HMD), 그리고 여러 대의 트래커·컨트롤러를 **모두 꽂아 둔 채로** 원하는 기기 1대를 선택해 안전하게 스왑할 수 있습니다.
   - `28DE:2300`을 공유하는 유선 HMD(Bigscreen Beyond 2e, Pimax Dream Air 등)는 `stored_conf`의 `device_class == "hmd"` 및 HWID 검증으로 **자동 보호 잠금**되며, 콘솔 간섭 없는 비간섭 경량 스캔만 수행합니다.
   - **다중 기기 선별 스왑 안전 불변조건 (Fail-Closed)**:
     - SteamVR(`vrmonitor.exe`, `vrserver.exe`, `vrservice.exe`, `vrwebhelper.exe`), `openhouse-*`, `monado-service`, `doorman-dongle-manager` 등 경합 프로세스 실행 시 또는 프로세스 조회 실패 시 플래싱을 강제 차단합니다.
     - 정상 기기 스왑 시작 시 이미 `Bootloader(28DE:2301)` 기기가 1대라도 존재하면 차단하고, 선택한 기기의 HID 제어 경로에만 직접 부트로더 전환(`R_COMMAND=2`)을 전송합니다 (다중 `28DE:2300` 공존 시 시리얼 없는 `-bw3` 절대 금지).
     - `-mw3 --via-bootloader` 실행 직전 PC 전체 `28DE:2301`이 **정확히 1대뿐**이며 고유 시리얼 일치 또는 **차분 토폴로지 증명**(대상 소실 + 비대상 `2300` 전원 유지)이 성립할 때만 플래싱을 진행합니다.
   - `R_VERSION (0x05)` HWID로 **Vive Tracker 3.0 (`0x840201xx`, TS4631)**, **Vive Tracker 2.0 (2018, `0x840200xx`, TS4231)**, **Valve Index Controller (`0x1108~0x110F`, 좌/우손)** 를 자동 식별해 잘못된 보드/FPGA 파일(`CB132` vs `BG121`, 3.0용 `BRLS` 패치 FPGA vs 2.0용 미패치 순정 `v2.26` FPGA) 플래싱을 원천 차단합니다.

3. **소비자 친화적 카드 UI · 포커스 진행 화면 & 엔지니어용 고급 진단 분리**
   - **홈 화면**: 연결된 기기별 카드에서 **기기명 · 시리얼 · 현재 펌웨어 상태(Borealis+Aurora / 업데이트 여부 / 순정 / Bootloader) · 라디오 상태(Doorman/순정 유지) · 배터리/절전**을 한눈에 확인하고, 원하는 카드를 골라 **`Borealis 절전 펌웨어 적용`** 또는 **`순정 SteamVR로 되돌리기`** 버튼으로 바로 진행할 수 있습니다.
   - 펌웨어가 아직 준비되지 않았더라도 클릭 한 번으로 **펌웨어 준비 중(아직 기기에 기록하지 않음)** → **플래싱 진행 중(USB 분리 금지 · 실시간 `%` 진행률)** 포커스 화면으로 자연스럽게 이어지며, 완료 후 **`다른 기기 이어서 스왑`** 버튼으로 다음 트래커를 즉시 진행할 수 있습니다.
   - **고급 · 진단 화면**: `HWID`, 온플래시 `application` / `ice40_image` CRC-32, Git 커밋 변경 내역, SteamVR 경로 지정, 수동 `.fw` 파일 선택, 캘리브레이션 수동 백업, 상세 콘솔 로그 등 모든 엔지니어링 기능을 그대로 제공합니다.

4. **순정 ↔ Borealis+Aurora 원클릭 안전 스왑 (Fail-Closed)**
   - Windows 레지스트리(`HKCU`/`HKLM`) 및 `libraryfolders.vdf`에서 SteamVR 설치 경로(비표준 드라이브 포함), `lighthouse_watchman_update.exe`, 그리고 HWID 엔트리 단위 `.vrfirmware` 매니페스트 파싱으로 순정 `.fw` 파일을 자동 탐색하며, **SAMG55 Cortex-M4 벡터 테이블 · 단일 푸터 · 보드별 명시 매칭 · FPGA 패키지(`CB132` vs `BG121`)** 를 엄격 검증합니다.
   - **Vive Tracker 2.0 (2018)** 순정 펌웨어(`0x84020006`: `watchmanv3_app_20181109_v1541806442.fw` + `watchmanv3_fpga_20180123_v2_19.fw`)는 로컬 SteamVR에서 자동 탐색되며, SteamVR에 순정 `.fw`가 포함되지 않은 기기(**Vive Tracker 3.0**, **Index Controller** 보조)를 위해 [Nyabsi/lighthouse_flash_dumps](https://github.com/Nyabsi/lighthouse_flash_dumps)의 **고정 커밋 SHA 및 파일별 SHA-256 검증 + 구조 이중 검증**을 거친 원클릭 순정 펌웨어 다운로드를 지원합니다 (모든 기종에서 SteamVR 폴더 수동 지정 및 개별 `.fw` 수동 선택 가능).
   - 스왑 전 트래커 고유 캘리브레이션(`stored_conf`)을 스트림 재시도(`0x10`→`0x11`)와 함께 `backups/` 폴더에 **필수 원자적 백업**(실패 시 플래싱 중단)하고, 스왑 후 무결성 유지 여부를 재검증합니다.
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

## 컴패니언 도구: Borealis Battery Monitor (독립 실행 앱)
* **[tools/battery_monitor/](tools/battery_monitor/README.md)** — `BorealisSwapper.exe`와 완전히 분리된 독립 Windows 트레이 배터리 모니터링 유틸리티(`BorealisBatteryMonitor.exe`)입니다.
  * **무선 OpenVR 모니터링:** SteamVR 실행 중 무선 연결된 트래커·인덱컨·HMD의 잔량(`%`), 방전 속도(`%/h`), 예상 잔여 시간, 소프트웨어 누적 사이클, 조기 꺼짐 징후 및 동종 기기 소모 편차를 SQLite DB에 장기 기록합니다.
  * **유선 Borealis 충전 웨어율 적산:** SteamVR 종료 후 USB로 충전 중인 Borealis 기기의 읽기 전용 `battery` 콘솔(`mV`/`mA`)을 적분해 추정 만충 용량(`mAh`)과 건강도(SoH % / 웨어율 %)를 자동 계산합니다.
  * **충돌 방지 & 분리 배포:** `BorealisSwapper.exe`나 플래싱 도구/Bootloader(`28DE:2301`) 감지 시 USB HID 폴링을 즉시 양보하며, 전용 워크플로우([build-battery-monitor.yml](.github/workflows/build-battery-monitor.yml))와 독립 태그(`battery-v*`)로 빌드·배포됩니다.

## 감사의 말 (Credits & Acknowledgments)
* **[Nyabsi/Borealis](https://github.com/Nyabsi/Borealis)** & **[Nyabsi/Aurora](https://github.com/Nyabsi/Aurora)** (MPL-2.0) — 오픈소스 Watchman v3 펌웨어, Aurora FPGA 절전 설계, 펌웨어 포맷 및 HID 프로토콜의 원저작자.
* **[Arm Toolchain for Embedded (ATfE)](https://github.com/arm/arm-toolchain)** — Windows 네이티브 ARM LLVM 크로스 컴파일러.
* **Valve SteamVR** — Watchman v3 플래싱 도구(`lighthouse_watchman_update`).

## 주의사항 & 라이선스
* 본 도구는 하드웨어 펌웨어 플래싱을 수행합니다. 사용 전 안내되는 대상 기기 확인, 안전 인터락 상태, 캘리브레이션 자동 백업 절차를 반드시 확인하세요. 모든 하드웨어 플래싱에 따른 책임은 사용자 본인에게 있습니다.
* 라이선스: [MPL-2.0](LICENSE)
