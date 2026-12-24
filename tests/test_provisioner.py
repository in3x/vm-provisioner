#!/usr/bin/env python3
"""Stdlib unittest suite for vm-provisioner Phase 2.

Covers: deterministic site resolution, config loading/validation, cloud-init
template rendering, NoCloud ISO building (skipped if no xorriso/genisoimage),
image cache SHA256 verification, and driver wiring (mocked TrueNAS API).

Run: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from vm_provisioner.base_driver import DriverError
from vm_provisioner.cloud_init import (
    build_cidata_iso,
    render_all,
    render_network_config,
)
from vm_provisioner.config import SiteConfig, load_site_config, validate_site_config
from vm_provisioner.drivers import get_driver
from vm_provisioner.drivers.truenas import TrueNASDriver
from vm_provisioner.drivers.truenas_ws import TrueNASWSClient
from vm_provisioner.drivers.xcpng import XCPngDriver
from vm_provisioner.image_cache import cached_image_path, fetch_image, sha256_file
from vm_provisioner.mac_util import (
    check_mac_collisions,
    generate_mac,
    generate_unique_mac,
    is_valid_mac,
    normalize_mac,
)
from vm_provisioner.site_resolver import list_sites, resolve_site, site_path


def make_site_dir(root: Path, site: str = "test-vm", **overrides) -> Path:
    """Create a minimal valid site-conf/<site>/ profile under a temp root."""
    d = root / "site-conf" / site
    d.mkdir(parents=True, exist_ok=True)
    values = {
        "driver": "truenas",
        "endpoint": "https://truenas.test.lan",
        "token": "test-token-123",
        "image_sha256": "a" * 64,
        "admin_uid": 1000,
        "admin_gid": 1000,
    }
    values.update(overrides)
    (d / "api-token").write_text(values["token"] + "\n", encoding="utf-8")
    (d / "api-token").chmod(0o600)
    (d / "vm-provisioner.conf").write_text(
        f"""
driver = "{values["driver"]}"

[hypervisor]
endpoint = "{values["endpoint"]}"
verify_ssl = true
timeout_sec = 30

[storage]
pool = "tank"
dataset = "vms"

[image]
url = "https://example.test/debian.raw"
sha256 = "{values["image_sha256"]}"

[vm]
name = "test-vm"
vcpus = 2
memory_mb = 4096
disk_gb = 64
mac_address = "{values.get("mac_address", "02:11:22:33:44:55")}"
admin_uid = {values["admin_uid"]}
admin_gid = {values["admin_gid"]}

[network]
mode = "static"
ip = "10.0.0.50"
cidr = "24"
gateway = "10.0.0.1"
dns = ["10.0.0.1", "1.1.1.1"]

[ssh]
authorized_keys = ["ssh-ed25519 AAAAC3NzaC test@example"]

[mounts]
entries = [
  {{ source = "10.0.0.1:/backups", target = "/var/backups/borg-repo", fstype = "nfs" }},
]

[hardening]
disable_password_auth = true
enable_firewall = true
""",
        encoding="utf-8",
    )
    return d


def load_cfg(site_dir: Path, site: str = "test-vm") -> SiteConfig:
    return load_site_config(site_dir, site)


class TestSiteResolver(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        make_site_dir(self.tmp, "alpha")
        make_site_dir(self.tmp, "beta")

    def test_cli_site_used_directly(self):
        self.assertEqual(resolve_site("beta", self.tmp), "beta")

    def test_missing_cli_site_exits(self):
        with self.assertRaises(SystemExit) as cm:
            resolve_site("nope", self.tmp)
        self.assertEqual(cm.exception.code, 1)

    def test_invalid_site_id_rejected(self):
        with self.assertRaises(SystemExit):
            resolve_site("../etc", self.tmp)

    def test_list_sites_sorted(self):
        self.assertEqual(list_sites(self.tmp), ["alpha", "beta"])

    def test_non_interactive_without_arg_exits(self):
        with mock.patch("sys.stdin") as fake_stdin:
            fake_stdin.isatty.return_value = False
            with self.assertRaises(SystemExit) as cm:
                resolve_site(None, self.tmp)
            self.assertEqual(cm.exception.code, 1)

    def test_interactive_menu_picks_site(self):
        with (
            mock.patch("sys.stdin") as fake_stdin,
            mock.patch("builtins.input", return_value="2"),
        ):
            fake_stdin.isatty.return_value = True
            self.assertEqual(resolve_site(None, self.tmp), "beta")

    def test_site_path_validates(self):
        p = site_path("alpha", self.tmp)
        self.assertTrue(p.is_dir())
        with self.assertRaises(SystemExit):
            site_path("ghost", self.tmp)


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.site_dir = make_site_dir(self.tmp)

    def test_load_valid_profile(self):
        cfg = load_cfg(self.site_dir)
        self.assertEqual(cfg.driver, "truenas")
        self.assertEqual(cfg.mac_address, "02:11:22:33:44:55")
        self.assertEqual(cfg.api_token, "test-token-123")
        self.assertEqual(cfg.dns, ["10.0.0.1", "1.1.1.1"])
        self.assertEqual(len(cfg.mounts), 1)
        self.assertEqual(cfg.mounts[0]["target"], "/var/backups/borg-repo")
        self.assertEqual(cfg.instance_id, "vm-provisioner-test-vm-test-vm")
        self.assertEqual(cfg.admin_uid, 1000)
        self.assertEqual(cfg.admin_gid, 1000)

    def test_load_profile_with_custom_admin_uid(self):
        site_dir = make_site_dir(self.tmp, "custom-uid", admin_uid=1050, admin_gid=1050)
        cfg = load_cfg(site_dir)
        self.assertEqual(cfg.admin_uid, 1050)
        self.assertEqual(cfg.admin_gid, 1050)

    def test_admin_uid_below_1000_fails_validation(self):
        site_dir = make_site_dir(self.tmp, "bad-uid", admin_uid=999)
        with self.assertRaises(ValueError, msg="admin_uid < 1000 must fail validation"):
            load_cfg(site_dir)

    def test_missing_token_fails_validation(self):
        (self.site_dir / "api-token").write_text("", encoding="utf-8")
        with self.assertRaises(ValueError, msg="empty api-token should fail"):
            load_cfg(self.site_dir)

    def test_bad_sha256_fails(self):
        make_site_dir(self.tmp, "bad-sha", image_sha256="xyz")
        with self.assertRaises(ValueError):
            load_cfg(self.tmp / "site-conf" / "bad-sha", "bad-sha")

    def test_static_mode_requires_ip(self):
        cfg_dir = make_site_dir(self.tmp, "no-net")
        text = (cfg_dir / "vm-provisioner.conf").read_text()
        (cfg_dir / "vm-provisioner.conf").write_text(
            text.replace('ip = "10.0.0.50"', 'ip = ""')
        )
        with self.assertRaises(ValueError):
            load_cfg(cfg_dir, "no-net")

    def test_missing_conf_file(self):
        empty = self.tmp / "site-conf" / "empty"
        empty.mkdir(parents=True)
        with self.assertRaises(FileNotFoundError):
            load_site_config(empty, "empty")


class TestCloudInitRendering(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = load_cfg(make_site_dir(self.tmp))

    def test_render_all_has_three_files(self):
        files = render_all(self.cfg)
        self.assertEqual(set(files), {"user-data", "meta-data", "network-config"})
        self.assertTrue(files["user-data"].startswith("#cloud-config"))

    def test_network_config_matches_on_mac_not_ifname(self):
        tpl = (REPO_ROOT / "cloud-init" / "network-config.tpl").read_text()
        # Strip comment lines before asserting on the rendered YAML body.
        body = "\n".join(
            line
            for line in render_network_config(self.cfg, tpl).splitlines()
            if not line.lstrip().startswith("#")
        )
        self.assertIn('macaddress: "02:11:22:33:44:55"', body)
        self.assertIn("match:", body)
        self.assertNotIn("enp0s3", body)
        self.assertNotIn("eth0:", body.split("set-name:")[0])  # eth0 only as set-name
        self.assertIn("10.0.0.50/24", body)
        self.assertIn("via: 10.0.0.1", body)

    def test_user_data_contains_packages_keys_mounts(self):
        files = render_all(self.cfg)
        ud = files["user-data"]
        for pkg in ("python3", "openssh-server", "ufw"):
            self.assertIn(pkg, ud)
        self.assertIn("ssh-ed25519 AAAAC3NzaC test@example", ud)
        self.assertIn("/var/backups/borg-repo", ud)
        self.assertIn("PasswordAuthentication no", ud)
        self.assertIn("ssh_pwauth: false", ud)
        self.assertIn("lock_passwd: true", ud)
        self.assertIn("disable_root: true", ud)
        self.assertIn("[+] VM PROVISIONING COMPLETE: test-vm", ud)
        self.assertIn("System is UP and ready to go", ud)
        self.assertIn("systemctl restart getty@tty1", ud)

    def test_user_data_with_password(self):
        self.cfg.default_password = "mypassword"
        self.cfg.disable_password_auth = False
        files = render_all(self.cfg)
        ud = files["user-data"]
        self.assertIn("root:mypassword", ud)
        self.assertIn("lock_passwd: false", ud)
        self.assertIn("disable_root: false", ud)
        self.assertIn("ssh_pwauth: true", ud)

    def test_user_data_includes_uid_and_homedir(self):
        files = render_all(self.cfg)
        ud = files["user-data"]
        self.assertIn("uid: 1000", ud)
        self.assertIn("homedir: /usr/local/home/admin", ud)

    def test_user_data_mounts_aliases(self):
        self.cfg.mounts = [
            {
                "filesystem": "192.168.1.10:/tank/data",
                "mounted_on": "/mnt/data",
                "fs_type": "nfs4",
                "opts": "ro,defaults",
            },
            {
                "spec": "192.168.1.10:/tank/scratch",
                "mounted": "/mnt/scratch",
            },
        ]
        files = render_all(self.cfg)
        ud = files["user-data"]
        self.assertIn("[192.168.1.10:/tank/data, /mnt/data, nfs4, ro,defaults]", ud)
        self.assertIn(
            "[192.168.1.10:/tank/scratch, /mnt/scratch, nfs, defaults,_netdev]", ud
        )

    def test_safe_substitute_preserves_literal_braces_and_shell_syntax(self):
        from vm_provisioner.cloud_init import render_user_data

        custom_tpl = (
            "#cloud-config\nhostname: {hostname}\n"
            "runcmd:\n"
            "  - echo '${VAR}' > /tmp/test\n"
            "  - awk '{print $1}' /etc/hosts\n"
            '  - echo \'{"key": "val"}\' > /tmp/json\n'
            "{packages_block}\n"
            "{write_files_block}\n"
        )
        rendered = render_user_data(self.cfg, custom_tpl)
        self.assertIn("hostname: test-vm", rendered)
        self.assertIn("echo '${VAR}' > /tmp/test", rendered)
        self.assertIn("awk '{print $1}' /etc/hosts", rendered)
        self.assertIn('echo \'{"key": "val"}\' > /tmp/json', rendered)

    def test_diceware_avoids_duplicate_write_files_header(self):
        from vm_provisioner.cloud_init import render_user_data

        self.cfg.default_password = "diceware"
        custom_tpl = (
            "#cloud-config\nhostname: {hostname}\n"
            "write_files:\n"
            "  - path: /etc/custom\n"
            "    content: custom\n"
            "{write_files_block}\n"
        )
        rendered = render_user_data(self.cfg, custom_tpl)
        # Should only have one top-level write_files: header
        self.assertEqual(rendered.count("write_files:"), 1)
        self.assertIn("/usr/local/share/dict/eff-words.txt", rendered)
        self.assertIn("/etc/custom", rendered)

    def test_meta_data(self):
        files = render_all(self.cfg)
        self.assertIn("instance-id: vm-provisioner-test-vm-test-vm", files["meta-data"])
        self.assertIn("local-hostname: test-vm", files["meta-data"])

    def test_dhcp_mode_render(self):
        cfg = load_cfg(make_site_dir(self.tmp, "dhcp-vm"))
        text = (
            (cfg.path / "vm-provisioner.conf")
            .read_text()
            .replace('mode = "static"', 'mode = "dhcp"')
        )
        (cfg.path / "vm-provisioner.conf").write_text(text)
        cfg = load_cfg(cfg.path, "dhcp-vm")
        net = render_network_config(
            cfg, (REPO_ROOT / "cloud-init" / "network-config.tpl").read_text()
        )
        self.assertIn("dhcp4: true", net)


class TestCidataIso(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = load_cfg(make_site_dir(self.tmp))
        self.have_tool = shutil.which("xorriso") or shutil.which("genisoimage")

    def test_build_iso_when_tool_present(self):
        if not self.have_tool:
            self.skipTest("xorriso/genisoimage not installed")
        out = build_cidata_iso(self.cfg, self.tmp / "out" / "cidata.iso")
        self.assertTrue(out.is_file() and out.stat().st_size > 0)

    def test_missing_tool_raises_clear_hint(self):
        if self.have_tool:
            self.skipTest("ISO tool present; hint path not exercisable")
        with mock.patch("vm_provisioner.cloud_init.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError) as cm:
                build_cidata_iso(self.cfg, self.tmp / "cidata.iso")
            self.assertIn("sudo apt-get install -y xorriso", str(cm.exception))


class TestImageCache(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.payload = b"fake-cloud-image-bytes" * 100
        self.digest = hashlib.sha256(self.payload).hexdigest()

    def _serve(self, url_payload: bytes):
        """Mock urlopen returning a file-like object yielding the payload."""
        import io

        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(url_payload)
        resp.__exit__.return_value = False
        return mock.patch("urllib.request.urlopen", return_value=resp)

    def test_download_and_verify(self):
        with self._serve(self.payload):
            path = fetch_image(
                "https://x.test/img.raw", self.digest, cache_dir=self.tmp
            )
        self.assertEqual(sha256_file(path), self.digest)
        self.assertEqual(path.name, "img.raw")

    def test_checksum_mismatch_rejected(self):
        with (
            self._serve(self.payload),
            self.assertRaises(ValueError, msg="bad sha256 must fail"),
        ):
            fetch_image("https://x.test/img.raw", "b" * 64, cache_dir=self.tmp)
        self.assertFalse(cached_image_path("https://x.test/img.raw", self.tmp).exists())

    def test_cache_reuse(self):
        with self._serve(self.payload):
            fetch_image("https://x.test/img.raw", self.digest, cache_dir=self.tmp)
        # Second call must not hit the network
        with mock.patch(
            "urllib.request.urlopen", side_effect=AssertionError("network used")
        ):
            path = fetch_image(
                "https://x.test/img.raw", self.digest, cache_dir=self.tmp
            )
        self.assertTrue(path.is_file())

    def test_download_error_wrapped(self):
        with (
            mock.patch(
                "urllib.request.urlopen", side_effect=urllib.error.URLError("down")
            ),
            self.assertRaises(RuntimeError),
        ):
            fetch_image("https://x.test/img.raw", self.digest, cache_dir=self.tmp)


class TestDrivers(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = load_cfg(make_site_dir(self.tmp))

    def test_get_driver_truenas(self):
        d = get_driver(self.cfg)
        self.assertIsInstance(d, TrueNASDriver)
        self.assertEqual(d.name, "truenas")

    def test_get_driver_xcpng(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vm", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = get_driver(cfg)
        self.assertIsInstance(d, XCPngDriver)
        self.assertEqual(d.name, "xcpng")

    def test_xcpng_credentials_parsing(self):
        cfg_dir = make_site_dir(
            self.tmp, "xcp-vm", driver="xcpng", token="admin:secret123"
        )
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = XCPngDriver(cfg)
        self.assertEqual(d._parse_credentials(), ("admin", "secret123"))

        cfg.api_token = "simplepw"
        self.assertEqual(d._parse_credentials(), ("root", "simplepw"))

        cfg.api_token = ""
        with self.assertRaises(DriverError):
            d._parse_credentials()

    def test_xcpng_status_absent_and_running(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vm", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = XCPngDriver(cfg)

        mock_proxy = mock.MagicMock()
        with mock.patch.object(d, "_session") as sess:
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            with mock.patch.object(d, "_xapi_call") as xcall:
                # Absent test
                xcall.return_value = {}
                self.assertEqual(d.status(), {"state": "absent"})

                # Running test
                xcall.return_value = {
                    "OpaqueRef:vm-1": {
                        "name_label": "test-vm",
                        "power_state": "Running",
                        "uuid": "uuid-vm-1",
                        "is_a_template": False,
                        "is_control_domain": False,
                    }
                }
                st = d.status()
                self.assertEqual(st["state"], "running")
                self.assertEqual(st["id"], "OpaqueRef:vm-1")
                self.assertEqual(st["uuid"], "uuid-vm-1")

    def test_xcpng_create_conflict(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vm", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = XCPngDriver(cfg)
        with mock.patch.object(d, "status") as st:
            st.return_value = {"state": "running", "id": "OpaqueRef:vm-1"}
            with self.assertRaises(DriverError, msg="existing VM must block create"):
                d.create_vm(Path("/tmp/cidata.iso"), Path("/tmp/img.raw"))

    def test_xcpng_create_vm_success(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vm", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = XCPngDriver(cfg)

        dummy_iso = self.tmp / "cidata.iso"
        dummy_iso.write_bytes(b"ISO DATA")
        dummy_img = self.tmp / "img.raw"
        dummy_img.write_bytes(b"IMAGE DATA")

        mock_proxy = mock.MagicMock()
        with (
            mock.patch.object(d, "status", return_value={"state": "absent"}),
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(
                d, "_find_sr", return_value=("SR:1", {"name_label": "Local storage"})
            ),
            mock.patch.object(
                d,
                "_find_template",
                return_value=("TPL:1", {"name_label": "Other install media"}),
            ),
            mock.patch.object(
                d,
                "_find_network",
                return_value=("NET:1", {"name_label": "Pool network"}),
            ),
            mock.patch.object(d, "_upload_vdi_data") as mock_upload,
            mock.patch.object(d, "_xapi_call") as xcall,
        ):
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            xcall.side_effect = lambda proxy, method, *args: {
                "VM.clone": "VM:1",
                "VM.set_is_a_template": None,
                "VM.set_VCPUs_max": None,
                "VM.set_VCPUs_at_startup": None,
                "VM.set_memory_limits": None,
                "VM.set_HVM_boot_params": None,
                "VM.add_to_platform": None,
                "VDI.create": "VDI:1",
                "VBD.create": "VBD:1",
                "VIF.create": "VIF:1",
                "VM.start": None,
            }.get(method, "OK")

            res = d.create_vm(dummy_iso, dummy_img)
            self.assertEqual(res["state"], "running")
            self.assertEqual(res["id"], "VM:1")
            self.assertEqual(mock_upload.call_count, 2)  # OS image + cidata ISO

    def test_xcpng_destroy_vm(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vm", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = XCPngDriver(cfg)

        with (
            mock.patch.object(
                d, "status", return_value={"state": "running", "id": "VM:1"}
            ),
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(d, "_xapi_call") as xcall,
        ):
            mock_proxy = mock.MagicMock()
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            xcall.side_effect = lambda proxy, method, *args: {
                "VM.get_power_state": "Running",
                "VM.clean_shutdown": None,
                "VM.get_VBDs": ["VBD:1"],
                "VBD.get_record": {"empty": False, "VDI": "VDI:1"},
                "VM.destroy": None,
                "VDI.destroy": None,
            }.get(method, "OK")

            d.destroy_vm()
            # If no exception raised, success

    def test_xcpng_cleanup_seed_drive(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vm", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vm")
        d = XCPngDriver(cfg)

        with (
            mock.patch.object(
                d, "status", return_value={"state": "running", "id": "VM:1"}
            ),
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(d, "_xapi_call") as xcall,
        ):
            mock_proxy = mock.MagicMock()
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            unplugged = []
            destroyed_vbds = []
            destroyed_vdis = []

            def mock_call(proxy, method, session, *args):
                if method == "VM.get_VBDs":
                    return ["VBD:OS", "VBD:SEED"]
                if method == "VBD.get_record":
                    vbd_ref = args[0]
                    if vbd_ref == "VBD:OS":
                        return {"userdevice": "0", "type": "Disk", "VDI": "VDI:OS"}
                    return {
                        "userdevice": "1",
                        "type": "Disk",
                        "VDI": "VDI:SEED",
                        "other_config": {"vm_provisioner_seed": "true"},
                    }
                if method in ("VBD.unplug", "VBD.unplug_force"):
                    unplugged.append(args[0])
                    return None
                if method == "VBD.destroy":
                    destroyed_vbds.append(args[0])
                    return None
                if method == "VDI.destroy":
                    destroyed_vdis.append(args[0])
                    return None
                return "OK"

            xcall.side_effect = mock_call
            ok = d.cleanup_seed_drive()
            self.assertTrue(ok)
            self.assertIn("VBD:SEED", unplugged)
            self.assertIn("VBD:SEED", destroyed_vbds)
            self.assertIn("VDI:SEED", destroyed_vdis)
            self.assertNotIn("VBD:OS", destroyed_vbds)

    def test_build_cidata_iso_keep_rendered(self):
        from vm_provisioner.cloud_init import build_cidata_iso

        cfg_dir = make_site_dir(self.tmp, "cidata-dbg", driver="xcpng")
        cfg = load_cfg(cfg_dir, "cidata-dbg")
        out = self.tmp / "dbg_artifacts" / "cidata.iso"
        build_cidata_iso(cfg, out, keep_rendered=True)
        self.assertTrue(out.is_file())
        self.assertTrue((out.parent / "user-data").is_file())
        self.assertTrue((out.parent / "meta-data").is_file())
        self.assertTrue((out.parent / "network-config").is_file())

    def test_xcpng_wait_for_ssh_preserves_seed_when_keep_cidata(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-keep", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-keep")
        d = XCPngDriver(cfg)
        d.cfg.ip = "192.168.1.50"

        with (
            mock.patch.object(
                d, "status", return_value={"state": "running", "id": "VM:1"}
            ),
            mock.patch.object(d, "cleanup_seed_drive") as mock_cleanup,
            mock.patch("socket.create_connection", return_value=mock.MagicMock()),
        ):
            ok = d.wait_for_ssh(timeout_sec=5, poll_sec=1, keep_seed=True)
            self.assertTrue(ok)
            mock_cleanup.assert_not_called()

    def test_xcpng_wait_for_task(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-task", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-task")
        d = XCPngDriver(cfg)
        mock_proxy = mock.MagicMock()

        # Test success status
        with mock.patch.object(d, "_xapi_call", return_value={"status": "success"}):
            d._wait_for_task(mock_proxy, "sess", "task-1", timeout_sec=2)

        # Test failure status raises DriverError
        with (
            mock.patch.object(
                d,
                "_xapi_call",
                return_value={"status": "failure", "error_info": ["ERR"]},
            ),
            self.assertRaises(DriverError),
        ):
            d._wait_for_task(mock_proxy, "sess", "task-2", timeout_sec=2)

    def test_grub_timeout_stream_replaces_correctly(self):
        import io

        sample = (
            b"prefix "
            + (b"x" * 30)
            + b"set timeout=0"
            + (b"y" * 20)
            + b"set timeout=0 suffix"
        )
        stream = XCPngDriver._GrubTimeoutStream(io.BytesIO(sample), 5)
        out = bytearray()
        while True:
            chunk = stream.read(8)
            if not chunk:
                break
            out.extend(chunk)
        self.assertEqual(len(out), len(sample))
        self.assertNotIn(b"set timeout=0", bytes(out))
        self.assertEqual(bytes(out).count(b"set timeout=5"), 2)

    def test_grub_timeout_config_validation(self):
        cfg_dir = make_site_dir(self.tmp, "grub-cfg", driver="xcpng")
        cfg = load_cfg(cfg_dir, "grub-cfg")
        cfg.grub_timeout = 5
        validate_site_config(cfg)  # valid

        cfg.grub_timeout = 10
        with self.assertRaises(ValueError):
            validate_site_config(cfg)

    def test_cloud_init_console_log_output_block(self):
        cfg_dir = make_site_dir(self.tmp, "console-log", driver="xcpng")
        cfg = load_cfg(cfg_dir, "console-log")
        cfg.console_log = True
        files = render_all(cfg)
        self.assertIn("output: {all: '| tee -a /dev/console'}", files["user-data"])

    def test_xcpng_list_and_manage_templates(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-tpl", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-tpl")
        d = XCPngDriver(cfg)

        with (
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(d, "_xapi_call") as xcall,
            mock.patch.object(d, "_upload_vdi_data"),
        ):
            mock_proxy = mock.MagicMock()
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")

            def mock_call(proxy, method, session, *args):
                if method == "VM.get_all_records":
                    return {
                        "VM:1": {
                            "name_label": "Debian Bookworm 12",
                            "is_a_template": True,
                            "is_control_domain": False,
                            "tags": [],
                            "VBDs": [],
                            "uuid": "u1",
                        },
                        "VM:2": {
                            "name_label": "debian-golden",
                            "is_a_template": True,
                            "is_control_domain": False,
                            "tags": ["vm-provisioner-golden"],
                            "VBDs": ["VBD:1"],
                            "uuid": "u2",
                        },
                    }
                if method == "VBD.get_record":
                    return {"type": "Disk", "empty": False, "VDI": "VDI:1"}
                if method == "SR.get_all_records":
                    return {"SR:1": {"name_label": "Local storage"}}
                if method == "VM.clone":
                    return "VM:NEW_TPL"
                if method == "VDI.create":
                    return "VDI:GOLDEN"
                if method == "VBD.create":
                    return "VBD:NEW"
                return "OK"

            xcall.side_effect = mock_call
            templates = d.list_templates()
            self.assertEqual(len(templates), 2)
            self.assertTrue(templates[0]["is_golden"])

            # Test create template
            dummy_img = self.tmp / "dummy.raw"
            dummy_img.write_bytes(b"DATA")
            res = d.create_template("debian-new-golden", dummy_img)
            self.assertEqual(res["state"], "template")
            self.assertEqual(res["vdi"], "VDI:GOLDEN")

            # Test destroy template
            ok = d.destroy_template("debian-golden")
            self.assertTrue(ok)

    def test_truenas_template_create_and_destroy_with_clone_safety(self):
        d = TrueNASDriver(self.cfg)
        existing_objects = {
            "tank/vms/tn-golden-disk",
            "tank/vms/tn-golden-disk@golden",
        }
        active_clones: list[str] = []
        delete_calls: list[tuple[str, list]] = []

        def mock_rpc(method, params=None):
            params = params or []
            if method == "zfs.snapshot.query":
                if "tank/vms/tn-golden-disk@golden" in existing_objects:
                    return [
                        {
                            "id": "tank/vms/tn-golden-disk@golden",
                            "name": "tank/vms/tn-golden-disk@golden",
                            "clones": list(active_clones),
                        }
                    ]
                return []
            elif method == "pool.dataset.query":
                if params and params[0] and params[0][0][0] == "id":
                    target = params[0][0][2]
                    if target in existing_objects:
                        return [{"id": target, "name": target}]
                    return []
                # origin queries
                return []
            elif method in ("zfs.snapshot.delete", "pool.dataset.delete"):
                delete_calls.append((method, params))
                target = params[0]
                existing_objects.discard(target)
                return True
            elif method == "zfs.snapshot.create":
                target = f"{params[0]['dataset']}@{params[0]['name']}"
                existing_objects.add(target)
                return True
            elif method == "pool.dataset.create":
                existing_objects.add(params[0]["name"])
                return True
            return []

        with (
            mock.patch.object(d, "_call", side_effect=mock_rpc),
            mock.patch.object(d, "stream_image") as mock_stream,
        ):
            dummy_img = self.tmp / "dummy.raw"
            dummy_img.write_bytes(b"DATA")

            # 1. Test create template
            res = d.create_template("tn-golden", dummy_img)
            self.assertEqual(res["state"], "template")
            self.assertEqual(res["zvol"], "tank/vms/tn-golden-disk")
            mock_stream.assert_called_once_with(
                dummy_img, target_zvol="tank/vms/tn-golden-disk"
            )

            # 2. Test destroy template blocked when active clones exist (Extreme Danger guardrail)
            active_clones = ["tank/vms/child-vm-1-disk"]
            delete_calls.clear()
            with self.assertRaises(DriverError) as ctx:
                d.destroy_template("tn-golden")
            self.assertIn("EXTREME DANGER", str(ctx.exception))
            self.assertIn("tank/vms/child-vm-1-disk", str(ctx.exception))
            self.assertEqual(len(delete_calls), 0)  # Zero delete calls permitted

            # 3. Test fail-closed on ConnectionError or DriverError during dependency check
            delete_calls.clear()
            active_clones.clear()
            with mock.patch.object(
                d, "_call", side_effect=ConnectionError("RPC timeout")
            ):
                with self.assertRaises(DriverError) as ctx_err:
                    d.destroy_template("tn-golden")
                self.assertIn("Fail-closed", str(ctx_err.exception))
            self.assertEqual(len(delete_calls), 0)

            # 4. Test destroy template succeeds when no clones exist
            delete_calls.clear()
            active_clones = []
            ok = d.destroy_template("tn-golden")
            self.assertTrue(ok)
            self.assertEqual(len(delete_calls), 2)
            self.assertEqual(delete_calls[0][0], "zfs.snapshot.delete")
            self.assertEqual(delete_calls[0][1], ["tank/vms/tn-golden-disk@golden"])
            self.assertEqual(delete_calls[1][0], "pool.dataset.delete")
            self.assertEqual(
                delete_calls[1][1],
                ["tank/vms/tn-golden-disk", {"recursive": False}],
            )

    def test_truenas_verify_storage_readiness_success(self):
        d = TrueNASDriver(self.cfg)

        def mock_call(method, params=None):
            if method == "pool.query":
                return [{"name": "tank", "status": "ONLINE"}]
            if method == "pool.dataset.query":
                return [
                    {
                        "id": "tank/vms",
                        "readonly": {"value": "off"},
                        "available": {"parsed": 500 * 1024**3},
                    }
                ]
            return []

        with mock.patch.object(d, "_call", side_effect=mock_call):
            res = d.verify_storage_readiness()
            self.assertEqual(res["pool"], "tank")
            self.assertEqual(res["pool_status"], "ONLINE")
            self.assertTrue(res["writable"])

    def test_truenas_verify_storage_readiness_readonly_blocked(self):
        d = TrueNASDriver(self.cfg)

        def mock_call(method, params=None):
            if method == "pool.query":
                return [{"name": "tank", "status": "ONLINE"}]
            if method == "pool.dataset.query":
                return [
                    {
                        "id": "tank/vms",
                        "readonly": {"value": "on"},
                        "available": {"parsed": 500 * 1024**3},
                    }
                ]
            return []

        with mock.patch.object(d, "_call", side_effect=mock_call):
            with self.assertRaises(DriverError) as ctx:
                d.verify_storage_readiness()
            self.assertIn("configured read-only", str(ctx.exception))

    def test_truenas_verify_storage_readiness_pool_faulted(self):
        d = TrueNASDriver(self.cfg)

        def mock_call(method, params=None):
            if method == "pool.query":
                return [{"name": "tank", "status": "FAULTED"}]
            return []

        with mock.patch.object(d, "_call", side_effect=mock_call):
            with self.assertRaises(DriverError) as ctx:
                d.verify_storage_readiness()
            self.assertIn("not healthy (status: FAULTED)", str(ctx.exception))

    def test_xcpng_create_import_and_destroy_raw_disk(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vdi-test", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vdi-test")
        d = XCPngDriver(cfg)

        dummy_img = self.tmp / "test-disk.raw"
        dummy_img.write_bytes(b"TEST RAW DISK DATA" * 100)

        mock_proxy = mock.MagicMock()
        with (
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(
                d, "_find_sr", return_value=("SR:1", {"name_label": "Local storage"})
            ),
            mock.patch.object(d, "_upload_vdi_data") as mock_upload,
            mock.patch.object(d, "_xapi_call") as xcall,
        ):
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            xcall.side_effect = lambda proxy, method, *args: {
                "VDI.create": "VDI:NEW_RAW",
                "VDI.get_record": {"VBDs": []},
                "VDI.destroy": None,
            }.get(method, "OK")

            # 1. Test create raw VDI
            vdi_ref = d.create_raw_vdi("test-disk", 1024 * 1024 * 100)
            self.assertEqual(vdi_ref, "VDI:NEW_RAW")

            # 2. Test import raw disk
            d.import_raw_disk(vdi_ref, dummy_img)
            mock_upload.assert_called_once()

            # 3. Test destroy raw VDI
            d.destroy_vdi(vdi_ref)

    def test_xcpng_destroy_vdi_blocked_when_attached_to_vbd(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-vdi-blocked", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-vdi-blocked")
        d = XCPngDriver(cfg)

        mock_proxy = mock.MagicMock()
        with (
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(d, "_xapi_call") as xcall,
        ):
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            xcall.side_effect = lambda proxy, method, *args: {
                "VDI.get_record": {"VBDs": ["VBD:ATTACHED_TO_RUNNING_VM"]},
            }.get(method, "OK")

            with self.assertRaises(DriverError) as ctx:
                d.destroy_vdi("VDI:IN_USE")
            self.assertIn("currently attached to 1 VBD(s)", str(ctx.exception))

    def test_truenas_preflight(self):
        d = TrueNASDriver(self.cfg)

        def mock_call(method, params=None):
            if method == "system.info":
                return {"version": "TrueNAS-SCALE-24.04"}
            if method == "pool.query":
                return [{"name": "tank", "status": "ONLINE"}]
            if method == "pool.dataset.query":
                return [
                    {
                        "id": "tank/vms",
                        "readonly": {"value": "off"},
                        "available": {"parsed": 500 * 1024**3},
                    }
                ]
            if method == "interface.query":
                return [
                    {
                        "name": "br0",
                        "type": "BRIDGE",
                        "state": {"link_state": "LINK_STATE_UP"},
                    }
                ]
            if method == "vm.device.query":
                return []
            return []

        with (
            mock.patch.object(d, "_call", side_effect=mock_call),
            mock.patch.object(d, "status", return_value={"state": "absent"}),
            mock.patch("subprocess.run", return_value=mock.MagicMock(returncode=0)),
        ):
            checks = d.preflight()
            self.assertTrue(len(checks) >= 6)
            statuses = {c["category"]: c["status"] for c in checks}
            self.assertEqual(statuses.get("Hypervisor Auth"), "PASS")
            self.assertEqual(statuses.get("Storage Readiness"), "PASS")
            self.assertEqual(statuses.get("VM Name Safety"), "PASS")

    def test_xcpng_preflight(self):
        cfg_dir = make_site_dir(self.tmp, "xcp-pref", driver="xcpng")
        cfg = load_cfg(cfg_dir, "xcp-pref")
        d = XCPngDriver(cfg)

        mock_proxy = mock.MagicMock()
        with (
            mock.patch.object(d, "_session") as sess,
            mock.patch.object(d, "status", return_value={"state": "absent"}),
            mock.patch.object(
                d,
                "_find_template",
                return_value=("TPL:1", {"name_label": "Other install media"}),
            ),
            mock.patch.object(
                d,
                "_find_sr",
                return_value=(
                    "SR:1",
                    {
                        "name_label": "Local storage",
                        "physical_size": "2000000000000",
                        "physical_utilisation": "100000000000",
                    },
                ),
            ),
            mock.patch.object(
                d,
                "_find_network",
                return_value=("NET:1", {"name_label": "Pool network"}),
            ),
            mock.patch.object(d, "check_mac_in_use", return_value=None),
            mock.patch.object(d, "_xapi_call") as xcall,
        ):
            sess.return_value.__enter__.return_value = (mock_proxy, "session-123")
            xcall.side_effect = lambda proxy, method, *args: {
                "host.get_all_records": {
                    "HOST:1": {
                        "capabilities": ["hvm-3.0-x86_64"],
                        "enabled": True,
                        "name_label": "master",
                    }
                },
                "host.compute_free_memory": str(16 * 1024**3),
            }.get(method, "OK")

            checks = d.preflight()
            self.assertTrue(len(checks) >= 6)
            statuses = {c["category"]: c["status"] for c in checks}
            self.assertEqual(statuses.get("Hypervisor Auth"), "PASS")
            self.assertEqual(statuses.get("Compute Engine"), "PASS")
            self.assertEqual(statuses.get("Memory Headroom"), "PASS")

    def test_truenas_upload_file_ssh_preferred(self):
        d = TrueNASDriver(self.cfg)
        dummy_iso = self.tmp / "test.iso"
        dummy_iso.write_bytes(b"ISO CONTENT")

        with mock.patch("subprocess.run") as mock_subp:
            mock_subp.return_value = mock.MagicMock(returncode=0)
            d.upload_file(dummy_iso, "/mnt/tank/vms/test.iso")
            mock_subp.assert_called_once()
            args = mock_subp.call_args[0][0]
            self.assertIn("ssh", args)
            self.assertIn("cat > /mnt/tank/vms/test.iso", args)

    def test_unknown_driver(self):
        cfg_dir = make_site_dir(self.tmp, "weird", driver="xcpng")
        cfg = load_cfg(cfg_dir, "weird")
        # validation allows only truenas|xcpng; force an unknown driver here
        cfg.driver = "hyperv"
        with self.assertRaises(DriverError):
            get_driver(cfg)

    def test_truenas_requires_token(self):
        self.cfg.api_token = ""
        with self.assertRaises(DriverError):
            TrueNASDriver(self.cfg)

    def test_truenas_status_absent_and_running(self):
        d = TrueNASDriver(self.cfg)
        with mock.patch.object(d, "_request") as req:
            req.return_value = []  # no VMs
            self.assertEqual(d.status(), {"state": "absent"})
            req.return_value = [
                {"id": 7, "name": "test-vm", "status": {"state": "RUNNING"}}
            ]
            st = d.status()
            self.assertEqual(st["state"], "running")
            self.assertEqual(st["id"], 7)

    def test_truenas_create_conflict(self):
        d = TrueNASDriver(self.cfg)
        with mock.patch.object(d, "_request") as req:
            req.return_value = [
                {"id": 7, "name": "test-vm", "status": {"state": "RUNNING"}}
            ]
            with self.assertRaises(DriverError, msg="existing VM must block create"):
                d.create_vm(Path("/tmp/cidata.iso"), Path("/tmp/img.raw"))

    def test_truenas_http_error_wrapped(self):
        import email.message
        import io

        d = TrueNASDriver(self.cfg)
        fp = io.BytesIO(b'{"msg": "bad token"}')
        hdrs = email.message.Message()
        err = urllib.error.HTTPError(
            "https://x/api",
            401,
            "Unauthorized",
            hdrs,
            fp,
        )
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(DriverError) as cm:
                d._request("GET", "vm")
            self.assertIn("HTTP 401", str(cm.exception))
        err.close()

    def test_vm_payload_uses_mac_and_zvol(self):
        d = TrueNASDriver(self.cfg)
        payload = d._vm_payload("/tank/vms/test-vm/cidata.iso")
        self.assertEqual(payload["name"], "test_vm")
        self.assertEqual(payload["vcpus"], 2)
        devices = {dev["dtype"]: dev for dev in payload["devices"]}
        self.assertEqual(
            devices["DISK"]["attributes"]["path"], "/dev/zvol/tank/vms/test-vm"
        )
        self.assertEqual(devices["NIC"]["attributes"]["mac"], "02:11:22:33:44:55")
        self.assertEqual(
            devices["CDROM"]["attributes"]["path"], "/tank/vms/test-vm/cidata.iso"
        )

    def test_truenas_wait_for_ssh_dynamic_dhcp_discovery(self):
        self.cfg.ip = ""
        self.cfg.net_mode = "dhcp"
        self.cfg.mac_address = "52:54:00:99:88:77"
        d = TrueNASDriver(self.cfg)
        with (
            mock.patch.object(d, "status", return_value={"state": "running"}),
            mock.patch(
                "vm_provisioner.mac_util.get_active_network_macs",
                return_value={"52:54:00:99:88:77": "192.168.1.188"},
            ),
            mock.patch("socket.create_connection", return_value=mock.MagicMock()),
        ):
            ok = d.wait_for_ssh(timeout_sec=5, poll_sec=1)
            self.assertTrue(ok)


class TestCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        make_site_dir(self.tmp, "cli-vm")
        import vm_provisioner.__main__ as m

        self.m = m

    def _run(self, argv):
        """Run the CLI with site resolution rooted at the temp repo."""
        with (
            mock.patch(
                "vm_provisioner.__main__.resolve_site",
                side_effect=lambda s=None, root=None: resolve_site(s, self.tmp),
            ),
            mock.patch(
                "vm_provisioner.__main__.site_path",
                side_effect=lambda s, root=None: site_path(s, self.tmp),
            ),
        ):
            return self.m.main(argv)

    def test_validate_site_ok(self):
        rc = self._run(["validate-site", "cli-vm"])
        self.assertEqual(rc, 0)

    def test_preflight_ok(self):
        with mock.patch("vm_provisioner.__main__.get_driver") as gd:
            gd.return_value.preflight.return_value = [
                {"status": "PASS", "category": "Test", "message": "all good", "fix": ""}
            ]
            rc = self._run(["preflight", "cli-vm"])
            self.assertEqual(rc, 0)

    def test_render_iso_render_only(self):
        rc = self._run(["render-iso", "cli-vm", "--render-only"])
        self.assertEqual(rc, 0)

    def test_status_with_mocked_driver(self):
        with (
            mock.patch("vm_provisioner.__main__.get_driver") as gd,
            mock.patch(
                "vm_provisioner.__main__.resolve_site",
                side_effect=lambda s=None, root=None: resolve_site(s, self.tmp),
            ),
            mock.patch(
                "vm_provisioner.__main__.site_path",
                side_effect=lambda s, root=None: site_path(s, self.tmp),
            ),
        ):
            gd.return_value.status.return_value = {"state": "running", "id": 1}
            rc = self.m.main(["status", "cli-vm"])
        self.assertEqual(rc, 0)

    def test_bad_site_returns_1(self):
        with self.assertRaises(SystemExit):
            self._run(["validate-site", "ghost"])

    def test_cli_generate_mac(self):
        with mock.patch("sys.stdout"):
            rc = self._run(["generate-mac"])
            self.assertEqual(rc, 0)


class TestMacUtil(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vmp-test-mac-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_generate_mac_valid_format(self):
        mac = generate_mac()
        self.assertTrue(is_valid_mac(mac))
        self.assertTrue(mac.startswith("52:54:00:"))

    def test_generate_mac_custom_prefix(self):
        mac = generate_mac("02:aa:bb")
        self.assertTrue(is_valid_mac(mac))
        self.assertTrue(mac.startswith("02:aa:bb:"))

    def test_normalize_mac(self):
        self.assertEqual(normalize_mac("52-54-00-11-22-AA"), "52:54:00:11:22:aa")

    def test_generate_unique_mac_avoids_collisions(self):
        existing = {"52:54:00:00:00:01", "52:54:00:00:00:02"}
        new_mac = generate_unique_mac(existing_macs=existing, prefix="52:54:00")
        self.assertTrue(is_valid_mac(new_mac))
        self.assertNotIn(new_mac, existing)

    def test_check_mac_collisions_profile_conflict(self):
        make_site_dir(self.tmp, "site-a", mac_address="52:54:00:11:22:33")
        make_site_dir(self.tmp, "site-b", mac_address="52:54:00:11:22:33")
        conflicts = check_mac_collisions(
            "52:54:00:11:22:33", target_site="site-b", repo_root=self.tmp
        )
        self.assertTrue(any("Collision with site-conf/site-a" in c for c in conflicts))

    def test_check_mac_collisions_clean(self):
        make_site_dir(self.tmp, "site-a", mac_address="52:54:00:11:22:33")
        conflicts = check_mac_collisions(
            "52:54:00:99:88:77", target_site="site-b", repo_root=self.tmp
        )
        self.assertEqual(conflicts, [])

    def test_check_mac_collisions_arp_conflict(self):
        with mock.patch(
            "vm_provisioner.mac_util.get_active_network_macs",
            return_value={"52:54:00:12:34:56": "192.168.1.99"},
        ):
            conflicts = check_mac_collisions("52:54:00:12:34:56")
            self.assertTrue(any("ACTIVE on the local network" in c for c in conflicts))


class TestTrueNASWSClient(unittest.TestCase):
    def test_client_init(self):
        client = TrueNASWSClient("https://10.0.0.1", "my-token", verify_ssl=False)
        self.assertEqual(client.endpoint, "https://10.0.0.1")
        self.assertEqual(client.api_token, "my-token")
        self.assertFalse(client.verify_ssl)

    def test_ws_frame_roundtrip(self):
        client = TrueNASWSClient("https://10.0.0.1", "my-token")
        fake_sock = mock.MagicMock()
        client.sock = fake_sock

        sent_bytes = bytearray()
        fake_sock.sendall.side_effect = sent_bytes.extend

        payload = b'{"hello": "world"}'
        client._send_frame(0x01, payload)
        self.assertGreater(len(sent_bytes), len(payload))

        # Check unmasking on server side (simulated)
        mask = sent_bytes[2:6]
        masked_data = sent_bytes[6:]
        unmasked = bytes(b ^ mask[i % 4] for i, b in enumerate(masked_data))
        self.assertEqual(unmasked, payload)


if __name__ == "__main__":
    unittest.main()
