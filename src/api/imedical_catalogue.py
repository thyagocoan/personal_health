"""Where each test appears in iMedical's "Build your own blood test" order form.

Private tests can be booked through iMedical. Its order page has no link per test:
every test is a tick box inside one form, grouped into alphabetical menus. This table
names the menu and the exact tick-box label for each explanation key, so the owner can
find the right item. The match was made by an AI assistant from the labels on the page
on the date below; it is not a recommendation to order anything, and labels, prices and
availability can change. Prices are deliberately not stored.
"""

ORDER_URL = (
    "https://imedical.com.au/order/blood-tests/build-your-own-private-blood-tests/"
    "build-your-own-blood-test"
)
CATALOGUE_CHECKED = "2026-12-11"
CATALOGUE_NOTE = (
    "These lines only show where a test sits on iMedical's order form; they are not a "
    "suggestion to order it. Whether and when to test is your clinician's decision. "
    "Matched by an AI assistant to the labels on iMedical's order page on 11 December "
    "2026; check the label before ordering, because iMedical can change it."
)

_URGENT = (
    "This test is used when urgent symptoms are being assessed. If you have symptoms, "
    "seek medical care rather than ordering it yourself."
)
_DIPSTICK = (
    "The MSU item covers microscopy and culture. Ask iMedical whether a dipstick "
    "test is included."
)
# Per-test caveats where the order-form label may not be the same test as the report's.
_CAVEATS: dict[str, str] = {
    "vldl": (
        "Standard lipid panels do not always report VLDL. The separate “VLDL (LDL "
        "Subfractions/Lipid subs)” item is a different, subfraction test."
    ),
    "crp": (
        "The form also lists “CRP high sensitivity”. Match the one named on your report."
    ),
    "urinalysis": _DIPSTICK,
    "vitamin_d": (
        "The form also lists “1,25 diHydroxy Vitamin D”, a different test. Match the one "
        "named on your report."
    ),
    "b12": (
        "The form also lists “Vitamin B12”, “Active B12” and “Holotranscobalmin (Active "
        "B12)”. Match the one named on your report."
    ),
    "d_dimer": _URGENT,
    "blood_culture": _URGENT,
    "adjusted_calcium": (
        "Adjusted (corrected) calcium is listed in this item's description; the plain "
        "“Calcium” item does not mention it."
    ),
    "cholesterol_hdl_ratio": (
        "The item's description does not mention the ratio. Ask iMedical whether it is "
        "reported."
    ),
    "omega_3_index": (
        "This item is a fatty-acid profile. Its description lists omega-3 and omega-6 "
        "totals and individual fatty acids, not an omega-3 index, which is a red-cell "
        "measurement. Ask iMedical before relying on it for this test."
    ),
    "free_psa": (
        "This item reports total PSA, free PSA and the percentage of free PSA together."
    ),
    "free_psa_ratio": (
        "This item reports total PSA, free PSA and the percentage of free PSA together."
    ),
    "igf_1": (
        "The form also lists “Somatomedin C”, another name for IGF-1, and “IGF- BP3”, a "
        "different test. Match the one named on your report."
    ),
    "growth_hormone": (
        "The form also lists “Human Growth Hormone” with the same description. Ask "
        "iMedical which one matches the test named on your report."
    ),
    "nt_probnp": (
        "The label names both BNP and NT-proBNP, which are different measurements. Ask "
        "iMedical which one is reported. This test is usually requested by a clinician who "
        "is assessing symptoms or following up a known heart condition. If you have "
        "symptoms, seek medical care rather than ordering it yourself."
    ),
    "dgp_igg": (
        "The item's description does not say whether its gliadin IgG test is the deamidated "
        "form. The separate “anti-Gliadin ab” item may be the older, non-deamidated test."
    ),
    **dict.fromkeys(
        (
            "urine_colour",
            "urine_appearance",
            "urine_ph",
            "urine_specific_gravity",
            "urine_protein",
            "urine_glucose",
            "urine_blood",
            "urine_ketones",
            "urine_bilirubin",
            "urine_urobilinogen",
            "urine_nitrite",
            "urine_leucocyte_esterase",
        ),
        _DIPSTICK,
    ),
}

_FBC = ("E-G", "Full Blood Count (FBC/CBC)")
_LIPIDS = ("C-D", "Cholesterol/Trig/HDL/LDL")
_UEC = ("J-N", "Kidney function (UEC)")
_LFT = ("J-N", "Liver function test (LFT)")
_IRON = ("H-I", "Iron studies")
_THYROID = ("S-T", "TSH / FT3 / FT4 (TFT)")
_COAG = ("C-D", "Coagulation studies")
_MSU = ("U-Z", "Urine Micro/Culture (MSU)")
_ACR = ("U-Z", "Urine Albumin/Creatinine ratio (ACR)")
_APO = ("A-B", "Apolipoprotein A1 / B")
_CMP = ("C-D", "Calcium, Magnesium, Phosphate - blood")
_HEP_E = ("H-I", "Hep B eAg, Hep B eAb")
_PSA_FREE = ("O-R", "PSA Free/Total")
_COELIAC = ("C-D", "Coeliac screen (TTG IgA / Gliadin IgG) (Celiac)")
_OMEGA = ("O-R", "Omega 3/6 + Essential fatty acids- see info")

# key -> (menu, exact label, part_of_larger_item)
_ITEMS: dict[str, tuple[str, str, bool]] = {
    "full_blood_count": (*_FBC, False),
    "red_blood_cells": (*_FBC, True),
    "haemoglobin": (*_FBC, True),
    "haematocrit": (*_FBC, True),
    "mcv": (*_FBC, True),
    "mch": (*_FBC, True),
    "mchc": (*_FBC, True),
    "rdw": (*_FBC, True),
    "white_blood_cells": (*_FBC, True),
    "neutrophils": (*_FBC, True),
    "lymphocytes": (*_FBC, True),
    "monocytes": (*_FBC, True),
    "eosinophils": (*_FBC, True),
    "basophils": (*_FBC, True),
    "platelets": (*_FBC, True),
    "reticulocytes": ("O-R", "Reticulocytes", False),
    "glucose": ("E-G", "Glucose Fasting/Random", False),
    "a1c": ("H-I", "hbA1C", False),
    "insulin": ("H-I", "Insulin", False),
    "homa_ir": ("H-I", "HOMA Index", False),
    "lipid_panel": (*_LIPIDS, False),
    "total_cholesterol": (*_LIPIDS, True),
    "hdl": (*_LIPIDS, True),
    "ldl": (*_LIPIDS, True),
    "non_hdl": (*_LIPIDS, True),
    "vldl": (*_LIPIDS, True),
    "triglycerides": (*_LIPIDS, True),
    "apolipoprotein_a1": (*_APO, True),
    "apolipoprotein_b": (*_APO, True),
    "lipoprotein_a": ("J-N", "Lipoprotein a (LPa)", False),
    "renal_panel": (*_UEC, False),
    "creatinine": (*_UEC, True),
    "urea": ("A-B", "BUN (= Urea)", False),
    "bun": ("A-B", "BUN (= Urea)", False),
    "egfr": (*_UEC, True),
    "uric_acid": ("U-Z", "Uric acid", False),
    "cystatin_c": ("C-D", "Cystatin C", False),
    "sodium": ("S-T", "Sodium", False),
    "potassium": ("O-R", "Potassium", False),
    "chloride": (*_UEC, True),
    "bicarbonate": (*_UEC, True),
    "calcium": ("C-D", "Calcium", False),
    "ionised_calcium": ("H-I", "Ionised Calcium", False),
    "magnesium": ("J-N", "Magnesium - Serum", False),
    "phosphate": ("O-R", "Phosphate", False),
    "zinc": ("U-Z", "Zinc Plasma/Serum", False),
    "copper": ("C-D", "Copper - Serum", False),
    "liver_panel": (*_LFT, False),
    "alt": ("A-B", "ALT", False),
    "ast": (*_LFT, True),
    "ggt": (*_LFT, True),
    "alp": ("A-B", "ALK Phosphatase (ALP)", False),
    "bilirubin": (*_LFT, True),
    "direct_bilirubin": (
        "A-B",
        "Bilirubin - Direct/Indirect (Conjugated/Unconjugated)",
        False,
    ),
    "indirect_bilirubin": (
        "A-B",
        "Bilirubin - Direct/Indirect (Conjugated/Unconjugated)",
        False,
    ),
    "albumin": ("A-B", "Albumin", False),
    "total_protein": (*_LFT, True),
    "iron_studies": (*_IRON, False),
    "iron": (*_IRON, True),
    "ferritin": ("E-G", "Ferritin", False),
    "transferrin": (*_IRON, True),
    "transferrin_saturation": (*_IRON, True),
    "tibc": (*_IRON, True),
    "b12": ("A-B", "B12", False),
    "folate": ("E-G", "Folate (B9)", False),
    "vitamin_d": ("U-Z", "Vitamin D3", False),
    "vitamin_a": ("U-Z", "Vitamin A", False),
    "vitamin_c": ("U-Z", "Vitamin C", False),
    "tsh": ("S-T", "TSH (Thyroid Stimulating Hormone)", False),
    "free_t4": (*_THYROID, True),
    "free_t3": (*_THYROID, True),
    "thyroid_peroxidase": (
        "S-T",
        "Thyroglobulin ab (TGab) + Thyroperoxidase ab (TPO)",
        True,
    ),
    "testosterone": ("S-T", "Testosterone Total", False),
    "free_testosterone": ("S-T", "Testosterone Total + Free + SHBG", True),
    "shbg": ("S-T", "SHBG", False),
    "prolactin": ("O-R", "Prolactin", False),
    "cortisol": ("C-D", "Cortisol", False),
    "estradiol": ("E-G", "E2 (Oestradiol)", False),
    "progesterone": ("O-R", "Progesterone", False),
    "fsh": ("E-G", "FSH", False),
    "lh": ("J-N", "LH", False),
    "dhea_s": ("C-D", "DHEAS", False),
    "pth": ("O-R", "Parathyroid Hormone (PTH)", False),
    "psa": ("O-R", "PSA", False),
    "crp": ("C-D", "CRP (C-Reactive protein)", False),
    "esr": ("E-G", "ESR", False),
    "ck": ("C-D", "Creatine Kinase (CK)", False),
    "ldh": ("J-N", "LDH (Lactate Dehydrogenase)", False),
    "amylase": ("A-B", "Amylase", False),
    "lipase": ("J-N", "Lipase", False),
    "coagulation_panel": (*_COAG, False),
    "pt": (*_COAG, True),
    "inr": ("H-I", "INR", False),
    "aptt": ("A-B", "APTT", False),
    "fibrinogen": ("E-G", "Fibrinogen", False),
    "d_dimer": ("C-D", "D-Dimer", False),
    "urinalysis": (*_MSU, True),
    "urine_culture": (*_MSU, False),
    "urine_albumin": (*_ACR, True),
    "urine_acr": (*_ACR, False),
    **{
        key: (*_MSU, True)
        for key in (
            "urine_colour",
            "urine_appearance",
            "urine_ph",
            "urine_specific_gravity",
            "urine_protein",
            "urine_glucose",
            "urine_blood",
            "urine_ketones",
            "urine_bilirubin",
            "urine_urobilinogen",
            "urine_nitrite",
            "urine_leucocyte_esterase",
            "urine_leucocytes",
            "urine_erythrocytes",
            "urine_epithelial_cells",
            "urine_yeast",
            "urine_bacteria",
            "urine_crystals",
            "urine_casts",
        )
    },
    "hiv": ("H-I", "HIV ab/ag", False),
    "hepatitis_b": ("H-I", "Hep B sag", False),
    "hepatitis_b_antibody": ("H-I", "Hep B ab", False),
    "hepatitis_b_core_antibody": ("H-I", "Hep B Core ab", False),
    "hepatitis_b_e_antigen": (*_HEP_E, True),
    "hepatitis_b_e_antibody": (*_HEP_E, True),
    "hepatitis_c": ("H-I", "Hep C ab", False),
    "syphilis": ("S-T", "Syphilis", False),
    "blood_culture": ("A-B", "Blood cultures", False),
    "stool_culture": ("E-G", "Faecal Micro/Culture (MCS)", False),
    "c_peptide": ("C-D", "C Peptide", False),
    "cholesterol_hdl_ratio": (*_LIPIDS, True),
    "omega_3_index": (*_OMEGA, True),
    "adjusted_calcium": (*_CMP, True),
    "globulin": (*_LFT, True),
    "reverse_t3": ("O-R", "Reverse T3 (RT3)", False),
    "free_psa": (*_PSA_FREE, True),
    "free_psa_ratio": (*_PSA_FREE, True),
    "igf_1": ("H-I", "IGF-1", False),
    "growth_hormone": ("E-G", "Growth Hormone", False),
    "dht": ("C-D", "DiHydrotestosterone (DHT)", False),
    "nt_probnp": ("A-B", "BNP (Brain Natriuretic Peptide / NT-proBNP)", False),
    "homocysteine": ("H-I", "Homocysteine", False),
    "ttg_iga": (*_COELIAC, True),
    "dgp_igg": (*_COELIAC, True),
}


def booking(exam_key: str | None) -> dict | None:
    """Return the order-form location for a test, or None when there is no match."""
    item = _ITEMS.get(exam_key or "")
    if item is None:
        return None
    menu, label, part_of = item
    return {
        "menu": menu,
        "label": label,
        "part_of_larger_item": part_of,
        "caveat": _CAVEATS.get(exam_key or ""),
    }


def catalogue() -> dict:
    """Payload for the dashboard: the order page, the check date and every match."""
    return {
        "order_url": ORDER_URL,
        "checked": CATALOGUE_CHECKED,
        "note": CATALOGUE_NOTE,
        "items": {key: booking(key) for key in _ITEMS},
    }
