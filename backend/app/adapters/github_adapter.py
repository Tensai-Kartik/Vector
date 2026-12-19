from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import httpx
from typing import Dict, Any, List, Optional
from app.config import settings


def _parse_retry_after(headers: Any) -> Optional[float]:
    raw = headers.get("retry-after") if headers else None
    if not raw:
        return None
    raw_str = str(raw).strip()
    try:
        val = float(raw_str)
        return max(0.0, val)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, round(delta, 3))
    except Exception:
        return None


class GitHubAPIAdapter:
    """
    Authorized Direct REST API Adapter for GitHub.
    Performs safe, read-oriented operations with rate-limit handling,
    bounded timeouts, and confidential token protection.
    """

    BASE_URL = "https://api.github.com"

    def __init__(self, token: Optional[str] = None):
        self.token = token or settings.GITHUB_TOKEN

    def _get_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "VECTOR-Autonomous-Web-Operator",
        }
        if self.token:
            headers["Authorization"] = f"token {self.token}"
        return headers

    async def get_repository(self, owner: str, repo: str, timeout_seconds: float = 10.0) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/repos/{owner}/{repo}"
        timeout = httpx.Timeout(connect=min(timeout_seconds, 5.0), read=timeout_seconds, write=timeout_seconds, pool=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, headers=self._get_headers())
                retry_after = _parse_retry_after(resp.headers)
                if resp.status_code == 404:
                    return {"error": f"Repository '{owner}/{repo}' not found on GitHub.", "status_code": 404}
                if resp.status_code == 429 or (resp.status_code == 403 and "rate limit" in resp.text.lower()):
                    return {
                        "error": f"GitHub API rate limit reached (HTTP {resp.status_code}).",
                        "status_code": resp.status_code,
                        "retry_after_seconds": retry_after,
                    }
                if resp.status_code >= 400:
                    return {
                        "error": f"GitHub API error HTTP {resp.status_code}",
                        "status_code": resp.status_code,
                        "retry_after_seconds": retry_after,
                    }
                data = resp.json()
                return {
                    "status_code": resp.status_code,
                    "id": data.get("id"),
                    "full_name": data.get("full_name"),
                    "description": data.get("description"),
                    "stars": data.get("stargazers_count"),
                    "forks": data.get("forks_count"),
                    "open_issues": data.get("open_issues_count"),
                    "language": data.get("language"),
                    "default_branch": data.get("default_branch"),
                    "html_url": data.get("html_url"),
                }
        except httpx.TimeoutException as exc:
            return {"error": f"GitHub API request timed out: {exc}", "status_code": None, "timeout": True}
        except httpx.RequestError as exc:
            return {"error": f"GitHub API network error: {exc}", "status_code": None}

    async def get_releases(self, owner: str, repo: str, limit: int = 5, timeout_seconds: float = 10.0) -> List[Dict[str, Any]]:
        url = f"{self.BASE_URL}/repos/{owner}/{repo}/releases"
        timeout = httpx.Timeout(connect=min(timeout_seconds, 5.0), read=timeout_seconds, write=timeout_seconds, pool=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(url, headers=self._get_headers())
                retry_after = _parse_retry_after(resp.headers)
                if resp.status_code == 404:
                    return [{"error": f"Releases not found for '{owner}/{repo}'", "status_code": 404}]
                if resp.status_code == 429 or (resp.status_code == 403 and "rate limit" in resp.text.lower()):
                    return [{"error": f"GitHub API rate limit reached (HTTP {resp.status_code}).", "status_code": resp.status_code, "retry_after_seconds": retry_after}]
                if resp.status_code >= 400:
                    return [{"error": f"GitHub API error HTTP {resp.status_code}", "status_code": resp.status_code, "retry_after_seconds": retry_after}]
                releases = resp.json()
                formatted = []
                for r in releases[:limit]:
                    assets = [
                        {"name": a.get("name"), "size_bytes": a.get("size"), "download_url": a.get("browser_download_url")}
                        for a in r.get("assets", [])
                    ]
                    formatted.append({
                        "id": r.get("id"),
                        "tag_name": r.get("tag_name"),
                        "name": r.get("name"),
                        "published_at": r.get("published_at"),
                        "html_url": r.get("html_url"),
                        "assets": assets,
                    })
                return formatted
        except httpx.TimeoutException as exc:
            return [{"error": f"GitHub API request timed out: {exc}", "status_code": None, "timeout": True}]
        except httpx.RequestError as exc:
            return [{"error": f"GitHub API network error: {exc}", "status_code": None}]
