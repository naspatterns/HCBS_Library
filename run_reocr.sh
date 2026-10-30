#!/bin/bash
# run_reocr.sh — 재OCR 에이전트 wrapper (Phase 3: Vision 라우트)
#
# 사용법:  nohup bash run_reocr.sh > /dev/null &
# 종료:    pkill -f run_reocr.sh
#
# - 에이전트가 죽으면 30초 후 재시작
# - 큐가 소진되어 정상 종료(exit 0)하면 wrapper도 종료
# - 로그: data/reocr_agent.console.log

set -uo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$PROJECT_DIR/data/reocr_agent.console.log"
VENV="$PROJECT_DIR/.venv/bin/activate"

# Drive 마운트 대기 (최대 5분)
WAIT=0
until [ -f "$PROJECT_DIR/indexer/reocr_agent.py" ] || [ "$WAIT" -ge 300 ]; do
    sleep 10; WAIT=$((WAIT + 10))
done
[ -f "$PROJECT_DIR/indexer/reocr_agent.py" ] || exit 1

cd "$PROJECT_DIR"
source "$VENV"

CRASH_RESTART_DELAY=30
ATTEMPT=0

while true; do
    ATTEMPT=$((ATTEMPT + 1))
    TS="$(date '+%Y-%m-%dT%H:%M:%S')"
    echo "" | tee -a "$LOG"
    echo "[$TS] === run_reocr.sh: round #$ATTEMPT ===" | tee -a "$LOG"

    set +e
    python -u indexer/reocr_agent.py 2>&1 | tee -a "$LOG"
    EXIT_CODE=${PIPESTATUS[0]}
    set -e

    TS="$(date '+%Y-%m-%dT%H:%M:%S')"
    if [ "$EXIT_CODE" -eq 0 ]; then
        echo "[$TS] 큐 소진 — 재OCR 완료. wrapper 종료." | tee -a "$LOG"
        break
    else
        echo "[$TS] 에이전트 종료 (exit $EXIT_CODE). ${CRASH_RESTART_DELAY}초 후 재시작..." | tee -a "$LOG"
        sleep "$CRASH_RESTART_DELAY"
    fi
done
