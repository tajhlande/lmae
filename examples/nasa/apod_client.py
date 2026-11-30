"""
NASA Astronomy Picture of the Day (APOD) source for the picture-of-the-day app.

Backed by the "APOD Basic JSON" WordPress REST endpoint on science.nasa.gov
(see https://api.nasa.gov/assets/files/apod/APOD-APIs-and-RSS-info.pdf). That
endpoint needs no API key and serves the real APOD metadata directly.

Note the two URL-ish fields: ``url`` is a permalink to the APOD *article page*
(not an image); ``hdurl`` is the actual featured image. We use ``hdurl``.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import certifi
import munch
import requests

if __package__ in (None, ""):
    # Direct-script launch (python examples/nasa/apod_client.py): make the
    # project root importable, matching potd.py's bootstrap. Must run
    # before the examples.* imports below.
    import os
    import sys

    sys.path.insert(
        0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    )

from examples.potd import PictureOfTheDay

logger = logging.getLogger(__name__)

APOD_ENDPOINT = "https://science.nasa.gov/wp-json/wp/v2/apod-basic"


class NasaApodSource:
    """
    `PictureOfTheDaySource` implementation backed by the APOD Basic JSON API.

    Network policy (User-Agent, certificate verification, error mapping) lives
    here; everything about caching, retries, and display lives in the app.

    :param api_key: Unused; retained so existing configurations (env var,
        app.toml) keep working without change.
    """

    def __init__(self, api_key: str = ""):
        self._api_key = api_key

    @property
    def name(self) -> str:
        return "nasa_apod"

    def fetch_metadata(self) -> PictureOfTheDay:
        response = requests.get(
            APOD_ENDPOINT,
            params={"per_page": 1},
            headers={"User-Agent": "lmae-potd/1.0"},
            verify=certifi.where(),
        )
        if response.status_code != requests.codes.ok:
            response.raise_for_status()
        items = response.json()
        if not items:
            raise ValueError("APOD feed returned no items")
        data = munch.Munch.fromDict(items[0])
        record = PictureOfTheDay(
            date=data.date,
            title=data.title,
            image_url=data.get("hdurl") or "",
            media_type=data.media_type,
            credit=data.get("copyright") or data.get("credit") or "NASA APOD",
        )
        logger.debug(f"Fetched APOD metadata for {record.date}: {record.title}")
        return record

    def fetch_image(self, record: PictureOfTheDay, dest_path: Path) -> None:
        if not record.image_url:
            raise ValueError(f"No image URL in record for {record.date}")
        response = requests.get(
            record.image_url,
            headers={"User-Agent": "lmae-potd/1.0"},
            verify=certifi.where(),
            stream=True,
        )
        if response.status_code != requests.codes.ok:
            response.raise_for_status()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic-ish download: stream to a sibling temp name, then rename so a
        # crash never leaves a truncated file at the final path.
        temp_path = dest_path.with_name(dest_path.name + ".part")
        try:
            with open(temp_path, "wb") as image_file:
                for chunk in response.iter_content(chunk_size=65536):
                    image_file.write(chunk)
            temp_path.replace(dest_path)
        finally:
            response.close()
        logger.debug(f"Downloaded APOD image for {record.date} to {dest_path}")


if __name__ == "__main__":  # pragma: no cover — manual smoke test
    source = NasaApodSource()
    record = source.fetch_metadata()
    print(record)
