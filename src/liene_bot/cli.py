import argparse
import glob
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from collections import Counter

import yaml

from .logging_utils import setup_logging


def load_config(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError("Config file must contain a YAML mapping")
    return data


def resolve_config_paths(config_data: dict, base_dir: Path) -> dict:
    data = dict(config_data)
    paths = dict(data.get("paths") or {})
    templates = dict(paths.get("templates") or {})
    for key, value in templates.items():
        template_path = Path(value)
        if not template_path.is_absolute():
            template_path = base_dir / template_path
        templates[key] = str(template_path.resolve())
    paths["templates"] = templates

    popups_glob = paths.get("popups_glob")
    if popups_glob:
        glob_path = Path(popups_glob)
        if not glob_path.is_absolute():
            glob_path = base_dir / glob_path
        paths["popups_glob"] = str(glob_path)

    data["paths"] = paths
    return data


def normalize_tag_value(tag: str) -> str:
    return (tag or "").strip().casefold()


def normalize_tag_list(tags: Any) -> list[str]:
    if isinstance(tags, str):
        return [tag.strip() for tag in tags.split(",") if tag.strip()]
    if isinstance(tags, (list, tuple, set)):
        values = []
        for item in tags:
            if not item:
                continue
            values.append(str(item).strip())
        return [tag for tag in values if tag]
    return []


def normalize_fulfillment_status(value: str) -> str:
    return (
        (value or "")
        .strip()
        .replace(" ", "_")
        .replace("-", "_")
        .casefold()
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="liene")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.yaml"),
        help="Path to config YAML (default: ./config.yaml)",
    )
    parser.add_argument(
        "--max-prints",
        type=int,
        default=18,
        help="Max number of print actions per run (default: 18)",
    )
    parser.add_argument(
        "--skip-print",
        action="store_true",
        help="Skip Cut/printing steps (useful for dry-run testing)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    once_parser = subparsers.add_parser("once", help="Run once for file or order")
    once_group = once_parser.add_mutually_exclusive_group(required=True)
    once_group.add_argument("--file", type=Path, help="Path to a single file")
    once_group.add_argument("--order", type=Path, help="Path to an order folder")

    run_parser = subparsers.add_parser("run", help="Process orders from a root")
    run_parser.add_argument("--root", type=Path, help="Orders root folder")

    ui_test_parser = subparsers.add_parser(
        "ui-test", help="Test UI flow (open app, press T, click Make It, delete, close popup)"
    )
    ui_test_parser.add_argument(
        "--popup-template",
        type=Path,
        default=Path("templates/main/make_it_popup_x.png"),
        help="Path to the Make It popup template (default: templates/main/make_it_popup_x.png)",
    )
    ui_test_parser.add_argument(
        "--border-track",
        action="store_true",
        help="Open preview, find border_track, and click slider_percent on the track",
    )
    ui_test_parser.add_argument(
        "--slider-percent",
        type=float,
        default=None,
        help="Override config slider_percent for the border-track click test",
    )

    shopify_parser = subparsers.add_parser("shopify", help="Shopify API utilities")
    shopify_sub = shopify_parser.add_subparsers(dest="shopify_command", required=True)

    shopify_list = shopify_sub.add_parser("list", help="List recent orders")
    shopify_list.add_argument("--limit", type=int, default=10, help="Number of orders to list")

    shopify_meta = shopify_sub.add_parser("meta", help="Show metafields for recent orders")
    shopify_meta.add_argument("--limit", type=int, default=10, help="Number of orders to fetch")
    shopify_meta.add_argument(
        "--metafields-limit",
        type=int,
        default=20,
        help="Number of metafields to fetch per order",
    )

    shopify_notes = shopify_sub.add_parser(
        "notes", help="Show note attributes (custom attributes) for recent orders"
    )
    shopify_notes.add_argument(
        "--limit", type=int, default=10, help="Number of orders to fetch"
    )

    shopify_run = shopify_sub.add_parser(
        "run", help="Print recent untagged Shopify orders"
    )
    shopify_run.add_argument(
        "--limit", type=int, default=100, help="Number of orders to scan (default: 100)"
    )
    shopify_run.add_argument(
        "--mark-printed",
        action="store_true",
        default=True,
        help="Mark order printed after success (default: true)",
    )
    shopify_run.add_argument(
        "--no-mark-printed",
        dest="mark_printed",
        action="store_false",
        help="Do not update printed metafield/tag",
    )
    shopify_run.add_argument(
        "--use-metafields",
        action="store_true",
        help="Enable progress/printed metafield updates (default: off)",
    )
    shopify_run.add_argument(
        "--require-tag",
        action="append",
        default=[],
        help="Only process orders containing this tag (repeatable)",
    )
    shopify_run.add_argument(
        "--exclude-tag",
        action="append",
        default=[],
        help="Skip orders containing this tag (repeatable)",
    )
    shopify_run.add_argument(
        "--fulfillment-status",
        help="Only process orders with this fulfillment status (e.g. unfulfilled)",
    )
    shopify_run.add_argument(
        "--legacy",
        action="store_true",
        help="Legacy mode (skip background add, set border percent to 0.73)",
    )

    shopify_watch = shopify_sub.add_parser(
        "watch", help="Poll for new orders in a loop; stop on manual mouse move or keypress"
    )
    shopify_watch.add_argument(
        "--interval", type=int, default=120, help="Seconds between polls (default: 120)"
    )
    shopify_watch.add_argument(
        "--limit", type=int, default=100, help="Number of orders to scan per poll (default: 100)"
    )
    shopify_watch.add_argument(
        "--use-metafields",
        action="store_true",
        help="Enable progress/printed metafield updates",
    )
    shopify_watch.add_argument(
        "--require-tag",
        action="append",
        default=[],
        help="Only process orders containing this tag (repeatable)",
    )
    shopify_watch.add_argument(
        "--exclude-tag",
        action="append",
        default=[],
        help="Skip orders containing this tag (repeatable)",
    )
    shopify_watch.add_argument(
        "--legacy",
        action="store_true",
        help="Legacy mode (skip background add, set border percent to 0.73)",
    )

    shopify_test = shopify_sub.add_parser(
        "test-print-state",
        help="Write fake progress + note attributes for a single order",
    )
    shopify_test.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )

    shopify_get = shopify_sub.add_parser(
        "get", help="Get a single order and its assets metafield"
    )
    shopify_get.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )

    shopify_assets = shopify_sub.add_parser(
        "assets", help="Parse and show asset URLs for an order"
    )
    shopify_assets.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )

    shopify_progress = shopify_sub.add_parser(
        "progress", help="Show bot progress metafield for an order"
    )
    shopify_progress.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )

    shopify_pending = shopify_sub.add_parser(
        "pending", help="Show pending (unprinted) assets for an order"
    )
    shopify_pending.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )

    shopify_pending_range = shopify_sub.add_parser(
        "pending-range", help="Show pending assets for a range of orders"
    )
    shopify_pending_range.add_argument(
        "--from",
        dest="order_from",
        required=True,
        type=int,
        help="Start order number (inclusive)",
    )
    shopify_pending_range.add_argument(
        "--to",
        dest="order_to",
        required=True,
        type=int,
        help="End order number (inclusive)",
    )
    shopify_pending_range.add_argument(
        "--limit",
        type=int,
        default=200,
        help="Number of recent orders to scan (default: 200)",
    )

    shopify_print = shopify_sub.add_parser("print", help="Print a Shopify order by number or id")
    shopify_print.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )
    shopify_print.add_argument(
        "--force",
        action="store_true",
        help="Force print even if tagged/fulfilled (skips tag/status checks)",
    )
    shopify_print.add_argument(
        "--force-progress",
        action="store_true",
        help="Force reprint by ignoring stored progress/metafields",
    )
    shopify_print.add_argument(
        "--assets-namespace",
        help="Override assets metafield namespace",
    )
    shopify_print.add_argument(
        "--assets-key",
        help="Override assets metafield key",
    )
    shopify_print.add_argument(
        "--assets-note-key",
        help="Use this note attribute key for asset URLs",
    )
    shopify_print.add_argument(
        "--progress-namespace",
        help="Override progress metafield namespace",
    )
    shopify_print.add_argument(
        "--progress-key",
        help="Override progress metafield key",
    )
    shopify_print.add_argument(
        "--use-metafields",
        action="store_true",
        help="Enable progress/printed metafield updates (default: off)",
    )
    shopify_print.add_argument(
        "--asset-limit",
        type=int,
        default=0,
        help="Only process the first N assets (0 = all)",
    )
    shopify_print.add_argument(
        "--mark-printed",
        action="store_true",
        default=True,
        help="Mark order printed after success (default: true)",
    )
    shopify_print.add_argument(
        "--no-mark-printed",
        dest="mark_printed",
        action="store_false",
        help="Do not update printed metafield",
    )
    shopify_print.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would print without running the bot or updating Shopify",
    )
    shopify_print.add_argument(
        "--legacy",
        action="store_true",
        help="Legacy mode (skip background add, set border percent to 0.73)",
    )
    shopify_print.add_argument(
        "--filter",
        action="append",
        default=[],
        dest="asset_filter",
        metavar="SUBSTRING",
        help="Only print assets whose URL contains SUBSTRING (repeatable; OR logic)",
    )

    shopify_print_range = shopify_sub.add_parser(
        "print-range", help="Print a range of Shopify orders by number"
    )
    shopify_print_range.add_argument(
        "--from",
        dest="order_from",
        required=True,
        type=int,
        help="Start order number (inclusive)",
    )
    shopify_print_range.add_argument(
        "--to",
        dest="order_to",
        required=True,
        type=int,
        help="End order number (inclusive)",
    )
    shopify_print_range.add_argument(
        "--limit",
        type=int,
        default=200,
        help="Number of recent orders to scan (default: 200)",
    )
    shopify_print_range.add_argument(
        "--force",
        action="store_true",
        help="Force print even if tagged/fulfilled (skips tag/status checks)",
    )
    shopify_print_range.add_argument(
        "--use-metafields",
        action="store_true",
        help="Enable progress/printed metafield updates (default: off)",
    )
    shopify_print_range.add_argument(
        "--asset-limit",
        type=int,
        default=0,
        help="Only process the first N assets per order (0 = all)",
    )
    shopify_print_range.add_argument(
        "--mark-printed",
        action="store_true",
        default=True,
        help="Mark order printed after success (default: true)",
    )
    shopify_print_range.add_argument(
        "--no-mark-printed",
        dest="mark_printed",
        action="store_false",
        help="Do not update printed metafield",
    )
    shopify_print_range.add_argument(
        "--legacy",
        action="store_true",
        help="Legacy mode (skip background add, set border percent to 0.73)",
    )

    shopify_repair = shopify_sub.add_parser(
        "repair",
        help="Reprint only missing sheets for an order (ignores printed tags/status)",
    )
    shopify_repair.add_argument(
        "--order",
        required=True,
        help="Order number, name (e.g. #1001), or Order GID",
    )

    shopify_repair_range = shopify_sub.add_parser(
        "repair-range",
        help="Reprint missing sheets for a range of orders after confirmation",
    )
    shopify_repair_range.add_argument(
        "--from",
        dest="order_from",
        required=True,
        type=int,
        help="Start order number (inclusive)",
    )
    shopify_repair_range.add_argument(
        "--to",
        dest="order_to",
        required=True,
        type=int,
        help="End order number (inclusive)",
    )
    shopify_repair_range.add_argument(
        "--limit",
        type=int,
        default=200,
        help="Number of recent orders to scan (default: 200)",
    )

    return parser.parse_args()


def build_popup_list(popups_glob: str) -> list[str]:
    return [str(p) for p in glob.glob(popups_glob, recursive=True)]


def validate_templates(config, logger) -> None:
    required = [
        "upload",
        "make_it",
        "border_track",
        "correct_border_track_value",
        "height",
        "x_pos",
        "y_pos",
    ]
    if not config.skip_print:
        required.extend(["cut", "back"])
    missing = [key for key in required if key not in config.paths.templates]
    if missing:
        raise ValueError(f"Missing template paths for: {', '.join(missing)}")
    for key in required:
        path = Path(config.paths.templates[key])
        if not path.exists():
            logger.warning(f"Template path does not exist: {path}")


def main() -> None:
    args = parse_args()
    if os.getenv("LIENE_DEBUG_VISION"):
        print("[DEBUG] LIENE_DEBUG_VISION is ON — debug mode active", flush=True)
    if args.max_prints < 1:
        raise SystemExit("--max-prints must be at least 1")

    config_data = load_config(args.config)
    config_data = resolve_config_paths(config_data, args.config.parent)
    # Delay heavy imports until after argparse handles --help.
    from .runner import (
        build_config,
        cleanup_liene_app_logs,
        run_root,
        run_single_file,
        run_single_order,
        resolve_template_path,
        safe_sleep,
    )

    config = build_config(config_data)
    if args.skip_print:
        config.skip_print = True

    logger = setup_logging(config.logging.log_dir, config.logging.retention_days)

    # Keep the Liene app's own (huge, keystroke-spam) log folder bounded.
    cleanup_liene_app_logs(
        config.app_storage.app_log_dir,
        config.app_storage.app_log_keep_files,
        logger,
    )

    # Optionally snapshot the Liene print queue + job files to the Desktop so we
    # can study the format and work toward injecting print jobs directly.
    if config.capture_printqueue.enabled:
        import atexit
        from .printqueue_probe import PrintQueueProbe

        _probe = PrintQueueProbe(
            config.capture_printqueue.watch_dirs,
            config.capture_printqueue.dest,
            logger,
            config.capture_printqueue.poll_seconds,
            config.capture_printqueue.jobs_db,
        )
        _probe.start()
        atexit.register(_probe.stop)
    if args.command == "shopify" and args.shopify_command in {
        "list",
        "meta",
        "notes",
        "get",
        "assets",
        "progress",
        "test-print-state",
        "pending",
        "pending-range",
    }:
        from .shopify import (
            AssetProgress,
            ShopifyClient,
            build_order_query,
            load_shopify_config,
            normalize_note_attributes,
            parse_assets_note_attributes,
            parse_assets_metafield,
            parse_printed_urls_value,
            parse_progress_value,
            progress_payload,
            require_shopify_config,
            compute_pending_assets,
        )

        try:
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)

            if args.shopify_command == "list":
                orders = client.list_orders(args.limit)
                for order in orders:
                    print(f"{order['name']}\t{order['id']}\t{order['createdAt']}")
                return

            if args.shopify_command == "meta":
                orders = client.list_orders_with_metafields(args.limit, args.metafields_limit)
                for order in orders:
                    print(f"{order['name']}\t{order['id']}\t{order['createdAt']}")
                    edges = order.get("metafields", {}).get("edges", [])
                    for edge in edges:
                        node = edge["node"]
                        print(
                            f"  {node['namespace']}.{node['key']} [{node['type']}] = {node['value']}"
                        )
                return

            if args.shopify_command == "notes":
                orders = client.list_orders_with_note_attributes(args.limit)
                for order in orders:
                    print(f"{order['name']}\t{order['id']}\t{order['createdAt']}")
                    attributes = normalize_note_attributes(order.get("customAttributes"))
                    if not attributes:
                        print("  (no note attributes)")
                        continue
                    for key, value in attributes.items():
                        print(f"  {key} = {value}")
                return

            if args.shopify_command == "test-print-state":
                if args.order.startswith("gid://"):
                    order = client.get_order_by_id_with_notes(args.order)
                else:
                    query_string = build_order_query(args.order)
                    order = client.get_order_by_query_with_notes(query_string)
                if not order:
                    raise SystemExit(f"Order not found: {args.order}")

                shopify_config = load_shopify_config(config_data)
                progress_namespace = shopify_config.progress_namespace
                progress_key = shopify_config.progress_key
                printed_tag = shopify_config.printed_tag
                printed_urls_namespace = shopify_config.printed_urls_namespace
                printed_urls_key = shopify_config.printed_urls_key

                test_urls = [
                    "https://example.com/liene_test_a.png",
                    "https://example.com/liene_test_b.png",
                ]
                now_iso = datetime.utcnow().replace(tzinfo=None).isoformat() + "Z"
                assets = [
                    AssetProgress(
                        url=test_urls[0],
                        quantity=1,
                        printed=1,
                        status="printed",
                        error=None,
                        last_attempt_at=now_iso,
                    ),
                    AssetProgress(
                        url=test_urls[1],
                        quantity=2,
                        printed=0,
                        status="pending",
                        error=None,
                        last_attempt_at=now_iso,
                    ),
                ]
                progress_body = progress_payload(
                    assets,
                    "in_progress",
                    now_iso,
                    now_iso,
                )
                client.set_progress(order["id"], progress_namespace, progress_key, progress_body)
                client.set_printed_urls(
                    order["id"], printed_urls_namespace, printed_urls_key, test_urls
                )

                attributes = normalize_note_attributes(order.get("customAttributes"))
                attributes["liene_printed_urls_test"] = json.dumps(test_urls)
                client.update_order_custom_attributes(order["id"], attributes)

                if printed_tag:
                    client.add_order_tag(order["id"], printed_tag)

                # Read back and print
                progress_node = client.get_order_metafield(
                    order["id"], progress_namespace, progress_key
                )
                progress_meta = None if not progress_node else progress_node.get("metafield")
                parsed = parse_progress_value(progress_meta.get("value") if progress_meta else None)
                printed_urls_node = client.get_order_metafield(
                    order["id"], printed_urls_namespace, printed_urls_key
                )
                printed_urls_meta = (
                    None if not printed_urls_node else printed_urls_node.get("metafield")
                )
                printed_urls = parse_printed_urls_value(
                    printed_urls_meta.get("value") if printed_urls_meta else None
                )
                print(f"{order['name']}\t{order['id']}\t{order['createdAt']}")
                print(f"tagged: {printed_tag}")
                print("written custom attribute: liene_printed_urls_test")
                print(f"written test urls: {', '.join(test_urls)}")
                print(f"printed_urls metafield: {', '.join(printed_urls)}")
                if parsed:
                    print(f"progress status: {parsed.status}")
                    for asset in parsed.assets:
                        print(
                            f"- {asset.url} printed={asset.printed}/{asset.quantity} status={asset.status}"
                        )
                return

            namespace = shopify_config.assets_namespace
            key = shopify_config.assets_key
            if args.shopify_command in {"assets", "get"}:
                if args.order.startswith("gid://"):
                    order = client.get_order_by_id(args.order, namespace, key)
                else:
                    query_string = build_order_query(args.order)
                    order = client.get_order_by_query(query_string, namespace, key)
                if not order:
                    raise SystemExit(f"Order not found: {args.order}")
                print(f"{order['name']}\t{order['id']}\t{order['createdAt']}")
                metafield = order.get("metafield")
                if not metafield:
                    print(f"No metafield {namespace}.{key} found.")
                    return
                print(
                    f"{namespace}.{key} [{metafield.get('type')}] = {metafield.get('value')}"
                )
                if args.shopify_command == "assets":
                    assets = parse_assets_metafield(metafield)
                    for asset in assets:
                        print(f"- {asset.url} (qty={asset.quantity})")
                return

            if args.shopify_command == "progress":
                progress_namespace = shopify_config.progress_namespace
                progress_key = shopify_config.progress_key
                if args.order.startswith("gid://"):
                    order = client.get_order_metafield(
                        args.order, progress_namespace, progress_key
                    )
                else:
                    query_string = build_order_query(args.order)
                    order = client.get_order_by_query(query_string, progress_namespace, progress_key)
                if not order:
                    raise SystemExit(f"Order not found: {args.order}")
                print(f"{order['name']}\t{order['id']}\t{order['createdAt']}")
                metafield = order.get("metafield")
                if not metafield:
                    print(f"No metafield {progress_namespace}.{progress_key} found.")
                    return
                print(
                    f"{progress_namespace}.{progress_key} [{metafield.get('type')}] = {metafield.get('value')}"
                )
                parsed = parse_progress_value(metafield.get("value"))
                if parsed:
                    print(f"status: {parsed.status}")
                    for asset in parsed.assets:
                        print(
                            f"- {asset.url} printed={asset.printed}/{asset.quantity} status={asset.status}"
                        )
                return

            if args.shopify_command == "pending":
                printed_urls_namespace = shopify_config.printed_urls_namespace
                printed_urls_key = shopify_config.printed_urls_key

                if args.order.startswith("gid://"):
                    order = client.get_order_by_id_with_notes(args.order)
                else:
                    query_string = build_order_query(args.order)
                    order = client.get_order_by_query_with_notes(query_string)
                if not order:
                    raise SystemExit(f"Order not found: {args.order}")

                assets, used_key = parse_assets_note_attributes(
                    order.get("customAttributes"),
                    shopify_config.assets_note_key or None,
                )
                if not assets:
                    attributes = normalize_note_attributes(order.get("customAttributes"))
                    available = ", ".join(attributes.keys()) if attributes else "none"
                    if args.order.startswith("gid://"):
                        legacy_order = client.get_order_by_id(
                            order["id"],
                            shopify_config.assets_namespace,
                            shopify_config.assets_key,
                        )
                    else:
                        legacy_order = client.get_order_by_query(
                            build_order_query(order["name"]),
                            shopify_config.assets_namespace,
                            shopify_config.assets_key,
                        )
                    if legacy_order:
                        assets = parse_assets_metafield(legacy_order.get("metafield"))
                    if not assets:
                        raise SystemExit(
                            f"No assets found for {order['name']} (available: {available})"
                        )

                progress_node = client.get_order_metafield(
                    order["id"], progress_namespace, progress_key
                )
                progress_meta = None if not progress_node else progress_node.get("metafield")
                progress = parse_progress_value(
                    progress_meta.get("value") if progress_meta else None
                )

                printed_urls_node = client.get_order_metafield(
                    order["id"], printed_urls_namespace, printed_urls_key
                )
                printed_urls_meta = (
                    None if not printed_urls_node else printed_urls_node.get("metafield")
                )
                printed_urls = parse_printed_urls_value(
                    printed_urls_meta.get("value") if printed_urls_meta else None
                )

                pending = compute_pending_assets(assets, progress, printed_urls)
                print(f"{order['name']} pending assets: {len(pending)}")
                for asset in pending:
                    print(
                        f"- {asset.url} printed={asset.printed}/{asset.quantity} status={asset.status}"
                    )
                return

            if args.shopify_command == "pending-range":
                order_from = int(args.order_from)
                order_to = int(args.order_to)
                if order_from > order_to:
                    raise SystemExit("--from must be <= --to")

                progress_namespace = shopify_config.progress_namespace
                progress_key = shopify_config.progress_key
                printed_urls_namespace = shopify_config.printed_urls_namespace
                printed_urls_key = shopify_config.printed_urls_key

                orders = client.list_orders_with_note_attributes(args.limit)
                matched = 0
                for order in orders:
                    name = str(order.get("name") or "").lstrip("#")
                    if not name.isdigit():
                        continue
                    number = int(name)
                    if number < order_from or number > order_to:
                        continue

                    matched += 1
                    assets, _ = parse_assets_note_attributes(
                        order.get("customAttributes"),
                        shopify_config.assets_note_key or None,
                    )
                    if not assets:
                        legacy_order = client.get_order_by_id(
                            order["id"],
                            shopify_config.assets_namespace,
                            shopify_config.assets_key,
                        )
                        if legacy_order:
                            assets = parse_assets_metafield(legacy_order.get("metafield"))
                    if not assets:
                        print(f"{order['name']} pending assets: 0 (no assets)")
                        continue

                    printed_urls_node = client.get_order_metafield(
                        order["id"], printed_urls_namespace, printed_urls_key
                    )
                    printed_urls_meta = (
                        None
                        if not printed_urls_node
                        else printed_urls_node.get("metafield")
                    )
                    printed_urls = parse_printed_urls_value(
                        printed_urls_meta.get("value") if printed_urls_meta else None
                    )
                    printed_set = {url for url in printed_urls if url}

                    generated_counts = Counter()
                    for asset in assets:
                        if not asset.url:
                            continue
                        qty = int(asset.quantity) if asset.quantity else 1
                        generated_counts[asset.url] += max(1, qty)
                    printed_counts = Counter([url for url in printed_urls if url])

                    pending_items = []
                    pending_total = 0
                    for url, gen_count in generated_counts.items():
                        printed_count = (
                            gen_count if url in printed_set else printed_counts.get(url, 0)
                        )
                        remaining = gen_count - printed_count
                        if remaining > 0:
                            pending_items.append((url, remaining, gen_count, printed_count))
                            pending_total += remaining

                    print(
                        f"{order['name']} pending assets: {pending_total} "
                        f"({len(pending_items)} distinct)"
                    )
                    print("  generated_urls:")
                    for url, count in generated_counts.items():
                        print(f"  - {url} x{count}")
                    print("  printed_urls:")
                    for url, count in printed_counts.items():
                        print(f"  - {url} x{count}")

                    for url, remaining, gen_count, printed_count in pending_items:
                        trimmed = ""
                        token = ""
                        if url:
                            try:
                                path = urlparse(url).path.strip("/")
                                if path.startswith(f"{number}/"):
                                    trimmed = path.split("/", 1)[1]
                                else:
                                    trimmed = path.split("/", 1)[-1]
                                token = trimmed.split("_", 1)[0]
                            except Exception:
                                token = ""
                        label = token if token else trimmed if trimmed else url
                        print(
                            f"- {label} remaining={remaining} (generated={gen_count}, printed={printed_count})"
                        )

                if matched == 0:
                    print("No orders found in that range within the scanned limit.")
                return

        except Exception as exc:
            from .shopify import ShopifyError as _ShopifyError

            if isinstance(exc, _ShopifyError):
                logger.exception(f"Shopify error: {exc}")
            else:
                logger.exception(f"Command failed: {exc}")
            sys.exit(1)

    # Printing commands (local or Shopify print).
    from .safety import SafetyConfig, SafetyError, StopRequested, save_screenshot, SafetyMonitor
    from .ui import configure_pyautogui, press_key
    from . import ui
    from .vision import find_template_on_screen, bbox_center
    from .shopify import (
        ShopifyClient,
        build_order_query,
        load_shopify_config,
        plan_payload,
        progress_payload,
        reconcile_progress_assets,
        compute_overall_status,
        normalize_note_attributes,
        parse_assets_note_attributes,
        parse_assets_metafield,
        parse_plan_value,
        AssetProgress,
        PrintProgress,
        build_printed_urls,
        parse_printed_urls_value,
        parse_progress_value,
        print_assets_with_bot,
        require_shopify_config,
    )

    try:
        configure_pyautogui(config.click_pause)
        validate_templates(config, logger)

        safety = SafetyMonitor(
            SafetyConfig(
                popup_templates=(
                    build_popup_list(config.paths.popups_glob)
                ),
                popup_threshold=config.popup_threshold,
                panic_on_mouse_move=getattr(config, "safety", None).panic_on_mouse_move
                if getattr(config, "safety", None)
                else False,
                mouse_min_pixels=getattr(config, "safety", None).mouse_min_pixels
                if getattr(config, "safety", None)
                else 8,
                mouse_grace_seconds=getattr(config, "safety", None).mouse_grace_seconds
                if getattr(config, "safety", None)
                else 0.45,
                panic_on_q=getattr(config, "safety", None).panic_on_q
                if getattr(config, "safety", None)
                else False,
                keyboard_grace_seconds=getattr(config, "safety", None).keyboard_grace_seconds
                if getattr(config, "safety", None)
                else 0.25,
                remove_watch_task_on_panic=getattr(config, "safety", None).remove_watch_task_on_panic
                if getattr(config, "safety", None)
                else False,
            ),
            logger,
        )
        safety.start_kill_switch()
        safety.start_mouse_failsafe()
        ui.set_safety_monitor(safety)

        if args.command == "ui-test":
            popup_template = args.popup_template
            if not popup_template.is_absolute():
                popup_template = args.config.parent / popup_template
            popup_template = popup_template.resolve()
            if not popup_template.exists():
                raise SystemExit(f"Popup template not found: {popup_template}")

            logger.info("Starting UI test flow")
            ui.activate_app(config.app_name, config.app_activate_delay, config.app_path)
            safe_sleep(config.action_delay, safety)
            press_key("t")
            safe_sleep(config.action_delay, safety)
            if args.border_track:
                border_path = resolve_template_path(config.paths.templates["border_track"])
                match = find_template_on_screen(border_path, config.template_threshold)
                if not match:
                    raise SystemExit(f"Border track template not found: {border_path}")
                left, top, width, height = match.bbox
                slider_percent = (
                    args.slider_percent
                    if args.slider_percent is not None
                    else config.slider_percent
                )
                click_x = int(left + slider_percent * width)
                click_y = int(top + height / 2)
                logger.info(
                    f"Border track found {match.bbox}; clicking {slider_percent:.3f} => ({click_x},{click_y})"
                )
                ui.click_point((click_x, click_y))
                safe_sleep(config.action_delay, safety)
                correct_path = resolve_template_path(
                    config.paths.templates["correct_border_track_value"]
                )
                correct_threshold = min(config.template_threshold + 0.05, 0.99)
                logger.info(
                    f"Checking correct border value with threshold={correct_threshold:.2f}"
                )
                if find_template_on_screen(correct_path, correct_threshold):
                    logger.info(
                        "UI border-track test passed: correct border value detected"
                    )
                    return
                raise SystemExit(
                    f"Correct border value template not found after click: {correct_path}"
                )
            make_it_path = resolve_template_path(config.paths.templates["make_it"])
            match = find_template_on_screen(make_it_path, config.template_threshold)
            if not match:
                raise SystemExit(f"Make It template not found: {make_it_path}")
            ui.click_point(bbox_center(match.bbox))
            safe_sleep(config.action_delay, safety)
            press_key("delete")
            safe_sleep(config.action_delay, safety)
            popup_match = find_template_on_screen(
                str(popup_template), config.template_threshold
            )
            if not popup_match:
                raise SystemExit(f"Popup template not found on screen: {popup_template}")
            left, top, width, height = popup_match.bbox
            click_x = max(left + 1, left + width - 2)
            click_y = int(top + height / 2)
            ui.click_point((click_x, click_y))
            logger.info("UI test flow completed")
            return

        def handle_shopify_print(
            order: dict,
            assets: list,
            *,
            asset_limit: int,
            mark_printed: bool,
            use_metafields: bool,
            shopify_config,
            progress_namespace: str,
            progress_key: str,
            plan_namespace: str,
            plan_key: str,
            printed_urls_namespace: str,
            printed_urls_key: str,
            max_prints: int,
            background_enabled: bool = True,
            dry_run: bool = False,
            force_progress: bool = False,
        ) -> int:
            if asset_limit:
                if asset_limit < 1:
                    raise SystemExit("--asset-limit must be at least 1")
                assets[:] = assets[:asset_limit]

            logger.set_context(order=order["name"])
            now_iso = datetime.utcnow().replace(tzinfo=None).isoformat() + "Z"

            if use_metafields and not force_progress:
                plan_node = client.get_order_metafield(
                    order["id"], plan_namespace, plan_key
                )
                plan_meta = None if not plan_node else plan_node.get("metafield")
                plan_assets = []
                if plan_meta:
                    plan_assets = parse_plan_value(plan_meta.get("value"))
                if not plan_assets and assets:
                    plan_assets = assets
                    client.set_plan(
                        order["id"], plan_namespace, plan_key, plan_payload(assets, now_iso)
                    )
                if plan_assets:
                    assets = plan_assets

            if not assets:
                raise SystemExit(f"No assets found for {order['name']}")

            existing_progress = None
            progress_body = None
            latest_assets = {"value": []}
            update_progress = None
            final_status = None
            printed_urls_set = set()

            if use_metafields:
                if not force_progress:
                    progress_node = client.get_order_metafield(
                        order["id"], progress_namespace, progress_key
                    )
                    progress_meta = (
                        None if not progress_node else progress_node.get("metafield")
                    )
                    existing_progress = parse_progress_value(
                        progress_meta.get("value") if progress_meta else None
                    )
                    if existing_progress and not existing_progress.assets:
                        existing_progress = None

                    printed_urls_node = client.get_order_metafield(
                        order["id"], printed_urls_namespace, printed_urls_key
                    )
                    printed_urls_meta = (
                        None if not printed_urls_node else printed_urls_node.get("metafield")
                    )
                    printed_urls_list = []
                    if printed_urls_meta:
                        printed_urls_list = parse_printed_urls_value(
                            printed_urls_meta.get("value")
                        )
                    printed_url_set = {url for url in printed_urls_list if url}
                    printed_counts = Counter([url for url in printed_urls_list if url])
                    if not existing_progress and printed_counts:
                        existing_assets = []
                        for asset in assets:
                            if not asset.url:
                                continue
                            qty = int(asset.quantity) if asset.quantity else 1
                            printed = (
                                qty
                                if asset.url in printed_url_set
                                else min(printed_counts.get(asset.url, 0), qty)
                            )
                            status = "printed" if printed >= qty else "pending"
                            existing_assets.append(
                                AssetProgress(
                                    url=asset.url,
                                    quantity=qty,
                                    printed=printed,
                                    status=status,
                                    error=None,
                                    last_attempt_at=None,
                                )
                            )
                        existing_progress = PrintProgress(
                            status="in_progress",
                            assets=existing_assets,
                            started_at=None,
                            updated_at=None,
                        )
                merged_assets = reconcile_progress_assets(assets, existing_progress)
                if dry_run:
                    planned = sum(
                        max(0, asset.quantity - asset.printed) for asset in merged_assets
                    )
                    if max_prints > 0:
                        planned = min(planned, max_prints)
                    logger.info(
                        f"Dry run: would print {planned} item(s) for {order['name']}"
                    )
                    return planned

                progress_status = compute_overall_status(merged_assets, running=True)
                progress_body = progress_payload(
                    merged_assets,
                    progress_status,
                    existing_progress.started_at if existing_progress else now_iso,
                    now_iso,
                )
                client.set_progress(order["id"], progress_namespace, progress_key, progress_body)
                client.set_printed_urls(
                    order["id"],
                    printed_urls_namespace,
                    printed_urls_key,
                    build_printed_urls(merged_assets),
                )
                latest_assets["value"] = merged_assets

                def update_progress(asset_progress_list, updated_at):
                    latest_assets["value"] = asset_progress_list
                    status = compute_overall_status(asset_progress_list, running=True)
                    body = progress_payload(
                        asset_progress_list,
                        status,
                        progress_body.get("started_at"),
                        updated_at,
                    )
                    client.set_progress(order["id"], progress_namespace, progress_key, body)
                    client.set_printed_urls(
                        order["id"],
                        printed_urls_namespace,
                        printed_urls_key,
                        build_printed_urls(asset_progress_list),
                    )

            try:
                prints_done = print_assets_with_bot(
                    assets,
                    config,
                    safety,
                    logger,
                    args.max_prints,
                    progress=(
                        None if force_progress else parse_progress_value(progress_body)
                    )
                    if progress_body
                    else None,
                    progress_callback=update_progress,
                    background_enabled=background_enabled,
                )
            except Exception:
                if use_metafields:
                    final_status = compute_overall_status(
                        latest_assets["value"], running=False
                    )
                    final_updated_at = (
                        datetime.utcnow().replace(tzinfo=None).isoformat() + "Z"
                    )
                    final_body = progress_payload(
                        latest_assets["value"],
                        final_status,
                        progress_body.get("started_at"),
                        final_updated_at,
                    )
                    client.set_progress(
                        order["id"], progress_namespace, progress_key, final_body
                    )
                    client.set_printed_urls(
                        order["id"],
                        printed_urls_namespace,
                        printed_urls_key,
                        build_printed_urls(latest_assets["value"]),
                    )
                raise

            if use_metafields:
                final_status = compute_overall_status(latest_assets["value"], running=False)
                final_updated_at = datetime.utcnow().replace(tzinfo=None).isoformat() + "Z"
                final_body = progress_payload(
                    latest_assets["value"],
                    final_status,
                    progress_body.get("started_at"),
                    final_updated_at,
                )
                client.set_progress(order["id"], progress_namespace, progress_key, final_body)
                client.set_printed_urls(
                    order["id"],
                    printed_urls_namespace,
                    printed_urls_key,
                    build_printed_urls(latest_assets["value"]),
                )

            if (
                mark_printed
                and not config.skip_print
                and use_metafields
                and (final_status is None or final_status == "completed")
            ):
                printed_at_key = shopify_config.printed_at_key or None
                client.mark_order_printed(order["id"], printed_at_key)
                if shopify_config.printed_tag:
                    client.add_order_tag(order["id"], shopify_config.printed_tag)

            return prints_done

        if args.command == "shopify" and args.shopify_command == "run":
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)
            from .runner import clear_start_back_later, maybe_clear_stuck_print_page
            from . import ui

            legacy_mode = bool(getattr(args, "legacy", False))
            if legacy_mode:
                config.slider_percent = 0.73

            shopify_raw = config_data.get("shopify") or {}
            note_key = shopify_config.assets_note_key
            progress_namespace = shopify_config.progress_namespace
            progress_key = shopify_config.progress_key
            plan_namespace = shopify_config.plan_namespace
            plan_key = shopify_config.plan_key
            printed_urls_namespace = shopify_config.printed_urls_namespace
            printed_urls_key = shopify_config.printed_urls_key
            use_metafields = args.use_metafields or shopify_config.use_metafields
            printed_tag = (shopify_config.printed_tag or "").strip()

            config_required_tags = normalize_tag_list(shopify_raw.get("required_tags"))
            required_tags = [tag.strip() for tag in (args.require_tag or []) if tag.strip()]
            if config_required_tags:
                required_tags = config_required_tags + required_tags
            excluded_tags = [tag.strip() for tag in (args.exclude_tag or []) if tag.strip()]
            if printed_tag:
                excluded_tags.append(printed_tag)
            required_tag_set = {normalize_tag_value(tag) for tag in required_tags}
            excluded_tag_set = {normalize_tag_value(tag) for tag in excluded_tags}
            required_status = (
                normalize_fulfillment_status(args.fulfillment_status)
                if args.fulfillment_status
                else ""
            )

            # Always bring the app to the front and clear popups, even if nothing to print.
            ui.activate_app(config.app_name, config.app_activate_delay, config.app_path)
            clear_start_back_later(config, safety, logger)
            maybe_clear_stuck_print_page(config, safety, logger)

            orders = client.list_orders_with_note_attributes(args.limit)
            # Print oldest-first for more predictable resume behavior.
            orders.sort(key=lambda order: str(order.get("createdAt") or ""))
            silent_logs = (os.getenv("LIENE_SILENT_LOGS", "").strip() == "1")
            if not silent_logs:
                preview_count = min(10, len(orders))
                if preview_count:
                    logger.info(f"Recent {preview_count} orders (name -> tags):")
                    for order in orders[:preview_count]:
                        tags_preview = normalize_tag_list(order.get("tags"))
                        logger.info(
                            f"{order.get('name')} -> {', '.join(tags_preview) or '<none>'}"
                        )
            skipped_missing_tags = 0
            skipped_excluded_tags = 0
            skipped_status = 0
            skipped_no_assets = 0
            printable: list[tuple[dict, list]] = []
            for order in orders:
                tags = normalize_tag_list(order.get("tags"))
                tag_set = {normalize_tag_value(tag) for tag in tags}
                if required_tag_set and not required_tag_set.issubset(tag_set):
                    skipped_missing_tags += 1
                    continue
                if excluded_tag_set and tag_set.intersection(excluded_tag_set):
                    skipped_excluded_tags += 1
                    continue
                if required_status:
                    status_value = normalize_fulfillment_status(
                        order.get("displayFulfillmentStatus")
                    )
                    if status_value != required_status:
                        skipped_status += 1
                        continue
                assets, _ = parse_assets_note_attributes(
                    order.get("customAttributes"),
                    note_key or None,
                )
                if not assets and use_metafields:
                    plan_node = client.get_order_metafield(
                        order["id"], plan_namespace, plan_key
                    )
                    plan_meta = None if not plan_node else plan_node.get("metafield")
                    if plan_meta:
                        assets = parse_plan_value(plan_meta.get("value"))
                if not assets:
                    skipped_no_assets += 1
                    continue
                printable.append((order, assets))

            # If we have work to do, disable the scheduled task while we run so the
            # "stopwatch" won't trigger more instances mid-run.
            disabled_watch = False
            if printable:
                try:
                    safety.disable_watch_task()
                    disabled_watch = True
                except Exception:
                    disabled_watch = False

            try:
                for order, assets in printable:
                    prints_done = handle_shopify_print(
                        order,
                        assets,
                        asset_limit=0,
                        mark_printed=args.mark_printed,
                        use_metafields=use_metafields,
                        shopify_config=shopify_config,
                        progress_namespace=progress_namespace,
                        progress_key=progress_key,
                        plan_namespace=plan_namespace,
                        plan_key=plan_key,
                        printed_urls_namespace=printed_urls_namespace,
                        printed_urls_key=printed_urls_key,
                        max_prints=args.max_prints,
                        background_enabled=not legacy_mode,
                    )
                    print(f"Printed {prints_done} items for {order['name']}")
            finally:
                if disabled_watch:
                    try:
                        safety.enable_watch_task()
                    except Exception:
                        pass
            skipped_total = (
                skipped_missing_tags + skipped_excluded_tags + skipped_status + skipped_no_assets
            )
            if skipped_total:
                logger.info(
                    f"Skipped {skipped_total} orders (missing tags={skipped_missing_tags}, "
                    f"excluded tags={skipped_excluded_tags}, status={skipped_status}, "
                    f"no assets={skipped_no_assets})"
                )
            return

        if args.command == "shopify" and args.shopify_command == "watch":
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)
            from .runner import (
                clear_start_back_later,
                cleanup_app_storage,
                maybe_clear_stuck_print_page,
            )
            from . import ui

            # Enable q kill switch for watch mode.
            safety.config.panic_on_q = True

            legacy_mode = bool(getattr(args, "legacy", False))
            if legacy_mode:
                config.slider_percent = 0.73

            shopify_raw = config_data.get("shopify") or {}
            note_key = shopify_config.assets_note_key
            progress_namespace = shopify_config.progress_namespace
            progress_key = shopify_config.progress_key
            plan_namespace = shopify_config.plan_namespace
            plan_key = shopify_config.plan_key
            printed_urls_namespace = shopify_config.printed_urls_namespace
            printed_urls_key = shopify_config.printed_urls_key
            use_metafields = args.use_metafields or shopify_config.use_metafields
            printed_tag = (shopify_config.printed_tag or "").strip()

            config_required_tags = normalize_tag_list(shopify_raw.get("required_tags"))
            required_tags = [t.strip() for t in (args.require_tag or []) if t.strip()]
            if config_required_tags:
                required_tags = config_required_tags + required_tags
            excluded_tags = [t.strip() for t in (args.exclude_tag or []) if t.strip()]
            if printed_tag:
                excluded_tags.append(printed_tag)
            required_tag_set = {normalize_tag_value(t) for t in required_tags}
            excluded_tag_set = {normalize_tag_value(t) for t in excluded_tags}

            interval = max(10, int(args.interval))
            logger.info(
                f"WATCH: starting poll loop every {interval}s — move mouse or press any key to stop"
            )
            print(f"Watching for orders every {interval}s. Move the mouse or press any key to stop.")

            poll_count = 0
            while not safety.stop_event.is_set():
                poll_count += 1
                logger.info(f"WATCH: poll #{poll_count}")
                try:
                    safety.check_stop()
                    ui.activate_app(config.app_name, config.app_activate_delay, config.app_path)
                    clear_start_back_later(config, safety, logger)
                    maybe_clear_stuck_print_page(config, safety, logger)

                    orders = client.list_orders_with_note_attributes(args.limit)
                    orders.sort(key=lambda o: str(o.get("createdAt") or ""))

                    printable = []
                    for order in orders:
                        tags = normalize_tag_list(order.get("tags"))
                        tag_set = {normalize_tag_value(t) for t in tags}
                        if required_tag_set and not required_tag_set.issubset(tag_set):
                            continue
                        if excluded_tag_set and tag_set.intersection(excluded_tag_set):
                            continue
                        assets, _ = parse_assets_note_attributes(
                            order.get("customAttributes"),
                            note_key or None,
                        )
                        if not assets:
                            continue
                        printable.append((order, assets))

                    if printable:
                        logger.info(f"WATCH: {len(printable)} order(s) to print")
                        for order, assets in printable:
                            safety.check_stop()
                            handle_shopify_print(
                                order,
                                assets,
                                asset_limit=0,
                                mark_printed=True,
                                use_metafields=use_metafields,
                                shopify_config=shopify_config,
                                progress_namespace=progress_namespace,
                                progress_key=progress_key,
                                plan_namespace=plan_namespace,
                                plan_key=plan_key,
                                printed_urls_namespace=printed_urls_namespace,
                                printed_urls_key=printed_urls_key,
                                max_prints=args.max_prints,
                                background_enabled=not legacy_mode,
                            )
                    else:
                        logger.info("WATCH: no printable orders found")
                        cleanup_app_storage(
                            config.app_storage.dir,
                            config.app_storage.retention_days,
                            logger,
                        )

                except (StopRequested, KeyboardInterrupt):
                    break
                except Exception as exc:
                    logger.error(f"WATCH: poll error: {exc}")

                # Interruptible sleep between polls.
                logger.info(f"WATCH: sleeping {interval}s until next poll")
                deadline = time.time() + interval
                while time.time() < deadline:
                    if safety.stop_event.is_set():
                        break
                    time.sleep(0.5)

            logger.info("WATCH: stopped")
            print("Watch stopped.")
            return

        if args.command == "shopify" and args.shopify_command == "repair":
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)
            progress_namespace = shopify_config.progress_namespace
            progress_key = shopify_config.progress_key
            plan_namespace = shopify_config.plan_namespace
            plan_key = shopify_config.plan_key
            printed_urls_namespace = shopify_config.printed_urls_namespace
            printed_urls_key = shopify_config.printed_urls_key

            if args.order.startswith("gid://"):
                order = client.get_order_by_id_with_notes(args.order)
            else:
                query_string = build_order_query(args.order)
                order = client.get_order_by_query_with_notes(query_string)
            if not order:
                raise SystemExit(f"Order not found: {args.order}")

            assets, _ = parse_assets_note_attributes(
                order.get("customAttributes"),
                shopify_config.assets_note_key or None,
            )
            if not assets:
                legacy_order = client.get_order_by_id(
                    order["id"],
                    shopify_config.assets_namespace,
                    shopify_config.assets_key,
                )
                if legacy_order:
                    assets = parse_assets_metafield(legacy_order.get("metafield"))
            if not assets:
                raise SystemExit(f"No assets found for {order['name']}")

            prints_done = handle_shopify_print(
                order,
                assets,
                asset_limit=0,
                mark_printed=True,
                use_metafields=True,
                shopify_config=shopify_config,
                progress_namespace=progress_namespace,
                progress_key=progress_key,
                plan_namespace=plan_namespace,
                plan_key=plan_key,
                printed_urls_namespace=printed_urls_namespace,
                printed_urls_key=printed_urls_key,
                max_prints=args.max_prints,
                force_progress=False,
            )
            print(f"Printed {prints_done} items for {order['name']}")
            return

        if args.command == "shopify" and args.shopify_command == "repair-range":
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)
            progress_namespace = shopify_config.progress_namespace
            progress_key = shopify_config.progress_key
            plan_namespace = shopify_config.plan_namespace
            plan_key = shopify_config.plan_key

            order_from = int(args.order_from)
            order_to = int(args.order_to)
            if order_from > order_to:
                raise SystemExit("--from must be <= --to")

            printed_urls_namespace = shopify_config.printed_urls_namespace
            printed_urls_key = shopify_config.printed_urls_key

            orders = client.list_orders_with_note_attributes(args.limit)
            candidates = []
            total_pending = 0

            for order in orders:
                name = str(order.get("name") or "").lstrip("#")
                if not name.isdigit():
                    continue
                number = int(name)
                if number < order_from or number > order_to:
                    continue

                assets, _ = parse_assets_note_attributes(
                    order.get("customAttributes"),
                    shopify_config.assets_note_key or None,
                )
                if not assets:
                    legacy_order = client.get_order_by_id(
                        order["id"],
                        shopify_config.assets_namespace,
                        shopify_config.assets_key,
                    )
                    if legacy_order:
                        assets = parse_assets_metafield(legacy_order.get("metafield"))
                if not assets:
                    continue

                printed_urls_node = client.get_order_metafield(
                    order["id"], printed_urls_namespace, printed_urls_key
                )
                printed_urls_meta = (
                    None if not printed_urls_node else printed_urls_node.get("metafield")
                )
                printed_urls = parse_printed_urls_value(
                    printed_urls_meta.get("value") if printed_urls_meta else None
                )
                printed_set = {url for url in printed_urls if url}

                generated_counts = Counter()
                for asset in assets:
                    if not asset.url:
                        continue
                    qty = int(asset.quantity) if asset.quantity else 1
                    generated_counts[asset.url] += max(1, qty)
                printed_counts = Counter([url for url in printed_urls if url])

                pending_total = 0
                for url, gen_count in generated_counts.items():
                    printed_count = (
                        gen_count if url in printed_set else printed_counts.get(url, 0)
                    )
                    remaining = gen_count - printed_count
                    if remaining > 0:
                        pending_total += remaining

                if pending_total > 0:
                    candidates.append((order, assets, pending_total))
                    total_pending += pending_total

            if not candidates:
                print("No orders with pending sheets in that range.")
                return

            print("Pending repair summary:")
            for order, _assets, pending_total in candidates:
                print(f"- {order['name']}: {pending_total} sheet(s) pending")
            print(f"Total pending sheets: {total_pending}")
            confirm = input("Proceed with repair print? (y/N): ").strip().lower()
            if confirm != "y":
                print("Aborted.")
                return

            for order, assets, _pending_total in candidates:
                prints_done = handle_shopify_print(
                    order,
                    assets,
                    asset_limit=0,
                    mark_printed=True,
                    use_metafields=True,
                    shopify_config=shopify_config,
                    progress_namespace=progress_namespace,
                    progress_key=progress_key,
                    plan_namespace=plan_namespace,
                    plan_key=plan_key,
                    printed_urls_namespace=printed_urls_namespace,
                    printed_urls_key=printed_urls_key,
                    max_prints=args.max_prints,
                    force_progress=False,
                )
                print(f"Printed {prints_done} items for {order['name']}")
            return

        if args.command == "shopify" and args.shopify_command == "print-range":
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)

            order_from = int(args.order_from)
            order_to = int(args.order_to)
            if order_from > order_to:
                raise SystemExit("--from must be <= --to")

            legacy_mode = bool(getattr(args, "legacy", False))
            if legacy_mode:
                config.slider_percent = 0.73

            note_key = shopify_config.assets_note_key
            progress_namespace = shopify_config.progress_namespace
            progress_key = shopify_config.progress_key
            printed_urls_namespace = shopify_config.printed_urls_namespace
            printed_urls_key = shopify_config.printed_urls_key
            use_metafields = args.use_metafields or shopify_config.use_metafields
            printed_tag = (shopify_config.printed_tag or "").strip()

            namespace = shopify_config.assets_namespace
            key = shopify_config.assets_key

            orders = client.list_orders_with_note_attributes(args.limit)
            candidates = []
            for order in orders:
                name = str(order.get("name") or "").lstrip("#")
                if not name.isdigit():
                    continue
                number = int(name)
                if number < order_from or number > order_to:
                    continue
                candidates.append((number, order))

            if not candidates:
                print("No orders found in that range within the scanned limit.")
                return

            candidates.sort(key=lambda item: item[0])

            for _, order in candidates:
                tags = normalize_tag_list(order.get("tags"))
                tag_set = {normalize_tag_value(tag) for tag in tags}
                if not args.force and printed_tag:
                    if normalize_tag_value(printed_tag) in tag_set:
                        print(f"Skipping {order['name']} (already tagged '{printed_tag}')")
                        continue

                assets, _ = parse_assets_note_attributes(
                    order.get("customAttributes"),
                    note_key or None,
                )
                if not assets and use_metafields:
                    legacy_order = client.get_order_by_id(
                        order["id"],
                        namespace,
                        key,
                    )
                    if legacy_order:
                        assets = parse_assets_metafield(legacy_order.get("metafield"))
                if not assets:
                    print(f"Skipping {order['name']} (no assets found)")
                    continue

                prints_done = handle_shopify_print(
                    order,
                    assets,
                    asset_limit=args.asset_limit,
                    mark_printed=args.mark_printed,
                    use_metafields=use_metafields,
                    shopify_config=shopify_config,
                    progress_namespace=progress_namespace,
                    progress_key=progress_key,
                    plan_namespace=shopify_config.plan_namespace,
                    plan_key=shopify_config.plan_key,
                    printed_urls_namespace=printed_urls_namespace,
                    printed_urls_key=printed_urls_key,
                    max_prints=args.max_prints,
                    background_enabled=not legacy_mode,
                )
                print(f"Printed {prints_done} items for {order['name']}")
            return

        if args.command == "shopify" and args.shopify_command == "print":
            shopify_config = load_shopify_config(config_data)
            require_shopify_config(shopify_config)
            client = ShopifyClient(shopify_config)

            note_key = args.assets_note_key or shopify_config.assets_note_key
            progress_namespace = args.progress_namespace or shopify_config.progress_namespace
            progress_key = args.progress_key or shopify_config.progress_key
            plan_namespace = shopify_config.plan_namespace
            plan_key = shopify_config.plan_key
            printed_urls_namespace = shopify_config.printed_urls_namespace
            printed_urls_key = shopify_config.printed_urls_key
            use_metafields = args.use_metafields or shopify_config.use_metafields
            namespace = args.assets_namespace or shopify_config.assets_namespace
            key = args.assets_key or shopify_config.assets_key

            if args.order.startswith("gid://"):
                order = client.get_order_by_id_with_notes(args.order)
            else:
                query_string = build_order_query(args.order)
                order = client.get_order_by_query_with_notes(query_string)

            if not order:
                raise SystemExit(f"Order not found: {args.order}")

            assets, used_key = parse_assets_note_attributes(
                order.get("customAttributes"),
                note_key or None,
            )
            if not assets:
                attributes = normalize_note_attributes(order.get("customAttributes"))
                available = ", ".join(attributes.keys()) if attributes else "none"
                if use_metafields:
                    if args.order.startswith("gid://"):
                        legacy_order = client.get_order_by_id(args.order, namespace, key)
                    else:
                        legacy_order = client.get_order_by_query(query_string, namespace, key)
                    if legacy_order:
                        assets = parse_assets_metafield(legacy_order.get("metafield"))
                        if assets:
                            logger.info(
                                f"Using legacy metafield assets from {namespace}.{key}"
                            )
                        else:
                            assets = []
                if not assets:
                    if note_key:
                        raise SystemExit(
                            f"No assets found in note attribute '{note_key}' for {order['name']} (available: {available})"
                        )
                    raise SystemExit(
                        f"No assets found in note attributes for {order['name']} (available: {available})"
                    )
            if args.asset_filter:
                filters = [f.strip() for f in args.asset_filter if f.strip()]
                assets = [a for a in assets if any(f in (a.url or "") for f in filters)]
                if not assets:
                    raise SystemExit(
                        f"No assets matched filters: {', '.join(filters)}"
                    )
                logger.info(f"Filtered to {len(assets)} asset(s) matching: {', '.join(filters)}")

            if args.asset_limit:
                if args.asset_limit < 1:
                    raise SystemExit("--asset-limit must be at least 1")
                assets = assets[: args.asset_limit]

            if not args.force:
                printed_tag = (shopify_config.printed_tag or "").strip()
                tags = normalize_tag_list(order.get("tags"))
                tag_set = {normalize_tag_value(tag) for tag in tags}
                if printed_tag and normalize_tag_value(printed_tag) in tag_set:
                    raise SystemExit(
                        f"Order already tagged '{printed_tag}'. Use --force to print anyway."
                    )

            if args.force_progress and use_metafields:
                logger.info("Clearing progress + printed_urls metafields for force reprint")
                client.clear_progress(order["id"], progress_namespace, progress_key)
                client.clear_printed_urls(
                    order["id"], printed_urls_namespace, printed_urls_key
                )

            legacy_mode = bool(getattr(args, "legacy", False))
            if legacy_mode:
                config.slider_percent = 0.73

            if args.dry_run:
                import random

                if assets and args.asset_limit:
                    assets = [random.choice(assets)]
                    logger.info(f"Dry run: selected random sheet {assets[0].url}")
                original_skip = config.skip_print
                config.skip_print = True
                logger.info("Dry run: running bot flow without Cut or Shopify updates")
                try:
                    prints_done = handle_shopify_print(
                        order,
                        assets,
                        asset_limit=args.asset_limit,
                        mark_printed=False,
                        use_metafields=False,
                        shopify_config=shopify_config,
                        progress_namespace=progress_namespace,
                        progress_key=progress_key,
                        plan_namespace=plan_namespace,
                        plan_key=plan_key,
                        printed_urls_namespace=printed_urls_namespace,
                        printed_urls_key=printed_urls_key,
                        max_prints=args.max_prints,
                        background_enabled=not legacy_mode,
                        dry_run=True,
                        force_progress=True,
                    )
                finally:
                    config.skip_print = original_skip
                print(f"Dry run completed for {order['name']}")
                return

            prints_done = handle_shopify_print(
                order,
                assets,
                asset_limit=args.asset_limit,
                mark_printed=args.mark_printed,
                use_metafields=use_metafields,
                shopify_config=shopify_config,
                progress_namespace=progress_namespace,
                progress_key=progress_key,
                plan_namespace=plan_namespace,
                plan_key=plan_key,
                printed_urls_namespace=printed_urls_namespace,
                printed_urls_key=printed_urls_key,
                max_prints=args.max_prints,
                background_enabled=not legacy_mode,
                dry_run=args.dry_run,
                force_progress=args.force_progress,
            )
            print(f"Printed {prints_done} items for {order['name']}")
            return

        if args.command == "once":
            if args.file:
                run_single_file(args.file.resolve(), config, safety, logger, args.max_prints)
            else:
                run_single_order(args.order.resolve(), config, safety, logger, args.max_prints)
        elif args.command == "run":
            root_path = args.root
            if root_path is None:
                if not config.default_root:
                    raise SystemExit("--root is required or set default_root in config.yaml")
                root_path = Path(config.default_root)
            run_root(root_path, config, safety, logger, args.max_prints)
        else:
            raise ValueError(f"Unknown command: {args.command}")
    except Exception as exc:
        from .shopify import ShopifyError as _ShopifyError

        if isinstance(exc, _ShopifyError):
            logger.exception(f"Shopify error: {exc}")
            sys.exit(1)
        if isinstance(exc, SafetyError):
            try:
                ui.release_modifiers()
            except Exception:
                pass
            logger.exception(f"Run failed: {exc}")
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            screenshot_dir = Path(config.logging.log_dir).expanduser() / "screenshots"
            screenshot_path = screenshot_dir / f"failure_{timestamp}.png"
            save_screenshot(str(screenshot_path))
            sys.exit(1)
        
        # Unknown error: report to API, stop watcher task, and close
        try:
            ui.release_modifiers()
        except Exception:
            pass
        logger.exception(f"Unknown error occurred: {exc}")
        
        # Try to report to API
        try:
            from .runner import notify_later
            notify_later(config, logger, f"AutoPrinter unknown error: {exc}")
        except Exception as report_exc:
            logger.warning(f"Failed to report error to API: {report_exc}")
        
        # Stop watcher task
        logger.info("Stopping watcher task...")
        try:
            import subprocess
            if sys.platform.startswith("win"):
                subprocess.run(
                    ["schtasks.exe", "/Delete", "/F", "/TN", "AutoPrinter.ShopifyWatch"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{os.getuid()}", "com.liene_bot.shopify_watch"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception as kill_exc:
            logger.warning(f"Failed to stop watcher task: {kill_exc}")
        
        # Exit immediately
        sys.exit(1)


if __name__ == "__main__":
    main()
