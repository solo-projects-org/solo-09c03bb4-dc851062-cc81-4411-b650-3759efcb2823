#!/usr/bin/env bash
# =============================================================================
# 老试台复核接口 —— 提速特性试跑：重复合测单 / 交错换报 / 删报 / 退回
#
# 用法：
#   1) 先用 Docker Compose 启动：  docker compose up -d --build
#      或本地启动：                ./scripts/run_local.sh
#   2) 试跑本脚本：                ./scripts/demo_fastpath.sh
#      可指定地址：                BASE_URL=http://127.0.0.1:8000 ./scripts/demo_fastpath.sh
#
# 剧本（20 只表 FM-01..FM-20，单次全枚举耗时可观，便于观察交错）：
#   R1 补报：接入 01..10，未应答 2 台                    -> enumerated（新约束）
#   R1 重复合测单：同轮同内容再交一份                    -> reused_current，不重枚举
#   R2 补报：与 R1 相同的接入集合与台数                  -> reused_current（分别留档，
#                                                         判定只算一条约束）
#   交错换报：R3 新约束慢枚举期间，R4 重复约束先入库生效  -> R4 reused_current；
#                                                         R3 重试复用本笔求解
#                                                         （reused_cached）
#   R5 退回：与 R3 矛盾的计数                            -> 409 NO_SOLUTION
#   删 R2：约束仍由 R1 保留                              -> reused_current
# 全程用 /health 的 solve_enumerations 核对实际枚举次数。
#
# 注：交错换报的确定性依赖服务器配置 REVIEW_SOLVE_DELAY_MS>=200
# （docker-compose.yml 演示环境已配 300；本地启动可
#  `REVIEW_SOLVE_DELAY_MS=300 ./scripts/run_local.sh`）。未配置时第 5 节
#  按尽力而为核对，其余各节不受影响。
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
API="${BASE_URL%/}/api"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/meter-fastpath.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

FAILED=0
hr()   { printf '\n\033[1;36m========== %s ==========\033[0m\n' "$*"; }
note() { printf '\033[2m$ %s\033[0m\n' "$*"; }
ok()   { printf '  \033[1;32m[OK]\033[0m %s\n' "$*"; }
bad()  { printf '  \033[1;31m[FAIL]\033[0m %s\n' "$*"; FAILED=1; }

# expect <说明> <实际值> <期望值>
expect() {
  local name="$1" got="$2" want="$3"
  if [ "$got" = "$want" ]; then ok "$name（$got）"; else bad "$name：实际=$got 期望=$want"; fi
}

post_json() { # <path> <body> <outfile> -> 打印 HTTP 码
  note "POST $API$1"
  curl -sS -X POST "$API$1" -H 'Content-Type: application/json; charset=utf-8' \
    --data-binary "$2" -o "$3" -w '  -> HTTP %{http_code}\n'
}

get_json() { # <path> <outfile>
  note "GET $API$1"
  curl -sS -X GET "$API$1" -o "$2" -w '  -> HTTP %{http_code}\n'
}

jget() { "$PY" "$SCRIPT_DIR/pretty.py" get "$1" < "$2"; }

enums() { curl -sS "$BASE_URL/health" | "$PY" "$SCRIPT_DIR/pretty.py" get solve_enumerations; }

# -----------------------------------------------------------------------------
hr "0. 健康检查与枚举计数基线"
curl -sS "$BASE_URL/health" | "$PY" -m json.tool
E0="$(enums)"
echo "  枚举计数基线 E0=$E0"

# -----------------------------------------------------------------------------
hr "1. 建批（20 只表，建批本身计 1 次枚举）"
post_json "/batches" '{
  "name": "提速试跑批-重复合测单与交错换报",
  "meter_ids": ["FM-01","FM-02","FM-03","FM-04","FM-05","FM-06","FM-07","FM-08","FM-09","FM-10",
                "FM-11","FM-12","FM-13","FM-14","FM-15","FM-16","FM-17","FM-18","FM-19","FM-20"]
}' "$TMP_DIR/create.json"
BATCH_ID="$(jget id "$TMP_DIR/create.json")"
echo "  BATCH_ID=$BATCH_ID"
E1="$(enums)"
expect "建批后枚举计数 = E0+1" "$E1" "$((E0+1))"

# -----------------------------------------------------------------------------
hr "2. 补报 R1：接入 FM-01..10，未应答 2 台（新约束 -> enumerated）"
post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 1, "connected_meter_ids": ["FM-01","FM-02","FM-03","FM-04","FM-05","FM-06","FM-07","FM-08","FM-09","FM-10"], "non_response_count": 2, "note": "首轮"}' \
  "$TMP_DIR/r1.json"
expect "R1 solve_mode" "$(jget solve_mode "$TMP_DIR/r1.json")" "enumerated"
E2="$(enums)"
expect "R1 后枚举计数 = E1+1" "$E2" "$((E1+1))"

# -----------------------------------------------------------------------------
hr "3. 重复合测单：R1 同轮同内容再交一份（-> reused_current，不重枚举）"
post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 1, "connected_meter_ids": ["FM-10","FM-09","FM-08","FM-07","FM-06","FM-05","FM-04","FM-03","FM-02","FM-01"], "non_response_count": 2, "note": "重复合测单：与首轮完全相同"}' \
  "$TMP_DIR/r1dup.json"
expect "重复合测单 action" "$(jget action "$TMP_DIR/r1dup.json")" "replaced"
expect "重复合测单 solve_mode" "$(jget solve_mode "$TMP_DIR/r1dup.json")" "reused_current"
expect "重复合测单后枚举计数不变" "$(enums)" "$E2"
expect "重复合测单仍发布新版本" \
  "$(jget judgment_version "$TMP_DIR/r1dup.json")" \
  "$(( $(jget judgment_version "$TMP_DIR/r1.json") + 1 ))"

# -----------------------------------------------------------------------------
hr "4. 补报 R2：与 R1 相同的接入集合与台数（分别留档，判定只算一条约束）"
post_json "/batches/$BATCH_ID/rounds" \
  '{"round_no": 2, "connected_meter_ids": ["FM-01","FM-02","FM-03","FM-04","FM-05","FM-06","FM-07","FM-08","FM-09","FM-10"], "non_response_count": 2, "note": "与 R1 同约束的另一组合测单"}' \
  "$TMP_DIR/r2.json"
expect "R2 action" "$(jget action "$TMP_DIR/r2.json")" "added"
expect "R2 solve_mode" "$(jget solve_mode "$TMP_DIR/r2.json")" "reused_current"
expect "R2 constraint_count（只算一条约束）" "$(jget constraint_count "$TMP_DIR/r2.json")" "1"
expect "R2 后枚举计数不变" "$(enums)" "$E2"
get_json "/batches/$BATCH_ID/rounds" "$TMP_DIR/rounds.json"
RNUMS="$("$PY" -c 'import json,sys; print([r["round_no"] for r in json.load(sys.stdin)["rounds"]])' < "$TMP_DIR/rounds.json")"
expect "R1/R2 分别留档" "$RNUMS" "[1, 2]"

# -----------------------------------------------------------------------------
hr "5. 交错换报：R3 新约束慢枚举期间，R4 重复约束先入库生效"
DELAY_MS="$(curl -sS "$BASE_URL/health" | "$PY" "$SCRIPT_DIR/pretty.py" get solve_delay_ms)"
echo "  服务器 solve_delay_ms=$DELAY_MS（docker-compose.yml 演示配置为 300）"
if [ "$DELAY_MS" -ge 200 ]; then STRICT=1; else STRICT=0; fi
if [ "$STRICT" -eq 0 ]; then
  echo "  提示：服务器未配置 REVIEW_SOLVE_DELAY_MS>=200，枚举窗口仅约 0.15s，"
  echo "        交错结果取决于时序，本节按尽力而为核对（不强制 reused_cached）。"
fi

ENUM_PRE="$(enums)"
echo "  交错前枚举计数=$ENUM_PRE；后台提交 R3（主批新约束 FM-11..15 / 1 台，慢枚举）"
curl -sS -X POST "$API/batches/$BATCH_ID/rounds" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary '{"round_no": 3, "connected_meter_ids": ["FM-11","FM-12","FM-13","FM-14","FM-15"], "non_response_count": 1, "note": "A：新约束，慢枚举"}' \
  -o "$TMP_DIR/r3.json" -w '%{http_code}' > "$TMP_DIR/r3.code" &
A_PID=$!
sleep 0.1   # R3 处于枚举窗口内（延迟模式下窗口 >= 0.2s）

note "POST $API/batches/$BATCH_ID/rounds  （R4：与 R1 重复约束，应在 R3 枚举期间先生效）"
curl -sS -X POST "$API/batches/$BATCH_ID/rounds" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary '{"round_no": 4, "connected_meter_ids": ["FM-01","FM-02","FM-03","FM-04","FM-05","FM-06","FM-07","FM-08","FM-09","FM-10"], "non_response_count": 2, "note": "B：重复约束交错提交"}' \
  -o "$TMP_DIR/r4.json" -w '  -> HTTP %{http_code}\n'
expect "R4（重复约束）solve_mode" "$(jget solve_mode "$TMP_DIR/r4.json")" "reused_current"

wait "$A_PID"
echo "  R3 HTTP $(cat "$TMP_DIR/r3.code")"
expect "R3 HTTP 状态" "$(cat "$TMP_DIR/r3.code")" "200"
R3_MODE="$(jget solve_mode "$TMP_DIR/r3.json")"
if [ "$STRICT" -eq 1 ]; then
  expect "R3（别笔只改流水）solve_mode" "$R3_MODE" "reused_cached"
  expect "交错全程枚举恰好 +1（仅 R3 首轮求解）" "$(enums)" "$((ENUM_PRE+1))"
  expect "R3 版本紧随 R4（计入最新生效轮次）" \
    "$(jget judgment_version "$TMP_DIR/r3.json")" \
    "$(( $(jget judgment_version "$TMP_DIR/r4.json") + 1 ))"
else
  echo "  R3 solve_mode=$R3_MODE（enumerated/reused_cached 均可能，取决于交错时序）"
fi

# -----------------------------------------------------------------------------
hr "6. 退回：R5 与 R3 矛盾（同一接入集合，计数 0 vs 1）-> 409 NO_SOLUTION"
ENUM_PRE="$(enums)"
get_json "/batches/$BATCH_ID/judgments" "$TMP_DIR/jpre.json"
GOOD_VERSION="$(jget version "$TMP_DIR/jpre.json")"
echo "  退回前最近生效判定版本 v$GOOD_VERSION"
note "POST $API/batches/$BATCH_ID/rounds  （R5：FM-11..15 未应答 0 台，与 R3 的 1 台矛盾）"
curl -sS -X POST "$API/batches/$BATCH_ID/rounds" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary '{"round_no": 5, "connected_meter_ids": ["FM-11","FM-12","FM-13","FM-14","FM-15"], "non_response_count": 0, "note": "故意矛盾的提交"}' \
  -o "$TMP_DIR/r5bad.json" -w '  -> HTTP %{http_code}（预期 409）\n'
BAD_CODE="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["detail"]["code"])' "$TMP_DIR/r5bad.json" 2>/dev/null || echo UNKNOWN)"
expect "矛盾提交错误码" "$BAD_CODE" "NO_SOLUTION"
expect "判定无解只需 1 次枚举" "$(enums)" "$((ENUM_PRE+1))"
get_json "/batches/$BATCH_ID/judgments" "$TMP_DIR/jcur.json"
expect "退回后判定版本不变" "$(jget version "$TMP_DIR/jcur.json")" "$GOOD_VERSION"

# -----------------------------------------------------------------------------
hr "7. 删报：删除 R2（其约束仍由 R1 保留 -> reused_current，不重枚举）"
ENUM_PRE="$(enums)"
note "DELETE $API/batches/$BATCH_ID/rounds/2"
curl -sS -X DELETE "$API/batches/$BATCH_ID/rounds/2" \
  -o "$TMP_DIR/d2.json" -w '  -> HTTP %{http_code}\n'
expect "删 R2 action" "$(jget action "$TMP_DIR/d2.json")" "deleted"
expect "删 R2 solve_mode" "$(jget solve_mode "$TMP_DIR/d2.json")" "reused_current"
expect "删 R2 未新增枚举" "$(enums)" "$ENUM_PRE"

# -----------------------------------------------------------------------------
hr "8. 核对：轮次留档 / 版本链 / 流水 / 最终判定"
get_json "/batches/$BATCH_ID/rounds" "$TMP_DIR/rounds2.json"
"$PY" -c '
import json
rounds = json.load(open("'"$TMP_DIR"'/rounds2.json", encoding="utf-8"))["rounds"]
print("  已生效轮次:", [(r["round_no"], len(r["connected_meter_ids"]), r["non_response_count"]) for r in rounds])
assert [r["round_no"] for r in rounds] == [1, 3, 4], "轮次留档不符!"
print("  [OK] R2 已删、R5 未写入，R1/R3/R4 分别留档")
'
get_json "/batches/$BATCH_ID/judgments" "$TMP_DIR/jfinal.json"
"$PY" "$SCRIPT_DIR/pretty.py" table "$TMP_DIR/jfinal.json"
get_json "/batches/$BATCH_ID/judgment-versions" "$TMP_DIR/versions.json"
"$PY" -c '
import json
vs = json.load(open("'"$TMP_DIR"'/versions.json", encoding="utf-8"))["versions"]
print("  判定版本链:", [(v["version"], v["trigger"], v["trigger_round_no"]) for v in vs])
'
get_json "/batches/$BATCH_ID/rounds/history" "$TMP_DIR/history.json"
"$PY" -c '
import json
hs = json.load(open("'"$TMP_DIR"'/history.json", encoding="utf-8"))["history"]
print("  轮次流水:", [(h["round_no"], h["action"], "v"+str(h["judgment_version"])) for h in hs])
'
echo "  最终枚举计数: $(enums)（开局 $E0）"

if [ "$FAILED" -ne 0 ]; then
  echo -e "\n\033[1;31m试跑存在失败项\033[0m" >&2
  exit 1
fi
hr "试跑完成：重复合测单 / 交错换报 / 删报提速与退回均符合预期。批次 ID=$BATCH_ID"
