# Liene Bot Setup (macOS + Windows)

## 1) Permissions (macOS)
Grant the terminal app you will run the bot from (e.g., Terminal, iTerm, VS Code) the following:
- Accessibility
- Screen Recording

Steps:
1. Open System Settings → Privacy & Security.
2. Open Accessibility → add/enable your terminal app.
3. Open Screen Recording → add/enable your terminal app.
4. Quit and reopen the terminal app.

## 1b) Permissions (Windows)
Windows does not require explicit Accessibility permissions for PyAutoGUI, but you should:
- Disable any UAC prompts during runs (they can block automation).
- Use a standard 100% display scale if possible (template matching is sensitive to scaling).
- Keep the target app in the foreground during runs.

## 2) Recommended system settings
- Enable Focus / Do Not Disturb while printing.
- Disable sleep and display sleep during runs.

## 3) Install dependencies
From the project root:

```
pip install -r requirements.txt
```

Optional (installs the `liene` console script and enables `python -m liene_bot` without PYTHONPATH tweaks):

```
pip install -e .
```

If you see NumPy/OpenCV import errors, reinstall with the pinned NumPy:
```
pip install -r requirements.txt --upgrade --force-reinstall
```

## 4) Templates
Provide the required PNG templates under:
- `templates/main/upload.png`
- `templates/main/make_it.png`
- `templates/main/plus.png`
- `templates/main/cut.png`
- `templates/main/border_track.png`
- `templates/main/printing.png`

`border_track.png` should include the full slider track from left end to right end.
If you run with `--skip-print`, `cut.png` and `printing.png` are not required.

Optional popup templates:
- `templates/popups/*.png`

## 5) Run examples
- Single file:
  `python -m liene_bot once --file /path/to/file.png`
- Single order:
  `python -m liene_bot once --order /path/to/order_folder`
- Batch run:
  `python -m liene_bot run --root /path/to/incoming`
  (or set `default_root` in `config.yaml` and run without `--root`)
 - Dry run (skip Cut/printing):
  `python -m liene_bot run --root /path/to/incoming --skip-print`
  (or set `default_root` in `config.yaml` and run without `--root`)

Use `--config /path/to/config.yaml` to override defaults.

## Stopping the Shopify printer daemon

Start from the autoprinter folder with `python -m auto_api.order_fulfill daemon`.
Prefetch stays enabled, and partially fulfilled orders remain eligible.

- Press **Ctrl+C once in its terminal** to stop starting new orders and prefetches.
  An in-progress prefetch is allowed to finish queuing. The daemon finishes all
  queued orders, saves their progress, updates Shopify, and exits.
- Wait for **Finished queued orders; progress saved and Shopify updated. Safe to
  shut down.** before turning off the computer. Shopify completion errors are
  retried before a successful exit.
- Press **Ctrl+C a second time** for an immediate interruption. Liene may continue
  printing queued sheets, but the stopped worker will no longer track completion.
- The existing hold-Q shortcut remains an immediate stop, not a graceful drain.

This behavior applies to the `auto_api.order_fulfill daemon` command. It does not
change the separate `liene_bot` runner's emergency shortcuts below.

## Safety / emergency stop
- Keyboard kill switch: `Ctrl+Alt+Q` (Windows) or `Cmd+Shift+P` (macOS).
- Optional “press Q to stop” fail-safe: set `safety.panic_on_q: true` in `config.yaml` to stop the bot when you manually press `q` (double-tap `q` if the bot is currently typing a filename like `*_Q2.png`).
- Optional mouse fail-safe: set `safety.panic_on_mouse_move: true` in `config.yaml` to stop the bot as soon as you move/click the mouse.
- PyAutoGUI corner fail-safe: moving the mouse to a screen corner can also abort automation (recommended to keep enabled).

## Timing tweaks
- `timeouts.border_track_delay` controls how long to wait after clicking **Make It** before searching for `border_track.png`.

## Windows notes
- `app_name` in `config.yaml` should match the window title of the Liene app on Windows. If activation fails, update it to the exact title shown in the window frame.
- File dialogs on Windows use the address bar (`Ctrl+L`) to accept full file paths.
  If your dialog behaves differently, you may need to adjust the hotkey in `src/liene_bot/ui.py`.

## 6) Shopify helpers (optional)
Add Shopify settings under `shopify:` in `config.yaml`, or set env vars:
- `SHOPIFY_DOMAIN`
- `SHOPIFY_ACCESS_TOKEN`
- `SHOPIFY_API_VERSION`
- `SHOPIFY_ASSETS_NAMESPACE`
- `SHOPIFY_ASSETS_KEY`
- `SHOPIFY_PRINTED_NAMESPACE`
- `SHOPIFY_PRINTED_KEY`
- `SHOPIFY_PRINTED_AT_KEY`
- `SHOPIFY_ASSETS_NOTE_KEY` (optional note attribute key for asset URLs)
- `SHOPIFY_USE_METAFIELDS` (optional; enable progress/printed metafield updates)
- `SHOPIFY_PRINTED_TAG` (optional; tag to add when all assets are printed)
- `SHOPIFY_PRINTED_URLS_NAMESPACE` (optional; namespace for printed URLs metafield)
- `SHOPIFY_PRINTED_URLS_KEY` (optional; key for printed URLs metafield)

Config keys (if preferred over env vars):
- `shopify.assets_note_key`
- `shopify.use_metafields`
- `shopify.printed_tag`
- `shopify.printed_urls_namespace`
- `shopify.printed_urls_key`

Examples:
- List recent orders:
  `python -m liene_bot shopify list --limit 10`
- Show metafields for recent orders:
  `python -m liene_bot shopify meta --limit 10`
- Show note attributes (custom attributes) for recent orders:
  `python -m liene_bot shopify notes --limit 10`
- Show assets metafield for a single order:
  `python -m liene_bot shopify get --order 66`
- Parse asset URLs for a single order:
  `python -m liene_bot shopify assets --order 66`
- Show bot progress metafield for a single order:
  `python -m liene_bot shopify progress --order 66`
- Print order by number or GID (uses note attributes for URLs):
  `python -m liene_bot shopify print --order 66`
- Print recent untagged orders (default limit 32):
  `python -m liene_bot shopify run`
- Write fake progress + note attributes to a single order (test):
  `python -m liene_bot shopify test-print-state --order 66`



## Windows Scheduler
To run the Shopify order watcher every 5 minutes, use the scheduled task scripts:
- Install: PowerShell -NoProfile -ExecutionPolicy Bypass -File scripts/windows/install_shopify_watch.ps1
- Uninstall: PowerShell -NoProfile -ExecutionPolicy Bypass -File scripts/windows/uninstall_shopify_watch.ps1

See scripts/windows/README.md for details.

