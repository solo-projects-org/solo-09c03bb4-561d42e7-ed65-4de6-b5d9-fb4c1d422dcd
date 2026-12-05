#!/usr/bin/env bash
# =============================================================================
# 对开旧报页缝服务 · 演示 API 请求（curl 版）
#
# 覆盖题目要求的三组请求：
#   1) 演示改缝        POST /api/images/{id}/seam（每张图仅一次，第二次 409）
#   2) 一页复扫        POST /api/ocr-results（新裁页版号 + 左页，整页替换）
#   3) 旧结果迟到      POST /api/ocr-results（旧裁页版号 + 右页，改缝后才到达）
# 另含：登记原图、登记裁页版号、查询现行两页、空复扫、补齐第二页复扫。
# 以及按图验收与发布（见步骤 9-12）：
#   9)  复扫前逐区验收：下界=现行两页有字框，上界=再计入待重识别有字框
#   10) 复扫后验收：全部通过才发布（POST publish）
#   11) 全文库按图查询上次发布结果（GET published-pages）
#   12) 验收后 OCR 数据被替换、旧指纹发布被拒；已发布结果仍可查
#
# 用法：
#   docker compose up --build -d          # 先启动服务（或本地 uvicorn）
#   bash scripts/demo.sh
#   BASE_URL=http://host:8000 bash scripts/demo.sh
#
# 依赖：curl；pretty-print 可选 python3。
# 每次运行使用时间戳生成新 ID，可重复执行；任一状态码与期望不符则退出码非 0。
# =============================================================================
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
RUN_ID="$(date +%m%d%H%M%S)-$$"
IMG="demo-curl-${RUN_ID}"
IMG2="demo-curl-empty-${RUN_ID}"
IMG3="demo-curl-accept-${RUN_ID}"
CV_INIT="cv-init-${RUN_ID}"
CV_RES_L="cv-rescan-left-${RUN_ID}"
CV_RES_R="cv-rescan-right-${RUN_ID}"
CV_ACC_INIT="cv-acc-init-${RUN_ID}"
CV_ACC_RES_L="cv-acc-rescan-left-${RUN_ID}"
CV_ACC_RES_R="cv-acc-rescan-right-${RUN_ID}"

# 验收请求体（各区编号、原图像素矩形、最低覆盖率）
REGIONS_LIST='[
  {"region_id": "R1-左页头条区", "x1": 80,   "y1": 180,  "x2": 440,  "y2": 280,  "min_coverage": 0.5},
  {"region_id": "R2-跨缝标题区", "x1": 1140, "y1": 440,  "x2": 1220, "y2": 580,  "min_coverage": 0.2},
  {"region_id": "R3-右页正文区", "x1": 1200, "y1": 260,  "x2": 1900, "y2": 420,  "min_coverage": 0.3},
  {"region_id": "R4-右页下栏区", "x1": 1600, "y1": 1000, "x2": 1800, "y2": 1200, "min_coverage": 0.5}
]'
REGIONS_JSON="{\"regions\": ${REGIONS_LIST}}"

# fp_from_body <验收响应体>：提取 acceptance_fingerprint（纯 shell，无 python 依赖）
fp_from_body() {
  printf '%s' "$1" | grep -o '"acceptance_fingerprint":[^,}]*' | head -1 \
    | sed -E 's/.*"([0-9a-f]{64})".*/\1/'
}

FAILURES=0
LAST_BODY=""

# req <METHOD> <PATH> <JSON_BODY|-> [EXPECT_STATUS]
req() {
  local method="$1" path="$2" body="$3" expect="${4:-}"
  local tmp status pretty
  tmp="$(mktemp)"

  echo
  echo "======================================================================"
  echo "\$ curl -X ${method} '${BASE_URL}${path}'"
  if [ "$body" != "-" ]; then
    echo "  body: ${body}"
    status="$(printf '%s' "$body" | curl -sS -X "${method}" "${BASE_URL}${path}" \
      -H 'Content-Type: application/json; charset=utf-8' \
      --data-binary @- -o "$tmp" -w '%{http_code}')"
  else
    status="$(curl -sS -X "${method}" "${BASE_URL}${path}" -o "$tmp" -w '%{http_code}')"
  fi

  echo "  --- HTTP ${status}${expect:+(期望 ${expect})} ---"
  LAST_BODY="$(cat "$tmp")"
  if command -v python3 >/dev/null 2>&1 && python3 -m json.tool "$tmp" >/dev/null 2>&1; then
    python3 -m json.tool "$tmp"
  else
    cat "$tmp"
    echo
  fi

  if [ -n "$expect" ] && [ "$status" != "$expect" ]; then
    echo "  ❌ 状态码不符：期望 ${expect}，实际 ${status}" >&2
    FAILURES=$((FAILURES + 1))
  elif [ -n "$expect" ]; then
    echo "  ✅ 状态码符合期望 ${expect}"
  fi
  rm -f "$tmp"
}

echo "######################################################################"
echo "# 对开旧报页缝演示  BASE_URL=${BASE_URL}  RUN_ID=${RUN_ID}"
echo "######################################################################"

req GET /healthz - 200

# ---------------------------------------------------------------------------
# 步骤 1：登记原图尺寸（2400x1800）与初始竖直页缝 1200
# ---------------------------------------------------------------------------
req POST /api/images "{
  \"image_id\": \"${IMG}\",
  \"width\": 2400,
  \"height\": 1800,
  \"seam_x\": 1200,
  \"title\": \"1932-05-01 对开旧报(curl演示)\"
}" 201

# ---------------------------------------------------------------------------
# 步骤 2：登记初次裁页版号（旧缝 1200）并回传左页初次 OCR
#   框 C「跨缝标题」还原后 [1160,500,1200,560]，将跨越新缝 1180；
#   框 B「缝右窄栏」旧左页局部 [1185,700,1198,740]，将被归到现行右页。
# ---------------------------------------------------------------------------
req POST /api/crop-versions "{
  \"crop_version\": \"${CV_INIT}\", \"image_id\": \"${IMG}\",
  \"seam_x\": 1200, \"kind\": \"initial\"
}" 201

req POST /api/ocr-results "{
  \"crop_version\": \"${CV_INIT}\", \"side\": \"left\",
  \"text\": \"初次OCR·左页整版文字（旧缝1200裁切）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"左栏头条\",  \"x1\": 100,  \"y1\": 200, \"x2\": 420,  \"y2\": 260},
    {\"seq\": 1, \"text\": \"跨缝标题\",  \"x1\": 1160, \"y1\": 500, \"x2\": 1200, \"y2\": 560},
    {\"seq\": 2, \"text\": \"缝右窄栏\",  \"x1\": 1185, \"y1\": 700, \"x2\": 1198, \"y2\": 740}
  ]
}" 201

# ---------------------------------------------------------------------------
# 步骤 3【演示改缝】：档案员把竖直页缝 1200 -> 1180（每张图仅可改一次）
# ---------------------------------------------------------------------------
req POST "/api/images/${IMG}/seam" "{
  \"seam_x\": 1180,
  \"reason\": \"档案员复核对开中缝，原缝偏右20像素\"
}" 200

# 再次改缝应被拒绝：HTTP 409 SEAM_CHANGE_ALREADY_USED
req POST "/api/images/${IMG}/seam" "{\"seam_x\": 1190}" 409

# ---------------------------------------------------------------------------
# 步骤 4【一页复扫】：新裁页版号按新缝 1180 裁切，仅左页回传复扫整页结果
# （查询时左页按整页替换；空结果同样算数，见步骤 7 的独立演示）
# ---------------------------------------------------------------------------
req POST /api/crop-versions "{
  \"crop_version\": \"${CV_RES_L}\", \"image_id\": \"${IMG}\",
  \"seam_x\": 1180, \"kind\": \"rescan\"
}" 201

req POST /api/ocr-results "{
  \"crop_version\": \"${CV_RES_L}\", \"side\": \"left\",
  \"text\": \"复扫·左页整版文字（按新缝1180重新裁切识别）\\n新左页标题\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"新左页标题\", \"x1\": 80,  \"y1\": 120, \"x2\": 600,  \"y2\": 190},
    {\"seq\": 1, \"text\": \"新左页正文\", \"x1\": 80,  \"y1\": 220, \"x2\": 1100, \"y2\": 400}
  ]
}" 201

# ---------------------------------------------------------------------------
# 步骤 5【旧结果迟到】：初次裁版的右页 OCR 在改缝与左页复扫之后才到达
#   旧右框页内 (50,300,300,360) + 旧缝偏移 1200 还原 -> 原图 (1250..1500)
#   按新缝 1180 归右页并换算 -> 现行右页页内 (70,300,320,360)
# ---------------------------------------------------------------------------
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_INIT}\", \"side\": \"right\",
  \"text\": \"初次OCR·右页整版文字（迟到回传）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"右页正文\", \"x1\": 50, \"y1\": 300, \"x2\": 300, \"y2\": 360}
  ]
}" 201

# ---------------------------------------------------------------------------
# 步骤 6：查询现行两页 —— 重点看：
#   pages.left.status = rescanned（复扫整页替换）
#   pages.right.status = initial_remapped（迟到旧框还原/归页/换算）
#   pending_reocr = [跨缝标题]，reocr_status = waiting_for_rescan
#   rescan_coverage = {left:true, right:false, both:false}
# ---------------------------------------------------------------------------
req GET "/api/images/${IMG}/current-pages" - 200

# 跨缝旧框专用队列端点
req GET "/api/images/${IMG}/pending-reocr" - 200

# ---------------------------------------------------------------------------
# 步骤 7（附加）：空结果复扫也算 —— 新图改缝后提交空文本+空框的左页复扫
# ---------------------------------------------------------------------------
req POST /api/images "{
  \"image_id\": \"${IMG2}\", \"width\": 1000, \"height\": 800, \"seam_x\": 500
}" 201
req POST "/api/images/${IMG2}/seam" "{\"seam_x\": 490}" 200
req POST /api/ocr-results "{
  \"crop_version\": \"cv-empty-${RUN_ID}\", \"side\": \"left\",
  \"text\": \"\", \"boxes\": [],
  \"image_id\": \"${IMG2}\", \"crop_seam_x\": 490, \"kind\": \"rescan\"
}" 201
req GET "/api/images/${IMG2}/current-pages" - 200

# ---------------------------------------------------------------------------
# 步骤 8（收尾）：补齐主图右页复扫 -> 两页到齐，pending_reocr 清空(resolved)
# ---------------------------------------------------------------------------
req POST /api/crop-versions "{
  \"crop_version\": \"${CV_RES_R}\", \"image_id\": \"${IMG}\",
  \"seam_x\": 1180, \"kind\": \"rescan\"
}" 201
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_RES_R}\", \"side\": \"right\",
  \"text\": \"复扫·右页整版文字（按新缝1180重新裁切识别）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"新右页标题\", \"x1\": 40, \"y1\": 100, \"x2\": 900, \"y2\": 170}
  ]
}" 201
req GET "/api/images/${IMG}/current-pages" - 200

# ---------------------------------------------------------------------------
# 步骤 9【按图验收·复扫前】登记验收图并改缝；逐区验收
#   下界只算现行两页有字框；上界再计入待重识别有字框（重叠只计一次）
#   预期：R1 通过；R2 待复扫（上界 0.214286）；R3/R4 漏扫 → 整体不可发布
# ---------------------------------------------------------------------------
echo
echo "【步骤 9】按图验收（复扫前）"
req POST /api/images "{
  \"image_id\": \"${IMG3}\", \"width\": 2400, \"height\": 1800, \"seam_x\": 1200,
  \"title\": \"验收演示对开旧报(curl)\"
}" 201
req POST /api/crop-versions "{
  \"crop_version\": \"${CV_ACC_INIT}\", \"image_id\": \"${IMG3}\",
  \"seam_x\": 1200, \"kind\": \"initial\"
}" 201
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_ACC_INIT}\", \"side\": \"left\",
  \"text\": \"初次OCR·左页（验收前）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"左栏头条\", \"x1\": 100,  \"y1\": 200, \"x2\": 420,  \"y2\": 260},
    {\"seq\": 1, \"text\": \"跨缝标题\", \"x1\": 1160, \"y1\": 500, \"x2\": 1200, \"y2\": 560}
  ]
}" 201
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_ACC_INIT}\", \"side\": \"right\",
  \"text\": \"初次OCR·右页（验收前）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"右页正文\", \"x1\": 50, \"y1\": 300, \"x2\": 300, \"y2\": 360}
  ]
}" 201
req POST "/api/images/${IMG3}/seam" "{\"seam_x\": 1180, \"reason\": \"验收图改缝\"}" 200
req POST "/api/images/${IMG3}/region-acceptance" "${REGIONS_JSON}" 200
ACCEPT_BEFORE="$LAST_BODY"
FP_BEFORE="$(fp_from_body "$ACCEPT_BEFORE")"
req POST "/api/images/${IMG3}/publish" "{
  \"regions\": ${REGIONS_LIST},
  \"acceptance_fingerprint\": \"${FP_BEFORE}\"
}" 409
req GET "/api/images/${IMG3}/published-pages" - 404

# ---------------------------------------------------------------------------
# 步骤 10【复扫后验收】左页复扫 → R1/R2 通过；右页复扫 → 4 区全通过并发布
# ---------------------------------------------------------------------------
echo
echo "【步骤 10】复扫后验收并发布"
req POST /api/crop-versions "{
  \"crop_version\": \"${CV_ACC_RES_L}\", \"image_id\": \"${IMG3}\",
  \"seam_x\": 1180, \"kind\": \"rescan\"
}" 201
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_ACC_RES_L}\", \"side\": \"left\",
  \"text\": \"复扫·左页（按新缝1180）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"新左页正文\", \"x1\": 80,   \"y1\": 190, \"x2\": 1120, \"y2\": 280},
    {\"seq\": 1, \"text\": \"新左页标题\", \"x1\": 1100, \"y1\": 440, \"x2\": 1160, \"y2\": 580}
  ]
}" 201
req POST "/api/images/${IMG3}/region-acceptance" "${REGIONS_JSON}" 200
req POST /api/crop-versions "{
  \"crop_version\": \"${CV_ACC_RES_R}\", \"image_id\": \"${IMG3}\",
  \"seam_x\": 1180, \"kind\": \"rescan\"
}" 201
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_ACC_RES_R}\", \"side\": \"right\",
  \"text\": \"复扫·右页（按新缝1180）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"新右页正文\", \"x1\": 40,  \"y1\": 300,  \"x2\": 900, \"y2\": 400},
    {\"seq\": 1, \"text\": \"新右页下栏\", \"x1\": 420, \"y1\": 1000, \"x2\": 600, \"y2\": 1200}
  ]
}" 201
req POST "/api/images/${IMG3}/region-acceptance" "${REGIONS_JSON}" 200
ACCEPT_OK="$LAST_BODY"
FP_OK="$(fp_from_body "$ACCEPT_OK")"
req POST "/api/images/${IMG3}/publish" "{
  \"regions\": ${REGIONS_LIST},
  \"acceptance_fingerprint\": \"${FP_OK}\"
}" 201

# ---------------------------------------------------------------------------
# 步骤 11【发布查询】全文库按图查询上次成功发布的完整结果
# ---------------------------------------------------------------------------
echo
echo "【步骤 11】全文库按图查询上次发布结果"
req GET "/api/images/${IMG3}/published-pages" - 200

# ---------------------------------------------------------------------------
# 步骤 12【验收数据已变】右页复扫重传后，用旧指纹发布被拒；已发布结果仍可查
# ---------------------------------------------------------------------------
echo
echo "【步骤 12】验收后 OCR 数据被替换：旧指纹发布 409，已发布结果仍可查"
req POST /api/ocr-results "{
  \"crop_version\": \"${CV_ACC_RES_R}\", \"side\": \"right\",
  \"text\": \"复扫·右页（误重传空版）\",
  \"boxes\": [
    {\"seq\": 0, \"text\": \"误重传框\", \"x1\": 40, \"y1\": 600, \"x2\": 900, \"y2\": 700}
  ]
}" 201
req POST "/api/images/${IMG3}/publish" "{
  \"regions\": ${REGIONS_LIST},
  \"acceptance_fingerprint\": \"${FP_OK}\"
}" 409
req GET "/api/images/${IMG3}/published-pages" - 200

echo
echo "######################################################################"
if [ "$FAILURES" -eq 0 ]; then
  echo "# 演示请求序列完成：所有状态码符合预期 ✅"
else
  echo "# 演示请求序列完成：${FAILURES} 个状态码不符 ❌"
fi
echo "# Swagger 文档: ${BASE_URL}/docs"
echo "# 本次主图查询: ${BASE_URL}/api/images/${IMG}/current-pages"
echo "######################################################################"
exit "$FAILURES"
