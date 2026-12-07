# Packaging files

- `matchstick.desktop` and `matchstick.svg` are installed by the wheel into
  `share/applications` and `share/icons/hicolor/scalable/apps`. With `pipx`, they land inside
  pipx's own folder; to get a launcher entry, copy them:

  ```bash
  install -Dm644 matchstick.desktop ~/.local/share/applications/matchstick.desktop
  install -Dm644 matchstick.svg ~/.local/share/icons/hicolor/scalable/apps/matchstick.svg
  ```

- The systemd units are not files here: `matchstick/systemd.py` writes them with the right
  interpreter path when a schedule is switched on (`matchstick schedule timer install`).
