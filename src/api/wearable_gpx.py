"""Normalize points from marked synthetic GPX 1.1 tracks, routes and waypoints."""

from collections.abc import Iterator
from typing import Any
from xml.etree.ElementTree import Element

from .wearable_xml import (
    append_record,
    child_text,
    invalid,
    measurement,
    namespace,
    numeric,
    parse_xml,
    times,
)

GPX_NAMESPACE = "{http://www.topografix.com/GPX/1/1}"
GPX_ROOTS = {"gpx", GPX_NAMESPACE + "gpx"}


def _points(root: Element, prefix: str) -> Iterator[tuple[Element, dict[str, int]]]:
    occurrences = {"wpt": 0, "rte": 0, "trk": 0}
    for element in root:
        name = element.tag.removeprefix(prefix)
        if name not in occurrences or element.tag != prefix + name:
            continue
        ordinal = occurrences[name]
        occurrences[name] += 1
        if name == "wpt":
            yield element, {"point_index": ordinal}
        elif name == "rte":
            for point_index, point in enumerate(element.iterfind(prefix + "rtept")):
                yield point, {"route_index": ordinal, "point_index": point_index}
        else:
            for segment_index, segment in enumerate(element.iterfind(prefix + "trkseg")):
                for point_index, point in enumerate(segment.iterfind(prefix + "trkpt")):
                    yield (
                        point,
                        {
                            "track_index": ordinal,
                            "segment_index": segment_index,
                            "point_index": point_index,
                        },
                    )


def parse(raw: bytes) -> list[dict[str, Any]]:
    root = parse_xml(raw, GPX_ROOTS)
    prefix = namespace(root)
    if root.get("version", "1.1") != "1.1":
        invalid()

    records = []
    for index, (point, group) in enumerate(_points(root, prefix)):
        source = {
            "format": "gpx",
            "record_type": point.tag.removeprefix(prefix),
            "index": index,
            **group,
        }
        if root.get("creator"):
            source["application"] = root.get("creator")
        observed_at = times(child_text(point, prefix + "time"))
        latitude = point.get("lat")
        longitude = point.get("lon")
        if latitude is None or longitude is None:
            invalid()
        latitude_degrees = numeric(latitude, -90, 90)
        longitude_degrees = numeric(longitude, -180, 180)
        if longitude_degrees == 180:
            invalid()
        append_record(
            records,
            measurement("latitude", "deg", latitude, latitude_degrees, observed_at, source),
        )
        append_record(
            records,
            measurement("longitude", "deg", longitude, longitude_degrees, observed_at, source),
        )
        elevation = child_text(point, prefix + "ele")
        if elevation is not None:
            append_record(
                records,
                measurement("elevation", "m", elevation, numeric(elevation), observed_at, source),
            )
    return records
