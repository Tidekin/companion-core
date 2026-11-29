import argparse
import asyncio
import ipaddress
import json
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from source_reader.bili_tools import BilibiliAccountHTTP, BilibiliToolReader
from source_reader.bilibili import BilibiliReader
from source_reader.browser import BrowserRenderer
from source_reader.heybox import HeyboxReader, SourceAPI
from source_reader.heybox_source import NativeHeyboxSource
from source_reader.network import PublicHTTP, ReadFailure
from source_reader.protocol import exact_hosts
from source_reader.qzone import QZoneHTTP, QZoneReader
from source_reader.worker import read_result, tick
from source_reader.worker_v1 import tick as tick_reading


def probe_summary(result):
    summary = {k: result[k] for k in ("status", "error_code", "used_requests", "used_bytes")
               if k in result}
    summary["items"] = []
    for row in result["items"]:
        evidence = row.get("reading") or row.get("article") or {}
        quality = {k: evidence[k] for k in (
            "level", "method", "fetched_at", "part", "subtitle_status", "truncated",
            "response_sha256", "response_bytes",
        ) if k in evidence}
        quality["subtitle_count"] = len(evidence.get("subtitles", ()))
        quality["image_count"] = len(evidence.get("images", ()))
        quality["sources"] = [{k: source[k] for k in ("role", "bytes", "sha256") if k in source}
                              for source in evidence.get("sources", ())]
        for name in ("comments", "danmaku"):
            group = evidence.get(name)
            if isinstance(group, dict) and isinstance(group.get("items"), list):
                quality[name + "_count"] = len(group["items"])
        summary["items"].append({"text_chars": len(row["text"]),
                                 "reading" if "reading" in row else "article": quality})
    return summary


def core_address(value):
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in {"", "/"}
    ):
        raise ValueError("Core needs a fixed HTTP(S) origin")
    if url.scheme == "http" and url.hostname not in {"localhost", "companion-api"}:
        address = ipaddress.ip_address(url.hostname)
        if not (address.is_private or address in ipaddress.ip_network("100.64.0.0/10")):
            raise ValueError("Plain HTTP Core must be private")
    return value.rstrip("/")


async def main(args):
    renderer = BrowserRenderer() if args.browser else None
    media_limits = None
    if getattr(args, "video_media", False):
        from companion.bili_video_protocol import DEFAULT_LIMITS, limits_from_wire

        media_limits = DEFAULT_LIMITS
        if args.media_limits:
            raw_limits = await asyncio.to_thread(Path(args.media_limits).read_text, "utf-8")
            media_limits = limits_from_wire(json.loads(raw_limits))
    async with AsyncExitStack() as stack:
        public = None
        if args.source != "web":
            public = await stack.enter_async_context(
                QZoneHTTP(args.account_file) if args.source == "qzone" else
                BilibiliAccountHTTP(args.account_file)
                if args.source == "bilibili" and args.account_file
                else PublicHTTP()
            )
        source = None
        if args.source == "heybox" and args.source_url:
            source_token = os.environ.get("COMPANION_HEYBOX_SOURCE_TOKEN", "")
            if source_token == os.environ.get("COMPANION_READER_TOKEN"):
                raise ValueError("Use different Core adapter and source service credentials")
            source = await stack.enter_async_context(SourceAPI(args.source_url, source_token))
        elif args.source == "heybox" and args.heybox_native:
            source = await stack.enter_async_context(
                NativeHeyboxSource(args.account_file, topics=args.heybox_topics.split(",")))
        reader = (
            None if args.source == "web"
            else QZoneReader(public) if args.source == "qzone"
            else HeyboxReader(public, source,
                              public_discovery=getattr(args, "public_discovery", False))
            if args.source == "heybox"
            else BilibiliToolReader(public, args.search_keyword, discussion=args.discussion)
            if args.bili_tools
            else BilibiliReader(public, renderer, discussion=args.discussion)
        )
        if args.probe:
            result = await read_result(
                reader,
                {
                    "lease_token": "public_probe_only",
                    "operation": "read",
                    "url": args.probe,
                    "max_bytes": 524288,
                    "max_requests": 8 if args.discussion else 4,
                    "max_items": 1,
                },
            )
            # Public probes record evidence/quality status, not a stored transcript.
            print(json.dumps(probe_summary(result), ensure_ascii=False))
            return
        token = os.environ.get("COMPANION_READER_TOKEN", "")
        if len(token) < 24 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.adapter_id or ""):
            raise ValueError("Set a distinct source adapter ID and COMPANION_READER_TOKEN")
        async with httpx.AsyncClient(
            base_url=core_address(args.core_url),
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": "Bearer " + token},
            timeout=10,
        ) as core:
            while True:
                try:
                    if args.protocol == "reading-v1":
                        worked = await tick_reading(
                            core, reader, args.adapter_id, source=args.source,
                            local_hosts=args.allow_host, renderer=renderer,
                            media_limits=media_limits,
                        )
                    else:
                        worked = await tick(core, reader, args.adapter_id)
                except (httpx.HTTPError, ValueError, KeyError, ReadFailure):
                    worked = False
                    print("Reader connection unavailable; lease state retained", flush=True)
                if args.once:
                    return
                if not worked:
                    await asyncio.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Bounded Bilibili / Heybox source reader; opt-in reading-v1 web support"
    )
    parser.add_argument("--source", choices=["bilibili", "heybox", "web", "qzone"],
                        default="bilibili")
    parser.add_argument("--protocol", choices=["legacy", "reading-v1"], default="legacy")
    parser.add_argument("--allow-host", action="append",
                        help="Optional web host restriction; can only narrow the Core lease")
    parser.add_argument("--source-url", help="Explicit two-GET Heybox service origin")
    parser.add_argument("--heybox-native", action="store_true", help="Enable pinned two-GET source")
    parser.add_argument("--heybox-topics", default="",
                        help="Comma-separated real topic IDs for native discovery (max 20)")
    parser.add_argument("--public-discovery", action="store_true",
                        help="Allow bounded Heybox public title discovery without an account")
    parser.add_argument("--discussion", action="store_true",
                        help="Read bounded Bilibili comments/danmaku")
    parser.add_argument("--bili-tools", action="store_true", help="Enable bounded Bilibili tools")
    parser.add_argument("--video-media", action="store_true",
                        help="Enable bounded_video_media_v1 on Core-authorized Bili reads")
    parser.add_argument("--media-limits", help="Complete local MediaLimits JSON; must match Core")
    parser.add_argument("--search-keyword", help="Operator-selected Bilibili discovery keyword")
    parser.add_argument("--account-file", help="Explicit expiring read-only account grant file")
    parser.add_argument("--core-url", default="http://127.0.0.1:8765")
    parser.add_argument("--adapter-id")
    parser.add_argument("--probe", help="Read one source item without connecting to Core")
    parser.add_argument("--browser", action="store_true", help="Enable bounded offline rendering")
    parser.add_argument("--once", action="store_true")
    try:
        args = parser.parse_args()
        if args.source == "qzone" and (args.protocol != "reading-v1" or not args.account_file
                                        or args.probe):
            parser.error("QZone requires reading-v1, an explicit account file and a Core lease")
        if args.source_url and args.source != "heybox":
            parser.error("--source-url requires --source heybox")
        if args.public_discovery and (args.source != "heybox" or args.source_url
                                      or args.heybox_native):
            parser.error("--public-discovery requires Heybox without a configured source")
        if args.source == "web" and args.protocol != "reading-v1":
            parser.error("--source web requires --protocol reading-v1")
        if args.probe and args.protocol != "legacy":
            parser.error("--probe uses legacy; reading-v1 requires a Core lease")
        if args.allow_host:
            if args.source != "web":
                parser.error("--allow-host requires --source web")
            try:
                exact_hosts(args.allow_host)
            except ValueError as error:
                parser.error(str(error))
        if args.discussion and args.source != "bilibili":
            parser.error("--discussion requires --source bilibili")
        if args.video_media and (args.source != "bilibili" or args.protocol != "reading-v1"):
            parser.error("--video-media requires Bilibili and reading-v1")
        if args.media_limits and not args.video_media:
            parser.error("--media-limits requires --video-media")
        if args.browser and args.source not in {"bilibili", "web"}:
            parser.error("--browser requires Bilibili or reading-v1 web")
        if args.heybox_native and (args.source != "heybox" or args.source_url):
            parser.error("--heybox-native requires Heybox without --source-url")
        if args.bili_tools and (args.source != "bilibili" or args.browser):
            parser.error("--bili-tools requires Bilibili API mode")
        if (args.account_file and args.source not in {"bilibili", "qzone"}
            and not args.heybox_native):
            parser.error("--account-file requires Bilibili, QZone or the native Heybox reader")
        if args.search_keyword and not args.bili_tools:
            parser.error("--search-keyword requires --bili-tools")
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass
