"""One tick's view of a lane group: each lane's status, limit and cards, and the pick rule.

The pick fills lanes that have a health signal (the Spark pairs) first, choosing the lowest
engine load; lanes without one (the cloud vent) take cards only when no signal lane can, and
never while a signal lane is ``held`` (unhealthy, router unreadable, refused): an outage must
not turn into cloud spend. Each lane is judged on its own cards; the router's global total
gates nothing.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Mapping, Optional
from urllib.parse import urlsplit

from hermes_cli.kanban_lanes import Lane, evaluate

logger = logging.getLogger(__name__)

_rr = [0]
_ROUTER_CACHE: dict = {}
ROUTER_CACHE_SECONDS = 300.0
DEFAULT_KEY_ENV = "HERMES_CUSTOM_LITELLM_SINBROS_XYZ_API_KEY"


@dataclass
class LaneView:
    lane: Lane
    status: str
    reason: str
    limit: int
    cards: int = 0
    cooldown_until: Optional[float] = None
    held_age: Optional[float] = None

    @property
    def has_room(self) -> bool:
        return self.status == "open" and self.cards < self.limit


class LaneRouting:
    def __init__(self, name: str, group_model: Optional[str], views: dict, pairs: Optional[Mapping]) -> None:
        self.name = name
        self.group_model = group_model
        self.views = views
        self.pairs = {k: dict(v) for k, v in pairs.items()} if pairs is not None else None
        self.lacks: Callable[[str, str], bool] = lambda assignee, model: False
        self._absorbed = {}
        for model, view in views.items():
            for alias in view.lane.absorbs:
                self._absorbed.setdefault(alias, model)

    @classmethod
    def build(cls, name: str, group_model: Optional[str], lanes: Mapping[str, Lane], now: datetime, *,
              pairs: Optional[Mapping], cooling: Mapping[str, Optional[float]],
              refused: Mapping[str, str], held_ages: Mapping[str, Optional[float]]) -> LaneRouting:
        views = {}
        for model, lane in lanes.items():
            status, reason = evaluate(lane, now, pairs=pairs, cooling=bool(cooling.get(model)),
                                      refused=refused.get(model))
            views[model] = LaneView(lane, status, reason, lane.effective(now), 0,
                                    cooling.get(model), held_ages.get(model))
        return cls(name, group_model, views, pairs)

    def owner(self, model: Optional[str]) -> Optional[str]:
        """The lane a card on ``model`` (None = unstamped) counts against, if any."""
        if model in self.views:
            return model
        return self._absorbed.get(model if model is not None else self.group_model)

    def count(self, model: Optional[str]) -> None:
        key = self.owner(model)
        if key is None:
            return
        self.views[key].cards += 1
        pair = self.views[key].lane.pair
        if pair and self.pairs and pair in self.pairs:
            self.pairs[pair]["waiting"] = self.pairs[pair].get("waiting", 0) + 1

    def zero_lanes(self) -> list:
        return [m for m, v in self.views.items() if v.status == "zero"]

    def admits_stamped(self, assignee: str, model: str, lacks: Callable[[str, str], bool]) -> bool:
        view = self.views.get(model)
        if view is None:
            return True
        return view.has_room and not lacks(assignee, model)

    def pick(self, assignee: str, lacks: Callable[[str, str], bool]) -> Optional[str]:
        eligible = {m: v for m, v in self.views.items() if not lacks(assignee, m)}
        signal = {m: v for m, v in eligible.items() if v.lane.pair is not None}
        plain = {m: v for m, v in eligible.items() if v.lane.pair is None}
        room = [m for m, v in signal.items() if v.has_room]
        if room:
            def load(m: str) -> int:
                state = (self.pairs or {}).get(self.views[m].lane.pair, {})
                return int(state.get("running", 0)) + int(state.get("waiting", 0))
            best = min(load(m) for m in room)
            tied = [m for m in room if load(m) == best]
            chosen = tied[_rr[0] % len(tied)]
            _rr[0] += 1
            return chosen
        if signal and any(v.status == "held" for v in signal.values()):
            return None
        open_plain = [m for m, v in plain.items() if v.has_room]
        if not open_plain:
            return None
        best = min(plain[m].cards for m in open_plain)
        tied = [m for m in open_plain if plain[m].cards == best]
        chosen = tied[_rr[0] % len(tied)]
        _rr[0] += 1
        return chosen

    def report_lines(self, now: datetime) -> list:
        lines = []
        for model, v in self.views.items():
            pair = v.lane.pair
            sig = ""
            if pair:
                st = (self.pairs or {}).get(pair)
                sig = (f" pair {pair} running {st.get('running', 0)} waiting {st.get('waiting', 0)}"
                       if st and st.get("healthy") else f" pair {pair} unhealthy")
            extra = ""
            if v.cooldown_until:
                extra += f" cooldown until {datetime.fromtimestamp(v.cooldown_until).astimezone().isoformat(timespec='minutes')}"
            if v.held_age is not None:
                extra += f" held for {int(v.held_age // 60)} min"
            lines.append(
                f"lane {model}: {v.status}" + (f" ({v.reason})" if v.reason else "")
                + f", limit {v.lane.step.describe()}, effective {v.limit}, cards {v.cards}" + sig + extra)
        return lines


# ---------------------------------------------------------------- validator

def profile_lacks_model(profile: str, model: str, *, cache: dict) -> bool:
    """True when ``profile``'s config has a ``custom_providers`` model table and ``model`` is in
    none of them. An unreadable config or a profile with no table is not a refusal."""
    if profile not in cache:
        names: Optional[set] = None
        try:
            from hermes_cli.config import read_user_config_raw
            from hermes_cli.profiles import get_profile_dir
            cfg = read_user_config_raw(get_profile_dir(profile) / "config.yaml")
            providers = cfg.get("custom_providers") if isinstance(cfg, Mapping) else None
            if isinstance(providers, list) and providers:
                names = set()
                for entry in providers:
                    models = entry.get("models") if isinstance(entry, Mapping) else None
                    if isinstance(models, Mapping):
                        names.update(str(k) for k in models)
                    elif isinstance(models, list):
                        names.update(str(m) for m in models)
                    if isinstance(entry, Mapping) and entry.get("model"):
                        names.add(str(entry["model"]))
        except Exception:
            names = None
        cache[profile] = names
    names = cache[profile]
    return names is not None and model not in names


def router_lacks_models(url: Optional[str], key_env: str, models: list, *, now: Optional[float] = None) -> dict:
    """``{model: reason}`` for lane models the router does not list. Any answer other than a
    parseable 200 (no key, outage, 401, odd body) is skipped with one warning: it must never
    freeze dispatch."""
    if not url or not models:
        return {}
    now = time.time() if now is None else now
    hit = _ROUTER_CACHE.get(url)
    if hit is None or now - hit[0] > ROUTER_CACHE_SECONDS:
        served: Optional[set] = None
        key = os.environ.get(key_env, "")
        try:
            if not key:
                raise RuntimeError(f"{key_env} is not set")
            parts = urlsplit(url)
            req = urllib.request.Request(f"{parts.scheme}://{parts.netloc}/v1/models",
                                         headers={"Authorization": f"Bearer {key}", "User-Agent": "kanban-lanes/1.0"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            ids = {str(m["id"]) for m in body["data"]}
            if ids:
                served = ids
        except Exception as exc:
            logger.warning("kanban lanes: router model list unavailable (%s); not validating against it", exc)
        _ROUTER_CACHE[url] = hit = (now, served)
    served = hit[1]
    if served is None:
        return {}
    return {m: "router does not serve this model" for m in models if m not in served}
