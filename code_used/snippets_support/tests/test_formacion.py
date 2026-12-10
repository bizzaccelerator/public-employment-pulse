# test_formacion.py
"""
Tests for the formacion pipeline.

Two groups:
  1. Unit tests for the transformation logic in formacion.py. They build small
     in-memory DataFrames / a temporary .xlsx, so they need no GCS access.
  2. Data-quality tests on the parquet produced by the ingest_and_process
     task. They run only when OUTPUT_PARQUET points to that file (Kestra sets
     it); otherwise they are skipped.

Run locally:
    pytest test_formacion.py -v
    OUTPUT_PARQUET=formacion_2026_2.parquet MONTH=2 YEAR=2026 pytest test_formacion.py -v
"""

import os

import numpy as np
import pandas as pd
import pytest

import formacion as f


# ── Fixtures ──────────────────────────────────────────────────────────────────

RAW_HEADERS = {
    "Número de documento": [1234567.0, "1.234.567", " CC 98765", "abc", None],
    "NOMBRE COMPLETO": ["Ana Pérez", "LUIS GÓMEZ", "Eva Ruiz", "X", "Y"],
    "Tipo de documento": ["CC", "Permiso por Protección Temporal", "CC", "CC", "CC"],
    "Género": ["Femenino", "MASCULINO", "Intersexual", "Femenino", "Masculino"],
    "Edad": ["30 años", 41, "17", None, "x"],
    "Fecha de registro": ["05/03/2026", "2026-03-07 10:00", "13/12/2025", "x", None],
    "Fecha de nacimiento": ["01/02/1990", "1985-06-15", "20/10/2008", None, None],
    "Tipo de población": [
        "Víctima de violencia de género",
        "Migrante",
        "NARP (Negro, Afrocolombiano, Raizal o Palenquero)",
        "Víctima del conflicto armado",
        "Reincorporado",
    ],
    "¿Tiene alguna discapacidad?": ["Física", None, "Cognitiva", None, "Visual"],
    "Indique el curso al que desea inscribirse": ["Excel", "Cocina", "Inglés", "Excel", "Excel"],
    # Mixed numbers + text: the shape that broke to_parquet in production.
    "Celular": [3001098644, "300 1098644", "300-109-8644 / 315 777 8888", None, ""],
    "SISE": [12, "abc", None, 3.5, "x"],
}


@pytest.fixture
def sample_xlsx(tmp_path):
    """Workbook with a summary sheet first and two title rows above the header."""
    path = tmp_path / "consolidado_cursos_03.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        pd.DataFrame({"resumen": [1, 2]}).to_excel(w, sheet_name="Resumen", index=False)
        pd.DataFrame([["REPORTE DE INSCRITOS"], [""]]).to_excel(
            w, sheet_name="cursos_03", index=False, header=False
        )
        pd.DataFrame(RAW_HEADERS).to_excel(
            w, sheet_name="cursos_03", index=False, startrow=2
        )
    return str(path)


# ═════════════════════════════════════════════════════════════════════════════
# 1. UNIT TESTS
# ═════════════════════════════════════════════════════════════════════════════

# ── Column names ─────────────────────────────────────────────────────────────

def test_normalize_column_names():
    df = pd.DataFrame(columns=["  Número de\ndocumento ", "Fecha  de   registro"])
    df = f.normalize_column_names(df)
    assert list(df.columns) == ["número_de_documento", "fecha_de_registro"]


def test_rename_dict_course_header():
    assert f.RENAME_DICT["indique_el_curso_al_que_desea_inscribirse"] == "curso_inscrito"


def test_rename_dict_targets_are_selected():
    """Every rename target must survive the SELECT_COLUMNS filter."""
    missing = set(f.RENAME_DICT.values()) - set(f.SELECT_COLUMNS)
    assert not missing, f"Renamed but never selected: {missing}"


def test_select_columns_has_no_duplicates():
    assert len(f.SELECT_COLUMNS) == len(set(f.SELECT_COLUMNS))


# ── Sheet / header detection ─────────────────────────────────────────────────

def test_resolve_sheet_and_header_finds_data_sheet_and_row():
    peeks = {
        "Resumen": pd.DataFrame([["total", 10]]),
        "datos": pd.DataFrame([
            ["REPORTE", None],
            [None, None],
            ["Número de documento", "Nombre completo"],
            [123, "ana"],
        ]),
    }
    assert f.resolve_sheet_and_header(peeks, f.RENAME_DICT) == ("datos", 2)


def test_resolve_sheet_and_header_raises_when_not_found():
    peeks = {"Resumen": pd.DataFrame([["total", 10]])}
    with pytest.raises(ValueError, match="Could not identify"):
        f.resolve_sheet_and_header(peeks, f.RENAME_DICT)


def test_resolve_sheet_and_header_respects_pinned_skiprows():
    peeks = {"datos": pd.DataFrame([
        ["Número de documento", "Nombres"],
        ["Número de documento", "Nombres"],
    ])}
    assert f.resolve_sheet_and_header(peeks, f.RENAME_DICT, skiprows=1) == ("datos", 1)


# ── Ingestion (local path, same read_excel code path as gs://) ───────────────

def test_ingest_autodetects_sheet_and_header(sample_xlsx):
    df = f.ingest_from_gcs(sample_xlsx, f.RENAME_DICT)
    assert len(df) == 5
    assert {"numero_de_documento", "nombres", "curso_inscrito"} <= set(df.columns)
    assert set(df.columns) <= set(f.SELECT_COLUMNS)


def test_ingest_with_pinned_sheet_and_skiprows(sample_xlsx):
    df = f.ingest_from_gcs(sample_xlsx, f.RENAME_DICT, sheet_name="cursos_03", skiprows=2)
    assert len(df) == 5


def test_ingest_wrong_sheet_raises(sample_xlsx):
    with pytest.raises(ValueError):
        f.ingest_from_gcs(sample_xlsx, f.RENAME_DICT, sheet_name="Resumen")


# ── numero_de_documento ──────────────────────────────────────────────────────

def test_clean_numero_documento():
    df = pd.DataFrame({"numero_de_documento": [
        1234567.0, "1.234.567", " CC 98765", "1,234,567", "abc", None,
    ]})
    out = f.clean_numero_documento(df)["numero_de_documento"]
    assert str(out.dtype) == "Int64"
    assert out.iloc[:4].tolist() == [1234567, 1234567, 98765, 1234567]
    assert out.iloc[4:].isna().all()


def test_clean_numero_documento_missing_column_is_noop():
    df = pd.DataFrame({"x": [1]})
    assert f.clean_numero_documento(df).equals(df)


# ── Validation ───────────────────────────────────────────────────────────────

def test_filter_valid_records_splits_rows():
    df = pd.DataFrame({
        "numero_de_documento": pd.array([1, pd.NA, 3, 4], dtype="Int64"),
        "nombres": ["ana", "luis", "   ", "eva"],
    })
    valid, invalid = f.filter_valid_records(df)
    assert valid["numero_de_documento"].tolist() == [1, 4]
    assert len(valid) + len(invalid) == len(df)


# ── Dates ────────────────────────────────────────────────────────────────────

def test_cast_datetime_columns_dayfirst_and_iso():
    df = pd.DataFrame({"fecha_de_registro": [
        "05/03/2026", "2026-03-07 10:00", pd.Timestamp("2026-03-09"),
        "13/12/2025", "no es fecha", None,
    ]})
    out = f.cast_datetime_columns(df, ["fecha_de_registro"])["fecha_de_registro"]
    assert out.iloc[0] == pd.Timestamp("2026-03-05")
    assert out.iloc[1] == pd.Timestamp("2026-03-07 10:00")   # not 3 July
    assert out.iloc[2] == pd.Timestamp("2026-03-09")
    assert out.iloc[3] == pd.Timestamp("2025-12-13")
    assert out.iloc[4:].isna().all()


# ── Age ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("age,label", [
    (0, np.nan), (17, "< 18"), (18, "18-28"), (28, "18-28"), (29, "29-39"),
    (40, "40-49"), (50, "50-59"), (59, "50-59"), (60, "> 60"), (95, "> 60"),
])
def test_classify_age(age, label):
    result = f.classify_age(age)
    if isinstance(label, float):
        assert pd.isna(result)
    else:
        assert result == label


def test_clean_edad():
    df = pd.DataFrame({"edad": ["30 años", 41, "17", None, "x"]})
    out = f.clean_edad(df)
    assert out["edad"].iloc[:3].tolist() == [30, 41, 17]
    assert out["edad"].iloc[3:].isna().all()
    assert out["rango_de_edad"].iloc[:3].tolist() == ["29-39", "40-49", "< 18"]


# ── Strings / gender ─────────────────────────────────────────────────────────

def test_lowercase_string_columns_keeps_non_strings():
    df = pd.DataFrame({"mixed": ["ABC", 300, None], "txt": ["Hola", "MUNDO", "x"]})
    out = f.lowercase_string_columns(df)
    assert out["mixed"].tolist()[:2] == ["abc", 300]
    assert out["txt"].tolist() == ["hola", "mundo", "x"]


def test_clean_genero():
    df = pd.DataFrame({"género": ["Masculino", "femenino", "INTERSEXUAL", "otro"]})
    out = f.clean_genero(df, f.GENERO_MAPPING)
    assert out["género"].tolist() == ["m", "f", "i", "otro"]


# ── Phones / parquet safety ──────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (3001098644, "3001098644"),
    (3001098644.0, "3001098644"),
    ("300 1098644", "3001098644"),
    ("(300) 109-8644", "3001098644"),
    ("300-109-8644 / 315 777 8888", "3001098644/3157778888"),
    ("n/a", None),
    ("", None),
    (None, None),
    (np.nan, None),
])
def test_clean_phone(raw, expected):
    assert f._clean_phone(raw) == expected


def test_clean_phone_columns_produces_text():
    df = pd.DataFrame({"celular": [3001098644, "300 1098644", None]})
    out = f.clean_phone_columns(df)["celular"]
    assert out.tolist()[:2] == ["3001098644", "3001098644"]
    assert pd.isna(out.iloc[2])


def test_make_parquet_safe_casts_mixed_columns(tmp_path):
    df = pd.DataFrame({
        "mixed": pd.Series([12, "abc", None, 3.5], dtype=object),
        "clean_txt": ["a", "b", None, "d"],
        "num": [1, 2, 3, 4],
    })
    out = f.make_parquet_safe(df)
    assert out["mixed"].tolist()[:2] == ["12", "abc"]
    assert pd.isna(out["mixed"].iloc[2])
    assert out["num"].dtype == df["num"].dtype
    out.to_parquet(tmp_path / "x.parquet", index=False)      # must not raise


# ── Population flags ─────────────────────────────────────────────────────────

def test_add_population_flags():
    df = pd.DataFrame({
        "tipo_de_población": [
            "víctima de violencia de género",
            "víctima del conflicto armado",
            "migrante",
            "narp (negro, afrocolombiano, raizal o palenquero)",
            "reincorporado",
            None,
        ],
        "tipo_de_documento": ["cc", "cc", "cc", "cc", "cc", "permiso por protección temporal"],
        "tipo_discapacidad": ["física", "cognitiva", "visual", None, "psicosocial", "otra discapacidad"],
    })
    out = f.add_population_flags(df)
    assert out.loc[0, "vvg"] == "vvg"
    assert out.loc[1, "vca"] == "vca"
    assert out.loc[2, "migrante"] == "Migrante o Retornado"
    assert out.loc[5, "migrante"] == "Migrante o Retornado"     # via document type
    assert out.loc[3, "grupos_etnicos"] == "Grupos etnicos"
    assert out.loc[4, "reincorporados"] == "reincorporados"
    assert out["discapacidad"].tolist()[:3] == ["Física", "Cognitiva o Intelectual", "Visual"]
    assert pd.isna(out.loc[3, "discapacidad"])
    assert out.loc[4, "discapacidad"] == "Psicosocial"
    assert out.loc[5, "discapacidad"] == "Discapacidad"         # catch-all
    assert pd.isna(out.loc[0, "vca"])                           # NA, not "nan"


# ── End to end ───────────────────────────────────────────────────────────────

def test_run_pipeline_end_to_end(sample_xlsx):
    out = f.run_pipeline(sample_xlsx, month=3, year=2026)
    # "abc" and None document numbers are dropped
    assert len(out) == 3
    assert out["numero_de_documento"].tolist() == [1234567, 1234567, 98765]
    assert (out["mes"] == 3).all() and (out["anio"] == 2026).all()
    assert out["género"].tolist() == ["f", "m", "i"]
    assert out["nombres"].tolist() == ["ana pérez", "luis gómez", "eva ruiz"]
    assert out.loc[1, "fecha_de_registro"] == pd.Timestamp("2026-03-07 10:00")
    assert "_source_file" not in out.columns
    assert out["celular"].tolist() == ["3001098644", "3001098644", "3001098644/3157778888"]


def test_run_pipeline_output_writes_parquet(sample_xlsx, tmp_path):
    out = f.run_pipeline(sample_xlsx, month=3, year=2026)
    path = tmp_path / "out.parquet"
    out.to_parquet(path, index=False)
    assert len(pd.read_parquet(path)) == len(out)


# ═════════════════════════════════════════════════════════════════════════════
# 2. DATA-QUALITY TESTS ON THE PRODUCED PARQUET
# ═════════════════════════════════════════════════════════════════════════════

OUTPUT_PARQUET = os.environ.get("OUTPUT_PARQUET")
needs_output = pytest.mark.skipif(
    not OUTPUT_PARQUET or not os.path.exists(OUTPUT_PARQUET),
    reason="OUTPUT_PARQUET not set or file missing",
)


@pytest.fixture(scope="module")
def output_df():
    return pd.read_parquet(OUTPUT_PARQUET)


@needs_output
def test_output_not_empty(output_df):
    assert len(output_df) > 0


@needs_output
def test_output_has_required_columns(output_df):
    required = {"numero_de_documento", "nombres", "mes", "anio", "rango_de_edad"}
    assert required <= set(output_df.columns), required - set(output_df.columns)


@needs_output
def test_output_no_null_identity(output_df):
    assert output_df["numero_de_documento"].notna().all()
    assert output_df["nombres"].astype(str).str.strip().ne("").all()


@needs_output
def test_output_documento_is_numeric(output_df):
    assert pd.api.types.is_integer_dtype(output_df["numero_de_documento"])


@needs_output
def test_output_mes_anio_match_run(output_df):
    month, year = os.environ.get("MONTH"), os.environ.get("YEAR")
    if month:
        assert (output_df["mes"] == int(month)).all()
    if year:
        assert (output_df["anio"] == int(year)).all()


@needs_output
def test_output_genero_values(output_df):
    if "género" not in output_df.columns:
        pytest.skip("género column absent")
    allowed = set(f.GENERO_MAPPING.values())
    unexpected = set(output_df["género"].dropna()) - allowed
    assert not unexpected, f"Unmapped gender values: {unexpected}"


@needs_output
def test_output_rango_de_edad_values(output_df):
    allowed = {"< 18", "18-28", "29-39", "40-49", "50-59", "> 60"}
    unexpected = set(output_df["rango_de_edad"].dropna()) - allowed
    assert not unexpected, f"Unexpected age buckets: {unexpected}"


@needs_output
def test_output_fecha_de_registro_mostly_parsed(output_df):
    if "fecha_de_registro" not in output_df.columns:
        pytest.skip("fecha_de_registro absent")
    parsed_share = output_df["fecha_de_registro"].notna().mean()
    assert parsed_share >= 0.9, f"Only {parsed_share:.0%} of fecha_de_registro parsed"