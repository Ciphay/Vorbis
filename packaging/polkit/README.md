# Mounting disks from the console

In the game mode session, `udisksctl mount` is refused by polkit (`NotAuthorizedCanObtain`) because that session has no
seat of its own. To let Vorbis OS mount a disk from Settings › Storage, install the rule once as root:

```bash
sudo install -m 644 packaging/polkit/50-vorbis-udisks.rules /etc/polkit-1/rules.d/
```

The rule names the user `rafael`; edit the file first if the console user is another one. Remove it with
`sudo rm /etc/polkit-1/rules.d/50-vorbis-udisks.rules`.
