"""Curated, fixed explanatory text shown beside laboratory results.

The text is general education only: it describes what a test measures and the kinds of
things that can move a value. It never interprets a result, names a threshold or suggests
an action beyond talking to the clinician who ordered the test. Keys match the exam keys in
`clinical_exams.EXAM_GROUPS`; `tests/unit/test_exam_reference.py` keeps the two in step.
"""

# Raise the version whenever any wording or source changes so cached copies can refresh.
EXPLANATIONS_VERSION = "2026-12-11.6"
EXPLANATIONS_REVIEW = (
    "Written by an AI assistant on 2026-12-11 as general educational information. "
    "Not reviewed by a clinician."
)

_RANGE = (
    "Results are read against the reference range printed on your report by the laboratory "
    "that ran the test, because ranges differ between laboratories, methods, age and sex."
)
_PANEL = (
    "Each result in the group is read against the reference range printed beside it on your "
    "report by the laboratory that ran the test, because ranges differ between laboratories, "
    "methods, age and sex."
)
_REPORTED = (
    "Results of this kind are often reported in words rather than as a number and are read as "
    "worded on the report from the laboratory that ran the test; where a reference range is "
    "printed, it belongs to that laboratory and method, and ranges can also differ with age "
    "and sex."
)

_MEDLINEPLUS = "https://medlineplus.gov/lab-tests/"
_ENCYCLOPEDIA = "https://medlineplus.gov/ency/article/"
_PTEX = "https://ptex.au/ptests.php?q="


def _lab(slug: str, title: str) -> dict:
    return {"title": f"{title} - MedlinePlus Medical Test", "url": f"{_MEDLINEPLUS}{slug}/"}


def _ency(article: str, title: str) -> dict:
    return {
        "title": f"{title} - MedlinePlus Medical Encyclopedia",
        "url": f"{_ENCYCLOPEDIA}{article}.htm",
    }


def _ptex(query: str, title: str) -> dict:
    return {"title": f"{title} - Pathology Tests Explained", "url": f"{_PTEX}{query}"}


_CBC = _lab("complete-blood-count-cbc", "Complete Blood Count (CBC)")
_INDICES = _lab("red-blood-cell-rbc-indices", "Red Blood Cell (RBC) Indices")
_DIFFERENTIAL = _lab("blood-differential", "Blood Differential")
_CHOLESTEROL = _lab("cholesterol-levels", "Cholesterol Levels")
_BILIRUBIN = _lab("bilirubin-blood-test", "Bilirubin Blood Test")
_IRON = _lab("iron-tests", "Iron Tests")
_B12_FOLATE = _ptex("Vitamin+B12+and+folate", "Vitamin B12 and folate")
_TESTOSTERONE = _lab("testosterone-levels-test", "Testosterone Levels Test")
_PT_INR = _lab("prothrombin-time-test-and-inr-ptinr", "Prothrombin Time Test and INR (PT/INR)")
_URINE_ALBUMIN = _lab("microalbumin-creatinine-ratio", "Microalbumin Creatinine Ratio")
_HEPATITIS_B = _ptex("Hepatitis+B", "Hepatitis B")
_HEPATITIS_B_MARKERS = {
    "title": "Hepatitis B tests - Lab Tests Online UK",
    "url": "https://labtestsonline.org.uk/tests/hepatitis-b-virus-antibodies",
}
_PSA_FORMS = _ptex("Prostate+specific+antigen", "Prostate specific antigen")
_COELIAC = _ptex(
    "Deamidated+Gliadin+Antibody+%28Coeliac+Disease+Test%29",
    "Deamidated Gliadin Antibody (Coeliac Disease Test)",
)
_URINE_DIPSTICK = _ptex(
    "Urine+dipstick+and+microscopy+%28Urinalysis%29",
    "Urine dipstick and microscopy (Urinalysis)",
)
_URINALYSIS = _ency("003579", "Urinalysis")


def _entry(summary: str, factors: str, source: dict, note: str = _RANGE) -> dict:
    """Build one entry; `note` is the closing sentence about how results are read."""
    return {
        "summary": " ".join(summary.split()),
        "detail": " ".join(f"{factors} {note}".split()),
        "source": dict(source),
    }


EXPLANATIONS: dict[str, dict] = {
    # Blood count
    "full_blood_count": _entry(
        """A full blood count is a group of measurements made on a single blood sample. It
        counts the main types of cell in your blood - red cells, which carry oxygen, white
        cells, which help fight infection, and platelets, which help blood to clot - and
        describes the red cells through haemoglobin, haematocrit and average cell size.""",
        """Because it bundles several measurements, many things can shift one part of it,
        including hydration, the amount of iron available to the body, infection and reactions
        to medicines. The individual figures are usually read together rather than one at a
        time.""",
        _CBC,
        _PANEL,
    ),
    "red_blood_cells": _entry(
        """This test counts the red blood cells in a sample of your blood. Red cells are made
        in the bone marrow, the spongy tissue inside the larger bones, and contain
        haemoglobin, the iron-rich protein that carries oxygen from the lungs to every part
        of the body.""",
        """The count can move with nutrition (the body needs iron, vitamins and minerals to
        make red cells), with blood loss, with pregnancy and with the health of the bone
        marrow and kidneys. It is usually read alongside haemoglobin and haematocrit from the
        same sample.""",
        _lab("red-blood-cell-rbc-count", "Red Blood Cell (RBC) Count"),
    ),
    "haemoglobin": _entry(
        """This test measures the amount of haemoglobin in your blood. Haemoglobin is the
        iron-rich protein inside red blood cells that picks up oxygen in the lungs and
        delivers it to tissues throughout the body, so the result gives information about
        your red blood cells.""",
        """Haemoglobin can be lower or higher for many reasons, including diet and the amount
        of iron it supplies, blood loss, activity level, some medicines, how well hydrated a
        person is, smoking and living at high altitude.""",
        _lab("hemoglobin-test", "Hemoglobin Test"),
    ),
    "haematocrit": _entry(
        """Haematocrit is the proportion of your blood, by volume, that is made up of red
        blood cells. The rest is mostly plasma, the liquid part of blood, together with white
        cells and platelets. It is measured as part of a full blood count.""",
        """Because it is a proportion, haematocrit moves with the amount of fluid in the
        blood as well as with the number of red cells, so hydration matters and pregnancy
        tends to lower it. It also varies with age, sex, smoking and the altitude at which a
        person lives.""",
        _lab("hematocrit-test", "Hematocrit Test"),
    ),
    "mcv": _entry(
        """Mean cell volume is the average size of your red blood cells. It is worked out as
        part of a full blood count and is one of the red cell indices, a set of figures that
        describe the size and haemoglobin content of red cells rather than how many of them
        there are.""",
        """Average red cell size can be smaller or larger depending on, among other things,
        the supply of iron, vitamin B12 and folate, inherited features of haemoglobin and the
        health of the liver. Age, diet, activity level, medicines and the menstrual period
        can also affect it.""",
        _lab("mcv-mean-corpuscular-volume", "MCV (Mean Corpuscular Volume)"),
    ),
    "mch": _entry(
        """Mean cell haemoglobin is the average amount of haemoglobin carried in a single red
        blood cell. Haemoglobin is the protein that carries oxygen. The figure is reported
        with a full blood count and belongs to the group known as red cell indices, which
        describe the size and quality of red cells.""",
        """It tends to move in the same direction as the average size of the red cells, so
        similar broad influences apply, such as the amount of iron available for making
        haemoglobin and inherited features of red cells. It is rarely read on its own.""",
        _INDICES,
    ),
    "mchc": _entry(
        """Mean cell haemoglobin concentration describes how concentrated, or closely packed,
        haemoglobin is inside your red blood cells. It is reported with a full blood count
        and is one of the red cell indices, the figures that describe the size and quality of
        red cells.""",
        """It can be influenced by the amount of iron available for making haemoglobin and by
        inherited features that change the shape of red cells or the haemoglobin they carry.
        It is read with the other red cell measurements rather than alone.""",
        _INDICES,
    ),
    "rdw": _entry(
        """Red cell distribution width describes how much your red blood cells vary in size
        and volume. Red cells are usually much the same size as one another, so the figure
        shows whether a sample contains a wider mix of smaller and larger cells. It is often
        part of a full blood count.""",
        """The spread of cell sizes can widen when the bone marrow is making red cells
        differently from usual, as can happen in some forms of anaemia and some other
        long-term conditions. On its own the
        figure says little, and it is read together with the other red cell results on the
        report.""",
        _lab("rdw-red-cell-distribution-width", "RDW (Red Cell Distribution Width)"),
    ),
    "white_blood_cells": _entry(
        """This test counts the white blood cells in a sample of your blood. White cells are
        part of the immune system; they are made in the bone marrow and travel through the
        blood and tissues to help the body deal with infection and other illness. The total
        covers several different cell types.""",
        """The count commonly rises and falls with infection, inflammation, allergy, tissue
        injury, stress, smoking, pregnancy and some medicines, and it can be affected by
        conditions and treatments involving the bone marrow. A differential count breaks the
        total down by cell type.""",
        _lab("white-blood-count-wbc", "White Blood Count (WBC)"),
    ),
    "neutrophils": _entry(
        """Neutrophils are the most common type of white blood cell and one of the body's
        main defences against infection, particularly infection caused by bacteria. The count
        is reported as part of a white cell differential, which breaks the total white cell
        count down by cell type.""",
        """Neutrophil numbers can change with infection, inflammation, allergic reactions,
        some medicines including certain steroids and antibiotics, and conditions or
        treatments that affect the bone marrow, where these cells are made.""",
        _DIFFERENTIAL,
    ),
    "lymphocytes": _entry(
        """Lymphocytes are a type of white blood cell that includes B cells and T cells, which
        work together to recognise and fight viruses, bacteria and other invaders. The count
        is reported as part of a white cell differential, which breaks the total white cell
        count down by cell type.""",
        """Lymphocyte numbers can change with infections, with inflammatory conditions and
        conditions affecting the immune system or bone marrow, and with some medicines and
        treatments. The figure is read together with the other white cell types.""",
        _DIFFERENTIAL,
    ),
    "monocytes": _entry(
        """Monocytes are a type of white blood cell that destroys bacteria, viruses and other
        germs, clears away dead cells and boosts the rest of the immune response. The count
        is reported as part of a white cell differential, which breaks the total white cell
        count down by cell type.""",
        """Monocyte numbers can change with infections, with inflammatory conditions, with
        conditions and treatments that affect the bone marrow and with some medicines. The
        figure is read together with the other white cell types.""",
        _DIFFERENTIAL,
    ),
    "eosinophils": _entry(
        """Eosinophils are a type of white blood cell that helps defend the body against
        parasites and other infections. They also take part in allergic responses and help to
        control inflammation. The count is reported as part of a white cell differential,
        which breaks the total white cell count down by cell type.""",
        """Eosinophil numbers can change with allergies, with infections including those
        caused by parasites, with inflammatory conditions and with some medicines. The figure
        is read together with the other white cell types.""",
        _DIFFERENTIAL,
    ),
    "basophils": _entry(
        """Basophils are one of the five main types of white blood cell. They release
        enzymes during allergic reactions and asthma attacks. The count is reported as part
        of a white cell differential, which breaks the total white cell count down by cell
        type.""",
        """Basophil numbers can change with allergic reactions, with inflammatory conditions,
        with conditions and treatments that affect the bone marrow and with some medicines.
        The figure is read together with the other white cell types.""",
        _DIFFERENTIAL,
    ),
    "platelets": _entry(
        """A platelet count measures the number of platelets in a sample of your blood.
        Platelets are small blood cells made in the bone marrow. When a blood vessel is
        damaged they stick together with clotting proteins to form a clot and help stop
        bleeding. The count is often part of a full blood count.""",
        """The count can change with infections, particularly viral ones, with pregnancy,
        with conditions involving the immune system or bone marrow and with some medicines
        and treatments.""",
        _lab("platelet-tests", "Platelet Tests"),
    ),
    "reticulocytes": _entry(
        """Reticulocytes are young red blood cells that the bone marrow has just released into
        the blood, where they mature into red cells within a day or two. Counting them shows
        how actively the bone marrow is making new red cells to replace older ones.""",
        """The count tends to rise when the body is replacing red cells, for example after
        bleeding, during pregnancy or for a short time after moving to high altitude. It can
        fall when the marrow is making fewer cells, which may relate to the supply of iron,
        vitamin B12 and folate or to the health of the bone marrow, liver and kidneys.""",
        _lab("reticulocyte-count", "Reticulocyte Count"),
    ),
    # Glucose and diabetes
    "glucose": _entry(
        """This test measures the amount of glucose, a type of sugar, in your blood. Glucose
        comes from food and is the body's main source of energy. The hormone insulin helps
        move glucose from the bloodstream into cells, so the result reflects how the body was
        handling sugar when the sample was taken.""",
        """Blood glucose changes through the day and depends strongly on when a person last
        ate, which is why the report often states whether the sample was taken fasting.
        Stress on the body from illness, injury or surgery and some medicines can also move
        it.""",
        _lab("blood-glucose-test", "Blood Glucose Test"),
    ),
    "a1c": _entry(
        """HbA1c shows the proportion of haemoglobin in your red blood cells that has glucose
        attached to it. Glucose in the blood sticks to haemoglobin, so the figure reflects
        average blood glucose over roughly the past two to three months rather than at a
        single moment.""",
        """Because it depends on red blood cells, conditions that affect them, such as
        anaemia, can shift the result independently of glucose. Kidney and liver conditions,
        pregnancy and some medicines can also affect it.""",
        _lab("hemoglobin-a1c-hba1c-test", "Hemoglobin A1C (HbA1c) Test"),
    ),
    "insulin": _entry(
        """This test measures the amount of insulin in your blood. Insulin is a hormone made
        by the pancreas. It helps move glucose from the bloodstream into the body's cells,
        where it is used for energy, and so helps control blood glucose. It is usually read
        together with a glucose result.""",
        """Insulin rises after eating and falls during fasting, so the timing of the sample
        relative to the last meal matters a great deal, and a fast is usually requested.
        Insulin taken as a medicine and supplements containing biotin can also affect the
        measurement.""",
        _lab("insulin-in-blood-test", "Insulin in Blood Test"),
    ),
    "homa_ir": _entry(
        """HOMA-IR, short for homeostatic model assessment of insulin resistance, is not
        measured directly; it is a figure worked out from fasting insulin and fasting glucose
        results. Insulin resistance means the body's cells respond poorly to insulin, so the
        pancreas releases more of it to move glucose into cells and insulin levels rise.""",
        """Because the figure is built partly from an insulin result, it shares that test's
        limits. Insulin methods differ in what they detect, so one sample can give different
        results in different laboratories. Insulin can break down if red cells are damaged or
        the sample is not separated promptly, and some medicines, including steroids and oral
        contraceptives, can raise it. The cited page notes that most guidelines do not
        recommend measuring insulin routinely to assess insulin resistance.""",
        {
            "title": (
                "Insulin - Lab Tests Online UK (page about the insulin test; "
                "no page about HOMA-IR itself was verified)"
            ),
            "url": "https://labtestsonline.org.uk/tests/insulin",
        },
    ),
    "c_peptide": _entry(
        """C-peptide is a short chain of amino acids that the pancreas releases into the blood
        at the same time as insulin, and in equal amounts, while it makes insulin. C-peptide
        stays in the blood longer than insulin and is not changed by insulin taken as a
        medicine, so it shows how much insulin the body is making itself.""",
        """The result depends on when the person last ate, so a fast may be requested, and
        some tests are taken after a meal on purpose. Kidney function affects it, and
        medicines that change how much insulin the body makes, including some used for
        diabetes, can change it. It is read together with other results, such as glucose.""",
        _lab("c-peptide-test", "C-Peptide Test"),
    ),
    # Lipids
    "lipid_panel": _entry(
        """A lipid panel is a group of blood tests that measure fats carried in your blood. It
        usually reports total cholesterol, HDL cholesterol, LDL cholesterol and triglycerides,
        and may add figures such as non-HDL cholesterol. The body needs some cholesterol to
        make hormones, vitamin D and substances that help digest food.""",
        """Lipid levels reflect diet, body weight, physical activity, smoking, alcohol intake,
        age and family history. A fast of several hours is sometimes requested beforehand, so
        the report may state whether the sample was taken fasting.""",
        _CHOLESTEROL,
        _PANEL,
    ),
    "total_cholesterol": _entry(
        """Total cholesterol is the overall amount of cholesterol in your blood, adding
        together the cholesterol carried in different particles, including LDL and HDL.
        Cholesterol is a waxy, fat-like substance found in every cell of the body; the liver
        makes it, and it is also found in some foods.""",
        """Total cholesterol can be higher or lower depending on diet, particularly the amount
        of saturated fat, body weight, physical activity, alcohol intake, age and family
        history. Because it combines several kinds of cholesterol, it is usually read with
        the rest of the lipid panel.""",
        _CHOLESTEROL,
    ),
    "hdl": _entry(
        """HDL cholesterol is the cholesterol carried in high-density lipoprotein particles.
        These particles carry cholesterol from other parts of the body back to the liver,
        which removes it, and for that reason HDL is often called "good" cholesterol. It is
        one of the standard results in a lipid panel.""",
        """HDL cholesterol can be influenced by physical activity, body weight, smoking and
        family history, and typical levels differ between men and women. It is usually read
        together with the other results in the lipid panel rather than on its own.""",
        _CHOLESTEROL,
    ),
    "ldl": _entry(
        """LDL cholesterol is the cholesterol carried in low-density lipoprotein particles.
        It is often called "bad" cholesterol because too much of it can build up in the walls
        of the arteries. Many laboratories estimate LDL from the other lipid results rather
        than measuring it directly, and the report may say "calculated".""",
        """LDL cholesterol can be influenced by diet, particularly saturated fat, body weight,
        physical activity, age and family history. Where it is calculated, the figure also
        depends on the other lipid results from the same sample, including triglycerides.""",
        _CHOLESTEROL,
    ),
    "non_hdl": _entry(
        """Non-HDL cholesterol is a calculated figure: total cholesterol minus HDL
        cholesterol. It therefore gathers together the cholesterol carried in LDL and in the
        other particles that are not HDL, such as VLDL, into one number. It needs no extra
        blood sample beyond the standard lipid panel.""",
        """Because it is worked out from total and HDL cholesterol, anything that moves either
        of those moves it too, including diet, body weight, physical activity, smoking,
        alcohol intake, age and family history.""",
        _CHOLESTEROL,
    ),
    "vldl": _entry(
        """VLDL cholesterol is the cholesterol carried in very-low-density lipoprotein
        particles. These particles mainly carry triglycerides, another type of fat, through
        the blood. VLDL is usually estimated from the triglyceride result rather than
        measured directly, and some people also call it a "bad" cholesterol.""",
        """Because it is generally estimated from triglycerides, it follows the same
        influences: a recent meal, diet, body weight, physical activity and alcohol intake.
        The report may state whether the sample was taken fasting.""",
        _CHOLESTEROL,
    ),
    "triglycerides": _entry(
        """Triglycerides are a type of fat. They come from food, and the body also turns
        calories it does not need straight away into triglycerides and stores them in fat
        cells for later use as energy. This test measures the amount circulating in your
        blood.""",
        """Triglycerides rise after eating, so a fast is often requested and the report may
        state whether the sample was taken fasting. They can also be influenced by a diet
        high in fat and sugar, alcohol, body weight, smoking, some medicines, inherited
        factors, and thyroid, liver or kidney conditions.""",
        _lab("triglycerides-test", "Triglycerides Test"),
    ),
    "apolipoprotein_a1": _entry(
        """Apolipoprotein A1 is the main protein in HDL particles, the lipoproteins that
        carry "good" cholesterol in the blood. Measuring it gives another view of the HDL
        particles in your blood, alongside the HDL cholesterol figure reported in a standard
        lipid panel.""",
        """Levels tend to follow HDL cholesterol and can be influenced by inherited factors.
        Fasting is generally not needed for this test, although the laboratory or clinician
        may ask for it when other tests are taken at the same time.""",
        _ptex("Apolipoprotein+A-1", "Apolipoprotein A-1"),
    ),
    "apolipoprotein_b": _entry(
        """Apolipoprotein B is a protein that helps move cholesterol around the body. It is
        found on LDL, the particles that carry "bad" cholesterol. Measuring it adds detail to
        a standard lipid panel about the cholesterol-carrying particles in your blood, and
        it is measured in an ordinary blood sample.""",
        """Levels broadly follow the other fats in the blood and are influenced by inherited
        factors, including variants in the gene that directs how the protein is made. A fast of a
        few hours before the sample may be requested.""",
        _ency("003502", "Apolipoprotein B"),
    ),
    "lipoprotein_a": _entry(
        """Lipoprotein(a) is a particle that carries cholesterol in the blood and is a type
        of LDL. Lipoproteins are particles made of protein and fats. How much of it the body
        makes is controlled by genes inherited from a person's parents.""",
        """Levels are set early in life and usually change little over time, so diet and
        exercise tend not to move them, although certain health conditions can affect the
        result. Depending on the laboratory, a fast may be requested before the sample.""",
        _lab("lipoprotein-a-blood-test", "Lipoprotein (a) Blood Test"),
    ),
    "cholesterol_hdl_ratio": _entry(
        """The cholesterol/HDL ratio is a calculated figure: total cholesterol divided by HDL
        cholesterol. It needs no extra blood sample beyond the standard lipid panel and brings
        those two results together in a single number, which some laboratories print with the
        rest of the lipid results.""",
        """Because it is worked out from total and HDL cholesterol, anything that moves either
        of those moves the ratio too. It is read together with the rest of the lipid panel,
        and fasting is often no longer needed before lipid tests.""",
        _ptex("Cholesterol", "Cholesterol"),
    ),
    "omega_3_index": _entry(
        """This test measures two long-chain omega-3 fatty acids, EPA
        (eicosapentaenoic acid) and DHA (docosahexaenoic acid), in the membranes of your red
        blood cells. The result is the share of all the fatty acids in those membranes that
        the two make up together, given as a percentage.""",
        """In the cited research, supplements containing EPA and DHA and how often fish was
        eaten were the factors most closely linked with the result, followed by blood
        triglycerides, age and smoking. Together they explained only about half of the
        differences between people.""",
        {
            "title": (
                "Determinants of Blood Cell Omega-3 Fatty Acid Content - research article "
                "(no consumer page about the omega-3 index was verified)"
            ),
            "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC2785093/",
        },
    ),
    # Kidney function
    "renal_panel": _entry(
        """A kidney function panel is a group of tests that check how well your kidneys are
        working, including how well they clear waste from the blood. It usually includes the
        waste products urea and creatinine, an estimated filtration rate calculated from
        creatinine, and often electrolytes.""",
        """The individual results can shift with hydration, diet, particularly the amount of
        protein and meat eaten, muscle mass and some medicines, and the results are usually
        read together rather than singly.""",
        _ptex("Kidney+function+tests", "Kidney function tests"),
        _PANEL,
    ),
    "creatinine": _entry(
        """Creatinine is a waste product made when muscles are used and a little muscle
        tissue breaks down. The kidneys filter it from the blood and remove it in urine, so
        the amount in the blood is used as a guide to how well the kidneys are filtering.""",
        """The level depends on how much muscle a person carries, their age, what they eat and
        how active they are. Eating meat can raise it temporarily, as can intense exercise
        and dehydration, and some medicines affect it.""",
        _lab("creatinine-test", "Creatinine Test"),
    ),
    "urea": _entry(
        """Urea is a waste product formed in the liver when the body breaks down protein. It
        travels in the blood to the kidneys, which filter it out into urine. Measuring urea
        in your blood is one way of showing how well the kidneys are clearing waste.""",
        """Urea can be influenced by how much protein was eaten recently, by hydration and by
        some medicines, as well as by the health of the kidneys and liver. It is usually read
        together with creatinine from the same sample.""",
        _ptex("Urea+%28blood+and+urine%29", "Urea (blood and urine)"),
    ),
    "bun": _entry(
        """Blood urea nitrogen measures the nitrogen in your blood that is part of urea, a
        waste product formed as the body breaks down protein. Urea is carried in the blood
        and removed by the kidneys in urine, so the result is one of several used to show how
        well the kidneys are working.""",
        """It can be higher with dehydration, a high-protein diet and some medicines, and
        lower when the diet contains little protein. Levels also vary with sex and usually
        rise with age. It is commonly read together with creatinine.""",
        _lab("bun-blood-urea-nitrogen", "BUN (Blood Urea Nitrogen)"),
    ),
    "egfr": _entry(
        """eGFR is an estimate of how much blood your kidneys filter each minute through their
        tiny filters, the glomeruli. It is not measured directly: it is calculated from the
        creatinine level in the blood, or sometimes cystatin C, using a formula that takes
        account of factors such as age and sex.""",
        """Because it is usually calculated from creatinine, things that shift creatinine,
        such as muscle mass, diet, a recent meal containing meat and activity levels, shift
        the estimate too. It also varies with age and body size and is less reliable in some
        situations, such as pregnancy.""",
        _lab(
            "estimated-glomerular-filtration-rate-egfr-and-gfr-tests",
            "Estimated Glomerular Filtration Rate (eGFR) and GFR Tests",
        ),
    ),
    "uric_acid": _entry(
        """Uric acid is a waste product made when the body breaks down purines, chemicals
        that come from the body's own cells and from certain foods and drinks. It dissolves
        in the blood, is filtered out by the kidneys and leaves the body in urine.""",
        """Levels can rise with foods rich in purines, such as red meat, organ meats and some
        seafood, with alcohol and with drinks sweetened with fructose. Many medicines,
        including aspirin, and the vitamin niacin can also affect the result, as can how well
        the kidneys remove uric acid.""",
        _lab("uric-acid-test", "Uric Acid Test"),
    ),
    "cystatin_c": _entry(
        """Cystatin C is a small protein made by almost all cells in the body and released
        into the blood at a steady rate. The kidneys filter it out of the blood, so its level
        can help show how well they are working, and it is used alone or together with
        creatinine to estimate the filtration rate.""",
        """Unlike creatinine, it depends little on how much muscle a person carries. Long-term
        use of steroid medicines can raise it slightly. No particular preparation is needed
        before the sample.""",
        _ptex("Cystatin+C", "Cystatin C"),
    ),
    # Electrolytes and minerals
    "sodium": _entry(
        """Sodium is an electrolyte, a mineral that carries an electrical charge when
        dissolved in body fluids. It helps control the amount of fluid in the body and the
        balance of acids and bases, and helps nerves and muscles work properly. Most of it
        comes from the diet, and the kidneys remove the excess.""",
        """The level reflects the balance between sodium and water, so it can move with fluid
        intake, with fluid lost through diarrhoea or vomiting and with medicines such as
        diuretics, as well as with the health of the kidneys and adrenal glands.""",
        _lab("sodium-blood-test", "Sodium Blood Test"),
    ),
    "potassium": _entry(
        """Potassium is an electrolyte, an electrically charged mineral that cells, nerves,
        the heart and muscles need in order to work properly. Most of the body's potassium
        sits inside cells, with only a small amount in the blood, and the kidneys remove the
        excess in urine.""",
        """The level can move with fluid lost through diarrhoea, vomiting or heavy sweating,
        with medicines such as diuretics and some antibiotics, and with how well the kidneys
        are working. Clenching and relaxing the fist repeatedly during the blood draw can
        raise the measured value temporarily.""",
        _lab("potassium-blood-test", "Potassium Blood Test"),
    ),
    "chloride": _entry(
        """Chloride is an electrolyte, an electrically charged mineral that helps control the
        amount of fluid in the body and the balance of acids and bases. It is usually
        measured together with sodium, potassium and bicarbonate as part of an electrolyte
        panel rather than on its own.""",
        """The level can shift with hydration, with fluid lost through vomiting or diarrhoea
        and with some medicines, including antacids, as well as with the health of the
        kidneys and the body's acid-base balance.""",
        _lab("chloride-blood-test", "Chloride Blood Test"),
    ),
    "bicarbonate": _entry(
        """Most of the carbon dioxide in your blood is carried in the form of bicarbonate, an
        electrolyte that helps keep the balance of acids and bases in the body steady. Carbon
        dioxide is a waste product of turning food into energy; the lungs breathe it out and
        the kidneys also help regulate it.""",
        """The level can be influenced by breathing, by fluid and acid lost through vomiting,
        by dehydration and by the health of the lungs and kidneys. Some prescription and
        over-the-counter medicines can raise or lower it.""",
        _lab("carbon-dioxide-co2-in-blood", "Carbon Dioxide (CO2) in Blood"),
    ),
    "calcium": _entry(
        """This test measures the total amount of calcium in your blood. Nearly all the body's
        calcium is stored in bones and teeth, but the small amount in the blood is needed for
        nerves, muscles and the heart to work. About half of it is attached to proteins and
        the rest is free.""",
        """Because part of it is attached to proteins, total calcium moves with blood protein
        levels. It can also be influenced by vitamin D and other supplements, by some
        medicines and by the parathyroid glands and kidneys, which regulate it.""",
        _lab("calcium-blood-test", "Calcium Blood Test"),
    ),
    "adjusted_calcium": _entry(
        """Adjusted calcium, also called corrected calcium, is a figure the laboratory works
        out from your total calcium and albumin results. Roughly half of the calcium in the
        blood is free and the rest is carried on proteins, mainly albumin, so the adjusted
        figure takes account of a higher or lower albumin level.""",
        """Because it is calculated rather than measured, it moves with both the calcium and
        the albumin results from the same sample. The parathyroid glands, vitamin D and the
        kidneys regulate calcium, and the free, or ionised, calcium can also be measured
        directly in a separate test.""",
        _ptex("Calcium", "Calcium"),
    ),
    "ionised_calcium": _entry(
        """Ionised calcium, also called free calcium, is the calcium in your blood that is
        not attached to proteins. Calcium is needed by all cells; it helps build bones and
        teeth and is important for the heart, muscle contraction, nerve signalling and blood
        clotting.""",
        """Because it is not attached to proteins, it is less affected than total calcium by
        the level of albumin and other proteins in the blood. Many medicines can interfere
        with the result, and the parathyroid glands, kidneys and vitamin D all influence
        it.""",
        _ency("003486", "Calcium - ionized"),
    ),
    "magnesium": _entry(
        """Magnesium is an electrolyte, an electrically charged mineral that the body needs
        for muscles, nerves and the heart to work, for controlling blood pressure and blood
        glucose and for building strong bones. It comes from food, and the kidneys and
        intestines control how much is kept.""",
        """Levels can be influenced by diet, alcohol, how well the gut absorbs magnesium,
        kidney function, pregnancy and medicines such as diuretics, as well as laxatives and
        antacids that contain magnesium. The blood level can stay steady even when the
        body's stores are low, because magnesium is drawn from the bones.""",
        _lab("magnesium-blood-test", "Magnesium Blood Test"),
    ),
    "phosphate": _entry(
        """Phosphate is an electrolyte that contains the mineral phosphorus, so the test is
        sometimes called a phosphorus test. Most of the body's phosphate is in the bones and
        teeth. It comes from food, and the kidneys, intestines and parathyroid hormone
        together control how much stays in the blood.""",
        """Levels can be influenced by diet, by vitamin D, by parathyroid hormone and by how
        well the kidneys are working. Some medicines, vitamins and supplements, including
        laxatives and enemas that contain phosphate, can affect the result, and a fast may be
        requested.""",
        _lab("phosphate-in-blood-test", "Phosphate in Blood Test"),
    ),
    "zinc": _entry(
        """Zinc is an essential trace element. The body needs it to build proteins and for
        many enzymes to work, and it is part of the structure of some proteins and of genetic
        material. It is spread through many tissues rather than kept in one store. Meat, fish
        and dairy foods supply it, and this test measures the zinc in your blood.""",
        """Blood zinc tends to drop after a meal, so a fasting sample may be preferred. It also
        drops during infection, which is why it can be read together with albumin, and it
        tends to be lower in pregnancy and with some medicines, including steroids and oral
        contraceptives. Red blood cells hold far more zinc than plasma, so damage to the cells
        while the sample is taken can push the result up.""",
        {
            "title": "Zinc - Lab Tests Online UK",
            "url": "https://labtestsonline.org.uk/tests/zinc",
        },
    ),
    "copper": _entry(
        """Copper is an essential mineral that the body builds into enzymes. These enzymes
        play a part in handling iron, forming connective tissue, producing energy in cells,
        making the pigment melanin and the working of the nervous system. Copper comes from
        many foods, and this test measures the amount in your blood.""",
        """Blood copper rises during pregnancy and with oestrogen or oral contraceptive use,
        and it can also rise when inflammation or infection is present. Diet and supplements
        that contain copper influence it as well.""",
        _ptex("Copper", "Copper"),
    ),
    # Liver function
    "liver_panel": _entry(
        """A liver function panel measures several substances in your blood that are made or
        processed by the liver. It usually includes the proteins albumin and total protein,
        the enzymes ALT, AST, ALP and GGT, and bilirubin, a waste product from the breakdown
        of old red blood cells.""",
        """The individual results can be affected by alcohol, by many medicines and by whether
        the sample was taken fasting, and a fast is often requested. Patterns across the
        whole group are generally more informative than any single figure.""",
        _lab("liver-function-tests", "Liver Function Tests"),
        _PANEL,
    ),
    "alt": _entry(
        """ALT, alanine aminotransferase, is an enzyme found mainly in the liver. Enzymes are
        proteins that speed up chemical reactions in the body. Only a small amount of ALT is
        usually present in the blood, and it is one of the standard measurements in a liver
        function panel.""",
        """ALT can be affected by many medicines and supplements, by intense exercise and by
        the stage of the menstrual cycle, as well as by anything that affects liver cells. It
        is usually read together with the other liver results.""",
        _lab("alt-blood-test", "ALT Blood Test"),
    ),
    "ast": _entry(
        """AST, aspartate aminotransferase, is an enzyme found mainly in the liver but also in
        the heart, muscles and other tissues. Enzymes are proteins that speed up chemical
        reactions in the body. Only a small amount is usually present in the blood, and it
        is a standard part of a liver function panel.""",
        """Because AST is present in muscle as well as the liver, exercise can raise it.
        Pregnancy, some medicines, age and sex also affect the result. It is usually read
        together with ALT and the other liver results.""",
        _lab("ast-test", "AST Test"),
    ),
    "ggt": _entry(
        """GGT, gamma-glutamyl transferase, is an enzyme found throughout the body but mainly
        in the liver. Enzymes are proteins that speed up chemical reactions. GGT can pass
        into the bloodstream when the liver or bile ducts are affected, and it is often read
        alongside alkaline phosphatase.""",
        """GGT is sensitive to alcohol and can also be affected by some medicines and
        supplements and by smoking. Levels go down after meals, so a fast may be requested
        before the sample.""",
        _lab("gamma-glutamyl-transferase-ggt-test", "Gamma-glutamyl Transferase (GGT) Test"),
    ),
    "alp": _entry(
        """Alkaline phosphatase is an enzyme found in all body tissues, with the largest
        amounts in the liver, bile ducts and bones. Each part of the body makes its own form
        of the enzyme, and the standard blood test measures them all together. It is a usual
        part of a liver function panel.""",
        """Levels are higher in pregnancy and in children and teenagers, whose bones are
        still growing. Eating a fatty meal before the test can raise the result slightly,
        and oral contraceptives and some other medicines can lower or raise it.""",
        _lab("alkaline-phosphatase", "Alkaline Phosphatase"),
    ),
    "bilirubin": _entry(
        """Bilirubin is a yellowish substance made during the body's normal breakdown of old
        red blood cells. The liver processes it and passes it into bile, a fluid that helps
        digest food, and it then leaves the body. Total bilirubin is the overall amount in
        your blood.""",
        """Levels can be influenced by how quickly red cells are being broken down, by the
        health of the liver and bile ducts, and by some medicines, certain foods and
        strenuous exercise. A fast of several hours may be requested before the sample.""",
        _BILIRUBIN,
    ),
    "direct_bilirubin": _entry(
        """Direct bilirubin, also called conjugated bilirubin, is the part of the bilirubin
        in your blood that the liver has already processed. Bilirubin is a yellowish
        substance made when old red blood cells are broken down; after processing, the liver
        passes it into bile so that it can leave the body.""",
        """The direct fraction can be influenced by the health of the liver and bile ducts
        and by some medicines. It is read together with total bilirubin from the same sample
        rather than on its own.""",
        _BILIRUBIN,
    ),
    "indirect_bilirubin": _entry(
        """Indirect bilirubin, also called unconjugated bilirubin, is the part of the
        bilirubin in your blood that the liver has not yet processed. Bilirubin is a
        yellowish substance made when old red blood cells are broken down. The indirect
        figure is usually worked out from the total and direct results.""",
        """It can be influenced by how quickly red blood cells are being broken down and by
        how readily the liver takes bilirubin up. Some medicines, certain foods and strenuous
        exercise can affect bilirubin levels.""",
        _BILIRUBIN,
    ),
    "albumin": _entry(
        """Albumin is a protein made by the liver. It keeps the fluid part of your blood from
        leaking out of the blood vessels and carries hormones, vitamins and enzymes around
        the body. It is a standard part of liver function panels and of broader blood test
        panels.""",
        """Albumin tends to read higher with dehydration and is lower during pregnancy.
        Nutrition, particularly protein in the diet, and the health of the liver and kidneys
        influence it, and some medicines, including steroids, insulin and hormones, can
        change it.""",
        _lab("albumin-blood-test", "Albumin Blood Test"),
    ),
    "total_protein": _entry(
        """Total protein is the combined amount of the two main groups of protein in your
        blood: albumin, which is made in the liver, and globulins, some of which are made by
        the immune system. Proteins carry substances around the body, help fight infection
        and keep fluid inside the blood vessels.""",
        """The result can read higher with dehydration and reflects nutrition and the health
        of the liver and kidneys. Albumin, one of its two components, is lower during
        pregnancy, and some medicines can affect the result.""",
        _lab(
            "total-protein-and-albumin-globulin-a-g-ratio",
            "Total Protein and Albumin/Globulin (A/G) Ratio",
        ),
    ),
    "globulin": _entry(
        """Globulins are a group of proteins in your blood. Some are made by the liver and
        others by the immune system, and they help with liver and kidney function, blood
        clotting and fighting infection. Together with albumin, they make up the total protein
        in your blood.""",
        """Certain medicines, dehydration, pregnancy and other conditions can affect the
        result. It is usually read together with total protein and albumin from the same
        sample, and a separate test, protein electrophoresis, measures each type of globulin.""",
        _lab("globulin-test", "Globulin Test"),
    ),
    # Iron studies and vitamins
    "iron_studies": _entry(
        """Iron studies are a group of blood tests that look at iron in the body from several
        angles: the iron circulating in the blood, transferrin, the protein that moves it
        around, and ferritin, the protein that stores it. Iron is needed to make haemoglobin,
        which carries oxygen in red blood cells.""",
        """Iron in the blood varies through the day and may be higher in the morning, so the
        sample is usually taken then, often after a fast. Supplements that contain iron, oral
        contraceptives and oestrogen treatments can affect the results, as can heavy periods
        and pregnancy.""",
        _IRON,
        _PANEL,
    ),
    "iron": _entry(
        """Serum iron is the amount of iron circulating in the liquid part of your blood at
        the time of the sample. Iron is a mineral the body uses to make haemoglobin, the
        protein in red blood cells that carries oxygen; it comes from food and from
        supplements.""",
        """Serum iron changes through the day and may be higher in the morning, so samples
        are usually taken then, often after a fast. Iron in food or supplements, oral
        contraceptives and oestrogen treatments can also move it, which is why it is read
        with the other iron studies.""",
        _IRON,
    ),
    "ferritin": _entry(
        """Ferritin is a protein that binds iron and stores it in the body. The amount of
        ferritin in your blood is used as a guide to how much iron is held in store. Iron is
        needed to make red blood cells and is also important for muscles, bone marrow
        and organs.""",
        """Ferritin reflects iron intake from food and supplements and iron lost through
        bleeding, including heavy periods, and the demands of pregnancy. It also rises with
        inflammation, such as after an infection or surgery, independently of iron stores.
        The sample is often taken in the morning after a fast.""",
        _lab("ferritin-blood-test", "Ferritin Blood Test"),
    ),
    "transferrin": _entry(
        """Transferrin is the protein that moves iron around the body in the blood. Measuring
        it shows how much carrying capacity for iron your blood has, and it is one of the
        group of tests known as iron studies, which are read together.""",
        """Some medicines, including oral contraceptives and oestrogen treatments, can affect
        iron test results, as can heavy periods and pregnancy. It is read with the other iron
        studies from the same sample, usually taken in the morning.""",
        _IRON,
    ),
    "transferrin_saturation": _entry(
        """Transferrin saturation is a percentage showing how much of your transferrin, the
        protein that moves iron around the body, is carrying iron at the time of the sample.
        It is calculated from other iron studies taken on the same blood sample rather than
        measured directly.""",
        """Because it is worked out from the iron in the blood, it shares that test's
        variation: iron levels change through the day and may be higher in the morning, and
        iron in food or supplements can move them. Samples are usually taken in the morning,
        often after a fast.""",
        _IRON,
    ),
    "tibc": _entry(
        """Total iron-binding capacity measures how well iron attaches to transferrin and
        other proteins in your blood. It is an indirect way of looking at transferrin, the
        protein that moves iron around the body, and it is one of the group of tests known as
        iron studies.""",
        """Some medicines, including oral contraceptives and oestrogen treatments, can affect
        iron test results, as can heavy periods and pregnancy. It is read together with the
        other iron studies from the same sample, usually taken in the morning.""",
        _IRON,
    ),
    "b12": _entry(
        """Vitamin B12 is a vitamin the body cannot make and must get from the diet. It is
        needed to form and repair red blood cells, nerve cells and brain cells and to make
        DNA. This test measures the amount of vitamin B12 in your blood and is often
        requested together with folate.""",
        """Levels reflect what is eaten, any supplements taken and how well the gut absorbs
        the vitamin. Long-term use of some medicines, including metformin and medicines that
        reduce stomach acid, can interfere with absorption, and the body needs more during
        pregnancy.""",
        _B12_FOLATE,
    ),
    "folate": _entry(
        """Folate is a B vitamin that the body cannot make and must get from the diet. Along
        with vitamin B12 it is needed to form and repair red blood cells, nerve cells and
        brain cells and to make DNA. This test measures the amount of folate in your
        blood.""",
        """Levels reflect what is eaten and any supplements taken, and the body needs more
        folate during pregnancy. A fast may be requested before the sample, particularly for
        folate. It is often read together with vitamin B12.""",
        _B12_FOLATE,
    ),
    "vitamin_d": _entry(
        """This test measures the main form of vitamin D circulating in your blood. Vitamin D
        helps the body absorb calcium to build bones and teeth and helps keep
        muscles, nerves and the immune system working. The body makes it when bare skin is
        exposed to sunlight, and it also comes from a few foods and from supplements.""",
        """Levels depend on how much sunlight reaches the skin, on diet and on any supplements
        taken, and on how well the gut absorbs nutrients. Some medicines can affect the
        result.""",
        _lab("vitamin-d-test", "Vitamin D Test"),
    ),
    "vitamin_a": _entry(
        """This test measures the amount of vitamin A in your blood. Vitamin A is a nutrient
        that comes from food; the body needs it for the eyes and for sight in dim light, for
        skin, bones and teeth, and for resisting infection.""",
        """Levels reflect diet and how well the gut absorbs fats, because vitamin A is taken
        up along with fat, so conditions affecting the pancreas or small intestine can lower
        it. A fast is usually requested before the sample.""",
        _ency("003570", "Vitamin A blood test"),
    ),
    "vitamin_c": _entry(
        """Vitamin C, also called ascorbic acid, is a vitamin that dissolves in water. The
        body uses it in forming collagen and in absorbing iron, and it also works as an
        antioxidant. A marked lack of it causes the condition called scurvy. This test measures
        the vitamin C in a blood sample.""",
        """Vitamin C levels fall during infection or inflammation, so laboratories may read
        the result alongside an inflammation marker such as CRP. The sample needs careful handling: it is kept out of the light,
        processed soon after collection and stabilised before freezing. It is usually sent on
        to another laboratory, so results can take longer than for routine tests.""",
        {
            "title": "Vitamin C - Leeds Teaching Hospitals NHS Trust pathology test information",
            "url": "https://www.leedsth.nhs.uk/services/pathology/tests/vitamin-c/",
        },
    ),
    # Thyroid
    "tsh": _entry(
        """TSH, thyroid stimulating hormone, is made by the pituitary gland in the brain. It
        tells the thyroid, a small butterfly-shaped gland at the front of the neck, how much
        thyroid hormone to make. Measuring TSH is usually the first step in looking at how
        the thyroid is working.""",
        """TSH can be higher or lower without any thyroid condition: serious illness
        unrelated to the thyroid can lower it for a short time, pregnancy affects it, and it
        may be higher in very old age. Some medicines also affect the result.""",
        _lab("tsh-thyroid-stimulating-hormone-test", "TSH (Thyroid-stimulating hormone) Test"),
    ),
    "free_t4": _entry(
        """Thyroxine, or T4, is a hormone made by the thyroid gland that helps control how the
        body uses energy. Most T4 in the blood is attached to proteins. Free T4 is the
        unattached, active form that can enter body tissues, and this test measures that
        part.""",
        """T4 results can be affected by severe illness and by some medicines and supplements,
        including oral contraceptives and steroids. The result is usually read together with
        TSH and any other thyroid tests from the same sample.""",
        _lab("thyroxine-t4-test", "Thyroxine (T4) Test"),
    ),
    "free_t3": _entry(
        """Triiodothyronine, or T3, is one of the two main hormones made by the thyroid gland;
        together with T4 it controls how the body uses energy. Most T3 in the blood is
        attached to proteins. Free T3 is the unattached, active form that enters the tissues,
        and this test measures that part.""",
        """Some medicines and supplements can affect the result. No special preparation is
        needed before the sample, and the figure is usually read together with TSH and T4
        from the same sample rather than on its own.""",
        _lab("triiodothyronine-t3-tests", "Triiodothyronine (T3) Tests"),
    ),
    "thyroid_peroxidase": _entry(
        """This test looks for thyroid peroxidase antibodies in your blood. Antibodies are
        proteins the immune system makes to fight germs; sometimes it makes antibodies that
        act against the body's own tissues, and these ones are directed at the thyroid, the
        hormone-making gland in the neck.""",
        """No special preparation is needed for the test. Laboratories use different methods
        and may report the result as a number or simply as positive or negative, and it is
        usually read together with other thyroid tests.""",
        _lab("thyroid-antibody-tests", "Thyroid Antibody Tests"),
    ),
    "reverse_t3": _entry(
        """Reverse T3 is a form of the thyroid hormone triiodothyronine that the body makes
        from thyroxine, T4. Unlike the active form, T3, it has no effect on the rate at which
        the body uses energy, and it may simply be a by-product. This test measures the
        amount of reverse T3 in your blood.""",
        """Fasting and illnesses with fever tend to raise it, because the body then favours
        making reverse T3 over T3, and most medicines that affect thyroid function also
        change it. It is measured with a specialised method and the sample is usually sent on
        to a reference laboratory.""",
        {
            "title": "Reverse T3 - Children's Minnesota laboratory test manual",
            "url": "https://www.childrensmn.org/Manuals/Lab/chemistry/reverse-t3.pdf",
        },
    ),
    # Hormones
    "testosterone": _entry(
        """Testosterone is a hormone, a chemical messenger carried in the bloodstream. It is
        often thought of as a male sex hormone but is present in everyone, in different
        amounts. Total testosterone is all the testosterone in your blood, both the part
        bound to proteins and the free part.""",
        """Testosterone follows a daily rhythm and is highest in the morning, which is why
        samples are usually taken then. Some medicines, including hormone treatments, affect
        it, and a fast is sometimes requested.""",
        _TESTOSTERONE,
    ),
    "free_testosterone": _entry(
        """Most of the testosterone in your blood is bound to proteins. Free testosterone is
        the small unbound part, which is more readily available for the body to use, for
        example in building bone and muscle. It may be measured directly or estimated from
        other results.""",
        """Like total testosterone, it is highest in the morning, so samples are usually taken
        then. It also depends on the amount of binding protein in the blood, and some
        medicines, including hormone treatments, affect it.""",
        _TESTOSTERONE,
    ),
    "shbg": _entry(
        """SHBG, sex hormone binding globulin, is a protein made mostly in the liver. It
        attaches to sex hormones such as testosterone and oestrogen and so helps control how
        much of them is active in the body. It is usually read together with a total
        testosterone result.""",
        """SHBG changes with age and is influenced by body weight and by thyroid and
        liver function. Medicines that contain hormones, such as oral contraceptives,
        oestrogen therapy and anabolic steroids, can change it.""",
        _lab("shbg-blood-test", "SHBG Blood Test"),
    ),
    "prolactin": _entry(
        """Prolactin is a hormone made by the pituitary gland, a small gland at the base of
        the brain. It affects many body processes, but its main role is to signal breast
        tissue to grow during pregnancy and to make milk after birth. Everyone has some
        prolactin in their blood.""",
        """Prolactin changes through the day, so samples are usually timed for a few hours
        after waking. It is higher during pregnancy and breastfeeding, and small rises can
        follow stress, exercise and sex. Some medicines and vitamins also affect it.""",
        _lab("prolactin-levels", "Prolactin Levels"),
    ),
    "cortisol": _entry(
        """Cortisol is a hormone made by the adrenal glands, two small glands that sit above
        the kidneys. It affects almost every organ and tissue: it helps the body respond to
        stress, reduce inflammation and regulate blood glucose and blood pressure. It can be
        measured in blood, urine or saliva.""",
        """Cortisol follows a strong daily rhythm, highest in the morning and much lower later
        in the day, so the time of the sample matters. Stress and exercise raise it, and
        steroid medicines affect it.""",
        _lab("cortisol-test", "Cortisol Test"),
    ),
    "estradiol": _entry(
        """Estradiol, also spelt oestradiol, is the main form of oestrogen in women of
        childbearing age who are not pregnant. It is made mostly in the ovaries and plays a
        key part in the menstrual cycle and reproductive health; it also supports bone and
        brain health in both sexes.""",
        """In women, levels change a great deal: through the menstrual cycle, in pregnancy
        and after menopause. In men they change little through life. Oral contraceptives,
        menopausal hormone therapy and some supplements affect the result, so the timing of
        the sample matters.""",
        _lab("estrogen-levels-test", "Estrogen Levels Test"),
    ),
    "progesterone": _entry(
        """Progesterone is a hormone made mainly by the ovaries. Each month it prepares the
        lining of the uterus for a possible pregnancy, rising in the second half of the
        menstrual cycle after an egg is released. The adrenal glands also make small amounts,
        and levels rise during pregnancy.""",
        """Levels depend on the point in the menstrual cycle at which the sample was taken
        and on whether a person is pregnant, so the date of the last period may be asked
        for. Some medicines also affect the result.""",
        _lab("progesterone-test", "Progesterone Test"),
    ),
    "fsh": _entry(
        """FSH, follicle-stimulating hormone, is made by the pituitary gland at the base of
        the brain. In women it helps control the menstrual cycle and triggers the growth of
        eggs in the ovaries; in men it helps control the production of sperm. It is usually
        read together with LH.""",
        """In women who menstruate, FSH changes through the month, so the test may be timed to
        a particular point in the cycle, and it rises around menopause. Age, sex and
        medicines that contain sex hormones also influence it.""",
        _lab(
            "follicle-stimulating-hormone-fsh-levels-test",
            "Follicle-Stimulating Hormone (FSH) Levels Test",
        ),
    ),
    "lh": _entry(
        """LH, luteinising hormone, is made by the pituitary gland at the base of the brain.
        In women it helps control the menstrual cycle and triggers the release of an egg
        from the ovary; in men it causes the testicles to make testosterone. It is usually
        read together with FSH.""",
        """In women who menstruate, LH changes through the month and rises quickly just before
        ovulation, so the test may be timed to the cycle; it also rises around menopause.
        Age, sex and some medicines and supplements influence it.""",
        _lab(
            "luteinizing-hormone-lh-levels-test",
            "Luteinizing Hormone (LH) Levels Test",
        ),
    ),
    "dhea_s": _entry(
        """DHEA-S, dehydroepiandrosterone sulfate, is a hormone made mostly in the adrenal
        glands, two small glands above the kidneys. The body uses it in making the sex
        hormones testosterone and oestrogen, and it plays a part in puberty and
        reproduction. This test measures the amount in your blood.""",
        """Levels rise from puberty and fall gradually through adult life, so the range that
        applies depends strongly on age and sex. Supplements that contain DHEA affect the
        result. No special preparation is needed before the sample.""",
        _lab("dhea-sulfate-test", "DHEA Sulfate Test"),
    ),
    "pth": _entry(
        """Parathyroid hormone is made by the parathyroid glands, four pea-sized glands in the
        neck. It controls the level of calcium in your blood by acting on the bones, the
        kidneys and the absorption of calcium from food. It is usually read together with a
        blood calcium result.""",
        """PTH responds to the levels of calcium, vitamin D, phosphate and magnesium in the
        blood and to how well the kidneys are working. The laboratory or clinician may ask
        for the sample at a certain time of day or after a fast.""",
        _lab("parathyroid-hormone-pth-test", "Parathyroid Hormone (PTH) Test"),
    ),
    "psa": _entry(
        """PSA, prostate-specific antigen, is a protein made by the prostate, a gland in the
        male reproductive system that lies just below the bladder and makes the fluid part
        of semen. A small amount of PSA passes into the blood, and this test measures it.""",
        """PSA can be raised by several things, including an enlarged prostate, inflammation
        or infection of the prostate or urinary tract, prostate cancer and some medicines; a
        raised value on its own does not show which. Ejaculation in
        the day before the sample can raise it for a short time. Questions about a result
        are best taken to the clinician who ordered the test.""",
        _lab("prostate-specific-antigen-psa-test", "Prostate-Specific Antigen (PSA) Test"),
    ),
    "free_psa": _entry(
        """PSA, prostate-specific antigen, is a protein made by the prostate. In the blood it
        exists in two forms: free PSA, which is not bound to other proteins, and PSA that is
        bound to them. A standard PSA test measures both together; this test measures the
        free form on its own.""",
        """Free PSA is read together with total PSA from the same sample, and the two are often
        reported as a ratio. Neither figure on its own shows what is causing a change in PSA.
        Questions about a result are best taken to the clinician who ordered the test.""",
        _PSA_FORMS,
    ),
    "free_psa_ratio": _entry(
        """The free-to-total PSA ratio compares the amount of free PSA, the form of
        prostate-specific antigen that is not bound to other proteins, with the total amount
        of PSA in the same blood sample. It is calculated from the two measurements and
        reported as a percentage.""",
        """Because it is worked out from two results, anything that affects either
        measurement can move it, and it is read alongside the total PSA result rather than on
        its own. Questions about a result are best taken to the clinician who ordered the
        test.""",
        _PSA_FORMS,
    ),
    "igf_1": _entry(
        """IGF-I, insulin-like growth factor one, is a hormone made mainly by the liver, and to
        a lesser degree by the muscles, in response to growth hormone. It carries out many of
        the actions of growth hormone, such as promoting the growth of bone and other tissues,
        and its level in the blood follows growth hormone.""",
        """Unlike growth hormone, the level of IGF-I stays steady through the day. Levels are
        low in early childhood, peak around puberty and fall gradually through adult life, so
        the range that applies depends strongly on age. Poor nutrition and long-term illness
        can also lower it.""",
        _ptex("IGF-1", "IGF-1"),
    ),
    "growth_hormone": _entry(
        """Growth hormone is made by the pituitary gland at the base of the brain. It helps
        control growth and development, metabolism and the repair of cells, and the liver
        responds to it by making another hormone, IGF-I, which acts on the tissues. This test
        measures growth hormone in your blood.""",
        """Growth hormone is released into the blood in pulses through the day and night, and
        exercise, sleep, stress and nutrition all influence it, so a single sample is hard to
        read. For that reason it is often measured during a stimulation or suppression test,
        and IGF-I, which stays steadier through the day, is often measured at the same time.""",
        _ptex("Growth+hormone+%28GH%29", "Growth hormone (GH)"),
    ),
    "dht": _entry(
        """Dihydrotestosterone, or DHT, is a hormone responsible for the development of male
        external characteristics. An enzyme called five-alpha-reductase makes it from
        testosterone and from other hormones such as DHEA and androstenedione. This test
        measures the amount circulating in your blood.""",
        """The test is run by specialist laboratories, sometimes only at set intervals, so
        results can take several weeks to arrive. Typical levels differ between men and
        women.""",
        {
            "title": "Dihydrotestosterone - Leeds Teaching Hospitals NHS Trust",
            "url": "https://www.leedsth.nhs.uk/services/pathology/tests/dihydrotestosterone/",
        },
    ),
    # Inflammation and tissue markers
    "crp": _entry(
        """C-reactive protein is a protein the liver makes in response to inflammation, the
        body's way of protecting tissues and helping them heal after injury or infection. A
        high-sensitivity version of the test measures the same protein but can detect much
        smaller changes.""",
        """CRP rises with infection, injury and other causes of inflammation but does not
        show where the inflammation is or what is causing it. Body weight, poor sleep,
        menopausal hormone therapy and biological sex can also affect it, as can some supplements and
        anti-inflammatory medicines.""",
        _lab("c-reactive-protein-crp-test", "C-Reactive Protein (CRP) Test"),
    ),
    "esr": _entry(
        """The erythrocyte sedimentation rate measures how quickly your red blood cells settle
        to the bottom of a tube of blood. Red cells settle faster when certain proteins
        linked to inflammation are present, so the test is a general, non-specific indicator
        of inflammation in the body.""",
        """ESR varies with age and sex and is affected by pregnancy, the menstrual cycle, body
        weight, regular alcohol intake and exercise. Some medicines and supplements can also
        change it, and it does not show where inflammation is or what is causing it.""",
        _lab("erythrocyte-sedimentation-rate-esr", "Erythrocyte Sedimentation Rate (ESR)"),
    ),
    "ck": _entry(
        """Creatine kinase is an enzyme that helps muscles restore their energy supply. Most
        of it is found in the skeletal muscles used for movement, with smaller amounts in
        the heart and brain. A small amount is usually present in the blood, and more is
        released when muscle is stressed.""",
        """CK varies with age, sex, ancestry, the amount of muscle a person carries and how
        physically active they are. Intense exercise can raise it, and alcohol and some
        medicines can affect it, so people are sometimes asked to avoid hard training for a
        few days before the sample.""",
        _lab("creatine-kinase-test", "Creatine Kinase Test"),
    ),
    "ldh": _entry(
        """Lactate dehydrogenase is an enzyme that helps cells make energy. It is found in
        almost all the body's tissues, with larger amounts in the muscles, liver, kidneys and
        red blood cells, so it is a general marker rather than one tied to a single
        organ.""",
        """LDH can be raised by intense exercise and by some medicines, including aspirin. The
        measured value can also read high if red blood cells broke open while the sample was
        being collected or handled.""",
        _lab("lactate-dehydrogenase-ldh-test", "Lactate Dehydrogenase (LDH) Test"),
    ),
    "amylase": _entry(
        """Amylase is an enzyme that helps digest carbohydrates. Most of the amylase in the
        body is made by the pancreas and the salivary glands, and a small amount is usually
        present in blood and urine. This test measures that amount.""",
        """Alcohol can affect the result, so people are usually asked to avoid it for a day
        before the sample, and a short fast may be requested. Prescription and
        over-the-counter medicines can also affect it, as can the health of the pancreas and
        kidneys.""",
        _lab("amylase-test", "Amylase Test"),
    ),
    "lipase": _entry(
        """Lipase is a digestive enzyme that helps the body break down fats. Most of it is
        made in the pancreas, an organ behind the lower part of the stomach, with smaller
        amounts made in the salivary glands and stomach. A small amount is usually present in
        the blood.""",
        """Many medicines can affect lipase, including codeine, diuretics, some cholesterol
        medicines and oral contraceptives. A fast of several hours may be requested before
        the sample, and the health of the pancreas and kidneys also influences the
        result.""",
        _lab("lipase-tests", "Lipase Tests"),
    ),
    # Heart and circulation markers
    "nt_probnp": _entry(
        """NT-proBNP is a protein the heart produces as part of making the hormone BNP, brain
        natriuretic peptide. The heart makes more of both when it has to work harder. BNP
        helps widen blood vessels and helps the kidneys remove water and salt. This test
        measures NT-proBNP; BNP is a separate test.""",
        """Results are read in relation to age and sex. Kidney function affects them, as do
        some heart, lung and blood vessel conditions, and in people with obesity levels can
        read lower than they otherwise would. No special preparation is needed.""",
        _lab(
            "natriuretic-peptide-tests-bnp-nt-probnp",
            "Natriuretic Peptide Tests (BNP, NT-proBNP)",
        ),
    ),
    "homocysteine": _entry(
        """Homocysteine is an amino acid, one of the building blocks the body uses to make
        proteins. The body usually breaks it down into other substances it needs, and B
        vitamins, including vitamin B12 and folate, help with that breakdown. This test
        measures the amount of homocysteine in your blood.""",
        """Levels can be influenced by the B vitamins in the diet, by supplements that contain
        them and by some medicines. They tend to rise with age, are usually higher in men than
        in women, and smoking can affect them. A fast may be requested before the sample.""",
        _lab("homocysteine-test", "Homocysteine Test"),
    ),
    # Coagulation
    "coagulation_panel": _entry(
        """A coagulation panel is a group of tests that show how well your blood is clotting.
        Clotting depends on platelets and on a series of proteins called coagulation factors,
        such as fibrinogen and prothrombin, working together. The panel typically includes
        the prothrombin time, often reported as an INR, and the aPTT.""",
        """The results are affected by anticoagulant medicines, which are designed to slow
        clotting, and by the health of the liver and the supply of vitamin K, which are both
        needed to make clotting factors.""",
        _ptex("Coagulation+profile+%28blood+clotting%29", "Coagulation profile (blood clotting)"),
        _PANEL,
    ),
    "pt": _entry(
        """The prothrombin time measures how many seconds a sample of your blood takes to form
        a clot. Prothrombin is one of several clotting factors, proteins made by the liver
        that work together to form a clot when a blood vessel is injured.""",
        """The result is lengthened by anticoagulant medicines such as warfarin and can be
        affected by other medicines and supplements, by the supply of vitamin K, which helps
        with clotting, and by the health of the liver. Timings also vary between laboratories
        and methods, which is why an INR is often reported alongside.""",
        _PT_INR,
    ),
    "inr": _entry(
        """The INR, international normalised ratio, is a calculation based on the prothrombin
        time, the number of seconds a blood sample takes to clot. Because prothrombin times
        vary between laboratories and test methods, the ratio was introduced so that results
        can be compared wherever the test is run.""",
        """The INR is most often used for people taking the anticoagulant warfarin, and it
        moves with that medicine, with other medicines and supplements, with vitamin K and
        with liver health. For someone taking warfarin, the treating clinician reads the
        result alongside that person's medical history and other test results.""",
        _PT_INR,
    ),
    "aptt": _entry(
        """The aPTT, activated partial thromboplastin time, measures how many seconds a sample
        of your blood takes to clot. It looks at a different group of clotting factors from
        the prothrombin time, and the two are often requested together. Clotting factors are
        proteins, most of them made by the liver.""",
        """The result is lengthened by the anticoagulant heparin and can be affected by the
        health of the liver, the supply of vitamin K, inherited differences in clotting
        factors and some autoimmune conditions. No special preparation is needed.""",
        _lab("partial-thromboplastin-time-ptt-test", "Partial Thromboplastin Time (PTT) Test"),
    ),
    "fibrinogen": _entry(
        """Fibrinogen is a protein made by the liver. It helps stop bleeding by helping blood
        clots to form. This test measures how much fibrinogen is in your blood and is
        usually requested together with other clotting tests, such as the prothrombin time
        and the aPTT.""",
        """Fibrinogen can change with infection and inflammation, with bleeding, with the
        health of the liver and when the body is using clotting proteins up faster than
        usual. It is read together with the other clotting results on the report.""",
        _ency("003650", "Fibrinogen blood test"),
    ),
    "d_dimer": _entry(
        """D-dimer is a small protein fragment made when a blood clot dissolves in the body.
        It is not usually found in the blood in more than small amounts unless the body is
        forming and breaking down clots, so this test looks for evidence of that
        process.""",
        """D-dimer can be raised for reasons other than a clotting problem, including
        pregnancy, recent surgery, older age and being unable to move about, as well as some
        long-term conditions. Anticoagulant medicines can lower it. No special preparation is
        needed.""",
        _lab("d-dimer-test", "D-Dimer Test"),
    ),
    # Urine studies
    "urinalysis": _entry(
        """Urinalysis is a set of checks on a sample of your urine: its appearance, such as
        colour and clarity; a chemical strip test for substances such as glucose, protein and
        blood; and an examination under a microscope for cells and other particles.""",
        """Appearance and strip results can be affected by some medicines and supplements,
        several of which change the colour of urine, and by how concentrated the urine
        is.""",
        _ency("003579", "Urinalysis"),
        _REPORTED,
    ),
    "urine_culture": _entry(
        """A urine culture checks whether bacteria or yeast grow from a sample of your urine.
        A small amount of urine is placed on a culture medium in the laboratory; if organisms
        grow, they are identified and tested to see which antibiotics act against them. The
        sample is also examined for white blood cells.""",
        """The result depends heavily on how the sample was collected. A mid-stream sample is
        requested because urine that touches the surrounding skin easily picks up organisms
        that were never in the bladder.""",
        _ptex("MCS+Urine+%28Urine+culture%29", "MCS Urine (Urine culture)"),
        _REPORTED,
    ),
    "urine_albumin": _entry(
        """This test measures albumin, a blood protein, in a sample of your urine. The filters
        in the kidneys usually keep albumin in the blood while letting waste and extra water
        pass into urine, so the amount that appears in urine is used as an indicator of how
        those filters are working.""",
        """Albumin in urine can rise temporarily after intense exercise and with fever,
        inflammation, urinary tract infection and some medicines. For that reason a single
        result is usually read together with earlier or later results by the clinician who
        ordered it.""",
        _URINE_ALBUMIN,
    ),
    "urine_acr": _entry(
        """The albumin-to-creatinine ratio compares the amount of albumin, a blood protein,
        in a sample of your urine with the amount of creatinine, a waste product the body
        passes at a steady rate. Using a ratio shows whether albumin is being lost at an
        increased rate.""",
        """The ratio can rise temporarily after intense exercise and with fever, inflammation,
        urinary tract infection and some medicines, and eating meat beforehand can affect the
        creatinine part. For that reason a single result is usually read together with
        earlier or later results by the clinician who ordered it.""",
        _URINE_ALBUMIN,
    ),
    "urine_colour": _entry(
        """Urine colour is noted when a urine sample is first looked at with the naked eye,
        as part of a urinalysis. Urine usually ranges from almost colourless to dark yellow,
        and the laboratory records the colour in words rather than as a number.""",
        """Some foods, such as beetroot and blackberries, can turn urine red, and a number of
        medicines and supplements, including riboflavin and iron supplements, can change its
        colour.""",
        _URINALYSIS,
        _REPORTED,
    ),
    "urine_appearance": _entry(
        """Urine appearance, or clarity, describes whether a urine sample looks clear or
        cloudy to the naked eye. It is part of the visual check made in a urinalysis,
        alongside colour, before the chemical strip test and the microscope examination of
        the same sample.""",
        """It is a general description; the strip test and the microscope examination give
        more detail about what the urine contains. A mid-stream sample is requested to reduce
        contamination from the skin.""",
        _URINE_DIPSTICK,
        _REPORTED,
    ),
    "urine_ph": _entry(
        """Urine pH describes how acidic or alkaline your urine is. It is one of the squares on
        the plastic strip, or dipstick, used in a urinalysis; each square changes colour
        depending on what is in the urine, which gives a quick result without sending the
        sample away.""",
        """Certain foods and medicines can affect dipstick results, so the person may be asked
        about them, and the first sample of the morning is more concentrated than later ones.
        The result is read together with the rest of the urinalysis.""",
        _URINE_DIPSTICK,
    ),
    "urine_specific_gravity": _entry(
        """Urine specific gravity describes how concentrated your urine is. It helps show the
        body's water balance and is usually part of a routine urinalysis, where it is often
        read from a colour-changing pad on a dipstick.""",
        """How much a person has drunk affects it, as can some medicines and dye given into a
        vein for a scan. A dipstick gives only a rough figure; urine osmolality is a more
        precise measure of how concentrated urine is.""",
        _ency("003587", "Urine specific gravity test"),
    ),
    "urine_protein": _entry(
        """This test checks for protein in a sample of your urine, usually with a dipstick as
        part of a urinalysis. The kidneys filter waste from the blood into urine while keeping
        most protein in the blood, so the amount of protein in urine relates to how the kidney
        filters are working.""",
        """Protein in urine can be higher for a short time after strenuous exercise and with
        dehydration, diet, stress and pregnancy, so a single result is often compared with
        later ones.""",
        _lab("protein-in-urine", "Protein in Urine"),
        _REPORTED,
    ),
    "urine_glucose": _entry(
        """This test checks for glucose, a type of sugar, in a sample of your urine, usually
        as part of a urinalysis. The kidneys normally keep glucose in the body, so urine
        usually contains very little. It is a different test from blood glucose, and the two
        are read separately.""",
        """A urine result does not always follow the blood level, and some glucose in urine
        is common during pregnancy. Glucose can appear in urine when the blood level is high.
        Certain medicines, vitamin C and a large meal can affect the result.""",
        _lab("glucose-in-urine-test", "Glucose in Urine Test"),
        _REPORTED,
    ),
    "urine_blood": _entry(
        """This test checks a sample of your urine for blood, usually with a dipstick as part
        of a routine urinalysis. Blood in urine is not always visible to the naked eye. It is
        reported separately from the count of red blood cells seen under the microscope.""",
        """Many things can lead to blood in urine, including some medicines, intense exercise,
        sexual activity and menstruation, as well as infections, stones and conditions of the
        kidneys, bladder or prostate; a result on its own does not show which. The result is read together with the rest of the
        urinalysis from the same sample.""",
        _lab("blood-in-urine", "Blood in Urine"),
        _REPORTED,
    ),
    "urine_ketones": _entry(
        """Ketones are acidic substances the body makes when it breaks down fat for energy
        because its cells cannot get enough glucose. This test checks for ketones in a sample
        of your urine, usually with a dipstick as part of a urinalysis.""",
        """Ketones in urine can rise with a diet very low in carbohydrate, long periods of
        intense exercise, prolonged vomiting or diarrhoea, pregnancy and diabetes, among other
        things; a result on its own does not show which. What is usual also varies with diet
        and activity level.""",
        _lab("ketones-in-urine", "Ketones in Urine"),
        _REPORTED,
    ),
    "urine_bilirubin": _entry(
        """Bilirubin is a yellowish substance made when old red blood cells are broken down;
        the liver processes it into bile. This test checks for bilirubin in a sample of your
        urine, usually with a dipstick as part of a urinalysis. It is a different test from
        blood bilirubin.""",
        """Urine bilirubin relates to the health of the liver and of the bile ducts, the small
        tubes that carry bile out of the liver. It is one of several measures of liver health
        and is read together with blood tests such as a liver panel.""",
        _lab("bilirubin-in-urine", "Bilirubin in Urine"),
        _REPORTED,
    ),
    "urine_urobilinogen": _entry(
        """Urobilinogen is made by bacteria in the intestines from the bilirubin in bile. Some
        of it leaves the body in stool and some returns through the blood to the liver, and
        urine usually contains a small amount. This test checks the amount in a sample of your
        urine.""",
        """The amount relates to how quickly red blood cells are being broken down and to the
        health of the liver, gallbladder and bile ducts. Certain medicines and supplements can
        affect the result.""",
        _lab("urobilinogen-in-urine", "Urobilinogen in Urine"),
        _REPORTED,
    ),
    "urine_nitrite": _entry(
        """This dipstick test checks a sample of your urine for nitrites. Many of the bacteria
        that can infect the urinary tract change nitrates, a chemical usually present in
        urine, into nitrites, so the test looks for signs of that change.""",
        """Some types of bacteria do not change nitrates into nitrites, so the result is read
        together with the other parts of the urinalysis, especially the tests for white blood
        cells, and sometimes with a urine culture.""",
        _lab("nitrites-in-urine", "Nitrites in Urine"),
        _REPORTED,
    ),
    "urine_leucocyte_esterase": _entry(
        """This dipstick test looks for leucocyte esterase, a substance that suggests white
        blood cells are present in a sample of your urine. On some reports the dipstick row is
        labelled simply "leucocytes", which is different from the white cell count made under
        the microscope.""",
        """Vaginal secretions, such as blood or heavy mucus, can make the pad react, while a
        high level of protein or vitamin C in the urine can stop it reacting. A reacting pad is
        usually followed by a microscope examination of the urine.""",
        _ency("003584", "Leukocyte esterase urine test"),
        _REPORTED,
    ),
    "urine_leucocytes": _entry(
        """This is a count of white blood cells, also called leucocytes or pus cells, seen in
        a sample of your urine. It is made under a microscope or with an automated urine
        analyser, as part of the microscopy section of a urinalysis.""",
        """The result depends on how the sample was collected; a mid-stream sample is requested
        to reduce contamination from the skin. It is read together with the dipstick tests and,
        where one was requested, a urine culture.""",
        _URINE_DIPSTICK,
        _REPORTED,
    ),
    "urine_erythrocytes": _entry(
        """This is a count of red blood cells, also called erythrocytes, seen when a sample of
        your urine is examined under a microscope as part of a urinalysis. It is reported
        separately from the dipstick test for blood.""",
        """A clean-catch sample is needed so that germs from the genital area do not get into
        it. Laboratories use different measurements, and the count is read together with the
        dipstick result for blood.""",
        _ency("003582", "RBC urine test"),
        _REPORTED,
    ),
    "urine_epithelial_cells": _entry(
        """Epithelial cells line the surfaces of the body, including the urinary tract. This
        part of a urinalysis records how many of them are seen in a sample of your urine under
        a microscope, often in words such as few, moderate or many rather than as a number.""",
        """There are three types: transitional, kidney tubular and squamous cells. Squamous
        cells may mean that the sample picked up cells from outside the urinary tract while it
        was being collected, which careful clean-catch collection helps to avoid.""",
        _lab("epithelial-cells-in-urine", "Epithelial Cells in Urine"),
        _REPORTED,
    ),
    "urine_yeast": _entry(
        """This part of the microscope examination in a urinalysis records whether yeast cells
        are seen in a sample of your urine, and roughly how many. The examination may be made
        by eye under a microscope or with an automated urine analyser.""",
        """Yeasts and bacteria seen in urine are read in the light of any symptoms, and how the
        sample was collected matters: a mid-stream sample is requested to reduce contamination
        from the skin.""",
        _URINE_DIPSTICK,
        _REPORTED,
    ),
    "urine_bacteria": _entry(
        """This part of the microscope examination in a urinalysis records whether bacteria
        are seen in a sample of your urine, and roughly how many. It is separate from a urine
        culture, in which any bacteria are grown and identified in the laboratory.""",
        """Bacteria from the skin can get into a sample during collection, which is why a
        mid-stream sample is requested. Bacteria seen under the microscope are read together
        with any symptoms and the other urinalysis results.""",
        _URINE_DIPSTICK,
        _REPORTED,
    ),
    "urine_crystals": _entry(
        """Crystals can form in urine from minerals and other substances it carries. This part
        of the microscope examination in a urinalysis records whether crystals are seen in a
        sample of your urine, how many, and, where possible, what they are made of.""",
        """Diet, especially a lot of animal protein, not drinking enough fluids and some
        medicines, including calcium-based antacids, some antibiotics and diuretics, can lead
        to more crystals in urine.""",
        _lab("crystals-in-urine", "Crystals in Urine"),
        _REPORTED,
    ),
    "urine_casts": _entry(
        """Casts are tiny tube-shaped particles, made mainly of protein, that can be seen in
        urine under a microscope. This part of the microscope examination in a urinalysis
        records whether casts are seen in a sample of your urine and, where possible, which
        type.""",
        """The result is read together with the rest of the urinalysis from the same sample,
        including the dipstick test for protein and the counts of red and white blood
        cells.""",
        _URINE_DIPSTICK,
        _REPORTED,
    ),
    # Microbiology and serology
    "hiv": _entry(
        """An HIV screening test checks a sample, usually blood, for signs of infection with
        the human immunodeficiency virus. The most commonly used tests look for antibodies,
        proteins the immune system makes in response to the virus, together with an antigen,
        a part of the virus itself.""",
        """Antibodies take time to develop, so how long ago a possible exposure happened
        affects what the test can detect. A reactive screening result is routinely checked
        with a follow-up test.""",
        _lab("hiv-screening-test", "HIV Screening Test"),
        _REPORTED,
    ),
    "hepatitis_b": _entry(
        """This test looks for the hepatitis B surface antigen, a marker on the surface of the
        hepatitis B virus that can be detected in blood. Hepatitis B is a virus that infects
        the liver. The test is one of a set of hepatitis B markers that are read together.""",
        """The level of this marker changes over the weeks and months after an infection, so
        timing matters. No preparation is needed, and the result is read alongside the other
        hepatitis B markers on the report.""",
        _HEPATITIS_B,
        _REPORTED,
    ),
    "hepatitis_b_antibody": _entry(
        """This test looks for antibodies to the hepatitis B surface antigen. These are
        proteins the immune system makes that target a marker on the surface of the hepatitis
        B virus, a virus that infects the liver. The test is one of a set of hepatitis B
        markers that are read together.""",
        """These antibodies can be present after vaccination or after the body has cleared a
        past infection. No preparation is needed, and the result is read alongside the other
        hepatitis B markers on the report.""",
        _HEPATITIS_B,
        _REPORTED,
    ),
    "hepatitis_b_core_antibody": _entry(
        """This test looks for antibodies to the core of the hepatitis B virus, a virus that
        infects the liver. The total core antibody test detects both the early and the later
        types of these antibodies, which the immune system makes in response to the virus
        itself.""",
        """Once present, these antibodies usually remain detectable for life, so the result is
        read together with the other hepatitis B markers on the report rather than on its own.
        A separate test looks only for the early, IgM, type.""",
        _HEPATITIS_B_MARKERS,
        _REPORTED,
    ),
    "hepatitis_b_e_antigen": _entry(
        """This test looks for the hepatitis B e antigen, a protein released into the blood
        while the hepatitis B virus is actively multiplying. Hepatitis B is a virus that
        infects the liver. The test is one of a set of hepatitis B markers that are read
        together.""",
        """Some strains of the virus do not produce this antigen, so the result is read
        alongside the other hepatitis B markers on the report and, sometimes, a test for the
        genetic material of the virus.""",
        _HEPATITIS_B_MARKERS,
        _REPORTED,
    ),
    "hepatitis_b_e_antibody": _entry(
        """This test looks for antibodies to the hepatitis B e antigen, a protein the
        hepatitis B virus releases while it is actively multiplying. These antibodies tend to
        appear as the e antigen disappears. Hepatitis B is a virus that infects the liver.""",
        """The result is read together with the e antigen and the other hepatitis B markers on
        the report rather than on its own, because its meaning depends on how the results
        combine.""",
        _HEPATITIS_B_MARKERS,
        _REPORTED,
    ),
    "hepatitis_c": _entry(
        """This test looks for antibodies to the hepatitis C virus, a virus that infects the
        liver. Antibodies are proteins the immune system makes to fight an infection. It is
        usually the first of the hepatitis C tests to be done.""",
        """Antibodies may take some months to develop after infection and then stay in the
        blood for life, including after treatment, so a reactive result is followed by
        further tests, including one for the genetic material of the virus.""",
        _ptex("Hepatitis+C", "Hepatitis C"),
        _REPORTED,
    ),
    "syphilis": _entry(
        """Syphilis serology looks for antibodies in your blood, proteins the immune system
        makes in response to the bacterium that causes syphilis, a sexually transmitted
        infection. Testing is usually done in two steps: a screening test, followed by a
        second, different test to confirm the first.""",
        """Antibodies can take a couple of weeks to develop, so the time since a possible
        exposure affects what the test can detect, and a repeat test is sometimes requested.
        No special preparation is needed for the blood sample.""",
        _lab("syphilis-tests", "Syphilis Tests"),
        _REPORTED,
    ),
    "blood_culture": _entry(
        """A blood culture checks whether bacteria or other germs, such as a fungus, grow from
        a sample of your blood. The blood is placed in a culture in the laboratory and watched
        to see whether anything grows; if it does, the organism is identified.""",
        """The skin is cleaned carefully before the sample is taken, because organisms from
        the skin can get into the sample and grow in the culture even though they were never
        in the bloodstream.""",
        _ency("003744", "Blood culture"),
        _REPORTED,
    ),
    "stool_culture": _entry(
        """A stool culture is a laboratory test that looks for organisms in a sample of your
        stool that can cause symptoms and illness in the digestive tract. The sample is
        collected at home or in a clinic in a clean container supplied for the purpose and
        sent to the laboratory.""",
        """The result depends on a properly collected sample, so the instructions supplied
        with the container matter, and more than one container may be provided. Newer
        molecular stool tests are increasingly used in place of traditional cultures.""",
        _ency("003758", "Fecal culture"),
        _REPORTED,
    ),
    # Coeliac serology
    "ttg_iga": _entry(
        """This test looks for IgA antibodies against tissue transglutaminase, an enzyme that
        is a normal part of digestion. In coeliac disease the immune system reacts to gluten,
        a protein in wheat and some other cereals, and can make these antibodies. It is one
        of the two blood tests usually used together.""",
        """The test relies on gluten being in the diet in the weeks before the sample; any
        change to diet before testing is a matter for the clinician. Some people naturally make little IgA, which can
        make an IgA test read falsely low, so an IgG-based test is often requested with it.""",
        _COELIAC,
        _REPORTED,
    ),
    "dgp_igg": _entry(
        """This test looks for IgG antibodies against deamidated gliadin peptides. Gliadin is a
        protein in wheat and other cereals, and the deamidated form is used in the newer
        version of the gliadin antibody test. In coeliac disease the immune system reacts to
        gluten and can make antibodies like these.""",
        """Because it measures IgG antibodies, the test can still be read in people who make
        little IgA, and it is often requested together with an IgA test. Like other coeliac
        antibody tests, it relies on gluten being in the diet beforehand.""",
        _COELIAC,
        _REPORTED,
    ),
}


def explanation(exam_key: str) -> dict | None:
    """Return a copy of the curated entry for an exam key, or None when there is none."""
    entry = EXPLANATIONS.get(exam_key)
    if entry is None:
        return None
    return {**entry, "source": dict(entry["source"])}
