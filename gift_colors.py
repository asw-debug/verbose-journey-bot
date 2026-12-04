"""Compare the model and backdrop palettes from public Fragment previews."""

from __future__ import annotations

import asyncio
import colorsys
import json
import math
import re
import time
from collections import Counter, OrderedDict, deque
from itertools import islice

from aiohttp import ClientError, ClientTimeout


_GIFT_URL = re.compile(r"https://t\.me/nft/([a-zA-Z0-9]{1,80}-[0-9]{1,18})/?")
_PREVIEW = "https://nft.fragment.com/gift/"
_MAX_PREVIEW = 1_500_000
_TIMEOUT = ClientTimeout(total=3)
_NEUTRAL_CHROMA = 0.12
_MAX_LAYERS = 2_000
_MAX_COLORS = 8_192
_BACKDROP_COLORS = 16
_Point = tuple[float, float, float]
_Color = tuple[_Point, float]


class GiftColors:
    def __init__(self, session):
        self._session = session
        self._cache = OrderedDict()
        self._pending: set[tuple[str, str, str]] = set()

    def _key(self, lot) -> tuple[str, str, str]:
        return tuple(" ".join(part.casefold().split()) for part in (lot.collection, lot.model, lot.backdrop))

    def note(self, lot) -> str | None:
        entry = self._cache.get(self._key(lot))
        if entry is None or entry[0] < time.monotonic():
            return None
        score = entry[1]
        if score is None:
            return "🎨 Монохром · палитра недоступна"
        if score >= 0.76:
            return "🎨 Монохром · основные цвета модели близки к фону"
        if score <= 0.63:
            return "🎨 Монохром · явного совпадения цветов нет"
        return "🎨 Монохром · частичное совпадение цветов"

    async def lookup(self, lot) -> None:
        key = self._key(lot)
        match = _GIFT_URL.fullmatch(lot.nft_url or "")
        if not match or not all(key) or self.note(lot) or key in self._pending or len(self._pending) >= 2:
            return
        self._pending.add(key)
        try:
            score = await self._fetch(match[1].lower())
            ttl = 24 * 3600 if score is not None else 120
            self._cache[key] = (time.monotonic() + ttl, score)
            self._cache.move_to_end(key)
            if len(self._cache) > 1024:
                self._cache.popitem(last=False)
        finally:
            self._pending.discard(key)

    async def _fetch(self, slug: str) -> float | None:
        try:
            async with self._session.get(
                f"{_PREVIEW}{slug}.lottie.json", timeout=_TIMEOUT, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    if len(data) + len(chunk) > _MAX_PREVIEW:
                        return None
                    data.extend(chunk)
            return await asyncio.to_thread(monochrome_score, json.loads(data))
        except (ClientError, TimeoutError, ValueError, RecursionError):
            return None


def _objects(value):
    return (item for item in value if isinstance(item, dict)) if isinstance(value, list) else ()


def _constant(property_, fallback=None):
    if not isinstance(property_, dict):
        return fallback
    value = property_.get("k", fallback)
    if property_.get("a") and isinstance(value, list):
        frame = next(_objects(value), {})
        return frame.get("s", fallback)
    return value


def _number(value, fallback):
    if type(value) not in (int, float) or not -1_000_000 <= value <= 1_000_000:
        return fallback
    return value


def _opacity(property_) -> float:
    if not isinstance(property_, dict):
        return 1.0
    values = [property_.get("k")]
    if property_.get("a"):
        values = [frame["s"] for frame in _objects(property_.get("k")) if "s" in frame]
    levels = [value[0] if isinstance(value, list) and value else value for value in values]
    if not levels:
        return 1.0
    return sum(min(100, max(0, _number(level, 100))) for level in levels) / (100 * len(levels))


def _rgb(value) -> _Point | None:
    if not isinstance(value, list) or len(value) < 3:
        return None
    if any(type(x) not in (int, float) or not 0 <= x <= 1 for x in value[:3]):
        return None
    return tuple(value[:3])


def _fill_colors(shape) -> list[_Point]:
    if shape.get("ty") == "fl":
        color = _rgb(_constant(shape.get("c")))
        return [color] if color is not None else []
    gradient = shape.get("g")
    if shape.get("ty") != "gf" or not isinstance(gradient, dict):
        return []
    stops = _constant(gradient.get("k"))
    count = gradient.get("p")
    if not isinstance(stops, list) or type(count) is not int or not 1 <= count <= 32:
        return []
    return [color for i in range(count) if (color := _rgb(stops[i * 4 + 1:i * 4 + 4])) is not None]


def _path_weight(shape) -> float:
    size = _constant(shape.get("s"))
    if shape.get("ty") in ("el", "rc") and isinstance(size, list) and len(size) >= 2:
        if all(type(axis) in (float, int) and 0 <= axis <= 2000 for axis in size[:2]):
            return float(size[0] * size[1])
    path = _constant(shape.get("ks"))
    if isinstance(path, list):
        path = next(_objects(path), None)
    vertices = path.get("v") if isinstance(path, dict) else None
    if not isinstance(vertices, list) or not 3 <= len(vertices) <= 500:
        return 0.0
    points = [p for p in vertices if isinstance(p, list) and len(p) == 2
              and all(type(axis) in (float, int) and -2000 <= axis <= 2000 for axis in p)]
    if len(points) < 3:
        return 0.0
    return abs(sum(a[0] * b[1] - a[1] * b[0] for a, b in zip(points, points[1:] + points[:1]))) / 2


def _palette(shapes) -> list[_Color]:
    groups = deque([shapes])
    colors = []
    for _ in range(5000):
        if not groups:
            break
        group = [s for s in _objects(groups.popleft()) if not s.get("hd")]
        groups.extend(s.get("it") for s in group if s.get("ty") == "gr")
        fills = [(color, opacity) for s in group for color in _fill_colors(s) if (opacity := _opacity(s.get("o"))) > 0]
        if fills:
            area = sum(_path_weight(s) for s in group)
            weight = max(1.0, math.sqrt(area)) / len(fills)
            colors.extend((color, weight * opacity) for color, opacity in fills)
    return colors


def _layer_palette(root, assets, start: float, end: float) -> list[_Color]:
    inbox = deque([(root, start, end, 1.0, frozenset())])
    colors = []
    for processed in range(_MAX_LAYERS):
        if not inbox:
            break
        layer, start, end, exposure, parents = inbox.popleft()
        if layer.get("hd") or layer.get("td"):
            continue
        first = max(start, _number(layer.get("ip"), start))
        last = min(end, _number(layer.get("op"), end))
        transform = layer.get("ks")
        opacity = _opacity(transform.get("o")) if isinstance(transform, dict) else 1.0
        if last <= first or not opacity:
            continue
        exposure *= (last - first) / (end - start) * opacity
        colors.extend((color, weight * exposure) for color, weight in _palette(layer.get("shapes")))
        if len(colors) > _MAX_COLORS:
            return []
        ref = layer.get("refId")
        if isinstance(ref, str) and ref in assets and ref not in parents and len(parents) < 32:
            offset = _number(layer.get("st"), 0)
            stretch = _number(layer.get("sr"), 1)
            stretch = stretch if 0.001 <= stretch <= 1000 else 1
            child_start, child_end = (first - offset) / stretch, (last - offset) / stretch
            ancestry = parents | {ref}
            children = _objects(assets[ref].get("layers"))
            remaining = _MAX_LAYERS - 1 - processed - len(inbox)
            extra = list(islice(children, remaining + 1))
            if len(extra) > remaining:
                return []
            inbox.extend((child, child_start, child_end, exposure, ancestry) for child in extra)
    return colors


def _hue_chroma(color: _Point) -> tuple[float, float]:
    return colorsys.rgb_to_hsv(*color)[0], max(color) - min(color)


def _color_similarity(model: tuple[float, float], backdrop: tuple[float, float]) -> float:
    model_hue, model_chroma = model
    background_hue, background_chroma = backdrop
    gap = abs(model_hue - background_hue)
    hue_distance = min(gap, 1 - gap)
    hue_match = min(1.0, max(0.0, (0.09 - hue_distance) / 0.06))
    chroma_penalty = min(0.65, 1.8 * max(0.0, abs(model_chroma - background_chroma) - 0.22))
    return hue_match * (1 - chroma_penalty)


def monochrome_score(document: object) -> float | None:
    if not isinstance(document, dict):
        return None
    layers = {l.get("nm"): l for l in _objects(document.get("layers")) if isinstance(l.get("nm"), str)}
    if not {"Gift", "Background"} <= layers.keys():
        return None
    assets = {a["id"]: a for a in _objects(document.get("assets")) if isinstance(a.get("id"), str)}
    first = _number(document.get("ip"), 0)
    last = _number(document.get("op"), first + 180)
    if last <= first:
        return None
    model = _layer_palette(layers["Gift"], assets, first, last)
    backdrop = _layer_palette(layers["Background"], assets, first, last)
    total = sum(weight for _, weight in model)
    if total <= 0 or not backdrop:
        return None

    background_weights = Counter()
    for color, weight in backdrop:
        background_weights[_hue_chroma(color)] += weight
    backdrop_hues = [hue for hue, _ in background_weights.most_common(_BACKDROP_COLORS) if hue[1] > _NEUTRAL_CHROMA]
    model_hues = [(_hue_chroma(color), weight) for color, weight in model]
    if not backdrop_hues:
        return sum(weight for (_, chroma), weight in model_hues if chroma <= 0.16) / total

    chromatic_model = [(hue, weight) for hue, weight in model_hues if hue[1] > _NEUTRAL_CHROMA]
    matching = sum(weight * max(_color_similarity(hue, background) for background in backdrop_hues)
                   for hue, weight in chromatic_model)
    # Highlights and neutral paper can accompany a color. A small accent alone cannot establish one.
    return matching / max(0.3 * total, sum(weight for _, weight in chromatic_model))
