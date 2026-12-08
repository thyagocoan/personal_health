import io
import json
import stat
import struct
import zipfile
from pathlib import Path

import pytest
from fitdecode.utils import compute_crc

from api.wearables import InvalidWearable, NonSyntheticWearable, parse_wearable

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _fixture(name: str) -> bytes:
    return (FIXTURES / f"wearable-{name}").read_bytes()


def _zip(*entries: tuple[str | zipfile.ZipInfo, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for path, data in entries:
            archive.writestr(path, data)
    return output.getvalue()


def test_apple_xml_and_zip_normalize_with_units_device_and_dst():
    result = parse_wearable(_fixture("apple.xml"), "apple-health")
    assert result == parse_wearable(_fixture("apple.zip"), "apple-health")
    assert result["schema_version"] == 1
    assert result["source_format"] == "apple-health" and result["synthetic"]
    metrics = {record["metric"]: record for record in result["records"]}
    heart = metrics["heart_rate"]
    assert (heart["value"], heart["unit"], heart["original_unit"]) == (72, "bpm", "count/min")
    assert heart["start_at"] == "2026-01-03T21:00:00Z"
    assert heart["end_at"] == "2026-01-03T21:00:05Z"
    assert heart["original_start_offset"] == "+11:00"
    assert heart["source"]["application"] == "Synthetic Watch"
    assert heart["source"]["device"] == "Synthetic wrist sensor"
    assert heart["source"]["source_version"] == "1.0"
    assert metrics["hrv_sdnn"]["value"] == 50 and metrics["hrv_sdnn"]["unit"] == "ms"
    assert "end_at" not in metrics["hrv_sdnn"]
    assert metrics["spo2"]["value"] == 97 and metrics["spo2"]["unit"] == "%"
    assert metrics["walking_running_distance"]["value"] == 120
    assert "resting_heart_rate" not in metrics

    sleep = metrics["sleep_stage"]
    assert sleep["value"] == "rem"
    assert sleep["start_at"] == "2026-04-04T15:45:00Z"
    assert sleep["end_at"] == "2026-04-04T16:10:00Z"
    assert sleep["original_start_offset"] == "+11:00"
    assert sleep["original_end_offset"] == "+10:00"
    assert "unit" not in sleep
    assert metrics["workout"]["sport"] == "running"
    json.dumps(result, allow_nan=False)


def test_apple_marker_is_required_in_both_representations():
    unmarked = _fixture("apple.xml").replace(b' synthetic="true"', b"", 1)
    with pytest.raises(NonSyntheticWearable):
        parse_wearable(unmarked, "apple-health")
    with pytest.raises(NonSyntheticWearable):
        parse_wearable(_zip(("export.xml", unmarked)), "apple-health")


@pytest.mark.parametrize(
    "xml",
    [
        b'<!DOCTYPE HealthData><HealthData synthetic="true"/>',
        b'<!DOCTYPE HealthData SYSTEM "forbidden"><HealthData synthetic="true"/>',
        b'<!DOCTYPE HealthData [<!ATTLIST HealthData synthetic CDATA "true">]><HealthData/>',
        b'<HealthData synthetic="true">&undefined;</HealthData>',
        b'<HealthData synthetic="true"><Record>',
        b'<HealthData synthetic="true"/><HealthData synthetic="true"/>',
    ],
)
def test_apple_rejects_dtd_entities_and_malformed_xml(xml):
    with pytest.raises(InvalidWearable, match="^invalid wearable fixture$"):
        parse_wearable(xml, "apple-health")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b'unit="count/min"', b'unit="unsupported"'),
        (b'value="72"', b'value="1e999"'),
        (b"08:00:00 +1100", b"08:00:00"),
        (b"08:00:00 +1100", b"08:00:00 +1260"),
        (b"08:00:05 +1100", b"07:59:59 +1100"),
    ],
)
def test_apple_rejects_invalid_known_observations(old, new):
    with pytest.raises(InvalidWearable):
        parse_wearable(_fixture("apple.xml").replace(old, new, 1), "apple-health")


@pytest.mark.parametrize(
    "name", ["../outside.xml", "inner/../outside.xml", "/outside.xml", "C:\\outside.xml"]
)
def test_zip_checks_paths_of_unused_members(name):
    data = _zip(("export.xml", _fixture("apple.xml")), (name, b"synthetic"))
    with pytest.raises(InvalidWearable):
        parse_wearable(data, "apple-health")


def test_zip_rejects_ambiguous_exports_symlinks_and_member_limit():
    xml = _fixture("apple.xml")
    symlink = zipfile.ZipInfo("unsafe-link")
    symlink.create_system = 3
    symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
    archives = [
        _zip(("export.xml", xml), ("apple_health_export/export.xml", xml)),
        _zip(("export.xml", xml), ("sidecar.txt", b"synthetic extra data")),
        _zip(("export.xml", xml), (symlink, b"unspecified")),
        _zip(("apple_health_export/export.xml", xml), ("apple_health_export/", b"unexpected")),
        _zip(("export.xml", xml), *((f"{item}.unused", b"") for item in range(128))),
    ]
    for archive in archives:
        with pytest.raises(InvalidWearable):
            parse_wearable(archive, "apple-health")


def test_zip_allows_empty_canonical_directory():
    xml = _fixture("apple.xml")
    archive = _zip(("apple_health_export/", b""), ("apple_health_export/export.xml", xml))
    assert parse_wearable(archive, "apple-health") == parse_wearable(xml, "apple-health")


def test_fit_normalizes_scaled_values_sport_and_original_offset():
    result = parse_wearable(_fixture("garmin.fit"), "fit")
    assert result["source_format"] == "fit" and result["synthetic"]
    by_metric = {}
    for record in result["records"]:
        by_metric.setdefault(record["metric"], []).append(record)
    [heart] = by_metric["heart_rate"]
    assert (heart["value"], heart["unit"], heart["start_at"]) == (74, "bpm", "2026-01-03T21:10:00Z")
    assert "end_at" not in heart and "original_start_offset" not in heart
    assert heart["source"]["manufacturer"] == 255 and heart["source"]["product"] == 65000
    assert [speed["value"] for speed in by_metric["speed"]] == [3.2, 3.1]
    assert [sample["value"] for sample in by_metric["power"]] == [155]
    assert [sample["value"] for sample in by_metric["distance"]] == [0, 16]
    [workout] = by_metric["workout"]
    assert workout["sport"] == "running" and workout["sub_sport"] == "trail"
    assert workout["start_at"] == "2026-01-03T21:10:00Z"
    assert workout["end_at"] == "2026-01-03T21:11:00Z"
    assert workout["original_end_offset"] == "+11:00"
    assert "original_start_offset" not in workout
    json.dumps(result, allow_nan=False)


def test_fit_unmarked_valid_file_is_rejected():
    data = _fixture("garmin.fit")
    marker = struct.pack("<HH", 255, 65_000)
    assert data.count(marker) == 1
    unmarked = data[:-2].replace(marker, struct.pack("<HH", 1, 1))
    unmarked += struct.pack("<H", compute_crc(unmarked))
    with pytest.raises(NonSyntheticWearable):
        parse_wearable(unmarked, "fit")


def test_fit_rejects_corrupt_crc_header_truncation_and_trailing_bytes():
    data = _fixture("garmin.fit")
    bad_footer = data[:-1] + bytes([data[-1] ^ 1])
    bad_header = data[:12] + bytes([data[12] ^ 1]) + data[13:]
    for malformed in (bad_footer, bad_header, data[:-1], data + b"x", data + data):
        with pytest.raises(InvalidWearable, match="^invalid wearable fixture$"):
            parse_wearable(malformed, "fit")
