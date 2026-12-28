#!/usr/bin/env bash
# Verification gate: shellcheck every script in this repo.
set -euo pipefail
cd "$(dirname "$0")/.."
mapfile -t scripts < <(find . -name '*.sh' -not -path './.git/*')
shellcheck "${scripts[@]}"
python3 -B scripts/tests/test_nginx_proof_prestart.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_inference_metrics.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_observation_spool.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_inference_observations.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_observation_io.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_platform_dns_health.py
python3 scripts/tests/test_settings_bootstrap.py
python3 -B scripts/tests/test_backup_storage.py
python3 -B scripts/tests/test_candidate_core_vzdump_hook.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_core_pbs_monitor.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_backup_health_summary.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_pbs_capacity_probe.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_pbs_capacity_monitor.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_discord_ops_alerts.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_llm_health.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_hardware_observations.py
bash scripts/verify-llm-health-external.sh
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_staging_health.py
python3 scripts/tests/test_isolated_core.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_candidate_synthetic_login.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_isolated_services.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_ssh_transit.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_candidate_llm.py
python3 scripts/tests/test_db_pbs_backup.py
python3 -B scripts/tests/test_dev_tls_backup.py
python3 -B scripts/tests/test_dev_tls_export.py
PYTHONDONTWRITEBYTECODE=1 python3 scripts/tests/test_production_network.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_pve_guest_start_retry.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_production_health.py
python3 -B scripts/tests/test_qdevice_activation.py
python3 -B scripts/tests/test_create_pbs_vm.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_node_registration.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_cpu_isolation.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_cpu_isolation_rebind.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_inventory_readiness.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_apply_os_catalog_guard.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_image_registration.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_deploy_console.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_deploy_environment.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_prepare_dev_deploy_key.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_ci_netbird.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_check_ci_ssh.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_dev_deploy_receiver.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_dev_delivery_preflight.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_verify_production_backup.py
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/tests/test_signup_mailbox.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_core.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_workflow_alerts.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_workflow_reader.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_workflow_transport.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_deployment_evidence.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_agent.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_checks_external.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_checks_platform.py
PYTHONDONTWRITEBYTECODE=1 python3 -B ops-watch/tests/test_checks_backup.py

smoke_readiness="HH=\$(pct exec \"\$CTID\" -- curl -sS -o /dev/null -w '%{http_code}' http://localhost:8080/actuator/health/readiness)"
grep -Fq "$smoke_readiness" scripts/smoke-account-ops.sh || {
  echo "verify: maintenance smoke must probe actuator readiness" >&2
  exit 1
}
if grep -F 'actuator/health' scripts/smoke-account-ops.sh | grep -Fv 'actuator/health/readiness' >/dev/null; then
  echo "verify: maintenance smoke must not probe aggregate actuator health" >&2
  exit 1
fi

# This tree is a sanitized copy, and the way it stops being one is that a value
# from the original arrives with a mirrored change. Once that happens the two
# trees agree and no comparison between them can notice, so the check runs from
# this side and asks only what this side can answer.
# shellcheck source=scripts/sanitization-check.sh
. scripts/sanitization-check.sh
sanitization_selftest
sanitization_check

# Scheduled units must not depend on a script's execute bit. Cron entries did,
# and because two of the scripts are committed non-executable every backup and
# health run died at exec for ten days with the error going nowhere. A unit that
# names a repo script directly would reintroduce exactly that.
unit_fail=0
# Materialise the list first, then refuse an empty one. `find hosts … 2>/dev/null`
# piped straight into the loop walks zero units when `hosts/` is renamed or
# absent and reports success -- and the count printed at the end comes from the
# lint array instead, so the number corroborates the lie. A tree with no units
# is a broken checkout, not a clean one.
units_list="$(mktemp)"
trap 'rm -f "$units_list"' EXIT
find hosts -name '*.service' > "$units_list" 2>/dev/null || true
if [ ! -s "$units_list" ]; then
  echo "verify: no systemd units found under hosts/ — the search itself is broken" >&2
  exit 1
fi
unit_count=$(grep -c '' "$units_list")
while IFS= read -r unit; do
  while IFS= read -r line; do
    # The command word is whatever follows the directive, minus systemd's
    # optional prefix characters (-, @, :, +, !).
    cmd=${line#*=}
    cmd=${cmd#"${cmd%%[![:space:]]*}"}
    cmd=$(printf '%s' "$cmd" | sed 's/^[-@:+!]*//')
    case "$cmd" in
      /bin/sh*|/bin/bash*|/usr/bin/env*|/usr/bin/bash*|/usr/bin/sh*) continue ;;
    esac
    case "$cmd" in
      *"/infra/scripts/"*)
        echo "verify: $unit runs a repo script without an interpreter: $cmd" >&2
        echo "        prefix it with /bin/bash so the execute bit cannot break the schedule" >&2
        unit_fail=1
        ;;
    esac
  done < <(grep -hE '^(ExecStart|ExecStartPre|ExecStartPost|ExecStop|ExecReload)=' "$unit" || true)
done < "$units_list"
[ "$unit_fail" -eq 0 ] || { echo "verify: scheduled-unit check failed" >&2; exit 1; }

echo "infra-example verify OK (${#scripts[@]} scripts, $unit_count scheduled units)"
