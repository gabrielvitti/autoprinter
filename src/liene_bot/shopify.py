from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import requests


class ShopifyError(RuntimeError):
    pass


@dataclass
class ShopifyConfig:
    domain: str
    access_token: str
    api_version: str
    assets_namespace: str
    assets_key: str
    assets_note_key: str
    printed_namespace: str
    printed_key: str
    printed_at_key: str
    progress_namespace: str
    progress_key: str
    plan_namespace: str
    plan_key: str
    printed_urls_namespace: str
    printed_urls_key: str
    use_metafields: bool
    printed_tag: str

    def graphql_endpoint(self) -> str:
        domain = normalize_domain(self.domain)
        return f"https://{domain}/admin/api/{self.api_version}/graphql.json"


@dataclass
class PrintAsset:
    url: str
    quantity: int = 1


@dataclass
class AssetProgress:
    url: str
    quantity: int
    printed: int
    status: str
    error: Optional[str] = None
    last_attempt_at: Optional[str] = None


@dataclass
class PrintProgress:
    status: str
    assets: List[AssetProgress]
    started_at: Optional[str] = None
    updated_at: Optional[str] = None


BACKGROUND_THEMES: Dict[str, str] = {
    "soft_spring": "Soft Spring",
    "all_the_feels": "All The Feels",
    "daily_paws": "Daily Paws",
    "fantasy": "Fantasy",
    "mischief_maker": "Mischief Makers",
    "silly_hours": "Silly Hours",
    "spooky_paws": "Spooky Paws",
    "autumn_days": "Autumn Days",
    "autumn": "Autumn Days",
    "winter_chills": "Winter Chills",
    "lazy_days": "Lazy Days",
    "tropical_tails": "Tropical Tails",
    "tropicaltails": "Tropical Tails",
    "world_cup": "World Cup",
    "worldcup": "World Cup",
    "july_jams": "July Jams",
    "julyjams": "July Jams",
    "jurassic_paws": "Jurassic Paws",
    "beach_day": "Beach Day",
    "pet_thank_you": "Pet Thank You",
    "human_thank_you": "Human Thank You",
}

BACKGROUND_FILES: Dict[str, str] = {
    "soft_spring": "_soft_spring.png",
    "all_the_feels": "_all_the_feels.png",
    "daily_paws": "_daily_paws.png",
    "fantasy": "_fantasy.png",
    "mischief_maker": "_mischief_maker.png",
    "silly_hours": "_silly_hours.png",
    "spooky_paws": "_spooky_paws.png",
    "autumn_days": "_autumn_days.png",
    "autumn": "_autumn_days.png",
    "winter_chills": "_winter_chills.png",
    "lazy_days": "_lazy_days.png",
    "tropical_tails": "TropicalTailsBackground.png",
    "tropicaltails": "TropicalTailsBackground.png",
    "world_cup": "World_Cup_Background.png",
    "worldcup": "World_Cup_Background.png",
    "july_jams": "_july_jams.png",
    "julyjams": "_july_jams.png",
    "jurassic_paws": "_jurassic_paws.png",
    "beach_day": "_beach_day.png",
    "pet_thank_you": "Pet-Thank-You.png",
    "human_thank_you": "Human-Thank-You.png",
}


def reconcile_progress_assets(
    assets: List[PrintAsset], existing: Optional[PrintProgress]
) -> List[AssetProgress]:
    existing_map: Dict[str, AssetProgress] = {}
    if existing:
        existing_map = {p.url: p for p in existing.assets if p.url}
    merged: List[AssetProgress] = []
    for asset in assets:
        found = existing_map.get(asset.url)
        if found:
            qty = _coerce_quantity(asset.quantity)
            printed = min(_coerce_non_negative(found.printed), qty)
            status = found.status
            if status not in {"failed", "skipped"} and printed >= qty:
                status = "printed"
            merged.append(
                AssetProgress(
                    url=asset.url,
                    quantity=qty,
                    printed=printed,
                    status=status,
                    error=found.error,
                    last_attempt_at=found.last_attempt_at,
                )
            )
        else:
            merged.append(
                AssetProgress(
                    url=asset.url,
                    quantity=_coerce_quantity(asset.quantity),
                    printed=0,
                    status="pending",
                    error=None,
                    last_attempt_at=None,
                )
            )
    return merged


def compute_pending_assets(
    assets: List[PrintAsset],
    progress: Optional[PrintProgress],
    printed_urls: List[str],
) -> List[AssetProgress]:
    existing_map: Dict[str, AssetProgress] = {}
    if progress:
        existing_map = {p.url: p for p in progress.assets if p.url}

    if printed_urls:
        for url in printed_urls:
            if not url or url in existing_map:
                continue
            existing_map[url] = AssetProgress(
                url=url,
                quantity=1,
                printed=1,
                status="printed",
                error=None,
                last_attempt_at=None,
            )

    pending: List[AssetProgress] = []
    for asset in assets:
        qty = _coerce_quantity(asset.quantity)
        existing = existing_map.get(asset.url)
        if existing:
            printed = _coerce_non_negative(existing.printed)
            status = existing.status
        else:
            printed = 0
            status = "pending"
        if printed < qty:
            pending.append(
                AssetProgress(
                    url=asset.url,
                    quantity=qty,
                    printed=printed,
                    status=status,
                    error=None,
                    last_attempt_at=getattr(existing, "last_attempt_at", None)
                    if existing
                    else None,
                )
            )
    return pending


def progress_payload(
    assets: List[AssetProgress],
    status: str,
    started_at: Optional[str],
    updated_at: Optional[str],
) -> Dict[str, Any]:
    return {
        "status": status,
        "assets": [
            {
                "url": asset.url,
                "quantity": asset.quantity,
                "printed": asset.printed,
                "status": asset.status,
                "error": asset.error,
                "last_attempt_at": asset.last_attempt_at,
            }
            for asset in assets
        ],
        "started_at": started_at,
        "updated_at": updated_at,
    }


def compute_overall_status(assets: List[AssetProgress], running: bool) -> str:
    if not assets:
        return "empty"
    if any(asset.status == "failed" for asset in assets):
        return "failed"
    if all(asset.status == "printed" for asset in assets):
        return "completed"
    if all(asset.status == "skipped" for asset in assets):
        return "skipped"
    if running:
        return "in_progress"
    return "partial"


ENV_PATTERN = re.compile(r"^\$\{([^}]+)\}$")
URL_PATTERN = re.compile(r"https?://[^\s,]+", re.IGNORECASE)
URL_QUANTITY_PATTERN = re.compile(
    r"(?<!\d)(\d+)[-_ ]*(?:sheets?|cop(?:y|ies))(?=$|[^a-z0-9])", re.IGNORECASE
)


def normalize_domain(domain: str) -> str:
    value = (domain or "").strip()
    if value.startswith("https://"):
        value = value[len("https://") :]
    elif value.startswith("http://"):
        value = value[len("http://") :]
    return value.rstrip("/")


def _resolve_env_placeholder(value: str) -> str:
    if not isinstance(value, str):
        return value
    match = ENV_PATTERN.match(value.strip())
    if not match:
        return value
    return os.getenv(match.group(1), "")


def _coerce_bool(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(raw) if raw is not None else default


def _pick_bool_value(data: Dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in data:
        return default
    return _coerce_bool(data.get(key), default)


def _pick_bool_env(env_key: str, default: bool = False) -> bool:
    raw = os.getenv(env_key)
    if raw is None:
        return default
    return _coerce_bool(raw, default)


def _pick_config_value(data: Dict[str, Any], key: str, env_key: str, default: str) -> str:
    raw = data.get(key, "")
    raw = _resolve_env_placeholder(raw)
    if raw in ("", None, "<REPLACE_ME>"):
        raw = os.getenv(env_key, "")
    if raw in ("", None):
        raw = default
    return str(raw)


def load_shopify_config(config_data: Dict[str, Any]) -> ShopifyConfig:
    raw = config_data.get("shopify") or {}
    return ShopifyConfig(
        domain=_pick_config_value(raw, "domain", "SHOPIFY_DOMAIN", ""),
        access_token=_pick_config_value(raw, "access_token", "SHOPIFY_ACCESS_TOKEN", ""),
        api_version=_pick_config_value(raw, "api_version", "SHOPIFY_API_VERSION", "2024-10"),
        assets_namespace=_pick_config_value(
            raw, "assets_namespace", "SHOPIFY_ASSETS_NAMESPACE", "print"
        ),
        assets_key=_pick_config_value(raw, "assets_key", "SHOPIFY_ASSETS_KEY", "assets"),
        assets_note_key=_pick_config_value(
            raw, "assets_note_key", "SHOPIFY_ASSETS_NOTE_KEY", ""
        ),
        printed_namespace=_pick_config_value(
            raw, "printed_namespace", "SHOPIFY_PRINTED_NAMESPACE", "print"
        ),
        printed_key=_pick_config_value(raw, "printed_key", "SHOPIFY_PRINTED_KEY", "printed"),
        printed_at_key=_pick_config_value(
            raw, "printed_at_key", "SHOPIFY_PRINTED_AT_KEY", "printed_at"
        ),
        progress_namespace=_pick_config_value(
            raw, "progress_namespace", "SHOPIFY_PROGRESS_NAMESPACE", "print"
        ),
        progress_key=_pick_config_value(
            raw, "progress_key", "SHOPIFY_PROGRESS_KEY", "progress"
        ),
        plan_namespace=_pick_config_value(
            raw, "plan_namespace", "SHOPIFY_PLAN_NAMESPACE", "print"
        ),
        plan_key=_pick_config_value(raw, "plan_key", "SHOPIFY_PLAN_KEY", "plan"),
        printed_urls_namespace=_pick_config_value(
            raw, "printed_urls_namespace", "SHOPIFY_PRINTED_URLS_NAMESPACE", "print"
        ),
        printed_urls_key=_pick_config_value(
            raw, "printed_urls_key", "SHOPIFY_PRINTED_URLS_KEY", "printed_urls"
        ),
        use_metafields=_pick_bool_value(
            raw, "use_metafields", _pick_bool_env("SHOPIFY_USE_METAFIELDS", False)
        ),
        printed_tag=_pick_config_value(
            raw, "printed_tag", "SHOPIFY_PRINTED_TAG", "liene_printed"
        ),
    )


def require_shopify_config(config: ShopifyConfig) -> None:
    missing = []
    if not config.domain:
        missing.append("shopify.domain or SHOPIFY_DOMAIN")
    if not config.access_token:
        missing.append("shopify.access_token or SHOPIFY_ACCESS_TOKEN")
    if missing:
        raise ShopifyError("Missing Shopify settings: " + ", ".join(missing))


class ShopifyClient:
    def __init__(self, config: ShopifyConfig, timeout: float = 30.0) -> None:
        self.config = config
        self.timeout = timeout

    def _request(self, query: str, variables: Dict[str, Any]) -> Dict[str, Any]:
        headers = {
            "X-Shopify-Access-Token": self.config.access_token,
            "Content-Type": "application/json",
        }
        response = requests.post(
            self.config.graphql_endpoint(),
            headers=headers,
            json={"query": query, "variables": variables},
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise ShopifyError(f"Shopify API HTTP {response.status_code}: {response.text}")
        payload = response.json()
        if payload.get("errors"):
            raise ShopifyError(f"Shopify API error: {payload['errors']}")
        data = payload.get("data")
        if data is None:
            raise ShopifyError("Shopify API returned no data")
        return data

    def list_orders(self, limit: int) -> List[Dict[str, Any]]:
        query = """
        query Orders($first: Int!, $sortKey: OrderSortKeys!, $reverse: Boolean!) {
          orders(first: $first, sortKey: $sortKey, reverse: $reverse) {
            edges {
              node {
                id
                name
                createdAt
              }
            }
          }
        }
        """
        data = self._request(
            query,
            {"first": limit, "sortKey": "CREATED_AT", "reverse": True},
        )
        edges = data["orders"]["edges"]
        return [edge["node"] for edge in edges]

    def list_orders_with_metafields(self, limit: int, metafields_limit: int) -> List[Dict[str, Any]]:
        query = """
        query OrdersWithMetafields(
          $first: Int!
          $sortKey: OrderSortKeys!
          $reverse: Boolean!
          $metafieldsFirst: Int!
        ) {
          orders(first: $first, sortKey: $sortKey, reverse: $reverse) {
            edges {
              node {
                id
                name
                createdAt
                metafields(first: $metafieldsFirst) {
                  edges {
                    node {
                      namespace
                      key
                      type
                      value
                    }
                  }
                }
              }
            }
          }
        }
        """
        data = self._request(
            query,
            {
                "first": limit,
                "sortKey": "CREATED_AT",
                "reverse": True,
                "metafieldsFirst": metafields_limit,
            },
        )
        edges = data["orders"]["edges"]
        return [edge["node"] for edge in edges]

    def list_orders_with_note_attributes(self, limit: int) -> List[Dict[str, Any]]:
        query = """
        query OrdersWithCustomAttributes(
          $first: Int!
          $sortKey: OrderSortKeys!
          $reverse: Boolean!
        ) {
          orders(first: $first, sortKey: $sortKey, reverse: $reverse) {
            edges {
              node {
                id
                name
                createdAt
                displayFulfillmentStatus
                cancelledAt
                closedAt
                tags
                customAttributes {
                  key
                  value
                }
              }
            }
          }
        }
        """
        data = self._request(
            query,
            {"first": limit, "sortKey": "CREATED_AT", "reverse": True},
        )
        edges = data["orders"]["edges"]
        return [edge["node"] for edge in edges]

    def get_order_by_id_with_notes(self, order_id: str) -> Optional[Dict[str, Any]]:
        query = """
        query OrderByIdWithCustomAttributes($id: ID!) {
          node(id: $id) {
            ... on Order {
              id
              name
              createdAt
              displayFulfillmentStatus
              cancelledAt
              closedAt
              tags
              customAttributes {
                key
                value
              }
            }
          }
        }
        """
        data = self._request(query, {"id": order_id})
        return data.get("node")

    def get_order_by_query_with_notes(self, query_string: str) -> Optional[Dict[str, Any]]:
        query = """
        query OrderByQueryWithCustomAttributes($first: Int!, $query: String!) {
          orders(first: $first, query: $query) {
            edges {
              node {
                id
                name
                createdAt
                displayFulfillmentStatus
                cancelledAt
                closedAt
                tags
                customAttributes {
                  key
                  value
                }
              }
            }
          }
        }
        """
        data = self._request(query, {"first": 1, "query": query_string})
        edges = data["orders"]["edges"]
        if not edges:
            return None
        return edges[0]["node"]

    def get_order_by_id(self, order_id: str, namespace: str, key: str) -> Optional[Dict[str, Any]]:
        query = """
        query OrderById($id: ID!, $namespace: String!, $key: String!) {
          node(id: $id) {
            ... on Order {
              id
              name
              createdAt
              displayFulfillmentStatus
              cancelledAt
              closedAt
              tags
              metafield(namespace: $namespace, key: $key) {
                type
                value
              }
            }
          }
        }
        """
        data = self._request(query, {"id": order_id, "namespace": namespace, "key": key})
        return data.get("node")

    def get_order_by_query(
        self, query_string: str, namespace: str, key: str
    ) -> Optional[Dict[str, Any]]:
        query = """
        query OrderByQuery($first: Int!, $query: String!, $namespace: String!, $key: String!) {
          orders(first: $first, query: $query) {
            edges {
              node {
                id
                name
                createdAt
                displayFulfillmentStatus
                cancelledAt
                closedAt
                tags
                metafield(namespace: $namespace, key: $key) {
                  type
                  value
                }
              }
            }
          }
        }
        """
        data = self._request(
            query,
            {"first": 1, "query": query_string, "namespace": namespace, "key": key},
        )
        edges = data["orders"]["edges"]
        if not edges:
            return None
        return edges[0]["node"]

    def get_order_metafield(
        self, order_id: str, namespace: str, key: str
    ) -> Optional[Dict[str, Any]]:
        query = """
        query OrderMetafield($id: ID!, $namespace: String!, $key: String!) {
          node(id: $id) {
            ... on Order {
              id
              name
              createdAt
              metafield(namespace: $namespace, key: $key) {
                type
                value
              }
            }
          }
        }
        """
        data = self._request(query, {"id": order_id, "namespace": namespace, "key": key})
        return data.get("node")

    def mark_order_printed(self, order_id: str, printed_at_key: str | None) -> None:
        timestamp = datetime.now(timezone.utc).isoformat()
        metafields = [
            {
                "ownerId": order_id,
                "namespace": self.config.printed_namespace,
                "key": self.config.printed_key,
                "type": "boolean",
                "value": "true",
            }
        ]
        if printed_at_key:
            metafields.append(
                {
                    "ownerId": order_id,
                    "namespace": self.config.printed_namespace,
                    "key": printed_at_key,
                    "type": "date_time",
                    "value": timestamp,
                }
            )
        mutation = """
        mutation MetafieldsSet($metafields: [MetafieldsSetInput!]!) {
          metafieldsSet(metafields: $metafields) {
            userErrors {
              field
              message
            }
          }
        }
        """
        data = self._request(mutation, {"metafields": metafields})
        errors = data["metafieldsSet"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify metafieldsSet error: {errors}")

    def set_progress(self, order_id: str, namespace: str, key: str, progress: Dict[str, Any]) -> None:
        mutation = """
        mutation MetafieldsSet($metafields: [MetafieldsSetInput!]!) {
          metafieldsSet(metafields: $metafields) {
            userErrors {
              field
              message
            }
          }
        }
        """
        metafields = [
            {
                "ownerId": order_id,
                "namespace": namespace,
                "key": key,
                "type": "json",
                "value": json.dumps(progress),
            }
        ]
        data = self._request(mutation, {"metafields": metafields})
        errors = data["metafieldsSet"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify metafieldsSet error: {errors}")

    def set_plan(self, order_id: str, namespace: str, key: str, plan: Dict[str, Any]) -> None:
        mutation = """
        mutation MetafieldsSet($metafields: [MetafieldsSetInput!]!) {
          metafieldsSet(metafields: $metafields) {
            userErrors {
              field
              message
            }
          }
        }
        """
        metafields = [
            {
                "ownerId": order_id,
                "namespace": namespace,
                "key": key,
                "type": "json",
                "value": json.dumps(plan),
            }
        ]
        data = self._request(mutation, {"metafields": metafields})
        errors = data["metafieldsSet"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify metafieldsSet error: {errors}")

    def clear_progress(self, order_id: str, namespace: str, key: str) -> None:
        self._metafields_delete(
            [{"ownerId": order_id, "namespace": namespace, "key": key}]
        )

    def clear_printed_urls(self, order_id: str, namespace: str, key: str) -> None:
        self._metafields_delete(
            [{"ownerId": order_id, "namespace": namespace, "key": key}]
        )

    def _metafields_delete(self, identifiers: List[Dict[str, str]]) -> None:
        mutation = """
        mutation MetafieldsDelete($metafields: [MetafieldIdentifierInput!]!) {
          metafieldsDelete(metafields: $metafields) {
            deletedMetafields {
              key
              namespace
              ownerId
            }
            userErrors {
              field
              message
            }
          }
        }
        """
        if not identifiers:
            return
        data = self._request(mutation, {"metafields": identifiers})
        errors = data["metafieldsDelete"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify metafieldsDelete error: {errors}")

    def set_printed_urls(self, order_id: str, namespace: str, key: str, urls: List[str]) -> None:
        mutation = """
        mutation MetafieldsSet($metafields: [MetafieldsSetInput!]!) {
          metafieldsSet(metafields: $metafields) {
            userErrors {
              field
              message
            }
          }
        }
        """
        metafields = [
            {
                "ownerId": order_id,
                "namespace": namespace,
                "key": key,
                "type": "json",
                "value": json.dumps(urls),
            }
        ]
        data = self._request(mutation, {"metafields": metafields})
        errors = data["metafieldsSet"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify metafieldsSet error: {errors}")

    def update_order_custom_attributes(self, order_id: str, attributes: Dict[str, Any]) -> None:
        mutation = """
        mutation OrderUpdate($input: OrderInput!) {
          orderUpdate(input: $input) {
            order {
              id
            }
            userErrors {
              field
              message
            }
          }
        }
        """
        custom_attributes = [
            {"key": str(key), "value": "" if value is None else str(value)}
            for key, value in attributes.items()
        ]
        data = self._request(
            mutation, {"input": {"id": order_id, "customAttributes": custom_attributes}}
        )
        errors = data["orderUpdate"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify orderUpdate error: {errors}")

    def add_order_tag(self, order_id: str, tag: str) -> None:
        mutation = """
        mutation TagsAdd($id: ID!, $tags: [String!]!) {
          tagsAdd(id: $id, tags: $tags) {
            userErrors {
              field
              message
            }
          }
        }
        """
        data = self._request(mutation, {"id": order_id, "tags": [tag]})
        errors = data["tagsAdd"]["userErrors"]
        if errors:
            raise ShopifyError(f"Shopify tagsAdd error: {errors}")


def build_order_query(order_ref: str) -> str:
    value = (order_ref or "").strip()
    if value.startswith("#"):
        value = value[1:]
    if value.isdigit():
        # GraphQL order search uses "name" field syntax (e.g. name:#1300).
        return f"name:#{value}"
    return f"name:{value}"


def parse_assets_metafield(metafield: Optional[Dict[str, Any]]) -> List[PrintAsset]:
    if not metafield:
        return []
    raw_value = metafield.get("value")
    if raw_value is None:
        return []
    return parse_assets_value(raw_value)


def normalize_note_attributes(note_attributes: Any) -> Dict[str, Any]:
    if isinstance(note_attributes, dict):
        return {str(k): v for k, v in note_attributes.items()}
    attributes: Dict[str, Any] = {}
    if isinstance(note_attributes, list):
        for item in note_attributes:
            if not isinstance(item, dict):
                continue
            key = item.get("name") or item.get("key")
            if key is None:
                continue
            attributes[str(key)] = item.get("value")
    return attributes


def _looks_like_url(value: str) -> bool:
    if not value:
        return False
    try:
        parsed = urlparse(value)
    except Exception:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _extract_urls(text: str) -> List[str]:
    urls: List[str] = []
    for match in URL_PATTERN.findall(text or ""):
        candidate = match.rstrip(").,;\"'")  # trim common trailing punctuation
        if _looks_like_url(candidate):
            urls.append(candidate)
    return urls


def _parse_assets_note_value(value: Any) -> List[PrintAsset]:
    if value is None:
        return []
    if isinstance(value, (list, dict)):
        assets = parse_assets_value(value)
        return [asset for asset in assets if _looks_like_url(asset.url)]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("[") or text.startswith("{"):
            try:
                data = json.loads(text)
                assets = parse_assets_value(data)
                assets = [asset for asset in assets if _looks_like_url(asset.url)]
                if assets:
                    return assets
            except json.JSONDecodeError:
                pass
        urls = _extract_urls(text)
        if not urls:
            return []
        counts: dict[str, int] = {}
        order: List[str] = []
        for url in urls:
            if url not in counts:
                counts[url] = 0
                order.append(url)
            counts[url] += 1
        has_duplicates = any(count > 1 for count in counts.values())
        parsed: List[PrintAsset] = []
        for url in order:
            qty = counts[url] if has_duplicates else _quantity_from_url(url)
            parsed.append(PrintAsset(url=url, quantity=_coerce_quantity(qty)))
        return parsed
    return []


def parse_assets_note_attributes(
    note_attributes: Any, preferred_key: Optional[str] = None
) -> tuple[List[PrintAsset], Optional[str]]:
    attributes = normalize_note_attributes(note_attributes)
    if preferred_key:
        value = attributes.get(preferred_key)
        assets = _parse_assets_note_value(value)
        return _merge_duplicate_assets(assets), preferred_key

    assets: List[PrintAsset] = []
    used_key: Optional[str] = None
    for key, value in attributes.items():
        parsed = _parse_assets_note_value(value)
        if not parsed:
            continue
        if used_key is None:
            used_key = key
        assets.extend(parsed)
    return _merge_duplicate_assets(assets), used_key


def parse_assets_value(raw_value: Any) -> List[PrintAsset]:
    if raw_value is None:
        return []
    if isinstance(raw_value, list):
        return _parse_assets_data(raw_value)
    if isinstance(raw_value, dict):
        return _parse_assets_data(raw_value)
    if isinstance(raw_value, str):
        value = raw_value.strip()
        if value.startswith("[") or value.startswith("{"):
            try:
                data = json.loads(value)
                return _parse_assets_data(data)
            except json.JSONDecodeError:
                pass
        return [PrintAsset(url=value, quantity=_quantity_from_url(value))]
    return []


def plan_payload(assets: List[PrintAsset], created_at: str) -> Dict[str, Any]:
    return {
        "version": 1,
        "created_at": created_at,
        "assets": [
            {"url": asset.url, "quantity": _coerce_quantity(asset.quantity)}
            for asset in _merge_duplicate_assets(assets)
            if asset.url
        ],
    }


def parse_plan_value(raw_value: Any) -> List[PrintAsset]:
    assets = parse_assets_value(raw_value)
    return _merge_duplicate_assets(assets)


def parse_progress_value(raw_value: Any) -> Optional[PrintProgress]:
    if raw_value is None:
        return None
    data: Any = raw_value
    if isinstance(raw_value, str):
        value = raw_value.strip()
        if value.startswith("{"):
            try:
                data = json.loads(value)
            except json.JSONDecodeError:
                return None
        else:
            return None
    if not isinstance(data, dict):
        return None
    assets_data = data.get("assets", [])
    assets: List[AssetProgress] = []
    if isinstance(assets_data, list):
        for item in assets_data:
            if not isinstance(item, dict):
                continue
            assets.append(
                AssetProgress(
                    url=str(item.get("url", "")),
                    quantity=_coerce_quantity(item.get("quantity")),
                    printed=_coerce_non_negative(item.get("printed", 0)),
                    status=str(item.get("status", "pending")),
                    error=item.get("error"),
                    last_attempt_at=item.get("last_attempt_at"),
                )
            )
    return PrintProgress(
        status=str(data.get("status", "pending")),
        assets=assets,
        started_at=data.get("started_at"),
        updated_at=data.get("updated_at"),
    )


def parse_printed_urls_value(raw_value: Any) -> List[str]:
    if raw_value is None:
        return []
    if isinstance(raw_value, list):
        return [str(item) for item in raw_value if item]
    if isinstance(raw_value, dict):
        for key in ("urls", "printed_urls", "assets"):
            if key in raw_value:
                return parse_printed_urls_value(raw_value[key])
        return []
    if isinstance(raw_value, str):
        value = raw_value.strip()
        if not value:
            return []
        if value.startswith("[") or value.startswith("{"):
            try:
                data = json.loads(value)
                return parse_printed_urls_value(data)
            except json.JSONDecodeError:
                pass
        urls = _extract_urls(value)
        if urls:
            return urls
        return [value]
    return []


def build_printed_urls(assets: Iterable[AssetProgress]) -> List[str]:
    urls: List[str] = []
    seen: set[str] = set()
    for asset in assets:
        if not asset.url:
            continue
        if asset.printed >= asset.quantity or asset.status == "printed":
            if asset.url in seen:
                continue
            seen.add(asset.url)
            urls.append(asset.url)
    return urls


def _parse_assets_data(data: Any) -> List[PrintAsset]:
    assets: List[PrintAsset] = []
    if isinstance(data, dict):
        for key in ("urls", "images", "assets"):
            if key in data:
                return _parse_assets_data(data[key])
        url = data.get("url") or data.get("href") or data.get("src")
        if url:
            explicit_qty = data.get("qty")
            if explicit_qty is None:
                explicit_qty = data.get("quantity")
            qty = _coerce_quantity(explicit_qty) if explicit_qty is not None else _quantity_from_url(url)
            assets.append(PrintAsset(url=url, quantity=qty))
        return assets
    if isinstance(data, list):
        for item in data:
            assets.extend(_parse_assets_data(item))
    elif isinstance(data, str):
        assets.append(PrintAsset(url=data, quantity=_quantity_from_url(data)))
    return assets


def _quantity_from_url(url: Any) -> int:
    text = str(url or "").strip()
    if not text:
        return 1
    match = URL_QUANTITY_PATTERN.search(text)
    if not match:
        return 1
    return _coerce_quantity(match.group(1))


def _merge_duplicate_assets(assets: Iterable[PrintAsset]) -> List[PrintAsset]:
    merged: dict[str, PrintAsset] = {}
    order: List[str] = []
    for asset in assets:
        if not asset.url:
            continue
        qty = _coerce_quantity(asset.quantity)
        if asset.url not in merged:
            merged[asset.url] = PrintAsset(url=asset.url, quantity=qty)
            order.append(asset.url)
        else:
            merged[asset.url].quantity += qty
    return [merged[url] for url in order]


def _coerce_quantity(value: Any) -> int:
    try:
        qty = int(value)
    except (TypeError, ValueError):
        qty = 1
    return max(1, qty)


def _coerce_non_negative(value: Any) -> int:
    try:
        qty = int(value)
    except (TypeError, ValueError):
        qty = 0
    return max(0, qty)


def download_asset(url: str, dest_path: Path) -> None:
    response = requests.get(url, stream=True, timeout=60)
    if response.status_code >= 400:
        raise ShopifyError(f"Failed to download asset ({response.status_code}): {url}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with dest_path.open("wb") as handle:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if chunk:
                handle.write(chunk)


def guess_suffix_from_url(url: str) -> str:
    path = urlparse(url).path
    suffix = Path(path).suffix.lower()
    if suffix in (".png", ".jpg", ".jpeg"):
        return suffix
    return ".png"


def _background_key_from_url(url: str) -> str:
    """Return the background key encoded in an asset URL."""
    if not url:
        return "daily_paws"
    lowered = url.casefold()
    # Silly Hours currently uses a `silly-hours_...` prefix. Match both words
    # so separator or capitalization changes do not break theme detection.
    if "silly" in lowered and "hours" in lowered:
        return "silly_hours"
    # Special case: World Cup can appear in various forms (world-cup, world_cup, etc.)
    if "world" in lowered and "cup" in lowered:
        return "world_cup"
    # Generic key-based matching with normalized hyphens/underscores
    lowered_normalized = lowered.replace("-", "_")
    for key in BACKGROUND_THEMES:
        if key == "world_cup":
            continue  # Already handled above
        if key in lowered_normalized:
            return key
    return "daily_paws"


def background_theme_from_url(url: str) -> str:
    return BACKGROUND_THEMES[_background_key_from_url(url)]


def background_image_path_from_url(url: str) -> str:
    filename = BACKGROUND_FILES[_background_key_from_url(url)]
    root = Path(__file__).resolve().parents[2]
    return str((root / "templates" / "Backgrounds" / filename).resolve())


def print_assets_with_bot(
    assets: Iterable[PrintAsset],
    config,
    safety,
    logger,
    max_prints: int,
    progress: Optional[PrintProgress] = None,
    progress_callback=None,
    *,
    background_enabled: bool = True,
) -> int:
    from .runner import apply_start_delay, ensure_capacity, run_file_workflow
    from . import ui

    prints_done = 0
    apply_start_delay(config, safety, logger)
    ui.activate_app(config.app_name, config.app_activate_delay)
    progress_assets: List[AssetProgress] = []
    if progress and progress.assets:
        progress_assets = progress.assets

    back_state: dict = {}
    max_ui_copies = 9

    def update_progress_entry(
        url: str,
        qty: int,
        printed_count: int,
        status: str,
        error_message: Optional[str],
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        progress_entry = AssetProgress(
            url=url,
            quantity=qty,
            printed=printed_count,
            status=status,
            error=error_message,
            last_attempt_at=now_iso,
        )
        progress_assets[:] = [p for p in progress_assets if p.url != url]
        progress_assets.append(progress_entry)
        if progress_callback:
            progress_callback(progress_assets, now_iso)

    with tempfile.TemporaryDirectory(prefix="liene_shopify_") as temp_dir:
        for index, asset in enumerate(assets, start=1):
            qty = _coerce_quantity(asset.quantity)
            existing = next(
                (p for p in progress_assets if p.url == asset.url), None
            )
            already_printed = existing.printed if existing else 0
            if already_printed >= qty:
                logger.info(f"Skipping already printed asset: {asset.url}")
                continue
            remaining = qty - already_printed
            if not config.skip_print:
                if prints_done + remaining > max_prints:
                    raise ShopifyError(
                        f"Print cap exceeded: {prints_done + remaining} > {max_prints}"
                    )
            suffix = guess_suffix_from_url(asset.url)
            if qty > 1:
                filename = f"asset_{index}_Q{qty}{suffix}"
            else:
                filename = f"asset_{index}{suffix}"
            file_path = Path(temp_dir) / filename
            logger.info(f"Downloading asset {index}: {asset.url}")
            download_asset(asset.url, file_path)
            logger.set_context(file=file_path.name, step="start")
            printed_count = already_printed

            while remaining > 0:
                batch = min(remaining, max_ui_copies)
                error_message = None
                did_print = False
                marked_printed = False

                def mark_printed_early(count: int = 1):
                    nonlocal marked_printed, printed_count
                    if marked_printed:
                        return
                    marked_printed = True
                    if count > 0:
                        printed_count = min(qty, printed_count + count)
                    status = "printed" if printed_count >= qty else "pending"
                    update_progress_entry(asset.url, qty, printed_count, status, None)

                if not config.skip_print and prints_done + batch > max_prints:
                    raise ShopifyError(
                        f"Print cap exceeded: {prints_done + batch} > {max_prints}"
                    )
                try:
                    background_path = (
                        background_image_path_from_url(asset.url)
                        if background_enabled
                        else None
                    )
                    did_print = run_file_workflow(
                        file_path,
                        config,
                        safety,
                        logger,
                        on_cut=lambda: mark_printed_early(batch),
                        back_state=back_state,
                        background_path=background_path,
                        copies=batch,
                    )
                except Exception as exc:
                    error_message = str(exc)
                    did_print = False
                    raise
                finally:
                    if config.skip_print:
                        status = "skipped"
                    elif marked_printed:
                        status = "printed" if printed_count >= qty else "pending"
                    else:
                        status = "failed"

                    update_progress_entry(
                        asset.url,
                        qty,
                        printed_count,
                        status,
                        error_message if status == "failed" else None,
                    )
                    if did_print and not config.skip_print:
                        prints_done += batch
                        remaining -= batch
                    if config.skip_print:
                        break
    return prints_done
