"""CA-Bridge: Nach dem Etagenwechsel nicht das alte Kartenbild ausliefern."""
import asyncio
import importlib.util
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "dreame_local" / "app" / "dreame_local_ca" / "map_image.py"
spec = importlib.util.spec_from_file_location("dreame_local_ca_map_image", PY)
map_image = importlib.util.module_from_spec(spec)
spec.loader.exec_module(map_image)  # type: ignore[union-attr]


def camera_class():
    class Camera:
        """Ablauf wie in Tasshack 2.0.5, nur ohne echtes Zeichnen."""

        def __init__(self):
            self.device = types.SimpleNamespace(
                cloud_connected=True, status=types.SimpleNamespace(located=True)
            )
            self.map_index = 0
            self._map_data = types.SimpleNamespace(last_updated=1.0, name="unten")
            self._last_rendered = -1
            self._image = None
            self._render_task = None
            self.renders = 0

        async def _render(self):
            data = self._map_data
            wanted = data.last_updated
            name = data.name
            await asyncio.sleep(0.05)
            self._image = name
            self._last_rendered = wanted
            self.renders += 1

        async def async_camera_image(self, width=None, height=None):
            busy = self._render_task is not None and not self._render_task.done()
            if not busy and self._last_rendered != self._map_data.last_updated:
                self._render_task = asyncio.ensure_future(self._render())
                await asyncio.shield(self._render_task)
            return self._image

    return Camera


async def switch_floor(camera):
    await camera.async_camera_image()
    camera._map_data = types.SimpleNamespace(last_updated=2.0, name="oben")
    first = asyncio.ensure_future(camera.async_camera_image())
    await asyncio.sleep(0.01)
    camera._map_data = types.SimpleNamespace(last_updated=3.0, name="oben")
    return await camera.async_camera_image(), await first


class MapImageTests(unittest.TestCase):
    def test_original_serves_old_floor(self):
        second, _ = asyncio.run(switch_floor(camera_class()()))
        self.assertEqual(second, "unten")

    def test_patched_serves_new_floor(self):
        cls = camera_class()
        self.assertTrue(map_image.patch_class(cls))
        self.assertEqual(asyncio.run(switch_floor(cls())), ("oben", "oben"))

    def test_patches_only_once(self):
        cls = camera_class()
        self.assertTrue(map_image.patch_class(cls))
        self.assertFalse(map_image.patch_class(cls))

    def test_current_image_is_not_rendered_again(self):
        cls = camera_class()
        map_image.patch_class(cls)
        camera = cls()

        async def run():
            await camera.async_camera_image()
            await camera.async_camera_image()

        asyncio.run(run())
        self.assertEqual(camera.renders, 1)

    def test_ends_when_map_keeps_changing(self):
        cls = camera_class()
        map_image.patch_class(cls)
        camera = cls()
        original = camera._render

        async def render():
            await original()
            camera._map_data.last_updated += 1

        camera._render = render
        self.assertEqual(asyncio.run(asyncio.wait_for(camera.async_camera_image(), 5)), "unten")
        self.assertLessEqual(camera.renders, map_image.MAX_ROUNDS + 1)

    def test_other_versions_are_left_alone(self):
        self.assertFalse(map_image.is_outdated(types.SimpleNamespace(device=None)))
        self.assertFalse(map_image.is_outdated(object()))
        self.assertFalse(map_image.patch_class(type("Other", (), {})))

    def test_missing_integration(self):
        def importer(_name):
            raise ImportError

        self.assertFalse(map_image.install_map_image_fix(importer))


def map_data(map_id, picture, frame_id=7, hidden=(8,), status=2):
    fields = {name: None for name in map_image.PICTURE_FIELDS}
    rooms = [2, 8] if frame_id is None else [2]
    fields.update(pixel_type=[picture], dimensions=[len(picture)], segments=rooms)
    return types.SimpleNamespace(
        **fields, saved_map_id=map_id, saved_map_status=status, frame_id=frame_id,
        empty_map=False, temporary_map=False, rotation=0, hidden_segments=list(hidden),
        no_go_areas="neu" if frame_id is None else "alt",
    )


def editor_class():
    class Manager:
        def __init__(self):
            self._selected_map_id = 1
            self._map_data = map_data(1, "klein")
            self.hidden = (8,)

    class Editor:
        def __init__(self):
            self.map_manager = Manager()

        def set_selected_map(self, map_id):
            if map_id != self.map_manager._selected_map_id:
                self.map_manager._selected_map_id = map_id
                self.map_manager._map_data = map_data(
                    map_id, "gross mit allem", None, self.map_manager.hidden
                )

    return Editor


class FloorSwitchTests(unittest.TestCase):
    def setUp(self):
        cls = editor_class()
        self.assertTrue(map_image.patch_editor(cls))
        self.assertFalse(map_image.patch_editor(cls))
        self.editor = cls()
        self.manager = self.editor.map_manager

    def picture(self):
        return self.manager._map_data.pixel_type[0]

    def test_returning_shows_last_picture_with_current_settings(self):
        self.editor.set_selected_map(3)
        self.assertEqual(self.picture(), "gross mit allem")  # noch nie gesehen
        self.editor.set_selected_map(1)
        self.assertEqual(self.picture(), "klein")
        self.assertEqual(self.manager._map_data.dimensions, [5])
        self.assertEqual(self.manager._map_data.segments, [2])
        self.assertEqual(self.manager._map_data.no_go_areas, "neu")
        self.assertIsNone(self.manager._map_data.frame_id)

    def test_quick_switching_keeps_the_real_picture(self):
        for map_id in (3, 1, 3, 1):
            self.editor.set_selected_map(map_id)
        self.assertEqual(self.picture(), "klein")

    def test_changed_hidden_rooms_drop_the_picture(self):
        self.editor.set_selected_map(3)
        self.manager.hidden = ()
        self.editor.set_selected_map(1)
        self.assertEqual(self.picture(), "gross mit allem")

    def test_remembered_picture_is_a_copy(self):
        old = self.manager._map_data
        self.editor.set_selected_map(3)
        old.pixel_type[0] = "kaputt"
        self.editor.set_selected_map(1)
        self.assertEqual(self.picture(), "klein")

    def test_same_floor_and_failures_do_not_disturb(self):
        self.editor.set_selected_map(1)
        self.assertEqual(self.picture(), "klein")
        self.manager._map_data = object()
        self.editor.set_selected_map(3)
        self.assertEqual(self.manager._selected_map_id, 3)


if __name__ == "__main__":
    unittest.main()
