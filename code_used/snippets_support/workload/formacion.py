# formacion.py
"""
Formacion pipeline — ingestion and transformation module.

Entry point (called by Kestra):
    python formacion.py

Env vars injected by Kestra:
    GCS_FILE_PATH   path of the single Excel file to load, read directly
                    with pd.read_excel (gcsfs must be installed, not
                    imported). With or without the gs:// prefix, e.g.
                    "operations-raw-data_public-employment-pulse/consolidado_cursos_02.xlsx"
    MONTH           integer month of interest (used to stamp output parquet)
    YEAR            integer year  of interest (used to stamp output parquet)

Optional env vars:
    SHEET_NAME      exact sheet to read. If unset, the data sheet is found
                    by content (see resolve_sheet_and_header()).
    SKIPROWS        rows to skip before the header row. If unset, the header
                    row is found by content within the first
                    MAX_HEADER_SEARCH_ROWS rows.
    DATA_PROCESSED  output file prefix (default "formacion").

Pipeline steps
--------------
1. ingest_from_gcs()          Read the one file, locate the data sheet
                              and header row, normalise + rename columns,
                              restrict to the 27 columns in SELECT_COLUMNS.
2. normalize_column_names()   Clean column headers.
3. rename with RENAME_DICT    Map long/special column names to short keys.
                              Note: "indique_el_curso_al_que_desea_inscribirse"
                              -> "curso_inscrito".
4. clean_numero_documento()   Keep digits only, cast to Int64.
   filter_valid_records()     Drop rows missing numero_de_documento or nombres.
5. cast_datetime_columns()    Parse date columns (format="mixed").
6. clean_edad()               Extract numeric age, derive rango_de_edad.
7. lowercase_string_columns() Lowercase all string values.
8. clean_genero()             Map full gender labels to single characters.
9. add_population_flags()     Derive VVG, VCA, migrante, étnico, discapacidad,
                              reincorporados columns.
10. clean_phone_columns()     celular / celular_adicional / telefono -> digits-only text.
11. make_parquet_safe()       Cast any column that still mixes types to text.
12. Write output parquet + record_count.txt for Kestra to consume.

Sheet and header detection
--------------------------
Sheet names change from export to export, and some exports have title rows
above the real header. Unless SHEET_NAME / SKIPROWS are given, every sheet is
scanned and each of its first rows is tried as the header; the (sheet, row)
pair whose header contains both identity columns (numero_de_documento,
nombres) after normalisation + renaming wins. If none does, the run fails
loudly instead of silently reading the wrong sheet.
"""

import os
import re
import pandas as pd
import numpy as np

# ── Constants ────────────────────────────────────────────────────────────────

# How many of the required identity columns a header must contain (after
# normalize_column_names + RENAME_DICT) to be accepted as the data header.
# Kept at 2 (both) to avoid false positives on summary/pivot sheets.
MIN_IDENTITY_SCORE = 2

# Canonical identity columns, checked AFTER normalisation + RENAME_DICT, so
# accented / long-form headers are already resolved to these names.
REQUIRED_IDENTITY_COLUMNS: list[str] = ["numero_de_documento", "nombres"]

# Header row search window: rows 0..MAX_HEADER_SEARCH_ROWS of each sheet are
# tried as the header when SKIPROWS is not given.
MAX_HEADER_SEARCH_ROWS = 10

RENAME_DICT: dict[str, str] = {
    # ── Long / special-character headers ─────────────────────────────────────
    "para_prestarte_un_mejor_servicio_y_cumplir_nuestras_funciones,_la_alcaldía_distrital_de_barranquilla_tratará_tus_datos_personales_conforme_a_la_ley_1581_de_2012._conoce_tus_derechos_y_cómo_ejercerlos_en_nuestra_política_de_tratamiento_de_datos_en": "autorizacion_datos",
    "¿ha_realizado_cursos_en_el_centro_de_oportunidades?": "cursos_previos_co",
    "dirección_de_residencia:_(ejemplo:_k_10_47b_133_ó_c_23_20_30)": "direccion_residencia",
    "correo_electrónico_@": "email",
    "último_nivel_de_estudio_aprobado": "formacion",
    "¿tiene_alguna_discapacidad?": "tipo_discapacidad",
    "adjunte_fotocopia_de_su_cédula": "anexo_cedula",
    "indique_el_curso_al_que_desea_inscribirse": "curso_inscrito",
    # ── Accented identity columns → clean unaccented DB names ────────────────
    # normalize_column_names preserves accents; map them here so the parquet
    # always lands with the exact names the DB schema and column_mapping expect.
    # NOTE: "género" and "tipo_de_población" are intentionally NOT renamed here
    # because clean_genero() and flag_population() reference them by their
    # accented names. They are stripped of accents at the DB loading step.
    "número_de_documento":  "numero_de_documento",
    "número_documento":     "numero_de_documento",   # alternate header spelling
    "nombre_completo":      "nombres",               
    "teléfono":             "telefono",
}

# Exact set of columns to keep after normalize_column_names + RENAME_DICT.
SELECT_COLUMNS: list[str] = [
    "adjudicado",
    "autorizacion_datos",         # renamed from long privacy-policy header
    "fecha_de_registro",
    "nombres",                    # renamed from "nombre_completo"
    "tipo_de_documento",
    "numero_de_documento",        # renamed from "número_de_documento"
    "asistencia",
    "telefono",                   # renamed from "teléfono"
    "cursos_previos_co",          # renamed from "¿ha_realizado_cursos_en_...?"
    "sise",
    "país_de_nacimiento",
    "departamento_de_nacimiento",
    "ciudad_de_nacimiento",
    "fecha_de_nacimiento",
    "edad",
    "género",
    "direccion_residencia",       # renamed from "dirección_de_residencia:_..."
    "barrio",
    "municipio_de_residencia",
    "email",                      # renamed from "correo_electrónico_@"
    "celular",
    "celular_adicional",
    "formacion",                  # renamed from "último_nivel_de_estudio_aprobado"
    "tipo_de_población",
    "tipo_discapacidad",          # renamed from "¿tiene_alguna_discapacidad?"
    "curso_inscrito",             # renamed from "indique_el_curso_al_que_desea_inscribirse"
    "anexo_cedula",              # renamed from "adjunte_fotocopia_de_su_cédula"
]

DATETIME_COLUMNS: list[str] = ["fecha_de_nacimiento", "fecha_de_registro"]

PHONE_COLUMNS: list[str] = ["celular", "celular_adicional", "telefono"]

GENERO_MAPPING: dict[str, str] = {
    "masculino": "m",
    "femenino":  "f",
    "intersexual": "i",
}

# Ordered dict: specific patterns first so they win over the catch-all
DISCAPACIDAD_PATTERNS: dict[str, str] = {
    r"ognitiv|telect":  "Cognitiva o Intelectual",
    r"[ií]sic":         "Física",
    r"visual":          "Visual",
    r"auditiva":        "Auditiva",
    r"múltiple":        "Múltiple",
    r"sordoceguera":    "Sordoceguera",
    r"psicosocial":     "Psicosocial",
    r"capacidad":       "Discapacidad",   
}


# ── Helpers ──────────────────────────────────────────────────────────────────

def _normalize_labels(labels: pd.Index) -> pd.Index:
    """Strip, lowercase and underscore a set of header labels."""
    return (
        pd.Index(labels).astype(str)
        .str.replace(r"\r|\n", " ", regex=True)
        .str.replace(r"\s+", " ", regex=True)
        .str.strip()
        .str.lower()
        .str.replace(" ", "_")
    )


def normalize_column_names(df: pd.DataFrame) -> pd.DataFrame:
    """Strip, lowercase and underscore all column headers."""
    df.columns = _normalize_labels(df.columns)
    return df


def _identity_score(labels: pd.Index, rename_dict: dict[str, str]) -> int:
    """How many REQUIRED_IDENTITY_COLUMNS appear in *labels* once renamed."""
    renamed = {rename_dict.get(c, c) for c in _normalize_labels(labels)}
    return sum(col in renamed for col in REQUIRED_IDENTITY_COLUMNS)


def resolve_sheet_and_header(
    peeks: dict[str, pd.DataFrame],
    rename_dict: dict[str, str],
    skiprows: int | None = None,
    min_score: int = MIN_IDENTITY_SCORE,
) -> tuple[str, int]:
    """
    Return (sheet_name, skiprows) for the data table.

    *peeks* maps each candidate sheet to its first rows read with
    header=None (as returned by pd.read_excel(..., sheet_name=None,
    header=None, nrows=...)). Every row in that window is scored in memory
    as a potential header, so the file is only read once for detection.
    *skiprows*, when given, pins the header row and only the sheet is searched.

    Raises:
        ValueError: if no (sheet, row) pair scores >= *min_score*. Failing
                    here is intentional: reading the wrong sheet makes data
                    vanish downstream with no visible error.
    """
    rows = [skiprows] if skiprows is not None else range(MAX_HEADER_SEARCH_ROWS + 1)

    best: tuple[str, int] | None = None
    best_score = -1
    scores: dict[str, int] = {}

    for sheet, peek in peeks.items():
        scores[sheet] = -1
        for r in rows:
            if r >= len(peek):
                break
            score = _identity_score(peek.iloc[r].fillna("").values, rename_dict)
            scores[sheet] = max(scores[sheet], score)
            if score > best_score:          # ties keep the earliest sheet/row
                best, best_score = (sheet, r), score

    if best is None or best_score < min_score:
        raise ValueError(
            "Could not identify the data sheet/header row. Best identity-column "
            f"score per sheet: {scores} (need >= {min_score}/"
            f"{len(REQUIRED_IDENTITY_COLUMNS)}). Set SHEET_NAME and/or SKIPROWS "
            "if the file is legitimate but structured differently."
        )
    return best


def classify_age(age: int | float) -> str | float:
    """Map a numeric age to a labelled bucket; return NaN for out-of-range."""
    brackets = [
        (1,    18,   "< 18"),
        (18,   29,   "18-28"),
        (29,   40,   "29-39"),
        (40,   50,   "40-49"),
        (50,   60,   "50-59"),
        (60,   2000, "> 60"),
    ]
    for low, high, label in brackets:
        if low <= age < high:
            return label
    return np.nan


# ── Ingestion ─────────────────────────────────────────────────────────────────

def ingest_from_gcs(
    gcs_path: str,
    rename_dict: dict[str, str],
    sheet_name: str | None = None,
    skiprows: int | None = None,
) -> pd.DataFrame:
    """
    Read ONE Excel file with pd.read_excel and return it normalised, renamed
    and restricted to SELECT_COLUMNS.

    pandas reads "gs://" paths directly. It uses gcsfs behind the scenes, so
    gcsfs must be installed (it doesn't need to be imported), and it picks up
    the VM's service-account credentials automatically.

    Args:
        gcs_path    : "gs://bucket/path/file.xlsx". A path without a scheme
                      that doesn't exist locally gets "gs://" prepended; a
                      local path is read as-is (handy for testing).
        rename_dict : column rename mapping applied after normalisation
        sheet_name  : exact sheet to read; auto-detected when None
        skiprows    : rows above the header; auto-detected when None

    Raises:
        FileNotFoundError : if the file doesn't exist
        ValueError        : if the sheet doesn't exist or the data
                            sheet/header can't be identified
    """
    if "://" not in gcs_path and not os.path.exists(gcs_path):
        gcs_path = f"gs://{gcs_path}"

    # 1. Locate sheet + header row (skipped when both are pinned) ──────────
    if sheet_name is not None and skiprows is not None:
        sheet, header_row = sheet_name, skiprows
    else:
        nrows = (skiprows if skiprows is not None else MAX_HEADER_SEARCH_ROWS) + 1
        peeks = pd.read_excel(
            gcs_path,
            sheet_name=sheet_name,     # None -> every sheet, as a dict
            header=None,
            nrows=nrows,
        )
        if isinstance(peeks, pd.DataFrame):
            peeks = {sheet_name: peeks}
        sheet, header_row = resolve_sheet_and_header(
            peeks, rename_dict, skiprows=skiprows
        )

    # 2. Full read of the chosen sheet ─────────────────────────────────────
    df = pd.read_excel(gcs_path, sheet_name=sheet, skiprows=header_row, header=0)
    df = normalize_column_names(df)
    df.rename(columns=rename_dict, inplace=True)
    print(f"  Read {gcs_path}")
    print(f"  Sheet: '{sheet}' | header row: {header_row} | rows: {len(df)}")

    # 3. Restrict to the declared column set; anything else is dropped. ────
    cols_to_keep = [c for c in SELECT_COLUMNS if c in df.columns]
    missing = [c for c in SELECT_COLUMNS if c not in df.columns]
    if missing:
        print(f"  ⚠  Columns declared in SELECT_COLUMNS but absent from file: {missing}")
    df = df[cols_to_keep]

    print(f"  Loaded DataFrame: {len(df)} rows × {len(df.columns)} columns\n")
    return df


# ── Cleaning ──────────────────────────────────────────────────────────────────

def cast_datetime_columns(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    """
    Coerce specified columns to datetime; unparseable values become NaT.

    format="mixed" parses each value independently, so a column that mixes
    real Excel dates, "dd/mm/yyyy" strings and "yyyy-mm-dd hh:mm" strings
    (common when several monthly files are concatenated) no longer gets
    coerced to NaT just because it doesn't match the first value's format.
    Requires pandas >= 2.0.

    ISO-style values ("yyyy-mm-dd...", including real Excel dates once cast
    to str) are parsed WITHOUT dayfirst: with dayfirst=True pandas reads
    "2026-03-07" as 3 July. Everything else ("dd/mm/yyyy") uses dayfirst.
    """
    for col in columns:
        if col not in df.columns:
            continue
        values = df[col]
        is_iso = values.astype(str).str.match(r"^\s*\d{4}-\d{1,2}-\d{1,2}")
        parsed = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns]")
        if is_iso.any():
            parsed[is_iso] = pd.to_datetime(
                values[is_iso].astype(str).str.strip(),
                format="mixed", dayfirst=False, errors="coerce",
            )
        if (~is_iso).any():
            parsed[~is_iso] = pd.to_datetime(
                values[~is_iso], format="mixed", dayfirst=True, errors="coerce"
            )
        df[col] = parsed
    return df


def clean_numero_documento(df: pd.DataFrame) -> pd.DataFrame:
    """
    Normalise numero_de_documento to a nullable integer (Int64).

    Handles the shapes the source forms actually produce:
      - numeric cells read by Excel as float   1234567.0     -> 1234567
      - thousands separators                   "1.234.567"   -> 1234567
      - stray spaces / prefixes                " CC 1234567" -> 1234567
    Values with no digits at all become <NA>, so filter_valid_records()
    drops them afterwards.
    """
    if "numero_de_documento" not in df.columns:
        return df
    df["numero_de_documento"] = (
        df["numero_de_documento"].astype(str)
        .str.strip()
        .str.replace(r"\.0+$", "", regex=True)      # float artefact from Excel
        .str.replace(r"[.,\s]", "", regex=True)     # thousands separators
        .str.extract(r"(\d+)", expand=False)
        .astype("Int64")
    )
    return df


def clean_edad(df: pd.DataFrame) -> pd.DataFrame:
    """Extract numeric age and append a rango_de_edad bucket column."""
    df["edad"] = (
        df["edad"].astype(str)
        .str.extract(r"(\d+)")   
        .iloc[:, 0]              
        .astype("Int64")         
    )
    df["rango_de_edad"] = df["edad"].apply(
        lambda x: classify_age(x) if pd.notna(x) else np.nan
    )
    return df


def _clean_phone(value) -> str | None:
    """
    Normalise one phone cell to digits-only text.

        3001098644.0                  -> "3001098644"
        "300 1098644"                 -> "3001098644"
        "300-109-8644 / 315 777 8888" -> "3001098644/3157778888"
        "", "n/a", None, NaN          -> None
    """
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, (int, np.integer)):
        return str(value)
    if isinstance(value, (float, np.floating)):
        return str(int(value)) if value.is_integer() else str(value)
    text = re.sub(r"[^\d/,;]", "", str(value))       # keep digits + separators
    parts = [p for p in re.split(r"[/,;]+", text) if p]
    return "/".join(parts) or None


def clean_phone_columns(
    df: pd.DataFrame, columns: list[str] = PHONE_COLUMNS
) -> pd.DataFrame:
    """Store phone columns as digits-only text (see _clean_phone)."""
    for col in columns:
        if col in df.columns:
            df[col] = df[col].map(_clean_phone).astype("string")
    return df


def make_parquet_safe(df: pd.DataFrame) -> pd.DataFrame:
    """
    Safety net before to_parquet: any object column that mixes Python types
    (e.g. ints and strs) is cast to text, so pyarrow never has to guess a
    single type for it. Nulls stay null. Columns with one consistent type,
    datetimes and nullable ints are left alone.
    """
    for col in df.select_dtypes(include="object").columns:
        types = {type(v) for v in df[col].dropna()}
        if len(types) > 1:
            print(f"  ⚠  Column '{col}' mixes types {sorted(t.__name__ for t in types)}"
                  " → stored as text")
            df[col] = df[col].map(
                lambda v: v if v is None or (not isinstance(v, str) and pd.isna(v)) else str(v)
            ).astype("string")
    return df


def lowercase_string_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Lowercase the values of every string column.

    Only actual str values are lowercased; anything else in the column
    (numbers, dates, NaN) is left untouched. A plain .str.lower() would turn
    every non-string cell in a mixed column into NaN.
    """
    obj_cols = df.select_dtypes(include=["object", "string"]).columns
    df[obj_cols] = df[obj_cols].apply(
        lambda col: col.map(lambda v: v.lower() if isinstance(v, str) else v)
    )
    return df


def clean_genero(df: pd.DataFrame, mapping: dict[str, str]) -> pd.DataFrame:
    """Normalise gender labels using *mapping* (case-insensitive)."""
    if "género" in df.columns:
        df["género"] = df["género"].str.lower().replace(mapping)
    return df


def filter_valid_records(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Split *df* into valid and invalid partitions.

    A record is invalid when any of the mandatory identity columns is null
    or contains only whitespace after string normalisation.  These rows
    carry no usable information and must never reach the database.

    Returns:
        (valid, invalid) — two DataFrames whose lengths sum to len(df).
    """
    
    REQUIRED = ["numero_de_documento", "nombres"]

    # Only check columns that actually exist in this DataFrame
    cols_to_check = [c for c in REQUIRED if c in df.columns]

    # Build a mask: True where the row is missing at least one required field.
    invalid_mask = pd.Series(False, index=df.index)
    for col in cols_to_check:
        is_null  = df[col].isna()
        is_blank = df[col].astype(str).str.strip().eq("")
        invalid_mask |= is_null | is_blank

    valid   = df[~invalid_mask].reset_index(drop=True)
    invalid = df[invalid_mask].reset_index(drop=True)

    if len(invalid) > 0:
        print(f"  ⚠  Dropped {len(invalid)} invalid row(s) "
              f"(null/blank in: {cols_to_check})")

    return valid, invalid


# ── Population flags ──────────────────────────────────────────────────────────

def flag_population(
    df: pd.DataFrame,
    new_col: str,
    patterns: list[str],
    label: str,
    source_col: str = "tipo_de_población",
    extra_col: str | None = None,
    extra_patterns: list[str] | None = None,
    regex: bool = True,
) -> pd.DataFrame:
    """
    Create *new_col* set to *label* where any of *patterns* match
    *source_col* (case-insensitive), or pd.NA otherwise.

    Pass regex=False when patterns contain literal special characters
    (e.g. parentheses in the NARP label).
    Optionally extend the mask via *extra_col* + *extra_patterns*.
    """
    if regex:
        mask = df[source_col].str.contains(
            "|".join(patterns), case=False, na=False, regex=True
        )
    else:
        # Literal match: any pattern is a substring anywhere in the cell
        mask = pd.Series(False, index=df.index)
        for p in patterns:
            mask |= df[source_col].str.contains(p, case=False, na=False, regex=False)

    if extra_col and extra_patterns:
        mask |= df[extra_col].str.contains(
            "|".join(extra_patterns), case=False, na=False, regex=True
        )

    # Build as object Series so NaN stays as pd.NA, not the string "nan"
    result = pd.Series(pd.NA, index=df.index, dtype=object)
    result[mask] = label
    df[new_col] = result
    return df


def flag_discapacidad(
    df: pd.DataFrame,
    patterns: dict[str, str],
) -> pd.DataFrame:
    """
    Classify disability type into a 'discapacidad' column.
    Patterns are evaluated in insertion order; the first match wins,
    so specific patterns must precede the catch-all in *patterns*.
    """

    df["discapacidad"] = pd.array([pd.NA] * len(df), dtype=object)
    for pattern, label in patterns.items():
        mask = (
            df["tipo_discapacidad"].str.contains(pattern, case=False, na=False)
            & df["discapacidad"].isna()   # first-match wins
        )
        df.loc[mask, "discapacidad"] = label
    return df


def add_population_flags(df: pd.DataFrame) -> pd.DataFrame:
    """Orchestrate all population segmentation flags."""
    df = flag_population(df, "vvg",            ["viole", "vvg"],   "vvg")
    df = flag_population(df, "vca",            ["conflic"],         "vca")
    df = flag_population(df, "reincorporados", ["rein"],            "reincorporados")
    df = flag_population(
        df, "grupos_etnicos",
        ["narp (negro, afrocolombiano, raizal o palenquero)"],
        "Grupos etnicos",
        regex=False,
    )
    df = flag_population(
        df, "migrante", ["migr", "retor"], "Migrante o Retornado",
        extra_col="tipo_de_documento",
        extra_patterns=["ermiso", "tranje", "acional"],
    )
    df = flag_discapacidad(df, DISCAPACIDAD_PATTERNS)
    return df




# ── Pipeline ──────────────────────────────────────────────────────────────────

def run_pipeline(
    gcs_path: str,
    month: int,
    year: int,
    sheet_name: str | None = None,
    skiprows: int | None = None,
) -> pd.DataFrame:
    """
    Full end-to-end pipeline.

    1. Ingest the single Excel file from GCS.
    2. Validate, clean and transform.
    3. Return the processed DataFrame.
    """
    # ── Ingest ────────────────────────────────────────────────────────────
    inscritos = ingest_from_gcs(
        gcs_path, RENAME_DICT, sheet_name=sheet_name, skiprows=skiprows
    )

    # ── Validate ──────────────────────────────────────────────────────────
    # Clean the document number first so values with no digits become <NA>
    # and are dropped by filter_valid_records together with the empty ones.
    inscritos = clean_numero_documento(inscritos)
    inscritos, _ = filter_valid_records(inscritos)

    # ── Transform ─────────────────────────────────────────────────────────
    inscritos = cast_datetime_columns(inscritos, DATETIME_COLUMNS)
    inscritos = clean_edad(inscritos)
    inscritos = lowercase_string_columns(inscritos)
    inscritos = clean_genero(inscritos, GENERO_MAPPING)
    inscritos = add_population_flags(inscritos)
    inscritos = clean_phone_columns(inscritos)

    # ── Pipeline metadata ─────────────────────────────────────────────────
    inscritos["mes"]  = month
    inscritos["anio"] = year

    # Last step before writing: no column may mix types, or to_parquet fails.
    inscritos = make_parquet_safe(inscritos)

    return inscritos


# ── Entry point (called by Kestra) ────────────────────────────────────────────

if __name__ == "__main__":
    gcs_path = os.environ["GCS_FILE_PATH"]
    month    = int(os.environ["MONTH"])
    year     = int(os.environ["YEAR"])

    # Optional pins; empty string counts as "not set" (Kestra often passes "").
    sheet_name = os.environ.get("SHEET_NAME") or None
    skiprows_env = os.environ.get("SKIPROWS")
    skiprows = int(skiprows_env) if skiprows_env else None

    inscritos = run_pipeline(
        gcs_path, month, year, sheet_name=sheet_name, skiprows=skiprows
    )

    # Write output artefacts consumed by Kestra outputFiles
    data_processed = os.environ.get("DATA_PROCESSED", "formacion")
    output_name = f"{data_processed}_{year}_{month}.parquet"
    inscritos.to_parquet(output_name, index=False)
    print(f"  Written: {output_name}  ({len(inscritos)} rows)")

    with open("record_count.txt", "w") as f:
        f.write(str(len(inscritos)))
    print(f"  Written: record_count.txt  ({len(inscritos)} records)")