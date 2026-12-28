from __future__ import annotations

import ipaddress
import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from ocp_resources.hyperconverged import HyperConverged
from timeout_sampler import TimeoutExpiredError, TimeoutSampler

from libs.net.ip import random_cidr_addresses_by_family
from libs.net.vmspec import wait_for_ifaces_status
from libs.vm.factory import base_vmspec, fedora_vm
from libs.vm.spec import (
    CPU,
    Devices,
    Hugepages,
    Interface,
    Memory,
    NetBinding,
    Network,
    NetworkResourceClaim,
    ResourceClaim,
)
from tests.network.libs import cloudinit
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_5SEC
from utilities.hco import hco_feature_gates_patch

if TYPE_CHECKING:
    from kubernetes.dynamic import DynamicClient

    from libs.vm.spec import VMSpec
    from libs.vm.vm import BaseVirtualMachine

GUEST_OVS_DPDK_IFACE_NAME: Final[str] = "eth0"
GUEST_OVS_DPDK_SECOND_IFACE_NAME: Final[str] = "eth1"
OVS_DPDK_DRA_DRIVER_NAME: Final[str] = "ovsdpdk.k8snetworkplumbingwg.io"
OVS_DPDK_PORT_CONFIG_API_VERSION: Final[str] = "ovsdpdk.k8snetworkplumbingwg.io/v1alpha1"
OVS_DPDK_PORT_CONFIG_KIND: Final[str] = "OvsPortConfig"
OVS_DPDK_DEVICE_REQUEST_NAME: Final[str] = "vhost1"
OVS_DPDK_NETWORK_BINDING_NAME: Final[str] = "vhostuser"
OVS_DPDK_VHOSTUSER_SIDECAR_IMAGE: Final[str] = (
    "registry.redhat.io/container-native-virtualization/"
    "ovs-dpdk-nbp-hook-rhel9@sha256:0df7da9f1f31e9b7da8bd9f26e749bb5c91b50f4874d0db1fe1c7b6385f613c3"
)
OVS_DPDK_INTERFACE_NAME: Final[str] = "ovs-dpdk-iface"
OVS_DPDK_SECOND_INTERFACE_NAME: Final[str] = "ovs-dpdk-iface-2"
OVS_DPDK_VM_GUEST_MEMORY: Final[str] = "1Gi"
OVS_DPDK_VM_CPU_CORES: Final[int] = 2  # testpmd needs a master lcore plus a worker lcore for forwarding
OVS_DPDK_VM_HUGEPAGES_PAGE_SIZE: Final[str] = "1Gi"
_OVS_DPDK_HCO_FEATURE_GATE_NETWORK_DEVICES_WITH_DRA: Final[str] = "NetworkDevicesWithDRA"
GUEST_DPDK_DEVBIND_CMD: Final[str] = "dpdk-devbind.py"
GUEST_VFIO_PCI_DRIVER_NAME: Final[str] = "vfio-pci"
GUEST_TESTPMD_HUGEPAGES_COUNT: Final[int] = 128  # 2Mi pages: 128 x 2Mi = 256Mi for testpmd mbufs
GUEST_TESTPMD_CMD: Final[str] = "dpdk-testpmd"
GUEST_TESTPMD_LOG_PATH: Final[str] = "/tmp/testpmd.log"
GUEST_TESTPMD_MEMORY_MB: Final[int] = 128  # capped so EAL fits within the guest 2Mi hugepages
GUEST_TESTPMD_STATS_PERIOD: Final[int] = 5
GUEST_TESTPMD_TOTAL_NUM_MBUFS: Final[int] = 8192
_GUEST_PCI_ADDRESS_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")


@dataclass(frozen=True)
class OvsDpdkIface:
    """One OVS-DPDK vhost-user interface on a VM.

    Attributes:
        spec_name: Network and Interface name in the VM spec.
        guest_interface_name: Guest OS interface name (cloud-init ``ethernets`` key).
        claim_name: Pod-local ResourceClaim name.
        claim_template_name: ResourceClaimTemplate for the claim (VLAN when the RCT is tagged).
        net_seed: Subnet seed for the IP address on this interface.
        host_address: host part of the static guest address, unique per VM interface on the shared subnet.
    """

    spec_name: str
    guest_interface_name: str
    claim_name: str
    claim_template_name: str
    net_seed: int
    host_address: int


def ovs_dpdk_hco_cnv_integration_patch(hco_resource: HyperConverged) -> dict[str, Any]:
    """Patch HCO for OVS-DPDK: vhostuser sidecar binding and ``NetworkDevicesWithDRA``.

    Enables the gate on HCO ``spec.featureGates`` (CNV 5.1+). HCO reconciliation propagates
    the gate to KubeVirt; the ``ovs_dpdk_enabled_in_hco`` fixture waits for KubeVirt reconcile.

    Args:
        hco_resource: HyperConverged CR whose current ``spec.featureGates`` list is preserved.

    Returns:
        Patch dict for ``ResourceEditorValidateHCOReconcile`` on the HyperConverged CR.
    """
    patch = hco_feature_gates_patch(
        hco_resource=hco_resource,
        enable=[_OVS_DPDK_HCO_FEATURE_GATE_NETWORK_DEVICES_WITH_DRA],
    )
    patch["spec"]["networking"] = {
        "networkBinding": {
            OVS_DPDK_NETWORK_BINDING_NAME: {
                "sidecarImage": OVS_DPDK_VHOSTUSER_SIDECAR_IMAGE,
            },
        },
    }
    return patch


def ovs_dpdk_vlan_resource_claim_template_spec(vlan: int) -> dict[str, Any]:
    """Build ResourceClaimSpec devices for a VLAN-tagged OVS-DPDK ResourceClaimTemplate.

    Args:
        vlan: VLAN ID for driver ``OvsPortConfig`` on the allocated port.

    Returns:
        Dict for the ResourceClaimTemplate resource ``spec`` field: OVS-DPDK device requests
        and VLAN port configuration.
    """
    spec = ovs_dpdk_resource_claim_template_spec()
    spec["devices"]["config"] = [
        {
            "opaque": {
                "driver": OVS_DPDK_DRA_DRIVER_NAME,
                "parameters": {
                    "apiVersion": OVS_DPDK_PORT_CONFIG_API_VERSION,
                    "kind": OVS_DPDK_PORT_CONFIG_KIND,
                    "vlan": vlan,
                },
            },
        },
    ]
    return spec


def ovs_dpdk_resource_claim_template_spec() -> dict[str, Any]:
    """Build ResourceClaimSpec devices for the OVS-DPDK lane ResourceClaimTemplate.

    Returns:
        Dict for the ResourceClaimTemplate resource ``spec`` field: OVS-DPDK device requests
        only. The OVS-DPDK driver uses default untagged port settings when no per-allocation
        ``OvsPortConfig`` is supplied.
    """
    return {
        "devices": {
            "requests": [
                {
                    "name": OVS_DPDK_DEVICE_REQUEST_NAME,
                    "exactly": {"deviceClassName": "ovsdpdk"},
                },
            ],
        },
    }


@contextmanager
def ovs_dpdk_vm(
    namespace: str,
    name: str,
    client: DynamicClient,
    ifaces: list[OvsDpdkIface],
    runcmd: list[str] | None = None,
) -> Generator[BaseVirtualMachine]:
    """Create an OVS-DPDK VM with one or more RCT-backed vhost-user interfaces.

    Args:
        namespace: Target namespace for the VM.
        name: VM name prefix.
        client: Kubernetes dynamic client.
        ifaces: One ``OvsDpdkIface`` per ResourceClaim, static guest IPs added in cloud-init.
        runcmd: Optional cloud-init ``runcmd`` (e.g. ARP isolation on dual-NIC VMs).

    Yields:
        BaseVirtualMachine configured with cloud-init.
    """
    spec = ovs_dpdk_vm_spec(ifaces=ifaces)
    ethernets = {}
    for iface in ifaces:
        addresses = random_cidr_addresses_by_family(
            net_seed=iface.net_seed,
            host_address=iface.host_address,
        )
        ethernets[iface.guest_interface_name] = cloudinit.EthernetDevice(
            addresses=[str(address) for address in addresses],
        )
    with fedora_vm(
        namespace=namespace,
        name=name,
        client=client,
        spec=spec,
    ) as vm:
        net_data = cloudinit.NetworkData(ethernets=ethernets)
        vm.add_cloud_init(netdata=net_data, runcmd=runcmd)
        yield vm


def ovs_dpdk_vm_spec(ifaces: list[OvsDpdkIface]) -> VMSpec:
    """Build a VM spec with one or more RCT-backed OVS-DPDK vhost-user interfaces.

    Args:
        ifaces: One ``OvsDpdkIface`` per ResourceClaim to attach as a vhost-user network.

    Returns:
        VMSpec configured for OVS-DPDK vhost-user binding via ResourceClaimTemplate.
    """
    spec = base_vmspec()
    vmi_spec = spec.template.spec
    vmi_spec.networks = [
        Network(
            name=iface.spec_name,
            resourceClaim=NetworkResourceClaim(
                claimName=iface.claim_name,
                requestName=OVS_DPDK_DEVICE_REQUEST_NAME,
            ),
        )
        for iface in ifaces
    ]
    vmi_spec.resourceClaims = [
        ResourceClaim(
            name=iface.claim_name,
            resourceClaimTemplateName=iface.claim_template_name,
        )
        for iface in ifaces
    ]
    vmi_spec.domain.devices = vmi_spec.domain.devices or Devices()
    vmi_spec.domain.devices.interfaces = [
        Interface(name=iface.spec_name, binding=NetBinding(name=OVS_DPDK_NETWORK_BINDING_NAME)) for iface in ifaces
    ]
    vmi_spec.domain.cpu = CPU(cores=OVS_DPDK_VM_CPU_CORES)
    vmi_spec.domain.memory = Memory(
        guest=OVS_DPDK_VM_GUEST_MEMORY, hugepages=Hugepages(pageSize=OVS_DPDK_VM_HUGEPAGES_PAGE_SIZE)
    )
    return spec


def wait_for_ovs_dpdk_ifaces_status(
    vms: tuple[BaseVirtualMachine, ...],
) -> None:
    """Wait until each VM's OVS-DPDK spec interface reports its cloud-init addresses.

    Use after start, guest reboot, or any event that resets guest networking while the
    cloud-init assignment is unchanged.

    Args:
        vms: VMs whose OVS-DPDK interface should match cloud-init.
    """
    for vm in vms:
        cloud_init_addresses = vm.cloud_init_network_data.ethernets[GUEST_OVS_DPDK_IFACE_NAME].addresses or []
        expected_host_ips = [str(ipaddress.ip_interface(address=address).ip) for address in cloud_init_addresses]
        wait_for_ifaces_status(
            vm=vm,
            ip_addresses_by_spec_net_name={
                OVS_DPDK_INTERFACE_NAME: expected_host_ips,
            },
        )


def guest_iface_pci_address(vm: BaseVirtualMachine, iface_name: str) -> str:
    """Get the PCI address of a guest network interface.

    Args:
        vm: Running VM whose guest is queried over the console.
        iface_name: Guest OS interface name (e.g. ``eth0``).

    Returns:
        PCI address (BDF) of the device backing the interface, e.g. ``0000:01:00.0``.

    Raises:
        ValueError: If the console output does not contain a PCI address.
    """
    command = f"ethtool -i {iface_name} | grep bus-info | awk '{{print $2}}'"
    output_lines = vm.console(commands=[command], timeout=TIMEOUT_1MIN)[command]
    for line in output_lines:
        stripped_line = line.strip()
        if _GUEST_PCI_ADDRESS_PATTERN.fullmatch(string=stripped_line):
            return stripped_line
    raise ValueError(
        f"No PCI address found for guest interface {iface_name} of {vm.name}; console output: {output_lines}"
    )


def guest_dpdk_devbind_status(vm: BaseVirtualMachine) -> list[str]:
    """Get the ``dpdk-devbind.py --status`` output from a guest.

    Args:
        vm: Running VM whose guest is queried over the console.

    Returns:
        Lines of the dpdk-devbind status output; device lines start with the PCI
        address and carry ``drv=`` with the currently bound driver name.
    """
    command = f"{GUEST_DPDK_DEVBIND_CMD} --status"
    return vm.console(commands=[command], timeout=TIMEOUT_1MIN)[command]


def bind_guest_iface_to_vfio_pci(vm: BaseVirtualMachine, iface_name: str) -> str:
    """Bind a guest network interface to the userspace (vfio-pci) DPDK driver.

    The guest has no vIOMMU, so vfio must run in unsafe no-IOMMU mode for a DPDK
    application to be able to claim the virtio device.

    Args:
        vm: Running VM whose guest interface is bound.
        iface_name: Guest OS interface name (e.g. ``eth0``).

    Returns:
        PCI address of the bound device.
    """
    iface_pci_address = guest_iface_pci_address(vm=vm, iface_name=iface_name)
    vm.console(
        commands=[
            f"sudo ip link set {iface_name} down",
            "sudo modprobe vfio enable_unsafe_noiommu_mode=1",
            "sudo modprobe vfio-pci",
            f"sudo {GUEST_DPDK_DEVBIND_CMD} --bind={GUEST_VFIO_PCI_DRIVER_NAME} {iface_pci_address}",
        ],
        timeout=TIMEOUT_1MIN,
    )
    return iface_pci_address


def guest_vfio_pci_address(vm: BaseVirtualMachine) -> str:
    """Get the PCI address of the guest device bound to the vfio-pci driver.

    Once the kernel interface is bound to vfio-pci it no longer exists for the kernel,
    so the address can only be recovered from the DPDK device status.

    Args:
        vm: Running VM whose guest is queried over the console.

    Returns:
        PCI address (BDF) of the device bound to vfio-pci.

    Raises:
        ValueError: If no device bound to vfio-pci is reported.
    """
    for status_line in guest_dpdk_devbind_status(vm=vm):
        if f"drv={GUEST_VFIO_PCI_DRIVER_NAME}" not in status_line:
            continue
        pci_address_match = _GUEST_PCI_ADDRESS_PATTERN.search(string=status_line)
        if pci_address_match:
            return pci_address_match.group()
    raise ValueError(f"No device bound to {GUEST_VFIO_PCI_DRIVER_NAME} found for {vm.name}")


def allocate_guest_hugepages(vm: BaseVirtualMachine) -> None:
    """Allocate guest-internal 2Mi hugepages for a DPDK (testpmd) application.

    The VM spec ``hugepages`` field only backs guest RAM with host hugepages; DPDK
    applications additionally require hugepages inside the guest for their mbuf
    memory pools.

    Args:
        vm: Running VM whose guest allocates the hugepages.

    Raises:
        ValueError: If the guest did not allocate the requested number of 2Mi hugepages.
    """
    allocate_command = f"echo {GUEST_TESTPMD_HUGEPAGES_COUNT} | sudo tee /proc/sys/vm/nr_hugepages"
    readback_command = "cat /proc/sys/vm/nr_hugepages"
    console_output = vm.console(commands=[allocate_command, readback_command], timeout=TIMEOUT_1MIN)
    readback_lines = console_output[readback_command]
    for line in readback_lines:
        if line.strip() == str(GUEST_TESTPMD_HUGEPAGES_COUNT):
            return
    raise ValueError(
        f"Guest of {vm.name} failed to allocate {GUEST_TESTPMD_HUGEPAGES_COUNT} 2Mi hugepages "
        f"for testpmd mbufs; console output: {readback_lines}"
    )


def guest_testpmd_packets(vm: BaseVirtualMachine, counter: str) -> int | None:
    """Read the latest value of a testpmd packet counter from the guest testpmd log.

    Args:
        vm: Running VM whose guest is queried over the console.
        counter: Counter name as printed by testpmd (e.g. ``RX-packets``).

    Returns:
        The latest parsed counter value, or None when the log holds no statistics
        block yet (testpmd still initializing or not forwarding).
    """
    command = f"grep '{counter}' {GUEST_TESTPMD_LOG_PATH} | tail -1"
    output_lines = vm.console(commands=[command], timeout=TIMEOUT_1MIN)[command]
    for output_line in output_lines:
        counter_match = re.search(pattern=rf"{counter}:\s+(\d+)", string=output_line)
        if counter_match:
            return int(counter_match.group(1))
    return None


def start_guest_testpmd(vm: BaseVirtualMachine, forward_mode: str, iface_pci_address: str) -> None:
    """Start a detached testpmd instance on a guest's vfio-pci-bound device.

    testpmd runs non-interactively in the background: EAL allocates its memory from the
    guest 2Mi hugepages allocated by ``allocate_guest_hugepages``, claims only the
    device at ``iface_pci_address``, and prints port statistics to a log file every
    ``GUEST_TESTPMD_STATS_PERIOD`` seconds. Non-interactive testpmd starts forwarding
    right after EAL initialization.

    Waits for the first statistics block in the log, proving that packet forwarding
    started, before returning.

    Args:
        vm: Running VM whose guest starts testpmd.
        forward_mode: testpmd forwarding mode (``txonly`` or ``rxonly``).
        iface_pci_address: PCI address (BDF) of the device bound to vfio-pci.

    Raises:
        ValueError: If testpmd does not start forwarding within the timeout; the
            testpmd log tail is included in the message.
    """
    start_command = (
        f"nohup sudo {GUEST_TESTPMD_CMD} -l 0,1 -n 2 -m {GUEST_TESTPMD_MEMORY_MB} -a {iface_pci_address} -- "
        f"--total-num-mbufs={GUEST_TESTPMD_TOTAL_NUM_MBUFS} --forward-mode={forward_mode} "
        f"--stats-period={GUEST_TESTPMD_STATS_PERIOD} > {GUEST_TESTPMD_LOG_PATH} 2>&1 &"
    )
    vm.console(commands=[start_command], timeout=TIMEOUT_1MIN)
    try:
        for counter_value in TimeoutSampler(
            wait_timeout=TIMEOUT_1MIN,
            sleep=TIMEOUT_5SEC,
            func=guest_testpmd_packets,
            vm=vm,
            counter="RX-packets",
        ):
            if counter_value is not None:
                break
    except TimeoutExpiredError as exp:
        log_tail_command = f"tail -n 20 {GUEST_TESTPMD_LOG_PATH}"
        log_tail = vm.console(commands=[log_tail_command], timeout=TIMEOUT_1MIN)[log_tail_command]
        raise ValueError(
            f"testpmd did not start {forward_mode} forwarding on {vm.name} within "
            f"{TIMEOUT_1MIN} seconds; testpmd log tail: {log_tail}"
        ) from exp
