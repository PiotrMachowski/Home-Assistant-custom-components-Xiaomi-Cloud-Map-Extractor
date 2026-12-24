import logging
from typing import Self

from miio import DeviceException
from vacuum_map_parser_base.image_generator import ImageGenerator
from vacuum_map_parser_base.map_data import MapData, Point
from vacuum_map_parser_roborock.map_data_parser_e2 import RoborockE2MapDataParser

from .base.model import VacuumConfig
from .vacuum_roborock import RoborockCloudVacuum

_LOGGER = logging.getLogger(__name__)

# states in which the robot is on its dock: charging, updating, fully charged
DOCKED_STATES = [8, 14, 100]


class RoborockE2CloudVacuum(RoborockCloudVacuum):
    """roborock.vacuum.e2: uses its own map format and requests the map name with get_map.

    The robot position in the map file is the last one the robot uploaded; it is not
    updated after the robot has docked. Like the vendor app, the robot is drawn on the
    charger while it is docked.
    """

    MODELS = ["roborock.vacuum.e2"]

    _e2_map_data_parser: RoborockE2MapDataParser
    _e2_image_generator: ImageGenerator

    def __init__(self: Self, vacuum_config: VacuumConfig) -> None:
        super().__init__(vacuum_config)
        # parsed without drawables: the robot may have to be moved to the charger before drawing
        self._e2_map_data_parser = RoborockE2MapDataParser(
            vacuum_config.palette,
            vacuum_config.sizes,
            [],
            vacuum_config.image_config,
            vacuum_config.texts,
        )
        self._e2_image_generator = ImageGenerator(
            vacuum_config.palette,
            vacuum_config.sizes,
            vacuum_config.drawables,
            vacuum_config.image_config,
            vacuum_config.texts,
        )

    @property
    def map_archive_extension(self: Self) -> str:
        return "bin"

    @property
    def map_data_parser(self: Self) -> RoborockE2MapDataParser:
        return self._e2_map_data_parser

    def decode_and_parse(self: Self, raw_map: bytes) -> MapData:
        map_data = self._e2_map_data_parser.parse(self._e2_map_data_parser.unpack_map(raw_map))
        if map_data.charger is not None and self._is_docked():
            angle = map_data.vacuum_position.a if map_data.vacuum_position is not None else None
            map_data.vacuum_position = Point(map_data.charger.x, map_data.charger.y, angle)
        if map_data.image is not None and not map_data.image.is_empty:
            self._e2_image_generator.draw_map(map_data)
        return map_data

    def _is_docked(self: Self) -> bool:
        try:
            state_code = self._vacuum.status().state_code  # todo async
        except (DeviceException, OSError) as exc:
            _LOGGER.debug("Could not get the vacuum status, using the robot position of the map: %s", exc)
            return False
        _LOGGER.debug("Vacuum status: %d", state_code)
        return state_code in DOCKED_STATES

    def _request_map_name(self: Self) -> str:
        return self._vacuum.send("get_map")[0]
