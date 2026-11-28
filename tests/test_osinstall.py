"""The system installer: disks from lsblk, what a plan does with a disk, the account checks, the package lists, the simulated run."""
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from couch import wiring_osinstall as wo  # noqa: E402
from couch.osinstall import disks, fake, hardware, plan, runner  # noqa: E402

GIB = 1 << 30


def fake_disks():
    return {d["name"]: d for d in disks.parse_lsblk(fake.fake_lsblk())}


class DisksTests(unittest.TestCase):
    def test_the_three_fake_disks(self):
        d = fake_disks()
        self.assertEqual(sorted(d), ["nvme0n1", "sda", "sdb"])
        self.assertTrue(d["nvme0n1"]["windows"])
        self.assertTrue(d["nvme0n1"]["usable"])
        self.assertFalse(d["sda"]["windows"])
        self.assertTrue(d["sdb"]["live"])
        self.assertEqual(d["sdb"]["reason"], "live", "the stick the installer runs from is never offered")

    def test_free_space_after_windows(self):
        gaps = fake_disks()["nvme0n1"]["free"]
        self.assertEqual(len(gaps), 1)
        self.assertGreater(gaps[0]["size"], 390 * GIB)

    def test_loop_and_rom_are_ignored(self):
        text = '{"blockdevices":[{"name":"loop0","type":"loop","size":1},{"name":"sr0","type":"rom","size":1}]}'
        self.assertEqual(disks.parse_lsblk(text), [])

    def test_a_small_disk_is_not_usable(self):
        text = '{"blockdevices":[{"name":"sdc","path":"/dev/sdc","type":"disk","size":%d,"log-sec":512,"children":[]}]}' % (8 * GIB)
        d = disks.parse_lsblk(text)[0]
        self.assertEqual((d["usable"], d["reason"]), (False, "small"))

    def test_garbage_gives_no_disks(self):
        self.assertEqual(disks.parse_lsblk("not json"), [])


class PlanTests(unittest.TestCase):
    def test_whole_disk_uefi_btrfs(self):
        p = plan.make_plan(fake_disks()["sda"], "whole", "btrfs", "uefi")
        self.assertTrue(p["ok"])
        self.assertEqual([x["role"] for x in p["partitions"]], ["efi", "root"])
        self.assertEqual(p["table"], "gpt")
        root = p["partitions"][-1]
        self.assertEqual(root["fs"], "btrfs")
        self.assertIn("@.snapshots", [s["name"] for s in root["subvolumes"]])
        self.assertIn("erases_disk", p["warnings"])
        self.assertTrue(p["snapshots"])
        self.assertLessEqual(sum(x["size"] for x in p["partitions"]), fake_disks()["sda"]["size"])

    def test_whole_disk_bios_is_mbr_with_a_boot_partition_and_ext4_has_no_snapshots(self):
        p = plan.make_plan(fake_disks()["sda"], "whole", "ext4", "bios")
        self.assertEqual((p["table"], [x["role"] for x in p["partitions"]]), ("dos", ["boot", "root"]))
        self.assertEqual(p["partitions"][0]["mount"], "/boot")
        self.assertFalse(p["snapshots"])
        self.assertNotIn("subvolumes", p["partitions"][-1])

    def test_bios_whole_disk_over_2tib_is_refused(self):
        d = dict(fake_disks()["sda"])
        d["size"] = 3 * (1 << 40)
        self.assertIn("mbr_limit", plan.make_plan(d, "whole", "btrfs", "bios")["errors"])

    def test_erasing_a_disk_with_windows_says_so(self):
        self.assertIn("erases_windows", plan.make_plan(fake_disks()["nvme0n1"], "whole", "btrfs", "uefi")["warnings"])

    def test_dual_boot_uses_the_free_area_and_the_existing_efi_partition(self):
        p = plan.make_plan(fake_disks()["nvme0n1"], "free", "btrfs", "uefi")
        self.assertTrue(p["ok"], p)
        efi = p["partitions"][0]
        self.assertEqual((efi["role"], efi["format"], efi["path"], efi["exists"]), ("efi", False, "/dev/nvme0n1p1", True))
        self.assertGreater(p["areaStart"], 600 * GIB)
        self.assertEqual(p["areaStart"] % (1 << 20), 0)
        self.assertIn("windows_fast_startup", p["warnings"])
        self.assertIn("windows_bitlocker", p["warnings"])
        self.assertNotIn("erases_disk", p["warnings"])

    def test_bios_dual_boot_needs_an_mbr_disk(self):
        self.assertIn("bios_gpt", plan.make_plan(fake_disks()["nvme0n1"], "free", "btrfs", "bios")["errors"])

    def test_no_free_space_for_dual_boot_on_a_full_disk(self):
        d = dict(fake_disks()["sda"])
        d["free"] = []
        self.assertEqual(plan.make_plan(d, "free", "btrfs", "uefi")["errors"], ["no_free_space"])

    def test_shrinking_windows_makes_room_after_the_smaller_partition(self):
        d = fake_disks()["nvme0n1"]
        p = plan.make_plan(d, "shrink", "btrfs", "uefi", shrink=100 * GIB, shrink_part="/dev/nvme0n1p3")
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["shrink"]["partition"], "/dev/nvme0n1p3")
        self.assertEqual(p["shrink"]["newSize"], 500 * GIB)
        self.assertIn("shrinks_windows", p["warnings"])
        win = next(x for x in d["partitions"] if x["path"] == "/dev/nvme0n1p3")
        self.assertEqual(p["areaStart"], -(-(win["start"] + 500 * GIB) // (1 << 20)) * (1 << 20))

    def test_shrink_sizes_that_do_not_fit_are_refused(self):
        d = fake_disks()["nvme0n1"]
        self.assertIn("shrink_size", plan.make_plan(d, "shrink", "btrfs", "uefi", shrink=10 * GIB)["errors"])
        self.assertIn("shrink_size", plan.make_plan(d, "shrink", "btrfs", "uefi", shrink=600 * GIB)["errors"])
        self.assertIn("no_windows", plan.make_plan(fake_disks()["sda"], "shrink", "btrfs", "uefi", shrink=100 * GIB)["errors"])

    def test_the_installer_stick_is_refused(self):
        p = plan.make_plan(fake_disks()["sdb"], "whole", "btrfs", "uefi")
        self.assertFalse(p["ok"])
        self.assertIn("disk_live", p["errors"])

    def test_bad_arguments(self):
        d = fake_disks()["sda"]
        self.assertIn("how", plan.make_plan(d, "half", "btrfs", "uefi")["errors"])
        self.assertIn("fs", plan.make_plan(d, "whole", "ntfs", "uefi")["errors"])
        self.assertIn("boot", plan.make_plan(d, "whole", "btrfs", "arm")["errors"])


class HardwareTests(unittest.TestCase):
    LSPCI = ("00:02.0 VGA compatible controller [0300]: Intel Corporation Raptor Lake-P [8086:a7a0] (rev 04)\n"
             "01:00.0 3D controller [0302]: NVIDIA Corporation AD107M [GeForce RTX 4060 Max-Q] [10de:28e0] (rev a1)\n"
             "02:00.0 Network controller [0280]: Intel Corporation Wi-Fi 6E [8086:272b]\n")

    def test_hybrid_laptop(self):
        class Done:
            stdout, returncode = self.LSPCI, 0
        self.assertEqual(hardware.detect_gpus(lambda *a, **k: Done()), ["intel", "nvidia"])

    def test_no_lspci(self):
        def boom(*a, **k):
            raise OSError("no lspci")
        self.assertEqual(hardware.detect_gpus(boom), [])

    def test_package_lists_are_summed_without_repeats(self):
        with tempfile.TemporaryDirectory() as d:
            for name, text in {"base": "base\nlinux\n# comment\n", "kde": "plasma-meta\n", "gaming": "vorbis\nmesa\n",
                               "gpu-amd": "mesa\nvulkan-radeon\n", "gpu-nvidia": "nvidia-open\n", "fs-btrfs": "snapper\n"}.items():
                with open(os.path.join(d, name + ".list"), "w") as fh:
                    fh.write(text)
            got = hardware.package_lists(d, "btrfs", ["amd", "nvidia"])
            self.assertEqual(got, ["base", "linux", "plasma-meta", "vorbis", "mesa", "vulkan-radeon", "nvidia-open", "snapper"])
            self.assertNotIn("snapper", hardware.package_lists(d, "ext4", []))


class AccountTests(unittest.TestCase):
    def test_good(self):
        self.assertEqual(wo.check_account("rafael", "secret", "vorbis-pc"), [])

    def test_bad_user_names(self):
        for name in ("", "Root", "root", "1abc", "a b", "x" * 40, "rm;x"):
            self.assertIn("username", wo.check_account(name, "secret", "vorbis-pc"), name)

    def test_short_password_and_bad_host(self):
        self.assertEqual(wo.check_account("rafael", "abc", "-bad-"), ["password", "hostname"])


class RunTests(unittest.TestCase):
    def test_a_step_that_comes_back_makes_the_later_ones_wait_again(self):
        """archinstall installs the packages twice (the base, then the long list): the second time the progress goes back to "packages"."""
        run = runner.Run({}, lambda p: None, lambda ok, err: None, fake=True)
        run._set("bootloader", 0)
        states = {i["id"]: i["state"] for i in run.items}
        self.assertEqual((states["packages"], states["bootloader"], states["finish"]), ("done", "running", "waiting"))
        run._set("packages", 10)
        states = {i["id"]: i["state"] for i in run.items}
        self.assertEqual((states["format"], states["packages"], states["configure"], states["bootloader"]),
                         ("done", "running", "waiting", "waiting"))

    def test_simulated_run_goes_through_every_step(self):
        os.environ["COUCH_OSINSTALL_FAKE_SPEED"] = "1000"
        events, ended = [], threading.Event()
        result = []
        run = runner.Run({}, events.append, lambda ok, err: (result.append((ok, err)), ended.set()), fake=True)
        run.start()
        self.assertTrue(ended.wait(10))
        self.assertEqual(result, [(True, "")])
        self.assertEqual(events[-1]["percent"], 100.0)
        self.assertTrue(all(i["state"] == "done" for i in events[-1]["items"]))

    def test_cancel(self):
        os.environ["COUCH_OSINSTALL_FAKE_SPEED"] = "2"
        ended, result = threading.Event(), []
        run = runner.Run({}, lambda p: None, lambda ok, err: (result.append((ok, err)), ended.set()), fake=True)
        run.start()
        run.cancel()
        self.assertTrue(ended.wait(10))
        self.assertEqual(result, [(False, "cancelled")])

    def run_real(self, script):
        """The real run against a stand-in helper (a shell script) without sudo."""
        with tempfile.TemporaryDirectory() as d:
            helper = os.path.join(d, "helper")
            with open(helper, "w") as fh:
                fh.write("#!/bin/sh\n" + script)
            os.chmod(helper, 0o755)
            os.environ["COUCH_OSINSTALL_HELPER"], os.environ["COUCH_OSINSTALL_SUDO"] = helper, ""
            try:
                events, ended, result = [], threading.Event(), []
                run = runner.Run({}, events.append, lambda ok, err: (result.append((ok, err)), ended.set()), fake=False, request="/x")
                run.start()
                self.assertTrue(ended.wait(10))
            finally:
                del os.environ["COUCH_OSINSTALL_HELPER"], os.environ["COUCH_OSINSTALL_SUDO"]
            return events, result

    def test_the_real_run_follows_the_helper(self):
        events, result = self.run_real("echo STEP partition 0\necho STEP format 50\necho STEP packages 30\necho STEP bootloader 100\necho RESULT ok\n")
        self.assertEqual(result, [(True, "")])
        mid = next(e for e in events if e["percent"] and e["items"][2]["state"] == "running")
        self.assertEqual([i["state"] for i in mid["items"][:2]], ["done", "done"], "the steps before a running one are done")
        self.assertTrue(all(i["state"] == "done" for i in events[-1]["items"]))

    def test_the_real_run_reports_an_error_of_the_helper(self):
        events, result = self.run_real("echo STEP packages 10\necho RESULT error archinstall ended with code 1\nexit 1\n")
        self.assertEqual(result, [(False, "archinstall ended with code 1")])

    def test_the_real_run_without_a_result_is_an_error(self):
        events, result = self.run_real("echo STEP partition 0\nexit 3\n")
        self.assertFalse(result[0][0])
        self.assertIn("code 3", result[0][1])

    def test_a_missing_helper_is_an_error_not_a_crash(self):
        os.environ["COUCH_OSINSTALL_HELPER"], os.environ["COUCH_OSINSTALL_SUDO"] = "/nonexistent/helper", ""
        try:
            ended, result = threading.Event(), []
            runner.Run({}, lambda p: None, lambda ok, err: (result.append((ok, err)), ended.set()), fake=False, request="/x").start()
            self.assertTrue(ended.wait(5))
        finally:
            del os.environ["COUCH_OSINSTALL_HELPER"], os.environ["COUCH_OSINSTALL_SUDO"]
        self.assertFalse(result[0][0])

    def test_request_files_are_private(self):
        with tempfile.TemporaryDirectory() as d:
            path = runner.write_request({"a": 1}, {"users": []}, {"disk": "/dev/x"}, folder=os.path.join(d, "run"))
            for name in ("config.json", "creds.json", "request.json"):
                self.assertEqual(oct(os.stat(os.path.join(d, "run", name)).st_mode & 0o777), "0o600")
            self.assertEqual(oct(os.stat(os.path.join(d, "run")).st_mode & 0o777), "0o700")
            self.assertEqual(json.load(open(path))["disk"], "/dev/x")


class CarryTests(unittest.TestCase):
    def make(self, root):
        for rel, text in {"etc/NetworkManager/system-connections/Home.nmconnection": "[wifi-security]\npsk=secret\n",
                          "etc/NetworkManager/system-connections/notes.txt": "not a connection",
                          "var/lib/bluetooth/AA:BB:CC:DD:EE:FF/settings": "[General]\n",
                          "var/lib/bluetooth/AA:BB:CC:DD:EE:FF/11:22:33:44:55:66/info": "[LinkKey]\nKey=00\n"}.items():
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)

    def test_connections_and_pairings_are_carried_with_private_permissions(self):
        from couch.osinstall import carry
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self.make(a)
            self.assertEqual(carry.carry_over(a, b), {"network": 1, "bluetooth": 2})
            conn = os.path.join(b, "etc/NetworkManager/system-connections/Home.nmconnection")
            self.assertEqual(oct(os.stat(conn).st_mode & 0o777), "0o600")
            self.assertFalse(os.path.exists(os.path.join(b, "etc/NetworkManager/system-connections/notes.txt")))
            self.assertTrue(os.path.isfile(os.path.join(b, "var/lib/bluetooth/AA:BB:CC:DD:EE:FF/11:22:33:44:55:66/info")))

    def test_links_are_never_followed(self):
        from couch.osinstall import carry
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b, tempfile.TemporaryDirectory() as outside:
            self.make(a)
            with open(os.path.join(outside, "x.nmconnection"), "w") as fh:
                fh.write("secret of someone else")
            os.symlink(os.path.join(outside, "x.nmconnection"), os.path.join(a, "etc/NetworkManager/system-connections/link.nmconnection"))
            os.symlink(outside, os.path.join(a, "var/lib/bluetooth/sneaky"))
            got = carry.carry_over(a, b)
            self.assertEqual(got["network"], 1)
            self.assertFalse(os.path.exists(os.path.join(b, "etc/NetworkManager/system-connections/link.nmconnection")))
            self.assertFalse(os.path.exists(os.path.join(b, "var/lib/bluetooth/sneaky")))

    def test_nothing_to_carry(self):
        from couch.osinstall import carry
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self.assertEqual(carry.carry_over(a, b), {"network": 0, "bluetooth": 0})

    def test_bluetooth_adapter_detection(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(hardware.bluetooth_present(root))
            os.makedirs(os.path.join(root, "sys/class/bluetooth/hci0"))
            self.assertTrue(hardware.bluetooth_present(root))


class EngineTests(unittest.TestCase):
    CHOICES = {"locale": "pt_BR.UTF-8", "keyboard": "br-abnt2", "hostname": "vorbis-pc", "username": "rafael", "password": "secret1",
               "timezone": "America/Sao_Paulo"}

    def build(self, disk, how, fs, boot, **kw):
        from couch.osinstall import engine
        p = plan.make_plan(fake_disks()[disk], how, fs, boot, **kw)
        self.assertTrue(p["ok"], p)
        return engine.build(self.CHOICES, p, fake_disks()[disk], ["base", "vorbis"]), p

    def test_the_tuning_is_enabled_and_applied_before_grub_mkconfig(self):
        """vorbis-tuning: its boot service on, and `vorbis-tune apply` (in the chroot it only enables units) so they run from the first boot."""
        (cfg, _c), _p = self.build("sda", "whole", "btrfs", "uefi")
        commands = cfg["custom_commands"]
        mkconfig = next(i for i, c in enumerate(commands) if c.startswith("grub-mkconfig"))
        for want in ("systemctl enable vorbis-tuning.service", "vorbis-tune apply"):
            i = next((i for i, c in enumerate(commands) if c == want), None)
            self.assertIsNotNone(i, want)
            self.assertLess(i, mkconfig)

    def test_the_grub_entry_is_named_vorbis_os_before_grub_mkconfig(self):
        (cfg, _c), _p = self.build("sda", "whole", "btrfs", "uefi")
        commands = cfg["custom_commands"]
        named = next((i for i, c in enumerate(commands) if 'GRUB_DISTRIBUTOR="Vorbis OS"' in c), None)
        self.assertIsNotNone(named)
        mkconfig = next(i for i, c in enumerate(commands) if c.startswith("grub-mkconfig"))
        self.assertLess(named, mkconfig)
        patched = next((i for i, c in enumerate(commands) if c == "/usr/lib/vorbis/vorbis-grub-name"), None)
        self.assertIsNotNone(patched, "10_linux would name the entry 'Vorbis OS Linux'")
        self.assertLess(patched, mkconfig)

    def test_uefi_links_the_grub_folder_before_grub_mkconfig(self):
        """archinstall puts GRUB in /boot/efi/grub (the EFI partition is the boot partition); the tools use /boot/grub."""
        (cfg, _c), _p = self.build("sda", "whole", "btrfs", "uefi")
        commands = cfg["custom_commands"]
        link = next(i for i, c in enumerate(commands) if "ln -s efi/grub /boot/grub" in c)
        mkconfig = next(i for i, c in enumerate(commands) if c.startswith("grub-mkconfig"))
        self.assertLess(link, mkconfig)

    def test_uefi_leaves_a_loader_on_the_fallback_path_without_replacing_one(self):
        (cfg, _c), _p = self.build("sda", "whole", "btrfs", "uefi")
        cmd = next(c for c in cfg["custom_commands"] if "EFI/BOOT/BOOTX64.EFI" in c)
        self.assertTrue(cmd.startswith("[ -e /boot/efi/EFI/BOOT/BOOTX64.EFI ] ||"), "only when there is none (a dual boot shares the partition)")
        (cfg, _c), _p = self.build("sda", "whole", "ext4", "bios")
        self.assertFalse(any("BOOTX64.EFI" in c for c in cfg["custom_commands"]))

    def test_bios_has_a_real_boot_folder_and_no_link(self):
        (cfg, _c), _p = self.build("sda", "whole", "ext4", "bios")
        self.assertFalse(any("ln -s efi/grub" in c for c in cfg["custom_commands"]))

    def test_the_packages_have_servers_to_come_from(self):
        """The live system has no working mirror list: without custom servers pacstrap cannot download a single package."""
        (cfg, _creds), _p = self.build("sda", "whole", "ext4", "uefi")
        servers = [s["url"] for s in cfg["mirror_config"]["custom_servers"]]
        self.assertGreaterEqual(len(servers), 2)
        for url in servers:
            self.assertTrue(url.startswith("https://") and url.endswith("/$repo/os/$arch"), url)

    def test_whole_disk_uefi_btrfs(self):
        (cfg, creds), p = self.build("sda", "whole", "btrfs", "uefi")
        dm = cfg["disk_config"]["device_modifications"][0]
        self.assertEqual((dm["device"], dm["wipe"]), ("/dev/sda", True))
        efi, root = dm["partitions"]
        self.assertEqual((efi["fs_type"], efi["mountpoint"], efi["flags"], efi["status"]), ("fat32", "/boot/efi", ["boot", "esp"], "create"))
        self.assertEqual(efi["start"]["value"], 1 << 20)
        self.assertEqual(root["start"]["value"], (1 << 20) + (1 << 30), "the root starts where the EFI partition ends")
        self.assertIsNone(root["mountpoint"])
        self.assertEqual([b["name"] for b in root["btrfs"]], ["@", "@home", "@log", "@pkg", "@.snapshots"])
        self.assertNotIn("btrfs_options", cfg["disk_config"], "archinstall would drop it: Snapper is set up by custom_commands")
        self.assertTrue(any("snapper-timeline.timer" in c for c in cfg["custom_commands"]))
        end = root["start"]["value"] + root["size"]["value"]
        self.assertLessEqual(end, fake_disks()["sda"]["size"] - (1 << 20), "a MiB is left at the end for the table")

    def test_ext4_has_no_btrfs_options(self):
        (cfg, _), _ = self.build("sda", "whole", "ext4", "uefi")
        self.assertEqual(cfg["disk_config"]["device_modifications"][0]["partitions"][-1]["mountpoint"], "/")
        self.assertFalse(any("snapper" in c for c in cfg["custom_commands"]), "no snapshots on ext4")

    def test_bios_has_a_boot_partition(self):
        (cfg, _), _ = self.build("sda", "whole", "ext4", "bios")
        boot = cfg["disk_config"]["device_modifications"][0]["partitions"][0]
        self.assertEqual((boot["mountpoint"], boot["fs_type"], boot["flags"]), ("/boot", "ext4", ["boot"]))

    def test_dual_boot_keeps_windows_and_mounts_its_efi_partition(self):
        (cfg, _), p = self.build("nvme0n1", "free", "btrfs", "uefi")
        dm = cfg["disk_config"]["device_modifications"][0]
        self.assertFalse(dm["wipe"])
        self.assertEqual(cfg["disk_config"]["config_type"], "manual_partitioning")
        efi, root = dm["partitions"]
        self.assertEqual((efi["status"], efi["dev_path"], efi["mountpoint"]), ("existing", "/dev/nvme0n1p1", "/boot/efi"))
        self.assertEqual(root["start"]["value"], p["areaStart"])
        self.assertGreater(root["start"]["value"], 600 * GIB)

    def test_the_rest_of_the_configuration(self):
        (cfg, creds), _ = self.build("sda", "whole", "btrfs", "uefi")
        self.assertEqual(cfg["bootloader_config"]["bootloader"], "Grub")
        self.assertEqual(cfg["locale_config"], {"kb_layout": "br-abnt2", "sys_enc": "UTF-8", "sys_lang": "pt_BR"})
        self.assertEqual((cfg["hostname"], cfg["timezone"]), ("vorbis-pc", "America/Sao_Paulo"))
        self.assertEqual(cfg["network_config"], {"type": "nm"})
        self.assertIn("multilib", cfg["mirror_config"]["optional_repositories"])
        self.assertEqual(cfg["mirror_config"]["custom_repositories"][0]["url"], "file:///opt/vorbis-repo")
        self.assertIn("/usr/lib/vorbis/session/vorbis-set-session --user rafael vorbis", cfg["custom_commands"])
        self.assertTrue(any("GRUB_DISABLE_OS_PROBER=false" in c for c in cfg["custom_commands"]))
        self.assertTrue(any("GRUB_DEFAULT=saved" in c for c in cfg["custom_commands"]), "GRUB remembers the last system chosen")
        self.assertIn("systemctl enable vorbis-firstboot.service", cfg["custom_commands"])
        order = [i for i, c in enumerate(cfg["custom_commands"]) if "plymouth" in c or "mkinitcpio -P" in c or "grub-mkconfig" in c]
        self.assertEqual(len(order), 3, "hook, initramfs, GRUB menu")
        self.assertIn("mkinitcpio -P", cfg["custom_commands"])
        self.assertLess(cfg["custom_commands"].index("mkinitcpio -P"), cfg["custom_commands"].index("grub-mkconfig -o /boot/grub/grub.cfg"))
        self.assertEqual(creds["users"], [{"username": "rafael", "!password": "secret1", "sudo": True}])
        self.assertNotIn("secret1", str(cfg), "the password goes only into the credentials")


class ShrinkEngineTests(unittest.TestCase):
    def test_shrinking_windows_installs_into_the_freed_room(self):
        from couch.osinstall import engine
        d = fake_disks()["nvme0n1"]
        p = plan.make_plan(d, "shrink", "btrfs", "uefi", shrink=100 * GIB, shrink_part="/dev/nvme0n1p3")
        cfg, _ = engine.build(EngineTests.CHOICES, p, d, ["base"])
        dm = cfg["disk_config"]["device_modifications"][0]
        self.assertFalse(dm["wipe"], "Windows is not wiped")
        root = dm["partitions"][-1]
        self.assertEqual(root["start"]["value"], p["areaStart"])
        win = next(x for x in d["partitions"] if x["path"] == "/dev/nvme0n1p3")
        self.assertGreaterEqual(root["start"]["value"], win["start"] + 500 * GIB, "the new root starts after the smaller Windows partition")
        self.assertEqual(p["shrink"], {"partition": "/dev/nvme0n1p3", "newSize": 500 * GIB, "freed": p["shrink"]["freed"]})


if __name__ == "__main__":
    unittest.main()
