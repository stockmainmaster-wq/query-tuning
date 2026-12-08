import asyncio
import base64
import json
import logging
from pathlib import Path
from typing import Any
import httpx

from app.config import DATA_DIR, GITHUB_BRANCH, GITHUB_DATA_PATH, GITHUB_REPO, GITHUB_TOKEN

logger = logging.getLogger(__name__)

DEFAULT_FILES: dict[str, Any] = {
    "schemas.json": {"tables": {}},
    "stats.json": {"tables": {}},
    "feedback_cases.json": {"cases": [], "rules": []},
}


class GitHubDataStore:
    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {
            name: asyncio.Lock() for name in DEFAULT_FILES
        }
        self._shas: dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        return bool(GITHUB_TOKEN and GITHUB_REPO)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _api_url(self, filename: str) -> str:
        return f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_DATA_PATH}/{filename}"

    def _local_path(self, filename: str) -> Path:
        return DATA_DIR / filename

    async def sync_from_github(self) -> None:
        """Render 기동(콜드 스타트) 시 GitHub data/ 폴더를 로컬로 복원"""
        for filename, default_data in DEFAULT_FILES.items():
            path = self._local_path(filename)
            if not self.enabled:
                if not path.exists():
                    path.write_text(
                        json.dumps(default_data, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                continue

            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.get(
                        self._api_url(filename),
                        headers=self._headers(),
                        params={"ref": GITHUB_BRANCH},
                    )
                    if resp.status_code == 200:
                        payload = resp.json()
                        self._shas[filename] = payload["sha"]
                        decoded = base64.b64decode(payload["content"]).decode("utf-8")
                        path.write_text(decoded, encoding="utf-8")
                        logger.info("Synced %s from GitHub", filename)
                    elif resp.status_code == 404:
                        path.write_text(
                            json.dumps(default_data, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                        await self._push_file(filename, default_data, f"init: create {filename}")
                    else:
                        logger.warning("GitHub sync failed (%s): %s", resp.status_code, resp.text)
            except Exception as exc:
                logger.exception("GitHub pull error for %s: %s", filename, exc)
                if not path.exists():
                    path.write_text(
                        json.dumps(default_data, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )

    def read(self, filename: str) -> dict[str, Any]:
        path = self._local_path(filename)
        if not path.exists():
            return json.loads(json.dumps(DEFAULT_FILES[filename]))
        return json.loads(path.read_text(encoding="utf-8"))

    async def write(self, filename: str, data: dict[str, Any], commit_message: str) -> dict[str, Any]:
        lock = self._locks.setdefault(filename, asyncio.Lock())
        async with lock:
            serialized = json.dumps(data, ensure_ascii=False, indent=2)
            self._local_path(filename).write_text(serialized, encoding="utf-8")
            synced = False
            if self.enabled:
                synced = await self._push_file(filename, data, commit_message)
            return {"saved_local": True, "synced_github": synced}

    async def _push_file(self, filename: str, data: dict[str, Any], message: str) -> bool:
        encoded = base64.b64encode(
            json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii")

        async with httpx.AsyncClient(timeout=15.0) as client:
            sha = self._shas.get(filename)
            if not sha:
                get_resp = await client.get(
                    self._api_url(filename),
                    headers=self._headers(),
                    params={"ref": GITHUB_BRANCH},
                )
                if get_resp.status_code == 200:
                    sha = get_resp.json().get("sha")

            body: dict[str, Any] = {
                "message": message,
                "content": encoded,
                "branch": GITHUB_BRANCH,
            }
            if sha:
                body["sha"] = sha

            put_resp = await client.put(self._api_url(filename), headers=self._headers(), json=body)
            if put_resp.status_code in (200, 201):
                self._shas[filename] = put_resp.json()["content"]["sha"]
                return True

            # 409 충돌 시 최신 SHA 재조회 후 1회 재시도
            if put_resp.status_code == 409:
                refresh = await client.get(
                    self._api_url(filename),
                    headers=self._headers(),
                    params={"ref": GITHUB_BRANCH},
                )
                if refresh.status_code == 200:
                    body["sha"] = refresh.json()["sha"]
                    retry = await client.put(self._api_url(filename), headers=self._headers(), json=body)
                    if retry.status_code in (200, 201):
                        self._shas[filename] = retry.json()["content"]["sha"]
                        return True

            logger.error("GitHub push failed (%s): %s", put_resp.status_code, put_resp.text)
            return False


store = GitHubDataStore()
