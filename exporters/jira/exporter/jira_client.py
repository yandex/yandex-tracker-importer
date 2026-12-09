import base64
import logging
import os
import platform
import time
from typing import Any, Dict, Iterator, Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)


class SimpleJiraClient:
    """Thin REST API client of Jira Server and Data Center.

    `base_url` is the address of the instance, for example ``https://jira.example.com`` or
    ``https://example.com/jira``. Authentication is a personal access token (Jira 8.14 and later) or a login and a
    password. A request is retried on 408, 429 and 5xx; 429 waits for ``Retry-After`` when it is given.
    """

    PAGE_SIZE = 100
    # an error page of a proxy is HTML: its text is cut in messages
    _ERROR_TEXT_LIMIT = 300

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        login: Optional[str] = None,
        password: Optional[str] = None,
        max_retries: int = 3,
        retry_delay: float = 2.0,
        backoff_factor: float = 2.0,
        rate_limit_retry_after: float = 10.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.backoff_factor = backoff_factor
        self.rate_limit_retry_after = rate_limit_retry_after

        if token:
            authorization = f"Bearer {token}"
        elif login and password is not None:
            authorization = "Basic " + base64.b64encode(f"{login}:{password}".encode("utf-8")).decode("ascii")
        else:
            raise ValueError("A token or a login and a password of Jira are required")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "Authorization": authorization,
            # internal APIs of Jira reject requests without it
            "X-Atlassian-Token": "no-check",
            "User-Agent": f"SimpleJiraClient/{platform.system()}",
        })

    @staticmethod
    def _should_retry(status_code: int) -> bool:
        return status_code in (408, 429) or status_code >= 500

    def _get_retry_after(self, response: requests.Response) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return float(retry_after)
            except (ValueError, TypeError):
                pass
        if response.status_code == 429:
            return self.rate_limit_retry_after
        return self.retry_delay

    def _make_request(
        self, method: str, url: str, params: Optional[Dict[str, Any]] = None, json: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        retry_count = 0
        current_delay = self.retry_delay

        while retry_count <= self.max_retries:
            try:
                response = self.session.request(method=method, url=url, params=params, json=json, timeout=60)

                if response.status_code < 400:
                    return response

                if not self._should_retry(response.status_code) or retry_count >= self.max_retries:
                    response.raise_for_status()

                wait_time = self._get_retry_after(response) if response.status_code == 429 else current_delay
                logger.warning(
                    f"Request failed with status {response.status_code}. "
                    f"Retrying in {wait_time} seconds... (Attempt {retry_count + 1}/{self.max_retries})"
                )
                time.sleep(wait_time)
                if response.status_code != 429:
                    current_delay *= self.backoff_factor
                retry_count += 1

            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                is_connection_error = type(e) is requests.exceptions.ConnectionError
                error_type = "Connection" if is_connection_error else "Timeout"
                error_msg = "Connection error" if is_connection_error else "Request timeout"

                if retry_count >= self.max_retries:
                    raise Exception(f"{error_type} failed after {self.max_retries} retries")

                logger.exception(
                    f"{error_msg}. "
                    f"Retrying in {current_delay} seconds... (Attempt {retry_count + 1}/{self.max_retries})"
                )
                time.sleep(current_delay)
                current_delay *= self.backoff_factor
                retry_count += 1

            except requests.exceptions.HTTPError:
                raise

            except requests.exceptions.RequestException as e:
                raise Exception(f"Request failed: {str(e)}") from e

        raise Exception(f"Request failed after {self.max_retries} retries")

    def _build_url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    def get(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """GET of a path from the address of the instance, for example ``rest/api/2/myself``."""
        return self._request("GET", endpoint, params=params)

    def post(self, endpoint: str, body: Dict[str, Any]) -> Any:
        """POST of a JSON body; only reading methods of the API are called this way."""
        return self._request("POST", endpoint, json=body)

    def _request(self, method: str, endpoint: str, params: Optional[Dict[str, Any]] = None, json: Optional[Dict[str, Any]] = None) -> Any:
        url = self._build_url(endpoint)
        try:
            response = self._make_request(method, url, params=params, json=json)
            if not response.content:
                return None
            return response.json()
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code
            if status_code == 401:
                raise JiraApiError(status_code, f"Unauthorized: check the Jira token or password. URL: {url}") from e
            raise JiraApiError(status_code, f"HTTP Error {status_code}: {_error_text(e.response)}. URL: {url}") from e
        except requests.exceptions.JSONDecodeError as e:
            raise Exception(f"Failed to decode JSON response: {str(e)}. URL: {url}") from e

    def get_pages(
        self, endpoint: str, items_key: str, params: Optional[Dict[str, Any]] = None, page_size: Optional[int] = None,
    ) -> Iterator[Any]:
        """Items of a paged collection via ``startAt``/``maxResults``. The end of a collection is ``isLast`` (Agile
        API), the ``total`` (REST API) or an empty page: the server may cut ``maxResults``."""
        params = params or {}
        start = 0
        while True:
            page = self.get(endpoint, params={**params, "startAt": start, "maxResults": page_size or self.PAGE_SIZE}) or {}
            items = page.get(items_key) or []
            yield from items
            start += len(items)
            if not items or page.get("isLast") is True:
                break
            total = page.get("total")
            if isinstance(total, int) and start >= total:
                break

    def search_page(self, body: Dict[str, Any], start: int = 0, page_size: Optional[int] = None) -> Dict[str, Any]:
        """A page of a JQL search with ``issues`` and ``total``; the search is a POST: a list of fields does not fit
        into an URL."""
        return self.post("rest/api/2/search", {**body, "startAt": start, "maxResults": page_size or self.PAGE_SIZE}) or {}

    def attachment_url(self, attachment_id: str, filename: str) -> str:
        """Address of the content of an attachment; the address in the API is built from the base URL of the instance,
        which may differ from the address the exporter works with."""
        return self._build_url(f"secure/attachment/{quote(str(attachment_id))}/{quote(filename)}")

    def download_file(self, url: str, file_path: str, expected_size: Optional[int] = None) -> None:
        """Downloads a file through a temporary file; the size is checked against `Content-Length` and
        `expected_size`. Network errors, 408, 429, 5xx and an incomplete body are retried."""
        headers = {"Accept-Encoding": "identity", "Accept": "*/*"}
        part_path = file_path + ".part"
        delay = self.retry_delay
        for attempt in range(self.max_retries + 1):
            rate_limited = False
            try:
                with self.session.get(url, headers=headers, stream=True, timeout=60) as response:
                    if self._should_retry(response.status_code):
                        rate_limited = response.status_code == 429
                        raise RetryableDownloadError(f"status {response.status_code}", response)
                    if response.status_code >= 400:
                        raise DownloadError(f"status {response.status_code}")
                    written = 0
                    with open(part_path, "wb") as f:
                        for chunk in response.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)
                                written += len(chunk)
                    # Content-Length of an encoded body differs from the number of decoded bytes
                    content_length = None if response.headers.get("Content-Encoding") else response.headers.get("Content-Length")
                    for expected in (content_length, expected_size):
                        if expected is not None and written != int(expected):
                            raise RetryableDownloadError(f"{written} of {expected} bytes received")
                os.replace(part_path, file_path)
                return
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError,
                requests.exceptions.Timeout,
                RetryableDownloadError,
            ) as e:
                if attempt >= self.max_retries:
                    raise DownloadError(f"Download failed after {self.max_retries + 1} attempts: {_describe(e)}") from None
                # 429 waits for Retry-After and does not grow the backoff, as in _make_request
                wait_time = self._get_retry_after(e.response) if rate_limited else delay
                logger.warning(f"Download failed: {_describe(e)}. Retrying in {wait_time} seconds")
                time.sleep(wait_time)
                if not rate_limited:
                    delay *= self.backoff_factor
            except requests.exceptions.RequestException as e:
                raise DownloadError(f"Download failed: {_describe(e)}") from None
            finally:
                if os.path.exists(part_path):
                    os.remove(part_path)


def _error_text(response: requests.Response) -> str:
    """Messages of a JSON error of the API (``errorMessages`` and ``errors``), else the beginning of the body."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:SimpleJiraClient._ERROR_TEXT_LIMIT]
    if isinstance(body, dict):
        messages = [str(m) for m in body.get("errorMessages") or []]
        messages += [f"{k}: {v}" for k, v in (body.get("errors") or {}).items()] if isinstance(body.get("errors"), dict) else []
        if messages:
            return "; ".join(messages)
        if body.get("message"):
            return str(body["message"])
    return response.text[:SimpleJiraClient._ERROR_TEXT_LIMIT]


def _describe(error: Exception) -> str:
    return str(error) if isinstance(error, RetryableDownloadError) else type(error).__name__


class JiraApiError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


class RetryableDownloadError(Exception):
    def __init__(self, message: str, response: Optional[requests.Response] = None):
        super().__init__(message)
        self.response = response


class DownloadError(Exception):
    pass
