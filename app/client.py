import os
import re
import shutil
import subprocess
import sys
from collections.abc import Generator
from typing import Any
from urllib.parse import urlsplit

import httpx


def service_token_headers() -> dict[str, str]:
    """Cloudflare Access service-token headers, for a server behind Access.

    Set CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET to send them with every
    request (for machines without a browser); leave both unset otherwise.
    """
    client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if bool(client_id) != bool(client_secret):
        raise SystemExit("Set both CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET, or neither.")
    if not client_id or not client_secret:
        return {}
    return {"CF-Access-Client-Id": client_id, "CF-Access-Client-Secret": client_secret}


def _is_access_login_redirect(response: httpx.Response) -> bool:
    if not response.is_redirect:
        return False
    location = response.headers.get("location", "")
    return "cloudflareaccess.com" in location or "/cdn-cgi/access/login" in location


# A line that is nothing but a JWT: the token `cloudflared access login` prints.
_JWT_LINE = re.compile(r"^\s*[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\s*$")


def _run_login(app_url: str) -> None:
    """Run `cloudflared access login`, passing its output on without the token.

    Its output goes to stderr, line by line as it comes, so the login URL shows
    up while it waits (for when no browser opens, e.g. over SSH) and nothing
    mixes with this CLI's own output. The token it prints when done is left
    out: it would end up in terminal scrollback and logs, and the CLI reads it
    from cloudflared itself afterwards.
    """
    with subprocess.Popen(["cloudflared", "access", "login", app_url], stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            if _JWT_LINE.match(line):
                line = "(token hidden)\n"
            print(line, end="", file=sys.stderr, flush=True)


class CloudflareAccessLogin(httpx.Auth):
    """Sign in to Cloudflare Access through cloudflared, when the server asks.

    A server behind Access answers a request without credentials with a
    redirect to its login page. Then this takes the user's Access token from
    cloudflared, running `cloudflared access login` (which opens the browser)
    when there is none yet or it has expired, and sends the request again with
    it. A server that is not behind Access never triggers any of this.
    """

    requires_request_body = True

    def __init__(self, base_url: str) -> None:
        parts = urlsplit(base_url)
        self.app_url = f"{parts.scheme}://{parts.netloc}"
        self.token: str | None = None

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if self.token:
            request.headers["cf-access-token"] = self.token
        response = yield request
        if not _is_access_login_redirect(response):
            return
        # First the token cloudflared already has; if the server turns that
        # down too, a fresh login.
        for fresh_login in (False, True):
            self.token = self._token(fresh_login)
            request.headers["cf-access-token"] = self.token
            response = yield request
            if not _is_access_login_redirect(response):
                return
        raise SystemExit(
            f"Cloudflare Access still refuses {self.app_url} after signing in. Is your account allowed in?"
        )

    def _token(self, fresh_login: bool) -> str:
        if not shutil.which("cloudflared"):
            raise SystemExit(
                " ".join(
                    [
                        f"{self.app_url} is behind Cloudflare Access.",
                        "Install cloudflared (e.g. `brew install cloudflared`) to sign in with your browser,",
                        "or set CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET.",
                    ]
                )
            )
        if not fresh_login and (token := self._stored_token()):
            return token
        print(f"Signing in to Cloudflare Access for {self.app_url} in your browser...", file=sys.stderr)
        _run_login(self.app_url)
        token = self._stored_token()
        if not token:
            raise SystemExit(f"Signing in to Cloudflare Access for {self.app_url} did not finish.")
        return token

    def _stored_token(self) -> str | None:
        result = subprocess.run(
            ["cloudflared", "access", "token", f"-app={self.app_url}"],
            capture_output=True,
            text=True,
            check=False,
        )
        token = result.stdout.strip()
        # A JWT; anything else is cloudflared saying there is no valid token.
        return token if result.returncode == 0 and token.count(".") == 2 else None


class BeszelClient:
    def __init__(self, base_url: str, token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        service_token = service_token_headers()
        self._client = httpx.Client(
            timeout=30.0,
            headers=service_token,
            # Without a service token, sign in through cloudflared if the server is behind Access.
            auth=None if service_token else CloudflareAccessLogin(self.base_url),
        )

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = self.token
        return headers

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._client.get(f"{self.base_url}{path}", headers=self._headers(), params=params)
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _post(self, path: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._client.post(f"{self.base_url}{path}", json=data or {}, headers=self._headers())
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _patch(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        response = self._client.patch(f"{self.base_url}{path}", json=data, headers=self._headers())
        response.raise_for_status()
        return response.json()  # type: ignore[no-any-return]

    def _delete(self, path: str) -> None:
        response = self._client.delete(f"{self.base_url}{path}", headers=self._headers())
        response.raise_for_status()

    # Authentication
    def login(self, email: str, password: str) -> str:
        response = self._client.post(
            f"{self.base_url}/api/collections/users/auth-with-password",
            json={"identity": email, "password": password},
            headers={"Content-Type": "application/json"},
        )
        response.raise_for_status()
        self.token = response.json()["token"]
        return self.token  # type: ignore[return-value]

    def auth_refresh(self) -> dict[str, Any]:
        return self._post("/api/collections/users/auth-refresh")

    def get_current_user(self) -> dict[str, Any]:
        result = self.auth_refresh()
        return result.get("record", {})  # type: ignore[no-any-return]

    # Generic collection helpers
    def list_records(
        self,
        collection: str,
        page: int = 1,
        per_page: int = 200,
        sort: str = "",
        filter_expr: str = "",
        expand: str = "",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "perPage": per_page}
        if sort:
            params["sort"] = sort
        if filter_expr:
            params["filter"] = filter_expr
        if expand:
            params["expand"] = expand
        return self._get(f"/api/collections/{collection}/records", params)

    def get_record(self, collection: str, record_id: str, expand: str = "") -> dict[str, Any]:
        params: dict[str, Any] = {}
        if expand:
            params["expand"] = expand
        return self._get(f"/api/collections/{collection}/records/{record_id}", params)

    def create_record(self, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._post(f"/api/collections/{collection}/records", data)

    def update_record(self, collection: str, record_id: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._patch(f"/api/collections/{collection}/records/{record_id}", data)

    def delete_record(self, collection: str, record_id: str) -> None:
        self._delete(f"/api/collections/{collection}/records/{record_id}")

    # Systems
    def get_systems(self, filter_expr: str = "") -> list[dict[str, Any]]:
        result = self.list_records("systems", per_page=200, filter_expr=filter_expr)
        return result.get("items", [])  # type: ignore[no-any-return]

    def get_system(self, system_id: str) -> dict[str, Any]:
        return self.get_record("systems", system_id)

    def create_system(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.create_record("systems", data)

    def update_system(self, system_id: str, data: dict[str, Any]) -> dict[str, Any]:
        return self.update_record("systems", system_id, data)

    def delete_system(self, system_id: str) -> None:
        self.delete_record("systems", system_id)

    # System Stats
    def get_system_stats(
        self,
        system_id: str,
        record_type: str = "1m",
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        result = self.list_records(
            "system_stats",
            per_page=per_page,
            sort="-created",
            filter_expr=f'system="{system_id}" && type="{record_type}"',
        )
        return result.get("items", [])  # type: ignore[no-any-return]

    # Container Stats
    def get_container_stats(
        self,
        system_id: str,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        result = self.list_records(
            "container_stats",
            per_page=per_page,
            sort="-created",
            filter_expr=f'system="{system_id}"',
        )
        return result.get("items", [])  # type: ignore[no-any-return]

    # Alerts
    def get_alerts(self, system_id: str = "") -> list[dict[str, Any]]:
        filter_expr = f'system="{system_id}"' if system_id else ""
        result = self.list_records("alerts", per_page=200, filter_expr=filter_expr, expand="system")
        return result.get("items", [])  # type: ignore[no-any-return]

    def get_alert(self, alert_id: str) -> dict[str, Any]:
        return self.get_record("alerts", alert_id, expand="system")

    def create_alert(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.create_record("alerts", data)

    def update_alert(self, alert_id: str, data: dict[str, Any]) -> dict[str, Any]:
        return self.update_record("alerts", alert_id, data)

    def delete_alert(self, alert_id: str) -> None:
        self.delete_record("alerts", alert_id)

    # Alert History
    def get_alert_history(self, per_page: int = 50) -> list[dict[str, Any]]:
        result = self.list_records("alerts_history", per_page=per_page, sort="-created")
        return result.get("items", [])  # type: ignore[no-any-return]

    # Containers
    def get_containers(self, system_id: str = "") -> list[dict[str, Any]]:
        filter_expr = f'system="{system_id}"' if system_id else ""
        result = self.list_records("containers", per_page=200, filter_expr=filter_expr)
        return result.get("items", [])  # type: ignore[no-any-return]

    def get_container_logs(self, system_id: str, container_id: str) -> str:
        result = self._get("/api/beszel/containers/logs", {"system": system_id, "container": container_id})
        return result.get("logs", "")  # type: ignore[no-any-return]

    def get_container_info(self, system_id: str, container_id: str) -> dict[str, Any]:
        return self._get("/api/beszel/containers/info", {"system": system_id, "container": container_id})

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "BeszelClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()
