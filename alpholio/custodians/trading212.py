import logging
import os
import time
import requests
import requests_cache
from datetime import datetime, timedelta
from typing import Optional, Iterable
from urllib.parse import urljoin
from base64 import b64encode

from pydantic import BaseModel, ValidationError, ConfigDict

from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    retry_if_exception,
)

from alpholio.core.models import Trade, Cashflow
from alpholio.core.types import GBP
from alpholio.custodians.base import CustodianConnector


# Define a custom retry condition for 429 errors
def is_rate_limit_error(exception):
    """Return True if the exception indicates a rate limit (429) error."""
    if isinstance(exception, requests.exceptions.HTTPError) and hasattr(
        exception, "response"
    ):
        return exception.response.status_code == 429
    if isinstance(exception, requests.exceptions.RequestException):
        return "rate limited" in str(exception).lower()
    return False


class Taxes(BaseModel):
    model_config = ConfigDict(extra="ignore")

    quantity: float


class OrderItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    fillId: int
    parentOrder: int
    ticker: str
    type: str
    status: str
    dateCreated: datetime
    dateModified: datetime
    filledQuantity: float
    fillCost: float
    filledValue: Optional[float] = None
    taxes: Optional[list[Taxes]] = None


class HistoryOrdersResponse(BaseModel):
    items: list[OrderItem]
    nextPagePath: Optional[str] = None


class TransactionItem(BaseModel):
    amount: float
    dateTime: datetime


class TransactionListResponse(BaseModel):
    items: list[TransactionItem]
    nextPagePath: Optional[str] = None


class Trading212(CustodianConnector):
    """Connector for the Trading 212 API."""

    API_BASE_URL = "https://live.trading212.com/api/v0"

    def __init__(self, name: str, api_key: str, secret_key: str | None = None):
        super().__init__(name)
        if secret_key:
            key = b64encode(f"{api_key}:{secret_key}".encode("utf-8"))
            api_key = f"Basic {key.decode('utf-8')}"
        self.headers = {"Authorization": api_key}
        self.session = requests_cache.CachedSession(
            f"trading212_{name}_cache",
            expire_after=timedelta(hours=1),
        )

    def get_cashflows(self) -> list[Cashflow]:
        return [
            Cashflow(
                amount=transaction.amount,
                currency=GBP,
                timestamp=transaction.dateTime,
                custodian=self.account_name,
            )
            for transaction in self._get_transactions()
        ]

    def get_trades(self) -> list[Trade]:
        """
        Retrieves and processes all trading transactions from the Trading 212 API,
        handling various order types, including multipart orders, and consolidating
        them into a structured list of trades.
        """
        all_orders = self._get_orders()
        if not all_orders:
            return []

        trades = []
        for order in all_orders:
            symbol = order.ticker.removesuffix("_US_EQ").removesuffix("_EQ_US")
            quantity = order.filledQuantity
            timestamp = order.dateCreated
            taxes = sum(tax.quantity for tax in order.taxes)
            price = order.filledValue or (order.fillCost - taxes)
            logging.debug(
                f"Got {self.account_name} Trade {timestamp} {symbol=} {quantity=} {price=}"
            )
            trades.append(
                Trade(
                    symbol=symbol,
                    quantity=quantity,
                    price=price,
                    currency=GBP,
                    timestamp=order.dateCreated,
                    custodian=self.account_name,
                )
            )

        return trades

    @retry(
        stop=stop_after_attempt(5),
        wait=wait_exponential(multiplier=1, min=4, max=60),
        retry=retry_if_exception_type(requests.exceptions.RequestException)
        | retry_if_exception(is_rate_limit_error),
    )
    def _make_request(self, url: str) -> requests.Response:
        """Makes a request to the Trading 212 API with retry logic and saves the response."""
        logging.info(f"Making request to Trading 212: {url}")
        response = self.session.get(url, headers=self.headers)

        # Special handling for 429 Too Many Requests errors
        if response.status_code == 429:
            reset_at = response.headers.get("x-ratelimit-reset")
            wait_time = min(60, float(reset_at) - time.time())
            logging.warning(
                f"Rate limit exceeded (429). Retrying after {wait_time}s..."
            )
            time.sleep(wait_time)
            raise requests.exceptions.RequestException("Rate limited")

        response.raise_for_status()  # Raise an exception for other bad status codes

        # Save the response to a file
        os.makedirs("responses", exist_ok=True)
        filename = url.replace("https://", "").replace("/", "_") + ".json"
        with open(os.path.join("responses", filename), "w") as f:
            f.write(response.text)

        return response

    def _get_transactions(self) -> Iterable[TransactionItem]:
        all_items: list[TransactionItem] = []
        transaction_url = f"{self.API_BASE_URL}/history/transactions"
        url = transaction_url

        while True:
            try:
                response = self._make_request(url)
                parsed_response = TransactionListResponse.model_validate_json(
                    response.text
                )
                all_items.extend(parsed_response.items)

                if parsed_response.nextPagePath is None:
                    break
                url = f"{transaction_url}?{parsed_response.nextPagePath}"

            except requests.RequestException as e:
                logging.error(f"Error fetching transactions from {url}: {e}")
                raise
            except ValidationError as e:
                logging.error(f"Failed to parse Trading 212 API response: {e}")
                raise

        return all_items

    def _get_orders(self) -> Iterable[OrderItem]:
        """
        Fetches all order history from the Trading 212 API, handling pagination,
        retries, and caching.
        """
        all_items: list[OrderItem] = []
        url = f"{self.API_BASE_URL}/equity/history/orders"

        while url:
            try:
                response = self._make_request(url)
                parsed_response = HistoryOrdersResponse.model_validate_json(
                    response.text
                )
                all_items.extend(parsed_response.items)

                if parsed_response.nextPagePath is None:
                    break
                url = urljoin(self.API_BASE_URL, parsed_response.nextPagePath)

            except requests.RequestException as e:
                logging.error(f"Error fetching orders from {url}: {e}")
                raise
            except ValidationError as e:
                logging.error(f"Failed to parse Trading 212 API response: {e}")
                raise

        return all_items
