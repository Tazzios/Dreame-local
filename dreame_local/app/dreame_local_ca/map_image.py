"""Kartenbild der Tasshack-Integration: kein veraltetes Bild ausliefern.

``DreameVacuumCameraEntity.async_camera_image`` gibt sofort das vorige Bild
zurueck, wenn gerade ein anderes gezeichnet wird. Beim Etagenwechsel aendert
sich die Bildadresse mehrmals kurz hintereinander: Der Browser bekommt dann
unter der neuen Adresse das Bild der alten Etage und fragt erst wieder, wenn
sich die Adresse das naechste Mal aendert.

Die Bridge umhuellt die Methode: Passt das gezeichnete Bild nicht zum
aktuellen Kartenstand, wartet die Anfrage kurz und zeichnet neu.

Direkt nach dem Wechsel zeigt die Integration ausserdem die gespeicherte Karte,
bis der Roboter nach etwa 3 s seine eigene schickt. Die gespeicherte enthaelt
auch ausgeblendete Raeume und ist dann deutlich groesser. Die Bridge merkt sich
deshalb beim Verlassen einer Etage deren letzte Karte und zeigt diese.

Die Dateien der Integration bleiben unveraendert.
"""
from __future__ import annotations

import asyncio
import copy
import functools
import importlib
import logging
import sys
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

CAMERA_MODULE = "custom_components.dreame_vacuum.camera"
CAMERA_CLASS = "DreameVacuumCameraEntity"
MAP_MODULE = "custom_components.dreame_vacuum.dreame.map"
EDITOR_CLASS = "DreameMapVacuumMapEditor"

# Was Ausschnitt und Aussehen der Karte bestimmt. Die Raeume gehoeren dazu: Die
# Integration haelt sonst auch fuer ausgeblendete Raeume Platz im Bild frei.
# Zonen und Sperrflaechen kommen weiter aus der gespeicherten Karte.
PICTURE_FIELDS = (
    "data",
    "pixel_type",
    "dimensions",
    "optimized_pixel_type",
    "optimized_dimensions",
    "combined_pixel_type",
    "combined_dimensions",
    "charger_position",
    "optimized_charger_position",
    "need_optimization",
    "need_combine",
    "segments",
    "unmapped_segments",
    "cleaning_sequence",
    "cleanset",
    "floor_material",
    "furnitures",
    "furniture_version",
)
_LAST_MAPS = "_dreame_local_last_maps"

# Waehrend einer Reinigung aendert sich die Karte staendig. Nach so vielen
# Versuchen geht das neueste vorhandene Bild hinaus.
MAX_ROUNDS = 4
_MARK = "_dreame_local_fresh_image"


def is_outdated(entity: Any) -> bool:
    """True, wenn das letzte Bild nicht den aktuellen Kartenstand zeigt."""
    try:
        if not entity.device or not entity.device.cloud_connected:
            return False
        if entity.map_index == 0 and not entity.device.status.located:
            return False
        map_data = entity._map_data
        wanted = map_data.last_updated if map_data else None
        return bool(wanted) and entity._last_rendered != wanted
    except AttributeError:
        # Andere Version der Integration: Verhalten nicht aendern.
        return False


def patch_class(cls: Any) -> bool:
    """Umhuellt die Bildmethode. True, wenn sie neu umhuellt wurde."""
    original = getattr(cls, "async_camera_image", None)
    if original is None or getattr(original, _MARK, False):
        return False

    @functools.wraps(original)
    async def async_camera_image(self, *args: Any, **kwargs: Any) -> Any:
        image = await original(self, *args, **kwargs)
        for _ in range(MAX_ROUNDS):
            if not is_outdated(self):
                break
            task = getattr(self, "_render_task", None)
            if task is not None and not task.done():
                await asyncio.shield(task)
            else:
                await asyncio.sleep(0.25)
            image = await original(self, *args, **kwargs)
        return image

    setattr(async_camera_image, _MARK, True)
    cls.async_camera_image = async_camera_image
    return True


def _layout(map_data: Any) -> tuple[Any, list[int]]:
    """Aendert sich das, passt eine gemerkte Karte nicht mehr."""
    return map_data.rotation, sorted(map_data.hidden_segments or [])


def remember_map(manager: Any) -> None:
    """Merkt sich das Kartenbild der Etage, die gerade verlassen wird."""
    current = manager._map_data
    map_id = manager._selected_map_id
    if (
        not current
        or not map_id
        or current.saved_map_id != map_id
        or current.saved_map_status != 2
        or current.frame_id is None  # noch das Zwischenbild der Integration
        or current.empty_map
        or current.temporary_map
    ):
        return
    fields = {name: copy.deepcopy(getattr(current, name)) for name in PICTURE_FIELDS}
    manager.__dict__.setdefault(_LAST_MAPS, {})[map_id] = (_layout(current), fields)


def recall_map(manager: Any, map_id: int) -> bool:
    """Setzt das gemerkte Kartenbild in das Zwischenbild ein."""
    layout, fields = manager.__dict__.get(_LAST_MAPS, {}).get(map_id, (None, None))
    current = manager._map_data
    if (
        fields is None
        or not current
        or current.saved_map_id != map_id
        or current.frame_id is not None
        or _layout(current) != layout
    ):
        return False
    for name, value in fields.items():
        setattr(current, name, copy.deepcopy(value))
    return True


def patch_editor(cls: Any) -> bool:
    """Umhuellt den Etagenwechsel. True, wenn er neu umhuellt wurde.

    Nur ``set_selected_map``: ``set_current_map`` dient auch dem Ersetzen und
    Wiederherstellen von Karten, dort waere das gemerkte Bild falsch.
    """
    original = getattr(cls, "set_selected_map", None)
    if original is None or getattr(original, _MARK, False):
        return False

    @functools.wraps(original)
    def set_selected_map(self, map_id: int) -> Any:
        manager = self.map_manager
        changes = map_id != manager._selected_map_id
        if changes:
            _quietly(remember_map, manager)
        result = original(self, map_id)
        if changes:
            _quietly(recall_map, manager, map_id)
        return result

    setattr(set_selected_map, _MARK, True)
    cls.set_selected_map = set_selected_map
    return True


def _quietly(func: Callable[..., Any], *args: Any) -> None:
    """Der Etagenwechsel darf an der Bildkorrektur nie scheitern."""
    try:
        func(*args)
    except Exception as exc:
        _LOGGER.debug("Kartenbild nicht uebernommen: %s", exc)


def _patch(name: str, cls_name: str, patch: Callable[[Any], bool], importer: Callable[[str], Any]) -> bool:
    module = sys.modules.get(name)
    if module is None:
        try:
            module = importer(name)
        except Exception:
            return False
    cls = getattr(module, cls_name, None)
    return cls is not None and patch(cls)


def install_map_image_fix(importer: Callable[[str], Any] = importlib.import_module) -> bool:
    """Wirkt auch auf schon angelegte Kameras, ein Neuladen ist nicht noetig."""
    camera = _patch(CAMERA_MODULE, CAMERA_CLASS, patch_class, importer)
    editor = _patch(MAP_MODULE, EDITOR_CLASS, patch_editor, importer)
    return camera or editor
