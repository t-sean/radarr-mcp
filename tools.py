import logging
import math
import requests
import os
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

RADARR_URL = os.getenv("RADARR_URL", "http://localhost:7878")
RADARR_API_KEY = os.getenv("RADARR_API_KEY")


def _timeout_setting(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive finite number of seconds") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number of seconds")
    return value


RADARR_CONNECT_TIMEOUT = _timeout_setting("RADARR_CONNECT_TIMEOUT", "3.05")
RADARR_READ_TIMEOUT = _timeout_setting("RADARR_READ_TIMEOUT", "20")

mcp = FastMCP("radarr-mcp")


def _api_error(endpoint: str, message: str, method: str) -> ToolError:
    detail = f"Radarr {endpoint}: {message}"
    if method.upper() not in ("GET", "HEAD"):
        detail += " The operation may have been applied; check Radarr before retrying."
    logging.error("%s", detail)
    return ToolError(detail)


def _make_api_request(endpoint: str, method: str = "GET", **kwargs) -> dict | list:
    """Make API request with consistent error handling."""
    try:
        response = requests.request(
            method,
            f"{RADARR_URL}/api/v3/{endpoint}",
            headers={"X-Api-Key": RADARR_API_KEY},
            timeout=(RADARR_CONNECT_TIMEOUT, RADARR_READ_TIMEOUT),
            **kwargs
        )
        response.raise_for_status()
    except requests.exceptions.Timeout:
        raise _api_error(endpoint, "request timed out", method) from None
    except requests.exceptions.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "unknown"
        raise _api_error(endpoint, f"HTTP {status}", method) from None
    except requests.exceptions.RequestException:
        raise _api_error(endpoint, "connection or request failed", method) from None

    if response.status_code == 204 or not response.content:
        if method.upper() in ("GET", "HEAD"):
            raise _api_error(endpoint, "empty response", method)
        return {"success": True}

    try:
        result = response.json()
    except ValueError:
        raise _api_error(endpoint, "invalid JSON response", method) from None
    if not isinstance(result, (dict, list)):
        raise _api_error(endpoint, "unexpected JSON response", method)
    return result


def _expect_object(value: dict | list, endpoint: str, method: str = "GET") -> dict:
    if not isinstance(value, dict):
        raise _api_error(endpoint, "expected a JSON object", method)
    return value


def _expect_list(value: dict | list, endpoint: str) -> list:
    if not isinstance(value, list):
        raise _api_error(endpoint, "expected a JSON array", "GET")
    return value

@mcp.tool()
def lookup_movie(title: str) -> list[dict]:
    """Search for a movie by title. Returns a list of candidates with key fields to help identify the correct movie, including whether it's already in the Radarr library."""
    logging.info(f"Looking up movie '{title}'...")
    result = _expect_list(_make_api_request("movie/lookup", params={"term": title}), "movie/lookup")
    
    if not result:
        logging.info(f"No results found for '{title}'.")
        return []
    
    logging.info(f"Found {len(result)} result(s) for '{title}'.")
    return [
        {
            "radarrId": m.get("id"),
            "tmdbId": m.get("tmdbId"),
            "title": m.get("title"),
            "year": m.get("year"),
            "inLibrary": m.get("id") is not None,
            "movieFileId": m.get("movieFile", {}).get("id") if m.get("movieFile") else None
        }
        for m in result[:10]
    ]

@mcp.tool()
def search_movie(radarr_id: int) -> dict:
    """Trigger a search for a movie in Radarr by its Radarr ID. This is useful for replacing movies"""
    logging.info(f"Triggering search for movie ID '{radarr_id}'...")
    response = _expect_object(_make_api_request("command", method="POST", json={
        "name": "MoviesSearch",
        "movieIds": [radarr_id]
    }), "command", "POST")
    if "status" not in response:
        raise _api_error("command", "response has no status", "POST")
    status = f"Search command {response.get('id', 'unknown')} for movie ID {radarr_id} is {response.get('status', 'unknown')}"
    logging.info(status)
    return {"status": status}

@mcp.tool()
def get_download_queue(page: int) -> dict:
    """Get the current download queue from Radarr. Use this to find broken or stalled downloads. Results are paginated."""
    logging.info("Fetching download queue...")
    queue = _expect_object(_make_api_request("queue", params={"page": page}), "queue")
    records = queue.get("records")
    if not isinstance(records, list):
        raise _api_error("queue", "expected a records array", "GET")
    logging.info(f"Found {len(records)} item(s) in the download queue.")
    return {
        "page": queue.get("page"),
        "pageSize": queue.get("pageSize"),
        "totalRecords": queue.get("totalRecords"),
        "records": [
            {
                "queueId": r.get("id"),
                "movieId": r.get("movieId"),
                "title": r.get("title"),
                "status": r.get("status"),
                "trackedDownloadStatus": r.get("trackedDownloadStatus"),
                "errorMessage": r.get("errorMessage"),
            }
            for r in records
        ],
    }

@mcp.tool()
def clear_download_queue_items(queue_ids: list[int], blocklist: bool = False, skipRedownload: bool = False) -> dict:
    """"Remove items from the download queue by their queue IDs. Optionally block the items and/or skip redownload."""
    logging.info(f"Deleting queue item ID '{queue_ids}'...")
    response = _make_api_request(f"queue", method="DELETE", json={"ids": queue_ids}, params={
        "blocklist": blocklist,
        "skipRedownload": skipRedownload,
        "removeFromClient": True
    })
    return _expect_object(response, "queue", "DELETE")

@mcp.tool()
def lookup_movie_file(moviefile_id: int) -> dict:
    """Lookup a MovieFile in Radarr by its MovieFile ID."""
    logging.info(f"Looking up MovieFile ID '{moviefile_id}'...")
    endpoint = f"moviefile/{moviefile_id}"
    moviefile = _expect_object(_make_api_request(endpoint), endpoint)
    quality_obj = moviefile.get("quality", {})
    quality_name = quality_obj.get("quality", {}).get("name") if isinstance(quality_obj, dict) else None
    return {
        "movieFileId": moviefile.get("id"),
        "movieId": moviefile.get("movieId"),
        "quality": quality_name,
        "dateAdded": moviefile.get("dateAdded"),
        "qualityCutoffNotMet": moviefile.get("qualityCutoffNotMet", False),
    }

@mcp.tool()
def delete_movie_file(moviefile_id: int) -> dict:
    """Delete a MovieFile from Radarr by its MovieFile ID."""
    logging.info(f"Deleting MovieFile ID '{moviefile_id}'...")
    status = _make_api_request(f"moviefile/{moviefile_id}",method="DELETE")
    return _expect_object(status, f"moviefile/{moviefile_id}", "DELETE")

@mcp.tool()
def get_quality_profiles() -> list[dict]:
    """Get all quality profiles from Radarr."""
    logging.info("Fetching quality profiles...")
    profiles = _expect_list(_make_api_request("qualityprofile"), "qualityprofile")
    return [
        {
            "id": p.get("id"),
            "name": p.get("name"),
            "cutoff": p.get("cutoff"),
            "upgradeAllowed": p.get("upgradeAllowed"),
        }
        for p in profiles
    ]

@mcp.tool()
def update_movie_quality(radarr_id: int, quality_profile_id: int) -> dict:
    """Update the quality profile of a movie in Radarr."""
    logging.info(f"Updating quality profile for movie ID '{radarr_id}' to profile ID '{quality_profile_id}'...")
    endpoint = f"movie/{radarr_id}"
    movie = _expect_object(_make_api_request(endpoint), endpoint)
    movie["qualityProfileId"] = quality_profile_id
    updated_movie = _make_api_request(endpoint, method="PUT", json=movie)
    return _expect_object(updated_movie, endpoint, "PUT")