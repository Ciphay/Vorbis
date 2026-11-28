"""The installer of Vorbis OS (the system installer on the ISO, not the archive installer for games in couch/installer).

Pure logic, no UI: disks and partitions (disks.py), what an installation will do with a disk (plan.py), the GPU and the package lists
(hardware.py), the run itself (runner.py, with a simulated run for the interface: fake.py). wiring_osinstall.py puts it behind RPC;
web/js/screens/osinstall.js is the screen. Engine: archinstall (decided 2026-11-27); the connection to it is not written yet.
"""
