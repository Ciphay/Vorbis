"""The system installer: disks from lsblk, what a plan does with a disk, the account checks, the package lists, the simulated run."""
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
        root = p["partitions"][-1]
        self.assertEqual(root["fs"], "btrfs")
        self.assertIn("@.snapshots", [s["name"] for s in root["subvolumes"]])
        self.assertIn("erases_disk", p["warnings"])
        self.assertTrue(p["snapshots"])
        total = sum(x["size"] for x in p["partitions"])
        self.assertLessEqual(total, fake_disks()["sda"]["size"])

    def test_whole_disk_bios_gets_a_bios_boot_partition_and_ext4_has_no_snapshots(self):
        p = plan.make_plan(fake_disks()["sda"], "whole", "ext4", "bios")
        self.assertEqual([x["role"] for x in p["partitions"]], ["bios_boot", "root"])
        self.assertFalse(p["snapshots"])
        self.assertNotIn("subvolumes", p["partitions"][-1])

    def test_erasing_a_disk_with_windows_says_so(self):
        p = plan.make_plan(fake_disks()["nvme0n1"], "whole", "btrfs", "uefi")
        self.assertIn("erases_windows", p["warnings"])

    def test_dual_boot_uses_the_free_area_and_the_existing_efi_partition(self):
        d = fake_disks()["nvme0n1"]
        p = plan.make_plan(d, "free", "btrfs", "uefi")
        self.assertTrue(p["ok"], p)
        efi = p["partitions"][0]
        self.assertEqual((efi["role"], efi["format"], efi["path"]), ("efi", False, "/dev/nvme0n1p1"))
        self.assertGreater(p["partitions"][-1]["start"], 600 * GIB)
        self.assertIn("windows_fast_startup", p["warnings"])
        self.assertIn("windows_bitlocker", p["warnings"])
        self.assertNotIn("erases_disk", p["warnings"])

    def test_no_free_space_for_dual_boot_on_an_empty_full_disk(self):
        d = dict(fake_disks()["sda"])
        d["free"] = []
        self.assertEqual(plan.make_plan(d, "free", "btrfs", "uefi")["errors"], ["no_free_space"])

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

    def test_the_real_run_says_the_engine_is_not_connected(self):
        ended, result = threading.Event(), []
        runner.Run({}, lambda p: None, lambda ok, err: (result.append((ok, err)), ended.set()), fake=False).start()
        self.assertTrue(ended.wait(5))
        self.assertEqual(result[0][0], False)
        self.assertIn("not connected", result[0][1])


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


if __name__ == "__main__":
    unittest.main()
