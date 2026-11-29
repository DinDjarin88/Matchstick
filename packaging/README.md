# Packaging files

- `phosphor-linux.desktop` and `phosphor-linux.svg` are installed by the wheel into
  `share/applications` and `share/icons/hicolor/scalable/apps`. With `pipx`, they land inside
  pipx's own folder; to get a launcher entry, copy them:

  ```bash
  install -Dm644 phosphor-linux.desktop ~/.local/share/applications/phosphor-linux.desktop
  install -Dm644 phosphor-linux.svg ~/.local/share/icons/hicolor/scalable/apps/phosphor-linux.svg
  ```

- The systemd units are not files here: `phosphor_linux/systemd.py` writes them with the right
  interpreter path when a schedule is switched on (`phosphor-linux schedule timer install`).
