"""Skip list: symbols that must not receive NEW entries.

The file (trading/v2/skip_list.json by default) is shared between writers:
  * scripts/update_earnings_skip_list.py  (source "earnings", weekday cron)
  * any future news filter                (source "news")
  * manual edits                          (source "manual")

Schema:
    {
      "updated_at": "<ISO timestamp>",
      "entries": [
        {"symbol": "MU", "source": "earnings", "reason": "...",
         "added_at": "<ISO>", "expires_at": "<ISO>",
         "earnings_date": "YYYY-MM-DD"}      # earnings_date optional
      ]
    }

The trader only READS this file, and fails OPEN: a missing, empty or
malformed file means "no skips", never "no trading". Each writer replaces
only its own source's entries (update_skip_list), so the earnings cron
cannot wipe news or manual blocks.
"""
import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from core.session import CENTRAL

log = logging.getLogger(__name__)

V2_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SKIP_LIST_PATH = V2_DIR / "skip_list.json"


def resolve_skip_list_path(config: Optional[dict] = None, config_dir: Optional[Path] = None) -> Path:
    """Path from config["skip_list"]["path"], else skip_list.json beside config.yaml."""
    base = Path(config_dir) if config_dir else V2_DIR
    raw = ((config or {}).get("skip_list") or {}).get("path")
    if not raw:
        return base / "skip_list.json"
    p = Path(str(raw)).expanduser()
    return p if p.is_absolute() else base / p


def _now(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(CENTRAL)
    if now.tzinfo is None:
        return now.replace(tzinfo=CENTRAL)
    return now


def parse_ts(value) -> Optional[datetime]:
    """ISO timestamp -> aware datetime (naive values are read as Central)."""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=CENTRAL)
    return ts


def is_active(entry: dict, now: datetime) -> bool:
    """An entry is active until its expires_at. No expires_at = active."""
    if not isinstance(entry, dict) or not entry.get("symbol"):
        return False
    if not entry.get("expires_at"):
        return True
    exp = parse_ts(entry.get("expires_at"))
    if exp is None:
        # Unparseable expiry: keep the block (it was added on purpose) but say so.
        log.warning("skip_list: %s has unparseable expires_at %r; treating as active",
                    entry.get("symbol"), entry.get("expires_at"))
        return True
    return now <= exp


def read_skip_list(path) -> Optional[dict]:
    """Raw file contents, or None if missing/empty/invalid. Never raises."""
    p = Path(path)
    try:
        text = p.read_text()
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("skip_list: could not read %s: %s", p, e)
        return None
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except Exception as e:
        log.warning("skip_list: %s is not valid JSON (%s); ignoring it", p, e)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
        log.warning("skip_list: %s has an unexpected structure; ignoring it", p)
        return None
    return data


def load_active_skip_list(path, now: Optional[datetime] = None) -> dict:
    """Active (non-expired) entries keyed by UPPERCASE symbol. Fail-open -> {}."""
    now = _now(now)
    data = read_skip_list(path)
    if not data:
        return {}
    active: dict = {}
    for entry in data.get("entries", []):
        try:
            if not is_active(entry, now):
                continue
            sym = str(entry["symbol"]).upper()
        except Exception as e:
            log.warning("skip_list: bad entry %r skipped: %s", entry, e)
            continue
        prev = active.get(sym)
        # Same symbol from two sources: keep the one that expires last.
        if prev is not None:
            pe, ce = parse_ts(prev.get("expires_at")), parse_ts(entry.get("expires_at"))
            if pe is None or (ce is not None and ce <= pe):
                continue
        active[sym] = entry
    return active


def update_skip_list(path, source: str, new_entries: list, now: Optional[datetime] = None) -> dict:
    """Replace all entries for `source`, keep active entries of other sources.

    Expired entries are pruned. Written atomically (temp file + os.replace).
    Returns the document written.
    """
    now = _now(now)
    p = Path(path)
    existing = read_skip_list(p) or {}
    kept = []
    for entry in existing.get("entries", []) or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("source", "")) == str(source):
            continue
        if is_active(entry, now):
            kept.append(entry)
    fresh = []
    for entry in new_entries or []:
        e = dict(entry)
        e["symbol"] = str(e.get("symbol", "")).upper()
        e["source"] = str(source)
        e.setdefault("added_at", now.isoformat(timespec="seconds"))
        fresh.append(e)
    doc = {"updated_at": now.isoformat(timespec="seconds"), "entries": kept + fresh}

    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)   # mkstemp creates 0600; keep it normally readable
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return doc
