#!/bin/bash
# run_incremental_index.sh — 증분 인덱싱 wrapper (cron 호출용)
#
# 매시간 cron에서 실행되어, OCR 에이전트가 새로 만든 사이드카를
# search.sqlite에 추가한다. 이미 인덱스에 있는 drive_id는 자동 스킵.
#
# 사용법 (cron):
#   17 * * * * /path/to/run_incremental_index.sh >> data/incremental_index.log 2>&1
#
# 출력은 항상 로그에 append (cron 환경에서 stdout/stderr 모두 보존).

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$PROJECT_DIR/data/incremental_index.log"

cd "$PROJECT_DIR"

TS="$(date '+%Y-%m-%dT%H:%M:%S')"
echo "" >> "$LOG"
echo "[$TS] === incremental index run ===" >> "$LOG"

# system Python is fine — only stdlib + sqlite3
/usr/bin/python3 indexer/build_search.py --incremental >> "$LOG" 2>&1

TS="$(date '+%Y-%m-%dT%H:%M:%S')"
echo "[$TS] === done ===" >> "$LOG"
