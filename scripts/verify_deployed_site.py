"""Verify that a deployed GitHub Pages site names the newest published stable release."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

VERIFIED_PAGES = ("index.html", "releases.html", "quickstart.html")


def _load_sync_module() -> Any:
    script = Path(__file__).resolve().with_name("sync_release_site.py")
    spec = importlib.util.spec_from_file_location("sync_release_site", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _extract_markers(document: str, name: str, filename: str) -> tuple[list[str], list[str]]:
    start = f"<!-- brains:{name}:start -->"
    end = f"<!-- brains:{name}:end -->"
    start_count = document.count(start)
    end_count = document.count(end)
    if start_count == 0 or start_count != end_count:
        return [], [f"{filename}: missing or unbalanced {name} markers"]
    matches = list(re.finditer(re.escape(start) + r"(.*?)" + re.escape(end), document, re.DOTALL))
    if len(matches) != start_count:
        return [], [f"{filename}: malformed {name} markers"]
    regions: list[str] = []
    for match in matches:
        content = match.group(1)
        if "<!-- brains:" in content:
            return [], [f"{filename}: nested release markers inside {name}"]
        regions.append(content)
    return regions, []


def verify_page_contents(latest_tag: str, pages: dict[str, str]) -> list[str]:
    """Return mismatch descriptions if deployed HTML pages do not name latest_tag."""
    errors: list[str] = []
    anchor = "release-" + latest_tag.replace(".", "-")

    index_html = pages.get("index.html", "")
    summary_regions, marker_errors = _extract_markers(index_html, "release-summary", "index.html")
    errors.extend(marker_errors)
    if len(summary_regions) == 1:
        summary = summary_regions[0]
        if f"Latest release: {latest_tag}" not in summary:
            errors.append(
                f"index.html: release-summary does not name 'Latest release: {latest_tag}'"
            )
        if f'href="releases.html#{anchor}"' not in summary:
            errors.append(f"index.html: release-summary does not link to releases.html#{anchor}")
        if "No published stable release yet" in summary:
            errors.append("index.html: release-summary still shows pre-release placeholder")
    elif not marker_errors:
        errors.append("index.html: expected exactly one release-summary marker")

    releases_html = pages.get("releases.html", "")
    history_regions, marker_errors = _extract_markers(
        releases_html, "release-history", "releases.html"
    )
    errors.extend(marker_errors)
    if len(history_regions) == 1:
        history = history_regions[0]
        if f'id="{anchor}"' not in history:
            errors.append(f"releases.html: release-history missing anchor id='{anchor}'")
        if f">{latest_tag}<" not in history:
            errors.append(f"releases.html: release-history does not name {latest_tag}")
        if '<span class="release-badge">Latest release</span>' not in history:
            errors.append("releases.html: release-history missing Latest release badge")
        if "No published stable release yet" in history:
            errors.append("releases.html: release-history still shows pre-release placeholder")
    elif not marker_errors:
        errors.append("releases.html: expected exactly one release-history marker")

    quickstart_html = pages.get("quickstart.html", "")
    version_regions, marker_errors = _extract_markers(
        quickstart_html, "release-version", "quickstart.html"
    )
    errors.extend(marker_errors)
    for region in version_regions:
        if region.strip() != latest_tag:
            errors.append(
                f"quickstart.html: release-version is {region.strip()!r}, expected {latest_tag!r}"
            )

    return errors


def _build_page_url(site_url: str, page: str, *, attempt: int, nonce: int) -> str:
    parsed = urlsplit(site_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid site URL: {site_url!r}")
    base_path = parsed.path if parsed.path.endswith("/") else parsed.path + "/"
    target_path = base_path if page == "index.html" else base_path + page
    query = urlencode({"verify": f"{attempt}-{nonce}"})
    return urlunsplit((parsed.scheme, parsed.netloc, target_path, query, ""))


def fetch_page(url: str, *, timeout: float) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": "brains-ai-site-verify",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        status = getattr(response, "status", 200)
        if status != 200:
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", response.headers, None)
        return response.read().decode("utf-8")


def verify_deployed_site(
    site_url: str,
    releases: object,
    repository: str,
    *,
    attempts: int = 12,
    delay: float = 10.0,
    timeout: float = 15.0,
    fetcher=fetch_page,
    sleeper=time.sleep,
) -> str:
    """Verify the live site reflects the newest published stable release, with bounded retries."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    if delay < 0:
        raise ValueError("delay must be non-negative")
    sync = _load_sync_module()
    stable = sync.stable_releases(releases, repository)
    if not stable:
        url = _build_page_url(site_url, "index.html", attempt=1, nonce=int(time.time()))
        fetcher(url, timeout=timeout)
        return f"No published stable release yet; verified {site_url} is reachable"

    latest_tag = stable[0]["tag_name"]
    last_errors: list[str] = []
    for attempt in range(1, attempts + 1):
        nonce = int(time.time() * 1000)
        pages: dict[str, str] = {}
        fetch_errors: list[str] = []
        for page in VERIFIED_PAGES:
            url = _build_page_url(site_url, page, attempt=attempt, nonce=nonce)
            try:
                pages[page] = fetcher(url, timeout=timeout)
            except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError) as exc:
                fetch_errors.append(f"{page}: fetch failed ({exc})")
        if not fetch_errors:
            errors = verify_page_contents(latest_tag, pages)
            if not errors:
                return (
                    f"Verified deployed site at {site_url} names latest stable release {latest_tag}"
                )
            last_errors = errors
        else:
            last_errors = fetch_errors
        if attempt < attempts and delay > 0:
            sleeper(delay)

    detail = "; ".join(last_errors)
    raise ValueError(
        f"deployed site at {site_url} did not match latest published release {latest_tag} "
        f"after {attempts} attempt(s): {detail}"
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-url", required=True, help="deployed GitHub Pages base URL")
    parser.add_argument("--releases", type=Path, required=True, help="GitHub Releases JSON list")
    parser.add_argument("--repository", default="kayiik/brains-ai")
    parser.add_argument("--attempts", type=int, default=12)
    parser.add_argument("--delay", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    try:
        message = verify_deployed_site(
            args.site_url,
            json.loads(args.releases.read_text(encoding="utf-8")),
            args.repository,
            attempts=args.attempts,
            delay=args.delay,
            timeout=args.timeout,
        )
    except (ValueError, OSError, urllib.error.URLError) as exc:
        parser.exit(1, f"deployed site verification failed: {exc}\n")
    print(message)


if __name__ == "__main__":
    main()
