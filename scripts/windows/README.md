# Windows Scheduler (every 2 minutes)

Install the scheduled task:
```
PowerShell -NoProfile -ExecutionPolicy Bypass -File scripts/windows/install_shopify_watch.ps1
```

Uninstall the scheduled task:
```
PowerShell -NoProfile -ExecutionPolicy Bypass -File scripts/windows/uninstall_shopify_watch.ps1
```

Notes:
- Logs are written to `logs/shopify_watch.log`, `logs/shopify_watch.out.log`, and `logs/shopify_watch.err.log`.
- The task runs the Shopify watch with the `config.yaml` in the project root.
- You can customize the interval or task name by passing parameters:
  `-IntervalMinutes 2 -TaskName AutoPrinter.ShopifyWatch`

