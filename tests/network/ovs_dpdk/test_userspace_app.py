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

import pytest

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
        - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - Running reference VM with a ResourceClaimTemplate-backed OVS-DPDK network device
        - testpmd and the DPDK tools (e.g. dpdk-devbind) are installed in the Fedora guest image
    """

    __test__ = False

    @pytest.mark.manual
    def test_iface_detached_from_kernel_driver(self):
        """
        Test that the under-test VM's OVS-DPDK network interface can be detached from the
        kernel driver and bound to the userspace (vfio-pci) driver.

        STP: https://github.com/RedHatQE/openshift-virtualization-tests-design-docs/blob/main/stps/sig-network/ovs-dpdk-tp-stp.md

        Preconditions:
            - Running under-test VM with a ResourceClaimTemplate-backed OVS-DPDK network device
            - testpmd and the DPDK tools (e.g. dpdk-devbind) are installed in the Fedora guest image

        Steps:
            1. Bring the OVS-DPDK network interface down on the under-test VM
            2. Run console commands on the under-test VM to unbind the OVS-DPDK network
               interface from the kernel driver and bind it to the userspace (vfio-pci)
               driver

        Expected:
            - The network interface is no longer bound to the kernel driver and is visible
              to DPDK
        """

    @pytest.mark.manual
    def test_testpmd_forwards_traffic(self):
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
