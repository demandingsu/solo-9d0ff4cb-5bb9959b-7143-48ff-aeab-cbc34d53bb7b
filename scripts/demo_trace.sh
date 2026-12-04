#!/usr/bin/env bash
# 实测脚本：袋号登记、交杯留档、按豆批+袋号追查、撤回后追查、旧库待核组。
# 用法: BASE=http://localhost:8000 ./scripts/demo_trace.sh
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"

step() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

step "0. 重置并种子"
curl -sS -X POST "$BASE/admin/reset" >/dev/null
BATCH_A=$(curl -sS "$BASE/bean-batches" | jq -r '.[] | select(.name=="豆批A") | .id')
BATCH_B=$(curl -sS "$BASE/bean-batches" | jq -r '.[] | select(.name=="豆批B") | .id')

step "1. 组1 三杯登记实际用豆与袋号（C0001 用待召回袋 BAG-R1）"
curl -sS -X POST "$BASE/cups/C0001/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_A, \"bag_no\": \"BAG-R1\"}" | jq '{code, actual_batch, actual_bag_no}'
curl -sS -X POST "$BASE/cups/C0002/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_B, \"bag_no\": \"BAG-OK2\"}" >/dev/null
curl -sS -X POST "$BASE/cups/C0003/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_B, \"bag_no\": \"BAG-OK3\"}" >/dev/null

step "2. 换豆批不填袋号 -> 原袋号清空；再换回并重新填袋号"
curl -sS -X POST "$BASE/cups/C0001/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_B}" | jq '{actual_batch_id, actual_bag_no}'
curl -sS -X POST "$BASE/cups/C0001/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_A, \"bag_no\": \"BAG-R1\"}" >/dev/null

step "3. 组2 杯1 登记豆批A 但不填袋号（同批缺袋号的待核杯）"
curl -sS -X POST "$BASE/cups/C0004/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_A}" | jq '{code, actual_batch, actual_bag_no}'
curl -sS -X POST "$BASE/cups/C0005/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_A, \"bag_no\": \"BAG-G2-5\"}" >/dev/null
curl -sS -X POST "$BASE/cups/C0006/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_B, \"bag_no\": \"BAG-G2-6\"}" >/dev/null

step "4. 两组分别交杯（留档在同事务写入，记下评员与三杯豆批/袋号）"
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' \
  -d '{"cup_codes": ["C0001","C0002","C0003"]}' | jq '{id, status, taster}'
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' \
  -d '{"cup_codes": ["C0004","C0005","C0006"]}' | jq '{id, status, taster}'
curl -sS "$BASE/submission-records" | jq '.[] | {seq, group_id, taster, taster_missing, cups}'

step "5. 按 豆批A + BAG-R1 追查：确用该袋的杯 / 同批缺袋号的待核杯"
curl -sS "$BASE/traces?batch_id=$BATCH_A&bag_no=BAG-R1" \
  | jq '{confirmed_cups: [.confirmed_cups[] | {group_id, cup_code, taster}],
         pending_cups:   [.pending_cups[]   | {group_id, cup_code, taster, actual_bag_no}],
         legacy_pending_groups}'

step "6. 交杯后改 C0001 的登记 -> 留档快照不变"
curl -sS -X POST "$BASE/cups/C0001/pour" -H 'Content-Type: application/json' \
  -d "{\"batch_id\": $BATCH_B, \"bag_no\": \"BAG-CHANGED\"}" >/dev/null
curl -sS "$BASE/submission-records?group_id=1" \
  | jq '.[0].cups[] | select(.cup_code=="C0001")'

step "7. 对 C0001 报错 -> 整组撤回；撤回后追查 BAG-R1 仍能查到当时的 C0001"
curl -sS -X POST "$BASE/cups/C0001/report" | jq '{kind, voided_codes, new_group_id}'
curl -sS "$BASE/traces?batch_id=$BATCH_A&bag_no=BAG-R1" \
  | jq '{confirmed: [.confirmed_cups[] | {group_id, cup_code, taster}], legacy: .legacy_pending_groups}'

step "8. 补冲新组不指派评员直接交杯 -> 留档与追查均标明缺评员"
NEWG=$(curl -sS "$BASE/repour-sheets" | jq -r '.[0].new_group_id')
for code in $(curl -sS "$BASE/groups/$NEWG" | jq -r '.cups[].code'); do
  curl -sS -X POST "$BASE/cups/$code/pour" -H 'Content-Type: application/json' \
    -d "{\"batch_id\": $BATCH_A, \"bag_no\": \"BAG-NOTASTER\"}" >/dev/null
done
NEWCODES=$(curl -sS "$BASE/groups/$NEWG" | jq -c '[.cups[].code]')
curl -sS -X POST "$BASE/submissions" -H 'Content-Type: application/json' \
  -d "{\"cup_codes\": $NEWCODES}" | jq '{id, status, taster}'
curl -sS "$BASE/submission-records?group_id=$NEWG" | jq '.[0] | {group_id, taster, taster_missing}'
curl -sS "$BASE/traces?batch_id=$BATCH_A&bag_no=BAG-NOTASTER" \
  | jq '[.confirmed_cups[] | {cup_code, taster, taster_missing}]'
