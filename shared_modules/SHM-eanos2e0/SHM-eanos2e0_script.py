"""Run setup scripts on the server tiers of a blueprint's resource, over the OpenShift API tunnel.

A plug-in build item gets the resource, not a server, so each one names the server tier it works
on (the name of a server build item in the same blueprint) and this module finds that tier's VM.
Scripts travel through kubevirt_api_tunnel, so CloudBolt needs no route to the guests.

    from shared_modules import vm_tier_scripts as tiers

    server = tiers.tier_server(resource, "DB")
    output = tiers.run(server, tiers.enable_package_repos() + "sudo dnf -y install mariadb-server")
    script = tiers.write_file("/etc/app/config.json", text, mode="0640", group="apache")

tier_server and run raise TierError with a message that can go straight to the job's error field.
"""

import base64
import re

import paramiko

from common.methods import set_progress
from shared_modules import kubevirt_api_tunnel


class TierError(Exception):
    """A tier has no VM, or a script failed on it."""


def clean(value, default=""):
    """A plug-in input as text: an input left empty renders as an empty string or the word None."""
    value = (value or "").strip()
    return default if value in ("", "None") else value


def tier_servers(resource, tier):
    """The active servers a server build item built for this resource, by the build item's name."""
    return list(
        resource.server_set.filter(status="ACTIVE", service_item__name=tier).order_by("hostname")
    )


def tier_server(resource, tier):
    """The one VM of a tier. More than one is refused: these steps configure a single node."""
    if resource is None:
        raise TierError("This step runs as a blueprint build item and found no resource to work on.")
    servers = tier_servers(resource, tier)
    if not servers:
        built = sorted({s.service_item.name for s in resource.server_set.all() if s.service_item})
        raise TierError(
            f"The resource has no active server from a build item named '{tier}'. "
            f"Server build items that built servers: {', '.join(built) or 'none'}."
        )
    if len(servers) > 1:
        raise TierError(f"Tier '{tier}' has {len(servers)} servers; this step supports one.")
    return servers[0]


# Every script starts here: stop at the first failing command, and let first-boot configuration
# finish so a package install never collides with it. cloud-init exits non-zero for a degraded but
# finished boot, which is no reason to stop.
PREAMBLE = """set -euo pipefail
if command -v cloud-init >/dev/null 2>&1; then sudo cloud-init status --wait >/dev/null 2>&1 || true; fi
"""

# RHEL guests that are not registered with Red Hat have no package repositories. Without a Red Hat
# Subscription connection (see enable_package_repos), CentOS Stream 9 BaseOS and AppStream are added
# when dnf has no repository. That installs the tiers, but the guest cannot be patched later: Stream
# and RHEL packages conflict (openssl-fips-provider is one). A registered guest is left alone.
# Repository layout and keys: https://www.centos.org/download/mirrors/ https://www.centos.org/keys/
ENABLE_PACKAGE_REPOS = """if [ -z "$(sudo dnf -q repolist --enabled 2>/dev/null)" ]; then
  echo "No package repositories on this guest; adding CentOS Stream 9 BaseOS and AppStream."
  sudo tee /etc/yum.repos.d/centos-stream.repo >/dev/null <<'REPO'
[cs9-baseos]
name=CentOS Stream 9 - BaseOS
baseurl=https://mirror.stream.centos.org/9-stream/BaseOS/$basearch/os/
gpgcheck=1
gpgkey=https://www.centos.org/keys/RPM-GPG-KEY-CentOS-Official https://www.centos.org/keys/RPM-GPG-KEY-CentOS-Official-SHA256
enabled=1

[cs9-appstream]
name=CentOS Stream 9 - AppStream
baseurl=https://mirror.stream.centos.org/9-stream/AppStream/$basearch/os/
gpgcheck=1
gpgkey=https://www.centos.org/keys/RPM-GPG-KEY-CentOS-Official https://www.centos.org/keys/RPM-GPG-KEY-CentOS-Official-SHA256
enabled=1
REPO
fi
"""

# A connection with this name holds the Red Hat organization ID as its username and an activation
# key as its password. With Simple Content Access, registering is all a guest needs to get Red Hat's
# BaseOS and AppStream repositories; nothing is attached.
# https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/9/html/automatically_installing_rhel/registering-rhel-by-using-subscription-manager_rhel-installer
# https://access.redhat.com/articles/simple-content-access
RED_HAT_CONNECTION = "Red Hat Subscription"

# Organization IDs are digits; activation key names are letters, digits, '-', '_' and '.'. Checking them
# here also means they can go into the shell between single quotes.
_ORG_ID = re.compile(r"^[0-9]{1,20}$")
_ACTIVATION_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")


def enable_package_repos():
    """Shell that gives a guest with no package repository its repositories.

    With the Red Hat Subscription connection, an unregistered RHEL guest is registered with Red Hat
    and gets Red Hat's own repositories, so Install updates can patch it later. Without it, the
    guest gets CentOS Stream 9 (ENABLE_PACKAGE_REPOS).
    """
    from utilities.models import ConnectionInfo

    conn = ConnectionInfo.objects.filter(name=RED_HAT_CONNECTION).first()
    if conn is None:
        return ENABLE_PACKAGE_REPOS
    org = (conn.username or "").strip()
    key = (conn.password or "").strip()
    if not _ORG_ID.match(org) or not _ACTIVATION_KEY.match(key):
        # Fails inside the script, so the step reports it like any other script failure.
        return (
            f"echo \"The '{RED_HAT_CONNECTION}' connection needs the Red Hat organization ID as its "
            "username and an activation key name as its password.\" >&2\nexit 1\n"
        )
    # The key is on the subscription-manager command line for the moment it runs; run() never logs
    # the script. An earlier build's Stream repository file is removed once Red Hat's repos exist.
    return f"""if command -v subscription-manager >/dev/null 2>&1 && ! sudo subscription-manager identity >/dev/null 2>&1; then
  echo "Registering this guest with Red Hat."
  sudo subscription-manager register --org='{org}' --activationkey='{key}'
  if ! sudo dnf -q repolist --enabled 2>/dev/null | grep -q '^rhel-'; then
    echo "The guest is registered with Red Hat but has no Red Hat repository: check that the organization's subscriptions include RHEL." >&2
    exit 1
  fi
  sudo rm -f /etc/yum.repos.d/centos-stream.repo
fi
""" + ENABLE_PACKAGE_REPOS


def write_file(path, content, mode="0644", owner="root", group="root"):
    """Shell that writes text to a root-owned file on the guest.

    The text travels base64-encoded, so no quoting in it can break the script and a secret in it
    never appears in a process list.
    """
    encoded = base64.b64encode(content.encode()).decode()
    return (
        f"sudo install -d -m 0755 \"$(dirname '{path}')\"\n"
        f"echo '{encoded}' | base64 -d | sudo install -m {mode} -o {owner} -g {group} /dev/stdin '{path}'\n"
    )


def run(server, script, timeout=1800):
    """Run a script on a tier's VM and log what it printed; return the output.

    The script itself is never logged, because it can carry a password.
    """
    set_progress(f"Opening the API tunnel to {server.hostname} and waiting for it to accept SSH")
    try:
        # A VM that was just built may not have its address, sshd or SSH key yet.
        kubevirt_api_tunnel.wait_for_ssh(server)
        exit_code, output = kubevirt_api_tunnel.run_script(server, PREAMBLE + script, timeout=timeout)
    except kubevirt_api_tunnel.TunnelError as error:
        raise TierError(str(error))
    except (paramiko.SSHException, EOFError, OSError) as error:
        raise TierError(f"The SSH session to {server.hostname} failed: {error}")
    set_progress(output or "(the script printed nothing)")
    if exit_code:
        last_lines = "\n".join(output.strip().splitlines()[-15:])
        raise TierError(f"The script on {server.hostname} exited with code {exit_code}:\n{last_lines}")
    return output


def remember(resource, name, value, label, cf_type="STR", show=False, description=""):
    """Store a value on the resource as a parameter, creating the parameter the first time.

    Build items that run in parallel can both try to create the same parameter; the loser of that
    race finds it already there.
    """
    from django.db import IntegrityError
    from infrastructure.models import CustomField

    defaults = dict(
        label=label, type=cf_type, description=description, show_on_servers=False, show_as_attribute=show
    )
    try:
        CustomField.objects.get_or_create(name=name, defaults=defaults)
    except IntegrityError:
        CustomField.objects.get(name=name)
    resource.set_value_for_custom_field(name, value)
