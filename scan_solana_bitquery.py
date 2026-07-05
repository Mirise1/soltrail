from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__version__ = "0.1.0"

BITQUERY_GRAPHQL_URL = "https://graphql.bitquery.io/"
COINGECKO_HISTORY_URL = "https://api.coingecko.com/api/v3/coins/solana/history"
CRYPTOCOMPARE_HISTORY_URL = "https://min-api.cryptocompare.com/data/v2/histoday"
UTC = dt.timezone.utc
PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_TIMEZONE_OFFSETS = [0, 3, 1, 2, -1, -2, 4, -3, 5, -4, 6, -5, 7, -6, 8, -7, 9, -8, 10, -9, 11, -10, 12, -11, 13, -12, 14]
SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"
PLACEHOLDER_BITQUERY_TOKENS = {"your_bitquery_token_here", "replace_me", "changeme"}
# Bitquery uses "-" as the currency selector for native SOL (it has no mint address)
NATIVE_SOL_CURRENCY_SELECTOR = 'is: "-"'
# HTTP status codes that are worth retrying with backoff
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
MAX_BACKOFF_SECONDS = 10.0

log = logging.getLogger("soltrail")


class BitqueryQueryError(RuntimeError):
    """Raised when Bitquery returns a GraphQL-level error payload."""

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None) -> None:
        self.errors = errors or []
        super().__init__(message)


@dataclass(frozen=True)
class SearchWindow:

    timezone_offset_hours: int
    timezone_label: str
    local_start: dt.datetime
    local_end: dt.datetime
    utc_start: dt.datetime
    utc_end: dt.datetime


class HttpJsonClient:

    def __init__(self, timeout: float, max_retries: int) -> None:
        self.timeout = timeout
        self.max_retries = max_retries

    def post_json(self, url: str, payload: Any, headers: dict[str, str] | None = None) -> Any:
        data = json.dumps(payload).encode("utf-8")
        return self._request(url, method="POST", data=data, headers=headers)

    def get_json(self, url: str) -> Any:
        return self._request(url, method="GET")

    def _request(
        self,
        url: str,
        *,
        method: str,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        request_headers = {
            "Accept": "application/json",
            "User-Agent": f"soltrail/{__version__}",
        }
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)

        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                    self._sleep_before_retry(attempt, exc.headers.get("Retry-After"))
                    continue
                # Client errors (4xx) and exhausted retries fail immediately with detail
                raise RuntimeError(f"HTTP {exc.code} for {method} {url}: {body}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    self._sleep_before_retry(attempt, None)
                    continue
        raise RuntimeError(f"{method} {url} failed after {self.max_retries} attempts: {last_error}")

    @staticmethod
    def _sleep_before_retry(attempt: int, retry_after: str | None) -> None:
        delay = min(2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                pass 
        time.sleep(delay)


class BitqueryClient:

    def __init__(self, token: str, endpoint: str, timeout: float, max_retries: int) -> None:
        self.token = token
        self.endpoint = endpoint
        self.http = HttpJsonClient(timeout=timeout, max_retries=max_retries)

    def query(self, query_text: str) -> dict[str, Any]:
        response = self.http.post_json(
            self.endpoint,
            {"query": query_text},
            headers={"Authorization": f"Bearer {self.token}"},
        )
        errors = response.get("errors") or []
        if errors:
            message = "; ".join(str(error.get("message") or error) for error in errors)
            raise BitqueryQueryError(message or "Bitquery query failed", errors)
        data = response.get("data")
        if not isinstance(data, dict):
            raise BitqueryQueryError("Bitquery returned an unexpected response payload")
        return data


def parse_env_value(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
        return stripped[1:-1]
    return stripped


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        os.environ.setdefault(key, parse_env_value(value))


def env_float(name: str, default: float | None) -> float | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise SystemExit(f"Invalid float in {name}: {value!r}") from exc


def env_int(name: str, default: int | None) -> int | None:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise SystemExit(f"Invalid integer in {name}: {value!r}") from exc


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().casefold() in {"1", "true", "yes", "y", "on"}


def parse_args() -> argparse.Namespace:
    load_env_file(PROJECT_ROOT / ".env")
    parser = argparse.ArgumentParser(
        description="Find historical native SOL transfers near a USD target using Bitquery indexed data."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--date",
        default=os.environ.get("SOLTRAIL_DATE", "2026-04-15"),
        help="UTC date in YYYY-MM-DD format",
    )
    parser.add_argument(
        "--target-usd",
        type=float,
        default=env_float("SOLTRAIL_TARGET_USD", 200.0),
        help="Target transfer value in USD",
    )
    parser.add_argument(
        "--tolerance-pct",
        type=float,
        default=env_float("SOLTRAIL_TOLERANCE_PCT", 7.5),
        help="Allowed percentage deviation around the target SOL value",
    )
    parser.add_argument(
        "--bitquery-token",
        default=os.environ.get("BITQUERY_TOKEN"),
        help="Bitquery access token. You can also set BITQUERY_TOKEN in .env.",
    )
    parser.add_argument(
        "--bitquery-endpoint",
        default=os.environ.get("BITQUERY_ENDPOINT", BITQUERY_GRAPHQL_URL),
        help="Bitquery GraphQL endpoint",
    )
    parser.add_argument(
        "--sol-price-usd",
        type=float,
        default=env_float("SOLTRAIL_SOL_PRICE_USD", None),
        help="Override the historical SOL/USD price instead of auto-fetching it",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("SOLTRAIL_OUTPUT"),
        help="Output JSON path. Defaults to ./matches_<date>_bitquery.json",
    )
    parser.add_argument(
        "--max-results",
        type=int,
        default=env_int("SOLTRAIL_MAX_RESULTS", 10),
        help="Maximum number of matching transfers to keep in the JSON output",
    )
    parser.add_argument(
        "--query-limit",
        type=int,
        default=env_int("SOLTRAIL_QUERY_LIMIT", None),
        help="Maximum Bitquery transfer rows to request per time window",
    )
    parser.add_argument(
        "--local-window-start",
        default=os.environ.get("SOLTRAIL_LOCAL_WINDOW_START", "11:45:00"),
        help="Preferred local start time in HH:MM or HH:MM:SS",
    )
    parser.add_argument(
        "--local-window-end",
        default=os.environ.get("SOLTRAIL_LOCAL_WINDOW_END", "11:47:59"),
        help="Preferred local end time in HH:MM or HH:MM:SS",
    )
    parser.add_argument(
        "--timezone-offsets",
        default=os.environ.get(
            "SOLTRAIL_TIMEZONE_OFFSETS",
            ",".join(str(value) for value in DEFAULT_TIMEZONE_OFFSETS),
        ),
        help="Ordered UTC hour offsets to try for the local time window, for example 0,3,1,-1",
    )
    parser.add_argument(
        "--include-non-pure-transfers",
        action=argparse.BooleanOptionalAction,
        default=env_bool("SOLTRAIL_INCLUDE_NON_PURE_TRANSFERS", False),
        help="Include close_account, unwrap, and other non-pure native SOL movements "
        "instead of keeping only direct system transfers.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=env_float("SOLTRAIL_TIMEOUT", 30.0),
        help="HTTP timeout in seconds",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=env_int("SOLTRAIL_MAX_RETRIES", 4),
        help="Retry count for HTTP calls",
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    verbosity.add_argument("-q", "--quiet", action="store_true", help="Only log warnings and errors")
    return parser.parse_args()


def configure_logging(verbose: bool, quiet: bool) -> None:
    level = logging.WARNING if quiet else logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="[%(levelname)s] %(message)s", stream=sys.stderr)


def parse_utc_day(date_text: str) -> tuple[dt.date, dt.datetime, dt.datetime]:
    day = dt.date.fromisoformat(date_text)
    start = dt.datetime.combine(day, dt.time.min, tzinfo=UTC)
    end = start + dt.timedelta(days=1)
    return day, start, end


def parse_clock_time(value: str) -> dt.time:
    text = value.strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return dt.datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    raise SystemExit(f"Invalid clock time: {value!r}. Use HH:MM or HH:MM:SS.")


def parse_timezone_offsets(value: str) -> list[int]:
    offsets: list[int] = []
    for part in value.split(","):
        stripped = part.strip()
        if not stripped:
            continue
        try:
            offset = int(stripped)
        except ValueError as exc:
            raise SystemExit(
                f"Invalid timezone offset: {stripped!r}. Use comma-separated integer hours."
            ) from exc
        if offset < -12 or offset > 14:
            raise SystemExit(f"Timezone offset out of supported range: {offset}. Use values from -12 to 14.")
        if offset not in offsets:
            offsets.append(offset)
    if not offsets:
        raise SystemExit("At least one timezone offset is required.")
    return offsets


def format_timezone_offset(offset_hours: int) -> str:
    if offset_hours == 0:
        return "UTC"
    sign = "+" if offset_hours > 0 else "-"
    return f"UTC{sign}{abs(offset_hours)}"


def build_search_windows(
    day: dt.date,
    local_start: dt.time,
    local_end: dt.time,
    timezone_offsets: list[int],
) -> list[SearchWindow]:
    windows: list[SearchWindow] = []
    for offset_hours in timezone_offsets:
        timezone = dt.timezone(dt.timedelta(hours=offset_hours))
        local_start_dt = dt.datetime.combine(day, local_start, tzinfo=timezone)
        local_end_dt = dt.datetime.combine(day, local_end, tzinfo=timezone)
        if local_end_dt < local_start_dt:
            local_end_dt += dt.timedelta(days=1)
        windows.append(
            SearchWindow(
                timezone_offset_hours=offset_hours,
                timezone_label=format_timezone_offset(offset_hours),
                local_start=local_start_dt,
                local_end=local_end_dt,
                utc_start=local_start_dt.astimezone(UTC),
                utc_end=local_end_dt.astimezone(UTC),
            )
        )
    return windows


def isoformat_utc(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return dt.datetime.fromtimestamp(timestamp, tz=UTC).isoformat().replace("+00:00", "Z")


def isoformat_datetime(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def safe_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return float(stripped)
        except ValueError:
            return None
    return None


def safe_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().casefold()


def fetch_historical_sol_price(
    day: dt.date,
    override_price: float | None,
    timeout: float,
    max_retries: int,
) -> tuple[float, str]:

    if override_price is not None:
        return override_price, "manual"

    http = HttpJsonClient(timeout=timeout, max_retries=max_retries)
    coingecko_query = urllib.parse.urlencode({"date": day.strftime("%d-%m-%Y"), "localization": "false"})
    coingecko_url = f"{COINGECKO_HISTORY_URL}?{coingecko_query}"
    try:
        data = http.get_json(coingecko_url)
        price = float(data["market_data"]["current_price"]["usd"])
        return price, "coingecko"
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        log.warning("CoinGecko price lookup failed (%s); trying CryptoCompare", exc)

    day_end_timestamp = int(dt.datetime.combine(day, dt.time.max, tzinfo=UTC).timestamp())
    cryptocompare_query = urllib.parse.urlencode(
        {"fsym": "SOL", "tsym": "USD", "limit": 1, "toTs": day_end_timestamp}
    )
    cryptocompare_url = f"{CRYPTOCOMPARE_HISTORY_URL}?{cryptocompare_query}"
    data = http.get_json(cryptocompare_url)
    rows = data.get("Data", {}).get("Data", [])
    if not rows:
        raise RuntimeError(
            "Could not fetch historical SOL price automatically. Use --sol-price-usd to set it manually."
        )
    return float(rows[-1]["close"]), "cryptocompare"


def build_server_filtered_query(
    window_start: dt.datetime,
    window_end: dt.datetime,
    min_sol: float,
    max_sol: float,
    limit_count: int,
    currency_clause: str,
) -> str:
    since = isoformat_datetime(window_start)
    till = isoformat_datetime(window_end)
    return f"""
{{
  solana {{
    transfers(
      time: {{since: "{since}", till: "{till}"}}
      success: {{is: true}}
      amount: {{gt: {min_sol:.12f}, lt: {max_sol:.12f}}}
      currency: {{{currency_clause}}}
      options: {{asc: "block.timestamp.time", limit: {limit_count}}}
    ) {{
      block {{
        height
        timestamp {{
          time(format: "%Y-%m-%dT%H:%M:%SZ")
          unixtime
        }}
      }}
      transaction {{
        signature
        success
        feePayer
        signer
        instructionsCount
        innerInstructionsCount
        accountsCount
      }}
      currency {{
        address
        name
        symbol
        decimals
        tokenType
      }}
      amount
      transferType
      instruction {{
        external
        callPath
        program {{
          id
          name
          parsedName
          parsed
        }}
        action {{
          type
          name
        }}
        externalProgram {{
          id
          name
          parsedName
          parsed
        }}
        externalAction {{
          type
          name
        }}
      }}
      sender {{
        address
      }}
      receiver {{
        address
      }}
    }}
  }}
}}
""".strip()


def extract_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    solana = data.get("solana")
    if not isinstance(solana, dict):
        return []
    rows = solana.get("transfers")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def normalize_transfer_row(row: dict[str, Any]) -> dict[str, Any] | None:
    block = row.get("block") or {}
    timestamp = block.get("timestamp") or {}
    transaction = row.get("transaction") or {}
    currency = row.get("currency") or {}
    instruction = row.get("instruction") or {}
    instruction_program = instruction.get("program") or {}
    instruction_action = instruction.get("action") or {}
    instruction_external_program = instruction.get("externalProgram") or {}
    instruction_external_action = instruction.get("externalAction") or {}
    amount = safe_float(row.get("amount"))
    if amount is None:
        return None
    return {
        "signature": transaction.get("signature"),
        "block_time": timestamp.get("time") or isoformat_utc(timestamp.get("unixtime")),
        "block_height": block.get("height"),
        "amount_sol": amount,
        "amount_usd_from_api": None,
        "transaction": {
            "success": transaction.get("success"),
            "fee_payer": transaction.get("feePayer"),
            "signer": transaction.get("signer"),
            "instructions_count": transaction.get("instructionsCount"),
            "inner_instructions_count": transaction.get("innerInstructionsCount"),
            "accounts_count": transaction.get("accountsCount"),
        },
        "transfer_type": row.get("transferType"),
        "source": (row.get("sender") or {}).get("address"),
        "destination": (row.get("receiver") or {}).get("address"),
        "currency": {
            "name": currency.get("name"),
            "symbol": currency.get("symbol"),
            "fungible": None,
            "mint_address": currency.get("address"),
            "decimals": currency.get("decimals"),
            "token_type": currency.get("tokenType"),
        },
        "instruction": {
            "external": instruction.get("external"),
            "call_path": instruction.get("callPath"),
            "program": {
                "id": instruction_program.get("id"),
                "name": instruction_program.get("name"),
                "parsed_name": instruction_program.get("parsedName"),
                "parsed": instruction_program.get("parsed"),
            },
            "action": {
                "type": instruction_action.get("type"),
                "name": instruction_action.get("name"),
            },
            "external_program": {
                "id": instruction_external_program.get("id"),
                "name": instruction_external_program.get("name"),
                "parsed_name": instruction_external_program.get("parsedName"),
                "parsed": instruction_external_program.get("parsed"),
            },
            "external_action": {
                "type": instruction_external_action.get("type"),
                "name": instruction_external_action.get("name"),
            },
        },
    }


def transfer_key(item: dict[str, Any]) -> tuple[Any, ...]:
    signature = item.get("signature")
    if signature:
        return (signature,)
    return (
        item.get("source"),
        item.get("destination"),
        round(float(item.get("amount_sol") or 0.0), 9),
    )


def merge_unique(target: list[dict[str, Any]], new_items: list[dict[str, Any]], max_results: int) -> int:
    known_keys = {transfer_key(item) for item in target}
    added = 0
    for item in new_items:
        key = transfer_key(item)
        if key in known_keys:
            continue
        target.append(item)
        known_keys.add(key)
        added += 1
        if len(target) >= max_results:
            break
    return added


def is_pure_system_transfer(item: dict[str, Any]) -> bool:
    # keep only direct native-SOL system transfers, no AMM/swap shape
    if normalize_text(item.get("transfer_type")) != "transfer":
        return False
    instruction = item.get("instruction") or {}
    transaction = item.get("transaction") or {}
    program = instruction.get("program") or {}
    external_program = instruction.get("external_program") or {}
    action = instruction.get("action") or {}
    external_action = instruction.get("external_action") or {}

    program_id = str(program.get("id") or "")
    external_program_id = str(external_program.get("id") or "")
    program_name = normalize_text(program.get("parsed_name") or program.get("name"))
    external_program_name = normalize_text(external_program.get("parsed_name") or external_program.get("name"))
    action_name = normalize_text(action.get("type") or action.get("name"))
    external_action_name = normalize_text(external_action.get("type") or external_action.get("name"))
    call_path = str(instruction.get("call_path") or "")
    is_external = instruction.get("external") is True

    source = item.get("source")
    signer = transaction.get("signer")
    fee_payer = transaction.get("fee_payer")
    instructions_count = safe_int(transaction.get("instructions_count"))
    inner_instructions_count = safe_int(transaction.get("inner_instructions_count"))
    accounts_count = safe_int(transaction.get("accounts_count"))

    return (
        is_external
        and "-" not in call_path
        and program_id == SYSTEM_PROGRAM_ID
        and program_name == "system"
        and action_name == "transfer"
        and external_program_id in {"", SYSTEM_PROGRAM_ID}
        and external_program_name in {"", "system"}
        and external_action_name in {"", "transfer"}
        and source is not None
        and signer == source
        and fee_payer == source
        and inner_instructions_count == 0
        and instructions_count is not None
        and instructions_count <= 4
        and accounts_count is not None
        and accounts_count <= 12
    )


def filter_rows_by_amount(
    rows: list[dict[str, Any]],
    min_sol: float,
    max_sol: float,
    include_non_pure_transfers: bool,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for row in rows:
        normalized = normalize_transfer_row(row)
        if normalized is None:
            continue
        amount = normalized["amount_sol"]
        if amount < min_sol or amount > max_sol:
            continue
        normalized["is_pure_system_transfer"] = is_pure_system_transfer(normalized)
        if not include_non_pure_transfers and not normalized["is_pure_system_transfer"]:
            continue
        matches.append(normalized)
    return matches


def annotate_matches_with_window(matches: list[dict[str, Any]], window: SearchWindow) -> list[dict[str, Any]]:
    annotated: list[dict[str, Any]] = []
    target_timezone = dt.timezone(dt.timedelta(hours=window.timezone_offset_hours))
    for item in matches:
        enriched = dict(item)
        block_time = item.get("block_time")
        block_time_local = None
        if isinstance(block_time, str) and block_time.endswith("Z"):
            block_dt = dt.datetime.fromisoformat(block_time.replace("Z", "+00:00"))
            block_time_local = block_dt.astimezone(target_timezone).isoformat()
        enriched["matched_timezone"] = window.timezone_label
        enriched["matched_timezone_offset_hours"] = window.timezone_offset_hours
        enriched["searched_local_window_start"] = window.local_start.isoformat()
        enriched["searched_local_window_end"] = window.local_end.isoformat()
        enriched["searched_utc_window_start"] = isoformat_datetime(window.utc_start)
        enriched["searched_utc_window_end"] = isoformat_datetime(window.utc_end)
        enriched["block_time_in_matched_timezone"] = block_time_local
        annotated.append(enriched)
    return annotated


def score_and_sort_results(results: list[dict[str, Any]], price_usd: float, target_usd: float) -> None:
    for item in results:
        amount_sol = safe_float(item.get("amount_sol"))
        amount_usd = round(amount_sol * price_usd, 6) if amount_sol is not None else None
        item["amount_usd_estimated"] = amount_usd
        if amount_usd is None:
            item["usd_distance_abs"] = None
            item["usd_distance_pct"] = None
            continue
        usd_distance_abs = abs(amount_usd - target_usd)
        item["usd_distance_abs"] = round(usd_distance_abs, 6)
        item["usd_distance_pct"] = round((usd_distance_abs / target_usd) * 100.0, 6) if target_usd else None
    results.sort(
        key=lambda item: (
            item.get("usd_distance_abs") is None,
            item.get("usd_distance_abs") if item.get("usd_distance_abs") is not None else float("inf"),
            item.get("block_time") or "",
            item.get("signature") or "",
        )
    )
    for index, item in enumerate(results, start=1):
        item["closeness_rank"] = index
        item["is_closest_match"] = index == 1
        item["is_top_3_closest"] = index <= 3


def fetch_window_matches(
    client: BitqueryClient,
    window: SearchWindow,
    min_sol: float,
    max_sol: float,
    include_non_pure_transfers: bool,
    max_results: int,
    query_limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    query_text = build_server_filtered_query(
        window_start=window.utc_start,
        window_end=window.utc_end,
        min_sol=min_sol,
        max_sol=max_sol,
        limit_count=query_limit,
        currency_clause=NATIVE_SOL_CURRENCY_SELECTOR,
    )
    rows = extract_rows(client.query(query_text))
    matches = filter_rows_by_amount(rows, min_sol, max_sol, include_non_pure_transfers)
    unique_matches: list[dict[str, Any]] = []
    merge_unique(unique_matches, matches, max_results)
    summary: dict[str, Any] = {
        "query": "native_sol_transfers_by_time_and_amount",
        "rows_seen": len(rows),
        "query_limit": query_limit,
        "matches_found": len(unique_matches),
        "raw_matches_found": len(matches),
        "status": "ok",
    }
    return unique_matches, summary


def summarize_failed_window(window: SearchWindow, query_limit: int, error: str) -> dict[str, Any]:
    return {
        "query": "native_sol_transfers_by_time_and_amount",
        "status": "failed",
        "error": error,
        "rows_seen": 0,
        "matches_found": 0,
        "query_limit": query_limit,
        "timezone": window.timezone_label,
        "timezone_offset_hours": window.timezone_offset_hours,
        "local_window_start": window.local_start.isoformat(),
        "local_window_end": window.local_end.isoformat(),
        "utc_window_start": isoformat_datetime(window.utc_start),
        "utc_window_end": isoformat_datetime(window.utc_end),
    }


def log_match_preview(results: list[dict[str, Any]]) -> None:
    for index, item in enumerate(results, start=1):
        amount_sol = item.get("amount_sol") or 0.0
        amount_usd = item.get("amount_usd_estimated") or item.get("amount_usd_from_api")
        amount_usd_text = f" | ${amount_usd:.2f}" if isinstance(amount_usd, (int, float)) else ""
        usd_distance_abs = item.get("usd_distance_abs")
        usd_distance_text = f" | Δ${usd_distance_abs:.2f}" if isinstance(usd_distance_abs, (int, float)) else ""
        block_label = item.get("block_height")
        timezone_label = item.get("matched_timezone") or "UTC"
        local_block_time = item.get("block_time_in_matched_timezone") or "-"
        prefix = f"best {index}" if index <= 3 else f"match {index}"
        log.info(
            "[%s] %s | %s local %s | block %s | %.9f SOL%s%s | %s | %s -> %s",
            prefix,
            item.get("block_time"),
            timezone_label,
            local_block_time,
            block_label,
            amount_sol,
            amount_usd_text,
            usd_distance_text,
            item.get("signature"),
            item.get("source"),
            item.get("destination"),
        )


def validate_args(args: argparse.Namespace) -> None:
    if not args.bitquery_token or args.bitquery_token.strip().casefold() in PLACEHOLDER_BITQUERY_TOKENS:
        raise SystemExit("Bitquery token is required. Set BITQUERY_TOKEN in .env or pass --bitquery-token.")
    if args.target_usd <= 0:
        raise SystemExit("--target-usd must be > 0")
    if args.tolerance_pct <= 0:
        raise SystemExit("--tolerance-pct must be > 0")
    if args.max_results <= 0:
        raise SystemExit("--max-results must be > 0")
    if args.query_limit is not None and args.query_limit <= 0:
        raise SystemExit("--query-limit must be > 0")


def main() -> int:
    args = parse_args()
    configure_logging(args.verbose, args.quiet)
    validate_args(args)

    day, day_start, day_end = parse_utc_day(args.date)
    local_window_start = parse_clock_time(args.local_window_start)
    local_window_end = parse_clock_time(args.local_window_end)
    timezone_offsets = parse_timezone_offsets(args.timezone_offsets)
    search_windows = build_search_windows(day, local_window_start, local_window_end, timezone_offsets)

    price_usd, price_source = fetch_historical_sol_price(
        day=day,
        override_price=args.sol_price_usd,
        timeout=args.timeout,
        max_retries=args.max_retries,
    )
    target_sol = args.target_usd / price_usd
    tolerance_fraction = args.tolerance_pct / 100.0
    min_sol = target_sol * (1.0 - tolerance_fraction)
    max_sol = target_sol * (1.0 + tolerance_fraction)
    query_limit = args.query_limit or max(args.max_results * 20, 200)
    output_path = args.output or os.path.abspath(f"matches_{args.date}_bitquery.json")

    log.info(f"Date: {args.date} UTC")
    log.info("Indexed source: Bitquery")
    log.info(f"Endpoint: {args.bitquery_endpoint}")
    log.info(f"SOL/USD source: {price_source}")
    log.info(f"Historical SOL/USD: {price_usd:.8f}")
    log.info(f"Target: ${args.target_usd:.2f} ~= {target_sol:.9f} SOL")
    log.info(f"Match range: {min_sol:.9f} SOL .. {max_sol:.9f} SOL")
    log.info(f"Query limit: {query_limit}")
    log.info(f"Preferred local window: {local_window_start.isoformat()} .. {local_window_end.isoformat()}")
    log.info(f"Timezone search order: {', '.join(format_timezone_offset(offset) for offset in timezone_offsets)}")
    log.info(f"Pure transfers only: {not args.include_non_pure_transfers}")

    client = BitqueryClient(
        token=args.bitquery_token,
        endpoint=args.bitquery_endpoint,
        timeout=args.timeout,
        max_retries=args.max_retries,
    )

    saved_results: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    started = time.time()
    selected_window: SearchWindow | None = None

    for window in search_windows:
        log.info(
            "Trying local window: %s | %s .. %s | UTC %s .. %s",
            window.timezone_label,
            window.local_start.strftime("%Y-%m-%d %H:%M:%S %z"),
            window.local_end.strftime("%Y-%m-%d %H:%M:%S %z"),
            isoformat_datetime(window.utc_start),
            isoformat_datetime(window.utc_end),
        )
        try:
            matches, summary = fetch_window_matches(
                client=client,
                window=window,
                min_sol=min_sol,
                max_sol=max_sol,
                include_non_pure_transfers=args.include_non_pure_transfers,
                max_results=args.max_results,
                query_limit=query_limit,
            )
        except Exception as exc:
            attempts.append(summarize_failed_window(window, query_limit, str(exc)))
            log.warning(f"Query failed: {exc}")
            continue

        annotated_matches = annotate_matches_with_window(matches, window)
        summary.update(
            {
                "timezone": window.timezone_label,
                "timezone_offset_hours": window.timezone_offset_hours,
                "local_window_start": window.local_start.isoformat(),
                "local_window_end": window.local_end.isoformat(),
                "utc_window_start": isoformat_datetime(window.utc_start),
                "utc_window_end": isoformat_datetime(window.utc_end),
            }
        )
        attempts.append(summary)
        log.info(f"Query finished: rows={summary['rows_seen']} | matches={summary['matches_found']}")

        if annotated_matches:
            saved_results = annotated_matches
            selected_window = window
            break

    score_and_sort_results(saved_results, price_usd, args.target_usd)

    result_payload = {
        "date": args.date,
        "indexed_source": "bitquery",
        "bitquery_endpoint": args.bitquery_endpoint,
        "price_source": price_source,
        "sol_price_usd": price_usd,
        "target_usd": args.target_usd,
        "target_sol": target_sol,
        "tolerance_pct": args.tolerance_pct,
        "min_sol": min_sol,
        "max_sol": max_sol,
        "time_range": {
            "start_time": isoformat_datetime(day_start),
            "end_time_exclusive": isoformat_datetime(day_end),
        },
        "preferred_local_window": {
            "start": local_window_start.isoformat(),
            "end": local_window_end.isoformat(),
            "timezone_offsets_tried": timezone_offsets,
        },
        "pure_transfers_only": not args.include_non_pure_transfers,
        "selected_time_window": {
            "timezone": selected_window.timezone_label,
            "timezone_offset_hours": selected_window.timezone_offset_hours,
            "local_start": selected_window.local_start.isoformat(),
            "local_end": selected_window.local_end.isoformat(),
            "utc_start": isoformat_datetime(selected_window.utc_start),
            "utc_end": isoformat_datetime(selected_window.utc_end),
        }
        if selected_window
        else None,
        "scan_summary": {
            "queries_attempted": attempts,
            "saved_results": len(saved_results),
            "scan_elapsed_seconds": round(time.time() - started, 2),
        },
        "results": saved_results,
    }

    with open(output_path, "w", encoding="utf-8") as output_file:
        json.dump(result_payload, output_file, ensure_ascii=False, indent=2)

    log.info(f"Output written to: {output_path}")
    log.info(f"Results saved: {len(saved_results)}")
    if saved_results:
        log_match_preview(saved_results)
    else:
        log.info("No matching transfers were found.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit("Interrupted by user")
