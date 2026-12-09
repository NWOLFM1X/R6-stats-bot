import argparse
import os
import posixpath
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests
from dotenv import load_dotenv


DEFAULT_EXCLUDED_DIRS = {
    ".agents",
    ".codex",
    ".git",
    ".venv",
    "__pycache__",
    "databases",
}
DEFAULT_EXCLUDED_FILES = {
    ".env",
    "bot-error.log",
    "bot-output.log",
    "linklogs.txt",
    "test.py",
}
DEFAULT_EXCLUDED_SUFFIXES = {
    ".db",
    ".log",
    ".pyc",
    ".pyo",
    ".sqlite",
    ".sqlite3",
}


def normalize_remote_path(path: str) -> str:
    normalized = path.replace("\\", "/").strip()
    if not normalized or normalized == ".":
        return "/"
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    normalized = posixpath.normpath(normalized)
    return "/" if normalized == "." else normalized


def require_value(value: str | None, name: str) -> str:
    if value is not None:
        stripped = value.strip()
        if stripped:
            return stripped
    raise SystemExit(f"Missing {name}. Set it in the environment or CLI.")


def normalize_api_key(value: str | None) -> str:
    if value is None:
        return ""
    normalized = value.strip()
    if not normalized:
        return ""
    if normalized.lower().startswith("bearer "):
        normalized = normalized[7:].strip()
    return normalized


def normalize_panel_config(
    panel_url: str,
    server_id: str | None,
) -> tuple[str, str]:
    parsed = urlsplit(panel_url.strip())
    path_parts = [part for part in parsed.path.split("/") if part]
    extracted_server_id = None
    if "server" in path_parts:
        server_index = path_parts.index("server")
        if len(path_parts) > server_index + 1:
            extracted_server_id = path_parts[server_index + 1]
        path_parts = path_parts[:server_index]

    base_path = "/" + "/".join(path_parts) if path_parts else ""
    base_url = urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            base_path.rstrip("/"),
            "",
            "",
        )
    ).rstrip("/")
    final_server_id = server_id or extracted_server_id
    if not final_server_id:
        raise SystemExit(
            "Missing CYBRANCEE_SERVER_ID. You can also pass a panel URL "
            "like https://panel.cybrancee.com/server/e9d2ae5e and the "
            "script will infer it."
        )
    if extracted_server_id and extracted_server_id != final_server_id:
        print(
            "Panel URL contained server ID "
            f"{extracted_server_id}; using explicit server ID "
            f"{final_server_id}."
        )
    return base_url, final_server_id


def should_exclude(path: Path, *, include_env: bool) -> bool:
    if any(part in DEFAULT_EXCLUDED_DIRS for part in path.parts):
        return True
    if path.name == ".env" and include_env:
        return False
    if path.name in DEFAULT_EXCLUDED_FILES:
        return True
    return path.suffix.casefold() in DEFAULT_EXCLUDED_SUFFIXES


def iter_files(root: Path, *, include_env: bool) -> list[Path]:
    files = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if should_exclude(relative, include_env=include_env):
            continue
        if path.is_file():
            files.append(path)
    return files


class PterodactylClient:
    def __init__(self, panel_url: str, server_id: str, api_key: str):
        self.panel_url = panel_url.rstrip("/")
        self.server_id = server_id
        self.api_key = normalize_api_key(api_key)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "application/json",
                "User-Agent": "R6-stats-bot-deploy/1.0",
            }
        )
        self._created_dirs = {"/"}

    def api_url(self, suffix: str) -> str:
        return (
            f"{self.panel_url}/api/client/servers/"
            f"{self.server_id}{suffix}"
        )

    @staticmethod
    def _response_excerpt(response: requests.Response) -> str:
        text = response.text.strip()
        if not text:
            return "<empty response>"
        return " ".join(text.split())[:500]

    @staticmethod
    def _message(response: requests.Response) -> str:
        try:
            payload = response.json()
        except ValueError:
            return PterodactylClient._response_excerpt(response)

        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict):
                detail = first.get("detail") or first.get("status")
                if detail:
                    return str(detail)
        return str(payload)[:500]

    def _raise_for_status(
        self,
        response: requests.Response,
        action: str,
    ) -> None:
        if response.ok:
            return
        message = self._message(response)
        if response.status_code == 401:
            raise RuntimeError(
                f"{action} failed with HTTP 401: Unauthenticated. "
                "Check that CYBRANCEE_API_KEY is a valid server client API "
                "key from the panel, not a user/application key, and that "
                "CYBRANCEE_PANEL_URL points to the panel base URL for the "
                "same server."
            )
        raise RuntimeError(
            f"{action} failed with HTTP {response.status_code}: {message}"
        )

    def _json_payload(
        self,
        response: requests.Response,
        action: str,
    ) -> dict:
        self._raise_for_status(response, action)
        try:
            payload = response.json()
        except ValueError as error:
            content_type = response.headers.get(
                "Content-Type",
                "unknown",
            )
            excerpt = self._response_excerpt(response)
            raise RuntimeError(
                f"{action} did not return JSON. Requested "
                f"{response.request.method} {response.url}, got HTTP "
                f"{response.status_code} with Content-Type {content_type}. "
                f"Response preview: {excerpt}. Check that "
                "CYBRANCEE_PANEL_URL is the actual panel base URL and "
                "CYBRANCEE_SERVER_ID is the server identifier from the "
                "Pterodactyl panel, not the server name."
            ) from error

        if not isinstance(payload, dict):
            raise RuntimeError(
                f"{action} returned unexpected JSON: {str(payload)[:500]}"
            )
        return payload

    def upload_url(self) -> str:
        response = self.session.get(self.api_url("/files/upload"))
        payload = self._json_payload(response, "Requesting upload URL")
        attributes = payload.get("attributes", {})
        upload_url = attributes.get("url") or payload.get("url")
        if not upload_url:
            raise RuntimeError(
                "Panel returned JSON but did not include a file upload URL. "
                f"Response preview: {str(payload)[:500]}"
            )
        return str(upload_url)

    def ensure_directory(self, remote_dir: str) -> None:
        remote_dir = normalize_remote_path(remote_dir)
        if remote_dir in self._created_dirs:
            return

        parts = [part for part in remote_dir.split("/") if part]
        current = "/"
        for part in parts:
            parent = current
            current = normalize_remote_path(posixpath.join(current, part))
            if current in self._created_dirs:
                continue

            response = self.session.post(
                self.api_url("/files/create-folder"),
                json={"root": parent, "name": part},
            )
            if response.ok or "exist" in response.text.casefold():
                self._created_dirs.add(current)
                continue
            self._raise_for_status(response, f"Creating {current}")

    def upload_file(self, local_path: Path, remote_dir: str) -> None:
        self.ensure_directory(remote_dir)
        data = {"directory": normalize_remote_path(remote_dir)}
        with local_path.open("rb") as file_handle:
            files = {
                "files": (
                    local_path.name,
                    file_handle,
                    "application/octet-stream",
                )
            }
            response = self.session.post(
                self.upload_url(),
                data=data,
                files=files,
            )

        if response.status_code in {401, 403, 404}:
            with local_path.open("rb") as file_handle:
                response = self.session.post(
                    self.upload_url(),
                    data=data,
                    files={
                        "files": (
                            local_path.name,
                            file_handle,
                            "application/octet-stream",
                        )
                    },
                )
        self._raise_for_status(response, f"Uploading {local_path}")

    def restart(self) -> None:
        response = self.session.post(
            self.api_url("/power"),
            json={"signal": "restart"},
        )
        self._raise_for_status(response, "Restarting server")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Upload this bot to a Cybrancee/Pterodactyl panel server."
        )
    )
    parser.add_argument(
        "--panel-url",
        default=os.getenv("CYBRANCEE_PANEL_URL"),
        help="Panel URL, for example https://panel.example.com.",
    )
    parser.add_argument(
        "--server-id",
        default=os.getenv("CYBRANCEE_SERVER_ID"),
        help="Pterodactyl server identifier from the panel URL/API.",
    )
    parser.add_argument(
        "--api-key",
        default=(
            os.getenv("CYBRANCEE_API_KEY")
            or os.getenv("CYBRANCEE_CLIENT_API_KEY")
            or os.getenv("CYBRANCEE_API_TOKEN")
            or os.getenv("PTERODACTYL_API_KEY")
        ),
        help=(
            "Client API key. Accepts CYBRANCEE_API_KEY, "
            "CYBRANCEE_CLIENT_API_KEY, CYBRANCEE_API_TOKEN, or "
            "PTERODACTYL_API_KEY."
        ),
    )
    parser.add_argument(
        "--remote-path",
        default=os.getenv("CYBRANCEE_REMOTE_PATH", "/"),
        help="Remote directory to upload into. Defaults to panel root.",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Local project root to upload. Defaults to current directory.",
    )
    parser.add_argument(
        "--include-env",
        action="store_true",
        help="Upload .env too. Disabled by default to avoid leaking secrets.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print files that would upload without calling the panel API.",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="Restart the panel server after files upload successfully.",
    )
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parse_args()
    root = Path(args.root).resolve()
    panel_url = require_value(args.panel_url, "CYBRANCEE_PANEL_URL")
    panel_url, server_id = normalize_panel_config(
        panel_url,
        args.server_id,
    )
    api_key = normalize_api_key(
        require_value(
            args.api_key,
            "CYBRANCEE_API_KEY",
        )
    )
    remote_root = normalize_remote_path(args.remote_path)
    files = iter_files(root, include_env=args.include_env)

    if not files:
        print("No files matched for upload.")
        return 0

    print(f"Preparing to upload {len(files)} file(s) to {remote_root}")
    if args.dry_run:
        for local_path in files:
            relative = local_path.relative_to(root).as_posix()
            remote_path = normalize_remote_path(
                posixpath.join(remote_root, relative)
            )
            print(f"DRY RUN {relative} -> {remote_path}")
        return 0

    client = PterodactylClient(panel_url, server_id, api_key)
    for index, local_path in enumerate(files, start=1):
        relative = local_path.relative_to(root).as_posix()
        remote_path = normalize_remote_path(
            posixpath.join(remote_root, relative)
        )
        remote_dir = normalize_remote_path(posixpath.dirname(remote_path))
        print(f"[{index}/{len(files)}] Uploading {relative}")
        client.upload_file(local_path, remote_dir)

    if args.restart:
        print("Restarting server")
        client.restart()

    print("Upload complete")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1)
    except requests.RequestException as error:
        print(f"Network error: {error}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("Cancelled", file=sys.stderr)
        raise SystemExit(130)
