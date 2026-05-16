#!/bin/bash
# run_ocr.sh — OCR 에이전트 자동 재시작 wrapper
#
# 사용법:
#   nohup bash run_ocr.sh > /dev/null &
#
# 에이전트가 어떤 이유로든 종료되면 30초 후 자동 재시작.
# 정상 완료(exit 0)이면 멈춤.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$PROJECT_DIR/data/ocr_agent.console.log"
VENV="$PROJECT_DIR/.venv/bin/activate"

cd "$PROJECT_DIR"
source "$VENV"

RESTART_DELAY=30
ATTEMPT=0

while true; do
    ATTEMPT=$((ATTEMPT + 1))
    TS="$(date '+%Y-%m-%dT%H:%M:%S')"
    echo "" | tee -a "$LOG"
    echo "[$TS] === run_ocr.sh: attempt #$ATTEMPT ===" | tee -a "$LOG"

    # 에이전트 실행 (stdout+stderr → LOG에 append)
    set +e
    python -u indexer/ocr_agent.py \
        --skip-failed-transient \
        --sort-by-size \
        --workers 2 \
        2>&1 | tee -a "$LOG"
    EXIT_CODE=${PIPESTATUS[0]}
    set -e

    TS="$(date '+%Y-%m-%dT%H:%M:%S')"
    if [ "$EXIT_CODE" -eq 0 ]; then
        echo "[$TS] OCR 전체 완료 (exit 0). 종료합니다." | tee -a "$LOG"
        break
    fi

    echo "[$TS] 에이전트 종료 (exit $EXIT_CODE). ${RESTART_DELAY}초 후 재시작..." | tee -a "$LOG"
    sleep "$RESTART_DELAY"
done
