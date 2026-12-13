#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

test_mode="${LARM_RELEASE_ACTIVATOR_TEST_MODE:-0}"
if [[ "${test_mode}" == "1" ]]; then
  candidate_root="${LARM_RELEASE_CANDIDATE_ROOT:?required in test mode}"
  inbox_root="${LARM_RELEASE_INBOX_ROOT:?required in test mode}"
  release_root="${LARM_RELEASE_ROOT:?required in test mode}"
  current_link="${LARM_RELEASE_CURRENT:?required in test mode}"
  state_root="${LARM_RELEASE_STATE_ROOT:?required in test mode}"
  public_key="${LARM_RELEASE_PUBLIC_KEY:?required in test mode}"
  provider_config_root="${LARM_PROVIDER_CONFIG_ROOT:?required in test mode}"
else
  [[ "$(id -u)" -eq 0 ]] || { echo "release activator must run as root" >&2; exit 1; }
  candidate_root=/srv/ai/apps/larm-candidates
  inbox_root=/var/lib/larm/release-inbox
  release_root=/srv/ai/apps/larm-releases
  current_link=/srv/ai/apps/larm-current
  state_root=/var/lib/larm/release-controller
  public_key=/etc/larm/release-signing.pub
  provider_config_root=/var/lib/larm/provider-config
fi

fail() { echo "$*" >&2; exit 1; }
for path in "${candidate_root}" "${inbox_root}" "${release_root}" "${current_link}" "${state_root}" "${public_key}" "${provider_config_root}"; do
  [[ "${path}" == /* && "${path}" != "/" ]] || fail "release activator paths must be absolute and non-root"
done
for root in "${candidate_root}" "${inbox_root}" "${release_root}" "${state_root}"; do
  [[ -d "${root}" && ! -L "${root}" ]] || fail "release activator root is missing or unsafe: ${root}"
done
[[ -d "${provider_config_root}" && ! -L "${provider_config_root}" ]] \
  || fail "provider config root is missing or unsafe"
[[ -f "${public_key}" && ! -L "${public_key}" && "$(stat -c '%h' -- "${public_key}")" -eq 1 ]] \
  || fail "release public key is missing or unsafe"
if [[ "${test_mode}" != "1" ]]; then
  [[ "$(stat -c '%U:%G:%a' -- "${public_key}")" == "root:root:644" ]] \
    || fail "release public key must be root-owned with mode 0644"
fi

exec 9>"${state_root}/activation.lock"
flock -n 9 || fail "another release activation is running"
request="${inbox_root}/request.json"
[[ -f "${request}" && ! -L "${request}" && "$(stat -c '%h' -- "${request}")" -eq 1 ]] \
  || fail "no safe signed release request is pending"
[[ "$(stat -c '%s' -- "${request}")" -le 65536 ]] || fail "signed release request is too large"

work="$(mktemp -d "${state_root}/.activation.XXXXXX")"
staging=""
trap 'rm -rf -- "${work:-}" "${staging:-}" "${release_root}/.current-next.$$" "${release_root}/.current-recovery.$$"' EXIT
jq -e '
  keys == ["intent","schemaVersion","signature"]
  and .schemaVersion == 1
  and (.intent | type == "object")
  and (.signature | type == "string" and test("^[A-Za-z0-9+/]+={0,2}$"))
' "${request}" >/dev/null || fail "signed release request schema is invalid"
jq -cS '.intent' "${request}" >"${work}/intent.json"
jq -er .signature "${request}" | base64 -d >"${work}/signature.bin" \
  || fail "release request signature encoding is invalid"
openssl dgst -sha256 -verify "${public_key}" -signature "${work}/signature.bin" "${work}/intent.json" >/dev/null \
  || fail "release request signature is not trusted"
jq -e '
  keys == ["candidatePath","commit","manifestSha256","requestedAt","schemaVersion"]
  and .schemaVersion == 1
  and (.commit | type == "string" and test("^[a-f0-9]{40}$"))
  and (.candidatePath | type == "string")
  and (.manifestSha256 | type == "string" and test("^[a-f0-9]{64}$"))
  and (.requestedAt | type == "string")
  and (.requestedAt | fromdateiso8601 | type == "number")
' "${work}/intent.json" >/dev/null || fail "trusted release intent schema is invalid"
commit="$(jq -er .commit "${work}/intent.json")"
candidate="$(jq -er .candidatePath "${work}/intent.json")"
manifest_sha256="$(jq -er .manifestSha256 "${work}/intent.json")"
[[ "${candidate}" == "${candidate_root}/${commit}" ]] || fail "release intent candidate path is outside the fixed slot"
[[ -d "${candidate}" && ! -L "${candidate}" ]] || fail "release candidate is missing or unsafe"
[[ "$(realpath -e -- "${candidate}")" == "${candidate}" ]] || fail "release candidate path traverses a symlink"

safe_tree() {
  local root="$1" link target resolved
  if find -P "${root}" -mindepth 1 ! \( -type d -o -type f -o -type l \) -print -quit | grep -q .; then
    return 1
  fi
  while IFS= read -r -d '' link; do
    target="$(readlink -- "${link}")" || return 1
    [[ "${target}" != /* ]] || return 1
    resolved="$(realpath -m -- "$(dirname -- "${link}")/${target}")"
    [[ "${resolved}" == "${root}" || "${resolved}" == "${root}/"* ]] || return 1
  done < <(find -P "${root}" -mindepth 1 -type l -print0)
}

payload_digest() {
  local root="$1"
  (
    cd "${root}"
    while IFS= read -r -d '' entry; do
      [[ "${entry}" != "./release-manifest.json" ]] || continue
      if [[ -L "${entry}" ]]; then
        printf 'l\0%s\0%s\0' "${entry}" "$(stat -c '%a' -- "${entry}")"
        readlink -z -- "${entry}"
      elif [[ -d "${entry}" ]]; then
        printf 'd\0%s\0%s\0' "${entry}" "$(stat -c '%a' -- "${entry}")"
      else
        printf 'f\0%s\0%s\0' "${entry}" "$(stat -c '%a' -- "${entry}")"
        sha256sum -- "${entry}" | awk '{printf "%s%c", $1, 0}'
      fi
    done < <(find -P . -mindepth 1 \( -type d -o -type f -o -type l \) -print0 | sort -z)
  ) | sha256sum | awk '{print $1}'
}

write_status() {
  local stage="$1" result="$2" reason="${3:-}" observed="${4:-}"
  jq -n --arg operationId "${manifest_sha256}" --arg desiredRelease "${commit}" \
    --arg observedRelease "${observed}" --arg stage "${stage}" --arg result "${result}" \
    --arg reason "${reason}" --arg updatedAt "$(date --utc +%Y-%m-%dT%H:%M:%SZ)" \
    '{schemaVersion:1,operationId:$operationId,desiredRelease:$desiredRelease,observedRelease:($observedRelease|if length>0 then . else null end),stage:$stage,result:$result,reason:($reason|if length>0 then . else null end),updatedAt:$updatedAt}' \
    >"${work}/status.json"
  chmod 0644 "${work}/status.json"
  mv -fT -- "${work}/status.json" "${state_root}/status.json"
}

current_release() {
  local active
  if [[ -L "${current_link}" ]]; then
    active="$(readlink -f -- "${current_link}" 2>/dev/null || true)"
    [[ "${active}" == "${release_root}/"* && -d "${active}" && ! -L "${active}" ]] \
      || return 1
    printf '%s\n' "${active}"
  elif [[ -e "${current_link}" ]]; then
    return 1
  fi
}

systemctl_run() {
  if [[ "${test_mode}" == "1" ]]; then
    printf '%s\n' "$*" >>"${state_root}/systemctl.log"
    [[ "${LARM_RELEASE_TEST_FAIL_SYSTEMCTL:-0}" != "1" ]]
  else
    systemctl "$@"
  fi
}

publish_provider_config() {
  local target="$1" source tmp
  if [[ "${test_mode}" == "1" && "${LARM_RELEASE_TEST_FAIL_PROVIDER_CONFIG:-0}" == "1" ]]; then
    return 1
  fi
  source="${target}/config/local-node/llama-swap.yaml"
  [[ -f "${source}" && ! -L "${source}" && "$(stat -c '%h' -- "${source}")" -eq 1 ]] \
    || fail "verified release has no safe llama-swap provider config"
  [[ "$(stat -c '%s' -- "${source}")" -le 1048576 ]] \
    || fail "llama-swap provider config is too large"
  # Replacing an identical watched file restarts resident model processes.
  # Keep its inode when both content and the managed permissions already match.
  if [[ -f "${provider_config_root}/llama-swap.yaml" && ! -L "${provider_config_root}/llama-swap.yaml" \
      && "$(stat -c '%h:%a' -- "${provider_config_root}/llama-swap.yaml")" == "1:644" ]] \
    && { [[ "${test_mode}" == "1" ]] || [[ "$(stat -c '%u' -- "${provider_config_root}/llama-swap.yaml")" == "0" ]]; } \
    && cmp -s -- "${source}" "${provider_config_root}/llama-swap.yaml"; then
    return 0
  fi
  tmp="$(mktemp "${provider_config_root}/.llama-swap.XXXXXX")"
  cp -- "${source}" "${tmp}"
  chmod 0644 "${tmp}"
  if [[ "${test_mode}" != "1" ]]; then chown root:root "${tmp}"; fi
  mv -fT -- "${tmp}" "${provider_config_root}/llama-swap.yaml"
}

log_activation_event() {
  local event="$1" result="${2:-running}" observed="${3:-}"
  local message
  message="$(jq -cn \
    --arg timestamp "$(date --utc +%Y-%m-%dT%H:%M:%SZ)" \
    --arg event "${event}" \
    --arg releaseCommit "${commit}" \
    --arg configRevision "$(jq -er .configRevision "${candidate}/release-manifest.json")" \
    --arg result "${result}" \
    --arg observedRelease "${observed}" \
    '{timestamp:$timestamp,event:$event,releaseCommit:$releaseCommit,configRevision:$configRevision,
      result:$result,observedRelease:($observedRelease|if length > 0 then . else null end)}')"
  if [[ "${test_mode}" == "1" ]]; then
    printf '%s\n' "${message}" >>"${state_root}/activation-events.jsonl"
  else
    logger --tag larm-release-activator -- "${message}"
  fi
}

verify_health() {
  local target="$1" expected_commit expected_revision expected_version health ready openapi models activity profiles token=""
  expected_commit="$(jq -er .commit "${target}/release-manifest.json")"
  expected_revision="$(jq -er .configRevision "${target}/release-manifest.json")"
  expected_version="$(jq -er .larmVersion "${target}/release-manifest.json")"
  if [[ "${test_mode}" == "1" ]]; then
    [[ "${LARM_RELEASE_TEST_FAIL_CONTRACT:-0}" != "1" ]]
    return
  fi
  # The daemon performs a real chat canary before READY.  A busy single-slot
  # worker can legitimately need most of TimeoutStartSec (330s), so activation
  # must not roll back a healthy generation after the former 30-second window.
  for _attempt in {1..360}; do
    if health="$(curl -fsS --max-time 3 http://127.0.0.1:9810/health 2>/dev/null)" \
      && ready="$(curl -fsS --max-time 3 http://127.0.0.1:9810/ready 2>/dev/null)" \
      && jq -e --arg commit "${expected_commit}" --arg revision "${expected_revision}" --arg version "${expected_version}" \
        '.status == "ok" and .releaseCommit == $commit and .configRevision == $revision and .version == $version' \
        <<<"${health}" >/dev/null \
      && jq -e '.status == "ready"' <<<"${ready}" >/dev/null; then
      break
    fi
    sleep 1
  done
  jq -e --arg commit "${expected_commit}" '.releaseCommit == $commit' <<<"${health:-null}" >/dev/null || return 1
  token="$(sed -n 's/^LARM_API_TOKEN=//p' /etc/larm/larm.env | head -n 1)"
  [[ -n "${token}" ]] || return 1
  openapi="$(curl -fsS --max-time 5 -H "Authorization: Bearer ${token}" http://127.0.0.1:9810/openapi.json)" \
    && models="$(curl -fsS --max-time 5 -H "Authorization: Bearer ${token}" http://127.0.0.1:9810/v1/models)" \
    && activity="$(curl -fsS --max-time 5 -H "Authorization: Bearer ${token}" http://127.0.0.1:9810/v1/activity)" \
    && profiles="$(curl -fsS --max-time 5 http://127.0.0.1:9810/v3/agent-profiles)" \
    || return 1
  jq -e '.openapi == "3.1.0" and (.paths["/v1/chat/completions"] | type == "object") and (.paths["/v1/audio/transcriptions"] | type == "object") and (.paths["/v1/audio/speech"] | type == "object")' \
    <<<"${openapi}" >/dev/null \
    && jq -e '.object == "list" and (.data | type == "array" and length > 0)' <<<"${models}" >/dev/null \
    && jq -e '.state == "idle" or .state == "active" or .state == "draining"' <<<"${activity}" >/dev/null \
    && jq -e --arg revision "${expected_revision}" '.contractVersion == "agent-connection.v3" and .catalogRevision == $revision' \
      <<<"${profiles}" >/dev/null
}

write_status "approved" "running"
cp -- "${work}/intent.json" "${work}/desired.json"
chmod 0600 "${work}/desired.json"
mv -fT -- "${work}/desired.json" "${state_root}/desired.json"

safe_tree "${candidate}" || { write_status "validated" "failed" "unsafe_candidate_tree"; fail "candidate tree is unsafe"; }
[[ -f "${candidate}/release-manifest.json" && ! -L "${candidate}/release-manifest.json" ]] \
  || { write_status "validated" "failed" "manifest_missing"; fail "candidate manifest is missing"; }
[[ "$(sha256sum "${candidate}/release-manifest.json" | awk '{print $1}')" == "${manifest_sha256}" ]] \
  || { write_status "validated" "failed" "manifest_signature_mismatch"; fail "candidate manifest changed after approval"; }
short="${commit:0:12}"
release="${release_root}/${short}"
if [[ ! -e "${release}" && ! -L "${release}" ]]; then
  staging="$(mktemp -d "${release_root}/.activating-${short}.XXXXXX")"
  cp -a --no-preserve=ownership -- "${candidate}/." "${staging}/"
  chown -R root:root -- "${staging}" 2>/dev/null || [[ "${test_mode}" == "1" ]]
  chmod 0755 -- "${staging}"
  find -P "${staging}" -type d -exec chmod go-w {} +
  find -P "${staging}" -type f -exec chmod go-w {} +
  safe_tree "${staging}" || { write_status "validated" "failed" "unsafe_copied_tree"; fail "copied candidate tree is unsafe"; }
  [[ "$(sha256sum "${staging}/release-manifest.json" | awk '{print $1}')" == "${manifest_sha256}" ]] \
    || { write_status "validated" "failed" "copied_manifest_mismatch"; fail "copied manifest does not match approval"; }
  jq -e --arg commit "${commit}" '
    keys == ["bunVersion","commit","configRevision","createdAt","larmVersion","payloadSha256","schemaVersion"]
    and .schemaVersion == 2 and .commit == $commit
    and (.configRevision | type == "string" and test("^[a-f0-9]{64}$"))
    and (.payloadSha256 | type == "string" and test("^[a-f0-9]{64}$"))
  ' "${staging}/release-manifest.json" >/dev/null \
    || { write_status "validated" "failed" "manifest_invalid"; fail "candidate manifest schema is invalid"; }
  expected_payload="$(jq -er .payloadSha256 "${staging}/release-manifest.json")"
  [[ "$(payload_digest "${staging}")" == "${expected_payload}" ]] \
    || { write_status "validated" "failed" "payload_digest_mismatch"; fail "candidate payload digest is invalid"; }
  mv -T -- "${staging}" "${release}"
  staging=""
else
  [[ -d "${release}" && ! -L "${release}" ]] || fail "release target is unsafe"
  [[ "$(sha256sum "${release}/release-manifest.json" | awk '{print $1}')" == "${manifest_sha256}" ]] \
    || fail "existing release target differs from the approved candidate"
fi
write_status "validated" "running"

previous="$(current_release || true)"
if [[ "${previous}" == "${release}" ]]; then
  if ! publish_provider_config "${release}"; then
    write_status "contract_verified" "failed" "provider_config_publish_failed" "${commit}"
    fail "active release provider config publication failed"
  fi
  if ! verify_health "${release}"; then
    if ! systemctl_run restart larm-daemon.service || ! verify_health "${release}"; then
      write_status "contract_verified" "failed" "contract_failure" "${commit}"
      fail "active release contract verification failed"
    fi
  fi
  write_status "contract_verified" "succeeded" "" "${commit}"
  rm -f -- "${request}"
  exit 0
fi
if [[ -f "${provider_config_root}/llama-swap.yaml" && ! -L "${provider_config_root}/llama-swap.yaml" ]]; then
  cp -- "${provider_config_root}/llama-swap.yaml" "${work}/provider-config.previous"
fi
next="${release_root}/.current-next.$$"
ln -s -- "${release}" "${next}"
mv -Tf -- "${next}" "${current_link}"
if [[ -n "${previous}" ]]; then
  printf '%s\n' "${previous}" >"${work}/previous"
  chmod 0600 "${work}/previous"
  mv -fT -- "${work}/previous" "${state_root}/previous"
fi
write_status "activated" "running" "" "${commit}"
log_activation_event "config_reload_started" "running" "${commit}"
if ! publish_provider_config "${release}" \
  || ! systemctl_run restart larm-daemon.service \
  || ! verify_health "${release}"; then
  rollback_ok=1
  if [[ -n "${previous}" && -d "${previous}" && ! -L "${previous}" ]]; then
    recovery="${release_root}/.current-recovery.$$"
    ln -s -- "${previous}" "${recovery}"
    mv -Tf -- "${recovery}" "${current_link}"
    publish_provider_config "${previous}" || rollback_ok=0
    systemctl_run restart larm-daemon.service || rollback_ok=0
    verify_health "${previous}" || rollback_ok=0
  else
    rm -f -- "${current_link}"
    if [[ -f "${work}/provider-config.previous" ]]; then
      cp -- "${work}/provider-config.previous" "${provider_config_root}/.llama-swap.restore.$$"
      chmod 0644 "${provider_config_root}/.llama-swap.restore.$$"
      mv -fT -- "${provider_config_root}/.llama-swap.restore.$$" "${provider_config_root}/llama-swap.yaml"
    else
      rm -f -- "${provider_config_root}/llama-swap.yaml"
    fi
    systemctl_run stop larm-daemon.service || true
  fi
  observed=""
  if [[ -n "${previous}" && -f "${previous}/release-manifest.json" ]]; then
    observed="$(jq -r '.commit // empty' "${previous}/release-manifest.json")"
  fi
  reason="activation_contract_failure_rolled_back"
  [[ "${rollback_ok}" == "1" ]] || reason="activation_rollback_failed"
  write_status "contract_verified" "failed" "${reason}" "${observed}"
  log_activation_event "config_reload_completed" "failed" "${observed}"
  fail "release activation failed contract verification and was rolled back"
fi
write_status "contract_verified" "succeeded" "" "${commit}"
log_activation_event "config_reload_completed" "succeeded" "${commit}"
rm -f -- "${request}"
echo "LARM release ${short} passed trusted activation and lightweight contract verification"
