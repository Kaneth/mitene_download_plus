"""Download medias from https://mitene.us/ or https://family-album.com/"""

__version__ = "0.7.0"


import argparse
import asyncio
import datetime
import getpass
import glob
import json
import mimetypes
import os
import pathlib
import sys
import re
import urllib.parse
from typing import Awaitable

import aiohttp


async def gather_with_concurrency(n: int, *tasks: Awaitable[None]) -> None:
  """Like asyncio.gather but limit the number of concurent tasks."""
  semaphore = asyncio.Semaphore(n)

  async def sem_task(task: Awaitable[None]) -> None:
    async with semaphore:
      await task

  await asyncio.gather(*(sem_task(task) for task in tasks))


async def download_media(
  session: aiohttp.ClientSession,
  url: str,
  destination_filename: str,
  media_name: str,
  verbose: bool,
) -> None:
  """Download one media from URL"""
  if not os.path.exists(destination_filename):
    if verbose:
      print(f"Downloading {media_name} ⏳", flush=True)
    with open(destination_filename + ".tmp", "wb") as f:
      r = await session.get(url)
      r.raise_for_status()
      async for chunk in r.content.iter_chunked(1024):
        f.write(chunk)
    os.rename(destination_filename + ".tmp", destination_filename)
  elif verbose:
    print(f"{media_name} already downloaded ✔️", flush=True)


async def async_main() -> None:
  parser = argparse.ArgumentParser(prog="mitene_download", description=__doc__)
  parser.add_argument(
    "album_url",
    help="""
  URL of the album.

  This is the URL obtained by inviting a family member for the web version.
  """,
  )

  parser.add_argument("--destination-directory", default="out")
  parser.add_argument("-p", "--password")
  parser.add_argument("-v", "--verbose", action="store_true")
  parser.add_argument(
    "--nocomments", action="store_true", help="Skip downloading comment files (.md)."
  )
  parser.add_argument(
    "--years",
    type=lambda value: [int(year) for year in value.split(",")],
    metavar="YEARS",
    help="Only download media from specified years, comma-separated (e.g. 2022,2023,2024).",
  )

  args = parser.parse_args()

  selected_years = (
    {str(year) for year in args.years}
    if args.years
    else None
  )

  os.makedirs(args.destination_directory, exist_ok=True)
  # cleanup temp files from previous run, if interrupted
  for tmp_file in glob.glob(os.path.join(args.destination_directory, "*.tmp")):
    os.unlink(tmp_file)

  # migrate from the old file naming
  for old_name in glob.glob(os.path.join(args.destination_directory, "*:*")):
    new_name = old_name.replace(":", "")
    os.rename(old_name, new_name)
    print(f"Renamed {old_name} to {new_name}")

  download_coroutines = []
  async with aiohttp.ClientSession(
    timeout=aiohttp.ClientTimeout(total=datetime.timedelta(minutes=30).total_seconds()),
    headers={
      "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
      "Accept-Language": "en-GB,en;q=0.9",
      "Referer": "https://mitene.us/",
    },
  ) as session:
    year_counts = {}
    page = 1
    while True:
      r = await session.get(f"{args.album_url}?page={page}")
      response_text = await r.text()

      # Authenticate the first page if password protected
      if page == 1 and "Please enter your password" in response_text:
        if not args.password:
          try:
            args.password = getpass.getpass(
              "Album is password protected. Enter password: "
            )
          except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            print(
              "Cannot read password from terminal, please specify password with --password",
              file=sys.stderr,
            )
            sys.exit(1)

        if not args.password:
          print("Password cannot be empty", file=sys.stderr)
          sys.exit(1)

        authenticity_token = response_text.split(
          'name="authenticity_token" value="'
        )[1].split('"')[0]

        print("Submitting album password...", flush=True)

        r = await session.post(
          f"{args.album_url}/login",
          data={
            "session[password]": args.password,
            "authenticity_token": authenticity_token,
          },
          timeout=aiohttp.ClientTimeout(total=30),
        )

        response_text = await r.text()

        print(f"Login response: HTTP {r.status}", flush=True)

        if r.url.path.endswith("/login"):
          raise ValueError("Authentication failed. Check the album password.")

      # Parse media data on EVERY page
      media_position = response_text.find("gon.media")

      if media_position == -1:
        raise ValueError(
          f"Could not find gon.media on album page {page}."
        )

      json_start = response_text.find("{", media_position)

      if json_start == -1:
        raise ValueError("Could not find the media JSON object.")

      data, json_end = json.JSONDecoder().raw_decode(
        response_text[json_start:]
      )

      print(
        f"Page {page}: found {len(data['mediaFiles'])} media files.",
        flush=True,
      )

      if not data["mediaFiles"]:
        break

      for media in data["mediaFiles"]:
        filename = urllib.parse.urlparse(
          media.get("expiringVideoUrl", media["expiringUrl"])
        ).path.split("/")[-1]

        filename = f"{media['tookAt']}-{filename}".replace(":", "")

        # Determine the year the media was taken
        media_year = str(media["tookAt"])[:4]

        # Skip media outside the selected years
        if selected_years and media_year not in selected_years:
          continue

        # Count selected media by year
        year_counts[media_year] = year_counts.get(media_year, 0) + 1

        if not os.path.splitext(filename)[1]:
          if ext := mimetypes.guess_extension(media["contentType"]):
            filename = filename + ext

        destination_filename = os.path.join(
          args.destination_directory,
          filename,
        )

        download_coroutines.append(
          download_media(
            session,
            f"{args.album_url}/media_files/{media['uuid']}/download",
            destination_filename,
            media["uuid"],
            args.verbose,
          )
        )

        if not args.nocomments and media["comments"]:
          comment_text = "".join(
            f"**{comment['user']['nickname']}**: {comment['body']}\n\n"
            for comment in media["comments"]
            if not comment["isDeleted"]
          )

          comment_file = pathlib.Path(
            os.path.splitext(destination_filename)[0] + ".md"
          )

          if not (
            comment_file.exists()
            and comment_file.read_text(encoding="utf-8") == comment_text
          ):
            comment_file.write_text(comment_text, encoding="utf-8")

      # Follow pagination until the last page
      if not data.get("hasNext", False):
        break

      page += 1

        # Display summary of selected media
    print("\n" + "=" * 45)
    print("DOWNLOAD SUMMARY")
    print("=" * 45)

    if args.years:
      print(f"Selected years: {', '.join(map(str, sorted(set(args.years))))}")
    else:
      print("Selected years: All")

    print()

    for year in sorted(year_counts):
      print(f"Year {year}: {year_counts[year]:,} files selected")

    total_selected = sum(year_counts.values())

    print("-" * 45)
    print(f"TOTAL: {total_selected:,} files selected")
    print("=" * 45 + "\n")

    if total_selected == 0:
      print("No media files matched your selected years.")
    else:
      print(
        f"Starting download of {len(download_coroutines)} media files...",
        flush=True,
      )

      await gather_with_concurrency(4, *download_coroutines)
        # Display summary of selected media
    print("\n" + "=" * 45)
    print("DOWNLOAD SUMMARY")
    print("=" * 45)

    if args.years:
      print(f"Selected years: {', '.join(map(str, sorted(args.years)))}")
    else:
      print("Selected years: All")

    print()

    for year in sorted(year_counts):
      print(f"Year {year}: {year_counts[year]:,} files selected")

    total_selected = sum(year_counts.values())

    print("-" * 45)
    print(f"TOTAL: {total_selected:,} files selected")
    print("=" * 45 + "\n")

    if total_selected == 0:
      print("No media files matched your selected years.")


def main() -> None:
  loop = asyncio.get_event_loop()
  loop.run_until_complete(async_main())


if __name__ == "__main__":
  main()