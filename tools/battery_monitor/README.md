# Borealis Battery Monitor

SteamVR 무선 트래커·컨트롤러·HMD의 실시간 배터리 모니터링과, **Borealis 펌웨어** 기기의 유선 USB 충전 전류 적산 기반 **배터리 건강도(SoH) · 웨어율 추정**을 위한 독립 Windows 트레이 유틸리티입니다.

> **기존 `BorealisSwapper.exe`와 완전 분리된 독립 실행 도구입니다.**
> - 별도 실행 파일(`BorealisBatteryMonitor.exe`), 별도 단일 인스턴스 뮤텍스, 별도 데이터 폴더(`%LOCALAPPDATA%\BorealisBatteryMonitor\`)를 사용합니다.
> - 유선 USB HID 경로는 **읽기 전용(`R_VERSION`, `stored_conf`, `info`, `battery`)** 으로만 동작하며, 부트로더 전환(`0x16`)이나 플래시 쓰기 기능 자체를 포함하지 않습니다.
> - `BorealisSwapper.exe`나 SteamVR·플래싱 도구가 실행되거나 Bootloader(`28DE:2301`) 기기가 감지되면 즉시 USB HID 폴링을 자동 양보(일시정지)합니다.

## 주요 기능

1. **자동 모드 전환 (Windows 트레이 상주)**
   - **무선 OpenVR 모드 (SteamVR 실행 중):** `VRApplication_Background`로 SteamVR에 자동 연결해 무선 트래커·인덱컨·HMD의 잔량(`%`), 충전 여부, 트래킹 상태를 기록합니다. SteamVR 종료 이벤트(`VREvent_Quit`)를 받으면 즉시 연결을 해제합니다.
   - **유선 Borealis 충전 측정 모드 (SteamVR 종료 & Swapper 미실행):** PC USB에 연결된 Watchman v3 기기(유선 HMD 자동 제외)에서 `battery` 콘솔의 `mV` / `mA`를 3초 간격으로 읽어 사다리꼴 적분(쿨롱 카운팅)으로 **실투입 용량(`mAh`/`Wh`)** 과 **추정 만충 용량 · 건강도(SoH %) · 웨어율(%)** 을 계산합니다.
   - **안전 자동 일시정지 (`PAUSED`):** `BorealisSwapper.exe` (및 개발 실행 뮤텍스), `lighthouse_watchman_update.exe`, `lighthouse_console.exe`, Bootloader 기기 감지 시 유선 USB 폴링을 즉시 중단합니다.

2. **장기 배터리 건강도 · 소프트웨어 사이클 추적 (SQLite WAL)**
   - **소프트웨어 누적 사이클:** 하드웨어 연료계(`BQ27421` 등)가 지원하지 않는 사이클 카운터를 대신해, 비충전 방전 구간의 `%` 소모량을 시리얼별로 누적합니다(`누적 100% 방전 = 1.00 사이클`).
   - **방전 속도(`%/h`) & 예상 남은 시간:** 최근 방전 구간 선형 회귀로 실시간 소모 속도와 잔여 시간을 계산합니다.
   - **동종 기기 소모 속도 비교:** 같은 기종 트래커/컨트롤러 간 평균 `%/h`를 중앙값 대비 비교해 열화 의심 개체를 자동 판별합니다.
   - **조기 꺼짐(전압 강하) 자동 감지:** SteamVR 실행 중 잔량 `15%` 이상에서 갑자기 연결이 끊기고 `90초` 이상 돌아오지 않으면 열화 의심 이벤트로 기록합니다(정상 SteamVR 종료 시 자동 취소).
   - **CSV 내보내기:** 전체 세션 요약 및 개별 세션의 원시 타임스탬프 샘플을 CSV로 내보낼 수 있습니다.

## 기종별 기본 설계 용량 (건강도/웨어율 계산 기준)

| 기기 | 설계 용량 | 공칭 전압 | 설계 에너지 |
| --- | ---: | ---: | ---: |
| Valve Index Controller | 1100 mAh | 3.8 V | 4.18 Wh |
| HTC VIVE Tracker 3.0 | 740 mAh | 3.85 V | 2.85 Wh |
| HTC VIVE Tracker (2018 / 2.0) | 740 mAh | 3.85 V | 2.85 Wh |

*(기타 기종이나 교체 배터리는 **건강도 · 사이클 → 별명 · 설계용량 편집**에서 직접 지정할 수 있습니다.)*

## Windows에서 개발 실행 / 단일 EXE 빌드

```powershell
cd tools\battery_monitor
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e .

# GUI 실행 (트레이 최소화 시작: --minimized)
python -m battery_monitor

# 단위 테스트 실행
pytest -v

# 단일 Windows EXE 생성 (dist\BorealisBatteryMonitor.exe)
pyinstaller --clean --noconfirm battery_monitor.spec
```

## 데이터 저장 위치
- Windows: `%LOCALAPPDATA%\BorealisBatteryMonitor\` (`battery.db`, `settings.json`, `exports/`)
- 환경변수 `BOREALIS_BATTERY_HOME`으로 경로 변경 가능
