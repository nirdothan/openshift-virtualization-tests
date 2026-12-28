"""
OVS-DPDK userspace application (testpmd) tests.

Preconditions:
    - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
    - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
    - testpmd and the DPDK tools (e.g. dpdk-devbind) are installed in the Fedora guest image

Markers:
    - ovs_dpdk
    - special_infra
    - hugepages
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from timeout_sampler import TimeoutSampler

from tests.network.ovs_dpdk.libovsdpdk import (
    GUEST_OVS_DPDK_IFACE_NAME,
    GUEST_VFIO_PCI_DRIVER_NAME,
    bind_guest_iface_to_vfio_pci,
    guest_dpdk_devbind_status,
    guest_testpmd_packets,
    guest_vfio_pci_address,
    start_guest_testpmd,
)
from utilities.constants.timeouts import TIMEOUT_1MIN, TIMEOUT_5SEC

if TYPE_CHECKING:
    from libs.vm.vm import BaseVirtualMachine

pytestmark = [
    pytest.mark.ovs_dpdk,
    pytest.mark.special_infra,
    pytest.mark.hugepages,
]


class TestTestpmd:
    """
    Tests for running the testpmd DPDK userspace application against the OVS-DPDK
    vhost-user interface inside the guest.

    Preconditions:
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - testpmd and the DPDK tools (e.g. dpdk-devbind) are installed in the Fedora guest image
    """

    @pytest.mark.dependency(name="test_iface_detached_from_kernel_driver")
    def test_iface_detached_from_kernel_driver(
        self,
        running_testpmd_under_test_vm: BaseVirtualMachine,
        running_testpmd_ref_vm: BaseVirtualMachine,
    ):
        """
        Test that the OVS-DPDK network interfaces of the testpmd VMs can be detached from
        the kernel driver and bound to the userspace (vfio-pci) driver.

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

        Preconditions:
            - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
            - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
            - testpmd and the DPDK tools (e.g. dpdk-devbind) are installed in the Fedora guest image

        Steps:
            1. Bring the OVS-DPDK network interface down on each VM
            2. Run console commands on each VM to unbind the OVS-DPDK network interface
               from the kernel driver and bind it to the userspace (vfio-pci) driver

        Expected:
            - The network interfaces are no longer bound to the kernel driver and are
              visible to DPDK
        """
        for vm in (running_testpmd_under_test_vm, running_testpmd_ref_vm):
            iface_pci_address = bind_guest_iface_to_vfio_pci(
                vm=vm,
                iface_name=GUEST_OVS_DPDK_IFACE_NAME,
            )
            status_lines = guest_dpdk_devbind_status(vm=vm)
            device_lines = [line for line in status_lines if line.startswith(iface_pci_address)]
            assert len(device_lines) == 1, (
                f"Expected a single dpdk-devbind status entry for device {iface_pci_address} "
                f"on {vm.name}, got: {status_lines}"
            )
            device_line = device_lines[0]
            assert f"drv={GUEST_VFIO_PCI_DRIVER_NAME}" in device_line, (
                f"Device {iface_pci_address} on {vm.name} is not bound to {GUEST_VFIO_PCI_DRIVER_NAME}: {device_line}"
            )
            assert "if=" not in device_line, (
                f"Device {iface_pci_address} on {vm.name} is still attached to a "
                f"kernel network interface: {device_line}"
            )

    # testpmd needs the interfaces bound by test_iface_detached_from_kernel_driver:
    # after vfio-pci binding the kernel interfaces no longer exist, so the binding
    # cannot be repeated in this test.
    @pytest.mark.dependency(depends=["test_iface_detached_from_kernel_driver"])
    def test_testpmd_forwards_traffic(
        self,
        running_testpmd_under_test_vm: BaseVirtualMachine,
        running_testpmd_ref_vm: BaseVirtualMachine,
    ):
        """
        Test that testpmd forwards traffic between the VMs over the OVS-DPDK network
        interfaces, with the reference VM as the traffic generator and the under-test VM
        as the receiver.

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

        Preconditions:
            - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
            - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
            - The OVS-DPDK network interface on each VM is bound to the userspace
              (vfio-pci) driver
            - 2MB hugepages are configured in each guest

        Steps:
            1. Start testpmd on the reference VM in tx-only forwarding mode on the bound
               network interface
            2. Start testpmd on the under-test VM in rx-only forwarding mode on the bound
               network interface
            3. Display the testpmd port statistics on both VMs

        Expected:
            - Packets transmitted by testpmd on the reference VM are received by testpmd
              on the under-test VM (non-zero RX packet counters)
        """
        start_guest_testpmd(
            vm=running_testpmd_ref_vm,
            forward_mode="txonly",
            iface_pci_address=guest_vfio_pci_address(vm=running_testpmd_ref_vm),
        )
        start_guest_testpmd(
            vm=running_testpmd_under_test_vm,
            forward_mode="rxonly",
            iface_pci_address=guest_vfio_pci_address(vm=running_testpmd_under_test_vm),
        )
        for rx_packets in TimeoutSampler(
            wait_timeout=TIMEOUT_1MIN,
            sleep=TIMEOUT_5SEC,
            func=guest_testpmd_packets,
            vm=running_testpmd_under_test_vm,
            counter="RX-packets",
        ):
            if rx_packets:
                break
