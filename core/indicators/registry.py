"""
Registries for the indicator store: pathogens (and syndromes), indicators, and sources.

These are the vocabulary every dataset is mapped onto, and the facts a view or a search model needs
to use a series without per-source code: what is measured, in which unit, how change is expressed,
which values are valid, how it should be drawn, and what people call it. Ids are stable and typed;
renaming one is a migration, never an edit.

Pathogen ids are dotted paths (``flu.a.h3n2``): a prefix is an ancestor, so "influenza" includes
every subtype without a join. Syndromes (ILI, ARI, SARI) live in the same tree under ``resp``
because a series measures one thing among them, the way it measures one pathogen.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# Measures: what kind of quantity a value is. Views and statistics branch on this, not on ids.
MEASURES = ("count", "rate", "proportion", "share", "index", "ratio", "level", "duration")
# How change between two values is expressed: percentage points, percent, absolute, or not at all.
CHANGES = ("pp", "pct", "abs", "none")
VIEWS = ("line", "band", "stacked", "level")
SOURCE_KINDS = ("surveillance", "estimate", "hub_truth", "documents")
REDISTRIBUTION = ("open", "attribution", "noncommercial", "restricted", "unknown")
# https://www.who.int/about/policies/publishing/data-policy/terms-and-conditions (FluNet, FluID, measles, GHO, dengue)
_WHO_DATA_TERMS = ("WHO terms for data compilations: free use for public health purposes, not for sale or commercial promotion; "
                   "credit WHO, the dataset and the reporting countries")

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]*(\.[a-z0-9][a-z0-9_\-]*)*$")


@dataclass(frozen=True)
class Pathogen:
    id: str
    label: str
    kind: str = "pathogen"  # pathogen | syndrome
    aliases: Tuple[str, ...] = ()
    description: str = ""

    @property
    def parent(self) -> Optional[str]:
        return self.id.rsplit(".", 1)[0] if "." in self.id else None

    def ancestors(self) -> Tuple[str, ...]:
        """Self first, then each ancestor up to the root."""
        parts = self.id.split(".")
        return tuple(".".join(parts[:i]) for i in range(len(parts), 0, -1))


@dataclass(frozen=True)
class Indicator:
    id: str
    label: str
    measure: str
    unit: str
    change: str
    valid_range: Tuple[Optional[float], Optional[float]] = (None, None)
    # Below this denominator a ratio is flagged small_n (not dropped): positivity from 3 tests is noise.
    min_den: Optional[float] = None
    cumulative: bool = False
    estimate: bool = False  # modelled (Rt, clade frequencies) rather than counted
    polarity: int = 1  # +1: higher is worse; -1: higher is better; 0: neither
    view: str = "line"
    zero_based: bool = True  # y axis starts at 0
    ref_line: Optional[float] = None
    categories: Tuple[str, ...] = ()  # ordered, for measure == "level"
    per_100k: bool = False  # a count that can be normalised by population
    comparable: bool = True  # values from different places can share an axis as-is
    trend_eps: float = 0.0  # |change| at or below this is "flat" (in the change unit)
    aliases: Tuple[str, ...] = ()
    description: str = ""


@dataclass(frozen=True)
class Source:
    id: str
    label: str
    publisher: str
    url: str
    kind: str = "surveillance"
    license: str = "unverified"
    redistribution: str = "unknown"
    cadence_days: Optional[int] = 7
    geography: str = ""
    aliases: Tuple[str, ...] = ()
    description: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)


PATHOGENS: Tuple[Pathogen, ...] = (
    Pathogen("flu", "Influenza", aliases=("influenza", "flu", "grippe"),
             description="Seasonal and zoonotic influenza viruses, all types."),
    Pathogen("flu.a", "Influenza A", aliases=("influenza a", "flu a", "inf a"),
             description="Influenza A viruses, all subtypes."),
    Pathogen("flu.a.h1n1pdm09", "Influenza A(H1N1)pdm09", aliases=("h1n1", "h1n1pdm09", "a(h1n1)pdm09", "a h1n1", "swine flu"),
             description="The H1N1 lineage that emerged in the 2009 pandemic and now circulates seasonally."),
    Pathogen("flu.a.h3n2", "Influenza A(H3N2)", aliases=("h3n2", "a(h3n2)", "a h3n2"),
             description="Seasonal influenza A H3N2 viruses."),
    Pathogen("flu.a.h5", "Avian influenza A(H5)", aliases=("h5", "h5n1", "h5n5", "bird flu", "avian flu", "avian influenza"),
             description="Highly pathogenic avian influenza A(H5) viruses, including clade 2.3.4.4b H5N1."),
    Pathogen("flu.a.unsubtyped", "Influenza A (not subtyped)", aliases=("a not subtyped", "a unsubtyped"),
             description="Influenza A detections reported without a subtype."),
    Pathogen("flu.b", "Influenza B", aliases=("influenza b", "flu b", "inf b"),
             description="Influenza B viruses, all lineages."),
    Pathogen("flu.b.victoria", "Influenza B/Victoria", aliases=("b victoria", "b/victoria", "bvic"),
             description="Influenza B Victoria lineage."),
    Pathogen("flu.b.yamagata", "Influenza B/Yamagata", aliases=("b yamagata", "b/yamagata", "byam"),
             description="Influenza B Yamagata lineage (not detected since 2020)."),
    Pathogen("covid19", "COVID-19", aliases=("covid", "covid-19", "covid 19", "sars-cov-2", "sars cov 2", "coronavirus"),
             description="SARS-CoV-2 infection and COVID-19 disease."),
    Pathogen("rsv", "RSV", aliases=("rsv", "respiratory syncytial virus"),
             description="Respiratory syncytial virus."),
    Pathogen("resp", "Respiratory illness (all causes)", kind="syndrome", aliases=("respiratory illness", "respiratory", "respiratory viruses"),
             description="Respiratory illness of any cause, counted by symptoms rather than by a test."),
    Pathogen("resp.covid_flu_rsv", "COVID-19, flu and RSV combined", aliases=("covid flu and rsv", "covid flu rsv", "respiratory viruses combined",
                                                                           "combined respiratory viruses"),
             description="Laboratory-confirmed COVID-19, influenza or RSV, counted together (RESP-NET's combined rate)."),
    Pathogen("resp.pneumonia", "Pneumonia", kind="syndrome", aliases=("pneumonia",),
             description="Pneumonia of any cause, as recorded on death certificates or in hospital records."),
    Pathogen("resp.pic", "Pneumonia, influenza or COVID-19", kind="syndrome", aliases=("pic", "pneumonia influenza or covid",
                                                                                       "pneumonia influenza covid"),
             description="Deaths with pneumonia, influenza or COVID-19 on the certificate, counted once (NCHS's PIC)."),
    Pathogen("resp.ari", "Acute respiratory infection (ARI)", kind="syndrome",
             aliases=("ari", "acute respiratory infection", "acute respiratory illness"),
             description="Acute respiratory infection by syndromic case definition; includes all respiratory pathogens."),
    Pathogen("resp.ili", "Influenza-like illness (ILI)", kind="syndrome", aliases=("ili", "influenza-like illness", "influenza like illness",
                                                                                     "flu-like illness", "flu like illness", "syndrome grippal"),
             description="Fever with cough or sore throat; a syndromic proxy for influenza activity."),
    Pathogen("resp.sari", "Severe acute respiratory infection (SARI)", kind="syndrome", aliases=("sari", "severe acute respiratory infection"),
             description="Hospitalised acute respiratory infection by the WHO SARI case definition."),
    Pathogen("ebola", "Ebola disease", aliases=("ebola", "evd", "ebola virus disease", "ebola disease"),
             description="Disease caused by orthoebolaviruses."),
    Pathogen("ebola.bdbv", "Bundibugyo virus disease", aliases=("bdbv", "bundibugyo", "bundibugyo virus", "bvd"),
             description="Ebola disease caused by Bundibugyo virus."),
    Pathogen("dengue", "Dengue", aliases=("dengue", "dengue fever", "denv"),
             description="Dengue virus infection, all serotypes."),    Pathogen("flu.a.novel", "Novel influenza A", aliases=("novel influenza", "novel flu", "variant influenza", "zoonotic influenza"),
             description="Human infection with an influenza A virus that does not circulate in people (avian or swine origin)."),
    Pathogen("sars", "SARS", aliases=("sars", "sars-cov-1", "severe acute respiratory syndrome"),
             description="Severe acute respiratory syndrome caused by SARS-CoV (2003)."),
    Pathogen("measles", "Measles", aliases=("measles", "rubeola", "masern", "sarampion", "rougeole"),
             description="Measles virus infection."),
    Pathogen("rubella", "Rubella", aliases=("rubella", "german measles", "röteln"),
             description="Rubella virus infection, including congenital rubella syndrome."),
    Pathogen("mumps", "Mumps", aliases=("mumps", "parotitis"),
             description="Mumps virus infection."),
    Pathogen("pertussis", "Pertussis", aliases=("pertussis", "whooping cough", "keuchhusten", "bordetella pertussis"),
             description="Whooping cough, caused by Bordetella pertussis."),
    Pathogen("varicella", "Varicella", aliases=("varicella", "chickenpox", "chicken pox"),
             description="Chickenpox, caused by varicella-zoster virus."),
    Pathogen("tetanus", "Tetanus", aliases=("tetanus", "lockjaw"),
             description="Tetanus, caused by Clostridium tetani toxin."),
    Pathogen("polio", "Poliomyelitis", aliases=("polio", "poliomyelitis", "poliovirus"),
             description="Poliovirus infection, paralytic or not."),
    Pathogen("smallpox", "Smallpox", aliases=("smallpox", "variola"),
             description="Smallpox (variola virus)."),
    Pathogen("haemophilus", "Haemophilus influenzae disease", aliases=("haemophilus influenzae", "h. influenzae", "hib", "haemophilus"),
             description="Invasive disease caused by Haemophilus influenzae, all serotypes."),
    Pathogen("pneumococcus", "Invasive pneumococcal disease", aliases=("pneumococcal disease", "invasive pneumococcal disease", "ipd", "streptococcus pneumoniae", "pneumococcus"),
             description="Invasive disease caused by Streptococcus pneumoniae."),
    Pathogen("meningococcus", "Meningococcal disease", aliases=("meningococcal disease", "meningococcus", "neisseria meningitidis", "meningococcal meningitis"),
             description="Invasive disease caused by Neisseria meningitidis, all serogroups."),
    Pathogen("hepatitis", "Viral hepatitis", aliases=("hepatitis", "viral hepatitis"),
             description="Hepatitis caused by hepatitis viruses."),
    Pathogen("hepatitis.a", "Hepatitis A", aliases=("hepatitis a", "hep a", "hav"),
             description="Hepatitis A virus infection."),
    Pathogen("hepatitis.b", "Hepatitis B", aliases=("hepatitis b", "hep b", "hbv"),
             description="Hepatitis B virus infection, acute, chronic or perinatal."),
    Pathogen("hepatitis.c", "Hepatitis C", aliases=("hepatitis c", "hep c", "hcv"),
             description="Hepatitis C virus infection, acute, chronic or perinatal."),
    Pathogen("chikungunya", "Chikungunya", aliases=("chikungunya", "chikv"),
             description="Chikungunya virus disease."),
    Pathogen("zika", "Zika", aliases=("zika", "zika virus", "zikv"),
             description="Zika virus disease."),
    Pathogen("yellow_fever", "Yellow fever", aliases=("yellow fever", "yf"),
             description="Yellow fever virus disease."),
    Pathogen("oropouche", "Oropouche", aliases=("oropouche", "oropouche fever", "orov"),
             description="Oropouche virus disease."),
    Pathogen("west_nile", "West Nile virus disease", aliases=("west nile", "west nile virus", "wnv"),
             description="West Nile virus disease, neuroinvasive or not."),
    Pathogen("arbovirus", "Other arboviral diseases", aliases=("arboviral disease", "arbovirus", "mosquito-borne disease", "tick-borne disease"),
             description="Arboviral diseases not listed on their own (Powassan, equine encephalitis, La Crosse, Jamestown Canyon, St. Louis)."),
    Pathogen("arbovirus.powassan", "Powassan virus disease", aliases=("powassan", "powassan virus"),
             description="Powassan virus disease (tick-borne)."),
    Pathogen("arbovirus.eee", "Eastern equine encephalitis", aliases=("eastern equine encephalitis", "eee"),
             description="Eastern equine encephalitis virus disease."),
    Pathogen("arbovirus.wee", "Western equine encephalitis", aliases=("western equine encephalitis", "wee"),
             description="Western equine encephalitis virus disease."),
    Pathogen("arbovirus.la_crosse", "La Crosse virus disease", aliases=("la crosse", "la crosse encephalitis"),
             description="La Crosse virus disease."),
    Pathogen("arbovirus.jamestown_canyon", "Jamestown Canyon virus disease", aliases=("jamestown canyon",),
             description="Jamestown Canyon virus disease."),
    Pathogen("arbovirus.slev", "St. Louis encephalitis", aliases=("st. louis encephalitis", "st louis encephalitis", "slev"),
             description="St. Louis encephalitis virus disease."),
    Pathogen("malaria", "Malaria", aliases=("malaria", "plasmodium"),
             description="Malaria, all Plasmodium species."),
    Pathogen("babesiosis", "Babesiosis", aliases=("babesiosis", "babesia"),
             description="Babesia infection (tick-borne)."),
    Pathogen("ehrlichiosis", "Ehrlichiosis and anaplasmosis", aliases=("ehrlichiosis", "anaplasmosis", "ehrlichia", "anaplasma"),
             description="Tick-borne Ehrlichia and Anaplasma infections."),
    Pathogen("anthrax", "Anthrax", aliases=("anthrax", "bacillus anthracis"),
             description="Bacillus anthracis infection."),
    Pathogen("brucellosis", "Brucellosis", aliases=("brucellosis", "brucella"),
             description="Brucella infection."),
    Pathogen("plague", "Plague", aliases=("plague", "yersinia pestis"),
             description="Yersinia pestis infection."),
    Pathogen("tularemia", "Tularemia", aliases=("tularemia", "rabbit fever", "francisella"),
             description="Francisella tularensis infection."),
    Pathogen("q_fever", "Q fever", aliases=("q fever", "coxiella"),
             description="Coxiella burnetii infection, acute or chronic."),
    Pathogen("psittacosis", "Psittacosis", aliases=("psittacosis", "parrot fever"),
             description="Chlamydia psittaci infection."),
    Pathogen("leptospirosis", "Leptospirosis", aliases=("leptospirosis", "leptospira"),
             description="Leptospira infection."),
    Pathogen("hantavirus", "Hantavirus disease", aliases=("hantavirus", "hantavirus pulmonary syndrome", "hps"),
             description="Hantavirus infection, pulmonary syndrome or not."),
    Pathogen("rabies", "Rabies", aliases=("rabies",),
             description="Rabies virus infection, in people or animals."),
    Pathogen("melioidosis", "Melioidosis", aliases=("melioidosis", "burkholderia pseudomallei"),
             description="Burkholderia pseudomallei infection."),
    Pathogen("trichinellosis", "Trichinellosis", aliases=("trichinellosis", "trichinosis"),
             description="Trichinella infection."),
    Pathogen('legionellosis', 'Legionellosis', aliases=('legionellosis', 'legionnaires disease', 'legionella'),
             description="Legionella infection (Legionnaires' disease, Pontiac fever)."),
    Pathogen("coccidioidomycosis", "Coccidioidomycosis", aliases=("coccidioidomycosis", "valley fever", "cocci"),
             description="Coccidioides fungal infection (Valley fever)."),
    Pathogen('leprosy', 'Leprosy', aliases=('leprosy', "hansen's disease", 'hansens disease'),
             description="Mycobacterium leprae infection (Hansen's disease)."),
    Pathogen("tuberculosis", "Tuberculosis", aliases=("tuberculosis", "tb"),
             description="Mycobacterium tuberculosis disease."),
    Pathogen("mpox", "Mpox", aliases=("mpox", "monkeypox"),
             description="Mpox virus infection."),
    Pathogen("salmonella", "Salmonellosis", aliases=("salmonella", "salmonellosis"),
             description="Non-typhoidal Salmonella infection."),
    Pathogen("salmonella.typhi", "Typhoid fever", aliases=("typhoid", "typhoid fever", "salmonella typhi"),
             description="Salmonella Typhi infection."),
    Pathogen("salmonella.paratyphi", "Paratyphoid fever", aliases=("paratyphoid", "paratyphoid fever", "salmonella paratyphi"),
             description="Salmonella Paratyphi infection."),
    Pathogen("shigellosis", "Shigellosis", aliases=("shigellosis", "shigella"),
             description="Shigella infection."),
    Pathogen("campylobacteriosis", "Campylobacteriosis", aliases=("campylobacter", "campylobacteriosis"),
             description="Campylobacter infection."),
    Pathogen("stec", "Shiga toxin-producing E. coli", aliases=("stec", "e. coli", "e coli", "shiga toxin", "ehec"),
             description="Shiga toxin-producing Escherichia coli infection."),
    Pathogen("hus", "Hemolytic uremic syndrome", aliases=("hemolytic uremic syndrome", "hus"),
             description="Post-diarrheal hemolytic uremic syndrome."),
    Pathogen("cryptosporidiosis", "Cryptosporidiosis", aliases=("cryptosporidiosis", "cryptosporidium", "crypto"),
             description="Cryptosporidium infection."),
    Pathogen("cyclosporiasis", "Cyclosporiasis", aliases=("cyclosporiasis", "cyclospora"),
             description="Cyclospora infection."),
    Pathogen("giardiasis", "Giardiasis", aliases=("giardiasis", "giardia"),
             description="Giardia infection."),
    Pathogen("listeriosis", "Listeriosis", aliases=("listeriosis", "listeria"),
             description="Listeria monocytogenes infection."),
    Pathogen("vibriosis", "Vibriosis", aliases=("vibriosis", "vibrio"),
             description="Vibrio infection other than toxigenic cholera."),
    Pathogen("cholera", "Cholera", aliases=("cholera", "vibrio cholerae"),
             description="Toxigenic Vibrio cholerae O1 or O139 infection."),
    Pathogen("botulism", "Botulism", aliases=("botulism", "clostridium botulinum"),
             description="Botulism, foodborne, infant or wound."),
    Pathogen("cronobacter", "Cronobacter infection", aliases=("cronobacter",),
             description="Invasive Cronobacter infection in infants."),
    Pathogen("chlamydia", "Chlamydia", aliases=("chlamydia", "chlamydia trachomatis"),
             description="Chlamydia trachomatis infection."),
    Pathogen("gonorrhea", "Gonorrhea", aliases=("gonorrhea", "gonorrhoea", "neisseria gonorrhoeae"),
             description="Neisseria gonorrhoeae infection."),
    Pathogen("syphilis", "Syphilis", aliases=("syphilis", "treponema pallidum"),
             description="Treponema pallidum infection, primary and secondary or congenital."),
    Pathogen("chancroid", "Chancroid", aliases=("chancroid",),
             description="Haemophilus ducreyi infection."),
    Pathogen("candida_auris", "Candida auris", aliases=("candida auris", "c. auris", "c auris"),
             description="Candida auris, clinical cases or screening."),
    Pathogen("cpo", "Carbapenemase-producing organisms", aliases=("cpo", "carbapenemase", "carbapenem-resistant"),
             description="Carbapenemase-producing organisms, including carbapenem-resistant Enterobacterales."),
    Pathogen("staph_aureus", "Resistant Staphylococcus aureus", aliases=("staphylococcus aureus", "staph aureus", "visa", "vrsa"),
             description="Vancomycin-intermediate or -resistant Staphylococcus aureus."),
    Pathogen("strep_tss", "Streptococcal toxic shock syndrome", aliases=("streptococcal toxic shock", "strep tss", "stss"),
             description="Streptococcal toxic shock syndrome."),
    Pathogen("tss", "Toxic shock syndrome", aliases=("toxic shock syndrome", "tss"),
             description="Toxic shock syndrome other than streptococcal."),
    Pathogen("vhf", "Viral hemorrhagic fevers", aliases=("viral hemorrhagic fever", "vhf", "hemorrhagic fever"),
             description="Viral hemorrhagic fevers other than those listed on their own."),
    Pathogen("marburg", "Marburg virus disease", aliases=("marburg", "marburg virus", "mvd"),
             description="Marburg virus disease."),
    Pathogen("lassa", "Lassa fever", aliases=("lassa", "lassa fever"),
             description="Lassa virus disease."),
    Pathogen("cchf", "Crimean-Congo hemorrhagic fever", aliases=("cchf", "crimean-congo hemorrhagic fever", "crimean congo"),
             description="Crimean-Congo hemorrhagic fever virus disease."),
    Pathogen("rift_valley", "Rift Valley fever", aliases=("rift valley fever", "rvf"),
             description="Rift Valley fever virus disease."),
    Pathogen("diphtheria", "Diphtheria", aliases=("diphtheria", "corynebacterium diphtheriae"),
             description="Toxigenic Corynebacterium diphtheriae infection."),
    Pathogen("japanese_encephalitis", "Japanese encephalitis", aliases=("japanese encephalitis", "jev"),
             description="Japanese encephalitis virus disease."),
    Pathogen("yaws", "Yaws", aliases=("yaws", "treponema pertenue"),
             description="Treponema pallidum pertenue skin infection, targeted for eradication."),
    Pathogen("buruli_ulcer", "Buruli ulcer", aliases=("buruli ulcer", "mycobacterium ulcerans"),
             description="Mycobacterium ulcerans skin and soft-tissue disease."),
    Pathogen("trypanosomiasis", "Human African trypanosomiasis", aliases=("sleeping sickness", "trypanosomiasis", "hat"),
             description="Sleeping sickness, Trypanosoma brucei gambiense or rhodesiense."),
    Pathogen("leishmaniasis", "Leishmaniasis", aliases=("leishmaniasis", "kala-azar", "kala azar"),
             description="Leishmania infection, cutaneous or visceral."),
    Pathogen("hiv", "HIV", aliases=("hiv", "hiv/aids", "aids", "human immunodeficiency virus"),
             description="Human immunodeficiency virus infection."),
    Pathogen("rotavirus", "Rotavirus", aliases=("rotavirus",),
             description="Rotavirus gastroenteritis."),
    Pathogen("hpv", "Human papillomavirus", aliases=("hpv", "papillomavirus", "human papillomavirus"),
             description="Human papillomavirus infection."),
    Pathogen("adenovirus", "Adenovirus", aliases=("adenovirus", "adv"),
             description="Human adenovirus, respiratory and other infections."),
    Pathogen("entero_rhino", "Enterovirus/rhinovirus", aliases=("rhinovirus", "enterovirus", "ev/rv", "common cold"),
             description="Enteroviruses and rhinoviruses, tested together by most respiratory panels."),
    Pathogen("hcov", "Seasonal coronaviruses", aliases=("hcov", "seasonal coronavirus", "common cold coronavirus"),
             description="The four endemic human coronaviruses (229E, NL63, OC43, HKU1), not SARS-CoV-2."),
    Pathogen("hmpv", "Human metapneumovirus", aliases=("hmpv", "metapneumovirus", "human metapneumovirus"),
             description="Human metapneumovirus."),
    Pathogen("lyme", "Lyme disease", aliases=("lyme", "lyme disease", "borreliosis", "lyme borreliosis"),
             description="Borrelia burgdorferi infection, spread by ticks."),
    Pathogen("tbe", "Tick-borne encephalitis", aliases=("tbe", "tick-borne encephalitis", "tick borne encephalitis", "fsme"),
             description="Tick-borne encephalitis virus disease."),
    Pathogen("hepatitis.e", "Hepatitis E", aliases=("hepatitis e", "hep e", "hev"),
             description="Hepatitis E virus infection."),
    Pathogen("gastro", "Acute diarrhoea", kind="syndrome", aliases=("diarrhoea", "diarrhea", "acute diarrhoea", "gastroenteritis",
                                                                    "stomach bug"),
             description="Acute diarrhoea of any cause, counted by symptoms (for example by GP sentinel networks)."),
    Pathogen("all_causes", "All-cause", kind="syndrome", aliases=("all causes", "all-cause", "all cause", "total deaths", "mortality"),
             description="Every cause together, for example all deaths registered in a week."),
    Pathogen("hfmd", "Hand, foot and mouth disease", aliases=("hand foot and mouth disease", "hand, foot and mouth disease", "hfmd"),
             description="Enterovirus infection of young children with mouth sores and a rash on hands and feet."),
    Pathogen("adenovirus.pcf", "Pharyngoconjunctival fever", aliases=("pharyngoconjunctival fever", "pcf", "pool fever"),
             description="Adenoviral fever with sore throat and conjunctivitis."),
    Pathogen("adenovirus.ekc", "Epidemic keratoconjunctivitis", aliases=("epidemic keratoconjunctivitis", "ekc", "adenoviral conjunctivitis"),
             description="Contagious adenoviral eye infection."),
    Pathogen("strep_a.pharyngitis", "Group A streptococcal pharyngitis", aliases=("strep throat", "streptococcal pharyngitis", "group a strep pharyngitis"),
             description="Sore throat caused by group A streptococcus."),
    Pathogen("parvovirus_b19", "Erythema infectiosum (fifth disease)", aliases=("fifth disease", "erythema infectiosum", "erythema infection", "slapped cheek", "parvovirus b19"),
             description="Parvovirus B19 infection, mostly of children."),
    Pathogen("roseola", "Exanthem subitum (roseola)", aliases=("roseola", "exanthem subitum", "sixth disease", "hhv-6"),
             description="Human herpesvirus 6 or 7 infection of infants: fever, then rash."),
    Pathogen("herpangina", "Herpangina", aliases=("herpangina",),
             description="Enterovirus infection with fever and mouth ulcers, mostly in children."),
    Pathogen("ahc", "Acute hemorrhagic conjunctivitis", aliases=("acute hemorrhagic conjunctivitis", "acute haemorrhagic conjunctivitis", "ahc"),
             description="Contagious eye infection caused by enterovirus 70 or coxsackievirus A24."),
    Pathogen("meningitis", "Meningitis", aliases=("meningitis",),
             description="Inflammation of the membranes around the brain and spinal cord."),
    Pathogen("meningitis.bacterial", "Bacterial meningitis", aliases=("bacterial meningitis",),
             description="Meningitis caused by bacteria."),
    Pathogen("meningitis.aseptic", "Aseptic meningitis", aliases=("aseptic meningitis", "viral meningitis"),
             description="Meningitis with no bacteria found, usually viral."),
    Pathogen("mycoplasma", "Mycoplasma pneumoniae", aliases=("mycoplasma", "mycoplasma pneumoniae", "mycoplasma pneumonia", "walking pneumonia"),
             description="Mycoplasma pneumoniae infection, a common cause of atypical pneumonia."),
    Pathogen("chlamydia_pneumoniae", "Chlamydia pneumoniae", aliases=("chlamydia pneumoniae", "chlamydial pneumonia", "chlamydophila pneumoniae"),
             description="Chlamydia pneumoniae respiratory infection."),
    Pathogen("sfts", "Severe fever with thrombocytopenia syndrome", aliases=("sfts", "severe fever with thrombocytopenia syndrome", "dabie bandavirus"),
             description="Tick-borne bandavirus infection in East Asia."),
    Pathogen("echinococcosis", "Echinococcosis", aliases=("echinococcosis", "hydatid disease", "echinococcus"),
             description="Tapeworm larvae infection forming cysts."),
    Pathogen("cre", "Carbapenem-resistant Enterobacterales", aliases=("cre", "carbapenem-resistant enterobacterales", "carbapenem-resistant enterobacteriaceae"),
             description="Enterobacterales infections resistant to carbapenem antibiotics."),
    Pathogen("vre", "Vancomycin-resistant Enterococcus", aliases=("vre", "vancomycin-resistant enterococcus"),
             description="Enterococcus infections resistant to vancomycin."),
    Pathogen("vrsa", "Vancomycin-resistant Staphylococcus aureus", aliases=("vrsa", "vancomycin-resistant staphylococcus aureus"),
             description="Staphylococcus aureus infections resistant to vancomycin."),
    Pathogen("mdr_pseudomonas", "Multidrug-resistant Pseudomonas aeruginosa", aliases=("mdrp", "multidrug-resistant pseudomonas", "pseudomonas aeruginosa"),
             description="Pseudomonas aeruginosa infections resistant to several antibiotic classes."),
    Pathogen("mdr_acinetobacter", "Multidrug-resistant Acinetobacter", aliases=("mdra", "multidrug-resistant acinetobacter", "acinetobacter"),
             description="Acinetobacter infections resistant to several antibiotic classes."),
    Pathogen("cryptococcosis", "Disseminated cryptococcosis", aliases=("cryptococcosis", "cryptococcal infection", "cryptococcus"),
             description="Disseminated Cryptococcus fungal infection."),
    Pathogen("afp", "Acute flaccid paralysis", aliases=("afp", "acute flaccid paralysis", "acute flaccid myelitis"),
             description="Sudden limb weakness, watched as a sign of poliovirus and other enteroviruses."),
    Pathogen("encephalitis", "Acute encephalitis", aliases=("encephalitis", "acute encephalitis"),
             description="Inflammation of the brain, from many causes."),
    Pathogen("rickettsiosis.japanese_spotted_fever", "Japanese spotted fever", aliases=("japanese spotted fever", "rickettsia japonica"),
             description="Rickettsia japonica infection, spread by ticks."),
    Pathogen("rickettsiosis.epidemic_typhus", "Epidemic typhus", aliases=("epidemic typhus", "louse-borne typhus", "rickettsia prowazekii"),
             description="Rickettsia prowazekii infection, spread by body lice."),
    Pathogen("glanders", "Glanders", aliases=("glanders", "burkholderia mallei"),
             description="Burkholderia mallei infection, from horses."),
    Pathogen("nipah", "Nipah virus infection", aliases=("nipah", "nipah virus"),
             description="Henipavirus infection from fruit bats, with encephalitis."),
    Pathogen("hendra", "Hendra virus infection", aliases=("hendra", "hendra virus"),
             description="Henipavirus infection from fruit bats via horses."),
    Pathogen("herpes_b", "Herpes B virus infection", aliases=("herpes b", "b virus", "macacine herpesvirus 1"),
             description="Macaque herpesvirus infection of people."),
    Pathogen("lyssavirus", "Lyssavirus infection (other than rabies)", aliases=("lyssavirus", "australian bat lyssavirus"),
             description="Rabies-like infections from other lyssaviruses."),
    Pathogen("arbovirus.vee", "Venezuelan equine encephalitis", aliases=("venezuelan equine encephalitis", "vee"),
             description="Alphavirus encephalitis spread by mosquitoes in the Americas."),
    Pathogen("strep_a", "Group A streptococcus", aliases=("group a strep", "strep a", "gas", "streptococcus pyogenes"),
             description="Streptococcus pyogenes infections, from scarlet fever to invasive disease."),
    Pathogen("strep_a.scarlet_fever", "Scarlet fever", aliases=("scarlet fever", "scarlatina"),
             description="Scarlet fever, a group A streptococcal infection mostly of children."),
    Pathogen("strep_a.invasive", "Invasive group A streptococcal disease (iGAS)", aliases=("igas", "invasive group a strep",
                                                                                            "invasive strep a"),
             description="Group A streptococcus found in a normally sterile site."),
    Pathogen("amoebiasis", "Amoebic dysentery", aliases=("amoebic dysentery", "amoebiasis", "amebiasis", "entamoeba histolytica"),
             description="Entamoeba histolytica infection of the gut."),
    Pathogen("cjd", "Creutzfeldt-Jakob disease", aliases=("cjd", "creutzfeldt-jakob disease", "prion disease"),
             description="Prion disease of the brain."),
    Pathogen("mers", "MERS", aliases=("mers", "mers-cov", "middle east respiratory syndrome"),
             description="Middle East respiratory syndrome coronavirus infection."),
    Pathogen("rickettsiosis", "Rickettsial diseases", aliases=("typhus", "rickettsiosis", "rickettsial disease"),
             description="Typhus and other rickettsial infections."),
    Pathogen("rickettsiosis.scrub_typhus", "Scrub typhus", aliases=("scrub typhus", "orientia tsutsugamushi"),
             description="Orientia tsutsugamushi infection, spread by mites."),
    Pathogen("rickettsiosis.murine_typhus", "Murine (urban) typhus", aliases=("murine typhus", "urban typhus", "endemic typhus"),
             description="Rickettsia typhi infection, spread by rat fleas."),
    Pathogen("rickettsiosis.spotted_fever", "Spotted fever rickettsiosis", aliases=("spotted fever", "rocky mountain spotted fever"),
             description="Spotted fever group rickettsial infections."),
    Pathogen("strep_suis", "Streptococcus suis infection", aliases=("streptococcus suis", "strep suis"),
             description="Streptococcus suis infection, usually from pigs or pork."),
    Pathogen("hepatitis.d", "Hepatitis D", aliases=("hepatitis d", "hep d", "hdv", "delta hepatitis"),
             description="Hepatitis D (delta) virus infection, which needs hepatitis B to replicate."),
    Pathogen("flu.a.h7", "Avian influenza A(H7)", aliases=("h7", "h7n9", "h7 bird flu"),
             description="Avian influenza A(H7) viruses, such as H7N9."),
    Pathogen("food_poisoning", "Food poisoning", kind="syndrome", aliases=("food poisoning", "foodborne illness"),
             description="Illness from contaminated food, counted as people affected in notified outbreaks."),
    Pathogen("mrsa", "Community-associated MRSA", aliases=("mrsa", "ca-mrsa", "methicillin-resistant staphylococcus aureus"),
             description="Methicillin-resistant Staphylococcus aureus acquired outside health care."),
    Pathogen("ev71", "Enterovirus 71", aliases=("ev71", "enterovirus 71", "ev-a71"),
             description="Enterovirus A71, a cause of severe hand, foot and mouth disease."),
    Pathogen("relapsing_fever", "Relapsing fever", aliases=("relapsing fever", "borrelia recurrentis"),
             description="Borrelia relapsing fever, louse- or tick-borne."),
    Pathogen("hpiv", "Parainfluenza", aliases=("hpiv", "parainfluenza", "parainfluenza virus"),
             description="Human parainfluenza viruses."),
)

INDICATORS: Tuple[Indicator, ...] = (
    Indicator("hosp_admissions", "Hospital admissions", "count", "admissions", "pct", (0, None), per_100k=True, comparable=False,
              trend_eps=5.0, aliases=("hospital admissions", "hospitalizations", "hospitalisations", "admissions", "hospitalized", "nhsn"),
              description="New hospital admissions with a laboratory-confirmed infection, per reporting period."),
    Indicator("icu_occupancy", "ICU patients", "count", "patients", "pct", (0, None), per_100k=True, comparable=False,
              trend_eps=5.0, aliases=("icu", "intensive care", "icu patients", "icu occupancy", "critical care"),
              description="Patients in intensive care with the infection on a given day."),
    Indicator("inpatient_bed_share", "Share of inpatient beds", "proportion", "% of inpatient beds", "pp", (0, 100), trend_eps=0.1,
              aliases=("bed share", "share of beds", "percent of beds", "hospital capacity", "hospital strain"),
              description="Share of staffed inpatient beds occupied by patients with the infection."),
    Indicator("icu_admissions", "ICU admissions", "count", "admissions", "pct", (0, None), per_100k=True, comparable=False,
              trend_eps=5.0, aliases=("icu admissions", "critical care admissions", "icu hdu admissions"),
              description="New admissions to intensive or high-dependency care with a confirmed infection."),
    Indicator("sentinel_rate", "Cases per sentinel site", "rate", "per sentinel", "pct", (0, None), trend_eps=5.0,
              aliases=("per sentinel", "cases per sentinel", "teiten", "sentinel rate"),
              description="Patients reported per sentinel clinic in the week: Japan's standard measure of epidemic activity."),
    Indicator("icu_admission_rate", "ICU admission rate", "rate", "per 100k", "pct", (0, None), trend_eps=5.0,
              aliases=("icu admissions", "icu admission rate", "critical care admissions", "hdu admissions"),
              description="Admissions to intensive or high-dependency care per 100,000 population."),
    Indicator("hosp_rate", "Hospitalization rate", "rate", "per 100k", "pct", (0, None), trend_eps=5.0,
              aliases=("hospitalization rate", "hospitalisation rate", "hospital rate", "hospital admission rate", "hospital admissions rate", "admission rate", "flusurv", "flusurv-net"),
              description="Hospital admissions per 100,000 population in a surveillance catchment."),
    Indicator("hosp_occupancy", "Hospital bed occupancy", "count", "patients", "pct", (0, None), per_100k=True, comparable=False,
              trend_eps=5.0, aliases=("bed occupancy", "beds", "occupancy", "inpatients", "hospital census"),
              description="Patients in hospital with the infection on a given day."),
    Indicator("ed_visit_share", "ED visit share", "proportion", "% of ED visits", "pp", (0, 100), trend_eps=0.1,
              aliases=("emergency department visits", "ed visits", "er visits", "emergency visits", "nssp"),
              description="Share of emergency department visits attributed to the condition."),
    Indicator("ed_visits", "ED visits", "count", "visits", "pct", (0, None), per_100k=True, comparable=False, trend_eps=5.0,
              aliases=("emergency department visit counts", "ed visit counts"),
              description="Emergency department visits attributed to the condition."),
    Indicator("outpatient_visit_share", "Outpatient visit share", "proportion", "% of outpatient visits", "pp", (0, 100), trend_eps=0.1,
              aliases=("outpatient ili", "ilinet", "wili", "weighted ili", "ili percent", "percent ili"),
              description="Share of outpatient visits meeting a syndromic definition (for example ILINet weighted ILI)."),
    Indicator("inpatient_share", "Inpatient share", "proportion", "% of inpatients", "pp", (0, 100), min_den=20, trend_eps=0.1,
              aliases=("share of hospital admissions", "share of inpatients", "percent of admissions"),
              description="Share of hospital inpatients (or admissions) at sentinel sites meeting a syndromic definition such as SARI."),
    Indicator("sentinel_cases", "Sentinel syndromic cases", "count", "cases", "pct", (0, None), comparable=False, trend_eps=5.0,
              aliases=("sentinel cases", "syndromic cases"),
              description="Cases meeting a syndromic definition (ILI, ARI, SARI) at sentinel sites; coverage differs by country."),
    Indicator("primary_care_rate", "Primary care consultation rate", "rate", "per 100k", "pct", (0, None), trend_eps=5.0,
              aliases=("consultation rate", "gp consultations", "primary care", "ili rate", "ari rate", "sentinel consultations"),
              description="Primary care consultations meeting a syndromic definition, per 100,000 population."),
    Indicator("syndromic_incidence", "Syndromic incidence", "rate", "hub-defined", "pct", (0, None), trend_eps=5.0,
              aliases=("ili incidence", "ari incidence", "incidence"),
              description="Syndromic incidence as defined by the forecasting hub that publishes it."),
    Indicator("lab_positivity", "Test positivity", "proportion", "% positive", "pp", (0, 100), min_den=20, trend_eps=0.5,
              aliases=("positivity", "test positivity", "percent positive", "positive rate", "lab positivity", "positivity rate"),
              description="Share of tested specimens that are positive."),
    Indicator("lab_detections", "Lab detections", "count", "detections", "pct", (0, None), comparable=False, trend_eps=5.0,
              aliases=("detections", "positives", "positive tests", "lab confirmed", "virological detections"),
              description="Laboratory-confirmed detections per reporting period."),
    Indicator("wastewater_level", "Wastewater viral activity", "index", "WVAL", "pct", (0, 100), trend_eps=5.0,
              aliases=("wastewater", "sewage", "wval", "nwss", "wastewater viral activity level", "wastewater levels"),
              description="Viral concentration in wastewater relative to each site's own baseline (CDC WVAL); the median across sites."),
    Indicator("wastewater_detection", "Wastewater detection", "proportion", "% of sites", "pp", (0, 100), min_den=3, trend_eps=1.0,
              aliases=("wastewater detection", "detected in wastewater", "sewage detection", "wastewater sites"),
              description="Share of wastewater sampling sites where a targeted test detected the pathogen that week."),
    Indicator("rt", "Effective reproduction number", "ratio", "Rt", "abs", (0.2, 5), estimate=True, view="band", zero_based=False,
              ref_line=1.0, trend_eps=0.02, aliases=("rt", "r_t", "r(t)", "reproduction number", "r number", "effective r"),
              description="Average number of people each infected person infects; above 1 means growth."),
    Indicator("rt_trend", "Epidemic trend", "level", "", "none", estimate=True, view="level", zero_based=False,
              categories=("Declining", "Likely Declining", "Not Changing", "Likely Growing", "Growing"),
              aliases=("epidemic trend", "growth category", "trend category"),
              description="Whether infections are growing or declining, from the Rt posterior."),
    Indicator("p_growing", "Probability of growth", "proportion", "%", "pp", (0, 100), estimate=True, trend_eps=1.0,
              aliases=("probability growing", "chance growing", "growth probability"),
              description="Posterior probability that Rt is above 1."),
    Indicator("clade_share", "Clade frequency", "share", "% of sequences", "pp", (0, 100), estimate=True, view="stacked", polarity=0,
              trend_eps=1.0, aliases=("clade", "clades", "subclade", "variant", "variants", "lineage", "strain", "variant share"),
              description="Estimated share of circulating viruses that belong to each clade."),
    Indicator("cases", "Cases", "count", "cases", "pct", (0, None), per_100k=True, comparable=False, trend_eps=5.0,
              aliases=("cases", "case counts", "new cases", "confirmed cases"),
              description="New cases per reporting period."),
    Indicator("case_rate", "Case rate", "rate", "per 100k", "pct", (0, None), trend_eps=5.0,
              aliases=("incidence", "case rate", "cases per 100k", "notification rate", "incidence rate", "inzidenz"),
              description="New cases per 100,000 population per reporting period."),
    Indicator("vaccination_coverage", "Vaccination coverage", "proportion", "% of target population", "pp", (0, 100), polarity=-1,
              trend_eps=1.0, aliases=("vaccination coverage", "vaccine coverage", "immunization coverage", "immunisation coverage",
                                      "vaccination rate", "vaccinated", "immunization", "wuenic"),
              description="Share of the target group (usually 1-year-olds) who received the vaccine dose; WHO/UNICEF estimates."),
    Indicator("deaths", "Deaths", "count", "deaths", "pct", (0, None), per_100k=True, comparable=False, trend_eps=5.0,
              aliases=("deaths", "new deaths", "fatalities", "mortality"),
              description="Deaths per reporting period."),
    Indicator("cases_cumulative", "Cumulative cases", "count", "cases", "abs", (0, None), cumulative=True, comparable=False,
              aliases=("total cases", "cumulative cases", "case total"),
              description="Running total of cases since the start of the outbreak; change is new cases since the previous report."),
    Indicator("deaths_cumulative", "Cumulative deaths", "count", "deaths", "abs", (0, None), cumulative=True, comparable=False,
              aliases=("total deaths", "cumulative deaths", "death toll", "deaths"),
              description="Running total of deaths since the start of the outbreak."),
    Indicator("contacts_followed", "Contacts under follow-up", "count", "contacts", "pct", (0, None), comparable=False, polarity=0,
              aliases=("contacts", "contact tracing", "contacts followed"),
              description="Contacts of cases under active follow-up."),
    Indicator("resp_intensity", "Activity intensity", "level", "", "none", view="level", zero_based=False,
              categories=("Low or moderate", "High", "Very high"), aliases=("intensity", "activity level", "who intensity"),
              description="WHO's qualitative intensity of acute respiratory illness, from ILI to pneumonia, against usual levels."),
    Indicator("resp_trend", "Activity trend", "level", "", "none", view="level", zero_based=False,
              categories=("Decreasing", "Unchanged", "Increasing"), aliases=("who trend", "activity trend"),
              description="Whether respiratory illness activity is rising or falling against the previous week (WHO qualitative)."),
    Indicator("geographic_spread", "Geographic spread", "level", "", "none", view="level", zero_based=False,
              categories=("No activity", "Localized", "Regional", "Widespread"), aliases=("spread", "geographic spread", "geospread"),
              description="How widely sites in a country report influenza activity (WHO qualitative)."),
    Indicator("health_impact", "Health care impact", "level", "", "none", view="level", zero_based=False,
              categories=("Low", "Moderate", "Severe"), aliases=("impact", "health system impact", "healthcare burden"),
              description="How much acute respiratory illness strains health services against usual levels (WHO qualitative)."),
    Indicator("alert_level", "Alert level", "level", "", "none", view="level", zero_based=False,
              categories=("Green", "Yellow", "Orange", "Red"), aliases=("alert", "alert level", "risk level", "nivel"),
              description="InfoDengue's arbovirus alert: green, conditions unfavourable to transmission; yellow, favourable climate; "
                          "orange, sustained transmission; red, incidence above the epidemic threshold."),
    Indicator("report_delay", "Onset-to-report delay", "duration", "days", "abs", (0, 365), trend_eps=0.5,
              aliases=("reporting delay", "report delay", "delay", "backfill"),
              description="Days from symptom onset to report; long delays mean recent weeks will be revised upward."),
)

SOURCES: Tuple[Source, ...] = (
    Source("cdc_nwss", "CDC NWSS wastewater", "US CDC", "https://data.cdc.gov/resource/atcp-73re.json",
           license="US federal government work (public domain)", redistribution="open", geography="US",
           aliases=("nwss", "national wastewater surveillance system"),
           description="State and national wastewater viral activity levels for influenza A, SARS-CoV-2 and RSV."),
    Source("cdc_cfa_rt", "CDC CFA epidemic trends", "US CDC Center for Forecasting and Outbreak Analytics",
           "https://data.cdc.gov/resource/5dqz-y4ea.json", kind="estimate", cadence_days=1,
           license="US federal government work (public domain)", redistribution="open", geography="US", aliases=("cfa", "cfa rt"),
           description="Model estimates of Rt, growth probability and trend category by state."),
    Source("cdc_nssp_ed", "CDC NSSP emergency department visits", "US CDC", "https://data.cdc.gov/resource/vutn-jzwm.json",
           license="US federal government work (public domain)", redistribution="open", geography="US", aliases=("nssp",),
           description="Weekly share of ED visits for influenza, COVID-19 and RSV."),
    Source("cdc_nrevss", "CDC NREVSS lab positivity", "US CDC", "https://data.cdc.gov/resource/seuz-s2cv.json",
           license="US federal government work (public domain)", redistribution="open", geography="US", aliases=("nrevss",),
           description="National laboratory test positivity for COVID-19, RSV and influenza."),
    Source("delphi_fluview", "FluView clinical labs (via Delphi)", "US CDC, served by CMU Delphi Epidata",
           "https://api.delphi.cmu.edu/epidata/fluview_clinical/", geography="US", aliases=("fluview", "delphi"),
           license="US federal government work (public domain), mirrored by Delphi Epidata under its original licensing",
           redistribution="open", description="Clinical laboratory influenza specimens, A/B detections and positivity by HHS region."),
    Source("who_flunet", "WHO FluNet", "World Health Organization (GISRS)", "https://xmart-api-public.who.int/FLUMART/VIW_FNT",
           geography="World", aliases=("flunet", "gisrs", "who flunet"),
           license=_WHO_DATA_TERMS,
           redistribution="noncommercial", description="Weekly virological surveillance from national influenza centres: specimens tested and detections by subtype, plus RSV."),
    Source("who_fluid", "WHO FluID", "World Health Organization (GISRS)", "https://xmart-api-public.who.int/FLUMART/VIW_FID_EPI",
           geography="World", aliases=("fluid", "who fluid", "flu id"),
           license=_WHO_DATA_TERMS,
           redistribution="noncommercial", description="Weekly ILI, ARI and SARI surveillance by country and age group, with WHO's qualitative intensity, trend, spread and impact."),
    Source("who_dengue", "WHO Global Dengue Surveillance", "World Health Organization",
           "https://xmart-api-public.who.int/ARBOV/V_DENGUE_GLOBAL_VALIDATED_PUBLIC",
           geography="World", aliases=("who dengue", "dengue dashboard", "global dengue"),
           license=_WHO_DATA_TERMS,
           redistribution="noncommercial", description="Validated weekly or monthly dengue cases, severe cases and deaths reported to WHO, by country."),
    Source("rki_resp", "RKI respiratory surveillance", "Robert Koch Institute", "https://github.com/robert-koch-institut",
           license="CC BY 4.0", redistribution="attribution", geography="Germany", aliases=("rki", "robert koch institut", "robert koch"),
           description="Notified influenza and RSV cases and incidence, and ARE consultation incidence, for Germany and its states."),
    Source("cdc_nndss", "CDC NNDSS notifiable diseases", "US CDC National Notifiable Diseases Surveillance System",
           "https://data.cdc.gov/resource/x9gk-5huc.json", geography="US", license="US federal government work (public domain)",
           redistribution="open", aliases=("nndss", "notifiable diseases", "reportable diseases"),
           description="Weekly provisional cases of nationally notifiable infectious diseases by state, as published each week."),
    Source("who_measles", "WHO provisional measles and rubella", "World Health Organization",
           "https://immunizationdata.who.int/global?topic=Provisional-measles-and-rubella-data", geography="World",
           cadence_days=30, aliases=("who measles", "measles rubella", "provisional measles"),
           license=_WHO_DATA_TERMS + "; provisional data",
           redistribution="noncommercial", description="Monthly measles and rubella cases reported to WHO by country; provisional until the annual WHO/UNICEF reporting."),
    Source("infodengue_br", "InfoDengue", "InfoDengue (Fiocruz and FGV), from SINAN notifications", "https://info.dengue.mat.br/",
           geography="Brazil", aliases=("infodengue", "info dengue", "alertadengue"),
           license="No data licence stated; cite Codeço et al. 2018 (doi:10.1016/j.respe.2018.05.408)",
           redistribution="unknown", description="Weekly dengue and chikungunya notifications, nowcasts, Rt and alert levels for Brazilian cities of 100,000+ people."),
    Source("cdc_nhsn_hrd", "CDC NHSN hospital respiratory data", "US CDC National Healthcare Safety Network",
           "https://data.cdc.gov/Public-Health-Surveillance/Weekly-Hospital-Respiratory-Data-HRD-Metrics-by-Ju/ua7e-t2fy",
           geography="US", license="US federal government work (public domain)", redistribution="open",
           aliases=("nhsn", "hospital respiratory data", "hrd"),
           description="Weekly COVID-19, influenza and RSV hospital admissions by age, inpatients, ICU patients and share of beds, by state."),
    Source("cdc_respnet", "CDC RESP-NET", "US CDC Respiratory Virus Hospitalization Surveillance Network",
           "https://data.cdc.gov/Public-Health-Surveillance/RESP-NET-Rates-and-Clinical-Data/kvib-3txy", geography="US",
           license="US federal government work (public domain)", redistribution="open",
           aliases=("resp-net", "respnet", "covid-net", "rsv-net", "flusurv-net"),
           description="Weekly laboratory-confirmed COVID-19, influenza and RSV hospitalization rates in surveillance catchments, by age."),
    Source("cdc_ww_targeted", "CDC wastewater (measles, H5, mpox)", "US CDC National Wastewater Surveillance System",
           "https://data.cdc.gov/Public-Health-Surveillance/CDC-Wastewater-Data-for-Measles/akvg-8vrb", geography="US",
           license="US federal government work (public domain)", redistribution="open", aliases=("nwss", "wastewater"),
           description="Weekly share of wastewater sites detecting measles, avian influenza A(H5) or mpox, by state."),
    Source("who_gho", "WHO Global Health Observatory", "World Health Organization", "https://www.who.int/data/gho",
           cadence_days=365, geography="World",  # license: WHO dataset terms, to confirm in the licensing pass
           aliases=("gho", "global health observatory", "wuenic"),
           license=_WHO_DATA_TERMS + "; WHO estimates may differ from national figures",
           redistribution="noncommercial", description="Annual reported cases of vaccine-preventable and neglected tropical diseases, TB, malaria and HIV estimates, "
                       "and vaccination coverage, by country."),
    Source("phac_rvdss", "PHAC respiratory virus detections", "Public Health Agency of Canada (RVDSS)",
           "https://health-infobase.canada.ca/respiratory-virus-surveillance/", geography="Canada",
           license="Open Government Licence - Canada", redistribution="attribution", aliases=("rvdss", "fluwatch", "phac"),
           description="Weekly laboratory tests and detections of ten respiratory viruses by Canadian province and region."),
    Source("who_covid", "WHO COVID-19 dashboard", "World Health Organization", "https://data.who.int/dashboards/covid19/data",
           geography="World", aliases=("who covid", "covid dashboard"),
           license="CC BY 4.0 (data.who.int terms for WHO datasets)",
           redistribution="attribution", description="Weekly COVID-19 cases and deaths reported to WHO by country since January 2020."),
    Source("nchs_deaths", "CDC NCHS provisional deaths", "US CDC National Center for Health Statistics",
           "https://data.cdc.gov/NCHS/Provisional-COVID-19-Death-Counts-by-Week-Ending-D/r8kw-7aab", geography="US",
           license="US federal government work (public domain)", redistribution="open",
           aliases=("nchs", "death certificates", "provisional deaths", "vital statistics"),
           description="Weekly deaths from death certificates (COVID-19, influenza, pneumonia, all causes) by state; recent weeks are incomplete."),
    Source("sentinelles_fr", "Réseau Sentinelles", "Réseau Sentinelles (INSERM, Sorbonne Université)", "https://www.sentiweb.fr/",
           geography="France", aliases=("sentinelles", "sentiweb", "reseau sentinelles"),
           license="Réseau Sentinelles legal notice: use for research and information, crediting Réseau Sentinelles, Iplesp, Inserm - Sorbonne Université",
           redistribution="noncommercial", description="Weekly GP consultation incidence for flu-like illness, acute respiratory infection, chickenpox and acute "
                       "diarrhoea in mainland France, nationally and by former region."),
    Source("foph_ch", "FOPH infectious diseases dashboard", "Swiss Federal Office of Public Health (FOPH/BAG)",
           "https://www.idd.bag.admin.ch/", geography="Switzerland", aliases=("foph", "bag", "ofsp", "sentinella", "idd"),
           license="opendata.swiss terms: open use, must provide the source",
           redistribution="attribution", description="Mandatory notifications by canton (weekly for flu and COVID-19, monthly for about 20 other diseases) and "
                       "Sentinella GP consultations for flu-like illness and Lyme disease."),
    Source("phs_scot", "Public Health Scotland respiratory surveillance", "Public Health Scotland",
           "https://www.opendata.nhs.scot/dataset/viral-respiratory-diseases-including-influenza-and-covid-19-data-in-scotland",
           license="Open Government Licence v3.0", redistribution="attribution", geography="Scotland",
           aliases=("phs", "public health scotland", "scotland respiratory"),
           description="Weekly cases and admissions for eleven respiratory pathogens, positivity, ICU admissions and inpatients, "
                       "for Scotland and its 14 NHS boards."),
    Source("jihs_idwr", "Japan Infectious Diseases Weekly Report (IDWR)", "Japan Institute for Health Security (JIHS)",
           "https://id-info.jihs.go.jp/en/surveillance/idwr/", geography="Japan",
           aliases=("idwr", "jihs", "niid", "japan surveillance", "nesid"),
           license="Government of Japan Standard Terms of Use 1.0 (compatible with CC BY 4.0): credit the source; say if edited",
           redistribution="attribution", description="Weekly sentinel reports (cases per sentinel) of about twenty diseases, acute respiratory infection, and "
                       "notifications of about ninety diseases, by prefecture."),
    Source("ukhsa_more", "UKHSA dashboard (England and regions)", "UK Health Security Agency", "https://ukhsa-dashboard.data.gov.uk/",
           license="Open Government Licence v3.0", redistribution="attribution", geography="England",
           aliases=("ukhsa", "uk health security agency", "ukhsa dashboard"),
           description="Weekly positivity for seven respiratory viruses, flu and RSV hospital and ICU admission rates, COVID-19 deaths, "
                       "measles, scarlet fever and iGAS, for England and its nine regions."),
    Source("chp_hk", "Hong Kong Centre for Health Protection", "Centre for Health Protection, Department of Health (Hong Kong)",
           "https://www.chp.gov.hk/en/resources/29/100148.html", geography="Hong Kong",
           aliases=("chp", "flu express", "hong kong chp", "centre for health protection"),
           license="DATA.GOV.HK terms and conditions: credit the Government, the Department of Health and DATA.GOV.HK",
           redistribution="attribution", description="Weekly Flu Express indicators (ILI, positivity by subtype, admission rates, severe cases) and monthly "
                       "notifications of about 60 infectious diseases."),
    Source("cdc_fluvax", "CDC FluVaxView", "US CDC", "https://www.cdc.gov/fluvaxview/", geography="US",
           license="US federal government work (public domain)", redistribution="open", cadence_days=30,
           aliases=("fluvaxview", "flu vaccination coverage", "flu shot coverage"),
           description="Cumulative seasonal influenza vaccination coverage through each month of the season, by state and age."),
    Source("ukhsa_resp", "UKHSA respiratory surveillance", "UK Health Security Agency", "https://api.ukhsa-dashboard.data.gov.uk/",
           license="Open Government Licence v3.0", redistribution="attribution", geography="England", aliases=("ukhsa",),
           description="England PCR test positivity for influenza, COVID-19 and RSV."),
    Source("nextstrain_clades", "Nextstrain clade frequencies", "Nextstrain", "https://data.nextstrain.org/", kind="estimate",
           cadence_days=None, geography="North America, Europe", aliases=("nextstrain",),
           license="Influenza clades come from GISAID-based builds (GISAID terms bar redistribution); SARS-CoV-2 clades from open GenBank builds",
           redistribution="restricted", description="Estimated clade frequencies for influenza A(H3N2), A(H1N1)pdm09 and SARS-CoV-2 from public genomes."),
    Source("ecdc_erviss", "ECDC ERVISS", "European Centre for Disease Prevention and Control",
           "https://github.com/EU-ECDC/Respiratory_viruses_weekly_data", geography="EU/EEA", aliases=("erviss", "ecdc"),
           license="ECDC reuse policy (CC BY 4.0, acknowledge ECDC and the reporting public health authorities); the repository also carries EUPL-1.2",
           redistribution="attribution", description="EU/EEA sentinel positivity, primary care ILI/ARI rates and SARI hospitalisation rates."),
    Source("drc_ebola_ocha", "DRC Ebola situation reports (OCHA HDX)", "DRC Ministry of Health and INRB, via OCHA HDX",
           "https://data.humdata.org/dataset/republique-democratique-du-congo-cas-et-deces-d-ebola", cadence_days=1, geography="DRC",
           aliases=("ocha", "hdx", "inrb"), license="CC BY (HDX): credit COUSP-RDC via OCHA DRC",
           redistribution="attribution", description="National and health-zone Ebola cases, deaths and contacts from situation reports."),
    Source("who_don", "WHO Disease Outbreak News", "World Health Organization", "https://www.who.int/emergencies/disease-outbreak-news",
           kind="documents", cadence_days=None, geography="World", aliases=("don", "disease outbreak news"),
           license="WHO website copyright; only headlines, dates and links are kept, with a link back",
           redistribution="restricted", description="WHO outbreak reports: situation, epidemiology, risk assessment and advice."),
    Source("bdbv_delays", "BDBV hub reporting delays", "BDBV Modeling Hub",
           "https://bdbv-modeling-hub.s3.amazonaws.com/auxiliary-data/weekly-reporting-delays-by-province.csv", geography="DRC",
           license="CC BY 4.0: credit INSP and IMST (DRC), ACCIDDA and the Kinshasa School of Public Health, via the BDBV Modeling Hub",
           redistribution="attribution", description="Symptom onset to report delay quantiles by DRC province and week."),
    Source("cdc_ilinet", "CDC ILINet", "US CDC", "https://www.cdc.gov/fluview/", geography="US",
           license="US federal government work (public domain)", redistribution="open", aliases=("ilinet",),
           description="Outpatient visits for influenza-like illness (weighted percent) by state."),
    Source("cdc_flusurv", "CDC FluSurv-NET", "US CDC", "https://www.cdc.gov/fluview/", geography="US",
           license="US federal government work (public domain)", redistribution="open", aliases=("flusurv", "flusurv-net"),
           description="Laboratory-confirmed influenza hospitalisation rates in the FluSurv-NET catchment."),
    Source("cdc_nhsn", "CDC NHSN hospital admissions", "US CDC National Healthcare Safety Network",
           "https://data.cdc.gov/", geography="US", license="US federal government work (public domain)", redistribution="open",
           aliases=("nhsn",), description="Weekly confirmed influenza hospital admissions reported to NHSN, by state."),
)


class RegistryError(ValueError):
    pass


def _check_id(kind: str, value: str) -> None:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise RegistryError(f"{kind} id {value!r} must be lowercase letters, digits, '_' or '-', dot-separated")


def validate(pathogens: Iterable[Pathogen], indicators: Iterable[Indicator], sources: Iterable[Source]) -> None:
    """Raises RegistryError on a malformed registry. Run at import and in tests; dynamic sources run it too."""
    pathogens, indicators, sources = list(pathogens), list(indicators), list(sources)
    for kind, items in (("pathogen", pathogens), ("indicator", indicators), ("source", sources)):
        ids = set()
        for it in items:
            if kind == "source":
                if not isinstance(it.id, str) or not re.match(r"^[a-z0-9][a-z0-9_\-:.]*$", it.id):
                    raise RegistryError(f"source id {it.id!r} is malformed")
            else:
                _check_id(kind, it.id)
            if it.id in ids:
                raise RegistryError(f"duplicate {kind} id {it.id!r}")
            ids.add(it.id)
            if not it.label:
                raise RegistryError(f"{kind} {it.id!r} has no label")
    pids = {p.id for p in pathogens}
    for p in pathogens:
        if p.parent and p.parent not in pids:
            raise RegistryError(f"pathogen {p.id!r} has no parent {p.parent!r}")
        if p.kind not in ("pathogen", "syndrome"):
            raise RegistryError(f"pathogen {p.id!r} kind {p.kind!r}")
    for ind in indicators:
        if ind.measure not in MEASURES:
            raise RegistryError(f"indicator {ind.id!r} measure {ind.measure!r}")
        if ind.change not in CHANGES:
            raise RegistryError(f"indicator {ind.id!r} change {ind.change!r}")
        if ind.view not in VIEWS:
            raise RegistryError(f"indicator {ind.id!r} view {ind.view!r}")
        lo, hi = ind.valid_range
        if lo is not None and hi is not None and lo >= hi:
            raise RegistryError(f"indicator {ind.id!r} valid_range {ind.valid_range!r}")
        if (ind.measure == "level") != bool(ind.categories):
            raise RegistryError(f"indicator {ind.id!r}: categories go with measure 'level' only")
        if ind.measure in ("proportion", "share") and ind.change != "pp":
            raise RegistryError(f"indicator {ind.id!r}: change of a {ind.measure} is in percentage points")
    for s in sources:
        if s.kind not in SOURCE_KINDS:
            raise RegistryError(f"source {s.id!r} kind {s.kind!r}")
        if s.redistribution not in REDISTRIBUTION:
            raise RegistryError(f"source {s.id!r} redistribution {s.redistribution!r}")


validate(PATHOGENS, INDICATORS, SOURCES)

PATHOGEN_BY_ID: Dict[str, Pathogen] = {p.id: p for p in PATHOGENS}
INDICATOR_BY_ID: Dict[str, Indicator] = {i.id: i for i in INDICATORS}
SOURCE_BY_ID: Dict[str, Source] = {s.id: s for s in SOURCES}

# The catalog's pathogen keys (core/catalog.py PATHOGEN_LABELS) mapped to registry ids.
CATALOG_PATHOGENS: Dict[str, str] = {
    "influenza": "flu", "covid19": "covid19", "rsv": "rsv", "syndromic": "resp", "bdbv": "ebola.bdbv", "dengue": "dengue",
}

# Hub target concepts (core/catalog.py canonical_target_concept) mapped to (indicator, pathogen, strata).
# A concept missing here is reported as unmapped in the store health, never guessed. An empty pathogen
# means "the hub's pathogen".
CONCEPT_MAP: Dict[str, Tuple[str, str, str]] = {
    "flu_hosp": ("hosp_admissions", "flu", ""),
    "covid_hosp": ("hosp_admissions", "covid19", ""),
    "rsv_hosp": ("hosp_admissions", "rsv", ""),
    "flu_hosp_beds": ("hosp_occupancy", "flu", ""),
    "covid_hosp_beds": ("hosp_occupancy", "covid19", ""),
    "rsv_hosp_beds": ("hosp_occupancy", "rsv", ""),
    "flu_ed_share": ("ed_visit_share", "flu", ""),
    "covid_ed_share": ("ed_visit_share", "covid19", ""),
    "rsv_ed_share": ("ed_visit_share", "rsv", ""),
    "ili_ed_share": ("ed_visit_share", "resp.ili", ""),
    "ili_ed_visits": ("ed_visits", "resp.ili", ""),
    "ili_incidence": ("syndromic_incidence", "resp.ili", ""),
    "ari_incidence": ("syndromic_incidence", "resp.ari", ""),
    "flu_lab_positivity": ("lab_positivity", "flu", ""),
    "covid19_lab_positivity": ("lab_positivity", "covid19", ""),
    "rsv_lab_positivity": ("lab_positivity", "rsv", ""),
    # China CDC / CNIC: positivity among specimens from ILI patients, not a share of visits
    "flu_ili_positivity": ("lab_positivity", "flu", "specimens=ili"),
    "covid19_ili_positivity": ("lab_positivity", "covid19", "specimens=ili"),
    "bdbv_cases": ("cases", "ebola.bdbv", ""),
    "dengue_cases": ("cases", "dengue", ""),
    "cases": ("cases", "", ""),
    "rt": ("rt", "", ""),
}


# Display labels for strata values; anything else shows with underscores as spaces.
STRATA_LABELS: Dict[str, str] = {
    "non_b": "non-b", "acwy": "ACWY", "visa": "VISA", "vrsa": "VRSA", "cp_cre": "carbapenemase-producing CRE",
    "dengue_like_illness": "dengue-like illness", "wound_or_unspecified": "wound or unspecified",
    "sentinel": "sentinel sites",
    "7d_rolling": "7-day average",
    "sentinel_primary_care": "sentinel primary care",
    "clinical_lab": "clinical labs",
    "ili": "ILI specimens",
    "flusurv_net": "FluSurv-NET catchment",
    "covid_net": "COVID-NET catchment", "rsv_net": "RSV-NET catchment", "resp_net": "RESP-NET catchment",
    "dtp3": "DTP3", "mcv1": "MCV1", "mcv2": "MCV2", "hepb3": "HepB3", "hib3": "Hib3", "pcv3": "PCV3", "rotac": "rotavirus (full course)",
    "bcg": "BCG", "yfv": "yellow fever vaccine", "ipv": "IPV", "hpv": "HPV", "negative": "HIV-negative", "flu_seasonal": "seasonal flu vaccine",
    "public_clinics": "public clinics", "private_practitioners": "private doctors", "chinese_medicine": "Chinese medicine practitioners", "hospitalized": "hospitalized", "aids": "AIDS",
    "hfrs": "haemorrhagic fever with renal syndrome", "hps": "hantavirus pulmonary syndrome",
}


def strata_label(strata: str) -> str:
    """"setting=sentinel_primary_care;quantile=p50" -> "sentinel primary care, p50"."""
    out = []
    for pair in (strata or "").split(";"):
        if not pair:
            continue
        k, _, v = pair.partition("=")
        if k == "target":
            out.append(f"target {v}")
            continue
        if k == "age":
            named = {"unknown": "age unknown", "0-17": "children (0-17)", "18+": "adults (18+)", "<1": "infants (<1)"}
            out.append(named.get(v, f"ages {v}"))
            continue
        if k in ("serotype", "serogroup", "virus", "host", "resistance"):
            out.append(f"{k} {STRATA_LABELS.get(v, v.replace('_', ' '))}")  # "b" alone says nothing
            continue
        if k == "clade":
            out.append(f"clade {v.upper()}")
            continue
        if k == "cadence":
            out.append(f"{v}ly")  # monthly reports alongside weekly ones
            continue
        out.append(STRATA_LABELS.get(v, v.replace("_", " ")))
    return ", ".join(out)


def pathogen_ancestors(pid: str) -> Tuple[str, ...]:
    parts = pid.split(".")
    return tuple(".".join(parts[:i]) for i in range(len(parts), 0, -1))


def registry_snapshot(extra_sources: Iterable[Source] = ()) -> Dict[str, List[Dict[str, Any]]]:
    """JSON-safe dump of every registry, written into each store snapshot so readers need no code."""
    srcs = list(SOURCES) + [s for s in extra_sources if s.id not in SOURCE_BY_ID]
    out_p = []
    for p in PATHOGENS:
        d = asdict(p)
        d["parent"] = p.parent
        out_p.append(d)
    out_s = []
    for s in srcs:
        d = asdict(s)
        d["extra"] = dict(s.extra)
        out_s.append(d)
    return {"pathogens": out_p, "indicators": [asdict(i) for i in INDICATORS], "sources": out_s}
