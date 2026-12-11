#!/usr/bin/env python3
"""Stage 1 Unit Tests: Modular VM Provisioning, Identity & Canonical UID/GID boundaries.

Verifies:
1. Canonical UID/GID enforcement:
   - 1000: Cloud-Init break-glass administrative account at /usr/local/home/
   - 1001-1999: Utility accounts enforced in /etc/login.defs and /etc/adduser.conf
   - 2000+: Local user accounts (rejected if < 2000)
2. TrueNAS SCALE storage module:
   - Dedicated dataset creation (<parent_dataset>/<vm.name>) with inherit_encryption=False, encryption=False
   - NFSv4 export creation (sec=sys)
3. XCP-ng compute module:
   - NFS / local SR discovery and attachment
   - Template VM cloning, resource allocation, and cidata attachment
4. Stage 1 Cloud-Init rendering (provider="none", use_autofs=False)
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from vm_provisioner.cloudinit.base import BaseCloudInitGenerator
from vm_provisioner.compute.xcpng import XCPngComputeClient, XCPngComputeError
from vm_provisioner.config import (
    BreakGlassUser,
    HomeStorageConfig,
    IdentityConfig,
    LocalUser,
    SiteConfig,
    validate_site_config,
)
from vm_provisioner.storage.truenas import TrueNASStorageClient, TrueNASStorageError


def _make_dummy_config(
    breakglass_uid: int = 1000,
    breakglass_home: str = "/usr/local/home/sysbreak",
    provider: str = "none",
    local_users: list[LocalUser] | None = None,
) -> SiteConfig:
    bg = BreakGlassUser(
        username="sysbreak",
        uid=breakglass_uid,
        gid=breakglass_uid,
        homedir=breakglass_home,
        ssh_authorized_keys=["ssh-ed25519 AAAAC3_ops ops@internal"],
    )
    identity = IdentityConfig(
        provider=provider,
        breakglass_user=bg,
        local_users=local_users or [],
    )
    return SiteConfig(
        site="test-site",
        path=Path("/tmp/test-site"),
        driver="truenas",
        endpoint="https://truenas.test.lan",
        verify_ssl=False,
        timeout_sec=10,
        pool="tank",
        dataset="vms",
        image_url="https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-generic-amd64.raw",
        image_sha256="a" * 64,
        vm_name="app-node-01",
        vcpus=2,
        memory_mb=4096,
        disk_gb=40,
        mac_address="52:54:00:12:34:56",
        net_mode="dhcp",
        ip="",
        cidr="",
        gateway="",
        dns=[],
        disable_password_auth=True,
        enable_firewall=True,
        api_token="test-api-token",
        identity=identity,
        home_storage=HomeStorageConfig(use_autofs=False),
    )


class TestCanonicalUIDModel(unittest.TestCase):
    def test_valid_stage1_config(self):
        local_users = [
            LocalUser(
                username="eric",
                uid=2000,
                gid=2000,
                sudo=True,
                ssh_authorized_keys=["ssh-ed25519 AAAAC3_eric eric@workstation"],
            )
        ]
        cfg = _make_dummy_config(local_users=local_users)
        # Should validate without error
        validate_site_config(cfg)
        self.assertEqual(cfg.identity.breakglass_user.uid, 1000)
        self.assertEqual(cfg.identity.local_users[0].uid, 2000)

    def test_breakglass_uid_must_be_1000(self):
        cfg = _make_dummy_config(breakglass_uid=1050)
        with self.assertRaises(ValueError) as ctx:
            validate_site_config(cfg)
        self.assertIn("breakglass_user uid must be 1000", str(ctx.exception))

    def test_breakglass_homedir_must_be_in_usr_local_home(self):
        cfg = _make_dummy_config(breakglass_home="/home/sysbreak")
        with self.assertRaises(ValueError) as ctx:
            validate_site_config(cfg)
        self.assertIn("MUST be under /usr/local/home/", str(ctx.exception))

    def test_local_user_uid_below_2000_fails(self):
        bad_users = [LocalUser(username="baduser", uid=1999, gid=2000)]
        cfg = _make_dummy_config(local_users=bad_users)
        with self.assertRaises(ValueError) as ctx:
            validate_site_config(cfg)
        self.assertIn("must be >= 2000", str(ctx.exception))

    def test_local_user_gid_below_2000_fails(self):
        bad_users = [LocalUser(username="baduser", uid=2005, gid=1999)]
        cfg = _make_dummy_config(local_users=bad_users)
        with self.assertRaises(ValueError) as ctx:
            validate_site_config(cfg)
        self.assertIn("GID (1999) must be >= 2000", str(ctx.exception))

    def test_invalid_identity_provider_fails(self):
        cfg = _make_dummy_config(provider="ldap")
        with self.assertRaises(ValueError) as ctx:
            validate_site_config(cfg)
        self.assertIn("identity.provider must be 'none'", str(ctx.exception))


class TestBaseCloudInitGenerator(unittest.TestCase):
    def test_cloud_init_rendering_stage1(self):
        local_users = [
            LocalUser(
                username="eric",
                uid=2000,
                gid=2000,
                sudo=True,
                ssh_authorized_keys=["ssh-ed25519 AAAAC3_eric eric@workstation"],
            )
        ]
        cfg = _make_dummy_config(local_users=local_users)
        gen = BaseCloudInitGenerator(cfg)
        ud = gen.render_user_data()

        # Break-glass requirements
        self.assertIn("mkdir -p /usr/local/home", ud)
        self.assertIn("name: sysbreak", ud)
        self.assertIn("uid: 1000", ud)
        self.assertIn("homedir: /usr/local/home/sysbreak", ud)
        self.assertIn("no_create_home: false", ud)
        self.assertIn("groups: [sudo, systemd-journal, adm]", ud)

        # Non-system 1001-1999 boundary commands
        self.assertIn("UID_MIN 1001", ud)
        self.assertIn("UID_MAX 1999", ud)
        self.assertIn("GID_MIN 1001", ud)
        self.assertIn("GID_MAX 1999", ud)
        self.assertIn("FIRST_UID=1001", ud)
        self.assertIn("LAST_UID=1999", ud)

        # Local user >= 2000 rendered when provider == "none"
        self.assertIn("name: eric", ud)
        self.assertIn("uid: 2000", ud)
        self.assertIn("gid: 2000", ud)
        self.assertIn("ssh-ed25519 AAAAC3_eric eric@workstation", ud)

    def test_generator_catches_invalid_uid_directly(self):
        cfg = _make_dummy_config()
        cfg.identity.breakglass_user.uid = 999
        with self.assertRaises(ValueError) as ctx:
            BaseCloudInitGenerator(cfg)
        self.assertIn("must be exactly 1000", str(ctx.exception))


class TestTrueNASStorageClient(unittest.TestCase):
    def setUp(self):
        self.client = TrueNASStorageClient(
            endpoint="https://truenas.internal.lan",
            api_token="test-token",
            verify_ssl=False,
        )

    @patch.object(TrueNASStorageClient, "_request")
    def test_create_dataset_payload(self, mock_req):
        mock_req.return_value = {"id": "tank/vms/app-node-01"}
        res = self.client.create_dataset("tank/vms", "app-node-01", encrypt=False)

        mock_req.assert_called_once_with(
            "POST",
            "pool/dataset",
            {
                "name": "tank/vms/app-node-01",
                "inherit_encryption": False,
                "encryption": False,
            },
        )
        self.assertEqual(res["id"], "tank/vms/app-node-01")

    @patch.object(TrueNASStorageClient, "_request")
    def test_ensure_dataset_when_missing(self, mock_req):
        # 1st call: dataset_exists -> False (404 error)
        # 2nd call: create_dataset -> success
        mock_req.side_effect = [
            TrueNASStorageError(
                "TrueNAS API error: GET pool/dataset/id/... returned HTTP 404: Not found"
            ),
            {"id": "tank/vms/app-node-01"},
        ]
        res = self.client.ensure_dataset("tank/vms", "app-node-01", encrypt=False)
        self.assertEqual(res["id"], "tank/vms/app-node-01")
        self.assertEqual(mock_req.call_count, 2)

    @patch.object(TrueNASStorageClient, "_request")
    def test_create_nfs_export_payload(self, mock_req):
        mock_req.return_value = {"id": 1}
        res = self.client.create_nfs_export("tank/vms/app-node-01", sec="sys")

        mock_req.assert_called_once_with(
            "POST",
            "sharing/nfs",
            {
                "paths": ["/mnt/tank/vms/app-node-01"],
                "security": ["SYS"],
                "comment": "vm-provisioner export for tank/vms/app-node-01",
            },
        )
        self.assertEqual(res["id"], 1)

    @patch.object(TrueNASStorageClient, "_request")
    def test_ensure_nfs_export_reuses_existing(self, mock_req):
        mock_req.return_value = [{"id": 42, "paths": ["/mnt/tank/vms/app-node-01"]}]
        res = self.client.ensure_nfs_export("tank/vms", "app-node-01", sec="sys")
        self.assertEqual(res["id"], 42)
        mock_req.assert_called_once_with("GET", "sharing/nfs")


class TestXCPngComputeClient(unittest.TestCase):
    def setUp(self):
        self.client = XCPngComputeClient(
            endpoint="https://xcpng.internal.lan",
            user="root",
            password="secretpassword",
            verify_ssl=False,
        )

    def test_find_sr_success_and_failure(self):
        proxy = MagicMock()
        proxy.SR.get_by_name_label.return_value = ["OpaqueRef:sr-1"]
        sr = self.client.find_sr(proxy, "session-1", "Local storage")
        self.assertEqual(sr, "OpaqueRef:sr-1")

        proxy.SR.get_by_name_label.return_value = []
        with self.assertRaises(XCPngComputeError):
            self.client.find_sr(proxy, "session-1", "NonExistentSR")

    def test_ensure_nfs_sr_creates_when_missing(self):
        proxy = MagicMock()
        # Missing initially, hosts found, SR.create returns ref
        proxy.SR.get_by_name_label.return_value = []
        proxy.host.get_all.return_value = ["OpaqueRef:host-1"]
        proxy.SR.create.return_value = "OpaqueRef:new-nfs-sr"

        sr = self.client.ensure_nfs_sr(
            proxy,
            "session-1",
            server="truenas.internal.lan",
            server_path="/mnt/tank/vms/app-node-01",
            sr_name="app-node-01-nfs-sr",
        )
        self.assertEqual(sr, "OpaqueRef:new-nfs-sr")
        proxy.SR.create.assert_called_once()

    def test_clone_vm_and_configure_hardware(self):
        proxy = MagicMock()
        proxy.VM.get_by_name_label.return_value = []
        proxy.VM.clone.return_value = "OpaqueRef:vm-1"

        vm_ref = self.client.clone_vm(
            proxy, "session-1", "OpaqueRef:tpl-1", "app-node-01"
        )
        self.assertEqual(vm_ref, "OpaqueRef:vm-1")
        proxy.VM.set_is_a_template.assert_called_once_with(
            "session-1", "OpaqueRef:vm-1", False
        )

        self.client.configure_hardware(
            proxy, "session-1", vm_ref, vcpus=2, memory_mb=4096
        )
        proxy.VM.set_VCPUs_max.assert_called_once_with(
            "session-1", "OpaqueRef:vm-1", "2"
        )
        proxy.VM.set_memory_static_max.assert_called_once_with(
            "session-1", "OpaqueRef:vm-1", str(4096 * 1024 * 1024)
        )

    def test_boot_vm(self):
        proxy = MagicMock()
        self.client.boot_vm(proxy, "session-1", "OpaqueRef:vm-1")
        proxy.VM.start.assert_called_once_with(
            "session-1", "OpaqueRef:vm-1", False, False
        )


class TestXCPngDriverRescue(unittest.TestCase):
    def setUp(self):
        self.cfg = _make_dummy_config()
        self.cfg.driver = "xcpng"
        from vm_provisioner.drivers.xcpng import XCPngDriver

        self.driver = XCPngDriver(self.cfg)

    def test_boot_rescue_attaches_cd_and_starts(self):
        proxy = MagicMock()
        with (
            patch.object(self.driver, "_session") as sess,
            patch.object(self.driver, "_xapi_call") as xcall,
        ):
            sess.return_value.__enter__.return_value = (proxy, "session-123")

            def mock_call(p, method, *args):
                if method == "VM.get_all_records":
                    return {
                        "OpaqueRef:vm-1": {
                            "name_label": self.cfg.vm_name,
                            "is_a_template": False,
                        }
                    }
                if method == "VDI.get_all_records":
                    return {
                        "OpaqueRef:iso-1": {
                            "name_label": "erasestation_26.12_1.iso",
                            "SR": "OpaqueRef:sr-iso",
                        }
                    }
                if method == "VM.get_power_state":
                    return "Halted"
                if method == "VM.get_VBDs":
                    return ["OpaqueRef:vbd-0"]
                if method == "VBD.get_record":
                    return {"userdevice": "0", "type": "Disk", "other_config": {}}
                if method == "VM.get_allowed_VBD_devices":
                    return ["3", "4"]
                if method == "VBD.create":
                    return "OpaqueRef:vbd-rescue"
                if method == "VM.get_HVM_boot_params":
                    return {"firmware": "uefi"}
                return {}

            xcall.side_effect = mock_call
            res = self.driver.boot_rescue("erasestation_26.12_1.iso")
            self.assertEqual(res["mode"], "rescue")
            self.assertEqual(res["rescue_vbd"], "OpaqueRef:vbd-rescue")

    def test_revert_rescue_restores_os_boot(self):
        proxy = MagicMock()
        with (
            patch.object(self.driver, "_session") as sess,
            patch.object(self.driver, "_xapi_call") as xcall,
        ):
            sess.return_value.__enter__.return_value = (proxy, "session-123")

            def mock_call(p, method, *args):
                if method == "VM.get_all_records":
                    return {
                        "OpaqueRef:vm-1": {
                            "name_label": self.cfg.vm_name,
                            "is_a_template": False,
                        }
                    }
                if method == "VM.get_power_state":
                    return "Running"
                if method == "VM.get_VBDs":
                    return ["OpaqueRef:vbd-0", "OpaqueRef:vbd-rescue"]
                if method == "VBD.get_record":
                    vbd_ref = args[1]
                    if vbd_ref == "OpaqueRef:vbd-0":
                        return {"userdevice": "0", "type": "Disk", "other_config": {}}
                    return {
                        "userdevice": "3",
                        "type": "CD",
                        "other_config": {"vm_provisioner_rescue": "true"},
                    }
                if method == "VM.get_HVM_boot_params":
                    return {"firmware": "uefi", "order": "dc"}
                return {}

            xcall.side_effect = mock_call
            res = self.driver.revert_rescue()
            self.assertEqual(res["mode"], "normal")


class TestSecretsManagement(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-secrets-"))

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_load_structured_toml_secrets(self):
        from vm_provisioner.secrets import load_secrets

        sec_file = self.tmp / "site.toml"
        sec_file.write_text(
            '[hypervisor]\ntoken = "tok-123"\n\n[identity]\ndefault_password = "p1"\n',
            encoding="utf-8",
        )
        sec_file.chmod(0o600)

        secrets = load_secrets("site", cli_path=sec_file)
        self.assertEqual(secrets.hypervisor_token, "tok-123")
        self.assertEqual(secrets.default_password, "p1")
        self.assertEqual(secrets.source_type, "cli")

    def test_insecure_permissions_rejected(self):
        from vm_provisioner.secrets import load_secrets

        sec_file = self.tmp / "site.toml"
        sec_file.write_text('[hypervisor]\ntoken = "tok-123"\n', encoding="utf-8")
        sec_file.chmod(0o644)

        with self.assertRaises(PermissionError) as ctx:
            load_secrets("site", cli_path=sec_file, enforce_permissions=True)
        self.assertIn("Insecure permissions", str(ctx.exception))

    def test_user_lockout_detection(self):
        from vm_provisioner.secrets import SecretsConfig, audit_user_access

        cfg = _make_dummy_config()
        # Remove keys and password
        cfg.identity.breakglass_user.ssh_authorized_keys = []
        cfg.default_password = ""

        secrets = SecretsConfig(site=cfg.site, hypervisor_token="valid-token")
        _, errors = audit_user_access(cfg, secrets)
        self.assertTrue(any("locked out" in e or "rejected" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
