from __future__ import annotations

import logging
import re
import urllib.parse

import requests

from services.ai.media.asset import MediaAsset
from services.ai.media.asset_types import AssetKind
from services.ai.media.providers.base import MediaProvider
from services.ai.media.visual_intent import VisualIntent

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "SecondOrderDocumentaryBot/1.0 (+https://auspicious.vercel.app; mailto:uthmanabdulganiyu2019@gmail.com)"
}

class WikimediaProvider(MediaProvider):

    @property
    def name(self) -> str:
        return "wikimedia"

    @property
    def supported_kinds(self) -> set[AssetKind]:
        return {
            AssetKind.STOCK_IMAGE,
            AssetKind.HISTORICAL_PHOTO,
            AssetKind.LOGO,
            AssetKind.MAP,
            AssetKind.CHART,
            AssetKind.INFOGRAPHIC,
        }

    @property
    def priority(self) -> int:
        return 20

    def is_configured(self) -> bool:
        return True

    async def search(
        self,
        intent: VisualIntent,
        limit: int = 5,
    ) -> list[MediaAsset]:

        query = intent.concise_search_query  # Use concise keyword extraction
        
        # Wikimedia Commons requires concise queries, not paragraphs
        logger.info(f"[Wikimedia] Searching with keywords: {query}")

        assets: list[MediaAsset] = []

        try:

            encoded = urllib.parse.quote(query)

            search_url = (
                "https://commons.wikimedia.org/w/api.php?"
                "action=query"
                "&list=search"
                "&srnamespace=6"
                "&format=json"
                "&origin=*"
                f"&srsearch={encoded}"
            )

            response = requests.get(search_url, headers=HEADERS, timeout=20)
            response.raise_for_status()
            data = response.json()

            results = (
                data.get("query", {})
                .get("search", [])
            )

            for item in results[:limit]:
                title = item.get("title")
                if not title:
                    continue
                try:
                    assets.extend(self._asset_for(title, item.get("snippet", ""), intent))
                except Exception as exc:  # noqa: BLE001 - one bad file must not drop the rest
                    logger.warning("Wikimedia file %s skipped: %s", title, exc)

        except Exception as exc:
            logger.warning(
                "Wikimedia search failed: %s",
                exc,
            )

        logger.info(f"[Wikimedia] Returned {len(assets)} assets")
        return assets

    def fetch_file(self, title: str, intent: VisualIntent) -> MediaAsset | None:
        """Exact Commons file, e.g. 'File:DDR5 RAM.jpg' (a pinned photo). None if missing or not an image."""
        if not title.lower().startswith("file:"):
            title = "File:" + title
        try:
            found = self._asset_for(title, "", intent)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Wikimedia pinned file %s failed: %s", title, exc)
            return None
        return found[0] if found else None

    def _asset_for(self, title: str, snippet: str, intent: VisualIntent) -> list[MediaAsset]:
        info_url = (
            "https://commons.wikimedia.org/w/api.php?"
            "action=query"
            "&prop=imageinfo"
            "&iiprop=url|size|mime|extmetadata"
            "&format=json"
            "&origin=*"
            f"&titles={urllib.parse.quote(title)}"
        )
        info = requests.get(info_url, headers=HEADERS, timeout=20)
        info.raise_for_status()
        out: list[MediaAsset] = []
        for page in info.json().get("query", {}).get("pages", {}).values():
            imageinfo = page.get("imageinfo")
            if not imageinfo:
                continue
            img = imageinfo[0]
            url = img.get("url")
            if not url or (img.get("mime", "").lower() not in {"image/jpeg", "image/png", "image/gif", "image/webp"}):
                continue
            meta = img.get("extmetadata") or {}
            licence = (meta.get("LicenseShortName") or {}).get("value", "") or "see file page"
            artist = re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value", "")).strip()
            file_page = "https://commons.wikimedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_"))
            width = img.get("width", 1920)
            height = img.get("height", 1080)
            out.append(MediaAsset(
                provider_id=title, title=title, description=snippet,
                author=artist or "Wikimedia Commons", preview_url=file_page, url=url,
                provider=self.name, kind=intent.preferred_asset_kind,
                relevance=.90, quality=.85, width=width, height=height,
                aspect_ratio=width / max(height, 1), freshness=.60, credibility=.98,
                licensing=licence,
            ))
        return out
