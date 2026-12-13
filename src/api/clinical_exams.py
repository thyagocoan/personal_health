"""Conservative, local-only PDF extraction for human clinical document review."""

import binascii
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from base64 import b64decode
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import suppress
from datetime import date
from functools import lru_cache
from itertools import accumulate, pairwise
from pathlib import Path
from typing import NamedTuple

from . import ocr_service, ocr_tesseract, pdf_render_poppler

LOGGER = logging.getLogger(__name__)

# Stored inside every review; raise it whenever parsing changes so stored documents can refresh.
# Version 3 reads repeat intervals from test requests and the number style of each document.
# Version 4 reads text in content order when that recovers more rows than the page layout,
# reads ranges printed before the unit, single-test tables and one-sided ranges, finds the
# collection date under more labels and date styles, and tells imaging, medication
# instructions, letters and invoices apart.
# Version 5 knows more tests (urine dipstick and microscopy, hepatitis B core and e markers,
# coeliac serology, growth and other hormones), reads names inside a urine section as the
# urine test rather than the blood test of the same name, and reads worded urine results.
# Version 6 rebuilds the printed rows of scanned reports from the positions of the OCR lines,
# so a name, its value, unit and range are read together instead of as separate columns.
EXTRACTOR_VERSION = 6
#: The longest flag kept as printed after a result's range (HEALTH-03C).
MAX_PRINTED_FLAG = 8
# The single size cap for stored documents, PDF extraction and the OCR script.
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_TEXT_BYTES = 512 * 1024
MAX_PAGES = 50
OCR_MAX_PAGES = 16
# Short PDFs whose embedded text names no exam or request are also read with OCR.
OCR_TEXT_FALLBACK_PAGES = 3
EXTRACTION_SECONDS = 10
OCR_SECONDS = 24
OCR_MINIMUM_SECONDS = 8
# Every extractor call shares this budget so one upload stays under 40 seconds in total.
EXTRACTION_BUDGET_SECONDS = 36
EARLIEST_DATE = date(1900, 1, 1)
TRANSIENT_PREFIX = "ph-extract-"
TRANSIENT_MAX_AGE_SECONDS = 120
OCR_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ocr_windows_pdf.ps1"
# Page images for the owner-triggered cross-check; the script receives the same limits.
RENDER_SCRIPT = OCR_SCRIPT.with_name("render_windows_pdf.ps1")
RENDER_MAX_PAGES = 16
RENDER_LONGEST_SIDE = 2000
RENDER_JPEG_ABOVE_BYTES = 1_500_000
RENDER_PAGE_BYTES = 3 * 1024 * 1024
RENDER_TOTAL_BYTES = 12 * 1024 * 1024
RENDER_SECONDS = 45
_IMAGE_SIGNATURES = {
    "png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    "jpeg": ("image/jpeg", b"\xff\xd8\xff"),
}

# Keep labels canonical while matching the wording used in requests and reports.
EXAM_GROUPS = {
    "blood_count": (
        "Blood count",
        {
            "full_blood_count": (
                "Full blood count",
                "full blood examination",
                "hemograma completo",
                "hemograma",
                "complete blood count",
                "fbc",
                "cbc",
            ),
            "red_blood_cells": (
                "Red blood cells",
                "hemacias",
                "eritrocitos",
                "red cell count",
                "red blood cell count",
                "red blood cells",
                "rbc",
                "rcc",
            ),
            "haemoglobin": ("Haemoglobin", "hemoglobina", "haemoglobin", "hemoglobin"),
            "haematocrit": (
                "Haematocrit",
                "hematocrito",
                "haematocrit",
                "hematocrit",
                "packed cell volume",
                "hct",
                "pcv",
            ),
            "mcv": (
                "Mean cell volume",
                "volume corpuscular medio",
                "mean cell volume",
                "vcm",
                "mcv",
            ),
            "mch": (
                "Mean cell haemoglobin",
                "hemoglobina corpuscular media",
                "mean cell haemoglobin",
                "hcm",
                "mch",
            ),
            "mchc": (
                "Mean cell haemoglobin concentration",
                "concentracao de hemoglobina corpuscular media",
                "mean cell haemoglobin concentration",
                "chcm",
                "mchc",
            ),
            "rdw": ("Red cell distribution width", "red cell distribution width", "rdw"),
            "white_blood_cells": (
                "White blood cells",
                "leucocitos totais",
                "leucocitos",
                "white cell count",
                "white blood cells",
                "wbc",
                "wcc",
            ),
            "neutrophils": ("Neutrophils", "neutrofilos", "segmentados", "neutrophils"),
            "lymphocytes": ("Lymphocytes", "linfocitos", "lymphocytes"),
            "monocytes": ("Monocytes", "monocitos", "monocytes"),
            "eosinophils": ("Eosinophils", "eosinofilos", "eosinophils"),
            "basophils": ("Basophils", "basofilos", "basophils"),
            "platelets": (
                "Platelet count",
                "contagem de plaquetas",
                "plaquetas",
                "platelet count",
                "platelets",
            ),
            "reticulocytes": ("Reticulocytes", "reticulocitos", "reticulocytes"),
        },
    ),
    "glucose": (
        "Glucose and diabetes",
        {
            "glucose": (
                "Glucose",
                "glicose em jejum",
                "glicemia de jejum",
                "glicemia",
                "glicose",
                "fasting glucose",
                "glucose",
            ),
            "a1c": (
                "HbA1c",
                "hemoglobina glicada",
                "hemoglobina glicosilada",
                "glycated haemoglobin",
                "glycated hemoglobin",
                "haemoglobin a1c",
                "hemoglobin a1c",
                "hba1c",
            ),
            "insulin": ("Insulin", "insulina em jejum", "insulina", "fasting insulin", "insulin"),
            "homa_ir": ("HOMA-IR", "homa ir"),
            "c_peptide": ("C-peptide", "peptideo c", "c peptide", "fasting c peptide"),
        },
    ),
    "lipids": (
        "Lipids",
        {
            "lipid_panel": (
                "Lipid panel",
                "perfil lipidico",
                "lipidograma",
                "lipid panel",
                "lipid profile",
                "lipid studies",
            ),
            "total_cholesterol": (
                "Total cholesterol",
                "colesterol total",
                "total cholesterol",
                "total chol",
            ),
            "hdl": (
                "HDL cholesterol",
                "colesterol hdl",
                "hdl colesterol",
                "hdl cholesterol",
                "hdl chol",
                "hdl-c",
            ),
            "ldl": (
                "LDL cholesterol",
                "colesterol ldl",
                "ldl colesterol",
                "ldl cholesterol",
                "ldl chol",
                "ldl-c",
            ),
            "non_hdl": (
                "Non-HDL cholesterol",
                "colesterol nao hdl",
                "non hdl cholesterol",
                "non hdl chol",
                "non hdl-c",
            ),
            "vldl": ("VLDL cholesterol", "colesterol vldl", "vldl cholesterol"),
            "triglycerides": (
                "Triglycerides",
                "triglicerides",
                "triglicerideos",
                "triglycerides",
                "triglyceride",
            ),
            "apolipoprotein_a1": (
                "Apolipoprotein A1",
                "apolipoproteina a1",
                "apolipoprotein a1",
                "apoa1",
            ),
            "apolipoprotein_b": (
                "Apolipoprotein B",
                "apolipoproteina b",
                "apolipoprotein b",
                "apob",
            ),
            "lipoprotein_a": ("Lipoprotein(a)", "lipoproteina a", "lipoprotein a", "lp(a)"),
            "cholesterol_hdl_ratio": (
                "Cholesterol/HDL ratio",
                "relacao colesterol total hdl",
                "relacao colesterol hdl",
                "total cholesterol hdl ratio",
                "total chol hdl ratio",
                "cholesterol hdl ratio",
                "chol hdl ratio",
                "tc hdl ratio",
            ),
            # Red-cell EPA plus DHA; a fatty-acid profile that reports other figures is not it.
            "omega_3_index": (
                "Omega-3 index",
                "indice de omega 3",
                "indice omega 3",
                "omega 3 index",
            ),
        },
    ),
    "kidney": (
        "Kidney function",
        {
            "renal_panel": (
                "Kidney function panel",
                "funcao renal",
                "perfil renal",
                "renal function panel",
                "kidney function panel",
            ),
            "creatinine": ("Creatinine", "creatinina", "creatinine"),
            "urea": ("Urea", "ureia", "blood urea", "urea"),
            "bun": ("Blood urea nitrogen", "blood urea nitrogen", "bun"),
            "egfr": (
                "eGFR",
                "taxa de filtracao glomerular estimada",
                "estimativa da filtracao glomerular",
                "estimated glomerular filtration rate",
                "estimated gfr",
                "est gfr",
                "egfr",
                "tfge",
            ),
            "uric_acid": ("Uric acid", "acido urico", "uric acid", "urate"),
            "cystatin_c": ("Cystatin C", "cistatina c", "cystatin c"),
        },
    ),
    "electrolytes": (
        "Electrolytes and minerals",
        {
            "sodium": ("Sodium", "sodio", "sodium"),
            "potassium": ("Potassium", "potassio", "potassium"),
            "chloride": ("Chloride", "cloreto", "cloro", "chloride"),
            "bicarbonate": ("Bicarbonate", "bicarbonato", "bicarbonate"),
            "calcium": ("Calcium", "calcio total", "calcio", "total calcium", "calcium"),
            # Calculated from total calcium and albumin; never stored as the measured total.
            "adjusted_calcium": (
                "Adjusted calcium",
                "calcio corrigido",
                "calcio ajustado",
                "albumin adjusted calcium",
                "albumin corrected calcium",
                "adjusted calcium",
                "corrected calcium",
                "calcium adjusted",
                "calcium corrected",
                "calcium corr",
                "adj calcium",
                "corr calcium",
            ),
            "ionised_calcium": (
                "Ionised calcium",
                "calcio ionizado",
                "ionised calcium",
                "ionized calcium",
            ),
            "magnesium": ("Magnesium", "magnesio", "serum magnesium", "magnesium"),
            "phosphate": ("Phosphate", "fosforo", "fosfato", "phosphate", "phosphorus"),
            "zinc": ("Zinc", "zinco", "serum zinc", "zinc"),
            "copper": ("Copper", "cobre", "copper"),
        },
    ),
    "liver": (
        "Liver function",
        {
            "liver_panel": (
                "Liver function panel",
                "funcao hepatica",
                "hepatograma",
                "liver function panel",
                "liver function tests",
                "lft",
            ),
            "alt": (
                "ALT",
                "alanina aminotransferase",
                "alanine aminotransferase",
                "ala aminotransferase",
                "transaminase glutamico piruvica",
                "tgp",
                "sgpt",
                "alt",
            ),
            "ast": (
                "AST",
                "aspartato aminotransferase",
                "aspartate aminotransferase",
                "asp aminotransferase",
                "transaminase glutamico oxalacetica",
                "tgo",
                "sgot",
                "ast",
            ),
            "ggt": (
                "GGT",
                "gama glutamil transferase",
                "gama gt",
                "gamma gt",
                "gamma glutamyl transferase",
                "gamma glutamyltransferase",
                "gamma glutamyl trans",
                "ggt",
            ),
            "alp": ("Alkaline phosphatase", "fosfatase alcalina", "alkaline phosphatase", "alp"),
            "bilirubin": (
                "Total bilirubin",
                "bilirrubina total",
                "total bilirubin",
                "bilirubin total",
            ),
            "direct_bilirubin": ("Direct bilirubin", "bilirrubina direta", "direct bilirubin"),
            "indirect_bilirubin": (
                "Indirect bilirubin",
                "bilirrubina indireta",
                "indirect bilirubin",
            ),
            "albumin": ("Albumin", "albumina", "albumin"),
            "total_protein": ("Total protein", "proteinas totais", "total protein"),
            "globulin": (
                "Globulin",
                "globulinas",
                "globulina",
                "total globulin",
                "globulins",
                "globulin",
            ),
        },
    ),
    "iron": (
        "Iron studies and vitamins",
        {
            "iron_studies": ("Iron studies", "perfil de ferro", "perfil do ferro", "iron studies"),
            "iron": ("Serum iron", "ferro serico", "ferro", "serum iron", "iron"),
            "ferritin": ("Ferritin", "ferritina", "ferritin"),
            "transferrin": ("Transferrin", "transferrina", "transferrin"),
            "transferrin_saturation": (
                "Transferrin saturation",
                "indice de saturacao da transferrina",
                "saturacao da transferrina",
                "transferrin saturation",
                "transferrin sat",
            ),
            "tibc": (
                "Iron-binding capacity",
                "capacidade total de ligacao do ferro",
                "total iron binding capacity",
                "tibc",
            ),
            "b12": ("Vitamin B12", "vitamina b12", "vitamin b12", "cobalamina"),
            "folate": (
                "Folate",
                "acido folico",
                "folato",
                "folic acid",
                "serum folate",
                "folate",
            ),
            "vitamin_d": (
                "25-OH vitamin D",
                "25 hidroxivitamina d",
                "25 oh vitamina d",
                "vitamina d",
                "25 oh vitamin d",
                "25 hydroxy vitamin d",
                "25 hydroxyvitamin d",
                "vitamin d",
            ),
            "vitamin_a": ("Vitamin A", "vitamina a", "vitamin a"),
            "vitamin_c": ("Vitamin C", "vitamina c", "vitamin c"),
        },
    ),
    "thyroid": (
        "Thyroid",
        {
            "tsh": ("TSH", "hormonio tireoestimulante", "thyroid stimulating hormone", "tsh"),
            "free_t4": ("Free T4", "t4 livre", "free t4", "ft4"),
            "free_t3": ("Free T3", "t3 livre", "free t3", "ft3"),
            "thyroid_peroxidase": (
                "Thyroid peroxidase antibodies",
                "anticorpos antitireoperoxidase",
                "anti tpo",
                "thyroid peroxidase antibodies",
            ),
            "reverse_t3": (
                "Reverse T3",
                "triiodotironina reversa",
                "t3 reverso",
                "t3 reversa",
                "reverse triiodothyronine",
                "reverse t3",
                "rt3",
            ),
        },
    ),
    "hormones": (
        "Hormones",
        {
            "testosterone": (
                "Total testosterone",
                "testosterona total",
                "total testosterone",
                "testosterona",
                "testosterone",
            ),
            "free_testosterone": (
                "Free testosterone",
                "testosterona livre",
                "calculated free testosterone",
                "free testosterone",
            ),
            "shbg": (
                "SHBG",
                "globulina ligadora de hormonios sexuais",
                "sex hormone binding globulin",
                "shbg",
            ),
            "prolactin": ("Prolactin", "prolactina", "prolactin"),
            # Timing and specimen words name the same test; the report prints the matching range.
            "cortisol": (
                "Cortisol",
                "morning cortisol",
                "random cortisol",
                "plasma cortisol",
                "pl cortisol rndm",
                "pl cortisol",
                "cortisol",
            ),
            "estradiol": ("Estradiol", "estradiol", "oestradiol"),
            "progesterone": ("Progesterone", "progesterona", "progesterone"),
            "fsh": ("FSH", "hormonio foliculo estimulante", "follicle stimulating hormone", "fsh"),
            "lh": (
                "LH",
                "hormonio luteinizante",
                "luteinising hormone",
                "luteinizing hormone",
                "lh",
            ),
            "dhea_s": (
                "DHEA-S",
                "sulfato de dehidroepiandrosterona",
                "dehydroepiandrosterone sulphate",
                "dehydroepiandrosterone sulfate",
                "dhea sulphate",
                "dhea sulfate",
                "dhea s",
                "dheas",
            ),
            "pth": ("Parathyroid hormone", "paratormonio", "parathyroid hormone", "pth"),
            "psa": (
                "PSA",
                "antigeno prostatico especifico",
                "prostate specific antigen",
                "psa total",
                "total psa",
                "psa",
            ),
            # Free PSA is a concentration; the free-to-total ratio is a percentage. They are
            # kept apart so their values are never mixed in one series.
            "free_psa": (
                "Free PSA",
                "antigeno prostatico especifico livre",
                "free prostate specific antigen",
                "psa livre",
                "free psa",
                "psa free",
            ),
            "free_psa_ratio": (
                "Free/total PSA ratio",
                "relacao psa livre psa total",
                "relacao psa livre total",
                "psa livre psa total",
                "free to total psa ratio",
                "free total psa ratio",
                "psa free total ratio",
                "psa free total",
                "free psa ratio",
                "percent free psa",
                "free psa percent",
                "psa ratio",
            ),
            "igf_1": (
                "IGF-1",
                "fator de crescimento semelhante a insulina tipo 1",
                "insulin like growth factor 1",
                "insulin like growth factor i",
                "somatomedina c",
                "somatomedin c",
                "igf 1",
                "igf i",
                "igf1",
            ),
            "growth_hormone": (
                "Growth hormone",
                "hormonio do crescimento",
                "human growth hormone",
                "growth hormone",
                "somatotropina",
                "somatotropin",
                "hgh",
                "gh",
            ),
            "dht": (
                "Dihydrotestosterone",
                "dihidrotestosterona",
                "di hidrotestosterona",
                "dihydrotestosterone",
                "androstanolone",
                "dht",
            ),
        },
    ),
    "inflammation": (
        "Inflammation and tissue markers",
        {
            "crp": (
                "C-reactive protein",
                "proteina c reativa",
                "high sensitivity c reactive protein",
                "c reactive protein",
                "hs crp",
                "crp ultrassensivel",
                "pcr ultrassensivel",
                "crp",
            ),
            "esr": (
                "Erythrocyte sedimentation rate",
                "velocidade de hemossedimentacao",
                "erythrocyte sedimentation rate",
                "esr",
                "vhs",
            ),
            "ck": ("Creatine kinase", "creatina quinase", "creatine kinase", "cpk", "ck"),
            "ldh": (
                "Lactate dehydrogenase",
                "desidrogenase latica",
                "lactate dehydrogenase",
                "ldh",
                "dhl",
                "ld",
            ),
            "amylase": ("Amylase", "amilase", "amylase"),
            "lipase": ("Lipase", "lipase"),
        },
    ),
    "cardiac": (
        "Heart, circulation and related markers",
        {
            # BNP itself is a different measurement and is deliberately not an alias.
            "nt_probnp": (
                "NT-proBNP",
                "fragmento n terminal do peptideo natriuretico tipo b",
                "n terminal pro b type natriuretic peptide",
                "n terminal pro bnp",
                "nt probnp",
                "pro bnp",
                "probnp",
            ),
            "homocysteine": (
                "Homocysteine",
                "homocisteina",
                "plasma homocysteine",
                "total homocysteine",
                "homocysteine",
            ),
        },
    ),
    "coagulation": (
        "Coagulation",
        {
            "coagulation_panel": (
                "Coagulation panel",
                "coagulograma",
                "coagulation screen",
                "coagulation panel",
            ),
            "pt": ("Prothrombin time", "tempo de protrombina", "prothrombin time"),
            "inr": (
                "INR",
                "international normalised ratio",
                "international normalized ratio",
                "inr",
            ),
            "aptt": (
                "aPTT",
                "tempo de tromboplastina parcial ativada",
                "activated partial thromboplastin time",
                "a.p.t.t",
                "aptt",
                "ttpa",
            ),
            "fibrinogen": ("Fibrinogen", "fibrinogenio", "fibrinogen"),
            "d_dimer": ("D-dimer", "dimero d", "d-dimero", "d-dimer"),
        },
    ),
    "urine": (
        "Urine studies",
        {
            "urinalysis": (
                "Urinalysis",
                "urina tipo i",
                "urina tipo 1",
                "exame de urina",
                "urinalise",
                "urinalysis",
                "eas",
            ),
            "urine_culture": ("Urine culture", "urocultura", "cultura de urina", "urine culture"),
            "urine_albumin": (
                "Urine albumin",
                "albumina urinaria",
                "microalbuminuria",
                "urinary microalbumin",
                "urine microalbumin",
                "urinary albumin",
                "urine albumin",
            ),
            "urine_acr": (
                "Urine albumin-to-creatinine ratio",
                "relacao albumina creatinina",
                "urine albumin creatinine ratio",
                "albumin creatinine ratio",
                "urine acr",
                "uacr",
            ),
            # Dipstick and microscopy items. Every name here says "urine" or only exists in
            # urine; the bare names a urine section prints ("Glucose", "Protein") are in
            # URINE_SECTION_NAMES and are only read inside a urine section.
            "urine_colour": (
                "Urine colour",
                "cor da urina",
                "urine colour",
                "urine color",
            ),
            "urine_appearance": (
                "Urine appearance",
                "aspecto da urina",
                "urine appearance",
                "urine clarity",
            ),
            "urine_ph": ("Urine pH", "ph urinario", "ph da urina", "urine ph"),
            "urine_specific_gravity": (
                "Urine specific gravity",
                "densidade urinaria",
                "urine specific gravity",
                "specific gravity",
            ),
            "urine_protein": (
                "Urine protein",
                "proteina urinaria",
                "proteinas na urina",
                "urinary protein",
                "urine protein",
            ),
            "urine_glucose": (
                "Urine glucose",
                "glicose urinaria",
                "glicose na urina",
                "urinary glucose",
                "urine glucose",
                "glicosuria",
                "glycosuria",
            ),
            "urine_blood": (
                "Urine blood",
                "hemoglobina urinaria",
                "sangue na urina",
                "urine haemoglobin",
                "urine hemoglobin",
                "blood in urine",
                "urine blood",
            ),
            "urine_ketones": (
                "Urine ketones",
                "corpos cetonicos na urina",
                "cetonas urinarias",
                "urinary ketones",
                "urine ketones",
                "cetonuria",
                "ketonuria",
            ),
            "urine_bilirubin": (
                "Urine bilirubin",
                "bilirrubina urinaria",
                "bilirrubina na urina",
                "urine bilirubin",
            ),
            "urine_urobilinogen": (
                "Urine urobilinogen",
                "urobilinogenio",
                "urine urobilinogen",
                "urobilinogen",
            ),
            "urine_nitrite": (
                "Urine nitrite",
                "nitritos",
                "nitrito",
                "urine nitrites",
                "urine nitrite",
                "nitrites",
                "nitrite",
            ),
            "urine_leucocyte_esterase": (
                "Urine leucocyte esterase",
                "esterase leucocitaria",
                "leucocyte esterase",
                "leukocyte esterase",
            ),
            "urine_leucocytes": (
                "Urine leucocytes",
                "leucocitos urinarios",
                "urine white blood cells",
                "urine white cells",
                "urine leucocytes",
                "urine leukocytes",
                "urine wbc",
            ),
            "urine_erythrocytes": (
                "Urine erythrocytes",
                "hemacias urinarias",
                "urine red blood cells",
                "urine red cells",
                "urine erythrocytes",
                "urine rbc",
            ),
            "urine_epithelial_cells": (
                "Urine epithelial cells",
                "celulas epiteliais na urina",
                "urine epithelial cells",
            ),
            "urine_yeast": ("Urine yeast", "leveduras na urina", "urine yeasts", "urine yeast"),
            "urine_bacteria": (
                "Urine bacteria",
                "bacterias na urina",
                "urine bacteria",
                "bacteriuria",
            ),
            "urine_crystals": (
                "Urine crystals",
                "cristais na urina",
                "urine crystals",
            ),
            "urine_casts": (
                "Urine casts",
                "cilindros urinarios",
                "urine casts",
            ),
        },
    ),
    "infection": (
        "Microbiology and serology",
        {
            "hiv": (
                "HIV screening",
                "sorologia hiv",
                "anti hiv",
                "hiv screening",
                "hiv ag ab",
                "hiv",
            ),
            "hepatitis_b": (
                "Hepatitis B surface antigen",
                "antigeno de superficie da hepatite b",
                "hepatitis b surface antigen",
                "hbsag",
            ),
            "hepatitis_b_antibody": (
                "Hepatitis B surface antibodies",
                "anti hbs",
                "hepatitis b surface antibody",
                "hbsab",
            ),
            # Total core antibody; "Anti-HBc IgM" is a different test and maps to nothing.
            "hepatitis_b_core_antibody": (
                "Hepatitis B core antibody",
                "anticorpo anti hbc total",
                "anti hbc total",
                "anti hbc",
                "hepatitis b total core antibody",
                "hepatitis b core antibody total",
                "hepatitis b core antibodies",
                "hepatitis b core antibody",
                "hep b core antibody",
                "hep b core ab",
                "hbcab",
                "hbct",
            ),
            "hepatitis_b_e_antigen": (
                "Hepatitis B e antigen",
                "antigeno e da hepatite b",
                "hepatitis b e antigen",
                "hepatitis be antigen",
                "hep b eag",
                "hbeag",
            ),
            "hepatitis_b_e_antibody": (
                "Hepatitis B e antibody",
                "anticorpo anti hbe",
                "anti hbe",
                "hepatitis b e antibodies",
                "hepatitis b e antibody",
                "hepatitis be antibody",
                "hep b eab",
                "hbeab",
            ),
            "hepatitis_c": ("Hepatitis C antibody", "anti hcv", "hepatitis c antibody"),
            "syphilis": (
                "Syphilis serology",
                "sorologia para sifilis",
                "syphilis serology",
                "treponema pallidum igg",
                "t pallidum igg",
                "vdrl",
                "rpr",
            ),
            "blood_culture": ("Blood culture", "hemocultura", "blood culture"),
            "stool_culture": ("Stool culture", "coprocultura", "stool culture"),
        },
    ),
    "coeliac": (
        "Coeliac serology",
        {
            "ttg_iga": (
                "Tissue transglutaminase IgA",
                "anticorpo antitransglutaminase tecidual iga",
                "antitransglutaminase tecidual iga",
                "antitransglutaminase iga",
                "tissue transglutaminase antibody iga",
                "tissue transglutaminase iga antibody",
                "tissue transglutaminase iga ab",
                "tissue transglutaminase iga",
                "transglutaminase iga antibody",
                "transglutaminase iga",
                "anti ttg iga",
                "ttg iga antibody",
                "ttg iga ab",
                "ttg iga",
                "iga ttg",
            ),
            # Deamidated gliadin only; the older, non-deamidated gliadin antibody test is not it.
            "dgp_igg": (
                "Deamidated gliadin peptide IgG",
                "anticorpo antigliadina deamidada igg",
                "antigliadina deamidada igg",
                "gliadina deamidada igg",
                "deamidated gliadin peptide antibody igg",
                "deamidated gliadin peptide igg antibody",
                "deamidated gliadin peptide igg ab",
                "deamidated gliadin peptide igg",
                "deamidated gliadin igg",
                "anti dgp igg",
                "dgp igg antibody",
                "dgp igg ab",
                "dgp igg",
                "igg dgp",
            ),
        },
    ),
}


_REPORT = re.compile(
    r"\b(?:valor(?:es)? de referencia|intervalo(?:s)? de referencia|reference intervals?|"
    r"reference ranges?|laboratory report|laudo laboratorial|resultado(?:s)? do exame|"
    r"resultado\s*:|result\s*:|pathology report)(?:\b|(?<=:))"
)
_REQUEST = re.compile(
    r"\b(?:solicito|solicitacao de exames|pedido de exames|requisicao de exames|"
    r"exames solicitados|requested tests|pathology request|laboratory request|"
    r"referral for pathology|requisicao medica|requisitam-se os seguintes exames)\b"
)
_PRESCRIPTION = re.compile(
    r"\b(?:receituario|prescricao medica|prescription|posologia|tomar\s+\d|"
    # Medication instructions: how to draw up and inject a dose.
    r"syringes?|seringas?|subcutaneous|subcutanea|injection therap(?:y|ies))\b"
)
_IMAGING = re.compile(
    r"\b(?:ressonancia magnetica|tomografia computadorizada|ultrassonografia|ultrassom|"
    r"magnetic resonance imaging|computed tomography|ultrasound report|ultrasound abdomen|"
    r"abdominal ultrasound|ultrasound\s*-\s*[a-z]+|radiology|radiologia|sonographer|"
    r"radiology report|raio[ -]x|densitometria ossea|bone density report)\b"
)
# An imaging report has findings or a conclusion; a form that only names the modality is the
# referral for it.
_IMAGING_REPORT = re.compile(
    r"\b(?:findings|impression|conclusion|conclusao|impressao|achados|relatorio|laudo|"
    r"ultrasound report|radiology report|bone density report|report status)\b"
)
_OTHER = re.compile(
    r"\b(?:medical certificate|atestado medico|clinical letter|referral letter|"
    r"declaracao de comparecimento|discharge summary|sumario de alta|clinical review|"
    r"consultation|progress notes?|treatment plan|tax invoice|invoice number|nota fiscal)\b"
)
_MONTHS = {
    **dict.fromkeys(("jan",), 1),
    **dict.fromkeys(("feb", "fev"), 2),
    **dict.fromkeys(("mar",), 3),
    **dict.fromkeys(("apr", "abr"), 4),
    **dict.fromkeys(("may", "mai"), 5),
    **dict.fromkeys(("jun",), 6),
    **dict.fromkeys(("jul",), 7),
    **dict.fromkeys(("aug", "ago"), 8),
    **dict.fromkeys(("sep", "set"), 9),
    **dict.fromkeys(("oct", "out"), 10),
    **dict.fromkeys(("nov",), 11),
    **dict.fromkeys(("dec", "dez"), 12),
}
_MONTH = r"(?P<month>" + "|".join(_MONTHS) + r")[a-z]*\.?"
_DATE_VALUE = (
    r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-](?:\d{4}|\d{2})|"
    rf"\d{{1,2}}[/ .-]{_MONTH}[/ .-]\d{{4}})"
)
# The collection date only; report, print, referral and birth dates are never read.
_DATE = re.compile(
    r"\b(?P<label>data da coleta|data de coleta(?:\s*/\s*recebimento)?|data coleta|"
    r"colhido em|coletado em|collected on|collection date|date collected|"
    r"specimen collected|date collect|coll\.? date|collected)"
    rf"[ \t]*[:.\-]?[ \t]*(?:\n[ \t]*)?(?P<value>{_DATE_VALUE})(?![\d/])"
)
_ANY_DATE = re.compile(
    r"(?<![\d/.-])(?P<first>\d{1,2})[/.-](?P<second>\d{1,2})[/.-](?:\d{4}|\d{2})(?![\d/])|"
    rf"(?<![\d/])\d{{1,2}}[/ .-]{_MONTH}[/ .-]\d{{4}}"
)
# A page that prints both when the sample was collected and when it was reported is a report.
_COLLECTED_LABEL = re.compile(
    r"\b(?:collected|coll\.? date|date collect|collection date|data d[ae] coleta|"
    r"coletado em|colhido em)\b"
)
_REPORTED_LABEL = re.compile(
    r"\b(?:reported|released|liberado em|data de liberacao|data da liberacao)\s*:"
)
# Pathology reports print a laboratory reference and a "Ref. Range" column; OCR may misspell
# the end of "Reference".
_LAB_REFERENCE = re.compile(r"\b(?:lab\.?\s+ref[a-z]*\s*:|ref\s*\.\s*ranges?\b)")

# No minus sign: a dash between a test name and its value is a separator ("TSH-2,5 mUI/L").
_NUMBER = r"[<>≤≥]?\s*\+?\d+(?:[.,]\d+)*"
_UNIT = (
    r"(?:(?:m?u|ui|miu|mlu|uiu|uui|mui|iu|pg|ng|ug|mg|g|l|mmol|umol|nmol|pmol|"
    r"meq|kui|kpa|mosm|x\s*10\s*\^\s*\d+|10\s*\^\s*\d+|mil|milhoes|celulas|cells)"
    r"\s*/\s*(?:dl|ml|l|cm3|mm3|ul)|"
    r"mmol\s*/\s*mol|mm\s*/\s*h|ml\s*/\s*min(?:\s*/\s*1[.,]73\s*m2)?|%"
    r"|(?:fl|pg|s|sec|seg|seconds|min))"
)
_RANGE_BODY = rf"{_NUMBER}\s*(?:-|a|ate|to)\s*{_NUMBER}|[<>≤≥]\s*\d+(?:[.,]\d+)*"
# A single flag letter may follow the range ("H", "L", or a margin letter in a column layout).
# It is kept verbatim as the row's `printed_flag` and never interpreted (HEALTH-03C).
_RANGE = re.compile(
    rf"^\s*[([]?\s*(?:referencia(?:s)?\s*[:-]?\s*)?"
    rf"(?P<range>{_RANGE_BODY})\s*[)\]]?(?:\s+(?P<flag>[a-z*]))?\s*$"
)
_LEAD = r"^[\s.:=\-]*(?:(?:resultado|result)\s*[:=-]?\s*)?"
_VALUE = re.compile(rf"{_LEAD}(?P<value>{_NUMBER})\s*(?P<unit>{_UNIT})(?![\w/])(?P<tail>.*)$")
# A differential count printed as a percentage and then the absolute count with its range.
_DIFFERENTIAL = re.compile(
    rf"{_LEAD}{_NUMBER}\s*%\s*(?P<value>{_NUMBER})\s*(?P<unit>{_UNIT})(?![\w/])(?P<tail>.*)$"
)
# The range printed between the value and its unit ("2.4 (< 2.5) mmol/L").
_RANGE_BEFORE_UNIT = re.compile(
    rf"{_LEAD}(?P<value>{_NUMBER})\s*\(\s*(?P<range>{_RANGE_BODY})\s*\)\s*"
    rf"(?P<unit>{_UNIT})(?![\w/])(?:\s+(?P<flag>[a-z*]))?\s*$"
)
# A ratio with no unit is only read when its printed range follows it directly.
_UNITLESS = re.compile(
    rf"{_LEAD}(?P<value>{_NUMBER})\s*\(\s*(?P<range>{_RANGE_BODY})\s*\)(?:\s+(?P<flag>[a-z*]))?\s*$"
)
# A unitless measure (urine pH, specific gravity): the number, then nothing or its range.
_BARE_NUMBER = re.compile(rf"{_LEAD}(?P<value>{_NUMBER})(?P<tail>.*)$")
# Words that may follow a test name without naming another test.
_NAME_QUALIFIER = re.compile(
    rf"\s*(?:\[[a-z0-9 .\-]{{1,12}}\]|\(\s*total\s*\)|\(\s*{_UNIT}\s*\)|\.(?=\s|$)|"
    r"(?<=\s)(?:re-?std\.?|patient|paciente)(?=\s|$))"
)
_NAME_REPEAT = re.compile(r"[\s(\[\-]*")
_CLOSE_PAREN = re.compile(r"\s*\)")
_CLOSE_BRACKET = re.compile(r"(?:\s*[)\]])?")
_NAME_PARTS = 6
# A one-test table: a "Date Time ... <test>" header, one dated row, then units and range.
_TABLE_HEADER = re.compile(r"^\s*date\s+time\b")
_TABLE_ROW = re.compile(
    rf"^\s*{_DATE_VALUE}\s+\d{{1,2}}:\d{{2}}\s+\S+(?:\s+\S+)*?\s+(?P<value>{_NUMBER})"
    rf"(?:\s*(?P<unit>{_UNIT})(?![\w/]))?(?:\s*\(\s*(?P<range>{_RANGE_BODY})\s*\))?\s*$"
)
_TABLE_UNIT = re.compile(rf"^\s*(?:units?\s*:?\s*)?\(?\s*(?P<unit>{_UNIT})\s*\)?\s*$")
_TABLE_RANGE = re.compile(
    rf"^\s*(?:reference ranges?|ref\.?\s*ranges?)\s*:?\s*\(?\s*(?P<range>{_RANGE_BODY})\s*\)?\s*$"
)
_TABLE_SKIP = re.compile(r"^\s*(?:-{3,}\s*)?$")
# Lines holding only numbers, units or ranges: the columns of a table came apart.
_ORPHAN = re.compile(
    rf"^\s*(?:{_NUMBER}\s*)?(?:%\s*)?(?:{_NUMBER}\s*)?(?:{_UNIT}\s*)?"
    rf"(?:\(\s*(?:{_RANGE_BODY})\s*\)\s*)?$"
)
# Only lines that carry a unit or a bracketed range count; a lone number may be a page number.
_ORPHAN_MARK = re.compile(r"[a-z%(]")
_ORPHAN_LIMIT = 3
# Table rows and column fragments are short; longer lines are not tried against these
# patterns, which would otherwise backtrack for a long time over long runs of digits.
_SHORT_LINE = 120
_TABLE_LINE = 240
_QUALITATIVE = re.compile(
    r"^[\s:.\-=]*(?:(?:resultado|result)\s*[:=-]?\s*)?"
    r"(?P<value>nao reagente|reagente|nao detectado|detectado|negativo|positivo|"
    r"non[- ]reactive|reactive|not detected|detected|negative|positive|"
    # Dipstick grades and microscopy amounts, read only for the groups below.
    r"nao visualizad[oa]s?|not seen|none seen|nil|trace|tracos?|absent|ausentes?|present|"
    r"presentes?|rare|raros|raras|few|occasional|moderate|many|numerosos|numerosas|"
    r"small|large|\+{1,4}|[1-4]\s*\+)\s*$"
)
_QUALITATIVE_GROUPS = {"infection", "urine", "coeliac"}
# Urine colour and clarity are printed as words; only these words are read as their result.
_WORDED = {
    "urine_colour": re.compile(
        r"^[\s:.\-=]*(?P<value>(?:(?:pale|light|dark|deep)\s+)?(?:straw|yellow|amber|orange|"
        r"red|pink|brown|green)|colou?rless|amarel[oa](?:\s+(?:claro|escuro|citrino|palido))?|"
        r"citrino|ambar|incolor|avermelhad[oa]|alaranjad[oa]|castanh[oa]|marrom|vermelh[oa]|"
        r"rosad[oa])\s*$"
    ),
    "urine_appearance": re.compile(
        r"^[\s:.\-=]*(?P<value>clear|(?:slightly\s+)?(?:cloudy|turbid|hazy)|transparente|"
        r"limpid[oa]|(?:ligeiramente\s+|levemente\s+)?turv[oa]|opalescente)\s*$"
    ),
}
# Urine pH and specific gravity have no unit: a bare number, optionally with its printed range.
_BARE_NUMBER_KEYS = {"urine_ph", "urine_specific_gravity"}
# Outside a microscopy section "Leucocytes Negative" may be the dipstick's leucocyte esterase,
# so these counts are only read with a unit there.
_COUNT_KEYS = {"urine_leucocytes", "urine_erythrocytes"}
_COMPARATOR = re.compile(r"\s*[<>≤≥]")
_RESULT_LABEL = re.compile(r"^\s*(?:resultado|result)\s*[:=-]")
# Lines that may sit between a test name and its "Resultado:" line without ending the pairing.
_PENDING_METADATA = re.compile(
    r"^\s*(?:material|amostra|metodo(?:logia)?|method(?:ology)?|specimen|sample)\b"
)
_REFERENCE_ROW = re.compile(
    r"\b(?:valores? (?:de )?referencia|reference (?:range|interval)|"
    r"valor desejavel|normal range|limite de deteccao)\b"
)
_REFERENCE_ONLY = re.compile(
    r"^\s*(?:valor(?:es)? (?:de )?referencia|intervalo(?:s)? de referencia|"
    r"reference range|reference interval|normal range|desirable ranges?|target ranges?|"
    r"valor(?:es)? desejave(?:l|is))\b"
)
_INTERVAL_CONTINUATION = re.compile(r"^\s*(?:-|\ba\b|\bate\b|\bto\b)\s*\d")
_REQUEST_EXCLUSION = re.compile(
    r"\b(?:nao solicitar|nao pedir|nao repetir|nao indicado|sem necessidade|"
    r"dispensado|sem indicacao|contraindicado|excluir|not requested|not needed|"
    r"not indicated|do not order|do not repeat|previous results?|resultado(?:s)? anterior(?:es)?|"
    r"exame(?:s)? anterior(?:es)?|ja realizado(?:s)?|already (?:done|completed))\b"
)
# History wording only disqualifies the exam names that follow it on the same line.
_REQUEST_HISTORY = re.compile(r"\b(?:historico|antecedentes|history of)\b")
_REQUEST_SECTION_END = re.compile(
    r"^\s*(?:observacoes|justificativa|indicacao clinica|diagnostico|"
    r"clinical notes|clinical history|reason for referral|notas|historico|assinatura)\b"
)
_LIST_PREFIX = re.compile(r"^\s*(?:[-*+]?\s*|\d{1,12}\s*[.)\-:]?\s*)$")

_RAISED_OR_LOWERED = "⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉"
_PLAIN_DIGITS = str.maketrans(_RAISED_OR_LOWERED, "01234567890123456789")
_FOOTNOTE_MARKS = str.maketrans(dict.fromkeys(_RAISED_OR_LOWERED, " "))
_UNIT_POWER = re.compile(r"(?<![A-Za-zÀ-ÿ])[cdm]?m[²³]", re.IGNORECASE)
_NAME_SUBSCRIPT = re.compile(r"(?<=[A-Za-zÀ-ÿ])[₀-₉]+")
_PUNCTUATION = str.maketrans({"μ": "u", "‐": "-", "–": "-", "—": "-", "−": "-"})


class _Line(NamedTuple):
    source: str
    text: str
    offsets: list[int] | None


def _plain_digits(match: re.Match) -> str:
    return match[0].translate(_PLAIN_DIGITS)


def _prepare(value: str) -> str:
    """Resolve raised and lowered digits without changing the length of the text.

    Footnote markers must not join a value ("0,9¹" is 0,9 and not 0,91), so they become spaces.
    The digit is kept only for unit powers (m², mm³) and for names such as B₁₂ or T₄.
    """
    value = _UNIT_POWER.sub(_plain_digits, value)
    value = _NAME_SUBSCRIPT.sub(_plain_digits, value)
    return value.translate(_FOOTNOTE_MARKS)


@lru_cache(maxsize=4096)
def _fold_character(char: str) -> str:
    normalized = unicodedata.normalize("NFKD", char.casefold())
    return "".join(part for part in normalized if not unicodedata.combining(part)).translate(
        _PUNCTUATION
    )


def fold_text(value: str) -> str:
    """Lower-case and strip accents so wording can be compared across spellings."""
    return "".join(map(_fold_character, _prepare(value)))


def _fold_line(source: str) -> _Line:
    prepared = _prepare(source)
    if prepared.isascii():
        return _Line(source, prepared.lower(), None)
    parts, offsets = [], []
    for index, char in enumerate(prepared):
        folded = _fold_character(char)
        parts.append(folded)
        offsets.extend([index] * len(folded))
    return _Line(source, "".join(parts), offsets)


def _source(line: _Line, start: int, end: int) -> str:
    """Return the report's own spelling behind a span of the folded line."""
    if line.offsets is None:
        return line.source[start:end]
    limit = len(line.source)
    begin = line.offsets[start] if start < len(line.offsets) else limit
    finish = line.offsets[end] if end < len(line.offsets) else limit
    return line.source[begin:finish]


def _alias_words(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", fold_text(value))


def _alias(words: list[str]) -> str:
    pattern = re.escape(words[0])
    for word in words[1:]:
        # A lone letter or digit must stand apart, so "vitamin a" never matches "vitamina".
        # Points and slashes join the parts of a printed name ("A.P.T.T.", "HIV Ag/Ab").
        pattern += (r"[\s()\-./]+" if len(word) == 1 else r"[\s()\-./]*") + re.escape(word)
    return pattern


def _alias_table(
    *overlays: dict[str, tuple[str, ...]], prefix: str = "a"
) -> tuple[re.Pattern, dict[str, tuple[str, str]]]:
    """Compile every exam alias; each overlay renames its names to its own exam, in order.

    Each table needs its own group-name `prefix`: two tables with the same names would
    compile to one cached pattern, and a match could not tell which table it came from.
    """
    owners: dict[str, str] = {}
    for _, exams in EXAM_GROUPS.values():
        for key, labels in exams.items():
            for label in labels:
                alias = " ".join(_alias_words(label))
                if owners.setdefault(alias, key) != key:
                    raise ValueError(f"Exam alias {alias!r} belongs to two exams")
    for overlay in overlays:
        for key, names in overlay.items():
            for name in names:
                owners[" ".join(_alias_words(name))] = key
    # One alternation over every alias, longest first, so "testosterona livre" is tried before
    # "testosterona" whichever exam each belongs to.
    ordered = sorted(owners, key=lambda alias: (-len(alias.replace(" ", "")), alias))
    groups = {f"{prefix}{index}": (owners[alias], alias) for index, alias in enumerate(ordered)}
    pattern = "|".join(
        rf"(?P<{name}>{_alias(alias.split())})" for name, (_, alias) in groups.items()
    )
    return re.compile(rf"(?<!\w)(?:{pattern})(?!\w)"), groups


_ALIASES = {
    key: (group, labels[0])
    for group, (_, exams) in EXAM_GROUPS.items()
    for key, labels in exams.items()
}

# Inside a urine section a report prints bare names ("Glucose", "Protein", "Leucocytes"):
# there they name the urine test, never the blood test that shares the name. These names
# are read only inside such a section; everywhere else the ordinary aliases apply.
URINE_SECTION_NAMES: dict[str, tuple[str, ...]] = {
    "urine_colour": ("colour", "color", "cor", "coloracao"),
    "urine_appearance": ("appearance", "clarity", "aspecto", "turbidity", "turbidez"),
    "urine_ph": ("ph",),
    "urine_specific_gravity": ("densidade", "sg", "s g"),
    "urine_protein": ("proteins", "protein", "proteinas", "proteina"),
    "urine_glucose": ("glucose", "glicose"),
    "urine_blood": ("blood", "sangue", "haemoglobin", "hemoglobin", "hemoglobina"),
    "urine_ketones": ("ketones", "ketone", "cetonas", "corpos cetonicos"),
    "urine_bilirubin": ("bilirubin", "bilirrubina"),
    "urine_albumin": ("albumin", "albumina"),
    "urine_leucocytes": (
        "white blood cells",
        "white cells",
        "leucocytes",
        "leukocytes",
        "leucocitos",
        "pus cells",
        "piocitos",
        "wbc",
    ),
    "urine_erythrocytes": (
        "red blood cells",
        "red cells",
        "erythrocytes",
        "eritrocitos",
        "hemacias",
        "rbc",
    ),
    "urine_epithelial_cells": (
        "squamous epithelial cells",
        "epithelial cells",
        "celulas epiteliais",
        "epitelios",
    ),
    "urine_yeast": ("yeast cells", "yeasts", "yeast", "leveduras"),
    "urine_bacteria": ("bacteria", "bacterias", "flora bacteriana"),
    "urine_crystals": ("crystals", "cristais"),
    "urine_casts": ("casts", "cilindros"),
}
# Under a dipstick heading the leucocyte and red-cell pads are the esterase and blood tests.
DIPSTICK_SECTION_NAMES: dict[str, tuple[str, ...]] = {
    "urine_leucocyte_esterase": ("leucocytes", "leukocytes", "leucocitos", "white cells"),
    "urine_blood": ("erythrocytes", "eritrocitos", "hemacias", "red cells", "rbc"),
}
for _overlay in (URINE_SECTION_NAMES, DIPSTICK_SECTION_NAMES):
    for _key in _overlay:
        if _ALIASES[_key][0] != "urine":
            raise ValueError(f"Urine section name maps outside the urine group: {_key}")

_ALIASES_PATTERN, _ALIAS_GROUPS = _alias_table()
_URINE_PATTERN, _URINE_GROUPS = _alias_table(URINE_SECTION_NAMES, prefix="u")
_DIPSTICK_PATTERN, _DIPSTICK_GROUPS = _alias_table(
    URINE_SECTION_NAMES, DIPSTICK_SECTION_NAMES, prefix="d"
)
_GROUPS_OF = {
    _ALIASES_PATTERN: _ALIAS_GROUPS,
    _URINE_PATTERN: _URINE_GROUPS,
    _DIPSTICK_PATTERN: _DIPSTICK_GROUPS,
}

# A request for a panel is answered by results for the tests the panel reports.
PANEL_MEMBERS = {
    "full_blood_count": tuple(
        key for key in EXAM_GROUPS["blood_count"][1] if key != "full_blood_count"
    ),
    "lipid_panel": (
        "total_cholesterol",
        "hdl",
        "ldl",
        "non_hdl",
        "vldl",
        "triglycerides",
        "cholesterol_hdl_ratio",
    ),
    "renal_panel": ("creatinine", "urea", "bun", "egfr"),
    "liver_panel": (
        "alt",
        "ast",
        "ggt",
        "alp",
        "bilirubin",
        "direct_bilirubin",
        "indirect_bilirubin",
        "albumin",
        "total_protein",
        "globulin",
    ),
    "iron_studies": ("iron", "ferritin", "transferrin", "transferrin_saturation", "tibc"),
    "coagulation_panel": ("pt", "inr", "aptt", "fibrinogen"),
    "urinalysis": (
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
    ),
}

# Repeat intervals are only ever read from the clinician's own words, within these bounds.
INTERVAL_LIMITS = {"days": 730, "weeks": 104, "months": 60, "years": 5}
_NUMBER_WORDS = {
    "um": 1,
    "uma": 1,
    "dois": 2,
    "duas": 2,
    "tres": 3,
    "quatro": 4,
    "cinco": 5,
    "seis": 6,
    "sete": 7,
    "oito": 8,
    "nove": 9,
    "dez": 10,
    "onze": 11,
    "doze": 12,
    "quinze": 15,
    "dezoito": 18,
    "vinte": 20,
    "trinta": 30,
    "sessenta": 60,
    "noventa": 90,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "fifteen": 15,
    "eighteen": 18,
    "twenty": 20,
    "thirty": 30,
    "sixty": 60,
    "ninety": 90,
}
_UNIT_WORDS = {
    **dict.fromkeys(("dia", "dias", "day", "days"), "days"),
    **dict.fromkeys(("semana", "semanas", "week", "weeks"), "weeks"),
    **dict.fromkeys(("mes", "meses", "month", "months"), "months"),
    **dict.fromkeys(("ano", "anos", "year", "years"), "years"),
}
_FREQUENCY_WORDS = {
    **dict.fromkeys(("mensal", "mensais", "mensalmente", "monthly"), (1, "months")),
    **dict.fromkeys(("bimestral", "bimestrais", "bimestralmente"), (2, "months")),
    **dict.fromkeys(("trimestral", "trimestrais", "trimestralmente", "quarterly"), (3, "months")),
    **dict.fromkeys(("quadrimestral", "quadrimestrais", "quadrimestralmente"), (4, "months")),
    **dict.fromkeys(
        (
            "semestral",
            "semestrais",
            "semestralmente",
            "semiannually",
            "semi-annually",
            "semiannual",
            "semi-annual",
            "half-yearly",
        ),
        (6, "months"),
    ),
    **dict.fromkeys(
        ("anual", "anuais", "anualmente", "annual", "annually", "yearly"), (1, "years")
    ),
}
_COUNT = r"(?:\d{1,3}|" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")"
_PERIOD = r"(?:dias?|days?|semanas?|weeks?|meses|mes|months?|anos?|years?)"
_PERIOD_ONE = r"(?:dia|semana|mes|ano|day|week|month|year)"
_DUE_IN = r"\b(?:em|apos|daqui\s+a|dentro\s+de|in|after)\s+"
# Each form names the count `n` (and `m` where the count is written twice) and the unit `u`.
_INTERVAL_FORMS = (
    ("every", re.compile(rf"\b(?:a\s+)?cada\s+(?P<n>{_COUNT})\s+(?P<u>{_PERIOD})\b")),
    ("every", re.compile(rf"\b(?:a\s+)?cada\s+(?P<u>{_PERIOD_ONE})\b")),
    ("every", re.compile(rf"\bevery\s+(?P<n>{_COUNT})\s+(?P<u>{_PERIOD})\b")),
    ("every", re.compile(rf"\bevery\s+(?P<u>{_PERIOD_ONE})\b")),
    ("every", re.compile(rf"\bde\s+(?P<n>{_COUNT})\s+em\s+(?P<m>{_COUNT})\s+(?P<u>{_PERIOD})\b")),
    (
        "every",
        re.compile(rf"(?<![\d/])(?P<n>\d{{1,3}})\s*/\s*(?P<m>\d{{1,3}})\s*(?P<u>{_PERIOD})\b"),
    ),
    (
        "every",
        re.compile(
            rf"\b(?:uma\s+vez|1\s*x|once)\s+(?:por|ao|a|an|per|every)\s+(?P<u>{_PERIOD_ONE})\b"
        ),
    ),
    (
        "repeat",
        re.compile(
            rf"\b(?:repetir|repita|repete|repeat|recheck)\b[^\d.;]{{0,40}}?{_DUE_IN}"
            rf"(?P<n>{_COUNT})\s+(?P<u>{_PERIOD})\b"
        ),
    ),
    (
        "control",
        re.compile(rf"\bcontrole\b[^\d.;]{{0,30}}?{_DUE_IN}(?P<n>{_COUNT})\s+(?P<u>{_PERIOD})\b"),
    ),
    (
        "return",
        re.compile(
            rf"\bretorn(?:o|ar)\b[^\d.;]{{0,30}}?{_DUE_IN}(?P<n>{_COUNT})\s+(?P<u>{_PERIOD})\b"
        ),
    ),
    (
        "every",
        re.compile(
            r"(?<![\w-])(?P<f>"
            + "|".join(re.escape(word) for word in sorted(_FREQUENCY_WORDS, key=len, reverse=True))
            + r")(?![\w-])"
        ),
    ),
)
# A return visit only sets a repeat interval when the same line ties it to the tests.
_TESTS_WORDING = re.compile(r"\b(?:exames?|tests?|exams?|laboratoriais|laboratorio|labs?)\b")
# A stand-alone interval inside the list only covers the whole request when it says so.
_WHOLE_REQUEST = re.compile(r"\b(?:exames|todos|todas|tests|exams|all|laboratoriais)\b")


def _exam_key(match: re.Match) -> str:
    return _GROUPS_OF[match.re][match.lastgroup][0]


# A urine section opens at a urine heading or a urine specimen line, and a dipstick or
# microscopy heading inside it narrows it. It closes at a heading or specimen line for another
# kind of sample, at a blood panel name, and at the end of the page.
_URINE_OPEN = re.compile(
    r"^\s*(?:urinalysis|urinalise|uroanalise|urina tipo (?:i|1)|exame (?:qualitativo )?de urina|"
    r"sumario de urina|eas|urine|urina|msu|mid[ -]?stream urine|"
    r"(?:material|amostra|specimen|sample)(?:\s+type)?\s*[:\-]?\s*(?:mid[ -]?stream\s+)?urin[ae])"
    r"\b"
)
_DIPSTICK_HEADING = re.compile(
    r"^\s*(?:(?:urine\s+)?dipstick|urine\s+chemistry|chemical (?:examination|analysis)|"
    r"exame quimico|analise quimica|caracteres quimicos|elementos anormais|tira reagente|"
    r"reagent strip)\b"
)
_MICROSCOPY_HEADING = re.compile(
    r"^\s*(?:(?:urine\s+)?micro(?:scopy|scopic(?: examination)?)?|(?:urine\s+)?sediment|"
    r"sedimento(?:scopia)?(?: urinario)?|exame microscopico|analise do sedimento)\b"
)
_PHYSICAL_HEADING = re.compile(
    r"^\s*(?:exame fisico|caracteres fisicos|physical (?:examination|properties)|"
    r"macroscop\w*)\b"
)
# Headings that name urine themselves open a section without an earlier urine heading.
_URINE_IN_HEADING = re.compile(r"^\s*(?:urine\s|dipstick|sedimento)")
_URINE_CLOSE = re.compile(
    r"^\s*(?:(?:material|amostra|specimen|sample|tipo de amostra)(?:\s+type)?\s*[:\-]?\s*"
    r"(?:sangue|soro|plasma|blood|serum|whole blood|fezes|faeces|feces|stool|swab|sputum|"
    r"escarro)|haematology|hematology|hematologia|biochemistry|bioquimica|"
    r"(?:clinical |general )?chemistry|serology|sorologia|"
    r"immunology|imunologia|endocrinology|endocrinologia|hormonios|coagulation|coagulacao|"
    r"parasitologia|faeces|fezes|stool)\b"
)
_BLOOD_PANELS = frozenset(PANEL_MEMBERS) - {"urinalysis"}
_SECTION_PATTERNS = {
    None: _ALIASES_PATTERN,
    "urine": _URINE_PATTERN,
    "microscopy": _URINE_PATTERN,
    "dipstick": _DIPSTICK_PATTERN,
}


def _urine_sections(lines: list[_Line]) -> list[str | None]:
    """The urine section, if any, that each line of one page sits in."""
    states: list[str | None] = []
    state = None
    for line in lines:
        text = line.text
        first = _ALIASES_PATTERN.match(text, _NAME_FILLER.match(text).end())
        named_urine = bool(state or _URINE_IN_HEADING.match(text))
        if _URINE_CLOSE.match(text) or (first and _exam_key(first) in _BLOOD_PANELS):
            state = None
        elif named_urine and _DIPSTICK_HEADING.match(text):
            state = "dipstick"
        elif named_urine and _MICROSCOPY_HEADING.match(text):
            state = "microscopy"
        elif _PHYSICAL_HEADING.match(text) if state else _URINE_OPEN.match(text):
            # A physical-examination heading returns a narrowed section to the whole urine
            # section; a urine heading or specimen line opens one.
            state = "urine"
        states.append(state)
    return states


_NAME_FILLER = re.compile(r"[\s()\[\]\-:;,.*/]*")


URINE_SECTIONS = ("urine", "dipstick", "microscopy")


def exam_key_for_name(name: str, section: str | None = None) -> str | None:
    """Map a printed test name to an exam only when it consists of that exam's names alone.

    "TSH (Hormônio tireoestimulante)" is TSH; "PSA livre" or "Creatinina urinária" name another
    test and map to nothing, the same way the extractor only reads a value directly after a name.
    With a `section` from URINE_SECTIONS the name is read as the extractor reads it inside that
    part of a urine section: bare names ("Glucose") are the urine tests, and a name of a test
    outside the urine group maps to nothing.
    """
    aliases = _SECTION_PATTERNS[section]
    text = fold_text(name)
    position = _NAME_FILLER.match(text).end()
    key = None
    while position < len(text):
        match = aliases.match(text, position)
        if match is None or key not in {None, _exam_key(match)}:
            return None
        key = _exam_key(match)
        position = match.end()
        # The qualifiers a result row may carry ("(Total)", "[HCV]", "(mIU/L)") name no test.
        while (qualifier := _NAME_QUALIFIER.match(text, position)) and qualifier.end() > position:
            position = qualifier.end()
        position = _NAME_FILLER.match(text, position).end()
    if section is not None and key is not None and _ALIASES[key][0] != "urine":
        return None
    return key


def exam_label(key: str) -> str | None:
    """Return the canonical display name of a known exam key."""
    return _ALIASES[key][1] if key in _ALIASES else None


def exam_group(key: str) -> str | None:
    """Return the key of the group a known exam belongs to."""
    return _ALIASES[key][0] if key in _ALIASES else None


def _date_order(text: str) -> str | None:
    """How a document writes numeric dates, from the dates that can only be read one way.

    "17/02/2023" or "17/Feb/2023" show day first, "02/17/2023" month first; a document that
    shows both, or neither, gives no order.
    """
    orders = set()
    for match in _ANY_DATE.finditer(text):
        if match["month"]:
            orders.add("dmy")
            continue
        first, second = int(match["first"]), int(match["second"])
        if first > 12 >= second:
            orders.add("dmy")
        elif second > 12 >= first:
            orders.add("mdy")
    return next(iter(orders)) if len(orders) == 1 else None


def _full_year(year: str) -> int:
    # A two-digit year is read in this century; a date that lands in the future is dropped.
    return int(year) if len(year) == 4 else 2000 + int(year)


def _read_date(value: str, label: str, order: str | None) -> date | None:
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    named = re.fullmatch(rf"(\d{{1,2}})[/ .-]{_MONTH}[/ .-](\d{{4}})", value)
    if named:
        return date(int(named[3]), _MONTHS[named["month"]], int(named[1]))
    first, second, year = re.split(r"[/.-]", value)
    first_number, second_number = int(first), int(second)
    portuguese = label.startswith(("data", "colhido", "coletado"))
    if portuguese or first_number > 12 or (order == "dmy" and second_number <= 12):
        day, month = first_number, second_number
    elif second_number > 12 or order == "mdy":
        day, month = second_number, first_number
    else:
        return None
    return date(_full_year(year), month, day)


def _collection_dates(text: str, order: str | None) -> set[str]:
    """Every distinct collection date printed under a collection label."""
    dates = set()
    today = date.today()
    for match in _DATE.finditer(text):
        try:
            result = _read_date(match["value"], match["label"], order)
        except ValueError:
            continue
        # A misread year or a future date is not a collection date worth proposing.
        if result is not None and EARLIEST_DATE <= result <= today:
            dates.add(result.isoformat())
    return dates


class _Reading(NamedTuple):
    """Where a value, its unit, its printed range and the flag printed after it sit in a
    folded line."""

    value: tuple[int, int]
    unit: tuple[int, int] | None
    range: tuple[int, int] | None
    interval: bool
    comparator: bool
    flag: tuple[int, int] | None = None


def _name_end(text: str, first: re.Match) -> int:
    """Extend a test name over its own abbreviations and harmless qualifiers.

    "Hepatitis B surface antigen [HBsAg]", "Prolactin (mIU/L)", "Bilirubin (Total)" and
    "Prothrombin Time Patient" end where the value starts. Another test name does not.
    """
    key, end = _exam_key(first), first.end()
    # "Lp(a)" or "Bilirubin (Total" leave their bracket open; it closes with the name.
    if text.count("(", first.start(), end) > text.count(")", first.start(), end):
        close = _CLOSE_PAREN.match(text, end)
        end = close.end() if close else end
    # A printed name carries only a few abbreviations and qualifiers.
    for _ in range(_NAME_PARTS):
        again = first.re.match(text, _NAME_REPEAT.match(text, end).end())
        if again and _exam_key(again) == key and again.end() > end:
            end = _CLOSE_BRACKET.match(text, again.end()).end()
            continue
        qualifier = _NAME_QUALIFIER.match(text, end)
        if qualifier and qualifier.end() > end:
            end = qualifier.end()
            continue
        break
    return end


def _flag_span(match: re.Match, offset: int) -> tuple[int, int] | None:
    """Where the flag printed after a range sits, if the row printed one."""
    if match["flag"] is None:
        return None
    return offset + match.start("flag"), offset + match.end("flag")


def _read_value(line: str, start: int, key: str) -> _Reading | None:
    """Read the value printed from `start` on, in one of the row shapes reports use."""
    suffix = line[start:]
    for pattern in (_DIFFERENTIAL, _VALUE, _RANGE_BEFORE_UNIT, _UNITLESS):
        match = pattern.match(suffix)
        if match is None:
            continue
        groups = match.re.groupindex
        unit = (
            (start + match.start("unit"), start + match.end("unit")) if "unit" in groups else None
        )
        reference = flag = None
        interval = False
        if "range" in groups:
            reference = (start + match.start("range"), start + match.end("range"))
            flag = _flag_span(match, start)
        elif "tail" in groups:
            interval = bool(_INTERVAL_CONTINUATION.match(match["tail"]))
            found = _RANGE.match(match["tail"])
            if found:
                offset = start + match.start("tail")
                reference = (offset + found.start("range"), offset + found.end("range"))
                flag = _flag_span(found, offset)
        return _Reading(
            (start + match.start("value"), start + match.end("value")),
            unit,
            reference,
            interval,
            bool(_COMPARATOR.match(match["value"])),
            flag,
        )
    if key in _BARE_NUMBER_KEYS and len(suffix) <= _SHORT_LINE:
        match = _BARE_NUMBER.match(suffix)
        tail = match["tail"] if match else ""
        found = _RANGE.match(tail) if tail.strip() else None
        if match and (found or not tail.strip() or _INTERVAL_CONTINUATION.match(tail)):
            offset = start + match.start("tail")
            return _Reading(
                (start + match.start("value"), start + match.end("value")),
                None,
                (offset + found.start("range"), offset + found.end("range")) if found else None,
                bool(_INTERVAL_CONTINUATION.match(tail)),
                bool(_COMPARATOR.match(match["value"])),
                _flag_span(found, offset) if found else None,
            )
    worded = _WORDED.get(key)
    match = worded.match(suffix) if worded else None
    if match is None and _ALIASES[key][0] in _QUALITATIVE_GROUPS:
        match = _QUALITATIVE.match(suffix)
    if match:
        span = (start + match.start("value"), start + match.end("value"))
        return _Reading(span, None, None, False, False)
    return None


def _table_reading(
    lines: list[_Line], index: int, aliases: re.Pattern = _ALIASES_PATTERN
) -> tuple[str, int, _Reading, dict] | None:
    """Read a one-test table: a "Date Time ... <test>" header and exactly one dated row.

    The unit and range may sit in the row, on a "(unit)" line under the header, or on "Units"
    and "Reference Range" lines under the row. A second dated row (a cumulative table) or a
    missing unit reads nothing.
    """
    header = lines[index].text
    names = list(aliases.finditer(header))
    if not _TABLE_HEADER.match(header) or len({_exam_key(name) for name in names}) != 1:
        return None
    key = _exam_key(names[0])
    extra: dict = {}
    row = None
    position = index + 1
    limit = min(len(lines), index + 8)
    while position < limit:
        text = lines[position].text
        if len(text) > _TABLE_LINE:
            break
        found, unit, reference = (
            pattern.match(text) for pattern in (_TABLE_ROW, _TABLE_UNIT, _TABLE_RANGE)
        )
        if found:
            if row is not None:
                return None
            row = (position, found)
        elif unit:
            extra["unit"] = (position, unit.span("unit"))
        elif reference and row is not None:
            extra["range"] = (position, reference.span("range"))
        elif not _TABLE_SKIP.match(text):
            break
        position += 1
    if row is None:
        return None
    number, found = row
    reading = _Reading(
        found.span("value"),
        found.span("unit") if found["unit"] else None,
        found.span("range") if found["range"] else None,
        False,
        bool(_COMPARATOR.match(found["value"])),
    )
    if reading.unit is None and "unit" not in extra:
        return None
    return key, number, reading, extra


def _scrambled(lines: list[_Line]) -> bool:
    """Columns that came apart leave lines of bare numbers, units and ranges.

    Names and values on such a page can no longer be paired by line, so none are read.
    """
    orphans = sum(
        1
        for line in lines
        if len(line.text) <= _SHORT_LINE
        and _ORPHAN.match(line.text)
        and _ORPHAN_MARK.search(line.text)
    )
    return orphans >= _ORPHAN_LIMIT


def _candidate(
    line: _Line, key: str, reading: _Reading, page_number: int, collection_date: str | None
) -> dict:
    # Matching used the folded line; the saved value, unit and range keep the report's spelling.
    candidate = {
        "exam_key": key,
        "name": _ALIASES[key][1],
        "value": _source(line, *reading.value).strip(),
        "unit": _source(line, *reading.unit).strip() if reading.unit else "",
        "source_page": page_number,
    }
    if reading.range:
        candidate["reference_range"] = _source(line, *reading.range).strip()
    if reading.flag:
        # The marker the report printed after the range ("H", "L", "*"), as printed and never
        # read as high or low here; a row that printed none has no key (HEALTH-03C).
        flag = _source(line, *reading.flag).strip()
        if 1 <= len(flag) <= MAX_PRINTED_FLAG:
            candidate["printed_flag"] = flag
    if collection_date:
        candidate["date"] = collection_date
    return candidate


def _section_reading(key: str, section: str | None, reading: _Reading | None) -> _Reading | None:
    """Drop readings a urine section cannot vouch for.

    Inside a urine section a test outside the urine group may be a urine measurement of that
    substance (urine creatinine, urine sodium), so it is not read as the blood test. Leucocyte
    and red-cell rows outside a microscopy heading are only read as counts with a unit.
    """
    if reading is None:
        return None
    if section is not None and _ALIASES[key][0] != "urine":
        return None
    if key in _COUNT_KEYS and section != "microscopy" and reading.unit is None:
        return None
    return reading


def _candidates(lines: list[_Line], page_number: int, collection_date: str | None) -> list[dict]:
    candidates = []
    seen = set()
    pending: tuple[str, int] | None = None
    reference_block = False
    sections = _urine_sections(lines)
    for line_number, line in enumerate(lines):
        text = line.text
        section = sections[line_number]
        aliases = _SECTION_PATTERNS[section]
        if not text.strip():
            reference_block = False
            continue
        heading = _REFERENCE_ONLY.match(text)
        if heading:
            # A bare heading opens a block of reference rows; one with values is complete.
            rest = text[heading.end() :].strip(" .-")
            reference_block = not rest.strip(":") or rest.endswith(":")
            continue
        table = None if reference_block else _table_reading(lines, line_number, aliases)
        if table:
            key, row_number, reading, extra = table
            pending = None
            if key in seen or (section is not None and _ALIASES[key][0] != "urine"):
                continue
            candidate = _candidate(lines[row_number], key, reading, page_number, collection_date)
            for field, (number, span) in extra.items():
                if not candidate.get("unit" if field == "unit" else "reference_range"):
                    printed = _source(lines[number], *span).strip()
                    candidate["unit" if field == "unit" else "reference_range"] = printed
            seen.add(key)
            candidates.append(candidate)
            continue
        reading = None
        matches = list(aliases.finditer(text))
        if matches and re.fullmatch(r"\s*[-*]?\s*", text[: matches[0].start()]):
            key = _exam_key(matches[0])
            start = _name_end(text, matches[0])
            name_only = not text[start:].strip(" .:-")
            pending = (key, line_number) if name_only else None
            reading = _section_reading(key, section, _read_value(text, start, key))
        elif pending and _RESULT_LABEL.match(text) and line_number - pending[1] <= 5:
            key, pending, name_only = pending[0], None, False
            reading = _section_reading(key, section, _read_value(text, 0, key))
        else:
            # Only blank and specimen or method lines may sit between a name and its result.
            if not (pending and _PENDING_METADATA.match(text)):
                pending = None
            continue
        interval = reading is not None and reading.interval
        comparator = reading is not None and reading.comparator
        if reference_block and not name_only and (reading is None or interval or comparator):
            continue
        # A measured value or a new test name ends the reference block.
        reference_block = False
        if reading is None or interval or (comparator and key in seen):
            continue
        seen.add(key)
        candidates.append(_candidate(line, key, reading, page_number, collection_date))
    return candidates


def _count(word: str) -> int:
    return int(word) if word.isdecimal() else _NUMBER_WORDS[word]


def valid_interval(every: object, unit: object) -> bool:
    """A whole number of days, weeks, months or years within the supported bounds."""
    return (
        type(every) is int
        and isinstance(unit, str)
        and unit in INTERVAL_LIMITS
        and 1 <= every <= INTERVAL_LIMITS[unit]
    )


def _interval_phrases(line: _Line, end: int) -> list[dict]:
    """Repeat intervals written on one line before `end`, in the line's own spelling."""
    found = []
    for kind, pattern in _INTERVAL_FORMS:
        for match in pattern.finditer(line.text, 0, end):
            groups = match.groupdict()
            if groups.get("f"):
                every, unit = _FREQUENCY_WORDS[groups["f"]]
            else:
                every = _count(groups["n"]) if groups.get("n") else 1
                if groups.get("m") and _count(groups["m"]) != every:
                    continue
                unit = _UNIT_WORDS[groups["u"]]
            if valid_interval(every, unit):
                found.append((match.start(), -match.end(), kind, every, unit))
    phrases, covered = [], -1
    # Overlapping readings of one phrase keep the longest, earliest one.
    for start, negative_end, kind, every, unit in sorted(found):
        if start < covered:
            continue
        covered = -negative_end
        phrases.append(
            {
                "start": start,
                "kind": kind,
                "every": every,
                "unit": unit,
                "source_text": _source(line, start, covered).strip(),
            }
        )
    return phrases


def _interval_value(phrase: dict) -> tuple[str, int]:
    """Compare intervals by length, so "6 meses" equals "semestral" and "12 months" "annual"."""
    unit, every = phrase["unit"], phrase["every"]
    if unit in {"months", "years"}:
        return "months", every * (12 if unit == "years" else 1)
    return "days", every * (7 if unit == "weeks" else 1)


class _RequestLine(NamedTuple):
    page: int
    index: int
    indent: int
    listed: list[str]
    mentioned: list[tuple[str, int]]
    phrases: list[dict]
    tests_wording: bool
    whole_request: bool
    segments: list[int]


def _request_exams(
    lines: list[_Line], page_number: int, in_list: bool
) -> tuple[dict[str, int], bool, list[_RequestLine]]:
    """Collect listed exams; `in_list` carries an open request list across a page break.

    Also returns every line that names a test or a repeat interval, for `_request_intervals`.
    """
    exams = {}
    notes = []
    for index, line in enumerate(lines):
        text = line.text
        if not text.strip():
            continue
        listed: list[str] = []
        excluded = bool(_REQUEST_EXCLUSION.search(text))
        history = _REQUEST_HISTORY.search(text)
        # Wording after a history note describes the past, not the request.
        end = history.start() if history else len(text)
        if _REQUEST_SECTION_END.search(text):
            in_list = False
        elif not excluded:
            offset = 0
            header = _REQUEST.search(text)
            if header:
                in_list = True
                rest = text[header.end() :]
                offset = header.end() + len(rest) - len(rest.lstrip(" :.-"))
                lead = re.match(
                    r"(?:os seguintes exames|o seguinte exame)\s*[:\-]?\s*", text[offset:]
                )
                offset += lead.end() if lead else 0
            if in_list:
                remainder = text[offset:]
                tests = list(_ALIASES_PATTERN.finditer(remainder))
                listed_history = _REQUEST_HISTORY.search(remainder)
                if listed_history:
                    tests = [test for test in tests if test.end() <= listed_history.start()]
                if tests and _LIST_PREFIX.fullmatch(remainder[: tests[0].start()]):
                    listed = [_exam_key(test) for test in tests]
                    exams.update(dict.fromkeys(listed, page_number))
        if excluded:
            continue
        mentioned = [
            (_exam_key(test), test.start()) for test in _ALIASES_PATTERN.finditer(text, 0, end)
        ]
        phrases = _interval_phrases(line, end)
        if not (listed or mentioned or phrases):
            continue
        expanded = line.source.expandtabs(4)
        notes.append(
            _RequestLine(
                page_number,
                index,
                len(expanded) - len(expanded.lstrip()),
                listed,
                mentioned,
                phrases,
                bool(_TESTS_WORDING.search(text, 0, end)),
                bool(_WHOLE_REQUEST.search(text, 0, end)),
                [match.start() for match in re.finditer(r"[,;|]", text[:end])],
            )
        )
    return exams, in_list, notes


def _with_scope(phrase: dict, page: int, scope: str) -> dict:
    return {
        "every": phrase["every"],
        "unit": phrase["unit"],
        "source_text": phrase["source_text"],
        "source_page": page,
        "scope": scope,
    }


def _segment_phrases(note: _RequestLine) -> dict[str, list[dict]]:
    """Give each test on a line the interval written beside it.

    One interval on the line covers every test on it. With different intervals on one line,
    a test takes the interval of its own comma- or semicolon-separated part, and nothing when
    that part has none or several.
    """
    tests = [key for key, _ in note.mentioned]
    if len({_interval_value(phrase) for phrase in note.phrases}) <= 1:
        return {key: note.phrases[:1] for key in tests}
    bounds = [0, *note.segments, 10**9]
    found: dict[str, list[dict]] = {}
    for low, high in pairwise(bounds):
        own = [phrase for phrase in note.phrases if low <= phrase["start"] < high]
        for key, start in note.mentioned:
            if low <= start < high:
                found.setdefault(key, []).extend(own or [{"conflict": True}])
    return found


def _parent(notes: list[_RequestLine], position: int) -> _RequestLine | None:
    """The test line an indented line belongs to, directly above it on the same page."""
    child = notes[position]
    previous_index = child.index
    for note in reversed(notes[max(0, position - 4) : position]):
        if note.page != child.page or previous_index - note.index > 2:
            return None
        previous_index = note.index
        names_tests = bool(note.listed or note.mentioned)
        if note.indent < child.indent:
            return note if names_tests else None
        # A sibling line at the same depth that names tests leaves the owner unclear.
        if names_tests:
            return None
    return None


def _request_intervals(
    notes: list[_RequestLine], requested: dict[str, int]
) -> tuple[dict[str, dict | None], dict | None, list[dict]]:
    """Decide the repeat interval of every requested test from the request's own wording.

    An interval written for a test beats one written for the whole request. Different
    intervals for the same scope cancel each other; they are reported, never chosen between.
    """
    by_exam: dict[str, list[dict]] = {}
    whole: list[dict] = []
    ambiguous: list[dict] = []
    listed_positions = [position for position, note in enumerate(notes) if note.listed]
    for position, note in enumerate(notes):
        if not note.phrases:
            continue
        phrases = note.phrases
        if note.mentioned:
            for key, found in _segment_phrases(note).items():
                for phrase in found:
                    entry = (
                        phrase if "conflict" in phrase else _with_scope(phrase, note.page, "exam")
                    )
                    by_exam.setdefault(key, []).append(entry)
            continue
        # Wording about all the tests covers the request, however the layout indents it.
        parent = None if note.whole_request else _parent(notes, position)
        if parent:
            keys = parent.listed or [key for key, _ in parent.mentioned]
            for key in keys:
                by_exam.setdefault(key, []).extend(
                    _with_scope(phrase, note.page, "exam") for phrase in phrases
                )
            continue
        # A return visit is not a repeat interval unless the line speaks about the tests.
        phrases = [phrase for phrase in phrases if phrase["kind"] != "return" or note.tests_wording]
        if not phrases:
            continue
        inside = any(other < position for other in listed_positions) and any(
            other > position for other in listed_positions
        )
        if inside and not note.whole_request:
            ambiguous.append(
                {
                    "scope": "position",
                    "phrases": [phrase["source_text"] for phrase in phrases],
                }
            )
            continue
        whole.extend(_with_scope(phrase, note.page, "request") for phrase in phrases)
    request_interval = None
    if len({_interval_value(phrase) for phrase in whole}) == 1:
        request_interval = whole[0]
    elif whole:
        ambiguous.append(
            {"scope": "request", "phrases": [phrase["source_text"] for phrase in whole]}
        )
    intervals: dict[str, dict | None] = {}
    for key in requested:
        own = by_exam.get(key, [])
        values = {"conflict" if "conflict" in item else _interval_value(item) for item in own}
        if len(values) == 1 and "conflict" not in values:
            intervals[key] = own[0]
        elif own:
            intervals[key] = None
            ambiguous.append(
                {
                    "scope": "exam",
                    "exam_key": key,
                    "phrases": [item["source_text"] for item in own if "source_text" in item],
                }
            )
        else:
            intervals[key] = request_interval
    return intervals, request_interval, ambiguous


def _number_styles(number: str) -> set[str]:
    """The decimal conventions under which printed digits read as one number."""
    styles = set()
    for style, decimal_mark, group_mark in (
        ("comma-decimal", ",", "."),
        ("point-decimal", ".", ","),
    ):
        whole, mark, fraction = number.partition(decimal_mark)
        if mark and (not fraction.isdecimal() or not whole):
            continue
        # A thousands group never starts with zero: "0.350" is only ever a decimal point.
        grouped = re.fullmatch(rf"[1-9]\d{{0,2}}(?:{re.escape(group_mark)}\d{{3}})+", whole)
        if whole.isdecimal() or grouped:
            styles.add(style)
    return styles


def number_style(language: str | None, printed: list[str]) -> str | None:
    """Decide how a document writes decimals; None when the evidence disagrees or is absent.

    Values that can only be read one way decide first; a mix of both decides nothing. Without
    such values the language of the text decides: Portuguese writes a decimal comma.
    """
    evidence = set()
    for value in printed:
        for number in re.findall(r"\d(?:[\d.,]*\d)?", value):
            styles = _number_styles(number)
            if len(styles) == 1 and ("," in number or "." in number):
                evidence |= styles
    if len(evidence) > 1:
        return None
    if evidence == {"comma-decimal"}:
        return "comma-decimal"
    if evidence == {"point-decimal"}:
        return None if language == "pt" else "point-decimal"
    return {"pt": "comma-decimal", "en": "point-decimal"}.get(language or "")


def review_number_style(review: object) -> str | None:
    """The number style of a stored review, also for reviews saved before it was recorded."""
    if not isinstance(review, dict) or review.get("extraction") != "review":
        return None
    if "number_style" in review:
        style = review["number_style"]
        return style if style in {"comma-decimal", "point-decimal"} else None
    printed = [
        str(row.get(field) or "")
        for row in review.get("candidates", [])
        if isinstance(row, dict)
        for field in ("value", "reference_range")
    ]
    return number_style(review.get("language"), printed)


_PORTUGUESE_WORDS = frozenset(
    {
        "de",
        "da",
        "do",
        "dos",
        "das",
        "em",
        "para",
        "com",
        "nao",
        "exames",
        "exame",
        "resultado",
        "resultados",
        "referencia",
        "valores",
        "paciente",
        "solicito",
        "solicitacao",
        "coleta",
        "medico",
        "material",
        "metodo",
        "laudo",
        "pedido",
        "sangue",
        "jejum",
        "observacoes",
        "data",
    }
)
_ENGLISH_WORDS = frozenset(
    {
        "the",
        "of",
        "and",
        "for",
        "with",
        "not",
        "tests",
        "test",
        "result",
        "results",
        "reference",
        "range",
        "patient",
        "requested",
        "collected",
        "doctor",
        "method",
        "report",
        "request",
        "blood",
        "fasting",
        "notes",
        "sample",
        "specimen",
        "date",
    }
)


def _language(text: str) -> str | None:
    words = re.findall(r"[a-z]+", text)
    portuguese = sum(word in _PORTUGUESE_WORDS for word in words)
    english = sum(word in _ENGLISH_WORDS for word in words)
    if portuguese >= 3 and portuguese >= 2 * english:
        return "pt"
    if english >= 3 and english >= 2 * portuguese:
        return "en"
    return None


def _manual(reason: str, kind: str = "unknown") -> dict:
    return {
        "kind": kind,
        "extraction": "manual",
        "reason": reason,
        "version": EXTRACTOR_VERSION,
        "exam_groups": [],
        "exams": [],
        "request_exams": [],
        "candidates": [],
    }


def _page_names(lines: list[_Line], page: str) -> list[re.Match]:
    """Every exam name on a page, read with the names of the urine section each line is in.

    Names may run across a line break ("Vitamin\\nD"), so the page is searched as a whole;
    lines inside a urine section are searched again with that section's names instead.
    """
    if not lines:
        return []
    sections = _urine_sections(lines)
    starts = list(accumulate((len(line.text) + 1 for line in lines[:-1]), initial=0))
    found = [
        item
        for item in _ALIASES_PATTERN.finditer(page)
        if sections[bisect_right(starts, item.start()) - 1] is None
    ]
    for start, line, section in zip(starts, lines, sections, strict=True):
        if section is not None:
            found.extend(_SECTION_PATTERNS[section].finditer(page, start, start + len(line.text)))
    return sorted(found, key=lambda item: item.start())


def classify_exam_text(text: str) -> dict:
    """Identify exam names and explicit result rows from bounded text for human review."""
    if not text.strip():
        return _manual("no-text")
    if len(text) > MAX_TEXT_BYTES or len(text.encode("utf-8", "replace")) > MAX_TEXT_BYTES:
        return _manual("text-limit")
    recognised, requested, candidate_rows, study_dates = {}, {}, [], set()
    request_notes: list[_RequestLine] = []
    has_report = has_request = has_imaging = has_prescription = has_other = False
    has_imaging_report = False
    request_open = False
    folded_pages = []
    pages = [
        [_fold_line(line) for line in source.splitlines()]
        for source in text.split("\f")[:MAX_PAGES]
    ]
    order = _date_order("\n".join(line.text for lines in pages for line in lines))
    for index, lines in enumerate(pages, start=1):
        page = "\n".join(line.text for line in lines)
        folded_pages.append(page)
        header = bool(
            _LAB_REFERENCE.search(page)
            or (_COLLECTED_LABEL.search(page) and _REPORTED_LABEL.search(page))
        )
        report = bool(_REPORT.search(page) or _REFERENCE_ROW.search(page) or header)
        request = bool(_REQUEST.search(page))
        imaging = bool(_IMAGING.search(page))
        prescription = bool(_PRESCRIPTION.search(page))
        other = bool(_OTHER.search(page))
        dates = _collection_dates(page, order)
        report_date = next(iter(dates)) if len(dates) == 1 else None
        has_report |= report
        has_request |= request
        has_imaging |= imaging
        has_imaging_report |= bool(_IMAGING_REPORT.search(page))
        has_prescription |= prescription
        has_other |= other
        study_dates |= dates
        for item in _page_names(lines, page):
            key, alias = _GROUPS_OF[item.re][item.lastgroup]
            matched = recognised.setdefault(key, (index, []))[1]
            if alias not in matched:
                matched.append(alias)
        # A request list left open at a page break continues on the next page.
        requesting = request or request_open
        if report:
            request_open = False
        elif requesting:
            listed, request_open, notes = _request_exams(lines, index, request_open)
            request_notes.extend(notes)
            for key, page_number in listed.items():
                requested.setdefault(key, page_number)
        readable = report or not (requesting or prescription or imaging or other)
        if (
            readable
            and not (requesting and not (_REFERENCE_ROW.search(page) or header))
            and not _scrambled(lines)
        ):
            rows = _candidates(lines, index, report_date)
            if report or len(rows) >= 2:
                candidate_rows.extend(rows)
    # One collection date in the whole document dates the rows of pages that do not print it.
    document_date = next(iter(study_dates)) if len(study_dates) == 1 else None
    if document_date:
        for row in candidate_rows:
            row.setdefault("date", document_date)
    groups = {}
    for key in recognised:
        group = _ALIASES[key][0]
        groups[group] = groups.get(group, 0) + 1
    # Report wording with exam names is a lab report even when it also says "exames
    # solicitados"; it only stays a request when requested items were actually listed.
    kind = (
        "lab"
        if candidate_rows or (has_report and groups and not requested)
        else "request"
        if has_request
        else "prescription"
        if has_prescription
        else ("imaging" if has_imaging_report else "request")
        if has_imaging
        else "other"
        if has_other
        else "unknown"
    )
    intervals, request_interval, ambiguous = _request_intervals(request_notes, requested)
    language = _language("\n".join(folded_pages))
    findings = {
        "kind": kind,
        "extraction": "review",
        "version": EXTRACTOR_VERSION,
        "report_markers": has_report,
        "exam_groups": [
            {"key": key, "label": EXAM_GROUPS[key][0], "hits": count}
            for key, count in groups.items()
        ],
        "exams": [
            {"key": key, "name": _ALIASES[key][1], "source_page": page, "aliases": aliases}
            for key, (page, aliases) in recognised.items()
        ],
        "request_exams": [
            {
                "key": key,
                "name": _ALIASES[key][1],
                "source_page": page,
                "interval": intervals[key],
            }
            for key, page in requested.items()
        ],
        "request_interval": request_interval,
        "interval_ambiguities": ambiguous,
        "language": language,
        "number_style": number_style(
            language,
            [
                str(row.get(field) or "")
                for row in candidate_rows
                for field in ("value", "reference_range")
            ]
            if kind == "lab"
            else [],
        ),
        "candidates": candidate_rows if kind == "lab" else [],
    }
    if document_date:
        findings["report_date"] = document_date
    return findings


def _extract(arguments: list[str], timeout: float, *, limit: int = MAX_TEXT_BYTES) -> str | None:
    try:
        # Callers supply a resolved local executable and a fixed argv layout, with no shell.
        with (
            subprocess.Popen(  # noqa: S603, RUF100
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            try:
                if process.stdout is None:
                    return None
                read = pool.submit(process.stdout.read, limit + 1)
                content = read.result(timeout=timeout)
                if len(content) > limit or process.wait(timeout=1):
                    return None
            except (TimeoutError, subprocess.TimeoutExpired):
                return None
            finally:
                if process.poll() is None:
                    process.kill()
    except OSError:
        return None
    return content.decode("utf-8-sig", errors="replace")


def _pdftotext_path() -> str | None:
    """Find pdftotext on absolute PATH entries only, never in the current directory."""
    windows = sys.platform == "win32"
    name = "pdftotext.exe" if windows else "pdftotext"
    try:
        current = Path.cwd().resolve()
    except OSError:
        return None
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        try:
            candidate = (directory / name).resolve(strict=True)
        except OSError:
            continue
        if (
            candidate.parent != current
            and candidate.is_file()
            and (windows or os.access(candidate, os.X_OK))
        ):
            return str(candidate)
    return None


def _powershell_path() -> str | None:
    """Use the Windows PowerShell that ships in the system directory, not one from PATH."""
    root = os.environ.get("SystemRoot", "") if sys.platform == "win32" else ""
    candidate = Path(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return str(candidate) if root and candidate.is_absolute() and candidate.is_file() else None


# Scanned-PDF OCR engines (CONT-11, CONTAINER_PLATFORM.md 8 and 8.1). `PHI_OCR_ENGINE` picks
# `windows`, `tesseract` or `none`; without it the engine is `windows` on the host, which finds
# no OCR on a host without Windows PowerShell, as before. An unknown value turns OCR off.
# In container mode (`PHI_RUNTIME=container`) OCR is off (`none`) unless `PHI_OCR_ENGINE` is
# `tesseract` (OCR_AGREEMENT.md F2, L7: CONT-12 measured 155 wrong values from Tesseract
# alone); any other value, `windows` included, also gives `none`. With `none` the text layer
# and the page rendering for the AI check still go to the `ocr` service; only OCR candidates
# are not made, so a scanned PDF goes to entry by hand. In container mode, or when
# `PHI_OCR_URL` is set, every PDF operation goes to the `ocr` service from memory and this
# process writes no file and runs no parser.
#
# C1 (OCR_AGREEMENT 3.1, 10.2): whenever the service is used (container mode, or `PHI_OCR_URL`
# set on the host), `tesseract` takes effect only when `PHI_OCR_RENDER_URL` names a render
# service apart from `PHI_OCR_URL` (the single-use `ocr-render`), so the AI's page images never
# come from the process that made the Tesseract reading. Otherwise the engine is `none` and the
# reason code `ocr-render-missing` is logged. Without `PHI_OCR_ENGINE=tesseract` the engine is
# `none` there too: a host that points `PHI_OCR_URL` at the service gets no Tesseract
# candidates by default (L7). The Windows host without `PHI_OCR_URL` is unchanged.
OCR_ENGINES = ("windows", "tesseract", "none")
CONTAINER_OCR_ENGINES = ("tesseract", "none")
RENDER_MISSING = "ocr-render-missing"
_render_missing_logged = False


def _container_mode() -> bool:
    return os.environ.get("PHI_RUNTIME", "").strip().lower() == "container"


def ocr_engine() -> str:
    configured = os.environ.get("PHI_OCR_ENGINE", "").strip().lower()
    if _uses_service():
        if configured not in CONTAINER_OCR_ENGINES or configured == "none":
            return "none"
        if not ocr_service.separate_renderer():
            _log_render_missing()
            return "none"
        return "tesseract"
    if configured:
        return configured if configured in OCR_ENGINES else "none"
    return "windows"


def _log_render_missing() -> None:
    """Log the reason code once per process; the setting cannot change while it runs."""
    global _render_missing_logged
    if not _render_missing_logged:
        _render_missing_logged = True
        LOGGER.warning("Scanned-PDF OCR is off: %s", RENDER_MISSING)


def _uses_service() -> bool:
    return _container_mode() or bool(os.environ.get(ocr_service.URL_VARIABLE, "").strip())


def _ocr_available(engine: str) -> bool:
    if engine == "windows":
        return _powershell_path() is not None and OCR_SCRIPT.is_file()
    return engine == "tesseract" and ocr_tesseract.available()


def _windows_ocr(path: Path, language: str, timeout: float) -> str | None:
    powershell = _powershell_path()
    if powershell is None:
        return None
    return _extract(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(OCR_SCRIPT),
            "-MaxBytes",
            str(MAX_PDF_BYTES),
            "-MaxPages",
            str(OCR_MAX_PAGES),
            "-Path",
            str(path),
            "-Language",
            language,
        ],
        timeout,
    )


def _ocr_text(engine: str, path: Path, language: str, timeout: float) -> str | None:
    """Page text from a local engine, in the Windows script's `@ocr-lines` format."""
    if engine == "windows":
        return _windows_ocr(path, language, timeout)
    if engine == "tesseract":
        return ocr_tesseract.ocr_pdf(
            path,
            language=language,
            timeout=timeout,
            max_bytes=MAX_PDF_BYTES,
            max_pages=OCR_MAX_PAGES,
            limit=MAX_TEXT_BYTES,
        )
    return None


# The OCR script starts each page with this line and then prints one "left top right bottom",
# tab, text line per recognised line. Text without the first line is used as it came.
OCR_LINES_MARKER = "@ocr-lines"
_OCR_LINE = re.compile(r"(\d{1,6}) (\d{1,6}) (\d{1,6}) (\d{1,6})\t(?P<text>[^\t]*)")
# A gap between two parts of one printed row becomes this many spaces at most.
_OCR_GAP_SPACES = 40


class _OcrLine(NamedTuple):
    middle: float
    height: int
    left: int
    right: int
    text: str


def _ocr_page(page: str) -> str:
    """Put the recognised lines of one page back into the rows they were printed on.

    OCR returns a table column by column: names, then values, then ranges. Lines whose
    middles sit within half a line height of each other belong to one printed row; they are
    joined left to right with spaces for the gaps, as the layout text of a PDF would print
    them. Lines further apart start a new row, so a value is never moved onto another row's
    name. Windows OCR reports the boxes of a slanted scan already straightened, so they are
    used as reported.
    """
    sources = page.splitlines()
    if not sources or sources[0] != OCR_LINES_MARKER:
        return page
    placed = []
    for source in sources[1:]:
        found = _OCR_LINE.fullmatch(source)
        if found is None:
            continue
        left, top, right, bottom = map(int, found.groups()[:4])
        if right <= left or bottom <= top or not found["text"].strip():
            continue
        middle = (top + bottom) / 2
        placed.append(_OcrLine(middle, bottom - top, left, right, found["text"].strip()))
    rows: list[list[_OcrLine]] = []
    for line in sorted(placed):
        if rows:
            row = rows[-1]
            middle = sum(item.middle for item in row) / len(row)
            if abs(line.middle - middle) <= min(line.height, *(item.height for item in row)) / 2:
                row.append(line)
                continue
        rows.append([line])
    printed = []
    for row in rows:
        text, edge = "", None
        for line in sorted(row, key=lambda item: item.left):
            if edge is not None:
                # A character is about half as wide as the line is high.
                gap = round((line.left - edge) / max(1, line.height / 2))
                text += " " * min(_OCR_GAP_SPACES, max(1, gap))
            text += line.text
            edge = line.right if edge is None else max(edge, line.right)
        printed.append(text)
    return "\n".join(printed)


def ocr_rows(text: str) -> str:
    """Rebuild the printed rows of every page the OCR script read; see `_ocr_page`."""
    return "\f".join(_ocr_page(page) for page in text.split("\f"))


def _reading_strength(findings: dict) -> tuple[int, bool]:
    return len(findings["candidates"]), "report_date" in findings


def _local_text(executable: str, path: Path):
    """Read `path` with the local pdftotext in `layout` or `raw` (content order) mode."""

    def read(mode: str, timeout: float) -> str | None:
        return _extract(
            [executable, "-q", f"-{mode}", "-enc", "UTF-8", "-l", str(MAX_PAGES), str(path), "-"],
            timeout,
        )

    return read


def _content_order_reading(executable: str, path: Path, layout: dict, deadline: float) -> dict:
    return _content_order(_local_text(executable, path), layout, deadline)


def _content_order(read_text, layout: dict, deadline: float) -> dict:
    """Read a lab report again in the order its text was written, and keep the better reading.

    Layout mode places text by position, and some report tables come out with names, values
    and ranges on different lines. Content order keeps each row together for those reports.
    It is used only when it reads more rows, or the same rows and a collection date, so a
    layout that already reads well is kept.
    """
    allowed = min(EXTRACTION_SECONDS, deadline - time.monotonic())
    if allowed < 1:
        return layout
    text = read_text("raw", allowed)
    if not text or not text.strip():
        return layout
    ordered = classify_exam_text(text)
    if ordered["kind"] != "lab" or _reading_strength(ordered) <= _reading_strength(layout):
        return layout
    return ordered | {"method": "text"}


def inspect_pdf_path(path: Path, *, language: str = "pt-BR") -> dict:
    """Run the local PDF text extractor and, where available, an OCR fallback.

    In container mode the file's bytes go to the `ocr` service instead (`_inspect_remote`).
    """
    deadline = time.monotonic() + EXTRACTION_BUDGET_SECONDS
    try:
        path = path.resolve(strict=True)
        if not 0 < path.stat().st_size <= MAX_PDF_BYTES:
            return _manual("pdf-size-limit")
        if _uses_service():
            with path.open("rb") as handle:
                return _inspect_remote(handle.read(MAX_PDF_BYTES + 1), language, deadline)
    except OSError:
        return _manual("pdf-text-unavailable")

    executable = _pdftotext_path()
    engine = ocr_engine()

    def read_ocr(recognition_language: str, timeout: float) -> str | None:
        return _ocr_text(engine, path, recognition_language, timeout)

    return _inspect(
        _local_text(executable, path) if executable else None,
        read_ocr if _ocr_available(engine) else None,
        engine,
        language,
        deadline,
    )


def _inspect_remote(raw: bytes, language: str, deadline: float) -> dict:
    """Text layer and OCR from the `ocr` service, sent from memory; no file is written."""
    if not 0 < len(raw) <= MAX_PDF_BYTES:
        return _manual("pdf-size-limit")
    layout = ocr_service.remote_text(raw, mode="layout", timeout=EXTRACTION_SECONDS)
    if layout is None:
        # Unreachable, refused or unusable: the upload is kept for entry by hand (C3).
        return _manual("ocr-unavailable")

    def read_text(mode: str, timeout: float) -> str | None:
        if mode == "layout":
            return "\f".join(layout.pages)
        reading = ocr_service.remote_text(raw, mode=mode, timeout=timeout)
        return "\f".join(reading.pages) if reading else None

    def read_ocr(recognition_language: str, timeout: float) -> ocr_tesseract.OcrReading | None:
        # With the pages read and the document's total, kept with the review (OCR_AGREEMENT 8).
        return ocr_service.remote_ocr_reading(raw, language=recognition_language, timeout=timeout)

    return _inspect(
        read_text,
        read_ocr if ocr_engine() != "none" else None,
        "tesseract",
        language,
        deadline,
    )


def _inspect(read_text, read_ocr, engine: str, language: str, deadline: float) -> dict:
    """Embedded text first, then content order for lab reports, then OCR for sparse text.

    `read_ocr` returns the OCR text, or an `ocr_tesseract.OcrReading`; with a reading, findings
    made from it keep `ocr_pages_read` and `ocr_pages_total` (OCR_AGREEMENT 4.1, 8).
    """
    text = read_text("layout", EXTRACTION_SECONDS) if read_text else None
    direct = classify_exam_text(text) if text else _manual("pdf-text-unavailable")
    written = (text or "").strip()
    if written:
        direct["method"] = "text"
    if read_text and written and direct.get("report_markers"):
        direct = _content_order(read_text, direct, deadline)
    page_count = written.count("\f") + 1
    if direct["kind"] != "unknown" or (
        len(written) >= 80 and (direct["exam_groups"] or page_count > OCR_TEXT_FALLBACK_PAGES)
    ):
        return direct

    if read_ocr and language in {"pt-BR", "en-US"}:
        fallback = "en-US" if language == "pt-BR" else "pt-BR"
        for recognition_language in (language, fallback):
            allowed = min(OCR_SECONDS, deadline - time.monotonic())
            if allowed < OCR_MINIMUM_SECONDS:
                break
            ocr_text = read_ocr(recognition_language, allowed)
            read = {"method": "ocr", "ocr_engine": engine}
            if isinstance(ocr_text, ocr_tesseract.OcrReading):
                read |= {
                    "ocr_pages_read": ocr_text.pages_read,
                    "ocr_pages_total": ocr_text.pages_total,
                }
                ocr_text = ocr_text.text
            ocr_text = ocr_rows(ocr_text) if ocr_text else None
            if ocr_text and ocr_text.strip():
                ocr = classify_exam_text(ocr_text)
                if ocr["kind"] != "unknown" or ocr["exam_groups"]:
                    return ocr | read
                if direct["extraction"] == "manual":
                    direct = ocr | read
    return direct


def sweep_transient_copies(
    directory: Path, *, minimum_age: float = TRANSIENT_MAX_AGE_SECONDS
) -> int:
    """Remove plaintext extraction copies left behind by a crash or a failed delete.

    Only copies older than any running extraction are removed, so a second process that opens
    the same profile cannot delete a file that is still being read.
    """
    removed = 0
    newest = time.time() - minimum_age
    try:
        leftovers = list(directory.glob(TRANSIENT_PREFIX + "*.pdf"))
    except OSError:
        return removed
    for leftover in leftovers:
        try:
            if leftover.lstat().st_mtime <= newest:
                leftover.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def inspect_pdf(raw: bytes, *, private_directory: Path | None = None) -> dict:
    """Extract from a transient copy inside the encrypted, owner-restricted profile."""
    if not 0 < len(raw) <= MAX_PDF_BYTES:
        return _manual("pdf-size-limit")
    if not raw.startswith(b"%PDF-"):
        return _manual("unsupported-pdf")
    if private_directory is None or not private_directory.is_dir():
        return _manual("private-extraction-directory-required")
    if _uses_service():
        # The `ocr` service reads the bytes; no plaintext copy is written here (N1).
        return _inspect_remote(raw, "pt-BR", time.monotonic() + EXTRACTION_BUDGET_SECONDS)
    sweep_transient_copies(private_directory)
    private_copy = None
    try:
        try:
            with tempfile.NamedTemporaryFile(
                dir=private_directory, prefix=TRANSIENT_PREFIX, suffix=".pdf", delete=False
            ) as handle:
                private_copy = Path(handle.name)
                handle.write(raw)
        except OSError:
            return _manual("pdf-text-unavailable")
        return inspect_pdf_path(private_copy)
    finally:
        # A failed delete must not discard the extraction; the next sweep removes the copy.
        if private_copy is not None:
            with suppress(OSError):
                private_copy.unlink(missing_ok=True)


class PageImage(NamedTuple):
    number: int
    media_type: str
    data: bytes


def _page_images(listing: str) -> tuple[list[PageImage], int] | None:
    """Validate the render script's output: a page total, then consecutive encoded pages."""
    lines = listing.strip().split("\n")
    header = re.fullmatch(r"pages ([1-9][0-9]{0,4})", lines[0].strip())
    if header is None or not 2 <= len(lines) <= RENDER_MAX_PAGES + 1:
        return None
    total = int(header[1])
    pages, size = [], 0
    for expected, line in enumerate(lines[1:], start=1):
        parts = line.strip().split(" ")
        if len(parts) != 4 or parts[:2] != ["page", str(expected)] or expected > total:
            return None
        if parts[2] not in _IMAGE_SIGNATURES:
            return None
        media, signature = _IMAGE_SIGNATURES[parts[2]]
        try:
            data = b64decode(parts[3], validate=True)
        except (binascii.Error, ValueError):
            return None
        size += len(data)
        if not data.startswith(signature) or len(data) > RENDER_PAGE_BYTES:
            return None
        if size > RENDER_TOTAL_BYTES:
            return None
        pages.append(PageImage(expected, media, data))
    return pages, total


def render_pdf_pages(
    raw: bytes, *, private_directory: Path | None, timeout: float = RENDER_SECONDS
) -> tuple[list[PageImage], int] | None:
    """Render the first pages of a PDF to images in memory; None when that is not possible.

    Returns the rendered pages and the page count of the document. Only the transient PDF copy
    touches the disk, under the same recognisable name the extraction sweep removes.
    """
    renderer = _renderer()
    if (
        not 0 < len(raw) <= MAX_PDF_BYTES
        or not raw.startswith(b"%PDF-")
        or private_directory is None
        or not private_directory.is_dir()
        or not _can_render(renderer)
        or timeout <= 0
    ):
        return None
    if renderer == "service":
        # Sent from memory; the listing is validated exactly as the script's output.
        listing = ocr_service.remote_render(raw, timeout=timeout)
        return _page_images(listing) if listing else None
    if renderer == "tesseract":
        return _render_with_poppler(raw, private_directory, timeout)
    powershell = _powershell_path()
    if powershell is None:
        return None
    sweep_transient_copies(private_directory)
    private_copy = None
    try:
        try:
            with tempfile.NamedTemporaryFile(
                dir=private_directory, prefix=TRANSIENT_PREFIX, suffix=".pdf", delete=False
            ) as handle:
                private_copy = Path(handle.name)
                handle.write(raw)
        except OSError:
            return None
        listing = _extract(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(RENDER_SCRIPT),
                "-MaxBytes",
                str(MAX_PDF_BYTES),
                "-MaxPages",
                str(RENDER_MAX_PAGES),
                "-MaxSide",
                str(RENDER_LONGEST_SIDE),
                "-JpegAboveBytes",
                str(RENDER_JPEG_ABOVE_BYTES),
                "-MaxPageBytes",
                str(RENDER_PAGE_BYTES),
                "-MaxTotalBytes",
                str(RENDER_TOTAL_BYTES),
                "-Path",
                str(private_copy.resolve()),
            ],
            timeout,
            limit=RENDER_TOTAL_BYTES * 4 // 3 + 64 * 1024,
        )
        return _page_images(listing) if listing else None
    finally:
        # A failed delete must not discard the pages; the next sweep removes the copy.
        if private_copy is not None:
            with suppress(OSError):
                private_copy.unlink(missing_ok=True)


def _renderer() -> str:
    """`service` in container mode; otherwise the local engine, or the host default."""
    if _uses_service():
        return "service"
    engine = ocr_engine()
    return engine if engine != "none" else "windows"


def _can_render(renderer: str) -> bool:
    if renderer == "service":
        # Pages for the AI check come only from the render service (C1). Without
        # `PHI_OCR_RENDER_URL` nothing is rendered, so nothing is sent ("render-failed").
        return ocr_service.configured_render_url() is not None
    if renderer == "tesseract":
        return pdf_render_poppler.can_render()
    return _powershell_path() is not None and RENDER_SCRIPT.is_file()


def _render_with_poppler(
    raw: bytes, private_directory: Path, timeout: float
) -> tuple[list[PageImage], int] | None:
    """Local poppler pages (a Linux host outside the containers), read by the same validator."""
    sweep_transient_copies(private_directory)
    private_copy = None
    try:
        try:
            with tempfile.NamedTemporaryFile(
                dir=private_directory, prefix=TRANSIENT_PREFIX, suffix=".pdf", delete=False
            ) as handle:
                private_copy = Path(handle.name)
                handle.write(raw)
        except OSError:
            return None
        listing = pdf_render_poppler.render_listing(
            private_copy,
            timeout=timeout,
            max_bytes=MAX_PDF_BYTES,
            max_pages=RENDER_MAX_PAGES,
            longest_side=RENDER_LONGEST_SIDE,
            jpeg_above_bytes=RENDER_JPEG_ABOVE_BYTES,
            max_page_bytes=RENDER_PAGE_BYTES,
            max_total_bytes=RENDER_TOTAL_BYTES,
        )
        return _page_images(listing) if listing else None
    finally:
        # A failed delete must not discard the pages; the next sweep removes the copy.
        if private_copy is not None:
            with suppress(OSError):
                private_copy.unlink(missing_ok=True)


def can_render_pdf_pages() -> bool:
    return _can_render(_renderer())
