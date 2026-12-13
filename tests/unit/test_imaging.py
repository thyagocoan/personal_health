import hashlib
import struct
import zlib

import pytest

from api.imaging import (
    EXPLICIT_VR_LITTLE_ENDIAN,
    InvalidDicom,
    build_synthetic_dicom,
    dicom_preview,
    import_dicom,
    review_dicom,
)


def fixture(**options):
    return build_synthetic_dicom(**options)


def review_request(instance, burned="uncertain", calibration="uncertain"):
    return {
        "source_sha256": instance["source"]["sha256"],
        "burned_in_review": burned,
        "calibration_review": calibration,
    }


def test_dicom_fixture_preserves_provenance_dimensions_and_calibration_limits():
    raw = fixture(pixel_spacing=("0.2", "0.4"), burned_in_annotation="NO")
    instance = import_dicom(raw)
    assert raw[128:132] == b"DICM"
    assert instance["source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert instance["source"]["bytes"] == len(raw)
    assert instance["transfer_syntax_uid"] == EXPLICIT_VR_LITTLE_ENDIAN
    assert (instance["rows"], instance["columns"], instance["modality"]) == (2, 2, "OT")
    assert (
        instance["study_instance_uid"]
        != instance["series_instance_uid"]
        != instance["sop_instance_uid"]
    )
    assert instance["study_date"] == "2026-01-04"
    assert instance["acquisition_time_original"] == "093000"
    assert instance["image_orientation_patient"] == ["1", "0", "0", "0", "1", "0"]
    assert instance["laterality"] == "L"
    assert instance["calibration"] == {
        "status": "reported_unverified",
        "row_mm": "0.2",
        "column_mm": "0.4",
    }
    assert instance["burned_in_annotation"] == "no"
    assert "burned_in_content_requires_review" in instance["warnings"]
    assert not instance["measurement_allowed"] and not instance["deidentified_export_allowed"]


def test_ultrasound_spacing_does_not_supply_region_calibration():
    instance = import_dicom(fixture(modality="US", pixel_spacing=("0.2", "0.4")))
    assert instance["calibration"]["status"] == "ultrasound_region_unavailable"
    assert "ultrasound_region_calibration_unsupported" in instance["warnings"]
    assert instance["burned_in_annotation"] == "unknown"
    with pytest.raises(InvalidDicom):
        review_dicom(instance, review_request(instance, calibration="accepted"))


def test_review_binds_to_source_and_never_grants_clinical_or_export_status():
    instance = import_dicom(fixture(pixel_spacing=("0.2", "0.4"), burned_in_annotation="YES"))
    assert "burned_in_annotation_present" in instance["warnings"]
    with pytest.raises(InvalidDicom):
        review_dicom(instance, review_request(instance, burned="not_seen"))
    review = review_request(instance, burned="present", calibration="accepted")
    result = review_dicom(instance, review)
    assert result["review_id"] == review_dicom(instance, review)["review_id"]
    assert not result["measurement_allowed"] and not result["deidentified_export_allowed"]
    new_instance = import_dicom(fixture(instance_number=4))
    with pytest.raises(InvalidDicom):
        review_dicom(new_instance, review)


def test_dicom_preview_is_static_grayscale_and_handles_polarity_and_padding():
    raw = fixture(
        rows=1, columns=3, pixels=b"\x00\x40\xff", photometric_interpretation="MONOCHROME1"
    )
    png = dicom_preview(raw)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert png[12:16] == b"IHDR"
    assert struct.unpack_from(">II", png, 16) == (3, 1)
    idat = png.index(b"IDAT")
    count = struct.unpack_from(">I", png, idat - 4)[0]
    assert zlib.decompress(png[idat + 4 : idat + 4 + count]) == b"\x00\xff\xbf\x00"
    assert png[idat + 8 + count :].endswith(b"IEND\xaeB`\x82")


def test_rejects_unmarked_or_unsupported_transfer_syntax():
    raw = fixture()
    with pytest.raises(InvalidDicom, match="marked synthetic"):
        import_dicom(raw.replace(b"SYNTHETIC_IMAGING", b"NONFIXTURESOURCE!", 1))
    with pytest.raises(InvalidDicom, match="Explicit VR Little Endian"):
        import_dicom(raw.replace(b"1.2.840.10008.1.2.1\x00", b"1.2.840.10008.1.2.2\x00", 1))


@pytest.mark.parametrize(
    "mutate", [lambda raw: raw[:-1], lambda raw: raw + b"\x00", lambda raw: b"x" + raw[1:]]
)
def test_rejects_trailing_truncated_or_outside_profile_dicom_bytes(mutate):
    with pytest.raises(InvalidDicom):
        import_dicom(mutate(fixture()))


def test_rejects_undefined_pixel_length_and_unapproved_geometry():
    raw = fixture()
    pixel_header = b"\xe0\x7f\x10\x00OB\x00\x00"
    with pytest.raises(InvalidDicom):
        import_dicom(raw.replace(pixel_header + b"\x04\x00\x00\x00", pixel_header + b"\xff" * 4))
    with pytest.raises(InvalidDicom):
        fixture(rows=513)
    with pytest.raises(InvalidDicom):
        fixture(pixel_spacing=("0", "1"))
