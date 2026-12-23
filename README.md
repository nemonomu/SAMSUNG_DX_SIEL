# SAMSUNG_DX_SIEL — v2

Samsung India (SIEL) retail.com 크롤러. **4 제품군 × 2 사이트 = 8 조합**.

| 제품군 | Amazon.In | Flipkart |
|---|---|---|
| HHP (smartphone)         | O | O |
| TV                       | O | O |
| REF (refrigerator)       | O | O |
| LDY (laundry / 세탁기)    | O | O |

## 아키텍처 (v2)

- **드라이버**: `undetected_chromedriver` (anti-bot 우회)
- **xpath**: `dx_siel_xpath_selectors` 테이블에서 DB 로드 (코드 하드코딩 X)
- **출력**: stdout JSONL — 사용자 orchestrator 가 받아서 결과 DB INSERT
- Amazon과 Flipkart API의 배치 ID 및 수집 시각은 인도 시간(IST, UTC+05:30)을 사용한다.
- Windows 작업 스케줄러용 배치 파일과 Flipkart API 전용 Linux 실행 스크립트는 `schedule/`에 있다.

## 폴더

```
samsung_dx_siel/
├ siel_log.py                공통 로깅 helper (logs/, IST, 가격 warning)
├ requirements.txt
├ config.example.py          DB_CONFIG 템플릿 (config.py 는 gitignored)
├ amzn/
│  ├ listing.py              Amazon Main + BSR (4 제품군 공유)
│  ├ detail.py               Amazon Product page
│  ├ run.py                  listing → detail 통합 진입점
│  └ logs/                   .log + .html (auto, gitignored)
├ fpkt/
│  ├ listing.py              Flipkart Main + BSR
│  ├ detail.py               Specifications click + Show all reviews + React click 좌표 fallback
│  ├ run.py
│  └ logs/
├ docs/
│  ├ TARGETS.md              제품군 × 사이트 × URL × 컬럼 매트릭스
│  └ COOKIES.md              계정/쿠키 운영 메모
└ sql/
   ├ create_result_db.sql
   ├ seed_meta_pages.sql
   └ seed_meta_selectors.sql
```

## DB 컨벤션

### `dx_siel_xpath_selectors` (사용자 생성 예정)

```sql
CREATE TABLE dx_siel_xpath_selectors (
  id              SERIAL PRIMARY KEY,
  site_account    VARCHAR(20)  NOT NULL,   -- 'Amazon' / 'Flipkart'
  page_type       VARCHAR(10)  NOT NULL,   -- 'main' / 'bsr' / 'detail'
  domain          VARCHAR(10)  NOT NULL,   -- 'hhp' / 'tv' / 'ref' / 'ldy'
  data_field      VARCHAR(64)  NOT NULL,
  xpath_primary   TEXT         NOT NULL,
  fallback_xpath  TEXT,
  is_active       BOOLEAN      DEFAULT TRUE,
  notes           TEXT,
  created_at      TIMESTAMPTZ  DEFAULT NOW(),
  updated_at      TIMESTAMPTZ  DEFAULT NOW(),
  UNIQUE (site_account, page_type, domain, data_field)
);
```

특수 `data_field` 키 (코드가 인식):
- `base_container` — listing 카드 anchor (다른 listing xpath 의 부모)
- `product_url` — href attr 추출 (다른 컬럼은 text)
- `expand_additional_details` / `expand_item_details` — Amazon Product 섹션 펼침 클릭
- `expand_specifications` — Flipkart Specifications 클릭 (robust click)
- `click_show_all_reviews` — Flipkart Show all reviews 진입 (Buy now 회피)
- `detailed_review_content` — 다중 element. `review{n} - text ||| ...` 합침
- `retailer_sku_name_similar` — 다중 element. `, ` 합침

### 결과 테이블 (사용자가 생성 / 적재)

`dx_siel_{account_name}_{product}_{stage}` — 24 개 (2 × 4 × 3). 통합 = `dx_siel_retail_com`.

**필수 공통 컬럼**: `account_name`, `crawl_datetime`, `batch_id`.
Amazon과 Flipkart API의 운영 배치 ID는 각각 `a_YYYYMMDD_HHMMSS`, `f_YYYYMMDD_HHMMSS`다.
수집 파일에는 인도 시각을 `YYYY-MM-DD HH:MM:SS` 형식으로 기록한다. 해당 작업의 PostgreSQL 적재 연결에서만
`TimeZone=Asia/Kolkata`를 지정한다. Amazon의 즉시 저장과 두 수집기의 일괄 저장에 모두 적용한다.
기존 행과 DDL은 변경하지 않는다. 저장한 시각을 인도 기준으로 확인하려면
`crawl_datetime AT TIME ZONE 'Asia/Kolkata'`를 조회한다. 모니터링은 기존 한국 날짜 기준이므로
인도 20:30부터 한국에서는 다음 날로 집계된다.

## Flipkart API Linux 실행

저장소 루트의 `.venv/bin/python`과 Linux의 Bash, flock을 사용한다. 기본 입력 경로는 저장소와 같은 상위
디렉터리에 있는 `siel_logs/api`다. 다른 위치는 `FPKT_API_DIR`로 지정한다. 목록용 `main_har.txt`
또는 `main_page2_page1_har.txt`, 상세용 `detail_curl.txt`, 리뷰용 `review_curl.txt`를 준비한다.
DB 사용 시 저장소 루트의 `config.py`에 `DB_CONFIG`가 필요하다. Linux 스크립트는 이메일을 보내지 않는다.

```bash
# 환경 점검만 수행한다. 인자를 생략해도 check로 동작한다.
bash schedule/fpkt_api_run_all.sh check

# TV만 수집해 파일로 저장한다.
FPKT_MAIN_TARGET=25 FPKT_BSR_TARGET=25 bash schedule/fpkt_api_run_tv.sh no-db

# TV, REF, LDY를 소량 수집하고 DB 적재 후 롤백한다.
FPKT_MAIN_TARGET=25 FPKT_BSR_TARGET=25 bash schedule/fpkt_api_run_all.sh dry-run

# TV → REF → LDY 순서로 품목별 수집과 DB 적재를 진행한다.
bash schedule/fpkt_api_run_all.sh insert
```

- 전체 실행은 기본적으로 HHP를 제외한다. `FPKT_PRODUCTS`를 지정하면 해당 목록과 순서를 사용한다.
- 개별 실행 파일은 `fpkt_api_run_tv.sh`, `fpkt_api_run_hhp.sh`, `fpkt_api_run_ref.sh`, `fpkt_api_run_ldy.sh`다.
  기본값은 MAIN 300개, BSR 100개, 전체 상세, 상품당 리뷰 최대 20건이다.
- `check`는 Python과 Chromium을 오프라인으로 확인한다. 그 외 모드는 먼저 `git pull --ff-only`를 시도한다.
  인증이나 업데이트가 실패하면 로컬 버전을 사용한다. 자동 갱신을 끄려면 `FPKT_SKIP_GIT_PULL=1`을 지정한다.
- 같은 저장소에서 실행 중인 작업이 있으면 종료 코드 3을 반환한다. 다른 서버의 작업과는 잠금을 공유하지 않는다.
  운영 전환 시 기존 Windows 스케줄과 중복 실행되지 않게 한다.
- 일반 실패는 마지막에 한 번 재시도한다. 진단 중지(86)와 DB 결과 미확인(87)은 자동 재시도하지 않는다.
  87이면 두 테이블의 배치 기록을 확인하기 전까지 `fpkt_api/.db_pending_*.json`을 보존한다.
- 로그는 `fpkt_api/test_output/ops_all_*/`에 남긴다. 기본 보관 기간은 3일이며 미확인 DB 결과가 있으면 정리를 건너뛴다.
  cron에서는 스크립트 절대 경로와 `insert`를 명시하고 메일을 끄려면 해당 작업의 `MAILTO=""`를 설정한다.

## 실행

cwd = repo root.

```bash
# Amazon HHP main 30개만
python amzn/listing.py --product hhp --stage main --max-rank 30

# Amazon TV BSR 단독
python amzn/listing.py --product tv --stage bsr

# Amazon detail (단건)
python amzn/detail.py --product hhp --url https://www.amazon.in/dp/B0XXXXXXXX

# Amazon detail (stdin URL list)
cat urls.txt | python amzn/detail.py --product tv

# Amazon 통합 (main → detail)
python amzn/run.py --product hhp --stages main detail --max-rank 5 --max-detail 3

# Flipkart 통합 (bsr → detail)
python fpkt/run.py --product tv --stages bsr detail --max-rank 10 --max-detail 5

# headless (서버용)
python amzn/listing.py --product ref --stage bsr --headless
```

## 로그 / HTML snapshot

각 실행마다 `{site}/logs/` 에 자동 생성:
- `siel_{account_name}_{product}_{stage}_{YYMMDDHHMM}.log` — selector 스키마 + record 요약 + 가격 warning
- `siel_{account_name}_{product}_{stage}_{YYMMDDHHMM}.html` — 첫 페이지 page_source (디버깅용)

가격 warning 예: `final_sku_price > original_sku_price` 시 `[WARNING] price logic violation: final=... original=...`.

## 배포

- **Amazon 크롤러**: AWS Mumbai 리전 instance, RDP, git pull → 실행
- **Flipkart 크롤러**: GCP Mumbai 리전 instance, 동일 패턴
- 각 instance 의 자체 orchestrator 가 Task Scheduler 로 실행 → stdout JSONL 받아서 사용자 지정 DB 적재

## 셋업

```bash
git clone https://github.com/nemonomu/SAMSUNG_DX_SIEL.git samsung_dx_siel
cd samsung_dx_siel
python -m venv .venv
.venv\Scripts\activate            # Windows / RDP
pip install -r requirements.txt
cp config.example.py config.py    # config.py 에 실제 DB 접속 입력 (gitignored)
```

### SQL 적용

`git pull`에는 SQL 자동 적용 hook을 사용하지 않는다. SQL 반영이 필요한 경우에만 수동으로 실행한다.

```cmd
python apply_sql.py
```

특정 파일만 적용할 때:

```cmd
python apply_sql.py sql\dx_siel_xpath_selectors.sql
```

## 보안

- `config.py`, `.env`, `*.pkl` 등 평문 secret/cookie 파일은 모두 `.gitignore`. 절대 commit X.
- 결과 DB / 메타 DB / SFTP / 계정 비번은 `config.py` 에서만 로드. 코드 하드코딩 X.
