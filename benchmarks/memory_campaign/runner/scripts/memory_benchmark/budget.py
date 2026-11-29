"""Append-only run budget around the unchanged native paid-admission journal."""

import asyncio
import hashlib
import json
import os
import uuid
from copy import deepcopy
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlparse

import httpx
from filelock import FileLock


class Budget:
    def __init__(self, path, *, base_url, pricing, total_cny, inference_cny, concurrency=4):
        self.path = Path(path)
        self.lock = FileLock(str(self.path) + ".lock")
        self.base_url = base_url.rstrip("/")
        self.pricing = pricing
        self.total_cny, self.inference_cny = total_cny, inference_cny
        self.semaphore = asyncio.Semaphore(concurrency)
        self._reset()

    def _reset(self):
        self._revision = None
        self._digest = hashlib.sha256()
        self._latest = {}
        self._used = Fraction()
        self._unpriced = set()

    @staticmethod
    def _file_revision(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _apply(self, row):
        previous = self._latest.get(row["id"], {})
        current = previous | row
        if "charged_or_held_cny" in current:
            charge = current["charged_or_held_cny"]
            if not isinstance(charge, (int, float)):
                raise ValueError("Non-numeric charged_or_held_cny in campaign ledger")
            self._used += Fraction(charge) - Fraction(previous.get("charged_or_held_cny", 0))
            self._unpriced.discard(row["id"])
        else:
            self._unpriced.add(row["id"])
        self._latest[row["id"]] = current

    def _balance(self):
        self._refresh()
        if self._unpriced:
            raise ValueError("Missing charged_or_held_cny in campaign ledger")
        return float(self._used)

    def _refresh(self):
        """Read other writers' updates under FileLock. Rebuild on replacement or truncation."""
        try:
            stream = self.path.open("rb")
        except FileNotFoundError:
            self._reset()
            return
        with stream:
            revision = self._file_revision(os.fstat(stream.fileno()))
            previous = self._revision
            if previous == revision:
                return
            continued = False
            if previous and previous[:2] == revision[:2] and previous[2] < revision[2]:
                # An in-place truncate-and-regrow can have the same inode and a larger size.
                # Verify the prefix in blocks before trusting its previously decoded rows.
                prefix = hashlib.sha256()
                remaining = previous[2]
                while remaining:
                    block = stream.read(min(remaining, 1024 * 1024))
                    if not block:
                        break
                    prefix.update(block)
                    remaining -= len(block)
                continued = remaining == 0 and prefix.digest() == self._digest.digest()
                if continued and previous[2]:
                    stream.seek(previous[2] - 1)
                    continued = stream.read(1) == b"\n"
            if not continued:
                self._reset()
                stream.seek(0)
            try:
                for line in stream:
                    self._apply(json.loads(line))
                    self._digest.update(line)
            except Exception:
                self._reset()
                raise
            self._revision = revision

    @classmethod
    def from_context(cls, config):
        return cls(
            Path(config.get("campaign_budget_path", Path(config["run_dir"]) / "usage.jsonl")),
            base_url=config["provider"]["base_url"],
            pricing=config["pricing"],
            concurrency=config["concurrency"],
            **config["budget"],
        )

    def append(self, row):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode()
        with self.lock:
            with self.path.open("a+b") as stream:
                previous = self._file_revision(os.fstat(stream.fileno()))
                if previous[2]:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        line = b"\n" + line
                stream.write(line)
                stream.flush()
                os.fsync(stream.fileno())
            if self._revision == previous:
                self._apply(json.loads(line))
                self._digest.update(line)
                self._revision = self._file_revision(self.path.stat())

    def snapshot(self):
        with self.lock:
            return self._balance(), deepcopy(self._latest)

    def reserve(self, payload, phase):
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        tokens = len(encoded) + encoded.count(b"data:image/") * 2000 + 2048
        output = payload.get("max_tokens", payload.get("max_completion_tokens", 4096))
        rates = self.pricing
        maximum = (tokens * rates["input_rate"] + output * rates["output_rate"]) * rates[
            "safety_factor"
        ] / 1_000_000 + 0.00001
        cap = self.total_cny if phase == "judge" else self.inference_cny
        with self.lock:
            if self._balance() + maximum > cap:
                raise RuntimeError("MEMORY_BENCHMARK_CNY_CAP")
            request_id = uuid.uuid4().hex
            self.append(
                {
                    "id": request_id,
                    "state": "RESERVED",
                    "phase": phase,
                    "charged_or_held_cny": maximum,
                    "payload_sha256": hashlib.sha256(encoded).hexdigest(),
                    "at": datetime.now(UTC).isoformat(),
                }
            )
        return request_id, maximum

    def unknown(self, request_id, maximum, reason):
        with self.lock:
            self.append(
                {
                    "id": request_id,
                    "state": "UNKNOWN",
                    "charged_or_held_cny": maximum,
                    "reason": reason,
                    "at": datetime.now(UTC).isoformat(),
                }
            )

    def settle(self, request_id, maximum, value):
        usage = value.get("usage", {})
        if not all(
            type(usage.get(k)) is int and usage[k] >= 0
            for k in ("prompt_tokens", "completion_tokens")
        ):
            self.unknown(request_id, maximum, "MISSING_OR_INVALID_USAGE")
            return
        cached = usage.get(
            "prompt_cache_hit_tokens",
            usage.get("prompt_tokens_details", {}).get("cached_tokens", 0),
        )
        cached = min(usage["prompt_tokens"], max(0, cached)) if type(cached) is int else 0
        rates = self.pricing
        amount = (
            (
                (usage["prompt_tokens"] - cached) * rates["input_rate"]
                + cached * rates["cached_input_rate"]
                + usage["completion_tokens"] * rates["output_rate"]
            )
            * rates["safety_factor"]
            / 1_000_000
        )
        with self.lock:
            self.append(
                {
                    "id": request_id,
                    "state": "SETTLED",
                    "charged_or_held_cny": amount,
                    "reservation_cny": maximum,
                    "usage": usage,
                    "model": value.get("model"),
                    "response_id": value.get("id"),
                    "at": datetime.now(UTC).isoformat(),
                }
            )
        if amount > maximum:
            raise RuntimeError("PROVIDER_USAGE_EXCEEDED_RESERVATION")


class MeteredTransport(httpx.AsyncBaseTransport):
    def __init__(self, budget, phase, *, inner=None):
        self.budget, self.phase = budget, phase
        self.inner = inner or httpx.AsyncHTTPTransport(retries=0)

    async def handle_async_request(self, request):
        expected = urlparse(self.budget.base_url + "/chat/completions")
        if str(request.url).split("?")[0] != expected.geturl() or request.url.query:
            raise RuntimeError("MEMORY_BENCHMARK_ENDPOINT_MISMATCH")
        async with self.budget.semaphore:
            phase = self.phase() if callable(self.phase) else self.phase
            request_id, maximum = self.budget.reserve(json.loads(request.content), phase)
            try:
                response = await self.inner.handle_async_request(request)
                await response.aread()
                if response.status_code == 200:
                    try:
                        value = response.json()
                    except ValueError:
                        self.budget.unknown(request_id, maximum, "NON_JSON_RESPONSE")
                    else:
                        self.budget.settle(request_id, maximum, value)
                else:
                    self.budget.unknown(request_id, maximum, "HTTP_" + str(response.status_code))
                return response
            except BaseException as error:
                # Preserve cancellation/transport uncertainty; no automatic API retry.
                _, latest = self.budget.snapshot()
                if latest[request_id]["state"] == "RESERVED":
                    self.budget.unknown(request_id, maximum, type(error).__name__)
                raise

    async def aclose(self):
        await self.inner.aclose()
