"""Blueprint teardown item: unregisters a resource's VMs from Red Hat before CloudBolt deletes them.

Build registers each RHEL guest with Red Hat (shared_modules/SHM-eanos2e0). Deleting the VM does not
remove that registration, so the guest would stay in the Red Hat inventory. This runs a short guest
script over the API tunnel (shared_modules/SHM-wkubiao7) on every active VM that is running. A guest that
is not registered, or is not RHEL, is left alone. A VM that is off or cannot be reached is skipped with a
progress line and never stops the teardown.
"""

from common.methods import set_progress
from shared_modules import kubevirt_api_tunnel

# subscription-manager unregister removes the guest's Red Hat registration and its subscriptions:
# https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/9/html/automatically_installing_rhel/registering-rhel-by-using-subscription-manager_rhel-installer
UNREGISTER_SCRIPT = """if command -v subscription-manager >/dev/null 2>&1 && sudo subscription-manager identity >/dev/null 2>&1; then
  sudo subscription-manager unregister
else
  echo "not registered"
fi
"""


def _unregister(server):
    if server.power_status != "POWERON":
        return f"Skipped {server.hostname}: the VM is not running."
    exit_code, output = kubevirt_api_tunnel.run_script(server, UNREGISTER_SCRIPT, timeout=120)
    result = (output or "").strip().splitlines()
    last = result[-1] if result else "no output"
    if exit_code:
        raise RuntimeError(f"the script exited with code {exit_code}: {last}")
    return f"{server.hostname}: {last}"


def run(job, resource=None, **kwargs):
    if resource is None:
        return "WARNING", "", "No resource to tear down."
    done, problems = [], []
    for server in resource.server_set.filter(status="ACTIVE"):
        try:
            message = _unregister(server)
            set_progress(message)
            done.append(message)
        except Exception as error:  # noqa: BLE001 - report it and let the VM be deleted
            message = f"Could not unregister {server.hostname} from Red Hat: {error}"
            set_progress(message)
            problems.append(message)
    if problems:
        return "WARNING", " ".join(done), " ".join(problems)
    return "SUCCESS", " ".join(done) or "This resource has no active VMs.", ""
