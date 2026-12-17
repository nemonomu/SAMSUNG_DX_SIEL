#!/usr/bin/env bash
# Run from any directory. Only "insert" commits data.
set -euo pipefail
umask 077
export TZ=Asia/Kolkata
cd -- "$(dirname -- "$0")/.."
root=$PWD
mode=${1-check}
db_flags=()
case "$mode" in
    check|no-db) ;;
    dry-run) db_flags=(--db-insert --db-dry-run) ;;
    insert) db_flags=(--db-insert --real-batch-id) ;;
    *) echo "Usage: $0 [check|no-db|dry-run|insert]" >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo "Unexpected extra arguments" >&2; exit 2; fi

read -r -a products <<< "${FPKT_PRODUCTS-tv hhp ref ldy}"
if (( ${#products[@]} == 0 )); then echo "Empty FPKT_PRODUCTS" >&2; exit 2; fi
declare -A seen=()
for product in "${products[@]}"; do
    case "$product" in
        tv|hhp|ref|ldy) ;;
        *) echo "Unknown product: $product" >&2; exit 2 ;;
    esac
    if [[ ${seen[$product]:-} ]]; then echo "Duplicate product: $product" >&2; exit 2; fi
    seen[$product]=1
done

# All wrappers share one lock, including during updates and cleanup.
mkdir -p fpkt_api/test_output
pull=${_FPKT_PULL_STATUS:-skipped}
if [[ $pull != success ]]; then
    exec 9>fpkt_api/test_output/.fpkt_api.lock
fi
flock -n 9 || { echo "Cannot acquire FPKT lock. Check for another run." >&2; exit 3; }

if [[ $mode != check && ${FPKT_SKIP_GIT_PULL:-0} != 1 && $pull == skipped ]]; then
    if GIT_TERMINAL_PROMPT=0 git pull --ff-only; then
        # Reopen the updated file. Inherit the same locked file descriptor.
        export _FPKT_PULL_STATUS=success
        exec bash "$root/schedule/fpkt_api_run_all.sh" "$mode"
    fi
    pull=failed
    echo "git pull failed; continuing with local revision" >&2
fi

run_dir="$root/fpkt_api/test_output/ops_all_$(date +%Y%m%d_%H%M%S_%3N)"
mkdir -- "$run_dir"
log="$run_dir/run_console.log"
exec > >(tee -a "$log") 2>&1
echo "[fpkt] mode=$mode products=${products[*]} git_pull=$pull log=$log"
git rev-parse HEAD > "$run_dir/git_commit.txt" || echo "[fpkt] Git revision unavailable"

python="$root/.venv/bin/python"
api_dir="${FPKT_API_DIR:-$root/../siel_logs/api}"
[[ -x $python ]] || { echo "Missing virtualenv: $python"; exit 4; }
"$python" -m py_compile fpkt_api/ops_test.py insert_test_retail_com.py
"$python" fpkt_api/ops_test.py --help >/dev/null
if ! "$python" fpkt_api/check_capture.py; then
    echo "Check Playwright dependencies and install Chromium under the scheduler account."
    exit 86
fi
if [[ $mode == check ]]; then echo "[fpkt] check complete"; exit 0; fi

max_detail=${FPKT_MAX_DETAIL:-0}
reviews=${FPKT_REVIEW_PAGES:-2}
require_file() {
    [[ -r $1 && -s $1 ]] || { echo "Missing or empty file: $1"; exit 4; }
}
if [[ -f $api_dir/main_page2_page1_har.txt ]]; then
    require_file "$api_dir/main_page2_page1_har.txt"
else
    require_file "$api_dir/main_har.txt"
fi
if [[ $max_detail != -1 ]]; then
    require_file "$api_dir/detail_curl.txt"
    if [[ $reviews != 0 ]]; then require_file "$api_dir/review_curl.txt"; fi
fi
if [[ $mode != no-db ]]; then
    "$python" -c 'import psycopg2; from config import DB_CONFIG'
fi

# Preserve evidence for any unresolved commit, even on a single-product run.
if compgen -G 'fpkt_api/.db_pending_*.json' >/dev/null; then
    echo "[fpkt] cleanup skipped: pending DB result"
else
    "$python" cleanup_crawler_artifacts.py --scope fpkt --products "${products[@]}" --apply ||
        echo "[fpkt] cleanup failed; continuing"
fi

unset FPKT_API_INSECURE_SSL
args=(
    --api-dir "$api_dir"
    --main-target "${FPKT_MAIN_TARGET:-300}" --bsr-target "${FPKT_BSR_TARGET:-100}"
    --max-pages-main "${FPKT_MAX_PAGES_MAIN:-30}" --max-pages-bsr "${FPKT_MAX_PAGES_BSR:-15}"
    --api-timeout "${FPKT_API_TIMEOUT:-90}"
    --listing-retries "${FPKT_LISTING_RETRIES:-3}" --listing-retry-delay "${FPKT_LISTING_RETRY_DELAY:-10}"
    --max-detail "$max_detail" --detail-retries "${FPKT_DETAIL_RETRIES:-2}"
    --review-pages "$reviews" --review-short-max-pages "${FPKT_REVIEW_SHORT_MAX_PAGES:-5}"
    --review-retries "${FPKT_REVIEW_RETRIES:-2}" --max-reviews-per-product "${FPKT_MAX_REVIEWS_PER_PRODUCT:-20}"
    --insert-max-n "${FPKT_INSERT_MAX_N:-0}"
    "${db_flags[@]}"
)

run_product() {
    local p=$1 pass=$2
    local -a codes
    echo "[fpkt] product=$p pass=$pass"
    "$python" -u fpkt_api/ops_test.py --product "$p" "${args[@]}" 2>&1 |
        tee "$run_dir/${p}_${pass}_console.log"
    codes=("${PIPESTATUS[@]}")
    # A log write error must never cause a committed product to run again.
    if (( codes[0] == 0 && codes[1] != 0 )); then
        echo "[fpkt] log write failed for $p" >&2
        return 86
    fi
    return "${codes[0]}"
}

# 86 = diagnostic stop, 87 = unknown DB outcome. Never retry either.
retry=()
result=0
for pass in first retry; do
    if [[ $pass == retry ]]; then
        if (( ${#retry[@]} == 0 )); then break; fi
        sleep "${FPKT_PRODUCT_RETRY_DELAY:-0}"
        products=("${retry[@]}")
    fi
    for product in "${products[@]}"; do
        if run_product "$product" "$pass"; then
            echo "[fpkt] done $product"
            continue
        else
            status=$?
        fi
        echo "[fpkt] failed $product exit=$status"
        if (( status >= 128 )); then exit "$status"; fi
        if [[ ${FPKT_CONTINUE_ON_PRODUCT_FAIL:-1} != 1 ]]; then exit "$status"; fi
        if [[ $pass == first && ${FPKT_PRODUCT_RETRY_AFTER_ALL:-1} == 1 &&
              $status != 86 && $status != 87 ]]; then
            retry+=("$product")
        elif (( result == 0 || status == 87 || (status == 86 && result != 87) )); then
            result=$status
        fi
    done
done
echo "[fpkt] finished exit=$result"
exit "$result"
