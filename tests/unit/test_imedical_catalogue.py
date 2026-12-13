from api import exam_reference, imedical_catalogue


def test_every_explained_test_has_an_order_form_match():
    assert set(imedical_catalogue.catalogue()["items"]) == set(exam_reference.EXPLANATIONS)


def test_booking_shape_and_unknown_key():
    assert imedical_catalogue.booking("ferritin") == {
        "menu": "E-G",
        "label": "Ferritin",
        "part_of_larger_item": False,
        "caveat": None,
    }
    assert "urgent symptoms" in imedical_catalogue.booking("d_dimer")["caveat"]
    assert "not a suggestion to order" in imedical_catalogue.CATALOGUE_NOTE
    assert imedical_catalogue.booking("mcv")["label"] == "Full Blood Count (FBC/CBC)"
    assert imedical_catalogue.booking("mcv")["part_of_larger_item"] is True
    assert imedical_catalogue.booking(None) is None
    assert imedical_catalogue.booking("not-a-test") is None


def test_catalogue_payload_points_only_at_the_imedical_order_page():
    payload = imedical_catalogue.catalogue()
    assert payload["order_url"].startswith("https://imedical.com.au/order/")
    assert payload["checked"] == "2026-12-11"
    menus = {"A-B", "C-D", "E-G", "H-I", "J-N", "O-R", "S-T", "U-Z"}
    for item in payload["items"].values():
        assert item["menu"] in menus
        assert item["label"]
