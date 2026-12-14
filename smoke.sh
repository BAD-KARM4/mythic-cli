#!/bin/bash
# Живая проверка mythic-management против экземпляра Mythic: путь атаки от сборки нагрузки до задач маяку
# и операции управления (операция, метки, отчёт, сведения о нагрузке).
#
#   smoke.sh <файл учётных данных> [номер живого маяка]
# Файл — того же вида, что платформа кладёт в под (/etc/mythic-management/credentials): MYTHIC_HOST, MYTHIC_PORT,
# MYTHIC_USERNAME, MYTHIC_PASSWORD, MYTHIC_CALLBACK_HOST, MYTHIC_LISTENER_PORTS.
# Сценарий создаёт и убирает за собой тип метки, набор параметров профиля, отчёт, нагрузку и задачу
# маяку (если задан номер маяка); операторов, токены и операции не трогает.
set -uo pipefail
creds="$1"
callback="${2:-}"
here="$(cd "$(dirname "$0")" && pwd)"
cli="$here/mythic-management"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
pass=0; fail=0
mark="mythic-management-smoke-$$"

check() {  # check <ожидаемый код> <аргументы…>: печатает одну строку итога
  local expected="$1"; shift
  local out code
  out=$("$cli" --config "$creds" "$@" 2>&1); code=$?
  if [ "$code" = "$expected" ]; then
    pass=$((pass + 1)); printf '  ок   %s\n' "$*"
  else
    fail=$((fail + 1)); printf '  СБОЙ %s → код %s\n' "$*" "$code"; echo "$out" | head -c 400; echo
  fi
}
expect_output() {  # expect_output <подстрока> <аргументы…>: в выводе должна быть подстрока
  local needle="$1"; shift
  local out
  out=$("$cli" --config "$creds" "$@" 2>&1)
  if echo "$out" | grep -qF -- "$needle"; then
    pass=$((pass + 1)); printf '  ок   %s → «%s»\n' "$*" "$needle"
  else
    fail=$((fail + 1)); printf '  СБОЙ %s → нет «%s»\n' "$*" "$needle"; echo "$out" | head -c 400; echo
  fi
}
field() {  # field <выражение над ответом data>: значение поля ответа последней команды
  "$cli" --config "$creds" "${@:2}" | python3 -c 'import json, sys; print(eval(sys.argv[1], {"d": json.load(sys.stdin)["data"]}))' "$1"
}

echo "== экземпляр и каталог"
check 0 status
expect_output '"operation"' status
check 0 profile list
check 0 profile params http
check 0 agent-type list
check 0 agent-type info poseidon
check 0 command list poseidon
check 0 command params poseidon upload
echo "== слушатели"
check 0 listener list
expect_output '"20000": true' listener list
check 1 listener list --no-check --host 127.0.0.1 --port 9 --timeout 1 || true
echo "== нагрузки"
check 0 payload build --type poseidon --os linux --arch amd64 --build static=true --output "$work" --timeout 300
expect_output '.exe' --config "$creds" payload build --type apollo --os windows --output "$work" --timeout 300
check 0 payload list --limit 3
check 1 payload build --type poseidon --os windows --output "$work"
check 1 payload build --type poseidon --listener 65000 --output "$work"
check 1 payload build --type poseidon --build bogus=1 --output "$work"
uuid="$(field 'd["uuid"]' payload build --type poseidon --os linux --arch amd64 --build static=true --command shell --description "$mark" --timeout 300)"
echo "== сведения о нагрузке"
expect_output '"payloadcommands"' payload show "$uuid"
check 0 payload extra "$uuid" --only ioc
check 0 payload extra "$uuid" --only steps
check 0 payload export "$uuid"
check 0 payload wrapper-list
check 1 payload show 00000000-0000-0000-0000-000000000000
echo "== собранное и справочники"
check 0 task list --limit 3
check 0 file list
check 0 file tree
check 0 artifact list
check 0 credential list
check 0 keylog list
check 0 callback graph
check 0 translation list
echo "== операция, операторы, настройки (чтение)"
check 0 operation show
check 0 operation list
check 0 operation log-list --limit 5
check 0 operator list
check 0 operator member-list
check 0 operator preferences
check 0 setting show
check 0 invite list
check 0 token api-list
check 0 token list --limit 5
check 0 attack list --search T1059 --limit 5
check 0 tagtype list
check 0 tag list --limit 5
check 0 eventing list
check 0 eventing instance-list
check 0 eventing approval-list
check 0 command disable-list
check 0 service list
check 0 browser container-list
check 0 browser script-list --type poseidon
echo "== метки, набор параметров, отчёт: создать и убрать"
type_id="$(field 'd["id"]' tagtype add --name "$mark" --color blue)"
check 0 tagtype remove "$type_id"
check 0 profile instance-add --profile http --name "$mark" --set callback_port=8443
expect_output '"instance_name": "'"$mark"'"' profile instance-list --name "$mark"
check 0 profile instance-remove "$mark"
check 1 profile instance-remove "$mark"
check 0 report generate --format json --output "$work"
report="$(field 'd["reports"][0]["id"]' report list)"
check 0 report download "$report" --output "$work"
check 0 file preview "$report"
echo "== общий флаг у команды с тем же именем"
check 0 payload host-add --payload "$uuid" --host "$mark" --timeout 5
check 0 payload host-list --host "$mark"
check 1 payload host-list --host "$mark" --port 9 --timeout 1   # --host остался команде, --port — подключению
for id in $("$cli" --config "$creds" payload host-list --host "$mark" | python3 -c 'import json, sys; print(" ".join(str(h["id"]) for h in json.load(sys.stdin)["data"]["hosts"]))'); do
  check 0 payload host-remove "$id"
done

if [ -n "$callback" ]; then
  echo "== с маяком $callback"
  check 0 callback show "$callback"
  check 0 callback port-list --callback "$callback"
  check 0 token list --callback "$callback"
  check 0 command loaded --callback "$callback"
  loaded="$(field 'd["loaded"][0]["id"]' command load "$callback" listtasks)"
  expect_output '"listtasks"' command loaded --callback "$callback"
  check 0 command unload "$loaded"
  check 1 command unload "$loaded"
  task="$(field 'd["id"]' shell "$callback" "echo $mark" --timeout 90)"
  expect_output "$mark" task output "$task" --no-wait
  check 0 task comment "$task" "$mark"
  check 0 task artifact "$task"
  type_id="$(field 'd["id"]' tagtype add --name "$mark" --color blue)"
  tag="$(field 'd["id"]' tag add --type "$type_id" --callback "$callback" --source mythic-management --data smoke="$mark")"
  expect_output "\"$mark\"" tag list --type "$mark"
  check 0 tag remove "$tag"
  check 0 tagtype remove "$type_id"
  check 0 attack add "$task" T1059.004
  expect_output 'T1059.004' attack task "$task"
  for id in $("$cli" --config "$creds" attack task "$task" | python3 -c 'import json, sys; print(" ".join(str(t["id"]) for t in json.load(sys.stdin)["data"]["techniques"]))'); do
    check 0 attack remove "$id"
  done
  check 0 profile export "$callback"
fi

echo "итог: ok $pass, сбоев $fail"
[ "$fail" = 0 ]
