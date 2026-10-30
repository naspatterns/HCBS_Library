#!/bin/bash
# run_ocr.sh — OCR 에이전트 무한 루프 wrapper (pass 3: continuous-recovery)
#
# 사용법:
#   nohup bash run_ocr.sh > /dev/null &
#
# - 에이전트가 죽으면 30초 후 자동 재시작
# - 에이전트가 정상 완료(exit 0)되어도 1시간 후 다시 시작 (Drive 캐시 보강 + 재시도)
# - 종료하려면: pkill -f run_ocr.sh
#
# 매 라운드마다 sidecar 보유 파일은 즉시 ALREADY_DONE 스킵되므로 효율적.

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$PROJECT_DIR/data/ocr_agent.console.log"
VENV="$PROJECT_DIR/.venv/bin/activate"

# 부팅 직후 Google Drive for Desktop이 마운트될 때까지 대기 (최대 5분)
# 심볼릭 링크(/Users/jibak/HCBS_Library)가 유효한지 확인하는 것으로 대체
WAIT=0
until [ -f "$PROJECT_DIR/indexer/ocr_agent.py" ] || [ "$WAIT" -ge 300 ]; do
    sleep 10
    WAIT=$((WAIT + 10))
done
if [ ! -f "$PROJECT_DIR/indexer/ocr_agent.py" ]; then
    echo "[$(date '+%Y-%m-%dT%H:%M:%S')] Drive 마운트 실패 (indexer 접근 불가) — 재시도 대기" >&2
    exit 1
fi

cd "$PROJECT_DIR"
source "$VENV"

CRASH_RESTART_DELAY=30      # 비정상 종료 후 재시작 대기
ROUND_INTERVAL=3600         # 정상 완료 후 다음 라운드까지 대기 (1시간)
ATTEMPT=0

while true; do
    ATTEMPT=$((ATTEMPT + 1))
    TS="$(date '+%Y-%m-%dT%H:%M:%S')"
    echo "" | tee -a "$LOG"
    echo "[$TS] === run_ocr.sh: round #$ATTEMPT (pass 3 continuous) ===" | tee -a "$LOG"

    # Pass 3: workers=1, timeout=7200, max_ocr_mb=1500 (from config.yaml)
    set +e
    python -u indexer/ocr_agent.py \
        --sort-by-size \
        2>&1 | tee -a "$LOG"
    EXIT_CODE=${PIPESTATUS[0]}
    set -e

    TS="$(date '+%Y-%m-%dT%H:%M:%S')"
    if [ "$EXIT_CODE" -eq 0 ]; then
        echo "[$TS] 라운드 #$ATTEMPT 정상 완료. ${ROUND_INTERVAL}초(1시간) 후 다음 라운드 시작..." | tee -a "$LOG"
        sleep "$ROUND_INTERVAL"
    else
        echo "[$TS] 에이전트 종료 (exit $EXIT_CODE). ${CRASH_RESTART_DELAY}초 후 재시작..." | tee -a "$LOG"
        sleep "$CRASH_RESTART_DELAY"
    fi
done
