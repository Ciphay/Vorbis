# Änderungen

## 1.0.0 (2026-11-27)

Erste Fassung von Vorbis OS: ein Konsolen-Startbildschirm für den Spielmodus von Linux-PCs (Konzept in docs/vorbis-1.0/).

- **Lebenszyklus statt Flags:** Der Start eines Spiels ist ein klares Modell (wird vorbereitet, startet, hat ein Fenster, hat gerade
  keines, wird beendet). Aus ihm folgt eine „Szene“: was die Home-Ebene zeigt und wer das Pad liest.
- **Startbild:** Das Startbild ist derselbe Bildschirm der Home-Ebene: Titel, Fortschritt und „Abbrechen“, bis das Spiel ein Fenster hat.
  Hat das Spiel danach kein Fenster mehr (Launcher schließt sich, Beenden), zeigt die Home-Ebene sich sofort.
- **Bild unter dem Spiel:** Solange ein Spiel läuft oder kurz kein Fenster hat, zeigt die Home-Ebene nur den Hintergrund des Spiels,
  ohne das Quadrat. Die Home-Ebene kommt, wenn du sie verlangst, das Spiel geschlossen wird oder endet.
- **Einstellungen über dem Spiel:** Das Kontrollzentrum öffnet Einstellungen und ihre Unterseiten im Overlay, ohne die Home-Ebene
  nach vorn zu holen. Die Tastatur öffnet sich über dem Bildschirm, den sie bedient.
- **Benachrichtigungen in eigenem Fenster:** Meldungen und Hinweiskarten haben eine eigene Ebene und ändern den Zustand des
  Overlays nicht.
- **Spielende wird erkannt:** Das eigene Fenster des Spiels und seine Prozesse (ohne Launcher) entscheiden, wann ein Spiel beendet ist.
- **Spielstände werden abgeglichen:** Solange Aurelia nach dem Beenden die Cloud-Spielstände hochlädt, steht auf der Schaltfläche, im
  Kontrollzentrum und im App-Wechsler „Spielstände werden abgeglichen …“. Ein Konflikt oder Fehler erscheint als Meldung.
- **Aurelia:** Beim Start prüft die Konsole, ob Aurelia da ist und antwortet; sonst kommt eine Meldung. Unter Einstellungen › Module
  zeigt die Seite „Aurelia installieren“, wenn es fehlt (Ziel: `~/.local/bin`), sonst „Aktualisieren“.
- **Aktualisierung über GitHub:** Die Konsole sucht die neueste Version in `Ciphay/Vorbis` (Pakete `Vorbis-X.Y.tar.gz` mit `.sha256`).
- **Abhängigkeiten installieren:** `install.sh` bietet an, fehlende Systempakete mit pacman, dnf oder apt (über `sudo`) zu installieren;
  `--install-deps` ohne Nachfrage, `--no-deps` überspringt es. Bazzite und SteamOS werden nie angefasst.
- **DLC beim Herunterladen:** Ein Spiel lädt nur die DLC, die dir gehören und eingeschaltet sind (Spieleinstellungen › DLC; auch vor der
  Installation einstellbar). Die Liste zeigt Namen und Größe; fehlt der Name im Store, kommt er aus den Daten des DLC selbst.
- **Downloads wie bei Steam:** Größe und Geschwindigkeit zeigen, was wirklich übers Netz geht (komprimiert), nicht die Größe auf der Platte.
  Der Aurelia lädt die Sprache des Kontos (nicht nur Englisch) und setzt einen unterbrochenen Download fort, ohne alle Dateien erneut zu prüfen.
- **Ton von außen bleibt in Ruhe:** In einem Fenster auf dem Desktop (`tools/run-window`) schaltet die Konsole nur noch Apps stumm, die sie
  selbst gestartet hat, nicht den Browser oder Player des Desktops. In der Spielmodus-Sitzung gilt die Regel wie bisher.
- **Wechsel zum Desktop in Vorbis OS:** Gibt es `vorbis-session-select` (die Distribution), nutzt „Zum Desktop wechseln“ es zuerst.
- **Installer für Vorbis OS:** Neue Bildschirme (`osi-*`) und ein Teil `wiring_osinstall` für den Systeminstaller der Distribution: Sprache, Netzwerk,
  Datenträger (auch neben Windows), btrfs oder ext4, Konto, Zusammenfassung, Fortschritt. Er startet nur im Installer-Modus (`COUCH_MODE=osinstall`);
  `tools/run-installer` zeigt ihn auf einem simulierten Rechner. Die Anbindung an archinstall fehlt noch.
- **Maus und Tastatur:** Home, Overlay und Installer lassen sich jetzt auch mit Maus und Tastatur bedienen (Pfeile, Enter, Esc, Tab; Mausrad, Klick, rechte Taste = Zurück).
  Die Tastatur geht als Controller-Taste an Python (`input.inject`) und wird wie eine behandelt.
- **Installer: Controller zuerst:** Der Installer beginnt mit „Controller verbinden“ (Bluetooth oder USB, sonst Maus und Tastatur) und geht von selbst weiter, sobald einer
  verbunden ist. Netzwerk und gekoppelte Controller sollen ins installierte System übernommen werden (`osinstall/carry.py`; noch nicht an archinstall angeschlossen).
- **Installer: Motor und Bildschirme:** Der Installer erzeugt die Konfiguration für `archinstall` (Partitionen für UEFI und BIOS, btrfs mit Unterlaufwerken und Snapper, GRUB mit os-prober)
  und startet einen privilegierten Helfer (`vorbis-install-run`), der auch Netzwerk und gekoppelte Controller ins neue System übernimmt. Neu: Tastatur und Zeitzone,
  Windows verkleinern, der Controller-Bildschirm mit großem Symbol und Rückweg. Sprache und Tastaturlisten ohne technische Kürzel.
- **Eingabe aus der Szene:** Wer das Pad liest (Home, Overlay, App, Maus), wird aus Szene und Overlay berechnet.
