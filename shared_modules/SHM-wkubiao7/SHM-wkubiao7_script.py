"""SSH and raw TCP to an OpenShift Virtualization VM, tunnelled through the cluster API.

The tunnel is KubeVirt's port-forward subresource, which reaches the VM only through its pod network
interface, so CloudBolt needs no route to the guest but the VM needs a pod network (masquerade) NIC
as its first interface.

    from shared_modules import kubevirt_api_tunnel

    exit_code, output = kubevirt_api_tunnel.run_script(server, "hostname")   # one script over SSH
    transport = kubevirt_api_tunnel.connect_ssh(server)                      # paramiko.Transport
    kubevirt_api_tunnel.wait_for_ssh(server)                                 # a VM that was just built
    sock = kubevirt_api_tunnel.ApiTunnel(server, port=5432)                  # any guest TCP port

Every function raises TunnelError, with a message the requester can act on, when the tunnel cannot
be opened. TunnelUnsupported, a TunnelError, means the VM's networking can never be tunnelled to, so
waiting will not help. Close what you open: transport.close() or sock.close().
"""

import io
import socket
import ssl
import time

import paramiko
import websocket

from common.methods import find_key_material, set_progress
from utilities.exceptions import NotFoundException

SSH_PORT = 22
HANDSHAKE_TIMEOUT_SECONDS = 30
# How long a new VM may refuse the kind of login CloudBolt holds before that counts as final:
# cloud-init can switch password logins on a little after sshd starts.
LOGIN_KIND_GRACE_SECONDS = 120
SCRIPT_TIMEOUT_SECONDS = 600
# How long to wait for a VM that is starting or has just restarted to report its address.
ADDRESS_WAIT_SECONDS = 180
ADDRESS_POLL_SECONDS = 5
STARTING_PHASES = ("Pending", "Scheduling", "Scheduled")


class TunnelError(Exception):
    """The API tunnel could not be opened; the message says why in terms the requester can act on."""


class TunnelUnsupported(TunnelError):
    """The VM has no pod network interface KubeVirt can port-forward to; retrying cannot fix that."""


class LoginRefused(TunnelError):
    """The tunnel works, but the guest does not accept the kind of login CloudBolt holds for it."""


def check_port_forward_target(client, namespace, name):
    """Raise TunnelError when KubeVirt cannot port-forward to this VM; return the address it will dial.

    virt-api opens a TCP connection to the first interface in the VMI's status before it answers the
    websocket upgrade, and that dial has no timeout, so a VM whose first interface is not on the pod
    network makes the handshake hang instead of failing.
    https://github.com/kubevirt/kubevirt/blob/release-1.6/pkg/virt-api/rest/dialers.go
    https://kubevirt.io/user-guide/user_workloads/accessing_virtual_machines/

    A VM that is starting, or that has just restarted, can be without an address for a while: right
    after a restart the VMI can list its interfaces again before their addresses. Both are waited
    out, re-reading the VMI, for up to ADDRESS_WAIT_SECONDS.
    """
    deadline = time.time() + ADDRESS_WAIT_SECONDS
    reported = False
    while True:
        try:
            vmi = client.send_request(
                "GET", f"/apis/kubevirt.io/v1/namespaces/{namespace}/virtualmachineinstances/{name}"
            )
        except NotFoundException:
            raise TunnelError(f"{name} is not running in namespace {namespace}, so there is nothing to connect to.")

        phase = vmi.get("status", {}).get("phase")
        if phase in STARTING_PHASES:
            reason = f"{name} is starting (phase {phase})"
        elif phase != "Running":
            raise TunnelError(f"{name} is in phase {phase}; the API tunnel needs a running VM.")
        else:
            networks = vmi.get("spec", {}).get("networks", [])
            pod_network = next((network["name"] for network in networks if "pod" in network), None)
            if not pod_network:
                attached = ", ".join(
                    network.get("multus", {}).get("networkName", network["name"]) for network in networks
                )
                raise TunnelUnsupported(
                    f"{name} has no pod network interface (it is attached to: {attached or 'no network'}). "
                    "KubeVirt port-forward reaches a VM only through the pod network, so add a pod network "
                    "(masquerade) NIC as the VM's first interface."
                )

            interfaces = vmi.get("status", {}).get("interfaces", [])
            if interfaces and interfaces[0].get("ipAddress"):
                if interfaces[0].get("name") != pod_network:
                    raise TunnelUnsupported(
                        f"The first interface of {name} is {interfaces[0].get('name')}, not its pod network "
                        f"interface {pod_network}. KubeVirt port-forward dials the first interface, so the pod "
                        "network NIC must come first."
                    )
                return interfaces[0]["ipAddress"]
            reason = f"{name} has not reported an IP address on its first interface yet"

        if time.time() + ADDRESS_POLL_SECONDS > deadline:
            raise TunnelError(f"{reason}, after waiting {ADDRESS_WAIT_SECONDS} seconds.")
        if not reported:
            set_progress(f"Waiting for {name} to report its IP address: {reason}")
            reported = True
        time.sleep(ADDRESS_POLL_SECONDS)


class ApiTunnel:
    """A TCP connection to a port on the VM, carried by the port-forward websocket.

    Implements the part of the socket interface paramiko needs: send, recv, settimeout, close, and
    the _closed flag paramiko's Transport.close() reads while it waits for its thread to stop.
    """

    _closed = False

    def __init__(self, server, port=SSH_PORT):
        handler = server.resource_handler.cast()
        client = handler.get_api_wrapper().client
        client._login()
        namespace = server.ovirtserverinfo.namespace
        target = check_port_forward_target(client, namespace, server.hostname)

        # The session's verify is False or the path of CloudBolt's CA bundle.
        verify = client.http_session.verify
        if verify is False:
            sslopt = {"cert_reqs": ssl.CERT_NONE}
        elif isinstance(verify, str):
            sslopt = {"ca_certs": verify}
        else:
            sslopt = {}

        self.buffer = b""
        try:
            self.websocket = websocket.create_connection(
                f"wss://api.{handler.ip}:{handler.port}/apis/subresources.kubevirt.io/v1"
                f"/namespaces/{namespace}"
                f"/virtualmachineinstances/{server.hostname}/portforward/{port}/tcp",
                header=[f"Authorization: {client.http_session.headers['Authorization']}"],
                subprotocols=["plain.kubevirt.io"],
                sslopt=sslopt,
                timeout=HANDSHAKE_TIMEOUT_SECONDS,
            )
        except websocket.WebSocketTimeoutException:
            raise TunnelError(
                f"The cluster never answered the port-forward request, which means its connection to "
                f"{target}:{port} is being dropped. Check that the service is listening and the guest "
                f"firewall allows port {port}, and that no NetworkPolicy in namespace {namespace} blocks "
                "the virt-api pods."
            )
        except websocket.WebSocketBadStatusException as error:
            body = (error.resp_body or b"").decode(errors="replace")
            raise TunnelError(f"The cluster refused the port-forward request ({error.status_code}): {body}")

    def send(self, data):
        self.websocket.send_binary(data)
        return len(data)

    def recv(self, size):
        if not self.buffer:
            try:
                self.buffer = self.websocket.recv()
            except websocket.WebSocketTimeoutException:
                raise socket.timeout()
            except websocket.WebSocketConnectionClosedException:
                return b""
        chunk, self.buffer = self.buffer[:size], self.buffer[size:]
        return chunk

    def settimeout(self, seconds):
        self.websocket.settimeout(seconds)

    def close(self):
        self._closed = True
        self.websocket.close()


def connect_ssh(server, port=SSH_PORT):
    """Return an authenticated paramiko.Transport to the VM, using the server's CloudBolt credentials."""
    username, password, key_name, key_location = server.credentials_for_script()
    key = None
    if key_name:
        material = find_key_material(key_name, key_location)[1]
        # The stored key's type is not recorded, so try each one paramiko reads.
        for key_class in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
            try:
                key = key_class.from_private_key(io.StringIO(material))
                break
            except paramiko.SSHException:
                continue

    transport = paramiko.Transport(ApiTunnel(server, port))
    try:
        transport.connect(username=username, password=None if key else password, pkey=key)
    except Exception:
        transport.close()
        raise
    return transport


def wait_for_ssh(server, timeout=600, interval=10, port=SSH_PORT):
    """Wait until the VM accepts an SSH login with the server's CloudBolt credentials.

    A VM that was just built is Running before it has an address, before sshd listens and before
    cloud-init has installed the key, and each of those fails a connection in a different way. All
    of them are retried until the timeout, when the last reason is raised as a TunnelError.
    """
    deadline = time.time() + timeout
    refused_since = None
    reported = None
    while True:
        try:
            connect_ssh(server, port).close()
            return
        except TunnelUnsupported:
            raise
        except paramiko.BadAuthenticationType as error:
            # sshd answered, so the tunnel works; it does not offer the kind of login CloudBolt has.
            refused_since = refused_since or time.time()
            reason = login_refused_reason(server, error)
            if time.time() - refused_since > LOGIN_KIND_GRACE_SECONDS:
                raise LoginRefused(reason)
        except (TunnelError, paramiko.SSHException, websocket.WebSocketException, EOFError, OSError) as error:
            reason = str(error) or type(error).__name__
            if time.time() + interval > deadline:
                raise TunnelError(f"{server.hostname} did not accept an SSH login within {timeout} seconds: {reason}")
        if reason != reported:
            # Say why as soon as it is known, so nobody waits out the timeout to learn it.
            set_progress(f"Waiting for {server.hostname}: {reason}")
            reported = reason
        time.sleep(interval)


def login_refused_reason(server, error):
    """What to change when the guest's sshd does not offer the login CloudBolt holds for the server."""
    username, _password, key_name, _key_location = server.credentials_for_script()
    held = f"the SSH key {key_name}" if key_name else "a password and no SSH key"
    return (
        f"The API tunnel to {server.hostname} works, but the guest accepts only "
        f"{', '.join(error.allowed_types) or 'no'} logins and CloudBolt holds {held} for user {username}. "
        "Set the credentials of the server's image in CloudBolt to a user and SSH key the guest's "
        "cloud-init user data sets up, or change that user data to allow what CloudBolt holds."
    )


def run_script(server, script, interpreter="bash -s", timeout=SCRIPT_TIMEOUT_SECONDS):
    """Run a script on the VM over SSH; return (exit_code, output) with stderr folded into the output."""
    transport = connect_ssh(server)
    try:
        channel = transport.open_session()
        channel.settimeout(timeout)
        channel.set_combine_stderr(True)
        channel.exec_command(interpreter)
        channel.sendall(script.replace("\r\n", "\n"))
        channel.shutdown_write()
        output = channel.makefile().read().decode(errors="replace")
        return channel.recv_exit_status(), output
    finally:
        transport.close()
