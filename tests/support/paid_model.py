"""Shared synthetic paid model setup for component and process tests."""

from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import SecretStr


def approved_live(core, tmp_path, **changes):
    from companion.config import PaidModelApproval

    timezone = changes.get("timezone", "Asia/Shanghai")
    now = datetime.fromisoformat(core.clock()).astimezone(ZoneInfo(timezone))
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Include the entire following month for scenarios advancing across a daily reset.
    extra_year, end_month = divmod(start.month - 1 + 2, 12)
    end = start.replace(year=start.year + extra_year, month=end_month + 1)
    values = dict(
        live_approved=True,
        window_id="offline-window-1",
        approval_sha256="a" * 64,
        provider="offline-fixture",
        model="offline-text",
        endpoint="https://synthetic.invalid/v1",
        currency="USD",
        timezone=timezone,
        starts_at=start,
        expires_at=end,
        rates_valid_until=end,
        input_rate=1000000,
        cached_input_rate=100000,
        output_rate=2000000,
        max_input_tokens=20000,
        max_output_tokens=1000,
        per_request_calls=3,
        daily_calls=10,
        window_calls=20,
        concurrency=2,
        journal_path=str(tmp_path / "budget.jsonl"),
    )
    values.update(changes)
    core.settings.paid_model = PaidModelApproval.model_validate(values)
    core.settings.mode = "live"
    core.settings.provider = values["provider"]
    core.settings.model_name = values["model"]
    core.settings.model_url = values["endpoint"]
    core.settings.model_key = SecretStr("synthetic-key")
    for name in ("input_rate", "cached_input_rate", "output_rate"):
        setattr(core.settings, name, values[name])
    return core.settings.paid_model
